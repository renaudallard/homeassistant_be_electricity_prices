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

"""The wrappers holding pypdf to the bound :mod:`._pdf_bound` counts
while a card is read: what it decodes, parses, passes over and reads
again, the fonts it loads and builds and the text it makes."""

from __future__ import annotations

import importlib
import inspect
import os
import re
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from weakref import WeakKeyDictionary

from pypdf import PageObject
from pypdf import _cmap as pypdf_cmap
from pypdf import _reader as pypdf_reader
from pypdf import filters as pypdf_filters
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    EncodedStreamObject,
    IndirectObject,
    StreamObject,
)
from pypdf.generic import _data_structures as pypdf_structures

from ._pdf_bound import (
    _GZIP,
    _HOLDING,
    _MARK,
    _READING,
    _ascii85_held,
    _damaged,
    _followed,
    _font_range,
    _held_to_the_bound,
    _parsed,
    _refused_while_reading,
    _show,
)

# What a font pypdf loads counts. pypdf loads every font a page or form
# names each time it is drawn, reading its widths and encoding again, which
# no stream holds: a 3 kB file naming one font 200 times in a form drawn
# 200 times took 10,8 s. A load costs about what pypdf spends on a few
# hundred bytes of content, and the most any fixture loads is 321, an OCTA+
# card of four pages and six forms.
_FONT_LOAD_BYTES = 1024

# What an entry of a cross-reference table counts, about what pypdf holds
# for one: it reads every entry a table declares into its dictionaries
# before anything else counts, 150 to 210 bytes each, so a table of
# 1 000 000 entries, a 20 MB file, held 170 MB more and took 7,3 s. The
# most a fixture's tables declare is 5972, a DATS 24 card.
_TABLE_ENTRY_BYTES = 200

# pypdf's font module, in its generic package from 6.20.0 and beside its
# CMaps before.
try:
    pypdf_font: Any = importlib.import_module("pypdf.generic._font")
except ModuleNotFoundError:
    pypdf_font = importlib.import_module("pypdf._font")
# Where pypdf's text extraction keeps the state of a page it reads.
pypdf_extractor: Any = importlib.import_module("pypdf._text_extraction._text_extractor")


def _passed_over(skip: Any) -> Any:
    """``skip``, by which pypdf's reader module passes over blanks or a
    comment a byte at a time, counted while a card is read as one object
    parsed for each byte it read."""

    def counted(stream: Any) -> Any:
        reading = _READING.get()
        if reading is None:
            return skip(stream)
        start = stream.tell()
        found = skip(stream)
        reading.parse(stream.tell() - start)
        return found

    return counted


def _read_again(read: Any) -> Any:
    """``read``, by which pypdf's reader module reads an object, counted
    while a card is read as one object parsed for each byte it reads again
    of an object stream: pypdf reads every object a stream lists each time
    it reads one of them, keeping none the file's table does not give that
    stream, so a stream listing one string again and again cost its
    entries times the string, each one object parsed. 5000 bytes listed 500
    times took 2,9 s, from a 430-byte file. A stream listing each object
    once, as every shipped fixture's and every archived card's does on
    2026-11-19, counts nothing."""
    read_to: WeakKeyDictionary[Any, int] = WeakKeyDictionary()

    def counted(stream: Any, pdf: Any, *args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        # The file itself, which is all pypdf reads until it has opened it
        # and names it as its stream.
        if reading is None or stream is getattr(pdf, "stream", stream):
            return read(stream, pdf, *args, **kwargs)
        start = stream.tell()
        try:
            return read(stream, pdf, *args, **kwargs)
        finally:
            end, before = stream.tell(), read_to.get(stream, 0)
            read_to[stream] = max(end, before)
            reading.parse(max(min(end, before) - start, 0))

    return counted


def _copied(copy: Any) -> Any:
    """``copy``, by which pypdf's reader module copies the whole file, for
    each search it makes of it and for each line of a table it cannot
    read, once a table from 6.21.2, counted while a card is read as that
    many bytes decoded: 4000 such lines took 19,9 s in a file of 2 MB. No
    shipped fixture, nor any of the 4879 cards the archive held on
    2026-11-19, has pypdf make a copy."""

    def counted(*args: Any, **kwargs: Any) -> Any:
        data = copy(*args, **kwargs)
        # A view of the file, which a refusal's traceback would keep open.
        del args, kwargs
        reading = _READING.get()
        if reading is not None:
            reading.charge(len(data))
        return data

    return counted


def _rebuilt(rebuild: Any) -> Any:
    """``_rebuild_xref_table``, by which pypdf's reader rebuilds the
    cross-reference table of a file whose table it cannot read, looking
    through the whole file for every object and trailer and reading each,
    counted while a card is read as the file's length decoded, before it
    runs. With strict off, as the plain reader opens a card, pypdf rebuilds
    it once for each generation of a table not starting at object 0 whose
    entry it cannot read, and only the objects it read counted: 2000
    rebuilds of a file of 1 MB took 4,3 s, and 30 000 of one of 600 kB
    46 s. Of the 326 shipped fixtures, 17, Luminus cards of 180 to 220 kB,
    have pypdf rebuild it once."""

    def counted(self: Any, stream: Any, *args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            at = stream.tell()
            length = stream.seek(0, os.SEEK_END)
            stream.seek(at)
            reading.charge(length)
        return rebuild(self, stream, *args, **kwargs)

    return counted


def _sized(handle_size: Any) -> Any:
    """``_read_standard_xref_table__handle_size``, by which pypdf's reader
    reads how many entries a section of a cross-reference table declares,
    counted while a card is read as :data:`_TABLE_ENTRY_BYTES` decoded for
    each, before pypdf reads them."""

    def counted(self: Any, stream: Any, *args: Any, **kwargs: Any) -> Any:
        size = handle_size(self, stream, *args, **kwargs)
        reading = _READING.get()
        if reading is not None and isinstance(size, int) and size > 0:
            reading.charge(size * _TABLE_ENTRY_BYTES)
        return size

    return counted


class _FileSearch:
    """``re`` as pypdf's reader module sees it, which only searches the
    whole file with it, a copy it makes each time, for an object its table
    lacks or misplaces, and keeps no note of one it did not find: while a
    card is read each search counts the file's length as bytes decoded.
    2000 references to an object not defined took 60 s in a file of 2 MB,
    each counting as one object parsed. No shipped fixture, nor any of
    the 4879 cards the archive held on 2026-11-19, has pypdf make one.
    From 7.3.0 pypdf no longer searches with it: it copies the file once a
    read and scans it for every object at once, and only that copy
    counts."""

    def __getattr__(self, name: str) -> Any:
        return getattr(re, name)

    @staticmethod
    def search(pattern: Any, string: Any, *args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            reading.charge(len(string))
        return re.search(pattern, string, *args, **kwargs)


class _CountedTokens:
    """The pattern by which pypdf from 7.3.0 matches the numbers, names and
    operators of a content stream, outside its ``read_object``: while a
    card is read each token it matches counts as one object parsed. pypdf
    holds a content stream to 2 million tokens, but not a read: a form of
    1,9 million drawn ten times took 85 s on a Raspberry Pi, held only by
    the decode bound."""

    def __init__(self, pattern: re.Pattern[bytes]) -> None:
        self._pattern = pattern
        setattr(self, _MARK, True)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pattern, name)

    def match(self, *args: Any, **kwargs: Any) -> re.Match[bytes] | None:
        found = self._pattern.match(*args, **kwargs)
        if found is not None:
            reading = _READING.get()
            if reading is not None:
                reading.parse()
        return found


class _Shown(dict[Any, Any]):
    """A font's encoding or character map as pypdf shows a card's codes
    through it: while a card is read, each value it hands out counts the
    characters it holds past the first ``free``, as it is handed out. pypdf
    looks each code of a string up in the encoding, then each character
    that gives up in the map, where it counts, so an encoding's value counts
    only the characters past its first. From 7.3.1 it looks a code up in
    the encoding only when the map lacks it, and :func:`_made_text` counts
    the rest. pypdf joins what a string's codes give only once it has
    looked up the whole string, so the text it joins could not be counted
    before it was held."""

    def __init__(self, mapping: dict[Any, Any], free: int) -> None:
        super().__init__(mapping)
        self._free = free

    def get(self, key: Any, default: Any = None, /) -> Any:
        return self._shown(super().get(key, default))

    def __getitem__(self, key: Any, /) -> Any:
        return self._shown(super().__getitem__(key))

    def _shown(self, value: Any) -> Any:
        reading = _READING.get()
        if reading is not None and isinstance(value, str) and len(value) > self._free:
            _show(reading, len(value) - self._free)
        return value


# What pypdf's check of a move is handed first and where it takes what the
# page holds, from pypdf 6.7.1 to 7.2.0 at least. The check is left as it
# is should a release name other arguments there, or have none.
_PAGE_ARGUMENT = 6
_CHECK_ARGUMENTS = {0: "text", _PAGE_ARGUMENT: "output"}


def _tail_only(check: Any) -> Any:
    """``check``, the function pypdf runs for each move or string shown to
    tell whether it starts a line or a word, handed while a card is read
    only the last character of what the page holds rather than all of it,
    and the space or line end it puts in counted as characters made. It
    reads no more than that character, and appends to the page a line it
    ends, but making the two one string to take that character copied the
    whole page each time: on a page holding 400 000 characters, 20 000
    moves that went nowhere took 6,4 s on a Raspberry Pi. What it appends is
    put back on the page, so the page reads as it did. A move to the right
    puts a space in and one down ends the line, with no glyph shown, so
    moves alone grew a page by a character each: 80 000 pairs of them took
    15 s."""

    def checked(*args: Any, **kwargs: Any) -> Any:
        reading = _READING.get()
        if reading is None or len(args) <= _PAGE_ARGUMENT:
            return check(*args, **kwargs)
        page = args[_PAGE_ARGUMENT]
        tail = page[-1:]
        text, ended, *rest = check(
            *args[:_PAGE_ARGUMENT], tail, *args[_PAGE_ARGUMENT + 1 :], **kwargs
        )
        _show(reading, max(len(text) + len(ended) - len(tail) - len(args[0]), 0))
        return (text, page + ended[len(tail) :], *rest)

    return checked


def _count_pypdf_text() -> None:
    """Have pypdf count the characters of text it makes while a card is
    read, through the encoding and map of each ``Font`` it makes, and hand
    its text extractor's ``crlf_space_check`` only the last character of
    the page. Done once whatever the copy of this module, over the other
    wrappers too where a release of either integration from before put
    them in place without these."""
    font = pypdf_font.Font
    if hasattr(font.__init__, _MARK):
        return
    made = font.__init__

    def make(self: Any, *args: Any, **kwargs: Any) -> None:
        # Every font pypdf shows a code through, the one it stands in for
        # a font a page lacks included. Only an encoding giving a code
        # more than a character can make more of a string than its codes,
        # and counting each code through it cost a string of 4 MB 2,5 s
        # more on a Raspberry Pi.
        made(self, *args, **kwargs)
        if _READING.get() is not None:
            encoding = self.encoding
            if isinstance(encoding, dict) and any(
                isinstance(value, str) and len(value) > 1 for value in encoding.values()
            ):
                self.encoding = _Shown(encoding, 1)
            self.character_map = _Shown(self.character_map, 0)

    extractor = vars(pypdf_extractor)
    check = extractor.get("crlf_space_check")
    named = dict(enumerate(inspect.signature(check).parameters)) if check else {}
    if all(named.get(at) == name for at, name in _CHECK_ARGUMENTS.items()):
        extractor["crlf_space_check"] = _tail_only(check)
    setattr(make, _MARK, True)
    font.__init__ = make


def _made_text(make_text: Any) -> Any:
    """``get_unicode_characters``, by which pypdf makes the text of the
    codes of a string shown from 7.3.1, counted while a card is read: each
    character it hands back but those the font's map and encoding counted
    handing them out. It gives a code its font's ToUnicode map lacks what
    the encoding gives it, no longer looked up in the map, where it
    counted: 40 000 runs of 50 characters of Helvetica, which has no map,
    read to 2 000 000 characters in 7,3 s."""

    def counted(self: Any, codes: Any) -> Any:
        reading = _READING.get()
        if reading is None:
            return make_text(self, codes)
        before = getattr(reading, "characters", 0)
        characters = make_text(self, codes)
        handed = getattr(reading, "characters", 0) - before
        _show(reading, max(sum(map(len, characters)) - handed, 0))
        return characters

    return counted


def _count_pypdf_codes() -> None:
    """Have pypdf count the characters of text it makes of a string's codes
    through ``Font.get_unicode_characters``, which it has from 7.3.1, as
    :func:`_made_text` says. Done once whatever the copy of this module,
    over the other wrappers too where a release of either integration from
    before put them in place without this one."""
    font = pypdf_font.Font
    make_text = getattr(font, "get_unicode_characters", None)
    if make_text is None or hasattr(make_text, _MARK):
        return
    counted = _made_text(make_text)
    setattr(counted, _MARK, True)
    font.get_unicode_characters = counted


def _count_pypdf_reader() -> None:
    """Have pypdf count as parsed, while a card is read, each byte its
    reader module passes over a byte at a time, through its
    ``read_non_whitespace``, ``skip_over_whitespace`` and
    ``skip_over_comment``, and each field of an entry it reads of a
    cross-reference stream, through its ``convert_to_int``, and each byte
    it reads again of an object stream, through its ``read_object``, and
    as decoded
    the file's length for each search it makes of the whole file, through
    its ``re``, and for each copy it makes of it, through its
    ``get_stream_data`` or, up to 6.21.1, the ``bytes`` it finds ahead of
    the builtin one, which the module calls for nothing else. Done once whatever the copy of this module, over the other
    wrappers too where a release of either integration from before put them
    in place without these."""
    reader = vars(pypdf_reader)
    if hasattr(reader["skip_over_whitespace"], _MARK):
        return
    for name in ("read_non_whitespace", "skip_over_whitespace", "skip_over_comment"):
        reader[name] = _passed_over(reader[name])
    reader["convert_to_int"] = _parsed(reader["convert_to_int"])
    reader["read_object"] = _read_again(reader["read_object"])
    reader["re"] = _FileSearch()
    copy = "get_stream_data" if "get_stream_data" in reader else "bytes"
    reader[copy] = _copied(reader.get(copy, bytes))
    setattr(reader["skip_over_whitespace"], _MARK, True)


def _count_pypdf_rebuilds() -> None:
    """Have pypdf count each rebuild of a file's cross-reference table while
    a card is read, as :func:`_rebuilt` says. Done once whatever the copy of
    this module, over the other wrappers too where a release of either
    integration from before put them in place without this one."""
    reader = pypdf_reader.PdfReader
    rebuild = getattr(reader, "_rebuild_xref_table", None)
    if rebuild is None or hasattr(rebuild, _MARK):
        return
    counted = _rebuilt(rebuild)
    setattr(counted, _MARK, True)
    reader._rebuild_xref_table = counted  # type: ignore[method-assign]


def _count_pypdf_tables() -> None:
    """Have pypdf count the entries each section of a cross-reference table
    declares while a card is read, as :func:`_sized` says, through the
    method it reads that with from 6.21.2. Done once whatever the copy of
    this module, over the other wrappers too where a release of either
    integration from before put them in place without this one."""
    reader = pypdf_reader.PdfReader
    handle_size = getattr(reader, "_read_standard_xref_table__handle_size", None)
    if handle_size is None or hasattr(handle_size, _MARK):
        return
    counted = _sized(handle_size)
    setattr(counted, _MARK, True)
    reader._read_standard_xref_table__handle_size = counted  # type: ignore[method-assign]


def _count_pypdf_content() -> None:
    """Have pypdf count as parsed, while a card is read, each token of a
    content stream it matches through its ``generic`` module's
    ``_CONTENT_STREAM_SIMPLE_TOKEN``, which it has from 7.3.0. Done once
    whatever the copy of this module, over the other wrappers too where a
    release of either integration from before put them in place without
    this one."""
    structures = vars(pypdf_structures)
    pattern = structures.get("_CONTENT_STREAM_SIMPLE_TOKEN")
    if pattern is not None and not hasattr(pattern, _MARK):
        structures["_CONTENT_STREAM_SIMPLE_TOKEN"] = _CountedTokens(pattern)


def _count_pypdf_references() -> None:
    """Have pypdf count what each reference it follows names, as
    :func:`_followed` says. Done once whatever the copy of this module, over
    the other wrappers too where a release of either integration from before
    put them in place without this one."""
    if not hasattr(IndirectObject.get_object, _MARK):
        IndirectObject.get_object = _followed(IndirectObject.get_object)  # type: ignore[method-assign]


def _count_pypdf_failures() -> None:
    """Have pypdf count the length of a stream it fails to decode, each time
    it does while a card is read: it keeps nothing of one, so it decodes a
    form that fails again at each draw. A 95 kB file drawing one 3200 times
    ran past 60 s with nothing counted. The filters ahead of the one that fails
    have run too, on the stream or on what the inflate counted here made of it,
    so both lengths count once per filter. Done once whatever the copy of this
    module, over the other wrappers too where a release of either
    integration from before put them in place without this one."""
    decode = pypdf_filters.decode_stream_data
    if hasattr(decode, _MARK):
        return

    def counted(stream: StreamObject) -> bytes:
        reading = _READING.get()
        left = 0 if reading is None else reading.left
        try:
            return decode(stream)
        except Exception:
            if reading is not None:
                filters = stream.get("/Filter")
                if isinstance(filters, IndirectObject):
                    filters = filters.get_object()
                steps = len(filters) if isinstance(filters, ArrayObject) else 1
                inflated = left - reading.left
                reading.charge((len(stream._data) + inflated) * steps)
            raise

    setattr(counted, _MARK, True)
    pypdf_filters.decode_stream_data = counted


def _refuse_pypdf_brotli() -> None:
    """Have pypdf refuse Brotli while a card is read, as it does the other
    filters no card uses (:func:`_hold_pypdf_to_the_bound`): a filter behind
    it hides from the count what it decodes to. Done once whatever the copy
    of this module, over the other wrappers too where a release of either
    integration from before put them in place without this one."""
    brotli = pypdf_filters.BrotliDecode
    if hasattr(brotli.decode, _MARK):
        return
    refused = _refused_while_reading("Brotli", brotli.decode)
    setattr(refused, _MARK, True)
    brotli.decode = staticmethod(refused)  # type: ignore[method-assign]


def _hold_pypdf_to_the_bound() -> None:
    """Have pypdf held to the bound while a card is read, and left as it is
    otherwise. Every stream it reads goes through ``get_data``, every one it
    inflates through ``pypdf.filters.decompress``, every font it loads
    through ``Font.from_font_resource``, every page it lists through
    ``PageObject``, every operand, operator, and element of an array or
    dictionary it parses through its ``generic`` module's ``read_object``
    and ``read_until_regex``, or as :func:`_count_pypdf_content` says,
    every line it reads backwards from the end of
    the file through its reader module's ``read_previous_line``, every font
    map it builds through ``_parse_to_unicode`` and every loop building a
    font through its font modules' ``range``, every character of text it
    makes as :func:`_count_pypdf_text` and :func:`_count_pypdf_codes` say,
    every stream it fails to decode as :func:`_count_pypdf_failures` says,
    and what its reader module reads as :func:`_count_pypdf_reader`,
    :func:`_count_pypdf_rebuilds` and :func:`_count_pypdf_tables` say.
    Done once whatever the copy of this module."""
    _count_pypdf_text()
    _count_pypdf_codes()
    _count_pypdf_reader()
    _count_pypdf_rebuilds()
    _count_pypdf_tables()
    _count_pypdf_content()
    _count_pypdf_references()
    _count_pypdf_failures()
    _refuse_pypdf_brotli()
    if hasattr(EncodedStreamObject.get_data, _MARK):
        return
    decompress = pypdf_filters.decompress

    def inflate(data: bytes) -> bytes:
        reading = _READING.get()
        if reading is None:
            return decompress(data)
        # Either header, as pypdf's recovery reads a gzip one too.
        out, whole, failed = reading.inflate(data, zlib.MAX_WBITS | 32)
        if whole:
            return out
        # pypdf hands back what a stream cut short inflates to, and goes on
        # past a failure, or a gzip header, a byte at a time to the end of
        # the stream, so its length counts too. Either way it hands back no
        # more than the inflate counted above and the piece zlib dropped
        # refusing it.
        if failed or data.startswith(_GZIP):
            reading.charge(_damaged(len(out) + len(data), len(data)))
        recovered = bytes(decompress(data))
        reading.charge(max(len(recovered) - len(out), 0))
        if reading.inflated:
            reading.inflated[-1] = len(recovered)
        return recovered

    get_encoded = EncodedStreamObject.get_data
    get_decoded = DecodedStreamObject.get_data

    def read_encoded(self: EncodedStreamObject) -> bytes:
        reading = _READING.get()
        if reading is None:
            return get_encoded(self)
        reading.inflated.append(0)
        reading.streams.append(self)
        try:
            data = get_encoded(self)
        finally:
            inflated = reading.inflated.pop()
            reading.streams.pop()
        # A read counted its inflates as they ran, and counts what it hands
        # back past the last of them: all of it for a stream decoded
        # already.
        reading.charge(max(len(data) - inflated, 0))
        return data

    def read_decoded(self: StreamObject) -> bytes:
        data = get_decoded(self)
        reading = _READING.get()
        # Every read counts but the one a stream makes of its own decoding,
        # counted with it.
        if reading is not None and not (
            reading.streams and reading.streams[-1].decoded_self is self
        ):
            reading.charge(len(data))
        return data

    listed = PageObject.__init__

    def page(self: PageObject, *args: Any, **kwargs: Any) -> None:
        listed(self, *args, **kwargs)
        reading = _READING.get()
        if reading is not None:
            reading.pages += 1
            reading.list_page(reading.pages)

    font = pypdf_font.Font
    load = font.from_font_resource.__func__

    def loaded(cls: Any, pdf_font_dict: Any) -> Any:
        reading = _READING.get()
        if reading is None:
            return load(cls, pdf_font_dict)
        reading.charge(_FONT_LOAD_BYTES)
        return reading.font(pdf_font_dict, lambda: load(cls, pdf_font_dict))

    for decoder, label in (
        (pypdf_filters.LZWDecode, "LZW"),
        (pypdf_filters.RunLengthDecode, "run-length"),
        (pypdf_filters.CCITTFaxDecode, "CCITT fax"),
        (pypdf_filters.JBIG2Decode, "JBIG2"),
    ):
        decoder.decode = staticmethod(  # type: ignore[method-assign]
            _refused_while_reading(label, decoder.decode)
        )
    pypdf_filters.ASCII85Decode.decode = staticmethod(  # type: ignore[method-assign]
        _ascii85_held(pypdf_filters.ASCII85Decode.decode)
    )
    parse_map = pypdf_cmap._parse_to_unicode

    def mapped(*args: Any, **kwargs: Any) -> Any:
        # Counted once built, pypdf building no more than 100 000 codes
        # for a map.
        built = parse_map(*args, **kwargs)
        reading = _READING.get()
        if reading is not None:
            reading.make_font(len(built[1]))
        return built

    for module in (pypdf_cmap, pypdf_font):
        vars(module)["range"] = _font_range
    vars(pypdf_cmap)["_parse_to_unicode"] = mapped
    previous_line = vars(pypdf_reader)["read_previous_line"]

    def read_back(stream: Any) -> Any:
        reading = _READING.get()
        if reading is not None:
            reading.read_back()
        return previous_line(stream)

    vars(pypdf_reader)["read_previous_line"] = read_back
    structures = vars(pypdf_structures)
    for name in ("read_object", "read_until_regex"):
        structures[name] = _parsed(structures[name])
    pypdf_filters.decompress = inflate
    setattr(read_encoded, _MARK, (_READING, _HOLDING))
    EncodedStreamObject.get_data = read_encoded  # type: ignore[method-assign]
    DecodedStreamObject.get_data = read_decoded  # type: ignore[method-assign]
    font.from_font_resource = classmethod(loaded)
    PageObject.__init__ = page  # type: ignore[method-assign]


_hold_pypdf_to_the_bound()


@contextmanager
def bounded_pypdf() -> Iterator[None]:
    """Hold pypdf to :data:`_MAX_DECODED_STREAM_BYTES` while the card is
    opened and read inside this block.

    pypdf limits each stream (from 6.0.0) but not what a whole document
    decodes to, in a worker thread the fetch timeout cannot cancel: a 20 kB
    file inflating to 20 MB took 26 s on a Raspberry Pi. Counted on what
    pypdf reads as it reads it, not on a reading of the file made
    beforehand, which missed what pypdf does again: a page's content
    written into the page counted nothing (a 175 kB file decoded 60 MB), a
    form counted once and was interpreted on each of its draws (a 934 B
    file took 77 s), and a ToUnicode map pages share counted once and was
    parsed on each page. Every read of a stream counts, so a page's content
    counts for each page, a form for each draw and a font's ToUnicode map
    or font file each time a font is loaded from it; each inflate counts,
    every step of a stream inflated more than once, and is refused past
    what is left, before it is held, the cross-reference and object streams
    pypdf inflates opening the file included; a damaged FlateDecode
    stream, which pypdf recovers a byte at a time to its end, counts again
    as pdfminer's does, its length too; a stream counts what its decoding
    hands back past its last inflate, and its length each time that fails;
    a search of the whole file, which
    pypdf makes for each reference to an object its table lacks or
    misplaces up to 7.2.0, counts the file's length, and so does the copy
    it makes of the file for each, once a read from 7.3.0, for a line of a
    table it cannot read, and each rebuild of the table, up to once for
    each generation of a table; each entry a section of a table declares
    counts :data:`_TABLE_ENTRY_BYTES` before pypdf reads it, from 6.21.2;
    and a font load counts
    :data:`_FONT_LOAD_BYTES`, pypdf loading the same dictionary to the same
    font once a read. LZW, run length, CCITT fax, JBIG2 and Brotli are
    refused, since pypdf never decodes an image to read text and no card
    carries one elsewhere, and ASCII85 past
    :data:`_MAX_ASCII85_BYTES`. pypdf parses no more than
    :data:`_MAX_PARSED` operands, operators and elements of arrays and
    dictionaries, a content stream's each time it is interpreted, those of
    what a reference names each time it is followed, bytes
    its reader module passes over one at a time, fields of the entries of
    a cross-reference stream and bytes read again of an object stream, reads
    no more than :data:`_MAX_LINES_BACK` lines backwards from the end of
    the file, builds no more than :data:`_MAX_FONT_ENTRIES` entries of a
    card's fonts, and makes no more than :data:`_MAX_CHARACTERS`
    characters of text, each value a font's encoding or map hands it for a
    code shown counted as it is handed out, so a glyph its font maps to
    many characters counts each, and from 7.3.1, which looks a code up in
    the encoding only when the map lacks it, each character it makes of a
    string's codes that these did not count. Checking a move or a string
    shown for the line or word it starts, pypdf is handed only the last
    character of what the page holds, which is all it reads of it. A
    refusal ends the read where it is made: pypdf catches any Exception a
    form raises and goes on to its next draw, and a refusal is not one.
    """
    with _held_to_the_bound():
        yield
