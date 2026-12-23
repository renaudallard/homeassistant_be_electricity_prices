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

"""What a card's PDF streams may decode to, how many pages it may have,
what a reader may parse of it, build of its fonts and make of its text,
how many steps pdfminer may take, how long a token or line it may gather
and what it may lay out and hold of it, and how many lines pypdf may read
backwards, held to while pypdf, or pdfminer under pdfplumber, reads it.
The wrappers holding pypdf to it are in :mod:`._pdf_bound_pypdf`. What
pdfminer is held to on top of this, and the wrappers holding it, are in
:mod:`._pdf_bound_pdfminer`."""

from __future__ import annotations

import sys
import threading
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, SupportsIndex

from pypdf.errors import LimitReachedError
from pypdf.generic import EncodedStreamObject

from .base import ExtractorError

# What every stream of a card may decode to, together, counted as each
# reader reads it. Measured on 2026-11-19 across the 283 shipped fixtures:
# pdfminer counts at most 9,8 MB, for a 2,4 MB Bolt card, and pypdf 7,4 MB.
# Across the 4879 cards the archive held that day the most counted is
# 22,3 MB, pdfminer reading Frank's variable card for Flanders of April
# 2025, so this leaves about half as much again.
_MAX_DECODED_STREAM_BYTES = 32 * 1024 * 1024

# A damaged FlateDecode stream counts what it decodes to again, once for
# every this many bytes of the stream. zlib refuses one cut short or failing
# its checksum, and pdfminer then inflates it again a byte at a time,
# appending each piece to what it holds: a cost of its length times its
# output. The costliest the archive held on 2026-10-14, 211 kB decoding to
# 658 kB on Bolt's professional Plenty fixed card of June 2026, takes 12,6 s
# of CPU on a Raspberry Pi and counts 8,9 MB more.
# Under the bound one damaged stream can carry close to four times that
# length times output, which took 52 to 105 s for text, random bytes or
# blanks cut short.
_DAMAGED_FLATE_UNIT = 16384

# What an inflate is fed and drained at a time, and the widest predictor
# row pdfminer may hold for a stream narrower than that row.
_PIECE = 16384

# How a gzip stream starts, which pypdf inflates only a byte at a time.
_GZIP = b"\x1f\x8b"

# The most ASCII85 a stream may carry: decoding it takes about 90 bytes of
# memory for each, so 16 MiB of it peaked at 1,7 GiB. The largest a card
# carries is 2,2 kB.
_MAX_ASCII85_BYTES = 1024 * 1024

# The most pages a card may have, and the most layout objects, glyphs,
# forms and images, pdfminer may build for one page and for the whole card.
# A page costs pdfplumber about 15 ms with nothing on it, and pypdf 1,4 ms,
# so a 2 MB file of 20 000 empty pages took 302 s; a glyph holds about 3
# kB under pdfplumber, so a 6,5 kB card drawing 488 000 on a page held 1,1
# GB. Measured on 2026-10-15 as pdfplumber reads them, across the 179
# shipped fixtures and the 2488 cards the archive held: at most 5 pages,
# 11 213 objects on a page, Luminus' SmartFlex card for Wallonia of October
# 2026, and 17 374 on a card, Cociter's dynamic card of October 2026. On
# 2026-11-19 the 4879 cards the archive held reach 8 pages and 21 637
# objects on a card, DATS 24's Groen Variabel card of May 2026. These are
# six to ten times that: a page of 119 000 glyphs holds 437 MB and takes
# 56 s on a Raspberry Pi.
_MAX_PAGES = 50
_MAX_PAGE_OBJECTS = 120_000
_MAX_CARD_OBJECTS = 180_000

# The most a reader may parse of a card, counted as it parses, each time it
# does: under pdfminer every token but a comment of the file, of its content
# streams for each page drawing them and of a form each time it is drawn, of
# a font's maps and programs, and each font, colour space, form or image and
# procedure set of a page's or form's resources it walks for each draw, the
# kinds it reads of them, each reference it resolves and each line it reads
# backwards from the end of the file; under pypdf every operand and operator
# of a content stream each time it is interpreted, which from 7.0.1 it does
# only to one that can show text, every element of an
# array or dictionary, each byte its reader module passes over one at a
# time, the blanks and comments ahead of an object's header or of an object
# an object stream lists, each field of an entry it reads of a
# cross-reference stream, and each byte it reads again of an object stream.
# What the bytes draw cost even when it built nothing:
# 78 kB inflating to 32 MB of numbers no operator took held pypdf 238 s and
# 1,2 GB, and 3 MB of paths pdfminer does not paint took 45 s, while a
# 700-byte card naming an object that refers to itself had pdfminer resolve
# it for good. The most a card counts, measured below, is 1 177 730. This
# is about two and a half times that, since what it lets through is CPU: a token of a Bolt card costs
# pdfminer about 40 us on a Raspberry Pi, and of 30 kinds of operator made
# up to cost more none costs over a twentieth more but one showing a glyph
# for every four tokens, half as much again, which the object bound holds to
# 180 000 glyphs, so 3 million take about 140 s. A comment counts nothing:
# pdfminer passes over one in a time linear in its length, the decode bound
# and the download cap holding how many bytes it passes over, and
# _MAX_TOKEN_BYTES how long one may be. pypdf reads the header at every
# entry of a file's table as it opens it, and every object an object stream
# lists as it reads one of them, so a card naming one run of blanks again
# and again cost its entries times the run: 10 000 entries at 5000 blanks
# took 28,7 s, from a 5 kB file. A cross-reference stream writes an entry
# in as little as a byte, where only the bytes it inflated to counted, and
# pypdf keeps each entry and reads a header where it points: a million of
# them took 27,7 s and 215 MB, from a 1,3 kB file. Measured on 2026-11-19
# across the 283 shipped fixtures, with pypdf 6.20.1: it passes over
# 17 677 such bytes at most, on a Bolt card, and reads 17 703 such fields,
# on a DATS 24 card, and counts 912 876 at most with them, where it counted
# 892 347, and pdfminer 912 887, both on a Bolt card of 2,7 MB. Across the
# 4879 cards the archive held that day: 18 707 such bytes and 17 913 such
# fields at most, and 1 177 730 counted at most with them, where it counted
# 1 161 358, and pdfminer 1 177 205, both on a Bolt fixed card of October
# 2026 in French, of 4,2 MB. The entries of what a reference names
# (:func:`_followed`) took the most over the 364 fixtures of 2026-12-23 from
# 860 108 to 873 677 under pypdf and from 912 887 to 921 000 under pdfminer.
_MAX_PARSED = 3_000_000

# The most a reader may build of a card's fonts, counted as it builds them:
# each code a range of a font's ToUnicode map, encoding or widths gives, or
# its program's own tables, counted before the range is gone through, and
# under pypdf each code of a ToUnicode map once it is built. A code listed
# on its own is a token parsed, and a reader builds a font from a dictionary
# once a read. A range takes a line: 2,8 kB mapping 2^32 codes ran pdfminer
# out of memory after 52 s, and pypdf, which maps at most 100 000 codes for
# a font from 6.7.1, held 970 MB for 48 fonts of that many. Under pdfminer
# an entry of a map counts once more for each character past its first it
# maps to, since a range gives every code of it the characters its line
# names, up to 4 000: a 1 kB card holding one font of 65 536 codes so
# mapped held 500 MB, where the codes alone let 15 such fonts through.
# pypdf gives a code of a range at most 8. Measured as above: at most
# 196 659 under pdfminer and 198 676 under pypdf, Energy Knights' cards
# mapping three fonts of 65 536 codes each to a character apiece, and
# measured again on 2026-11-06 across the 243 shipped fixtures, at most 163
# characters past the first, on a Bolt card. This is about five times that:
# pypdf holds about 180 bytes a code.
_MAX_FONT_ENTRIES = 1_000_000

# The most characters of text a reader may make of a card, counted as they
# are made: each glyph's as pdfminer lays it out, and under pypdf each a
# font's map gives a character of a code shown, each an encoding gives a
# code past its first, from 7.3.1 its first too where the map lacks the
# code, and each space or line end pypdf puts between them.
# A glyph shows the characters its font maps its code to, which no other
# bound counts: a ToUnicode map gives a code up to 4 000 under pdfminer and
# 256 under pypdf, and an encoding gives it a glyph name as long as the card
# writes it, so a 4,8 kB card had pypdf make 1 024 000 000 characters and
# hold 1,1 GB, and a 1 kB card had pdfplumber lay out 32 000 000 and hold
# 2,7 GB. pypdf also copies all a page holds each time it ends a run of
# text, so in a time quadratic in the characters, and puts in, uncounted,
# a space for a wide gap between the strings of an array it shows, so a
# page holds up to twice what is counted: 99 000 runs of a glyph and such
# a space each, the most this lets through, took 65 s on a busy Raspberry
# Pi. Measured on 2026-11-06 across the 243 shipped fixtures:
# at most 17 037 under pdfminer and 17 321 under pypdf, both on Cociter's
# dynamic card of April 2026, while the longest text the archive held that
# day is the same card's of November 2026, 18 197 characters. On 2026-11-19
# the longest the archive held is 22 191 characters under pypdf, DATS 24's
# Groen Variabel card of May 2026. This is about four and a half times that.
_MAX_CHARACTERS = 100_000

# The longest token pdfminer may gather, a comment included, the longest
# line it may read forwards and the most data of an inline image: it grows
# each a byte or a buffer at a time, copying what it holds each time, so in
# a time quadratic in its length, while the parse count sees each as one
# object at most. 1 MB of inline image data took 352 s on a Raspberry Pi,
# from a file under 2 kB, and a stream saying it is empty carrying 16 MB
# with no line end 47 s. Measured as above: at most 1815 bytes, on a
# TotalEnergies card, lines of at most 140 bytes, and no card carries an
# inline image. This is about nine times that: 8 MB of strings this long
# took 29 s on a Raspberry Pi, where the same bytes in strings of 1 kB took
# 22 s.
_MAX_TOKEN_BYTES = 16 * 1024

# The most steps pdfminer's parsers may take reading a card, a step each
# time one looks at its buffer again. Most make or end a token, but a NUL
# byte, a lone ">", each escape in a string or a name and each line a parser
# reads take one each, which the parse count does not see: 2 MB of NUL bytes
# took 7,5 s on a Raspberry Pi, in the file itself held only by the download
# cap. Measured on 2026-11-19: at most 2 550 986 across the 283 shipped
# fixtures, on a Bolt card of 2,7 MB, and 3 310 682 across the 4879 cards
# the archive held, on the Bolt fixed card of October 2026 above. This is
# about two and a half times that: a step costs at most about 8,5 us, a line of a
# stream read to its end, so the most it lets through take about 68 s.
_MAX_STEPS = 8_000_000

# The most lines pypdf may read backwards from the end of a file, looking
# for its end marker and the pointer to its table. It reads a block of 8 kB
# for each, so a file of short lines with no end marker took about 9 s a
# MB on a Raspberry Pi, with nothing counting it. Measured as above: 4 at
# most. pypdf itself reads up to 1000 more recovering a broken pointer past
# up to 1000 end markers repeated, which this lets through: 4096 lines take
# about 70 ms.
_MAX_LINES_BACK = 4096


def _over_the_bound() -> str:
    return (
        f"PDF streams decode to more than {_MAX_DECODED_STREAM_BYTES} bytes; "
        "refusing to read them"
    )


def _inflate(
    data: bytes, room: int, wbits: int = zlib.MAX_WBITS
) -> tuple[bytes, bool, bool]:
    """``data`` inflated, refused past ``room`` bytes, whether zlib read it
    to its end, checksum included, the way a one-shot ``zlib.decompress``
    has to, and whether zlib failed on it rather than found it cut short.
    Fed and drained a :data:`_PIECE` at a time, so no more than ``room`` is
    ever held, and a stream zlib refuses keeps all it inflated to but the
    last piece: inflated in one call, one failing its checksum came back
    empty, and the weight of a damaged stream with it."""
    inflater = zlib.decompressobj(wbits)
    out = bytearray()
    try:
        for start in range(0, len(data), _PIECE):
            pending = data[start : start + _PIECE]
            while pending and not inflater.eof:
                out += inflater.decompress(pending, _PIECE)
                pending = inflater.unconsumed_tail
                if len(out) > room:
                    raise ExtractorError(_over_the_bound())
            if inflater.eof:
                break
        out += inflater.flush()
    except zlib.error:
        return bytes(out), False, True
    if len(out) > room:
        raise ExtractorError(_over_the_bound())
    return bytes(out), inflater.eof, False


def _damaged(again: int, length: int) -> int:
    """What a damaged FlateDecode stream ``length`` bytes long counts on top
    of what it inflated to: ``again`` once more for every
    :data:`_DAMAGED_FLATE_UNIT` of its length, for a reader inflating it
    again a byte at a time."""
    return again * max(length, _DAMAGED_FLATE_UNIT) // _DAMAGED_FLATE_UNIT


class _Refused(BaseException):
    """A refusal on its way out of the readers, which catch any Exception
    in places: pypdf goes on to a form's next draw past one, logging it
    each time (99 984 lines for one file), and pdfplumber past one in a
    file's metadata. :func:`_held_to_the_bound` turns it back into the
    refusal, and nothing raises it outside one."""


@dataclass
class _Reading:
    """What is left of the bound while a card is read, the refusal that
    ended it, for each stream being decoded, innermost last, what its last
    inflate handed back, counted already, under pypdf which stream that is,
    the fonts built so far, by the dictionary they were built from, the
    CMaps of its own pdfminer loaded, by name, each entry the read added
    to pdfminer's caches of them, by cache and key, with what it holds,
    and the names and keywords pdfminer made for the read, by the kind
    it made and the name.

    Every refusal is made here, so it is an error of the copy of this
    module the read was started from, whichever copy put the wrappers in
    place."""

    left: int
    refusal: ExtractorError | None = None
    pages: int = 0
    built: int = 0
    parsed: int = 0
    steps: int = 0
    font_entries: int = 0
    characters: int = 0
    lines_back: int = 0
    run: int | None = None
    inflated: list[int] = field(default_factory=list)
    streams: list[EncodedStreamObject] = field(default_factory=list)
    fonts: dict[int, tuple[Any, Any]] = field(default_factory=dict)
    cmaps: set[str] = field(default_factory=set)
    cached: list[tuple[dict[str, Any], str, Any]] = field(default_factory=list)
    symbols: dict[tuple[Any, Any], Any] = field(default_factory=dict)

    def refuse(self, message: str) -> _Refused:
        if self.refusal is None:
            self.refusal = ExtractorError(message)
        return _Refused()

    def charge(self, cost: int) -> None:
        self.left -= cost
        if self.left < 0:
            raise self.refuse(_over_the_bound())

    def list_page(self, count: int) -> None:
        """Refuse a reader listing its ``count``-th page, past
        :data:`_MAX_PAGES`."""
        if count > _MAX_PAGES:
            raise self.refuse(
                f"PDF has more than {_MAX_PAGES} pages; refusing to read it"
            )

    def build(self, on_page: int) -> None:
        """Count a layout object built, the page's ``on_page``-th."""
        self.built += 1
        if on_page > _MAX_PAGE_OBJECTS or self.built > _MAX_CARD_OBJECTS:
            raise self.refuse(
                f"PDF lays out more than {_MAX_PAGE_OBJECTS} objects on a "
                f"page or {_MAX_CARD_OBJECTS} in all; refusing to read it"
            )

    def parse(self, count: int = 1) -> None:
        """Count ``count`` objects parsed, or resources walked."""
        self.parsed += count
        if self.parsed > _MAX_PARSED:
            raise self.refuse(
                f"PDF has a reader parse more than {_MAX_PARSED} objects; "
                "refusing to read it"
            )

    def step(self, parser: Any) -> None:
        """Refuse the card once pdfminer's parsers have taken more than
        :data:`_MAX_STEPS` steps, or once the token, line or inline image
        ``parser`` gathers is past :data:`_MAX_TOKEN_BYTES`, checked as it
        has read through its buffer: a line or an inline image is as long as
        what it read through gathering it."""
        if self.steps > _MAX_STEPS:
            raise self.refuse(
                f"PDF has pdfminer take more than {_MAX_STEPS} steps; "
                "refusing to read it"
            )
        if self.run is None:
            length = len(parser._curtoken)
        else:
            self.run = length = self.run + len(parser.buf)
        if length > _MAX_TOKEN_BYTES:
            raise self.refuse(
                f"PDF has pdfminer gather a token, line or inline image over "
                f"{_MAX_TOKEN_BYTES} bytes; refusing to read it"
            )

    def font(self, spec: Any, build: Callable[[], Any]) -> Any:
        """The font ``build`` makes of the dictionary ``spec``, made once a
        read: a reader makes the same dictionary into the same font each
        time."""
        key = id(spec)
        if key not in self.fonts:
            self.fonts[key] = (spec, build())
        return self.fonts[key][1]

    def read_back(self) -> None:
        """Count a line pypdf reads backwards from the end of the file."""
        self.lines_back += 1
        if self.lines_back > _MAX_LINES_BACK:
            raise self.refuse(
                f"PDF has pypdf read more than {_MAX_LINES_BACK} lines backwards; "
                "refusing to read it"
            )

    def make_font(self, entries: int) -> None:
        """Count ``entries`` built for a font."""
        self.font_entries += entries
        if self.font_entries > _MAX_FONT_ENTRIES:
            raise self.refuse(
                f"PDF has a reader build more than {_MAX_FONT_ENTRIES} font "
                "entries; refusing to read it"
            )

    def show(self, characters: int) -> None:
        """Count ``characters`` of text made."""
        self.characters += characters
        if self.characters > _MAX_CHARACTERS:
            raise self.refuse(
                f"PDF has a reader make more than {_MAX_CHARACTERS} characters "
                "of text; refusing to read it"
            )

    def hold(self, count: int, most: int) -> None:
        """Refuse the card once pdfminer holds ``count`` of something, past
        ``most``."""
        if count > most:
            raise self.refuse(
                f"PDF has pdfminer hold more than {most} items at once; "
                "refusing to read it"
            )

    def inflate(
        self, data: bytes, wbits: int = zlib.MAX_WBITS
    ) -> tuple[bytes, bool, bool]:
        """``data`` inflated within what is left of the bound and counted,
        whether zlib read it whole, and whether it failed on it."""
        try:
            out, whole, failed = _inflate(data, self.left, wbits)
        except ExtractorError as err:
            raise self.refuse(str(err)) from None
        if self.inflated:
            self.inflated[-1] = len(out)
        self.charge(len(out))
        return out, whole, failed


# What the wrappers _pdf_bound_pypdf and _pdf_bound_pdfminer put on pypdf and on
# pdfminer carry: the card being read in this thread, or None outside one,
# the readers being held to the bound only then, and the lock pdfminer is
# wrapped under. A second copy of this module, as the live check loads
# under a package of its own, finds them there and reads through the same
# wrappers, rather than wrapping the readers again and having each read
# counted once for every copy. So does the gas integration's copy of it,
# with both integrations installed: a second set of wrappers would put its
# own in place of some of the first's, pdfminer's zlib, its tables of names
# and the font modules' range, and leave the other integration's reads
# held to none of them.
_MARK = "_be_electricity_prices_bound"
_READING: ContextVar[_Reading | None]
_HOLDING: threading.Lock
_READING, _HOLDING = getattr(EncodedStreamObject.get_data, _MARK, None) or (
    ContextVar[_Reading | None]("_READING", default=None),
    threading.Lock(),
)


def _refused_while_reading(name: str, decode: Any) -> Any:
    """``decode``, refused while a card is read: the readers never decode it
    on an image to read text, pdfminer runs it in pure Python with no limit,
    and no other stream of a card carries it."""

    def refused(*args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            raise reading.refuse(
                f"PDF carries a {name} stream outside an image; refusing to read it"
            )
        return decode(*args, **kwargs)

    return refused


def _ascii85_held(decode: Any) -> Any:
    """``decode``, refused while a card is read on more than
    :data:`_MAX_ASCII85_BYTES` of ASCII85, whatever filter made them."""

    def held(data: bytes, *args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is not None and len(data) > _MAX_ASCII85_BYTES:
            raise reading.refuse(
                f"PDF carries an ASCII85 stream over {_MAX_ASCII85_BYTES} bytes; "
                "refusing to read it"
            )
        return decode(data, *args, **kwargs)

    return held


def _parsed(parse: Any) -> Any:
    """``parse``, counted while a card is read as one object parsed."""

    def counted(*args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            reading.parse()
        return parse(*args, **kwargs)

    return counted


def _entries(value: Any) -> int:
    """How many entries ``value`` holds, those of the arrays and
    dictionaries written in it included, and none a reference names."""
    count = 0
    inside = [value]
    while inside:
        held = inside.pop()
        if isinstance(held, dict):
            held = held.values()
        elif not isinstance(held, (list, tuple)):
            continue
        count += len(held)
        inside += (entry for entry in held if isinstance(entry, (dict, list, tuple)))
    return count


def _followed(resolve: Any) -> Any:
    """``resolve``, by which a reader follows a reference, counted while a
    card is read as one object parsed for each entry of what it names: a
    reader copies, walks or shows an array again at each reference to it,
    where it counted where it is written alone. One of 19 000 numbers a
    page's box named 3000 times took 57 s and 1,4 GB, from a 62 kB file."""

    def counted(*args: Any, **kwargs: Any) -> Any:
        value = resolve(*args, **kwargs)
        reading = _READING.get()
        if reading is not None and isinstance(value, (dict, list)):
            # Kept with the value, so that no other takes its id meanwhile.
            sizes = vars(reading).setdefault("sizes", {})
            if id(value) not in sizes:
                sizes[id(value)] = (value, _entries(value))
            reading.parse(sizes[id(value)][1])
        return value

    setattr(counted, _MARK, True)
    return counted


def _font_range(*args: SupportsIndex) -> range:
    """``range``, as the readers' font modules find it ahead of the builtin
    one, every loop of theirs building a font going through it: counted
    while a card is read, as that many entries built, before it is gone
    through."""
    span = range(*args)
    reading = _READING.get()
    if reading is not None:
        try:
            entries = len(span)
        except OverflowError:
            entries = sys.maxsize
        reading.make_font(entries)
    return span


def _stepped(fill: Any) -> Any:
    """``fill``, the method a pdfminer parser runs at each step, looking at
    its buffer again, counted while a card is read, and what the parser
    gathers checked first once it has read through its buffer."""

    def filled(self: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            reading.steps += 1
            if reading.steps > _MAX_STEPS or self.charpos >= len(self.buf):
                reading.step(self)
        return fill(self)

    return filled


def _show(reading: _Reading, characters: int) -> None:
    """Count ``characters`` of text made on ``reading``, where its bound
    counts them: the copy of this module that started the read may come
    from a release of the other integration that counts none."""
    show = getattr(reading, "show", None)
    if show is not None:
        show(characters)


@contextmanager
def _held_to_the_bound() -> Iterator[_Reading]:
    """Hold the readers to :data:`_MAX_DECODED_STREAM_BYTES` while the card
    is read inside this block, the read it yields, and raise the refusal
    that ended the read whatever a reader made of it. pypdf reaching one of
    its own limits is refused too, under pypdf's own words for it."""
    reading = _Reading(_MAX_DECODED_STREAM_BYTES)
    token = _READING.set(reading)
    try:
        yield reading
    except _Refused:
        pass
    except Exception as err:
        # One the read raised past a refusal, as it let go of what it held.
        if reading.refusal is not None:
            raise reading.refusal from err
        if isinstance(err, LimitReachedError):
            raise ExtractorError(
                f"PDF reaches a limit of pypdf ({err}); refusing to read it"
            ) from err
        raise
    finally:
        _READING.reset(token)
    if reading.refusal is not None:
        raise reading.refusal
