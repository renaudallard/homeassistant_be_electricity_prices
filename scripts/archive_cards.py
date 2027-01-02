#!/usr/bin/env python3
"""Store today's tariff cards in the repository's card archive.

Walks every registered (supplier, contract, region), fetches the card the
integration would price on right now and writes what it parsed to
``<out>/cards/<supplier>/<contract>/<region>/<YYYY-MM>.json``, with every text
the parse read under ``<out>/texts/<YYYY-MM>/<sha256>.txt``. A card is
filed under the month its own publication label names, so a supplier
publishing in arrears (Ecopower's definitive card lands at the end of the
month it covers) or ahead of time is filed where its card says; only a
card whose label cannot be read is filed under the month it was seen in.
A Bolt card with no end date whose label names an earlier month is in
force in the month it is seen in as well (its variable card titled June
2026 was current through July), so it is filed there too, unless that month
holds a card naming it or one no reader could read was current in it. Not
every supplier's card is copied: Ecopower's, published after its month with
the index that month realised, bills no month after. A card naming the month
replaces such a copy, a supplier's own archive is asked over it, and the
checks comparing a month's cards leave it out. A copy is known by its shape,
as in the gas archive: a live card with no end date filed under a later
month than the one it names (``copied_row``, scripts/live_check.py), whoever
the supplier.

Run daily by .github/workflows/archive_cards.yml against the card archive
in ``be_price_cards``, which the integration reads for any month a
supplier's own archive cannot serve
(``snapshot_months._archived_card_from_github``). A month
already on disk is rewritten only when the parse changed, so a quiet day
leaves nothing to commit, and months older than ``--keep-months`` are
removed on every run.

The cards themselves are kept too. With ``--pdfs DIR`` every PDF whose
bytes the archive has not recorded yet is written to
``DIR/electricity-<YYYY-MM>/<sha256>.pdf``, where the month is the one the
card is for (the month of the row that read it, so a mirrored March card
goes to March), and the workflow uploads each directory as the assets of
the release of that name in the cards repository shared with the gas
and water integrations: one release per month of cards, about two hundred files,
since a month of cards is about 100 MB and a year of them no git
tree can hold. Where each one landed is recorded in ``<out>/pdfs.json``. A card's
``_sources`` entry names its PDF by digest alone; the manifest is the one
place that says where it lives. The same digest is what keeps a daily run
cheap: a card whose bytes have not changed is served the text the archive
already holds for it instead of being rendered again.

A parser fix reaches the stored months on its own. Every row carries the
texts its parse read, in base64 for the Fluvius workbooks Wase Wind's
network comes off, and a card reads them all again whatever an earlier card
of the run read (``_forget_earlier_reads``). So the run replays each
row through the current extractor with those texts served from the
archive, the clock pinned to the day the row was captured and no supplier
contacted, and rewrites the row when the parse came out differently. That
replay costs a regex pass per row and nothing else, and it happens only when
the parser sources changed since the archive was last replayed (a digest of
them is stamped in ``parser.txt``), so a day without a code change replays
nothing; ``--reparse`` forces it. A parser that now reads a card in the
other reader mode (plain against layout) finds no stored text for that
reading and gets the kept PDF back from the cards releases instead. Each PDF
source names the readers and render code, or the OCR engine, that made its
text, which is served again only to the same, so after a reader upgrade or
a render fix the replay renders those cards afresh the same way;
``--rerender`` does it for every card on demand. A row the replay cannot
read again is kept as it was, and ``--unreplayable FILE`` lists those rows,
each with the reason, for the workflow to file.

``--backfill N`` also asks every supplier that keeps an archive of its own
for the N closed months before this one, at most ``--keep-months``, through
the same ``fetch_for_month`` the integration uses, and stores each month not
held yet. That makes this a mirror of the supplier archives: insurance against a
supplier dropping its own, and a cheap read for any month a supplier's own
path cannot serve. A withdrawn product whose households are billed on the
card they signed is asked back to the first one it prices a signing on,
within the retention (``Contract.signing_cards``): DATS 24's from April 2023,
so from November 2023 on in a November 2026 run, which the Colruyt CDN still
served then. A month the
supplier answers None for is left absent, as is a card still flagged
provisional, so a later backfill fills it once it has settled.

The same pass replaces a closed month it holds as caught live when the card
is indexed on its own month at a supplier flagged ``settles_on_next_card``:
such a card prints last month's index while it runs, and the supplier settles
the month on the card after it, so the live row is an estimate the
integration would otherwise bill for good. The row is re-asked through
``fetch_for_month`` until that answers settled, and from then on it is the
supplier's answer, filed as ``archive``; the live walk does not write a card
it still serves for such a month back over it. Any other supplier answers
with the card the row already holds, so it is not asked. A supplier that
settles in place (``settle_month``, Luminus, whose archive drops the
campaign a live card carries, TotalEnergies, whose next card names no
index, Elegant, whose archive can serve an earlier issue than the card on
sale, and Bolt's variable cards, which no archive addresses by month)
keeps the row it holds and has only its month-indexed rates, or Bolt's a
quarter at a time, re-priced on the index the next card names, or at Elegant
on the one it publishes, written
even while one leg still waits on its index; a
replay puts that index back on the re-parsed card (``settled_as``). Where
Bolt's next card prints no index table, the quarter's indices are worked out
from the day-ahead (``bolt_quarter.py``) and the row says so in
``_worked_out``, until a card that prints them settles it over. So does
the replay of a month settled on a source apart from its own card, Elegant's
index series, which it does not ask again (``settling_as``), keeping the
sources the row settled on.

Exits 0 when at least one card was stored or confirmed unchanged and 1 when
none was: that is a runner-wide problem rather than a supplier's, so the
run goes red without filing anything. The live check already files
per-supplier issues and this is not a second checker.

Usage:
    python scripts/archive_cards.py --out tmp/archive --pdfs tmp/pdfs [--only mega ...]
        [--backfill 12] [--reparse] [--rerender]
        [--ocr-failures FILE] [--unreplayable FILE]
        [--pdf-base-url https://github.com/<owner>/<cards repo>/releases/download]
        [--archive-base-url https://github.com/<owner>/<this repo>/blob/archive]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import functools
import hashlib
import json
import re
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from freezegun import freeze_time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# scripts/ is not a package; the line above puts it on sys.path so the card
# month is read by the same function the live check's freshness gate uses,
# and the render cache is the one the live check reads too.
import bolt_quarter  # type: ignore[import-not-found]  # noqa: E402
from card_texts import (  # type: ignore[import-not-found]  # noqa: E402
    StoredTexts,
    digest_of,
    engine_version,
    in_daemon_thread,
    read_text,
    readers_line,
)
from homeassistant.helpers.json import json_dumps  # noqa: E402
from live_check import (  # type: ignore[import-not-found]  # noqa: E402
    _fetch_with_retry,
    brussels_clock,
    copied_row,
    escape_stdout,
    label_month,
)

from custom_components.be_electricity_prices import (  # noqa: E402
    brugel,
    cwape,
    energy_fund,
    excise_law,
    fluvius,
)
from custom_components.be_electricity_prices.const import (  # noqa: E402
    BRUSSELS_DSO_KEYS,
    SUPPLIER_CUSTOM,
)
from custom_components.be_electricity_prices.providers import (  # noqa: E402
    all_extractors,
    frank,
    is_professional,
)
from custom_components.be_electricity_prices.providers._energyvision_index import (  # noqa: E402
    replayed_index,
)
from custom_components.be_electricity_prices.providers._pdf import (  # noqa: E402
    checked_request,
    fetch_text,
    is_transient_fetch_error,
    memoise_text_fetches,
    read_capped,
    render_through,
)
from custom_components.be_electricity_prices.providers._pdf_render import (  # noqa: E402
    _MIN_TEXT_LAYER_CHARS,
)
from custom_components.be_electricity_prices.providers._settle import (  # noqa: E402
    HeldSettlement,
    is_settled,
    settled_as,
    settling_as,
)
from custom_components.be_electricity_prices.providers._validity import (  # noqa: E402
    end_of_month,
)
from custom_components.be_electricity_prices.providers.base import (  # noqa: E402
    ArchivedSnapshotFetcher,
    CardNotReadableError,
    ExtractorError,
    MonthSettler,
    OtherRegionCardError,
    ShortNetworkTableError,
    SupplierExtractor,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.snapshot_codec import (  # noqa: E402
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_figures import (  # noqa: E402
    _check_figures,
)
from custom_components.be_electricity_prices.snapshot_months import (  # noqa: E402
    _settles_after_its_month,
)

_BRUSSELS = ZoneInfo("Europe/Brussels")
_ATTEMPTS = 3
_RETRY_BACKOFF_S = (10, 30)
# A supplier whose cards fail on the network this many times in a row is
# not answering this runner today (Mega has blocked the runner range
# before), and every further card would cost the same three timeouts and
# two sleeps, a couple of minutes each: sixty Mega cards would run the job
# into its timeout with nothing committed. Skip the rest of the supplier
# and say so; tomorrow is another run.
_GIVE_UP_AFTER = 3
# One card, fetch and parse together. The PDF helpers cap each download on
# their own; this bounds a parse that never returns so the rest of the
# registry is still archived and the summary still prints.
_CARD_TIMEOUT_S = 300
# Keys the daily run rewrites; two files that differ only here hold the
# same card and the older one is kept.
_VOLATILE_KEYS = ("_cached_at", "_seen_on")
# On a row settled on indices this job worked out and no card printed
# (bolt_quarter.py), the quarter they are of.
_WORKED_OUT = "_worked_out"
# The digest of the parser sources the archive was last replayed with.
_PARSER_STAMP = "parser.txt"
# How far a replay stopped at its deadline got, for the next one to resume
# after: the parser digest it ran under, whether it rendered every card, and
# the last row it went through (_replay_all). Gone once a replay completes.
_REPLAY_PROGRESS = "replay.json"
# This integration's namespace in the cards repository, which it shares
# with be_water_prices: its releases are electricity-<YYYY-MM>, one per
# month of cards, its listings live under electricity/ in that
# repository's tree.
_RELEASE_PREFIX = "electricity"
# One sheet per supplier of which months the archive holds, for the reader
# who wants to know whether a given month of a given contract is covered
# without listing directories, each month linking to the PDF it was
# parsed from (a release lists them by digest only), to the page it read
# and to the JSON it produced; and an index of the sheets, since one
# table of every supplier grows by a column a month.
_COVERAGE = "coverage.md"
_VAT = "vat.json"
_LAW = "law.json"
_NETWORK = "network.json"
_COVERAGE_DIR = "coverage"
# Which cards were downloaded and could not be read, by the row they would
# have become. Ecofix publishes page images some months and no reader can
# read those; the bytes are kept and uploaded like any other card, and
# without this nothing on the archive would say what they are.
_UNPARSED = "unparsed.json"
_LEGEND = (
    "Each month links to what it was parsed from and to what came out of it: `pdf` is the",
    "card itself, in the cards repository's releases, `page` the text of a page as it",
    "was read, and `json` the card as the integration parsed it, both in this repository.",
    "A month marked `(mirror)` was copied from the supplier's own archive rather than",
    "captured while it was current; a month marked `(not parsed)` is a card the archive",
    "holds but no reader could read, so there is no JSON to link; a month marked",
    "`(copy of YYYY-MM)` holds that earlier month's card, still in force in it; a blank",
    "cell is a month the archive does not hold.",
)
# What a parse depends on: the extractors, the shared readers and rate
# dataclasses beside them, the constants they key on, the codec the rows
# are written with, which the module split moved to snapshot_codec.py, the
# bounds _write_card holds a row to, which left the codec for
# snapshot_figures.py, and every module the extractors import from the
# package, directly or not: the social tariff bakes the excise
# excise_law.py types into its rows, Wase Wind its network as fluvius.py
# reads it off Fluvius's sheets through synergrid.py's workbook reader.
_PARSER_SOURCES = (
    "providers/*.py",
    "const.py",
    "snapshot_codec.py",
    "snapshot_figures.py",
    "archive_table.py",
    "excise_law.py",
    "fluvius.py",
    "law_archive.py",
    "synergrid.py",
    "vat_rates.py",
)


class _RecordingMemo(dict[str, str]):
    """The text memo the fetch helpers consult, noting what one fetch touched.

    One memo spans the whole run so a listing page, or a card two products
    share, is downloaded and parsed once. Attribution is still per card,
    and a shared dict cannot say which entries a given parse read, so every
    read and write lands in ``touched`` and the caller clears it before
    each fetch. The helpers test membership and then index, so a hit is a
    read here and a miss is a write.
    """

    def __init__(self) -> None:
        super().__init__()
        self.touched: set[str] = set()

    def __getitem__(self, key: str) -> str:
        self.touched.add(key)
        return super().__getitem__(key)

    def __setitem__(self, key: str, value: str) -> None:
        self.touched.add(key)
        super().__setitem__(key, value)


@dataclass
class _Summary:
    stored: int = 0
    unchanged: int = 0
    backfilled: int = 0
    # A month held as caught live, replaced by what the supplier settled it at.
    settled: int = 0
    absent: int = 0
    rendered: int = 0
    unrendered: int = 0
    pdfs_saved: int = 0
    replayed: int = 0
    reparsed: int = 0
    # Rewritten only to stamp the running schema: every schema bump restamps
    # every replayable row, which says nothing about what any row parses to.
    restamped: int = 0
    # A held month whose PDF never reached the manifest, fetched again only so
    # its bytes are offered to the upload once more; the row is left as it is.
    reoffered: int = 0
    unreplayable: list[str] = field(default_factory=list)
    # The rows gone through and the rows held, when the replay stopped at
    # its deadline before the last of them.
    stopped: tuple[int, int] | None = None
    failed: list[str] = field(default_factory=list)
    # The failed lines that are the OCR engine's, filed as an issue of their
    # own: the live check cannot read those cards and only notes them.
    ocr_failed: list[str] = field(default_factory=list)
    given_up: list[str] = field(default_factory=list)


class _Patience:
    """Per-supplier count of network failures in a row, and the verdict."""

    def __init__(self) -> None:
        self.failures: dict[str, int] = {}
        self.given_up: set[str] = set()

    def note(self, supplier: str, err: BaseException) -> bool:
        """Record one failed card; True when the supplier is now given up on."""
        if not _transient(err):
            self.failures[supplier] = 0
            return False
        self.failures[supplier] = self.failures.get(supplier, 0) + 1
        if self.failures[supplier] >= _GIVE_UP_AFTER:
            self.given_up.add(supplier)
            return True
        return False

    def ok(self, supplier: str) -> None:
        self.failures[supplier] = 0


_MANIFEST = "pdfs.json"
# The running month and the thirty-six before it, the same retention the gas
# and water namespaces keep: a fixed contract runs up to three years on the
# card of the month it was signed, and a product withdrawn since has no other
# copy of it.
_KEEP_MONTHS = 36
# The rows sit under their own directory of the cards repository, so the
# texts, the manifest and the sheets keep the top of it readable.
_ROWS = "cards"


def _ocr_text(payload: bytes, min_chars: int = _MIN_TEXT_LAYER_CHARS) -> str:
    """What an OCR engine reads off a card that carries no text layer.

    The last thing tried, and only here. Ecofix has published its cards as
    page images since August, and a document with nothing in it is the end
    of the road for a parser, but not for a reader that knows the fonts
    these cards are set in. ``ocr_price_cards`` returns text shaped exactly
    like pdfplumber's, so the supplier's own extractor parses it without
    knowing anything happened.

    This runs in CI, never in anyone's Home Assistant: the engine needs
    Python 3.14 where Home Assistant still allows 3.13, and it carries a
    17 MB glyph library. What reaches an installation is the row this walk
    writes, which is JSON like every other row.

    Read with ``strict=False`` and taken from ``trusted_text``: a line
    carrying a mark the engine refused is left out of it, so a figure that
    is there was read whole, and one it could not read is missing rather
    than wrong: a missing mandatory figure fails the parse, which is the
    bargain the extractors already make. Anything it cannot deliver raises
    the error the renderer raised, so the card falls to ``unparsed.json``
    exactly as it did before.
    """
    try:
        from ocr_price_cards import read_pdf
    except ImportError as err:
        raise CardNotReadableError(
            "card has no text layer and ocr_price_cards is not installed"
        ) from err
    try:
        text = str(read_pdf(payload, strict=False).trusted_text)
    except Exception as err:
        raise CardNotReadableError(f"OCR could not read the card: {err}") from err
    # A reading is held to the floor the card's text layer was held to, its
    # supplier's own where it sets one, for the reason that floor exists: one
    # that refused most of the page leaves a row full of silent misses, and
    # no row at all is the better answer.
    if len(text.strip()) < min_chars:
        raise CardNotReadableError(
            f"OCR read only {len(text.strip())} characters it was sure of, "
            "which is too little of a card to price on"
        )
    return text


class _Cards(StoredTexts):
    """What the run knows about card bytes, plus where they are kept.

    The render cache is the shared one (``card_texts.StoredTexts``): a
    downloaded card whose bytes the archive has already seen is served the
    stored text instead of being rendered again, which is what makes a
    daily walk over 250 cards cheap. On top of it, ``pdfs.json`` says which
    digests are already uploaded, and bytes the archive has not recorded yet
    are held until a row names them and then written under ``pdf_dir`` in
    the directory of that row's month, for the workflow to upload to the
    release of that month.
    """

    def __init__(
        self,
        out: Path,
        pdf_dir: Path | None,
        seen_month: str,
        *,
        serve_texts: bool = True,
    ) -> None:
        super().__init__(out, serve=serve_texts)
        # A reading another engine made is read again: a new glyph library
        # reads more, or reads otherwise.
        engine = engine_version()
        for digest, read_with in list(self.ocr.items()):
            if read_with != engine:
                del self.ocr[digest]
                for key in [key for key in self.texts if key[1] == digest]:
                    del self.texts[key]
        self.out = out
        self.pdf_dir = pdf_dir
        self.seen_month = seen_month
        self.kept: dict[str, str] = {}
        manifest = out / _MANIFEST
        if manifest.exists():
            self.kept = json.loads(manifest.read_text(encoding="utf-8"))
        self.saved: dict[str, str] = {}
        # Downloaded, not recorded anywhere yet, waiting for the row that
        # names it to say which month it is for.
        self.pending: dict[str, bytes] = {}
        # Digests of the cards read off their pixels, so the rows they produce
        # can say they were read that way. Seeded by ``StoredTexts`` from the
        # rows already on the archive and added to whenever this run OCRs one:
        # a card whose bytes have not changed is served its stored text without
        # the reader running, so the fact has to outlive the run that found it.
        # Every card downloaded for the target being walked, as (url, digest),
        # whether or not it rendered. ``calls`` cannot answer this: it is
        # appended to after the render, and a card published as page images
        # raises there, which is precisely the card that has to be named. The
        # url is what lets a later run hand the kept bytes back to the
        # extractor. Cleared per target by the caller, beside ``calls``.
        self.seen: list[tuple[str, str]] = []

    async def render(
        self, variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        """The card's text, or what OCR reads off it when it carries none.

        Wraps the cache rather than replacing it: a card whose bytes the
        archive has already read is still served its stored text, OCR or not,
        and only a card the renderer refuses reaches the engine. The stored
        text is the row's own, so a card read by OCR once is not read again
        the next day.
        """
        digest = hashlib.sha256(payload).hexdigest()
        self.seen.append((url, digest))
        try:
            return await super().render(variant, url, payload, renderer)
        except CardNotReadableError as err:
            floor = err.min_chars or _MIN_TEXT_LAYER_CHARS
            text = await in_daemon_thread(lambda pdf: _ocr_text(pdf, floor), payload)
        self.rendered += 1
        self.fresh[(variant, digest)] = text
        self.calls.append((variant, url, digest, text))
        self.ocr[digest] = engine_version()
        return text

    def keep(self, digest: str, payload: bytes) -> None:
        if self.pdf_dir is None or digest in self.kept or digest in self.saved:
            return
        self.pending[digest] = payload

    def knows(self, digest: str) -> bool:
        """Whether this card is kept, or about to be: only then may a text
        that embeds it be folded down to a reference."""
        return digest in self.kept or digest in self.saved or digest in self.pending

    def file(self, month_id: str, digests: Iterable[str]) -> None:
        """Write the pending bytes a row read under that row's month."""
        if self.pdf_dir is None:
            return
        for digest in digests:
            payload = self.pending.pop(digest, None)
            if payload is None:
                continue
            rel = f"{_RELEASE_PREFIX}-{month_id}/{digest}.pdf"
            path = self.pdf_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            self.saved[digest] = rel

    def missing(self, row: dict[str, Any] | None) -> list[str]:
        """The PDFs a held row names that no upload has recorded: an upload
        that failed after the row was pushed. Nothing is missing where this
        run keeps no PDFs at all."""
        if row is None or self.pdf_dir is None:
            return []
        digests = (digest_of(s["pdf"]) for s in row.get("_sources", []) if "pdf" in s)
        return [d for d in digests if not self.knows(d)]

    def file_the_rest(self) -> None:
        """Bytes no row ever named, a card whose parse failed (Ecofix's page
        images), go under the month they were captured in: kept, findable
        by digest, just without a row to say what they are."""
        self.file(self.seen_month, list(self.pending))


class _KeptBody:
    """A kept card's body, streamed the way the readers read one."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield self._payload


class _KeptResponse:
    """The response shape the readers use, over bytes already in hand; a
    probe with nothing behind it answers 404.

    A kept card also answers the freshness headers a probe may ask for:
    Eneco's archive walks issue numbers with ``head_freshness_key`` and
    skips a candidate that carries neither an ETag nor a Last-Modified,
    so a bare 200 would still look like a missing card. The date is older
    than any card: EnergyVision's walk leaves out an upload made after its
    month closed in Brussels, and 1 January 2026, 01:00 there, left every
    row of December 2025 or before out of the upload it had read.
    """

    content_length = None
    charset = None
    history = ()

    def __init__(self, payload: bytes | None, etag: str = "") -> None:
        self.content = _KeptBody(payload or b"")
        self.status = 200 if payload is not None else 404
        self.headers: dict[str, str] = (
            {"ETag": f'"{etag}"', "Last-Modified": "Thu, 01 Jan 1970 00:00:00 GMT"}
            if payload is not None
            else {}
        )

    async def __aenter__(self) -> _KeptResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _ReplaySession:
    """What a replayed parse may fetch: nothing from a supplier.

    Every text the row read is seeded into the memo before the parse runs,
    so the readers never reach this session for those. The one request
    that can still arrive is a card the parser now wants read with another
    PDF reader (a variant the row has no text for, or every PDF under
    ``--rerender``), and that is served from the kept PDF: the local copy
    first, the cards releases otherwise, with a download kept on disk for
    the sibling rows that read the same card. A HEAD answers 200 for a
    kept card and 404 for anything else, so an extractor that probes
    candidate URLs before choosing one (Eneco's archive walks issue
    numbers) lands on the card the row was parsed from, and a GET for the
    kept card's file under another folder, upload or spelling answers 404
    the same way (the Brusol, EnergyVision, Mega and Bolt walks below). The cards the
    supplier's other rows of the month and the next month's rows read
    (``related``) are answered like the row's own, since a month can settle
    on the next card or be priced on another product's. Anything else is
    refused as a network error, which the readers wrap the way they wrap a
    real one, and the row is left as it was and reported.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        pdf_dir: Path | None,
        pdf_base_url: str | None,
        kept: dict[str, str] | None = None,
        *,
        cache: Path | None = None,
    ) -> None:
        self._session = session
        self._pdf_dir = pdf_dir
        self._pdf_base_url = pdf_base_url
        # digest -> release path, the manifest; where a kept card is served from.
        self._kept = kept or {}
        # url -> digest for the row being replayed.
        self.pdfs: dict[str, str] = {}
        # url -> digest for the cards its sibling and next month's rows read.
        self.related: dict[str, str] = {}
        # Where a download is kept for the sibling rows reading the same card,
        # a folder archive() removes at the end of the replay; None keeps none.
        self._cache = cache
        # Set when a kept card could not be downloaded, retries included, for
        # a reason that says nothing about the card: a network error, a 5xx,
        # a 429, a 408 or a 403. The row it was for is left as it was, and
        # archive() keeps the old parser stamp so the next run replays it
        # again rather than never.
        self.download_failed = False

    def get(self, url: str, **_kw: Any) -> Any:
        return self._get(url)

    def head(self, url: str, **_kw: Any) -> Any:
        return self._Pending(self._probe(url, earlier=True), self._digest(url) or "")

    def _digest(self, url: str) -> str | None:
        """The kept card answering ``url``: the row's own, else a related one."""
        return self.pdfs.get(url) or self.related.get(url)

    async def _probe(self, url: str, earlier: bool = False) -> bytes | None:
        held = self._digest(url) is not None
        return b"" if held or (earlier and self._earlier_version(url)) else None

    def _earlier_version(self, url: str) -> bool:
        """Whether ``url`` is a version of a card made before the one the row
        read, which the site still serves.

        Drupal files a card uploaded again as ``<name>_0.pdf``, then ``_1``,
        and keeps every earlier file. EnergyVision's archive path walks the
        uploads up with HEAD requests until one is missing, so a row that
        read ``_4`` was asked ``_0`` first, got a 404 and fell back to the
        plain name, which it does not hold: six rows stayed at the schema
        they were read under, five without their excise bands. Mega names a
        card by the day it came out and is asked for the one of the 1st
        before any later one, "Cosy0112" for a row that read "Cosy1112".
        """
        asked = _version(url)
        return asked is not None and any(
            held is not None and held[1] == asked[1] and held[0] > asked[0]
            for held in map(_version, self.pdfs)
        )

    async def _fetch(self, url: str) -> bytes:
        digest = self._digest(url)
        if digest is None:
            raise aiohttp.ClientConnectionError(f"offline replay has nothing for {url}")
        if self._pdf_dir is not None:
            local = next(self._pdf_dir.glob(f"*/{digest}.pdf"), None)
            if local is not None:
                return local.read_bytes()
        cached = None if self._cache is None else self._cache / f"{digest}.pdf"
        if cached is not None and cached.exists():
            return cached.read_bytes()
        path = self._kept.get(digest)
        if self._pdf_base_url is None or path is None:
            raise aiohttp.ClientConnectionError(f"no kept copy of {url} to replay from")
        # Retried like a live fetch: a re-render downloads every kept card,
        # and one blip among them used to hold the stamp and repeat the whole
        # re-render the next day.
        try:
            payload = await _fetch_with_retry(
                functools.partial(self._download, f"{self._pdf_base_url}/{path}", url),
                transient=is_transient_fetch_error,
            )
        except aiohttp.ClientConnectionError as err:
            # Still failing for a reason that says nothing about the card: the
            # stamp waits for the next run. A 404 says the card is not kept,
            # and waiting finds no more.
            if is_transient_fetch_error(str(err)):
                self.download_failed = True
            raise
        if cached is not None:
            cached.write_bytes(payload)
        return payload

    async def _download(self, source: str, url: str) -> bytes:
        """One attempt at a kept copy, failing in the words the shared
        transient test reads. A redirect is followed only where the fetches
        follow one (``checked_request``); a refused one is no network error,
        so it is not retried and does not hold the stamp, as a 404 does not."""
        try:
            async with checked_request(self._session, source, timeout=60) as resp:
                status = resp.status
                payload = await read_capped(resp, source) if status < 400 else b""
        except (aiohttp.ClientError, TimeoutError) as err:
            raise aiohttp.ClientConnectionError(
                f"network error fetching the kept copy of {url}: {err!r}"
            ) from err
        except ExtractorError as err:
            raise aiohttp.ClientConnectionError(
                f"the kept copy of {url}: {err}"
            ) from err
        if status >= 400:
            raise aiohttp.ClientConnectionError(
                f"HTTP {status} fetching the kept copy of {url}"
            )
        return payload

    class _Pending:
        """An awaitable-and-enterable stand-in for aiohttp's request context."""

        def __init__(self, fetch: Awaitable[bytes | None], etag: str = "") -> None:
            self._fetch = fetch
            self._etag = etag

        async def __aenter__(self) -> _KeptResponse:
            return _KeptResponse(await self._fetch, self._etag)

        async def __aexit__(self, *_exc: object) -> None:
            return None

    async def bytes_for(self, digest: str) -> bytes:
        """The kept card with this digest, wherever it is held."""
        self.pdfs.setdefault(f"card:{digest}", digest)
        return await self._fetch(f"card:{digest}")

    def _get(self, url: str) -> _Pending:
        if self._digest(url) is None and (
            _card_name(url) in {_card_name(read) for read in self.pdfs}
            or _respelled(url) in self.pdfs
        ):
            # The card the row was parsed from, asked for under another
            # folder or another spelling first: Brusol files each card under
            # the month it uploaded it and the extractor tries the month
            # before delivery first, EnergyVision corrects a card by uploading
            # it again under a name of its own, and Mega's walk asks "-Fixed"
            # before "-Fix". The site answered that one 404 and the walk moved
            # on; refusing it as a network error made the month unreplayable.
            # Bolt's Dutch edition of a professional card the row read in
            # French alone is the same case: a row captured before the Dutch
            # card was read is replayed on the French reading it was made on.
            return self._Pending(self._probe(url))
        return self._Pending(self._fetch(url), self._digest(url) or "")


# The number that tells the versions of one card apart in its name: Drupal's
# upload ("<name>_<n>.pdf"), and the day of the month Mega issued it on
# ("...-122026-Cosy1112.pdf", "...-122026-Smart1112-Fixed.pdf").
_VERSION_RES = (
    re.compile(r"(?P<card>.+_)(?P<version>\d+)(?P<rest>\.pdf)"),
    re.compile(r"(?P<card>.+-(\d\d)\d{4}-\D+)(?P<version>\d\d)(?P<rest>\2[-._].+)"),
)


def _version(url: str) -> tuple[int, tuple[str, str]] | None:
    """Which version of its card ``url`` names and the rest of its name, or
    None where the name tells no versions apart."""
    for pattern in _VERSION_RES:
        named = pattern.fullmatch(url)
        if named is not None:
            return int(named["version"]), (named["card"], named["rest"])
    return None


def _file_name(url: str) -> str:
    """The last path segment of ``url``, what a card is named by."""
    return urlsplit(url).path.rsplit("/", 1)[-1]


# What an upload of an EnergyVision card adds to its name: "_0", "_1" and so
# on for one uploaded again, after " PDF" on January 2026's GSVI3.
_UPLOAD_RE = re.compile(r"(EV-\d{4}-.+?)(?: PDF)?(?:_\d{1,2})?\.pdf")


def _card_name(url: str) -> str:
    """The card the file at ``url`` is an upload of: its name without what
    EnergyVision adds to one uploaded again, any other file's as it is."""
    name = _file_name(url)
    upload = _UPLOAD_RE.fullmatch(unquote(name))
    return name if upload is None else upload[1]


# File name parts a supplier publishes one card under in two forms. Mega's
# professional fixed cards went from "-Fixed.pdf" to "-Fix.pdf" in October
# 2026, and its walk asks for both, the old spelling first. Bolt publishes
# every card in French and Dutch, and a professional card's offer is read off
# the Dutch edition beside the French one.
_SPELLINGS = (("-Fixed.pdf", "-Fix.pdf"), ("_el_fr_", "_el_nl_"))


def _respelled(url: str) -> str | None:
    """``url`` under the other form of its file name, or None if it has no
    other."""
    for one, other in _SPELLINGS:
        for this, that in ((one, other), (other, one)):
            if this in url:
                return url.replace(this, that, 1)
    return None


def _parser_digest() -> str:
    """One digest over every source a parse depends on.

    The readers count as sources: a pypdf or pdfplumber release can lay a
    card out differently (a 6.16 against a 6.18 render gave different texts
    on 2026-09-13), so without the reader versions, the render code and the
    OCR engine in here a pin bump replayed nothing, and the new reader never
    ran on a card the walk no longer downloads.
    """
    root = ROOT / "custom_components" / "be_electricity_prices"
    digest = hashlib.sha256()
    for pattern in _PARSER_SOURCES:
        for path in sorted(root.glob(pattern)):
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(path.read_bytes())
    digest.update(f"{readers_line()} {engine_version()}".encode())
    return digest.hexdigest()


def _read_progress(path: Path, parser: str, rerender: bool) -> tuple[str, str] | None:
    """The last row a stopped replay under ``parser`` and ``rerender`` went
    through, or None: a progress file missing, unreadable or left by another
    parser or mode means starting over."""
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(held, dict):
        return None
    through = held.get("through")
    if (
        held.get("parser") != parser
        or held.get("rerender") is not rerender
        or not isinstance(through, list)
        or len(through) != 2
        or not all(isinstance(part, str) for part in through)
    ):
        return None
    return through[0], through[1]


def _read_stamp(stamp: Path, default: str) -> str:
    """The sources digest of the last replay. A fresh archive reads as
    replayed by this parser, so it does not start a replay by itself."""
    if not stamp.exists():
        return default
    return stamp.read_text(encoding="utf-8").split("\n")[0].strip()


def rerender_due(out: Path) -> bool:
    """Whether the next run replays the archive and renders kept cards afresh
    in it, their texts made by other text readers or render code than the
    installed ones; the workflow sizes that run's budget on the same answer.
    Only until the replay has run under these readers: a row it could not
    replay keeps its old texts, and must not hold every later run on the
    long budget. A card read off its pixels does not count: a new OCR engine
    reads only those again, a dozen, which the ordinary budget covers, and it
    is installed from a pinned commit, so moving the pin moves it.
    """
    parser = _parser_digest()
    if _read_stamp(out / _PARSER_STAMP, parser) == parser:
        return False
    readers = readers_line()
    for path in out.glob(f"{_ROWS}/*/*/*/????-??.json"):
        try:
            sources = json.loads(path.read_text(encoding="utf-8")).get("_sources", [])
        except ValueError:
            continue
        for source in sources:
            if (
                "pdf" in source
                and not source.get("ocr")
                and source.get("readers") != readers
            ):
                return True
    return False


def _month_id(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _release_month(path: str) -> str:
    """The month a release path was captured in, from its tag."""
    found = re.search(r"(\d{4}-\d{2})", path.split("/")[0])
    return found.group(1) if found else ""


def _months_before(today: date, months: int) -> str:
    """The month id ``months`` before ``today``'s month."""
    index = today.year * 12 + today.month - 1 - months
    return _month_id(index // 12, index % 12 + 1)


def _card_month(snap: SupplierSnapshot, today: date) -> str:
    """The month to file ``snap`` under: the one its label names, else today's."""
    named = label_month(snap.publication_label)
    if named is None:
        return _month_id(today.year, today.month)
    return _month_id(*named)


# The suppliers whose card stays in force, under the month it names, until
# another replaces it: Bolt's variable card of 22 June 2026, titled June, was
# current until version 13 on 1 August. Not every card with no end date is
# one: Ecopower publishes its card after its month, with the index that month
# realised, which bills no month after it.
_COPIED_SUPPLIERS = frozenset({"bolt"})


def _seen_in_force(
    ex: SupplierExtractor, contract: str, snap: SupplierSnapshot, seen_on: date
) -> str | None:
    """The month of ``seen_on`` where a card of ``_COPIED_SUPPLIERS`` with no
    end date names an earlier month, else None.

    Filed under the month it names alone, such a month holds no row, and
    once the card is replaced no supplier serves it, so the live
    card is filed under the month it was seen in as well, until a card naming
    that month comes. Not for a product
    withdrawn by then, whose last card bills every later month as it is.
    """
    if ex.id not in _COPIED_SUPPLIERS or snap.valid_until is not None:
        return None
    withdrawn = next((c.withdrawn for c in ex.contracts if c.id == contract), None)
    if withdrawn is not None and seen_on >= withdrawn:
        return None
    seen = _month_id(seen_on.year, seen_on.month)
    return seen if _card_month(snap, seen_on) < seen else None


def _named_month(row: dict[str, Any] | None) -> str | None:
    """The month a held row's card names, or None where it names none."""
    label = row.get("publication_label") if row is not None else None
    named = label_month(label) if isinstance(label, str) else None
    return _month_id(*named) if named is not None else None


def _another_card(
    read: Iterable[dict[str, str]], sources: Iterable[dict[str, str]]
) -> bool:
    """Whether the unreadable cards ``read`` name one ``sources`` do not.

    Such a card was current in the month, which is then not the earlier
    card's alone: a row :func:`_seen_in_force` filed there would bill the
    month on the card before it. It would also take the unreadable card out
    of unparsed.json, which drops an entry whose month has a row. So no such
    row is written, and one held goes.
    """
    held = {digest_of(s["pdf"]) for s in sources if s.get("pdf")}
    return any(digest_of(s["pdf"]) not in held for s in read if s.get("pdf"))


def _drop_seen_in_force(path: Path, read: list[dict[str, str]]) -> None:
    """Remove the row at ``path`` if :func:`_seen_in_force` filed it and
    :func:`_another_card`, unreadable, was current in its month."""
    row = _read_row(path)
    if (
        row is not None
        and copied_row(row, path.stem)
        and _another_card(read, row.get("_sources", []))
    ):
        path.unlink()


# A card handed over inside a document rather than downloaded on its own:
# OCTA+'s archive answers with {"TariffSheet":"data:application/pdf;base64,..."}.
# The bytes are kept as a release asset like any other card, so storing the
# base64 too is the same PDF a second time, a third larger for the encoding and
# incompressible with it. 150 such texts held 80,9 MB of the archive's 111,5.
# The envelope is what matters; the payload is folded to a reference and put
# back from the kept copy when a replay needs it.
_EMBEDDED_CARD = re.compile(r"(data:[\w/+.-]+;base64,)([A-Za-z0-9+/=]{512,})")
_CARD_REF = re.compile(r"\{\{card:([0-9a-f]{64})\}\}")


def _fold_embedded_cards(text: str, cards: _Cards) -> str:
    """Replace every embedded card this run keeps with a reference to it."""

    def fold(match: re.Match[str]) -> str:
        try:
            payload = base64.b64decode(match.group(2), validate=True)
        except (ValueError, binascii.Error):
            return match.group(0)
        digest = hashlib.sha256(payload).hexdigest()
        if not cards.knows(digest):
            # Nothing to put back from later, so keep it as it came.
            return match.group(0)
        return f"{match.group(1)}{{{{card:{digest}}}}}"

    return _EMBEDDED_CARD.sub(fold, text)


async def _unfold_embedded_cards(text: str, replay: _ReplaySession) -> str:
    """Put the kept cards back into a stored text, for a parse to read."""
    for digest in dict.fromkeys(_CARD_REF.findall(text)):
        payload = await replay.bytes_for(digest)
        text = text.replace(
            f"{{{{card:{digest}}}}}", base64.b64encode(payload).decode("ascii")
        )
    return text


def _source_entry(key: str, path: str, cards: _Cards) -> dict[str, str]:
    """Describe one memo entry: the PDF helpers key a rendered document as
    ``<variant>\\0<url>`` and a plain text fetch by its URL alone. A
    rendered document also names its PDF by digest when the bytes were
    seen; ``pdfs.json`` says where that digest lives."""
    variant, sep, url = key.partition("\0")
    if not sep:
        return {"url": key, "variant": "text", "text": path}
    entry = {"url": url, "variant": variant, "text": path}
    digest = cards.digest_for(url)
    if digest is not None:
        entry["pdf"] = digest
        _mark_reading(entry, cards)
    return entry


def _mark_reading(entry: dict[str, str], cards: _Cards) -> None:
    """Name what read a PDF source: the OCR engine, which is also how an
    installation learns that its card was read off an image, or the text
    readers and render code. A text is only ever stored as the installed
    ones made it, since one other readers made is neither served nor
    seeded."""
    engine = cards.ocr.get(entry["pdf"])
    if engine is not None:
        entry["ocr"] = engine
    else:
        entry["readers"] = readers_line()


def _sources_of(
    memo: _RecordingMemo, cards: _Cards, out: Path, seen_month: str
) -> list[dict[str, str]]:
    """Everything one parse read: the memo entries it touched, plus any card
    the render hook saw that never passed through the memo (a card handed
    over inside a JSON answer), each with its text stored and its digest."""
    sources = [
        _source_entry(
            key,
            _write_text(out, seen_month, _fold_embedded_cards(memo[key], cards)),
            cards,
        )
        for key in sorted(memo.touched)
    ]
    named = {(s["variant"], s["url"]) for s in sources}
    for variant, url, digest, text in cards.calls:
        if (variant, url) in named:
            continue
        named.add((variant, url))
        entry = {
            "url": url,
            "variant": variant,
            "text": _write_text(out, seen_month, text),
            "pdf": digest,
        }
        _mark_reading(entry, cards)
        sources.append(entry)
    return sorted(sources, key=_source_order)


def _source_order(source: dict[str, str]) -> tuple[bool, str, str]:
    """How a row lists its sources: the pages first, then the cards."""
    return source["variant"] != "text", source["variant"], source["url"]


def _write_text(out: Path, seen_month: str, text: str) -> str:
    """Store ``text`` once, content-addressed, and return its path in ``out``.

    With surrogatepass, as ``card_texts.read_text`` reads it back: pypdf
    decodes a font's ToUnicode map that way, so a card can read as half a
    surrogate pair, which strict UTF-8 refuses."""
    payload = text.encode("utf-8", "surrogatepass")
    rel = f"texts/{seen_month}/{hashlib.sha256(payload).hexdigest()}.txt"
    path = out / rel
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return rel


def _same_card(
    existing: dict[str, Any] | None,
    fresh: dict[str, Any],
    *,
    ignore_schema: bool = False,
) -> bool:
    """Whether two rows hold the same card.

    The timestamps are not the card, and neither is the path of a text a
    source was read from: a listing page that carries a nonce or a render
    that is not byte-stable gives a new text file every day while the parse,
    the URL, the reader variant and the PDF are all the same. What a source
    was and what it parsed to is what counts. ``ignore_schema`` also sets the
    schema stamp aside, which is how a replay tells a row it re-parsed from
    one it only restamped, and reads both rows back through the codec first:
    a bump that adds a field writes it at its default into every row, a key
    the row before it lacks, and each of those counted as re-parsed.
    """
    if existing is None:
        return False
    volatile = (*_VOLATILE_KEYS, "_schema_version") if ignore_schema else _VOLATILE_KEYS
    if ignore_schema:
        existing, fresh = _read_back(existing), _read_back(fresh)

    def settled(card: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in card.items() if k not in volatile}
        out["_sources"] = [
            {k: v for k, v in source.items() if k != "text"}
            for source in card.get("_sources", [])
        ]
        return out

    return settled(existing) == settled(fresh)


def _read_back(card: dict[str, Any]) -> dict[str, Any]:
    """A row as the codec reads it back and writes it today, a missing field
    filled with its default, beside the archive's own keys. A row the codec
    no longer reads is left as it stands."""
    try:
        snap = _snapshot_from_dict(card, min_schema_version=0)
    except (KeyError, TypeError, ValueError):
        return card
    out: dict[str, Any] = json.loads(
        json_dumps(_snapshot_to_dict(snap, datetime(1970, 1, 1, tzinfo=UTC)))
    )
    return {**card, **out}


def _write_card(
    out: Path,
    supplier: str,
    contract: str,
    region: str,
    month_id: str,
    snap: SupplierSnapshot,
    sources: list[dict[str, str]],
    now: datetime,
    via: str,
    seen_on: date | None = None,
    worked_out: str | None = None,
) -> bool:
    """Write the card's month file; True when the file changed.

    The dict is what the integration's own Store persists for a month row,
    round-tripped through Home Assistant's encoder so the file holds exactly
    the types ``_snapshot_from_dict`` reads back, then laid out one key per
    line so a day's diff on the archive is readable. ``via`` records which
    path produced it, ``live`` (today's card, filed by its label) or
    ``archive`` (the supplier's own archive, filed by the month asked for).
    A replay passes the day the row was first captured as ``seen_on``.
    ``worked_out`` names the quarter of a row settled on indices worked out
    rather than printed (``_WORKED_OUT``).

    A card read off its pixels is marked on the SOURCE that names it, by
    ``_source_entry``, not on the row: a row can read two documents and only
    one of them need be the unreadable one. The row carried a derived copy as
    ``_ocr`` and nothing kept it in step, so it is gone; readers ask the
    sources.

    Raises on a value holding half a surrogate pair, read off a card's text,
    or a figure out of its unit's bounds (see ``_UNWRITABLE``), before the
    file is opened, so the row held there stays whole.
    """
    _check_figures(snap)
    today = seen_on or now.astimezone(_BRUSSELS).date()
    card: dict[str, Any] = json.loads(json_dumps(_snapshot_to_dict(snap, now)))
    card["_seen_on"] = today.isoformat()
    card["_sources"] = sources
    card["_via"] = via
    if worked_out is not None:
        card[_WORKED_OUT] = worked_out
    path = out / _ROWS / supplier / contract / region / f"{month_id}.json"
    existing = _read_row(path)
    if _same_card(existing, card):
        return False
    text = json.dumps(card, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    payload = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return True


# What a row no installation could read raises: half a surrogate pair is
# refused by Home Assistant's encoder in a parsed field and by UTF-8 in a
# source, and an installation reads the row as UTF-8. A figure out of its
# unit's bounds (snapshot_figures.py) raises ValueError, since an
# installation refuses the row whole: a misread card is not archived. The
# walk and the backfill name its card in unparsed.json (_name_misread) as
# they name one whose parse raised, so a parser fix still reaches it.
_UNWRITABLE = (TypeError, UnicodeEncodeError, ValueError)


def _stored(lines: list[str], label: str, write: Callable[[], bool]) -> bool | None:
    """``write()``, or None when its row cannot be written, which is that
    card's failure alone and is noted in ``lines``."""
    try:
        return write()
    except _UNWRITABLE as err:
        lines.append(f"{label}: {type(err).__name__}: {err}")
        return None


def _awaits_settlement(row: dict[str, Any] | None, in_place: bool = False) -> bool:
    """Whether a held row of a closed month is still the live estimate.

    A card indexed on its own month prints last month's index while it runs,
    and the supplier settles the month on the card after it. A row the walk
    caught live holds the printed estimate, and the integration reads this
    archive first for a closed month, so until the row is replaced by what the
    supplier's own archive answers for it every installation bills that
    estimate. A row that no longer decodes is left to the replay. Only a
    supplier flagged ``settles_on_next_card`` is asked again about such a
    row; the backfill checks that before calling this.

    ``in_place`` is a supplier that settles the row it holds rather than
    replacing it (``settle_month``): any row of its, live or from its archive,
    waits until its month-indexed legs carry the index they settled at.
    """
    if row is None or (not in_place and row.get("_via", "live") != "live"):
        return False
    snap = _decoded_row(row)
    if snap is None:
        return False
    return _settles_after_its_month(snap) and not (in_place and is_settled(snap))


def _settled_row(row: dict[str, Any]) -> bool:
    """Whether a held row carries an index its month settled at, on any leg:
    one settled on its energy alone, its feed-in card lagging, is no more the
    estimate than one settled whole. A row that no longer decodes is left to
    the replay."""
    snap = _decoded_row(row)
    return snap is not None and any(
        getattr(leg, "index_realised", None) is not None
        for leg in (snap.energy, snap.injection)
    )


def _decoded_row(row: dict[str, Any]) -> SupplierSnapshot | None:
    """A held row as the codec reads it, or None when it no longer does."""
    try:
        return _snapshot_from_dict(row, min_schema_version=0)
    except (KeyError, TypeError, ValueError):
        return None


def _read_row(path: Path) -> dict[str, Any] | None:
    """A stored row, or None when there is none or it does not parse."""
    if not path.exists():
        return None
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def _prune(out: Path, keep_months: int, today: date) -> int:
    """Remove months more than ``keep_months`` before today's; count them.

    A product's newest row stays whatever its month: a withdrawn product's
    last card is what its households are still billed on, and Goedkope
    stroom has only its September 2025 row, which the cutoff reaches in
    October 2028. A product still sold has a newer row anyway.

    Only the rows go by their month. A text is filed under the month it was
    stored in, which is the month before for a card published ahead of its
    own (EBEM's October 2026 rows read texts kept under September), so pruning
    the text directories on the same cutoff took texts a kept row still names,
    and that row could no longer be replayed after a parser change. The texts
    of the rows removed here are left to ``_drop_unnamed_texts``.

    A PDF goes by the month of its release unless a kept row or a card on
    the unparsed sheet still names it: an unchanged card is uploaded once,
    under the month it was first captured in, and every later month's row
    names that copy. The workflow keeps any release pdfs.json still lists.
    """
    cutoff = _months_before(today, keep_months)
    removed = 0
    rows = sorted(out.glob(f"{_ROWS}/*/*/*/????-??.json"))
    # Sorted, so each directory's last row is its newest month.
    newest = {path.parent: path for path in rows}
    for path in rows:
        if path.stem < cutoff and newest[path.parent] != path:
            path.unlink()
            removed += 1
    # Deepest first, so a contract directory emptied above goes too.
    for folder in sorted(
        (p for p in out.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)
    ):
        if not any(folder.iterdir()):
            folder.rmdir()
    manifest = out / _MANIFEST
    sources = _named_sources(out)
    if manifest.exists() and sources is not None:
        kept = json.loads(manifest.read_text(encoding="utf-8"))
        named = {digest_of(s["pdf"]) for s in sources if isinstance(s.get("pdf"), str)}
        named.update(
            digest_of(s["pdf"])
            for value in _read_unparsed(out).values()
            for s in _as_sources(value)
            if s.get("pdf")
        )
        # A release path is <prefix>-<YYYY-MM>[-n]/<digest>.pdf; the workflow
        # deletes the release itself on the same cutoff.
        current = {
            d: p for d, p in kept.items() if _release_month(p) >= cutoff or d in named
        }
        if len(current) != len(kept):
            removed += len(kept) - len(current)
            manifest.write_text(
                json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8"
            )
    return removed


def _named_sources(out: Path) -> list[dict[str, Any]] | None:
    """Every source the stored rows name, or None when a row cannot be
    read: such a row could be naming anything, so nothing may go."""
    sources: list[dict[str, Any]] = []
    for path in out.glob(f"{_ROWS}/*/*/*/????-??.json"):
        row = _read_row(path)
        if row is None:
            return None
        sources.extend(s for s in row.get("_sources", []) if isinstance(s, dict))
    return sources


def _drop_unnamed_texts(out: Path) -> int:
    """Remove every stored text that no row or unparsed entry names; count
    them.

    Everything that reads a text reaches it through a row's sources, or the
    unparsed sheet's for a misread card's pages (``_name_misread``), so one
    neither names is dead weight. Two things leave them behind: a listing
    page that carries a nonce is stored under a new digest every day while
    the unchanged row keeps naming the first one, and a row rewritten on a
    new text leaves its old one. On 22 September 2026 they were 84 of the
    1732 texts, 10,2 MB of 29,3, and every shallow clone of the store carried
    them.

    A row that cannot be read could be naming anything, so then nothing goes.
    """
    sources = _named_sources(out)
    if sources is None:
        return 0
    sources += (s for value in _read_unparsed(out).values() for s in _as_sources(value))
    named = {s["text"] for s in sources if isinstance(s.get("text"), str)}
    removed = 0
    for text in out.glob("texts/????-??/*.txt"):
        if f"texts/{text.parent.name}/{text.name}" not in named:
            text.unlink()
            removed += 1
    for folder in out.glob("texts/????-??"):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    return removed


@dataclass
class _Held:
    """One stored month, as the coverage table needs it."""

    via: str
    digests: list[str]
    page: str | None
    # None for a card the archive holds but could not parse: there is no row.
    path: str | None
    # The month a copy's card names (copied_row), for a copy.
    copy_of: str | None = None


def _kept_rows(
    out: Path,
) -> tuple[dict[str, dict[tuple[str, str], dict[str, _Held]]], dict[str, str]]:
    """Every row on disk, by supplier, contract and region, then month: how
    it was captured, the digests of the PDFs it read, its own card first, the
    first page it read and its own path; and the manifest."""
    held: dict[str, dict[tuple[str, str], dict[str, _Held]]] = {}
    for path in sorted(out.glob(f"{_ROWS}/*/*/*/????-??.json")):
        supplier, contract, region = path.parts[-4], path.parts[-3], path.parts[-2]
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        sources = row.get("_sources", [])
        pages = [s["text"] for s in sources if s.get("variant") == "text"]
        # The next month's card a row settled on, or its feed-in sheet, can
        # sort before the card the row is for.
        own = row.get("source_url")
        cards = sorted(sources, key=lambda s: s.get("url") != own)
        held.setdefault(supplier, {}).setdefault((contract, region), {})[path.stem] = (
            _Held(
                row.get("_via", "live"),
                [digest_of(s["pdf"]) for s in cards if "pdf" in s],
                pages[0] if pages else None,
                path.relative_to(out).as_posix(),
                _named_month(row) if copied_row(row, path.stem) else None,
            )
        )
    manifest = out / _MANIFEST
    kept: dict[str, str] = (
        json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    )
    return held, kept


def _pdf_link(
    digest: str, kept: dict[str, str], pdf_base_url: str | None
) -> str | None:
    """Where a person can download this PDF, once it has been uploaded."""
    path = kept.get(digest)
    if path is None or pdf_base_url is None:
        return None
    return f"{pdf_base_url}/{path}"


def _link(label: str, base: str | None, rel: str) -> str:
    """A link into the archive, or the bare label with nowhere to link to."""
    return f"[{label}]({base}/{rel})" if base else label


def _cell(
    held: _Held | None,
    kept: dict[str, str],
    pdf_base_url: str | None,
    archive_base_url: str | None,
) -> str:
    """What a month links to: the card when one was read (once it is
    uploaded), the page it was parsed from otherwise, and the JSON the
    parse produced; a mirrored month says so."""
    if held is None:
        return ""
    if held.digests:
        link = _pdf_link(held.digests[0], kept, pdf_base_url)
        parts = [f"[pdf]({link})" if link else "pdf"]
    elif held.page is not None:
        parts = [_link("page", archive_base_url, held.page)]
    else:
        parts = []
    if held.path is None:
        parts.append("(not parsed)")
        return " ".join(parts)
    parts.append(_link("json", archive_base_url, held.path))
    if held.via == "archive":
        parts.append("(mirror)")
    if held.copy_of is not None:
        parts.append(f"(copy of {held.copy_of})")
    return " ".join(parts)


def _unparsed_key(supplier: str, contract: str, region: str, month: str) -> str:
    return f"{supplier}/{contract}/{region}/{month}"


def _cards_read(cards: _Cards, memo: _RecordingMemo) -> dict[str, str]:
    """The digest of every card this target read, by url: downloaded for it,
    or served from the memo, as a card two regions share is."""
    read = {
        url: cards.digests[url]
        for url in (key.partition("\0")[2] for key in memo.touched)
        if url in cards.digests
    }
    return {**read, **dict(cards.seen)}


def _unparsed_sources(read: Mapping[str, str]) -> list[dict[str, str]]:
    """The cards ``read``, digests by url, shaped like a row's ``_sources``.

    The url is the half that matters later: it is what lets a retry hand the
    kept bytes back to the extractor, which asks for a card by url and
    cannot be told to want a digest.
    """
    return [{"url": url, "pdf": digest} for url, digest in sorted(read.items())]


def _name_misread(
    unreadable: dict[str, list[dict[str, str]]],
    key: str,
    sources: list[dict[str, str]],
    *,
    archive: bool = False,
) -> None:
    """Name under ``key`` what a row ``_stored`` refused was read from, as a
    card whose parse raised is named, so a parser fix still reaches a
    misread card. The cards are taken from the row's sources rather than the
    downloads, since a card two products share is downloaded for the first
    one alone, and the pages the row found them on are named with their
    stored texts, which the retry reads them from (``_retry_unparsed``).

    A past month's card the backfill read off the supplier's archive is
    marked so instead, as ``_name_refused`` marks one: the backfill asks that
    archive again while the month has no row and lies within its depth
    (``_backfill_depth``), and the retry, which reads the live card, leaves
    it alone."""
    read = {
        s["url"]: digest_of(s["pdf"]) for s in sources if s.get("url") and s.get("pdf")
    }
    named: list[dict[str, str]] = [
        {"url": url, "pdf": pdf} for url, pdf in sorted(read.items())
    ]
    if archive:
        named = [{**source, "via": "archive"} for source in named]
    else:
        named += [
            {"url": s["url"], "variant": "text", "text": s["text"]}
            for s in sources
            if s.get("variant") == "text" and s.get("url") and s.get("text")
        ]
    if named:
        unreadable[key] = named


def _name_refused(
    cards: _Cards,
    refused: dict[str, list[dict[str, str]]],
    unreadable: dict[str, list[dict[str, str]]],
) -> None:
    """Name the cards a past month's fetch refused, under the month asked.

    A reader answers None for a month whose card it downloaded and would not
    read, so that the month cache does not retry it every hour, and no error
    reaches the walk. Belvus's cards up to August 2026 went that way: kept,
    uploaded under the month of the run, and named by no row or cell.

    Only the bytes no row names are taken: a fetch that read another month's
    card on its way to None has that card named by its own row. A card not
    uploaded yet goes under the month asked, the first that asked for it,
    and each is marked as coming from the supplier's archive, which the
    backfill asks again while the month has no row and the archive covers
    it, so ``_retry_unparsed`` leaves it alone.
    """
    if not refused:
        return
    held, _kept = _kept_rows(cards.out)
    named = {
        digest
        for by_month in held.values()
        for months in by_month.values()
        for row in months.values()
        for digest in row.digests
    }
    for key, sources in sorted(refused.items()):
        left = [
            {**source, "via": "archive"}
            for source in sources
            if source["pdf"] not in named
        ]
        if not left or key in unreadable:
            continue
        unreadable[key] = left
        named.update(source["pdf"] for source in left)
        cards.file(key.rsplit("/", 1)[1], [source["pdf"] for source in left])


def _read_unparsed(out: Path) -> dict[str, list[Any]]:
    """What earlier runs recorded as downloaded but unreadable."""
    path = out / _UNPARSED
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _as_sources(value: list[Any]) -> list[dict[str, str]]:
    """One entry's cards. The first version of this file held bare digests,
    which name the bytes but not where they came from; those are kept as they
    are and simply cannot be retried."""
    return [
        {"pdf": item} if isinstance(item, str) else item
        for item in value
        if isinstance(item, str | dict)
    ]


def _write_unparsed(
    out: Path, seen: dict[str, list[dict[str, str]]], keep_months: int, today: date
) -> None:
    """Merge this run's unreadable cards into the store and drop what no
    longer belongs there.

    Merged rather than replaced, so a run over one supplier does not forget
    the others; an entry whose month now has a row is dropped, so a card
    that starts parsing leaves by itself, and so is one whose cards a row the
    walk filed for the same contract and region reads, which is a card filed
    under the month it names rather than the one it was captured in. A row
    the backfill settled does not count: Trevion settles a month off the
    index alone on the next card, a card whose own month may still not
    parse. The retention window is the same one the rows are pruned on.
    """
    known = {key: _as_sources(value) for key, value in _read_unparsed(out).items()}
    known.update(seen)
    held, _kept = _kept_rows(out)
    cutoff = _months_before(today, keep_months)
    entries: dict[str, list[dict[str, str]]] = {}
    for key, digests in known.items():
        parts = key.split("/")
        if len(parts) != 4:
            continue
        supplier, contract, region, month = parts
        if month < cutoff:
            continue
        rows = held.get(supplier, {}).get((contract, region), {})
        if month in rows:
            continue
        sources = _as_sources(digests)
        read = {d for row in rows.values() if row.via == "live" for d in row.digests}
        # By its cards: the pages a misread card was found on are another
        # month's too.
        pdfs = [s for s in sources if s.get("pdf")]
        if pdfs and all(digest_of(s["pdf"]) in read for s in pdfs):
            continue
        entries[key] = sorted(sources, key=lambda s: s.get("url", ""))
    path = out / _UNPARSED
    if not entries:
        path.unlink(missing_ok=True)
        return
    path.write_text(
        json.dumps(dict(sorted(entries.items())), indent=2) + "\n", encoding="utf-8"
    )


def _write_coverage(
    out: Path, pdf_base_url: str | None = None, archive_base_url: str | None = None
) -> None:
    """Rewrite the coverage sheets from the rows on disk: one per supplier
    under ``coverage/`` and an index naming them.

    Deterministic in their order, so a day that changed nothing rewrites
    them to the same bytes and the archive gets no commit for it. A sheet
    whose supplier has no rows any more is removed.
    """
    held, kept = _kept_rows(out)
    for key, value in _read_unparsed(out).items():
        supplier, contract, region, month = key.split("/")
        by_month = held.setdefault(supplier, {}).setdefault((contract, region), {})
        pdfs = [s["pdf"] for s in _as_sources(value) if s.get("pdf")]
        by_month.setdefault(month, _Held("live", pdfs, None, None))
    folder = out / _COVERAGE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    index = [
        "# Coverage",
        "",
        "One sheet per supplier, each a table with a row per contract and region and a",
        "column per month the archive holds.",
        *_LEGEND,
        "",
    ]
    for supplier in sorted(held):
        rows = held[supplier]
        months = sorted({m for have in rows.values() for m in have})
        lines = [
            f"# {supplier}",
            "",
            "One row per contract and region, one column per month the archive holds.",
            *_LEGEND,
            "",
            "| contract | region | " + " | ".join(months) + " |",
            "| --- | --- | " + " | ".join("---" for _ in months) + " |",
        ]
        for (contract, region), have in sorted(rows.items()):
            cells = [
                _cell(have.get(m), kept, pdf_base_url, archive_base_url) for m in months
            ]
            lines.append(f"| {contract} | {region} | " + " | ".join(cells) + " |")
        lines.append("")
        (folder / f"{supplier}.md").write_text("\n".join(lines), encoding="utf-8")
        index.append(
            f"- [{supplier}]({_COVERAGE_DIR}/{supplier}.md): {len(rows)} rows,"
            f" {months[0]} to {months[-1]}"
        )
    for stale in folder.glob("*.md"):
        if stale.stem not in held:
            stale.unlink()
    index.append("")
    (out / _COVERAGE).write_text("\n".join(index), encoding="utf-8")


# How many suppliers have to state one rate for a month, none stating another,
# before it is the month's rate (vat_rates.py reads the result).
_VAT_AGREEING = 3


def _vat_consensus(stated: dict[str, set[float]]) -> dict[str, Any]:
    """One month's entry from ``{supplier: rates its cards state}``.

    ``rate`` only when at least ``_VAT_AGREEING`` suppliers state one rate and
    none states another, one of which may be the same supplier stating two.
    A disagreement is written out as ``disputed``, a single rate stated by too
    few as ``too_few``: an installation reads neither and keeps the last month
    that agreed.
    """
    by_rate: dict[float, list[str]] = {}
    for supplier, rates in stated.items():
        for rate in rates:
            by_rate.setdefault(rate, []).append(supplier)
    listed = {f"{rate:g}": sorted(names) for rate, names in sorted(by_rate.items())}
    if len(by_rate) > 1:
        return {"disputed": listed}
    ((rate, names),) = by_rate.items()
    if len(names) < _VAT_AGREEING:
        return {"too_few": listed}
    return {"rate": rate, "suppliers": sorted(names)}


def _write_vat(out: Path) -> None:
    """``vat.json``: the VAT rate the cards of each month agree on.

    Built from the rows on disk, each carrying the rate its card states
    (``taxes.card_vat_rate``), per card month: ``residential`` from the
    residential contracts, ``standard`` from the professional ones. A row whose
    card states none adds nothing. Deterministic, so a day that changed
    nothing rewrites the same bytes.
    """
    stated: dict[str, dict[str, dict[str, set[float]]]] = {
        "residential": {},
        "standard": {},
    }
    for path in sorted(out.glob(f"{_ROWS}/*/*/*/????-??.json")):
        row = _read_row(path)
        if copied_row(row, path.stem):
            # The card of an earlier month, which states that month's rate.
            continue
        rate = (row or {}).get("taxes", {}).get("card_vat_rate")
        if not isinstance(rate, (int, float)):
            continue
        supplier, contract = path.parts[-4], path.parts[-3]
        kind = "standard" if is_professional(supplier, contract) else "residential"
        stated[kind].setdefault(path.stem, {}).setdefault(supplier, set()).add(
            round(float(rate), 4)
        )
    table = {
        kind: {month: _vat_consensus(by) for month, by in sorted(months.items())}
        for kind, months in stated.items()
    }
    (out / _VAT).write_text(
        json.dumps(table, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )


def _write_law(out: Path, today: date) -> int:
    """``law.json``: what the integration bills each month on from the excise
    law, from the first month it does up to this one, and the Flemish energy
    fund of a connection nobody is domiciled at, by year. Returns the months
    held.

    Justel's consolidated text prints only the wording in force, so a month
    the integration still bills from the law, as it reads it now
    (excise_law.py), is written again, rate by rate, and one it no longer
    does keeps what was written, which is what an installation reads for it
    (law_archive.py). Deterministic, so a day that changed nothing rewrites
    the same bytes.
    """
    path = out / _LAW
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = None
    section = held.get("residential") if isinstance(held, dict) else None
    months: dict[str, Any] = dict(section) if isinstance(section, dict) else {}
    year, month = excise_law.FIRST_MONTH.year, excise_law.FIRST_MONTH.month
    while (year, month) <= (today.year, today.month):
        delivery = date(year, month, 1)
        entry = {
            kind: rate
            for kind, rate in (
                (excise_law.STANDARD, excise_law.standard_excise(delivery)),
                (excise_law.PROTECTED, excise_law.protected_excise(delivery)),
            )
            if rate is not None
        }
        if entry:
            label = _month_id(year, month)
            kept = months.get(label)
            months[label] = {**(kept if isinstance(kept, dict) else {}), **entry}
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    table: dict[str, Any] = {"residential": dict(sorted(months.items()))}
    # Every year the page gave, a year it gives again written again and one
    # it no longer gives kept (energy_fund.py).
    kept_fund = held.get(energy_fund.ARCHIVE_KEY) if isinstance(held, dict) else None
    fund = {
        **(kept_fund if isinstance(kept_fund, dict) else {}),
        **energy_fund.held_table(),
    }
    if fund:
        table[energy_fund.ARCHIVE_KEY] = dict(sorted(fund.items()))
    path.write_text(
        json.dumps(table, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return len(months)


async def _network_months(
    session: Any, today: date, sleep: Callable[[float], Any] = asyncio.sleep
) -> dict[str, dict[str, dict[str, float | None]]]:
    """What each regulator's sheet gives a custom entry for every month of
    last year and of this one up to this month, by month and DSO key: the
    overlay fields the integration bills, excluding VAT, off the sheet of the
    month's own year (``overlay_fields``), read with the integration's
    readers and fetched the way a card is. A sheet that cannot be read gives
    none of its months, a Walloon operator's month needs both its grid and
    the transport grid, the year before's standing in as it does for an
    installation while the year's is not listed, and a CWaPE grid is read from
    2026 only, the first year of the structure the reader knows."""
    out: dict[str, dict[str, dict[str, float | None]]] = {}

    async def read(what: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await _fetch_card(fetch, sleep)
        except Exception as err:  # one sheet must not stop the others
            print(f"{what} could not be read: {type(err).__name__}: {err}")
            return None

    def put(day: date, dso: str, fields: dict[str, float | None]) -> None:
        # To the seventh decimal the regulators publish at, so a sum the
        # reader made reads as the tariff rather than 108.38000000000001.
        if fields:
            out.setdefault(_month_id(day.year, day.month), {})[dso] = {
                field: None if value is None else round(value, 7)
                for field, value in fields.items()
            }

    documents = await read(
        "the CWaPE's listing", functools.partial(cwape.read_listing, session)
    )
    earlier: list[Any] = []
    for year in (today.year - 1, today.year):
        last = today.month if year == today.year else 12
        days = [date(year, month, 1) for month in range(1, last + 1)]
        for dso, area in sorted(fluvius._AREA_SLUGS.items()):
            terms = await read(
                f"Fluvius's {year} sheet for {area}",
                functools.partial(fluvius.read_area_terms, session, year, area),
            )
            for day in days if terms is not None else ():
                put(day, dso, terms.overlay_fields())
        network = await read(
            f"Brugel's {year} sheet",
            functools.partial(brugel.read_network_terms, session, year),
        )
        for dso in sorted(BRUSSELS_DSO_KEYS) if network is not None else ():
            for day in days:
                put(day, dso, network.overlay_fields())
        if documents is None or year < cwape.FIRST_YEAR:
            continue
        transports = await read(
            f"the CWaPE's {year} transport grid",
            functools.partial(cwape.read_transports, session, documents, year),
        )
        # The year before's stands in where the year's do not cover a month,
        # as cwape.cached_network has it, while the listing has no transport
        # grid for the year: a read that failed, or a grid listed that does
        # not read, keeps the months written.
        held = list(transports or ())
        if (
            earlier
            and transports is not None
            and not cwape._transport_documents(documents, year)
        ):
            held += earlier
        earlier = list(transports or ())
        for dso in sorted(cwape._OPERATORS):
            grids = await read(
                f"the CWaPE's {year} grid for {dso}",
                functools.partial(cwape.read_grids, session, documents, year, dso),
            )
            # A month is written off both grids or not at all: one written
            # off either alone lost the other's figures, which an
            # installation then read as the whole month.
            for day in days:
                grid = cwape.valid_on(grids or (), day)
                transport = cwape.valid_on(held, day)
                if grid is not None and transport is not None:
                    put(day, dso, grid.overlay_fields() | transport.overlay_fields())
    return out


def _write_network(
    out: Path,
    read: Mapping[str, Mapping[str, Mapping[str, float | None]]],
    today: date,
    keep_months: int = _KEEP_MONTHS,
) -> int:
    """``network.json``: what each regulator's sheet gives a custom entry,
    by month and DSO key (:func:`_network_months`). Returns the months held.

    A DSO's month read today is written again, one not read keeps what was
    written, which is what an installation reads for a month its own
    reading does not cover (network_archive.py), and a month more than
    ``keep_months`` before this one goes, as the rows do. Deterministic, so a
    day that changed nothing rewrites the same bytes.
    """
    path = out / _NETWORK
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = None
    section = held.get("months") if isinstance(held, dict) else None
    months: dict[str, dict[str, Any]] = {
        str(label): dict(dsos)
        for label, dsos in (section.items() if isinstance(section, dict) else ())
        if isinstance(dsos, dict)
    }
    for label, dsos in read.items():
        months[label] = {**months.get(label, {}), **dsos}
    cutoff = _months_before(today, keep_months)
    table = {
        "months": {label: months[label] for label in sorted(months) if label >= cutoff}
    }
    path.write_text(
        json.dumps(table, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return len(table["months"])


def _write_listings(
    out: Path, pdf_base_url: str | None = None, archive_base_url: str | None = None
) -> None:
    """The coverage sheets and the VAT table, rewritten when out of date. The
    index of PDFs by release that earlier versions wrote is removed, the
    coverage sheets having taken it over; the README beside them is the
    workflow's."""
    _write_coverage(out, pdf_base_url, archive_base_url)
    _write_vat(out)
    (out / "pdfs.md").unlink(missing_ok=True)


def _transient(err: BaseException) -> bool:
    return isinstance(err, TimeoutError) or is_transient_fetch_error(str(err))


def _ocr_failure(cards: _Cards, memo: _RecordingMemo, err: BaseException) -> bool:
    """Whether a failed fetch is the OCR engine's: it could not read the
    card, or what it read of the card failed the parse. The reading may have
    been made for this fetch or served from the memo, as a card two regions
    share is."""
    if isinstance(err, CardNotReadableError):
        return True
    if _transient(err):
        return False
    return any(digest in cards.ocr for digest in _cards_read(cards, memo).values())


async def _settle_held(
    settle: MonthSettler,
    fetch_for_month: ArchivedSnapshotFetcher | None,
    session: Any,
    contract: str,
    region: str,
    first: date,
    held: dict[str, Any] | None,
) -> SupplierSnapshot | None:
    """A month settled in place: the row held for it, or what the supplier's
    archive answers where none is held, re-priced on the index its next card
    names."""
    snap: SupplierSnapshot | None
    if held is not None:
        snap = _snapshot_from_dict(held, min_schema_version=0)
    elif fetch_for_month is not None:
        snap = await fetch_for_month(session, contract, region, first)
    else:
        return None
    if snap is None or not _settles_after_its_month(snap):
        return snap
    return await settle(session, contract, region, first, snap)


@dataclass
class _WorkedOut:
    """What the closed quarters settled at, each worked out once a run, or
    None where it could not be, which leaves its rows for the next run."""

    session: Any
    sleep: Callable[[float], Any]
    held: dict[date, bolt_quarter.QuarterIndices | None] = field(default_factory=dict)

    async def settled(
        self, contract: str, region: str, month: date, snap: SupplierSnapshot
    ) -> SupplierSnapshot | None:
        """``snap``, a month its next card settles nothing of, on its quarter's
        indices where that card prints none, else None."""
        try:
            if is_settled(snap) or not await bolt_quarter.prints_no_indices(
                self.session, contract, region, month
            ):
                return None
        except ExtractorError:
            return None
        start = bolt_quarter.quarter_start(month)
        if start not in self.held:
            self.held[start] = await self._indices(start)
        indices = self.held[start]
        if indices is None:
            return None
        settled = bolt_quarter.settled_on(snap, region, indices)
        return replace(settled, provisional=False) if is_settled(settled) else None

    async def _indices(self, start: date) -> bolt_quarter.QuarterIndices | None:
        quarter = bolt_quarter.quarter_name(start)
        try:
            found = await _fetch_card(
                functools.partial(bolt_quarter.work_out, self.session, start),
                self.sleep,
            )
        except Exception as err:  # the rows keep what they hold
            print(f"{quarter} could not be worked out: {type(err).__name__}: {err}")
            return None
        print(f"no card prints the indices of {quarter}, worked out at {found}")
        return found


def _forget_earlier_reads() -> None:
    """Forget what a provider keeps of a read made earlier in the run, so
    each card reads again, and its row names, every source it is priced on.

    Frank's subscriptions of the cards a waiver names (``frank._NAMED_FEES``):
    a row read after that card would name neither its query nor the card,
    and every run that replayed the rows rewrote Frank's JN cards of
    November 2026 with two sources of their four.

    Fluvius's area sheets, which Wase Wind's network is read off, and the
    listing they are found from (``fluvius._area``, ``fluvius._listing``):
    only the first Wase Wind card of a run named the listing and the area
    pages, a replay after the walk named none, and Vol dynamisch's row of
    November 2026 went from eleven sources to two and back on alternate
    runs. The memo keeps the workbooks as well (``fluvius._fetch_workbook``),
    so each card reads them again with no download and a replay reads the
    row's own. A failure is forgotten too: kept under one row's capture day,
    it stood for a later read on another."""
    frank._NAMED_FEES.clear()
    fluvius._area.clear()
    fluvius._area_failed_at.clear()
    fluvius._listing = None


async def _fetch_card[T](
    fetch: Callable[[], Awaitable[T]],
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> T:
    """One card, or the law's article, retrying the transient failures the
    live check retries.

    ``fetch`` builds a fresh awaitable per attempt, since one can only be
    awaited once.
    """
    for attempt in range(_ATTEMPTS):
        try:
            return await asyncio.wait_for(fetch(), _CARD_TIMEOUT_S)
        except Exception as err:
            if attempt == _ATTEMPTS - 1 or not _transient(err):
                raise
            await sleep(_RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S) - 1)])
    raise AssertionError("unreachable")


async def _published(
    extractor: SupplierExtractor, session: Any, contract: str, region: str
) -> SupplierSnapshot:
    """The live card, kept where ``fetch`` refuses it as short of an area.

    The integration refuses it as its live card (``require_every_area``),
    since an entry on the missing area would have no network figures. It is
    still the card the supplier published for its month: the integration
    bills a closed month on it, taking the missing area from another card of
    its year, and passes it over where it would stand in for an entry's own
    card. Ecofix keeps no archive of its own, so this is the only copy.
    """
    try:
        return await extractor.fetch(session, contract, region)
    except ShortNetworkTableError as err:
        return err.card


def _targets(
    extractors: Iterable[SupplierExtractor], only: set[str], today: date
) -> list[tuple[SupplierExtractor, str, str]]:
    """Every (extractor, contract, region) with a card to fetch today.

    The custom supplier is assembled from the entry and has no card, and a
    supplier past its withdrawal date has left the market: its last card
    stays up and stays stale, which is not worth a daily failure line. The
    social tariff is captured like any card: its rows leave the protected
    customer's excise to the integration (``protected_excise_unread``), which
    reads the law the runners are not served.
    """
    out: list[tuple[SupplierExtractor, str, str]] = []
    for ex in extractors:
        if ex.id == SUPPLIER_CUSTOM or (only and ex.id not in only):
            continue
        if ex.deprecated_until is not None and today > ex.deprecated_until:
            continue
        for c in ex.contracts:
            for region in sorted(c.regions):
                out.append((ex, c.id, region))
    return out


def _backfill_depth(
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    today: date,
    months: int,
    keep_months: int,
) -> int:
    """How many closed months before ``today``'s the backfill asks for.

    ``months``, or back to the first card a withdrawn product prices a
    signing on where that is further (``Contract.signing_cards``): those
    cards are what its households are billed on for as long as they stay,
    and the supplier's copy can go at any time. Only on a run that asks for
    a backfill at all: one asking none, a capture alone, asks no month. Never
    past the retention, where a month would be stored only to be pruned and
    its PDFs uploaded only to be deleted.
    """
    registered = next((c for c in extractor.contracts if c.id == contract), None)
    window = None if registered is None else registered.signing_cards()
    if window is not None and months > 0:
        first = window[0]
        months = max(months, (today.year - first.year) * 12 + today.month - first.month)
    return min(months, keep_months)


# Card addresses a supplier has moved, as (old address, new address). A row
# names the address it was read under, and its replay asks for the new one:
# Energy Knights put every card under "par" in October 2026, which left all
# 72 of its rows unreplayable although each held the card's text, and under
# "offtake" on 29 December 2026.
_URL_MOVES = (
    (
        re.compile(
            r"(https://www\.energyknights\.be/website/"
            r"get(?:Current|Historical)Tariffchart)/(?:par/)?"
            r"((?:\d{4}-\d{2}/)?[a-z0-9]+)/nl"
        ),
        r"\1/par/\2/offtake/nl",
    ),
)


def _moved_url(url: str) -> str | None:
    """Where a card read at ``url`` is asked for since its supplier moved it,
    or None if it has not moved."""
    for old, new in _URL_MOVES:
        if (found := old.fullmatch(url)) is not None:
            return found.expand(new)
    return None


def _memo_key(source: dict[str, str]) -> str:
    """How a source's text is keyed in the fetch memo: by URL, and by reader
    variant beside it for anything but a plain text read."""
    return (
        source["url"]
        if source["variant"] == "text"
        else f"{source['variant']}\0{source['url']}"
    )


def _named_by(rows: Iterable[Path]) -> list[dict[str, str]]:
    """The sources ``rows`` name, each row's in turn, one that is not JSON
    naming none."""
    sources: list[dict[str, str]] = []
    for path in rows:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        sources.extend(
            s for s in row.get("_sources", []) if isinstance(s, dict) and "text" in s
        )
    return sources


def _follower_sources(path: Path) -> list[dict[str, str]]:
    """The sources of the row for the month after ``path``, then of the other
    regions' rows for it: Mega's professional Smart Flex of Flanders, whose
    cards state no index, takes the one the next card of Wallonia does.

    Read from disk rather than passed in, because the replay walks rows
    grouped by capture day and the follower is filed under its own month.
    """
    year, month = int(path.stem[:4]), int(path.stem[5:])
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    followers = path.parent.parent.glob(f"*/{year:04d}-{month:02d}.json")
    return _named_by(sorted(followers, key=lambda r: (r.parent != path.parent, r)))


def _sibling_sources(path: Path) -> list[dict[str, str]]:
    """The sources of the supplier's other rows for the same region and month.

    Bolt Plenty Online is priced at the index the Online card implies, so its
    parse reads that card too, and a row captured before it did names only
    its own. The Online row of the same month holds the card it needs.
    """
    siblings = path.parent.parent.parent.glob(f"*/{path.parent.name}/{path.name}")
    return _named_by(sorted(sibling for sibling in siblings if sibling != path))


# An address in a stored page: a listing's links, a JSON answer's URLs.
_LINKED_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


# The year and month folder an upload is filed under, as "/2026/09/".
_UPLOAD_MONTH_RE = re.compile(r"/\d{4}/\d{2}/")


def _relisted(
    pages: Iterable[str], sources: list[dict[str, str]]
) -> list[dict[str, str]]:
    """``sources`` again under the address ``pages`` link the same file at.

    Cociter files a card under the month it uploads it and links whichever
    upload is current, so the listing the August 2026 row read links
    September's card at ``uploads/2026/09/`` while the September row, read
    later, holds it at ``uploads/``. The two uploads are not the same bytes,
    but they print the same figures, and the next month's row reading of
    that card is what the month settles on: refused under the address the
    row's own listing gives, the replay left the month unsettled.

    Cociter moves a card either way between a month folder and none. Two
    month folders are two cards, not one under two addresses: Aspiravi
    reuses one file name for its January and July cards.
    """
    linked: dict[str, set[str]] = {}
    for page in pages:
        for url in _LINKED_URL_RE.findall(page):
            linked.setdefault(_file_name(url), set()).add(url)
    return [
        {**source, "url": url}
        for source in sources
        if source["variant"] != "text"
        for url in sorted(linked.get(_file_name(source["url"]), ()))
        if url != source["url"]
        and not (
            _UPLOAD_MONTH_RE.search(source["url"]) and _UPLOAD_MONTH_RE.search(url)
        )
    ]


def _row_index(
    supplier: str, own: list[dict[str, Any]]
) -> AbstractContextManager[None]:
    """The document index a replay of ``supplier``'s row reads: for an
    EnergyVision row, the cards the row was read on (``replayed_index``),
    so a row read on a later version of its month's card reads it again and
    one read on the first does not meet a version found since."""
    if supplier != "energyvision":
        return nullcontext()
    return replayed_index(
        urlsplit(source["url"]).path
        for source in own
        if urlsplit(source["url"]).hostname == "www.energyvision.be"
    )


async def _parsed_again(
    path: Path,
    row: dict[str, Any],
    extractor: SupplierExtractor,
    replay: _ReplaySession,
    memo: _RecordingMemo,
    cards: _Cards,
    own: list[dict[str, Any]],
    seen_on: date,
    by_month: bool = False,
) -> tuple[SupplierSnapshot, HeldSettlement | None] | str:
    """The card the row at ``path`` parses to on ``seen_on``, the clock's day,
    with the settlement put back on it, or why the row does not replay.
    ``by_month`` asks the supplier's archive for a live row too."""
    contract, region = path.parts[-3], path.parts[-2]
    first = date(int(path.stem[:4]), int(path.stem[5:]), 1)
    memo.touched.clear()
    cards.calls.clear()
    _forget_earlier_reads()
    session: Any = replay
    held: HeldSettlement | None = None
    with (
        memoise_text_fetches(memo),
        render_through(cards.render),
        _row_index(extractor.id, own),
    ):
        try:
            if by_month or row.get("_via") == "archive":
                fetch_for_month = extractor.month_fetcher(contract, region, first)
                if fetch_for_month is None:
                    return "supplier has no archive now"
                # A month settled on a source apart from its own card
                # (Elegant's index series, or the next card before
                # December 2026), which is not asked again, keeps what it
                # settled at.
                holding: AbstractContextManager[HeldSettlement | None] = (
                    settling_as(_snapshot_from_dict(row, min_schema_version=0))
                    if extractor.settles_on_next_card
                    else nullcontext()
                )
                with holding as held:
                    snap = await fetch_for_month(session, contract, region, first)
            else:
                snap = await _published(extractor, session, contract, region)
            if snap is not None and extractor.settle_month is not None:
                # A month settled in place keeps the index it settled at.
                snap = settled_as(snap, _snapshot_from_dict(row, min_schema_version=0))
        except Exception as err:  # a row that will not replay is reported, not fatal
            return f"{type(err).__name__}: {err}"
    if snap is None or snap.provisional:
        return "the archive path no longer settles it"
    named = _card_month(snap, seen_on)
    # Or a copy, still of the month its row's card names.
    in_force = (
        _seen_in_force(extractor, contract, snap, seen_on)
        if named == _named_month(row)
        else None
    )
    if row.get("_via", "live") == "live" and path.stem not in (named, in_force):
        # The walk files a live card under the month it names, so a replay
        # reading another month's card read one the row never held: a resolver
        # fixed since the capture day asked an address the row never named,
        # and the next month's row answered it. Elegant's renamed files and
        # EnergyVision's upload folders put November's cards into four
        # October rows that way on 3 November 2026 (issue #156). The row
        # keeps its own card, as _retry_unparsed never files over a month.
        return f"reads {named}'s card now, kept as it was"
    return snap, held


async def _replay_row(
    path: Path,
    extractors: dict[str, SupplierExtractor],
    cards: _Cards,
    replay: _ReplaySession,
    now: datetime,
    summary: _Summary,
    *,
    rerender: bool = False,
) -> None:
    """Re-run one stored row through the current parser, offline.

    A PDF text other readers, render code or OCR engine made is not seeded,
    nor any under ``rerender``, so the card is fetched back from the kept
    copy and read afresh; the listing pages still come from the archive,
    since there is nothing to re-render there.
    """
    out = cards.out
    supplier, contract, region = path.parts[-4], path.parts[-3], path.parts[-2]
    label = f"{supplier}/{contract}/{region}/{path.stem}"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        summary.unreplayable.append(f"{label}: not a JSON row")
        return
    extractor = extractors.get(supplier)
    if extractor is None:
        summary.unreplayable.append(f"{label}: no extractor registered")
        return
    memo = _RecordingMemo()
    own = list(row.get("_sources", []))
    # Every address the row's own cards were read at, seeded or not, under
    # any reader variant. One left out to be read afresh after a reader
    # upgrade is still the row's own: a sibling's or the follower's text
    # there replayed September's TotalEnergies rows on October's card on 9
    # October 2026. So is one a parser now reads with another variant, which
    # asks a key the row never held: the kept copy answers it.
    owned = {
        url for s in own for url in (s["url"], _moved_url(s["url"])) if url is not None
    }
    readers, engine = readers_line(), engine_version()
    # A row that settles on the FOLLOWING month's card reads a text this row
    # never did: EBEM takes the index that card publishes for this month and
    # Trevion takes both of its indices. Without the next month's texts the
    # settlement reaches the offline session, is refused as a network error,
    # and the row comes back provisional, which the replay reports as no
    # longer settling. That was 16 EBEM rows and 9 Trevion ones.
    #
    # The follower is seeded SECOND and never over a key the row already
    # holds. Several suppliers publish every month at one unchanging "current"
    # URL, and the memo is keyed by URL: seeding the follower first replayed
    # Ecofix's six August rows as September cards, label, validity and all.
    # A month is replayed from its OWN card, and the follower only fills in
    # what that card cannot answer.
    for source in own:
        text_path = out / source["text"]
        if not text_path.exists():
            summary.unreplayable.append(f"{label}: {source['text']} is missing")
            return
        if _rendered_afresh(source, rerender, readers, engine):
            continue
        key = _memo_key(source)
        # Seeded, not touched: only what the parse actually reads counts.
        stored = read_text(text_path)
        if _CARD_REF.search(stored):
            try:
                stored = await _unfold_embedded_cards(stored, replay)
            except (
                Exception
            ) as err:  # a card we cannot put back is a row we cannot replay
                summary.unreplayable.append(f"{label}: {type(err).__name__}: {err}")
                return
        dict.__setitem__(memo, key, stored)
        moved = _moved_url(source["url"])
        if moved is not None:
            dict.__setitem__(memo, _memo_key({**source, "url": moved}), stored)
    # The supplier's other rows of the same month come before the follower,
    # for a card priced on another product's card: where both hold one
    # address, a sibling read it this month and the follower next month.
    # Best effort: the newest month has no follower and must still replay.
    related = [*_sibling_sources(path), *_follower_sources(path)]
    pages = [
        dict.__getitem__(memo, source["url"])
        for source in own
        if source["variant"] == "text" and source["url"] in memo
    ]
    relisted = _relisted(pages, related)
    # The kept card each related address served, so a source the parse reads
    # there names its PDF. Not for a relisted address, which never served the
    # bytes it stands in with.
    cards.digests.update(
        {s["url"]: digest_of(s["pdf"]) for s in reversed(related) if "pdf" in s}
    )
    related += relisted
    replay.related = {}
    for source in related:
        if "pdf" in source:
            replay.related.setdefault(source["url"], digest_of(source["pdf"]))
    for source in related:
        text_path = out / source["text"]
        key = _memo_key(source)
        if key in memo or source["url"] in owned or not text_path.exists():
            continue
        # Another row's card, whose kept copy this replay does not hold: its
        # text is seeded whatever readers made it, and that row renders it
        # afresh in its own replay. Left out, the row was not replayable.
        if rerender:
            continue
        stored = read_text(text_path)
        if _CARD_REF.search(stored):
            continue
        dict.__setitem__(memo, key, stored)
    replay.pdfs = {
        url: digest_of(s["pdf"])
        for s in row.get("_sources", [])
        if "pdf" in s
        for url in (s["url"], _moved_url(s["url"]))
        if url is not None
    }
    cards.digests.update(replay.pdfs)
    try:
        seen_on = date.fromisoformat(row["_seen_on"])
    except (KeyError, ValueError):
        summary.unreplayable.append(f"{label}: no capture date")
        return
    parse = functools.partial(
        _parsed_again, path, row, extractor, replay, memo, cards, own
    )
    parsed = await parse(seen_on)
    last_day = end_of_month(int(path.stem[:4]), int(path.stem[5:]))
    live = row.get("_via", "live") == "live"
    if isinstance(parsed, str) and live and last_day < seen_on:
        # A card still served in the first days of the next month: on that day
        # the parse asks the new month's address first, which the site had not
        # and the row cannot say, or which the next month's row has answered
        # since. On its own month's last day it asks for the card it read.
        with _capture_day(last_day.isoformat()):
            again = await parse(last_day)
        if not isinstance(again, str):
            parsed = again
    if isinstance(parsed, str) and live:
        # The listing can link the next month's card beside the row's own,
        # under a name the parser of the capture day did not know: EBEM's of
        # 31 December 2026 linked January's. Asked for its month, the
        # supplier's archive finds the row's card there. Only a parse of
        # everything the row read counts, or it read another card.
        again = await parse(seen_on, by_month=True)
        if not isinstance(again, str) and {_memo_key(s) for s in own} <= memo.touched:
            parsed = again
    if isinstance(parsed, str):
        summary.unreplayable.append(f"{label}: {parsed}")
        return
    snap, held = parsed
    seen_month = _month_id(seen_on.year, seen_on.month)
    sources = _sources_of(memo, cards, out, seen_month)
    if held is not None and held.taken:
        # The settlement put back was read off sources this parse did not
        # ask again, so the row keeps them: dropped, the archive held no
        # copy of what the month settled at.
        read = {(s["variant"], s["url"]) for s in sources}
        sources = sorted(
            [*sources, *(s for s in own if (s["variant"], s["url"]) not in read)],
            key=_source_order,
        )
    # A card the row had never named (OCTA+'s, before its archive path went
    # through the seam) is kept now, under this row's month.
    cards.file(path.stem, (s["pdf"] for s in sources if "pdf" in s))
    before = _read_row(path)
    changed = _stored(
        summary.unreplayable,
        label,
        functools.partial(
            _write_card,
            out,
            supplier,
            contract,
            region,
            path.stem,
            snap,
            sources,
            now,
            row.get("_via", "live"),
            seen_on,
            row.get(_WORKED_OUT),
        ),
    )
    if changed is None:
        return
    summary.replayed += 1
    if changed:
        if _same_card(before, _read_row(path) or {}, ignore_schema=True):
            summary.restamped += 1
        else:
            summary.reparsed += 1


async def _retry_unparsed(
    out: Path,
    extractors: dict[str, SupplierExtractor],
    cards: _Cards,
    replay: _ReplaySession,
    now: datetime,
    summary: _Summary,
) -> None:
    """Try the cards the archive holds but could not read, again.

    A card that no reader could read is kept, uploaded and named in
    ``unparsed.json``, and there it stays: it cannot be re-fetched, because
    a supplier serving one url overwrites it the next month. The bytes are
    the only copy there will ever be, so the one thing that can change the
    answer is the reader, which is exactly what ``parser.txt`` already
    tracks. So this runs under the same condition the row replay does, and
    the day a reader learns to read those cards they become rows.

    The clock is pinned to the middle of the month the card was captured in,
    the way a row's replay is pinned to its capture day: a parse that reads
    "valid until" against today must not decide a card from two months ago
    is expired.

    A month that has a row is left alone. ``_write_unparsed`` keeps no entry
    for such a month, so the row was filed by this run's walk, from a card
    that parsed and was captured later than the one held here: on
    1 October 2026 TotalEnergies' morning template would have gone over the
    afternoon's card, dated the 15th.

    The entry is keyed on the month the card was captured in, which is all a
    card nobody could read can say, and a supplier still serving last
    month's card on the 1st is captured in the new month. Once read, the
    card is filed under the month it names, the way the walk files it, and
    not over a row that month already has.
    """
    entries = {key: _as_sources(value) for key, value in _read_unparsed(out).items()}
    for key, sources in sorted(entries.items()):
        supplier, contract, region, month = key.split("/")
        label = f"{supplier}/{contract}/{region}/{month}"
        if (out / _ROWS / supplier / contract / region / f"{month}.json").exists():
            continue
        if any(source.get("via") == "archive" for source in sources):
            # A card the supplier's archive still serves: the backfill asks
            # for it again (_name_refused) while the archive covers its
            # month, and one it stopped covering stays as a card unread.
            continue
        extractor = extractors.get(supplier)
        if extractor is None:
            continue
        pdfs = {s["url"]: s["pdf"] for s in sources if s.get("url") and s.get("pdf")}
        # The pages a misread card was found on (_name_misread), which the
        # supplier no longer serves either, read as they were stored.
        pages = [
            s
            for s in sources
            if s.get("variant") == "text" and s.get("url") and s.get("text")
        ]
        if not pdfs and not pages:
            summary.unreplayable.append(f"{label}: kept bytes name no url to replay")
            continue
        replay.pdfs = pdfs
        replay.related = {}
        cards.digests.update(pdfs)
        cards.calls.clear()
        _forget_earlier_reads()
        cards.seen.clear()
        memo = _RecordingMemo()
        for page in pages:
            path = out / page["text"]
            stored = read_text(path) if path.exists() else ""
            if stored and not _CARD_REF.search(stored):
                dict.__setitem__(memo, _memo_key(page), stored)
        session: Any = replay
        with (
            freeze_time(f"{month}-15T12:00:00+02:00", tick=True),
            memoise_text_fetches(memo),
            render_through(cards.render),
        ):
            try:
                snap = await _published(extractor, session, contract, region)
            except Exception as err:  # still unreadable is the normal answer
                summary.unreplayable.append(f"{label}: {type(err).__name__}: {err}")
                continue
        if snap is None or snap.provisional:
            continue
        captured = date(int(month[:4]), int(month[5:]), 15)
        # The month it names, unless that one has a row, and the month it was
        # captured in, where a card with no end date was in force too.
        named = _card_month(snap, captured)
        filed_under = [
            filed
            for filed in (named, _seen_in_force(extractor, contract, snap, captured))
            if filed is not None
            and not (
                out / _ROWS / supplier / contract / region / f"{filed}.json"
            ).exists()
        ]
        read = _sources_of(memo, cards, out, month) if filed_under else []
        for filed in filed_under:
            changed = _stored(
                summary.unreplayable,
                label,
                functools.partial(
                    _write_card,
                    out,
                    supplier,
                    contract,
                    region,
                    filed,
                    snap,
                    read,
                    now,
                    "live",
                    captured,
                ),
            )
            if changed is None:
                break
            summary.replayed += 1
            if changed:
                summary.reparsed += 1


def _rendered_afresh(
    source: dict[str, str], rerender: bool, readers: str, engine: str
) -> bool:
    """Whether a replay leaves this source's stored text out, so its card is
    fetched back from the kept copy and read again."""
    if source["variant"] == "text":
        return False
    if rerender:
        return True
    if "pdf" not in source:
        return False
    if source.get("ocr"):
        return source["ocr"] != engine
    return source.get("readers") != readers


def _capture_day(day: str) -> AbstractContextManager[object]:
    """The clock pinned to a row's capture day, as its replay reads it, or
    left as it is for a row that names none. Ticking, so the loop's own
    timers and the render threads keep working; the date stays the capture
    day for the seconds this takes."""
    if not day:
        return nullcontext()
    return freeze_time(f"{day}T12:00:00+02:00", tick=True)


async def _reparsed(
    path: Path,
    extractor: SupplierExtractor,
    cards: _Cards,
    replay: _ReplaySession,
    now: datetime,
) -> dict[str, Any] | None:
    """The held row at ``path`` replayed through the current parser, as the
    replay replays it, or None when it would not replay.

    A row is settled in place on the parse it holds, before the replay of
    the same run, and written at the current schema: settled on what an
    older parser read, it kept that parser's figures for good, since the
    replay may stop at its deadline before the row and the integration
    takes a settled row at the current schema as final. Why a row does not
    replay is printed here: the replay may stop before reaching it.

    The cards' addresses it reads are put back as they were, for the walk's
    own fetch of the next card that follows.
    """
    held = _read_row(path) or {}
    scratch = _Summary()
    digests = dict(cards.digests)
    try:
        with _capture_day(str(held.get("_seen_on", ""))):
            await _replay_row(
                path, {extractor.id: extractor}, cards, replay, now, scratch
            )
    finally:
        cards.digests.clear()
        cards.digests.update(digests)
    for line in scratch.unreplayable:
        print(f"  not settled in place, it does not replay: {line[:300]}")
    return None if scratch.unreplayable else _read_row(path)


async def _replay_all(
    out: Path,
    extractors: dict[str, SupplierExtractor],
    cards: _Cards,
    replay: _ReplaySession,
    now: datetime,
    summary: _Summary,
    *,
    rerender: bool = False,
    past_deadline: Callable[[], bool] = lambda: False,
    resume_after: tuple[str, str] | None = None,
) -> tuple[str, str] | None:
    """Every stored row, grouped by capture day so the clock is pinned
    once per day rather than once per row, in the order of (capture day,
    path). Returns the last row gone through, as that pair.

    Rows up to ``resume_after`` were replayed by an earlier run under the
    same parser and are left. It stops before a row once ``past_deadline``
    says so, and says how far in ``summary.stopped``, counting those: the
    rows it reached are written, so a replay too long for one run ends over
    several. A row the walk wrote since is written by this parser anyway.
    """
    by_day: dict[str, list[tuple[str, Path]]] = {}
    for path in out.glob(f"{_ROWS}/*/*/*/????-??.json"):
        try:
            day = json.loads(path.read_text(encoding="utf-8")).get("_seen_on", "")
        except ValueError:
            day = ""
        by_day.setdefault(day, []).append((path.relative_to(out).as_posix(), path))
    total = sum(len(rows) for rows in by_day.values())
    done = 0
    last = resume_after
    for day, rows in sorted(by_day.items()):
        rows.sort()
        left = [r for r in rows if resume_after is None or (day, r[0]) > resume_after]
        done += len(rows) - len(left)
        if not left:
            continue
        with _capture_day(day):
            for name, path in left:
                if past_deadline():
                    summary.stopped = (done, total)
                    return last
                await _replay_row(
                    path,
                    extractors,
                    cards,
                    replay,
                    now,
                    summary,
                    rerender=rerender,
                )
                done += 1
                last = (day, name)
    return last


async def archive(
    out: Path,
    *,
    only: set[str] | None = None,
    keep_months: int = _KEEP_MONTHS,
    backfill_months: int = 0,
    pdf_dir: Path | None = None,
    pdf_base_url: str | None = None,
    archive_base_url: str | None = None,
    reparse: bool = False,
    rerender: bool = False,
    extractors: Iterable[SupplierExtractor] | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
    replay_deadline: float | None = None,
    clock: Callable[[], float] = time.time,
) -> _Summary:
    """Fetch every card, store what changed, replay what the parser
    changed for, prune the old, report.

    ``replay_deadline``, seconds since the epoch on ``clock``, is when the
    replay stops before its next row. ``clock`` is bound here, at import, to
    the real clock: the replay pins time to each row's capture day.
    """
    now = now or datetime.now(UTC)
    today = now.astimezone(_BRUSSELS).date()
    seen_month = _month_id(today.year, today.month)
    out.mkdir(parents=True, exist_ok=True)
    summary = _Summary()
    memo = _RecordingMemo()
    patience = _Patience()
    # A card that downloaded but did not parse, by the row it would have
    # become. A card that failed on the network read no bytes and leaves
    # nothing here.
    unreadable: dict[str, list[dict[str, str]]] = {}
    # The cards a past month's fetch downloaded and answered None for, by
    # the month asked (_name_refused).
    refused: dict[str, list[dict[str, str]]] = {}
    # What earlier runs could not read, by the same keys.
    held_unreadable = _read_unparsed(out)
    stamp = out / _PARSER_STAMP
    parser = _parser_digest()
    stamped = _read_stamp(stamp, parser)
    cards = _Cards(out, pdf_dir, seen_month, serve_texts=not rerender)
    registry = tuple(all_extractors() if extractors is None else extractors)
    targets = _targets(registry, only or set(), today)
    async with aiohttp.ClientSession() as session:
        with memoise_text_fetches(memo), render_through(cards.render):
            for ex, contract, region in targets:
                if ex.id in patience.given_up:
                    continue
                label = f"{ex.id}/{contract}/{region}"
                key = _unparsed_key(ex.id, contract, region, seen_month)
                this_month = (
                    out / _ROWS / ex.id / contract / region / f"{seen_month}.json"
                )
                memo.touched.clear()
                cards.calls.clear()
                _forget_earlier_reads()
                cards.seen.clear()
                try:
                    snap = await _fetch_card(
                        functools.partial(_published, ex, session, contract, region),
                        sleep,
                    )
                except Exception as err:  # one card must not stop the walk
                    line = f"{label}: {type(err).__name__}: {err}"
                    summary.failed.append(line)
                    if _ocr_failure(cards, memo, err):
                        summary.ocr_failed.append(line)
                    # A card another region's is no unreadable one of this
                    # region's: the region it is for names it, off the memo
                    # where it was downloaded for this one.
                    read = (
                        []
                        if isinstance(err, OtherRegionCardError)
                        else _unparsed_sources(_cards_read(cards, memo))
                    )
                    if read:
                        unreadable[key] = read
                        _drop_seen_in_force(this_month, read)
                    if patience.note(ex.id, err):
                        summary.given_up.append(ex.id)
                    continue
                patience.ok(ex.id)
                sources = _sources_of(memo, cards, out, seen_month)
                month_id = _card_month(snap, today)
                held = _read_row(
                    out / _ROWS / ex.id / contract / region / f"{month_id}.json"
                )
                if (
                    month_id < seen_month
                    and held is not None
                    and not copied_row(held, month_id)
                    and (held.get("_via") == "archive" or _settled_row(held))
                ):
                    # A closed month the supplier's archive has answered for,
                    # settled where its card settles, or a row settled in
                    # place (Luminus, TotalEnergies, Bolt, Elegant, social),
                    # while the live card has not moved on yet: the estimate it prints
                    # must not go back over the settled row.
                    summary.unchanged += 1
                else:
                    changed = _stored(
                        summary.failed,
                        label,
                        functools.partial(
                            _write_card,
                            out,
                            ex.id,
                            contract,
                            region,
                            month_id,
                            snap,
                            sources,
                            now,
                            "live",
                        ),
                    )
                    if changed is None:
                        _name_misread(unreadable, key, sources)
                        _drop_seen_in_force(this_month, unreadable.get(key, []))
                        continue
                    if changed:
                        summary.stored += 1
                    else:
                        summary.unchanged += 1
                # The month the card was seen in force in, unless a card
                # naming it is held there or one no reader could read was
                # current in it, by this run or an earlier one.
                if (
                    _seen_in_force(ex, contract, snap, today) is not None
                    and _named_month(_read_row(this_month)) != seen_month
                    and not _another_card(
                        [
                            *_as_sources(held_unreadable.get(key, [])),
                            *unreadable.get(key, []),
                        ],
                        sources,
                    )
                ):
                    copied = _stored(
                        summary.failed,
                        label,
                        functools.partial(
                            _write_card,
                            out,
                            ex.id,
                            contract,
                            region,
                            seen_month,
                            snap,
                            sources,
                            now,
                            "live",
                        ),
                    )
                    if copied:
                        summary.stored += 1
                cards.file(month_id, (s["pdf"] for s in sources if "pdf" in s))
            # What a held row is read again with before it is settled in place
            # (_reparsed): the kept cards, as the replay has them.
            reparse_session = _ReplaySession(session, pdf_dir, pdf_base_url, cards.kept)
            quarters = _WorkedOut(session, sleep)
            for ex, contract, region in targets:
                if ex.fetch_for_month is None and ex.settle_month is None:
                    continue
                if ex.id in patience.given_up:
                    continue
                for back in range(
                    1,
                    _backfill_depth(
                        ex, contract, region, today, backfill_months, keep_months
                    )
                    + 1,
                ):
                    if ex.id in patience.given_up:
                        break
                    month_id = _months_before(today, back)
                    held_path = (
                        out / _ROWS / ex.id / contract / region / f"{month_id}.json"
                    )
                    held = _read_row(held_path)
                    first = date(int(month_id[:4]), int(month_id[5:]), 1)
                    settle = ex.settle_month
                    # A held month whose PDF upload failed is fetched again for
                    # its bytes alone: the row went out with the run, so
                    # nothing else would ever download that card again, and
                    # the upload is only ever offered what a run downloaded.
                    reoffer = cards.missing(held)
                    # A row settled on indices worked out is asked for as long
                    # as a card may print them, which go over it.
                    awaits = ex.settles_on_next_card and (
                        _awaits_settlement(held, in_place=settle is not None)
                        or (
                            _WORKED_OUT in (held or {})
                            and bolt_quarter.quarter_after(first)
                            == bolt_quarter.quarter_start(today)
                        )
                    )
                    # A copy filed for being seen in force (_seen_in_force) is
                    # the card before the month's, so the supplier's own
                    # archive is asked over it, as over a month with no row,
                    # unless it is still to be settled in place.
                    copy = copied_row(held, month_id) and not awaits
                    if held is not None and not (copy or awaits):
                        if not reoffer:
                            continue
                        settle = None
                    else:
                        reoffer = []
                    fetch_for_month = ex.month_fetcher(contract, region, first)
                    fetch: Callable[[], Awaitable[SupplierSnapshot | None]]
                    if copy:
                        settle = None
                    if settle is not None and (
                        fetch_for_month is not None or (held is not None and back == 1)
                    ):
                        if held is not None and stamped != parser:
                            # Under a parser the archive has not replayed
                            # yet, the row is read again first: it is
                            # settled on what this parser reads.
                            held = await _reparsed(
                                held_path, ex, cards, reparse_session, now
                            )
                            if held is None:
                                # It does not replay under this parser, as
                                # _reparsed printed: not settled on the old
                                # parse while the stamp says it is stale.
                                continue
                        # Settled in place, the card held kept whole.
                        fetch = functools.partial(
                            _settle_held,
                            settle,
                            fetch_for_month,
                            session,
                            contract,
                            region,
                            first,
                            held,
                        )
                    elif settle is None and fetch_for_month is not None:
                        fetch = functools.partial(
                            fetch_for_month, session, contract, region, first
                        )
                    else:
                        # A month the supplier's archive does not cover has
                        # no card to fetch, only a held row to settle in
                        # place on the live next card, which is the next
                        # card of last month alone: an older month it did
                        # not settle then never will be, and asking it again
                        # every run is for nothing.
                        continue
                    label = f"{ex.id}/{contract}/{region}/{month_id}"
                    memo.touched.clear()
                    cards.calls.clear()
                    _forget_earlier_reads()
                    cards.seen.clear()
                    try:
                        past = await _fetch_card(fetch, sleep)
                    except Exception as err:  # one month must not stop the walk
                        line = f"{label}: {type(err).__name__}: {err}"
                        summary.failed.append(line)
                        if _ocr_failure(cards, memo, err):
                            summary.ocr_failed.append(line)
                        read = _unparsed_sources(dict(cards.seen))
                        if read:
                            unreadable[
                                _unparsed_key(ex.id, contract, region, month_id)
                            ] = read
                        if patience.note(ex.id, err):
                            summary.given_up.append(ex.id)
                        continue
                    patience.ok(ex.id)
                    if reoffer:
                        # The row stays exactly as it was; only the bytes it
                        # names, if the answer carried them, go to the upload.
                        cards.file(month_id, reoffer)
                        summary.reoffered += 1
                        continue
                    worked_out = None
                    if (
                        ex.month_registers
                        and past is not None
                        and past.provisional
                        and settle is not None
                        and held is not None
                        and bolt_quarter.quarter_after(first) <= today
                    ):
                        worked = await quarters.settled(contract, region, first, past)
                        if worked is not None:
                            past = worked
                            worked_out = bolt_quarter.quarter_name(first)
                    if past is None or (
                        past.provisional and (settle is None or held is None)
                    ):
                        # Not out yet, past the horizon, or still carrying an
                        # estimate: leave the month for a later backfill. A
                        # live row stays what the archive holds meanwhile.
                        if held is None:
                            summary.absent += 1
                        if held is None and past is None:
                            read = _unparsed_sources(dict(cards.seen))
                            if read:
                                refused[
                                    _unparsed_key(ex.id, contract, region, month_id)
                                ] = read
                        continue
                    if (
                        settle is not None
                        and held is not None
                        and replace(past, provisional=False)
                        == _snapshot_from_dict(held, min_schema_version=0)
                        and (past.provisional or _WORKED_OUT not in held)
                    ):
                        # The supplier settled nothing and handed the row back
                        # as it is: TotalEnergies once its next card is no
                        # longer the live one, Luminus on a next card naming
                        # another month. The run reported it settled every
                        # day. Handed back provisional, its next card is
                        # simply not out yet.
                        if not past.provisional:
                            summary.unchanged += 1
                        continue
                    # A month settled in place on one leg only, its feed-in
                    # card lagging the tariff card, is still provisional and
                    # still asked again; written now, the leg that settled
                    # outlives the next card being the live one.
                    sources = _sources_of(memo, cards, out, seen_month)
                    via, seen = "archive", None
                    if settle is not None and held is not None:
                        # The card's own sources: the next card only named an
                        # index, which the row now carries, and under the live
                        # address it would replay as this month's card.
                        sources = held.get("_sources", [])
                        via = held.get("_via", "live")
                        if held.get("_seen_on"):
                            seen = date.fromisoformat(held["_seen_on"])
                    written = _stored(
                        summary.failed,
                        label,
                        functools.partial(
                            _write_card,
                            out,
                            ex.id,
                            contract,
                            region,
                            month_id,
                            past,
                            sources,
                            now,
                            via,
                            seen,
                            worked_out,
                        ),
                    )
                    if written is None:
                        _name_misread(
                            unreadable,
                            _unparsed_key(ex.id, contract, region, month_id),
                            sources,
                            archive=True,
                        )
                        continue
                    if held is None:
                        summary.backfilled += 1
                    else:
                        summary.settled += 1
                    cards.file(month_id, (s["pdf"] for s in sources if "pdf" in s))
        # A fresh archive holds nothing older than this parser, so the first
        # run only stamps it; from then on a changed digest replays the rows.
        download_failed = False

        def past_deadline() -> bool:
            return replay_deadline is not None and clock() >= replay_deadline

        progress = out / _REPLAY_PROGRESS
        resumable = False
        if reparse or rerender or stamped != parser:
            resume_after = _read_progress(progress, parser, rerender)
            if resume_after is not None:
                print(
                    f"the replay resumes after {resume_after[1]}, where one under "
                    f"this parser stopped at its deadline ({_REPLAY_PROGRESS})"
                )
            # The downloads go with the replay: a re-render keeps every card.
            with tempfile.TemporaryDirectory(prefix="cards-replay-") as cache:
                replay = _ReplaySession(
                    session, pdf_dir, pdf_base_url, cards.kept, cache=Path(cache)
                )
                last = await _replay_all(
                    out,
                    {ex.id: ex for ex in registry},
                    cards,
                    replay,
                    now,
                    summary,
                    rerender=rerender,
                    past_deadline=past_deadline,
                    resume_after=resume_after,
                )
                # Same trigger, same reason: a reader that changed is the only
                # thing that can turn a card nobody could read into a row.
                if summary.stopped is None:
                    await _retry_unparsed(
                        out, {ex.id: ex for ex in registry}, cards, replay, now, summary
                    )
            download_failed = replay.download_failed
            # A row whose card did not download is among those gone through,
            # so a replay that missed one starts over, as it always did.
            resumable = summary.stopped is not None and bool(last)
            resumable = resumable and not download_failed
            if resumable:
                progress.write_text(
                    json.dumps(
                        {"parser": parser, "rerender": rerender, "through": last},
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            else:
                progress.unlink(missing_ok=True)
        else:
            # A mark only the next replay under this parser may read: one a
            # stopped dispatch left while the stamp was current would cut a
            # later --reparse or --rerender short.
            progress.unlink(missing_ok=True)
        if summary.stopped is not None:
            # The rows it did not reach were not replayed, so the stamp waits
            # as it does for a card that could not be downloaded, and the
            # next replay under this parser resumes after the last row done,
            # if this one got past a row and missed no card. A warning, so
            # the run says so where it is read.
            then = (
                f"{_REPLAY_PROGRESS} says where the next replay resumes"
                if resumable
                else "the next replay starts from the first row"
            )
            print(
                f"::warning::replay stopped at its deadline: {summary.stopped[0]} "
                f"of {summary.stopped[1]} rows replayed; the parser stamp is left "
                f"as it was and {then}"
            )
        if download_failed:
            # Stamping now would call the rows it missed replayed, and no later
            # run would look at them until an unrelated parser edit: the
            # integration reads a closed month from here first, so a parser
            # fix those rows needed would never reach anyone.
            print(
                "a kept card could not be downloaded; the parser stamp is left as "
                "it was so the next run replays the rows again"
            )
        if summary.stopped is None and not download_failed:
            stamp.write_text(f"{parser}\n", encoding="utf-8")
        # The law the months are billed on, for law.json: article 419
        # fetched the way a card is, a network failure tried again after a
        # pause, and read with the integration's reader. A read that failed
        # all the same costs the cards nothing, and law.json keeps what it
        # held.
        try:
            page = await _fetch_card(
                functools.partial(fetch_text, session, excise_law.EXCISE_LAW_URL),
                sleep,
            )
            excise_law.hold_read(excise_law.parse(page))
        except Exception as err:
            print(f"the excise law could not be read: {type(err).__name__}: {err}")
        # The Flemish energy fund of a connection nobody is domiciled at, for
        # law.json the same way, which keeps a year the page later drops.
        try:
            energy_fund.hold_read(
                await _fetch_card(
                    functools.partial(energy_fund.read_rates, session), sleep
                )
            )
        except Exception as err:
            print(f"the energy fund could not be read: {type(err).__name__}: {err}")
        # The sheets a custom entry takes its network from, for network.json,
        # read the same way: a sheet that failed costs the cards nothing, and
        # network.json keeps what it held of its months.
        network = await _network_months(session, today, sleep)
    _name_refused(cards, refused, unreadable)
    cards.file_the_rest()
    _write_unparsed(out, unreadable, keep_months, today)
    summary.rendered = cards.rendered
    summary.unrendered = cards.unrendered
    summary.pdfs_saved = len(cards.saved)
    removed = _prune(out, keep_months, today) + _drop_unnamed_texts(out)
    _write_listings(out, pdf_base_url, archive_base_url)
    law = _write_law(out, today)
    sheets = _write_network(out, network, today, keep_months)
    print(
        f"{summary.stored} stored, {summary.unchanged} unchanged, "
        f"{summary.backfilled} backfilled, {summary.settled} settled, "
        f"{summary.absent} absent, {summary.reoffered} offered again, "
        f"{law} months of the law, {sheets} of the network sheets, "
        f"{len(summary.failed)} failed, {removed} pruned, "
        f"{len(targets)} cards asked; {summary.rendered} rendered, "
        f"{summary.unrendered} served from stored text, "
        f"{summary.pdfs_saved} new PDFs kept; {summary.replayed} replayed, "
        f"{summary.reparsed} reparsed, {summary.restamped} restamped, "
        f"{len(summary.unreplayable)} not replayable"
    )
    for line in summary.failed:
        print(f"  failed {line[:300]}")
    for supplier in summary.given_up:
        print(
            f"  gave up on {supplier} after {_GIVE_UP_AFTER} network failures in a row"
        )
    for line in summary.unreplayable:
        print(f"  not replayable {line[:300]}")
    return summary


def _write_lines(path: Path, lines: Iterable[str]) -> None:
    """A list for the workflow to file, one item a line, a character the
    encoding cannot write shown as an escape."""
    path.write_text(
        "".join(" ".join(line.split()) + "\n" for line in lines),
        encoding="utf-8",
        errors="backslashreplace",
    )


def main() -> int:
    brussels_clock()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="archive checkout")
    parser.add_argument(
        "--only", action="append", default=[], help="restrict to a supplier id"
    )
    parser.add_argument("--keep-months", type=int, default=_KEEP_MONTHS)
    parser.add_argument(
        "--pdfs",
        type=Path,
        default=None,
        metavar="DIR",
        help="write every PDF the archive has not recorded yet under DIR",
    )
    parser.add_argument(
        "--pdf-base-url",
        default=None,
        metavar="URL",
        help="where the kept PDFs are served from, for a replay that needs one",
    )
    parser.add_argument(
        "--archive-base-url",
        default=None,
        metavar="URL",
        help="where the archive is browsed, for the listing's links to rows and pages",
    )
    parser.add_argument(
        "--reparse",
        action="store_true",
        help="replay every stored row through the parser even if it did not change, "
        "resuming where a replay under the same parser and mode stopped at its "
        f"deadline ({_REPLAY_PROGRESS})",
    )
    parser.add_argument(
        "--rerender",
        action="store_true",
        help="replay every row with its PDFs rendered afresh, as a reader upgrade "
        "does, resuming only where a --rerender under the same parser stopped at "
        "its deadline",
    )
    parser.add_argument(
        "--replay-deadline",
        type=float,
        default=None,
        metavar="EPOCH",
        help="stop the replay before its next row once the clock passes EPOCH, "
        "in seconds since 1970, leaving the parser stamp for the next run",
    )
    parser.add_argument(
        "--backfill",
        type=int,
        default=0,
        metavar="N",
        help="also mirror the N closed months before this one from the supplier "
        "archives, at most --keep-months",
    )
    parser.add_argument(
        "--ocr-failures",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the cards the OCR engine could not read to FILE, one a line",
    )
    parser.add_argument(
        "--unreplayable",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the rows the replay could not read again to FILE, one a line "
        "with the reason",
    )
    parser.add_argument(
        "--index-only",
        action="store_true",
        help="only rewrite the coverage sheets from what is on disk; no fetch",
    )
    args = parser.parse_args()
    if args.index_only:
        # After the workflow's upload step has extended the manifest, so the
        # links written by the walk before it point at files that now exist.
        _write_listings(args.out, args.pdf_base_url, args.archive_base_url)
        return 0
    escape_stdout()
    summary = asyncio.run(
        archive(
            args.out,
            only=set(args.only),
            keep_months=args.keep_months,
            backfill_months=args.backfill,
            pdf_dir=args.pdfs,
            pdf_base_url=args.pdf_base_url,
            archive_base_url=args.archive_base_url,
            reparse=args.reparse,
            rerender=args.rerender,
            replay_deadline=args.replay_deadline,
        )
    )
    if args.ocr_failures is not None:
        _write_lines(args.ocr_failures, summary.ocr_failed)
    if args.unreplayable is not None:
        _write_lines(args.unreplayable, summary.unreplayable)
    return 0 if summary.stored or summary.unchanged else 1


if __name__ == "__main__":
    sys.exit(main())
