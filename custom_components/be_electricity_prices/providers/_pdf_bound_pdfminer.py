# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""What pdfminer, under pdfplumber, is held to while a card is read, on
top of the bound :mod:`._pdf_bound` counts: the wrappers holding it to
that bound, what it may hold at once reading the file and laying a page
out, how many of its own CMaps it may load, and how many names and
keywords it may make for a card, which it keeps for the read alone."""

from __future__ import annotations

import sys
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, SupportsIndex

from ._pdf_bound import (
    _HOLDING,
    _MARK,
    _PIECE,
    _READING,
    _ascii85_held,
    _damaged,
    _followed,
    _font_range,
    _held_to_the_bound,
    _parsed,
    _refused_while_reading,
    _show,
    _stepped,
)

# The most pdfminer may hold at once laying a page out, besides what it
# builds: on any one stack, operands waiting for their operator, graphics
# states saved, or the pieces of an array or dictionary being read; arrays
# and dictionaries nested in one another; and segments of a path not yet
# painted. Each grew with the bytes drawing it: 2 MB of saved states held
# 552 MB, and 400 kB of operands left waiting, each operator then copying
# the rest, took 157 s. Measured on 2026-10-15 as pdfplumber reads them,
# across the 179 shipped fixtures and the 2488 cards the archive held: at
# most 407 on a stack, an OCTA+ card, nested 2 deep, and 42 987 segments on
# a page of a Bolt card. These are about ten times that. Every parser of
# pdfminer's is held to the stack and the nesting, the one reading a font's
# map or its program as the one reading a page's content: measured on
# 2026-11-19 across the 283 shipped fixtures and the 4879 cards the archive
# held, a font's map reaches 750 on a stack, an OCTA+ card.
_MAX_STACK = 5_000
_MAX_NESTING = 20
_MAX_PATH_SEGMENTS = 450_000

# The most the parsers reading the file itself may hold on a stack, its
# objects and its object streams, and how deep the arrays and dictionaries
# they read may nest: they keep the pieces of each as the content parser
# does, and nothing held them. pdfminer.six 20251230 formats what an array
# holds each time it closes one, for a debug log it writes or not, so
# 20 000 numbers in arrays nested 800 deep took 23 s, from a 42 kB file.
# Measured on 2026-11-19 across the 283 shipped fixtures and the 4879
# cards the archive held: at most 1824 on a stack, an energie.be dynamic
# card, nested 5 deep, on Bolt, Ecopower, Eneco and EBEM cards. These are
# about eleven and eight times that.
_MAX_FILE_STACK = 20_000
_MAX_FILE_NESTING = 40

# pdfminer decrypts RC4 a byte at a time, appending each to what it holds:
# 64 kB took 0,27 s of CPU on a Raspberry Pi and 1 MiB 365 s. A decryption
# counts its length times itself over this many bytes, before it runs, as a
# damaged inflate does. Every encrypted card is AES.
_RC4_UNIT = 16384

# The most CMaps of its own pdfminer may load for a card, each a font's
# encoding or a map it names. A load costs up to 7,9 MB, the ToUnicode map
# of Adobe-GB1, and 0,15 s of CPU on a Raspberry Pi: a 3 kB card naming
# all 144 took 2,9 s and held 135 MB. pdfminer keeps each it loads for
# good, under the name the card gives, which it reads the same file for
# whatever NUL bytes or path it carries, so what a read added is dropped
# once it ends. No card names one, every font of theirs naming an identity
# encoding pdfminer makes without loading anything.
_MAX_CMAPS = 4

# The most names and keywords pdfminer may make for a card, those its
# tables of them lack. It makes each once and keeps it for good, so that
# one read twice is the same object: each card naming new ones grew the
# tables, 100 000 of them by about 20 MB, refused or not, and 2,9 million by
# about 500 MB. Those a read makes are kept with the read alone, made once
# for it, and go once it ends, the tables holding only what pdfminer made
# importing its modules. Measured on 2026-10-16 as pdfplumber reads them,
# across the 181 shipped fixtures and the 2488 cards the archive held: at
# most 893 on a card, all but 35 of them names, energie.be's dynamic card
# for Flanders of September 2026, and at most 17 no other card names. On
# 2026-11-19 the 4879 cards the archive held reach 1041, on a card of
# October 2026 with no text layer. This is about ten times that, each held
# costing about 200 bytes.
_MAX_SYMBOLS = 10_000


class _BoundedZlib:
    """``zlib`` as pdfminer's stream decoding sees it: while a card is read,
    every inflate counts, each step of a stream filtered more than once, and
    is held to what is left of the bound; one zlib refuses, which pdfminer
    then inflates again a byte at a time, counts again for every
    :data:`_DAMAGED_FLATE_UNIT` of the stream."""

    error = zlib.error
    decompressobj = staticmethod(zlib.decompressobj)

    @staticmethod
    def decompress(data: bytes) -> bytes:
        reading = _READING.get()
        if reading is None:
            return zlib.decompress(data)
        out, whole, _ = reading.inflate(data)
        if whole:
            return out
        reading.charge(_damaged(len(out), len(data)))
        raise zlib.error("stream cut short or failing its checksum")


class _Symbols(dict[Any, Any]):
    """One of pdfminer's tables of the names or keywords it has read, each
    made once, so that one read twice is the same object, which it
    compares them by. While a card is read, one the table lacks is made
    once for the read and kept with it, rather than in the table, which
    grows only outside a read: a card naming new ones each time grew it
    without limit."""

    def __init__(self, table: Any) -> None:
        super().__init__(table.dict)
        self.make = table.klass

    def made(self, name: Any) -> Any:
        """``name`` made for the read, or outside one for the table, which
        pdfminer puts it in next."""
        reading = _READING.get()
        if reading is None:
            return self.make(name)
        key = (self.make, name)
        if key not in reading.symbols:
            if len(reading.symbols) >= _MAX_SYMBOLS:
                raise reading.refuse(
                    f"PDF has pdfminer make more than {_MAX_SYMBOLS} names "
                    "and keywords; refusing to read it"
                )
            reading.symbols[key] = self.make(name)
        return reading.symbols[key]

    def __setitem__(self, name: Any, symbol: Any) -> None:
        if _READING.get() is None:
            super().__setitem__(name, symbol)


def _built(method: Any) -> Any:
    """``method`` of the device pdfplumber lays a page out on, counted while
    a card is read as one layout object built for that page."""

    def build(self: Any, *args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            self._bound_built = vars(self).get("_bound_built", 0) + 1
            reading.build(self._bound_built)
        return method(self, *args, **kwargs)

    return build


class _Positions(list[Any]):
    """A page's glyphs, each found by ``index`` at once: pdfplumber puts the
    glyphs ``dedupe_chars`` keeps back in order by looking each one up in
    the list, which took 303 s for 40 000 glyphs on a page. It keeps the
    first of glyphs alike in every way, so the first found is the one."""

    def __init__(self, chars: list[Any]) -> None:
        super().__init__(chars)
        self._at: dict[int, int] = {}
        for at, char in enumerate(chars):
            self._at.setdefault(id(char), at)

    def index(
        self,
        value: Any,
        start: SupportsIndex = 0,
        stop: SupportsIndex = sys.maxsize,
        /,
    ) -> int:
        at = self._at.get(id(value))
        if at is None or start != 0 or stop != sys.maxsize:
            return super().index(value, start, stop)
        return at


def _run(gather: Any) -> Any:
    """``gather``, a method by which a pdfminer parser gathers a line or an
    inline image a buffer at a time, measured while a card is read by the
    buffers it reads through, no other parser reading meanwhile."""

    def gathered(self: Any, *args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is None:
            return gather(self, *args, **kwargs)
        reading.run = 0
        try:
            return gather(self, *args, **kwargs)
        finally:
            reading.run = None

    return gathered


def _held(count: int, most: int) -> None:
    """Refuse the card being read once pdfminer holds ``count`` of
    something, past ``most``."""
    reading = _READING.get()
    if reading is not None:
        reading.hold(count, most)


class _Unshown(list[Any]):
    """A pdfminer parser's stack, shown as nothing: pdfminer.six 20251230
    formats the whole stack at each keyword it reads, for a debug log it
    writes or not, so an array of keywords cost its length squared. 8000
    references in a page tree took 124 s, from a 48 kB file, and each array
    of 4900 keywords in a page's content 30,8 s, while a Bolt card has it
    format 619 870 entries."""

    def __repr__(self) -> str:
        return "[...]"


def _unshown(method: Any) -> Any:
    """``method``, which leaves a pdfminer parser on a new, empty stack:
    an :class:`_Unshown` one while a card is read."""

    def emptied(self: Any, *args: Any) -> Any:
        found = method(self, *args)
        if _READING.get() is not None:
            self.curstack = _Unshown()
        return found

    return emptied


def _hold_pdfminer_parsers() -> None:
    """Have every parser of pdfminer's held while a card is read, the one
    reading the file and its object streams as the one reading a page's
    content, a font's map or its program: to :data:`_MAX_STACK` on its
    stack and arrays and dictionaries nested :data:`_MAX_NESTING` deep,
    or :data:`_MAX_FILE_STACK` and :data:`_MAX_FILE_NESTING` reading the
    file, through ``PSStackParser.push`` and ``start_type``, on a stack
    that shows as
    nothing, through all that gives it a new one, ``reset``, ``start_type``
    and ``popall``. Done once whatever the copy of this module, over the
    other wrappers too where a release of either integration from before
    put them in place without these, a content parser's own included, and
    only holding :data:`_HOLDING`."""
    from pdfminer.pdfinterp import PDFContentParser
    from pdfminer.pdfparser import PDFParser
    from pdfminer.psparser import PSStackParser

    if hasattr(PSStackParser.push, _MARK):
        return
    push = PSStackParser.push

    def pushed(self: Any, *objs: Any) -> None:
        push(self, *objs)
        _held(
            len(self.curstack),
            _MAX_FILE_STACK if isinstance(self, PDFParser) else _MAX_STACK,
        )

    start = PSStackParser.start_type

    def nested(self: Any, pos: int, type: str) -> None:
        start(self, pos, type)
        _held(
            len(self.context),
            _MAX_FILE_NESTING if isinstance(self, PDFParser) else _MAX_NESTING,
        )

    setattr(pushed, _MARK, True)
    PSStackParser.push = pushed  # type: ignore[method-assign]
    PSStackParser.start_type = nested  # type: ignore[method-assign]
    for parser in (PSStackParser, PDFContentParser):
        for name in ("reset", "start_type", "popall"):
            if name in vars(parser):
                setattr(parser, name, _unshown(vars(parser)[name]))


def _count_pdfminer_text() -> None:
    """Have pdfminer count the characters of text it makes while a card is
    read: each glyph's text it lays out through ``LTChar``, and as font
    entries the characters past the first of every entry of a font's map it
    builds through ``FileUnicodeMap.add_cid2unichr``. Done once whatever the
    copy of this module, over the other wrappers too where a release of
    either integration from before put them in place without these, and
    only holding :data:`_HOLDING`."""
    from pdfminer import cmapdb
    from pdfminer.layout import LTChar

    if hasattr(LTChar.__init__, _MARK):
        return
    add = cmapdb.FileUnicodeMap.add_cid2unichr

    def mapped(self: cmapdb.FileUnicodeMap, cid: int, code: Any) -> None:
        # A range gives each of its codes the characters its line names, so
        # an entry counts once more for each past its first.
        add(self, cid, code)
        reading = _READING.get()
        if reading is not None:
            text = self.cid2unichr.get(cid, "")
            if len(text) > 1:
                reading.make_font(len(text) - 1)

    lay_out = LTChar.__init__

    def laid_out(self: LTChar, *args: Any, **kwargs: Any) -> None:
        # Each glyph laid out holds the text its font maps it to, which
        # pdfplumber then puts together, a character at a time.
        lay_out(self, *args, **kwargs)
        reading = _READING.get()
        if reading is not None:
            _show(reading, len(self.get_text()))

    setattr(laid_out, _MARK, True)
    cmapdb.FileUnicodeMap.add_cid2unichr = mapped  # type: ignore[method-assign]
    LTChar.__init__ = laid_out  # type: ignore[method-assign]


def _count_pdfminer_references() -> None:
    """Have pdfminer count what each reference it resolves names, as
    :func:`_followed` says. Done once whatever the copy of this module, over
    the other wrappers too where a release of either integration from before
    put them in place without this one, and only holding :data:`_HOLDING`."""
    from pdfminer.pdftypes import PDFObjRef

    if not hasattr(PDFObjRef.resolve, _MARK):
        PDFObjRef.resolve = _followed(PDFObjRef.resolve)  # type: ignore[method-assign]


def _hold_pdfminer_to_the_bound() -> None:
    """Have pdfminer held to the bound while a card is read, and left as it
    is otherwise. Every stream it reads goes through ``PDFStream.get_data``,
    every stream it inflates through its module's ``zlib``, every page it
    lists through ``PDFPage.create_pages``, everything it lays out through
    the device pdfplumber gives it, what it holds through its interpreter's
    ``push`` and as :func:`_hold_pdfminer_parsers` says, every token but a
    comment it parses
    through ``PSBaseParser.nexttoken``, every reference it resolves through
    ``PDFObjRef.resolve``, every step its parsers take, and the token, line
    or inline image they gather, through their ``fillbuf``, ``nextline``
    and a content parser's ``get_inline_data``, every line it reads
    backwards through ``revreadlines``, the resources it walks for a page
    or a form drawn through ``init_resources``, every font it builds through
    ``PDFResourceManager.get_font``, every CMap of its own it loads through
    ``CMapDB.get_cmap`` and ``get_unicode_map``, every loop building a font
    through its font modules' ``range``, every name and keyword it makes
    through its tables of them, and every character of text it makes as
    :func:`_count_pdfminer_text` says. Done once whatever the copy of this
    module."""
    from pdfminer import cmapdb, pdffont, pdftypes, psparser
    from pdfminer.arcfour import Arcfour
    from pdfminer.pdfinterp import (
        PDFContentParser,
        PDFPageInterpreter,
        PDFResourceManager,
    )
    from pdfminer.pdfpage import PDFPage
    from pdfminer.psparser import PSBaseParser
    from pdfplumber import utils
    from pdfplumber.page import PDFPageAggregatorWithMarkedContent as Device

    with _HOLDING:
        _count_pdfminer_text()
        _hold_pdfminer_parsers()
        if hasattr(pdftypes.PDFStream.get_data, _MARK):
            _count_pdfminer_references()
            return
        names = vars(pdftypes)
        get_data = pdftypes.PDFStream.get_data

        def measured(self: pdftypes.PDFStream) -> bytes:
            reading = _READING.get()
            if reading is None:
                return get_data(self)
            reading.inflated.append(0)
            try:
                data = get_data(self)
            finally:
                inflated = reading.inflated.pop()
            # A read counted its inflates as they ran, and counts what it
            # hands back past the last of them: all of it for a stream
            # decoded already.
            reading.charge(max(len(data) - inflated, 0))
            return data

        decrypt = Arcfour.decrypt

        def charged(self: Arcfour, data: bytes) -> bytes:
            reading = _READING.get()
            if reading is not None:
                reading.charge(len(data) * len(data) // _RC4_UNIT)
            return decrypt(self, data)

        png_predictor = names["apply_png_predictor"]

        def predicted(
            pred: int, colors: int, columns: int, bits: int, data: bytes
        ) -> bytes:
            # pdfminer holds a row of the width named before it reads any,
            # about 9 bytes for each column: 64 Mi columns took 581 MiB.
            reading = _READING.get()
            if reading is not None and columns > max(len(data), _PIECE):
                raise reading.refuse(
                    "PDF names a predictor row wider than its stream; "
                    "refusing to read it"
                )
            return bytes(png_predictor(pred, colors, columns, bits, data))

        for name, label in (
            ("lzwdecode", "LZW"),
            ("rldecode", "run-length"),
            ("ccittfaxdecode", "CCITT fax"),
        ):
            names[name] = _refused_while_reading(label, names[name])
        paint = Device.paint_path

        def unpainted(self: Device, *args: Any, **kwargs: Any) -> None:
            # A card's text is read off its glyphs alone, and a page's paths
            # were most of what it held: 123 000 segments on a Bolt page.
            if _READING.get() is None:
                paint(self, *args, **kwargs)

        dedupe = vars(utils)["dedupe_chars"]

        def deduped(chars: list[Any], *args: Any, **kwargs: Any) -> Any:
            if _READING.get() is None:
                return dedupe(chars, *args, **kwargs)
            return dedupe(_Positions(chars), *args, **kwargs)

        push = PDFPageInterpreter.push

        def pushed(self: PDFPageInterpreter, obj: Any) -> None:
            push(self, obj)
            _held(len(self.argstack), _MAX_STACK)
            _held(len(self.curpath), _MAX_PATH_SEGMENTS)

        # pdfminer calls an operator with as many operands as its method
        # names, so these two keep theirs.
        save = PDFPageInterpreter.do_q

        def saved(self: PDFPageInterpreter) -> None:
            save(self)
            _held(len(self.gstack), _MAX_STACK)

        close = PDFPageInterpreter.do_h

        def closed(self: PDFPageInterpreter) -> None:
            close(self)
            _held(len(self.curpath), _MAX_PATH_SEGMENTS)

        init_resources = PDFPageInterpreter.init_resources

        def walked(self: PDFPageInterpreter, resources: dict[object, object]) -> None:
            # Walked again for each form drawn, each entry a font looked up,
            # a colour space made, a form or image named or a procedure set
            # listed. Only those kinds count, the ones init_resources reads:
            # resolving another, which it never does, could fail the card.
            reading = _READING.get()
            listed = pdftypes.resolve1(resources)
            if reading is not None and isinstance(listed, dict):
                for kind in ("Font", "ColorSpace", "XObject", "ProcSet"):
                    entries = pdftypes.resolve1(listed.get(kind))
                    if isinstance(entries, (dict, list)):
                        reading.parse(len(entries))
            init_resources(self, resources)

        revreadlines = PSBaseParser.revreadlines

        def backwards(self: PSBaseParser) -> Iterator[bytes]:
            # pdfminer's, which reads the lines a buffer at a time, putting
            # each in front of the rest of its line: 16 MB with no line end
            # took 46,8 s. Found in the file whole, each counted as parsed,
            # and each kind of line end looked for again only once the last
            # one found is taken: looked for afresh for every line, an LF not
            # there was looked for through the whole file each time, and
            # 256 kB of CR line ends took 2,4 s, 1 MB 55 s.
            reading = _READING.get()
            if reading is None:
                yield from revreadlines(self)
                return
            self.fp.seek(0)
            data = self.fp.read()
            end = len(data)
            lf, cr = data.rfind(b"\n"), data.rfind(b"\r")
            while (n := max(lf, cr)) >= 0:
                reading.parse()
                yield data[n:end]
                end = n
                if n == lf:
                    lf = data.rfind(b"\n", 0, n)
                else:
                    cr = data.rfind(b"\r", 0, n)

        get_font = PDFResourceManager.get_font
        unnamed: dict[str, object] = {}

        def font(self: PDFResourceManager, objid: object, spec: Any) -> Any:
            # pdfminer keeps a font it found by reference, and builds one
            # written into the resources again for each page or form drawn:
            # 100 000 widths drawn 400 times took 46,7 s. It builds one of
            # a new empty dictionary for each font a page names but lacks:
            # naming one cost 146 us a token on a Raspberry Pi.
            reading = _READING.get()
            if reading is None or objid:
                return get_font(self, objid, spec)
            return reading.font(spec or unnamed, lambda: get_font(self, objid, spec))

        create_pages = PDFPage.create_pages

        def paged(document: Any) -> Iterator[PDFPage]:
            # Counted for each listing: pdfplumber lists the pages again to
            # close them.
            for count, page in enumerate(create_pages(document), 1):
                reading = _READING.get()
                if reading is not None:
                    reading.list_page(count)
                yield page

        get_cmap = cmapdb.CMapDB.get_cmap.__func__  # type: ignore[attr-defined]
        get_unicode_map = cmapdb.CMapDB.get_unicode_map.__func__  # type: ignore[attr-defined]

        def loaded(name: str, cache: dict[str, Any], key: str, new: bool) -> None:
            # Counted by name, whether pdfminer loaded it for this card or
            # for an earlier one, and noted if it is new in the cache.
            reading = _READING.get()
            if reading is not None:
                if new and key in cache:
                    reading.cached.append((cache, key, cache[key]))
                reading.cmaps.add(name)
                if len(reading.cmaps) > _MAX_CMAPS:
                    raise reading.refuse(
                        f"PDF has pdfminer load more than {_MAX_CMAPS} of its "
                        "CMaps; refusing to read it"
                    )

        def cmap(cls: type[cmapdb.CMapDB], name: str) -> Any:
            cache = cls._cmap_cache
            new = name not in cache
            found = get_cmap(cls, name)
            if isinstance(found, cmapdb.PyCMap):
                loaded(name, cache, name, new)
            return found

        def unicode_map(
            cls: type[cmapdb.CMapDB], name: str, vertical: bool = False
        ) -> Any:
            cache = cls._umap_cache
            new = name not in cache
            found = get_unicode_map(cls, name, vertical)
            loaded(f"to-unicode-{name}", cache, name, new)
            return found

        names["ascii85decode"] = _ascii85_held(names["ascii85decode"])
        names["apply_png_predictor"] = predicted
        setattr(measured, _MARK, True)
        pdftypes.PDFStream.get_data = measured  # type: ignore[method-assign]
        Arcfour.decrypt = charged
        Device.render_char = _built(Device.render_char)  # type: ignore[method-assign]
        Device.begin_figure = _built(Device.begin_figure)  # type: ignore[method-assign]
        Device.paint_path = unpainted  # type: ignore[method-assign]
        vars(utils)["dedupe_chars"] = deduped
        PDFPageInterpreter.push = pushed  # type: ignore[method-assign]
        PDFPageInterpreter.do_q = saved  # type: ignore[method-assign]
        PDFPageInterpreter.do_h = closed  # type: ignore[method-assign]
        PDFPage.create_pages = staticmethod(paged)  # type: ignore[method-assign]
        PDFResourceManager.get_font = font  # type: ignore[method-assign]
        cmapdb.CMapDB.get_cmap = classmethod(cmap)  # type: ignore[assignment]
        cmapdb.CMapDB.get_unicode_map = classmethod(unicode_map)  # type: ignore[assignment]
        PDFPageInterpreter.init_resources = walked  # type: ignore[method-assign]
        PSBaseParser.nexttoken = _parsed(PSBaseParser.nexttoken)  # type: ignore[method-assign]
        # An object that is a reference to itself, or a ring of them, has
        # pdfminer resolve it for good, from what it has parsed already.
        pdftypes.PDFObjRef.resolve = _parsed(pdftypes.PDFObjRef.resolve)  # type: ignore[method-assign]
        _count_pdfminer_references()
        # Every parser goes through fillbuf at each step, a content parser
        # through its own.
        PSBaseParser.fillbuf = _stepped(PSBaseParser.fillbuf)  # type: ignore[method-assign]
        PDFContentParser.fillbuf = _stepped(PDFContentParser.fillbuf)  # type: ignore[method-assign]
        PDFContentParser.get_inline_data = _run(PDFContentParser.get_inline_data)  # type: ignore[method-assign]
        PSBaseParser.nextline = _run(PSBaseParser.nextline)  # type: ignore[method-assign]
        PSBaseParser.revreadlines = backwards  # type: ignore[method-assign]
        for module in (cmapdb, pdffont):
            vars(module)["range"] = _font_range
        names["zlib"] = _BoundedZlib()
        for table in (psparser.PSLiteralTable, psparser.PSKeywordTable):
            symbols = _Symbols(table)
            table.dict = symbols
            table.klass = symbols.made  # type: ignore[assignment]


@contextmanager
def bounded_pdfminer() -> Iterator[None]:
    """Hold pdfminer, under pdfplumber, to :data:`_MAX_DECODED_STREAM_BYTES`
    while the card is read inside this block.

    Counted on what pdfminer reads as it reads it, not on a reading of the
    file made beforehand: pypdf's let the two readers find different pages
    and objects (a page tree only one of them walks, a reference by another
    generation, two cross-reference tables, a table entry one skips), and a
    copy of pdfminer's reading missed what pdfminer itself does (a font
    file tagged as an image, a filter after DCTDecode, a predictor between
    two inflates); each let pdfminer decode 40 MiB and more uncounted.
    Every time pdfminer reads a stream counts, so a content stream counts
    once for each page drawing it and a form once for each time it is
    drawn, since pdfminer interprets each again, while it builds a font
    written into the resources, rather than referred to, once a read, as it
    does one referred to, where it built it again for each page or form
    drawn, and the font it makes for each name the resources lack once a
    read too; each inflate counts, every step of a stream inflated more than
    once, and is refused past what is left, before it is held, the
    cross-reference and object streams pdfminer inflates opening the file
    included; and a stream counts what its decoding hands back past its
    last inflate. A refusal ends the read where it is made, whatever
    pdfminer or pdfplumber catch.

    What pdfminer lays out and holds is held too, since it grows with what
    the bytes draw, not with the bytes: a 6,5 kB card drawing 488 000 glyphs
    on a page held 1,1 GB. A card lists no more than :data:`_MAX_PAGES`
    pages; each glyph, form and image counts as it is built, up to
    :data:`_MAX_PAGE_OBJECTS` on a page and :data:`_MAX_CARD_OBJECTS` on the
    card; no path is painted, a card's text being read off its glyphs alone;
    and no stack holds more than :data:`_MAX_STACK` at once, arrays and
    dictionaries nest no deeper than :data:`_MAX_NESTING`, or
    :data:`_MAX_FILE_STACK` and :data:`_MAX_FILE_NESTING` reading the file
    itself, and a path not yet painted has no more than
    :data:`_MAX_PATH_SEGMENTS` segments. A parser's stack shows as nothing
    where pdfminer formats it, at each keyword it reads. It
    parses no more than :data:`_MAX_PARSED` tokens, references resolved,
    entries of the arrays and dictionaries they name and resources walked,
    a content stream's for each page drawing it and a
    form's for each draw, takes no more than :data:`_MAX_STEPS` steps,
    gathers no token, comment, line or inline image longer than
    :data:`_MAX_TOKEN_BYTES`, which it grows a byte or a buffer at a time,
    builds no more than :data:`_MAX_FONT_ENTRIES` entries of a card's
    fonts, an entry of a map counting once more for each character past
    its first, lays out no more than :data:`_MAX_CHARACTERS` characters of
    text, each glyph counting the characters its font maps it to, loads no
    more than :data:`_MAX_CMAPS` CMaps of its own,
    which it keeps for good, those the read added dropped once it ends,
    and makes no more than :data:`_MAX_SYMBOLS` names and keywords its
    tables lack, which it keeps with the read alone.
    pdfplumber's ``dedupe_chars`` finds each glyph it keeps at once, where
    it looked each one up in the page's list.
    """
    _hold_pdfminer_to_the_bound()
    with _held_to_the_bound() as reading:
        try:
            yield
        finally:
            # Only what this read added and the cache still holds: another
            # read in another thread may have loaded the same map since.
            for cache, key, held in reading.cached:
                if cache.get(key) is held:
                    cache.pop(key, None)
