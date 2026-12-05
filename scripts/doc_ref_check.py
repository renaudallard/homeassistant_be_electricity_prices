"""Check the source references in docs/.

The docs name files, and the symbols inside them. They used to pin a line
number as well, and a line number is wrong the moment anything above it
moves, which is most commits: keeping ~2600 of them honest meant a rewrite
sweep on any branch that touched code, and the sweep itself went wrong more
than once. The numbers are gone. A file path and a symbol name are what a
reader greps for, and neither moves when a function grows.

What is checked is what a RENAME breaks, which is the only way these can now
rot:

  1. Every file a doc names in backticks resolves to one on disk.
  2. Every ``file.md#anchor`` resolves to a heading in that file.
  3. Every markdown link to a ``.md`` file, ``[text](file.md#anchor)``,
     resolves the same way, relative to the linking doc first. The docs
     cross-link without backticks, so a renamed doc used to break every
     link into it while the check stayed green.

  4. Every private name a doc or the README spells in backticks, ``_name``
     or ``module._name``, is defined somewhere in the tree: a function,
     class, assignment, attribute, argument, string key or module. A
     leading underscore is never a prose word, so a miss is a rename the
     prose did not follow. Test helpers count, since the docs describe the
     tests too.

All four fail the run, because each is provably wrong rather than a
judgement call. One more thing is reported and never gated: any other
backticked symbol named beside a file, which is defined nowhere in the tree.
Some of those are renames the prose did not follow; most are prose words,
Home Assistant's own names and service ids, and no rule separates them.
Gating a count of those would put the docs back to needing an edit whenever
they grow, which is what this replaced.

Usage:  doc_ref_check.py [--verbose]
"""

from __future__ import annotations

import ast
import functools
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# Where a doc's path token may live. The docs write provider refs bare
# ("mega.py", not "providers/mega.py"), which is why the list is not just "".
BASES = (
    "",
    "custom_components/be_electricity_prices/",
    "custom_components/be_electricity_prices/providers/",
    "custom_components/be_electricity_prices/translations/",
    "scripts/",
    "tests/",
    ".github/workflows/",
)
SOURCE_EXT = "py|yml|yaml|json|sh|toml|cfg|txt|md"
FILE_REF = re.compile(rf"`([A-Za-z0-9_./-]+\.(?:{SOURCE_EXT}))`")
ANCHOR_REF = re.compile(r"\b([A-Za-z0-9_./-]+\.md)#([a-z0-9_-]+)")
LINK_REF = re.compile(rf"\]\(([A-Za-z0-9_./-]+\.(?:{SOURCE_EXT}))(?:#([a-z0-9_-]+))?\)")
SELF_ANCHOR = re.compile(r"\]\(#([a-z0-9_-]+)\)")
IDENT = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")
# A private name, bare or behind a dotted module path, with or without the
# call parentheses: the part after the last dot is what must exist. It ends
# on a letter or digit, so a URL piece such as `_pro_` is not one.
PRIVATE_REF = re.compile(
    r"`(?:[A-Za-z_][A-Za-z0-9_]*\.)*(_[A-Za-z](?:[A-Za-z0-9_]*[A-Za-z0-9])?)(?:\(\))?`"
)
PRIVATE_KEY = re.compile(r"_[A-Za-z][A-Za-z0-9_]*")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")

# Names that are not files in this repository and never will be: what a
# workflow WRITES (into the card archive, or as a job artefact), one
# placeholder the framework doc spells out, and one of Home Assistant's own
# modules. A doc naming these is correct; resolving them is not the point.
NOT_OURS = frozenset(
    {
        "catalog_failures.txt",
        "catalog_report.md",
        "coverage.md",
        "drift_fingerprint.txt",
        "drift_report.md",
        "edition_failures.txt",
        "edition_report.md",
        "extractor_failures.txt",
        "jump_failures.txt",
        "jump_report.md",
        "law.json",
        "network.json",
        "network_failures.txt",
        "network_report.md",
        "parser.txt",
        "pdfs.json",
        "pdfs.md",
        "persistent_failures.txt",
        "providers/foo.py",
        "replay.json",
        "report.md",
        "sensor/recorder.py",
        "tax_failures.txt",
        "tax_report.md",
        "unevaluated.txt",
        "unjudged.txt",
        "unparsed.json",
        "vat.json",
    }
)
# Words in backticks that look like identifiers and are not symbols of this
# tree: literals, and the two builtins the docs contrast types with.
LITERALS = frozenset(
    {
        "True",
        "False",
        "None",
        "int",
        "str",
        "float",
        "bool",
        "dict",
        "list",
        "set",
        "tuple",
        "bytes",
        "true",
        "false",
        "null",
    }
)


def resolve(rel: str) -> Path | None:
    """The file a doc's path token names, or None."""
    for base in BASES:
        candidate = ROOT / f"{base}{rel}"
        if candidate.is_file():
            return candidate
    return None


def resolve_link(doc: Path, rel: str) -> Path | None:
    """The file a markdown link names, relative to the linking doc as a
    browser reads it. No fallback to the path-token bases: a link that only
    resolves from the repository root is one the browser answers 404 to."""
    candidate = (doc.parent / rel).resolve()
    return candidate if candidate.is_file() else None


@functools.cache
def anchors_of(path: Path) -> set[str]:
    """Every heading in a markdown file, as GitHub slugs it: lowercased,
    punctuation dropped, then each space a hyphen. Runs are not collapsed,
    so ``a * b`` is ``a--b``, and a heading seen before gets ``-1``, ``-2``.
    Cached, as the docs link to one heading from many lines."""
    out: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        found = HEADING.match(line)
        if not found:
            continue
        text = re.sub(r"[^\w\- ]", "", found.group(1).replace("`", "").lower())
        slug = text.replace(" ", "-")
        anchor, n = slug, 0
        while anchor in out:
            n += 1
            anchor = f"{slug}-{n}"
        out.add(anchor)
    return out


@functools.cache
def symbols_of(path: Path) -> set[str]:
    """Every name a module defines: functions, classes and module-level
    assignments. Enough to tell a symbol that still exists from one that was
    renamed. Cached, as the docs name one module on hundreds of lines."""
    if path.suffix != ".py":
        return set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, ValueError):
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            out.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            out.add(node.attr)
        elif isinstance(node, ast.arg):
            out.add(node.arg)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and PRIVATE_KEY.fullmatch(node.value)
        ):
            # A stored key the code writes, "_schema_version" or "_via".
            out.add(node.value)
    return out


def defined_anywhere() -> set[str]:
    """Every name the tree defines, test helpers and module names included,
    for the private-name check."""
    out: set[str] = set()
    for folder in ("custom_components", "scripts", "tests"):
        for source in (ROOT / folder).rglob("*.py"):
            out.add(source.stem)
            out |= symbols_of(source)
    return out


def main() -> int:
    verbose = "--verbose" in sys.argv
    everywhere: set[str] = set()
    for base in BASES[1:]:
        folder = ROOT / base
        if folder.is_dir():
            for source in folder.glob("*.py"):
                everywhere |= symbols_of(source)

    files_seen = anchors_seen = 0
    defined = defined_anywhere()
    missing_private: list[str] = []
    for doc in [*sorted(DOCS.rglob("*.md")), ROOT / "README.md"]:
        if not doc.is_file():
            continue
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for name in PRIVATE_REF.findall(line):
                if name not in defined:
                    missing_private.append(f"{doc.name}:{number} `{name}`")
    missing_files: list[str] = []
    missing_anchors: list[str] = []
    unknown_symbols: list[str] = []

    for doc in sorted(DOCS.rglob("*.md")):
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            named: set[str] = set()
            for rel in FILE_REF.findall(line):
                if rel in NOT_OURS:
                    continue
                files_seen += 1
                target = resolve(rel)
                if target is None:
                    missing_files.append(f"{doc.name}:{number} `{rel}`")
                    continue
                named |= symbols_of(target)
            for rel, anchor in LINK_REF.findall(line):
                files_seen += 1
                target = resolve_link(doc, rel)
                if target is None:
                    missing_files.append(f"{doc.name}:{number} ({rel})")
                    continue
                if not anchor:
                    continue
                anchors_seen += 1
                if anchor not in anchors_of(target):
                    missing_anchors.append(f"{doc.name}:{number} {rel}#{anchor}")
            for anchor in SELF_ANCHOR.findall(line):
                anchors_seen += 1
                if anchor not in anchors_of(doc):
                    missing_anchors.append(f"{doc.name}:{number} #{anchor}")
            # Bare tokens outside a link; the links were counted above.
            for rel, anchor in ANCHOR_REF.findall(LINK_REF.sub("", line)):
                target = resolve(rel)
                if target is None:
                    continue
                anchors_seen += 1
                if anchor not in anchors_of(target):
                    missing_anchors.append(f"{doc.name}:{number} {rel}#{anchor}")
            if not named:
                continue
            for ident in IDENT.findall(line):
                if ident in LITERALS or ident in named or ident in everywhere:
                    continue
                unknown_symbols.append(f"{doc.name}:{number} `{ident}`")

    print(f"file references : {files_seen}")
    print(f"markdown anchors: {anchors_seen}")
    print(f"names beside a file that this tree does not define: {len(unknown_symbols)}")
    if verbose:
        for line in unknown_symbols:
            print(f"    {line}")
    for line in missing_files:
        print(f"    MISSING FILE   {line}")
    for line in missing_anchors:
        print(f"    MISSING ANCHOR {line}")
    for line in missing_private:
        print(f"    MISSING NAME   {line}")
    if missing_files or missing_anchors or missing_private:
        print(
            f"\nFAIL: {len(missing_files)} file reference(s), "
            f"{len(missing_anchors)} anchor(s) and {len(missing_private)} private "
            "name(s) name something that is not there. A file or a symbol was "
            "renamed or removed and the prose did not follow; fix the name, or "
            "add a file to NOT_OURS if it is something a workflow writes."
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
