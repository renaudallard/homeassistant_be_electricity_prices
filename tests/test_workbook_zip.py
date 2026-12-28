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

"""The workbooks Synergrid, Fluvius and the CWaPE publish, read only through
a budget of what their members really inflate to.

The zips here are crafted: each is the attack itself. The real workbooks are
the fixtures, read by the readers' own tests and below for their margin.
"""

from __future__ import annotations

import io
import struct
import tracemalloc
import zipfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from custom_components.be_electricity_prices import (
    cwape,
    fluvius,
    synergrid,
    synergrid_rlp,
)

_FIXTURES = Path(__file__).parent / "fixtures"
_MIB = 1024 * 1024
_MAIN = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_RELS = (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
    'relationships"><Relationship Id="rId1" Target="worksheets/sheet1.{}"/>'
    "</Relationships>"
)


def _entry(raw: bytes | bytearray, member: str) -> int:
    """Where ``member``'s central directory entry starts in ``raw``."""
    at = raw.find(b"PK\x01\x02")
    while at >= 0:
        size = struct.unpack_from("<H", raw, at + 28)[0]
        if raw[at + 46 : at + 46 + size] == member.encode():
            return at
        at = raw.find(b"PK\x01\x02", at + 4)
    raise AssertionError(f"{member} is not in the directory")


def _zip(
    member: str,
    inflated: int,
    *,
    stated: int | None = None,
    method: int = zipfile.ZIP_DEFLATED,
    others: dict[str, str | bytes] | None = None,
) -> bytes:
    """A zip whose ``member`` inflates to ``inflated`` blanks, the directory
    stating ``stated`` bytes for it (the truth for None), beside ``others``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as z:
        for name, text in (others or {}).items():
            z.writestr(name, text)
        with z.open(member, "w") as fh:
            left = inflated
            while left > 0:
                fh.write(b" " * min(left, _MIB))
                left -= _MIB
    raw = bytearray(buf.getvalue())
    if stated is not None:
        struct.pack_into("<I", raw, _entry(raw, member) + 24, stated)
    return bytes(raw)


def _record(kind: int, data: bytes = b"") -> bytes:
    """One BIFF12 record as pyxlsb reads it: the id's bytes, low first, the
    length seven bits a byte, then the data."""
    head = bytes([kind]) if kind < 0x80 else bytes([kind & 0xFF, kind >> 8])
    size, length = len(data), bytearray()
    while True:
        length.append((size & 0x7F) | (0x80 if size > 0x7F else 0))
        size >>= 7
        if not size:
            return head + bytes(length) + data


def _text(value: str) -> bytes:
    return struct.pack("<I", len(value)) + value.encode("utf-16-le")


# The RLP workbook's part listing its one sheet, under the name read.
_RLP_WORKBOOK = (
    _record(0x0183)
    + _record(0x018F)
    + _record(0x019C, struct.pack("<II", 0, 1) + _text("rId1") + _text("RLP96UbyDGO"))
    + _record(0x0190)
    + _record(0x0184)
)


def _rlp_sheet(
    dimension: tuple[int, int, int, int], rows: list[tuple[int, list[float]]]
) -> bytes:
    """An RLP sheet declaring ``dimension``, its first and last row and first
    and last column, and holding ``rows``, each its number and its figures."""
    body = b"".join(
        _record(0x0000, struct.pack("<I", number))
        + b"".join(
            _record(0x0005, struct.pack("<IId", column, 0, figure))
            for column, figure in enumerate(figures)
        )
        for number, figures in rows
    )
    return (
        _record(0x0181)
        + _record(0x0194, struct.pack("<IIII", *dimension))
        + _record(0x0191)
        + body
        + _record(0x0192)
        + _record(0x0182)
    )


def _rlp_parts() -> dict[str, str | bytes]:
    return {
        "xl/_rels/workbook.bin.rels": _RELS.format("bin"),
        "xl/workbook.bin": _RLP_WORKBOOK,
    }


def _xml_parts(sheet: str = "SPP_ex-ante_2026") -> dict[str, str | bytes]:
    """The parts an XML workbook holds besides its sheet, named ``sheet``."""
    return {
        "xl/workbook.xml": (
            f'<workbook {_MAIN} xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships"><sheets><sheet name='
            f'"{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": _RELS.format("xml"),
        "xl/sharedStrings.xml": (
            f"<sst {_MAIN}><si><t>UTC</t></si><si><t>SPPExanteBE</t></si></sst>"
        ),
    }


def _spp(payload: bytes, tmp_path: Path) -> object:
    path = tmp_path / "spp.xlsx"
    path.write_bytes(payload)
    return synergrid._parse_hourly_weights(path)


def _rlp(payload: bytes, tmp_path: Path) -> object:
    path = tmp_path / "rlp.xlsb"
    path.write_bytes(payload)
    return synergrid_rlp._parse_rlp_blends(path, ["distinct"])


def _rlp_xml(payload: bytes, tmp_path: Path) -> object:
    path = tmp_path / "rlp.xlsx"
    path.write_bytes(payload)
    return synergrid_rlp._parse_rlp_blends(path, ["distinct"])


# Each reader, a member it reads, and the parts it reads before that one. The
# Synergrid sheets are read on budgets of their own, past their parts'.
_READERS: dict[
    str, tuple[Callable[[bytes, Path], object], str, dict[str, str | bytes]]
] = {
    "fluvius": (lambda p, _t: fluvius.parse_sheet(p, 2026), "xl/workbook.xml", {}),
    "cwape": (lambda p, _t: cwape.parse_grid(p), "xl/workbook.xml", {}),
    "spp": (_spp, "xl/workbook.xml", {}),
    "spp sheet": (_spp, "xl/worksheets/sheet1.xml", _xml_parts()),
    # pyxlsb streams the relationships and reads the workbook part whole.
    "rlp": (
        _rlp,
        "xl/workbook.bin",
        {"xl/_rels/workbook.bin.rels": _RELS.format("bin")},
    ),
    "rlp sheet": (_rlp, "xl/worksheets/sheet1.bin", _rlp_parts()),
    "rlp xml": (_rlp_xml, "xl/workbook.xml", {}),
    "rlp xml sheet": (
        _rlp_xml,
        "xl/worksheets/sheet1.xml",
        _xml_parts(synergrid_rlp._RLP_SHEET),
    ),
}


def _held(call: Callable[[], object]) -> tuple[BaseException | None, int]:
    """What ``call`` raised, and the most memory it held while it ran."""
    tracemalloc.start()
    try:
        call()
    except Exception as err:  # the refusal is what is looked at
        return err, tracemalloc.get_traced_memory()[1]
    else:
        return None, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _raised_within(limit: int, call: Callable[[], object]) -> BaseException | None:
    """What ``call`` raised, having held less than ``limit`` bytes.

    tracemalloc counts what every thread of the worker allocates, so a peak
    over the limit may be another's and is measured once more. A call that
    holds too much itself does so both times.
    """
    for _ in range(2):
        raised, peak = _held(call)
        if peak < limit:
            return raised
    raise AssertionError(f"held {peak / _MIB:.0f} MiB")


@pytest.fixture
def small_budgets() -> object:
    """Every reader on a budget of a MiB, the Synergrid ones included."""
    with (
        patch.object(fluvius, "_MAX_UNPACKED_BYTES", _MIB),
        patch.object(cwape, "_MAX_UNPACKED_BYTES", _MIB),
        patch.object(synergrid, "_SPP_MAX_UNPACKED_BYTES", _MIB, create=True),
        patch.object(synergrid_rlp, "_RLP_MAX_UNPACKED_BYTES", _MIB),
        patch.object(synergrid_rlp, "_RLP_XML_MAX_UNPACKED_BYTES", _MIB),
    ):
        yield


@pytest.mark.usefixtures("small_budgets")
@pytest.mark.parametrize("stated", [1024, None], ids=["understated", "stated"])
@pytest.mark.parametrize("reader", sorted(_READERS))
def test_a_member_inflating_past_the_budget_is_cut_off_there(
    reader: str, stated: int | None, tmp_path: Path
) -> None:
    """A member that inflates to 64 MiB is refused at the reader's budget,
    whatever size the zip states for it: ZipFile.read would inflate all of
    it before comparing it with a stated size it understates."""
    parse, member, others = _READERS[reader]
    payload = _zip(member, 64 * _MIB, stated=stated, others=others)
    raised = _raised_within(8 * _MIB, lambda: parse(payload, tmp_path))
    assert isinstance(raised, (zipfile.BadZipFile, ValueError)), raised


@pytest.mark.parametrize("reader", sorted(_READERS))
def test_a_member_in_another_compression_method_is_refused_unread(
    reader: str, tmp_path: Path
) -> None:
    """Python 3.13's ZipFile inflates an lzma or bzip2 member whole in one
    call, whatever size is asked for, so only stored and deflated members
    are read at all."""
    parse, member, others = _READERS[reader]
    payload = _zip(
        member, 64 * _MIB, stated=1024, method=zipfile.ZIP_LZMA, others=others
    )
    raised = _raised_within(8 * _MIB, lambda: parse(payload, tmp_path))
    assert isinstance(raised, ValueError), raised
    assert "not plainly stored or deflated" in str(raised)


def test_a_directory_larger_than_a_workbook_s_is_refused_before_it_is_read() -> None:
    """ZipFile reads the whole central directory as it opens, an object per
    entry, so its size is checked first: a 64 MiB directory holds 1,4
    million entries."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i in range(5000):
            z.writestr(f"xl/media/image{i:04d}.png", b"")
    with (
        patch.object(zipfile, "ZipFile", side_effect=AssertionError("read it")),
        pytest.raises(ValueError, match="directory takes"),
    ):
        fluvius.parse_sheet(buf.getvalue(), 2026)


def test_a_zip64_directory_is_refused() -> None:
    """ZipFile takes the directory's size from the ZIP64 records when they
    are there, and no workbook needs them, so they are not read."""
    buf = io.BytesIO()
    with (
        patch.object(zipfile, "ZIP_FILECOUNT_LIMIT", 1),
        zipfile.ZipFile(buf, "w") as z,
    ):
        z.writestr("xl/workbook.xml", f"<workbook {_MAIN}/>")
        z.writestr("xl/_rels/workbook.xml.rels", _RELS.format("xml"))
    with pytest.raises(ValueError, match="ZIP64"):
        fluvius.parse_sheet(buf.getvalue(), 2026)


def _encrypted(raw: bytearray, member: str) -> None:
    struct.pack_into("<H", raw, _entry(raw, member) + 8, 0x01)


def _later_version(raw: bytearray, member: str) -> None:
    struct.pack_into("<H", raw, _entry(raw, member) + 6, 99)


def _bad_stream(raw: bytearray, member: str) -> None:
    header = struct.unpack_from("<I", raw, _entry(raw, member) + 42)[0]
    name, extra = struct.unpack_from("<HH", raw, header + 26)
    raw[header + 30 + name + extra] = 0x07  # a final block of a reserved type


@pytest.mark.parametrize(
    "damage",
    [_encrypted, _later_version, _bad_stream],
    ids=[
        "encrypted member",
        "zip version past ZipFile's",
        "stream that does not inflate",
    ],
)
@pytest.mark.parametrize("fetch", ["spp", "rlp", "rlp xml"])
async def test_a_workbook_zipfile_refuses_otherwise_still_leaves_the_fetch_empty(
    fetch: str, damage: Callable[[bytearray, str], None], tmp_path: Path
) -> None:
    """ZipFile refuses these with RuntimeError, NotImplementedError or zlib's
    own error, none of which the two fetches, promised never to raise,
    catch: the reader refuses them as a workbook that does not read. The
    binary RLP workbook is named as one, so pyxlsb's reader meets it."""
    member = "xl/workbook.bin" if fetch == "rlp" else "xl/workbook.xml"
    raw = bytearray(_zip(member, 1024, others=_READERS[fetch][2]))
    damage(raw, member)
    path = tmp_path / ("rlp.xlsb" if fetch == "rlp" else "book.xlsx")
    path.write_bytes(raw)

    async def _download(*_a: object, **_k: object) -> Path:
        return path

    with patch.object(synergrid, "_download", _download):
        if fetch == "spp":
            assert await synergrid.fetch_spp_weights(MagicMock(), 2026) == {}
        else:
            fetched = await synergrid_rlp.fetch_rlp_blends(
                MagicMock(), 2026, ["distinct"]
            )
            assert fetched == {}


@pytest.mark.parametrize(
    "fixture", sorted(p.name for p in _FIXTURES.glob("*.xlsx")), ids=str
)
def test_a_real_workbook_reads_inside_a_tenth_of_its_budget(fixture: str) -> None:
    """The budgets are sized on what the readers read of the real workbooks,
    with ten times that to spare."""
    payload = (_FIXTURES / fixture).read_bytes()
    if fixture.startswith("fluvius_"):
        tenth = fluvius._MAX_UNPACKED_BYTES // 10
        with patch.object(fluvius, "_MAX_UNPACKED_BYTES", tenth):
            assert fluvius.parse_sheet(payload, int(fixture[-9:-5])) is not None
        return
    tenth = cwape._MAX_UNPACKED_BYTES // 10
    parse = cwape.parse_transport if "transport" in fixture else cwape.parse_grid
    # RESA's 2028 workbook prints no days it is valid, so it gives no grid; one
    # past its budget raises.
    gives_none = fixture == "cwape_resa_elec_2028.xlsx"
    with patch.object(cwape, "_MAX_UNPACKED_BYTES", tenth):
        assert (parse(payload) is None) is gives_none


def _xml_book(body: str, sheet: str = "SPP_ex-ante_2026") -> bytes:
    """An XML workbook whose one sheet, named ``sheet``, holds ``body``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in _xml_parts(sheet).items():
            z.writestr(name, text)
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f"<worksheet {_MAIN}><sheetData>{body}</sheetData></worksheet>",
        )
    return buf.getvalue()


def _ex_ante(body: str) -> bytes:
    """An SPP workbook whose ex-ante sheet is a header row, then ``body``."""
    header = '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
    return _xml_book(header + body)


# One quarter-hour, 1 July 2026 00:00 UTC, and its weight.
_QUARTER = '<row r="{}"><c r="A{}"><v>46204</v></c><c r="B{}"><v>0.25</v></c></row>'


def test_the_ex_ante_parse_holds_nothing_behind_it(tmp_path: Path) -> None:
    """The ex-ante sheet streams, but a cleared element still hangs off its
    parent: 2 MiB of elements between two rows held 30 MB and more, and a
    sheet of empty rows inside the budget 470 MB. Each element is dropped
    once read, and the row after them still counts."""
    body = "<x/>" * (2 * _MIB // 4) + _QUARTER.format(2, 2, 2)
    raised = _raised_within(8 * _MIB, lambda: _spp(_ex_ante(body), tmp_path))
    assert raised is None, raised
    assert synergrid._parse_hourly_weights(tmp_path / "spp.xlsx") == {(7, 1, 0): 0.25}


@pytest.mark.usefixtures("small_budgets")
def test_the_ex_ante_sheet_is_read_on_its_own_budget(tmp_path: Path) -> None:
    """The sheet streams, so its budget is its own rather than its parts':
    a sheet of elements past it is refused there."""
    with pytest.raises(ValueError, match="unpacks past the size cap"):
        _spp(_ex_ante("<x/>" * (2 * _MIB // 4)), tmp_path)


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        ("<row/>" * 40_000, "more than a year"),
        ("<x>" * 65 + "</x>" * 65, "nests too deep"),
    ],
    ids=["rows past a year", "nesting"],
)
def test_an_ex_ante_sheet_past_its_shape_is_refused(
    body: str, refusal: str, tmp_path: Path
) -> None:
    """One row per quarter-hour of a year, five deep: a sheet holding more is
    not the ex-ante curve, and what reading it costs is held to that."""
    with pytest.raises(ValueError, match=refusal):
        _spp(_ex_ante(body), tmp_path)


def _sheets(raw: bytes) -> list[list[dict[str, str]]]:
    """Every worksheet's rows as the grid readers take them."""
    with synergrid.WorkbookZip(raw, 64 * _MIB) as z:
        strings = synergrid._shared_strings(z)
        paths = [path for _name, path in synergrid.sheet_paths(z)]
        return [synergrid.sheet_rows(z, path, strings) for path in paths]


def test_rows_and_strings_nested_in_one_another_are_read_once() -> None:
    """Each level went through all those below it again: a workbook of 1,1 kB
    holding 20 000 rows in one another took 8 s."""
    depth = 2000

    def nested(tag: str, inner: str) -> str:
        return f"<{tag}>" * depth + inner + f"</{tag}>" * depth

    row = '<row r="1"><c r="A1"><v>7</v></c></row>'
    sheets = _sheets(_xml_book(row + nested("row", row)))
    assert sheets == [[{"A": "7"}, {}]]
    cell = '<c r="A1" t="inlineStr"><is><t>a</t></is></c>'
    sheets = _sheets(_xml_book(f"<row>{cell}{nested('c', cell)}</row>"))
    assert sheets == [[{"A": "a"}]]
    item = "<si><t>one</t></si><si><r><t>t</t></r><r><t>wo</t></r></si>"
    strings = f"<sst {_MAIN}>{item}{nested('si', item)}</sst>"
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        for name, part in {**_xml_parts(), "xl/sharedStrings.xml": strings}.items():
            z.writestr(name, part)
    with synergrid.WorkbookZip(raw.getvalue(), 64 * _MIB) as book:
        assert synergrid._shared_strings(book) == ["one", "two", ""]


def _xlsb(sheet: bytes) -> bytes:
    """An RLP workbook holding ``sheet``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, part in _rlp_parts().items():
            z.writestr(name, part)
        z.writestr("xl/worksheets/sheet1.bin", sheet)
    return buf.getvalue()


# A quarter-hour of 1 July 2026 at midnight, local time, in the sheet's
# layout: CET, Year, Month, Day, h, Min, Date, then two curves.
_RLP_QUARTER = [46204.0, 2026.0, 7.0, 1.0, 0.0, 0.0, 46204.0, 0.25, 0.25]


def test_an_rlp_sheet_of_the_real_width_reads(tmp_path: Path) -> None:
    """32 columns, as every sheet from 2024 to 2026 declares: a header row,
    two rows with no figures, then four quarters of one hour."""
    rows = [(0, [0.0] * 9)] + [(r, _RLP_QUARTER) for r in range(3, 7)]
    sheet = _rlp_sheet((0, 6, 0, 31), rows)
    assert _rlp(_xlsb(sheet), tmp_path) == {"distinct": {(7, 1, 0): 1.0}}


def test_an_rlp_sheet_declaring_more_columns_is_refused_unbuilt(
    tmp_path: Path,
) -> None:
    """pyxlsb builds every row as wide as the dimension declares, so the
    width is held before a row is built: 596 bytes declaring four billion
    columns ran 27 s and took 1,4 GB."""
    sheet = _rlp_sheet((0, 1, 0, 99_999), [(0, [0.0]), (1, _RLP_QUARTER)])
    with pytest.raises(ValueError, match="declares 100000 columns"):
        _rlp(_xlsb(sheet), tmp_path)


def test_an_rlp_sheet_numbering_a_row_past_a_year_is_refused(tmp_path: Path) -> None:
    """pyxlsb builds every row up to the one a record numbers, empty rows
    included, whatever the dimension says: the rows are counted as they
    come and the sheet refused past a year's quarter-hours."""
    sheet = _rlp_sheet((0, 1, 0, 31), [(0, [0.0]), (50_000, _RLP_QUARTER)])
    with pytest.raises(ValueError, match="more than 40000 rows"):
        _rlp(_xlsb(sheet), tmp_path)


def test_an_rlp_sheet_of_column_records_is_refused_before_pyxlsb_keeps_them(
    tmp_path: Path,
) -> None:
    """pyxlsb keeps every column record ahead of the sheet data: a 153 KB
    file of three and a half million of them held 376 MB for 132 s inside the
    budget. The sheet's records are scanned before pyxlsb is handed it."""
    column = _record(0x003C, struct.pack("<IIII", 0, 0, 0, 0))
    sheet = (
        _record(0x0181)
        + _record(0x0194, struct.pack("<IIII", 0, 1, 0, 31))
        + column * 300_000
        + _record(0x0191)
        + _record(0x0192)
        + _record(0x0182)
    )
    raised = _raised_within(24 * _MIB, lambda: _rlp(_xlsb(sheet), tmp_path))
    assert isinstance(raised, ValueError), raised
    assert "more than 64 column records" in str(raised)


def test_an_rlp_sheet_of_more_records_than_the_rlp_s_is_refused(tmp_path: Path) -> None:
    """pyxlsb walks every record of the sheet, so the sheet holds no more
    than a row record and a cell per column for each row it may hold."""
    begin, other = _record(0x0181), _record(0x0895)
    sheet = _rlp_sheet((0, 1, 0, 31), [(0, [0.0])])
    assert sheet.startswith(begin)
    sheet = begin + other * 2000 + sheet[len(begin) :]
    with (
        patch.object(synergrid_rlp, "_RLP_MAX_RECORDS", 1000),
        pytest.raises(ValueError, match="more than 1000 records"),
    ):
        _rlp(_xlsb(sheet), tmp_path)


def test_an_rlp_sheet_whose_last_record_runs_past_its_end_is_refused(
    tmp_path: Path,
) -> None:
    rows = [(0, [0.0] * 9)] + [(r, _RLP_QUARTER) for r in range(3, 7)]
    sheet = _rlp_sheet((0, 6, 0, 31), rows) + _record(0x0005, b"\0" * 16)[:-4]
    with pytest.raises(ValueError, match="running past its end"):
        _rlp(_xlsb(sheet), tmp_path)


def _rlp_xml_sheet(body: str) -> bytes:
    """An RLP workbook in XML: a names row over columns A to I, then ``body``."""
    names = '<row r="1"><c r="G1" t="s"><v>0</v></c><c r="I1" t="s"><v>1</v></c></row>'
    return _xml_book(names + body, synergrid_rlp._RLP_SHEET)


def _rlp_xml_quarter(row: int, minute: int, extra: str = "") -> str:
    """A quarter of 1 July 2027's first hour, local time, in the XML sheet's
    layout: CET, Year, Month, Day, h, Min, Date, then two curves."""
    figures = (46569, 2027, 7, 1, 0, minute, 46569, 0.25, 0.25)
    cells = "".join(
        f'<c r="{"ABCDEFGHI"[i]}{row}"><v>{figure}</v></c>'
        for i, figure in enumerate(figures)
    )
    return f'<row r="{row}">{cells}{extra}</row>'


_RLP_XML_HOUR = "".join(_rlp_xml_quarter(r, 15 * (r - 2)) for r in range(2, 6))


def test_an_rlp_xml_sheet_of_the_real_layout_reads(tmp_path: Path) -> None:
    """2027's all-DSOs workbook is XML: the names row, then a quarter-hour a
    row, the curves from column H."""
    sheet = _rlp_xml_sheet(_RLP_XML_HOUR)
    assert _rlp_xml(sheet, tmp_path) == {"distinct": {(7, 1, 0): 1.0}}


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        ("<row/>" * 40_000, "more than a year"),
        ("<x>" * 65 + "</x>" * 65, "nests too deep"),
        (_rlp_xml_quarter(2, 0, '<c r="J2"><v>0.25</v></c>'), "past its 9 columns"),
        (_rlp_xml_quarter(2, 0, '<c r="2"><v>0.25</v></c>'), "names no column"),
        (_rlp_xml_quarter(2, 0, '<c r="j2"><v>0.25</v></c>'), "names no column"),
    ],
    ids=[
        "rows past a year",
        "nesting",
        "a cell past the names",
        "a cell with no column",
        "a column in lower case",
    ],
)
def test_an_rlp_xml_sheet_past_its_shape_is_refused(
    body: str, refusal: str, tmp_path: Path
) -> None:
    """The XML sheet is held to the binary one's shape: a year's quarters
    under the names, five deep, no figure outside the columns named."""
    with pytest.raises(ValueError, match=refusal):
        _rlp_xml(_rlp_xml_sheet(body), tmp_path)


def test_an_rlp_xml_sheet_naming_more_columns_is_refused_unbuilt(
    tmp_path: Path,
) -> None:
    """Every row is built as wide as the names row, so that width is held
    first, as the width the binary sheet declares is."""
    names = '<row r="1"><c r="BM1"><v>0</v></c></row>'
    sheet = _xml_book(names + _RLP_XML_HOUR, synergrid_rlp._RLP_SHEET)
    with pytest.raises(ValueError, match="names 65 columns"):
        _rlp_xml(sheet, tmp_path)


def test_the_rlp_xml_parse_holds_nothing_behind_it(tmp_path: Path) -> None:
    """The XML sheet streams as the ex-ante one does: 2 MiB of elements
    between the names and the figures are dropped as they are read."""
    body = "<x/>" * (2 * _MIB // 4) + _RLP_XML_HOUR
    raised = _raised_within(8 * _MIB, lambda: _rlp_xml(_rlp_xml_sheet(body), tmp_path))
    assert raised is None, raised


def test_the_rlp_xml_sheet_is_read_on_its_own_budget(tmp_path: Path) -> None:
    """The XML sheet takes more than twice the binary one's bytes, so it has
    a budget of its own: a sheet past it is refused there, whatever the
    binary sheet's."""
    body = "<x/>" * (2 * _MIB // 4) + _RLP_XML_HOUR
    with (
        patch.object(synergrid_rlp, "_RLP_XML_MAX_UNPACKED_BYTES", _MIB),
        pytest.raises(ValueError, match="unpacks past the size cap"),
    ):
        _rlp_xml(_rlp_xml_sheet(body), tmp_path)


def _wide_row(cells: int) -> str:
    """Row 2 holding ``cells`` cells, each under a column of its own."""
    refs = (
        "".join(chr(ord("A") + (i // 26**k) % 26) for k in (3, 2, 1, 0))
        for i in range(cells)
    )
    return '<row r="2">' + "".join(f'<c r="{r}2"><v>1</v></c>' for r in refs) + "</row>"


@pytest.mark.parametrize(
    ("book", "read", "refusal"),
    [
        (_ex_ante, _spp, "over 128 cells"),
        (_rlp_xml_sheet, _rlp_xml, "over 64 cells"),
    ],
    ids=["spp", "rlp xml"],
)
def test_a_row_wider_than_a_sheet_s_is_refused_as_it_streams(
    book: Callable[[str], bytes],
    read: Callable[[bytes, Path], object],
    refusal: str,
    tmp_path: Path,
) -> None:
    """A row's cells are held until the row ends, so a row of 200.000 cells
    each under a column of its own, inside the budget, is refused at the
    sheet's width rather than held: the widest real rows take 32 cells."""
    payload = book(_wide_row(200_000))
    raised = _raised_within(8 * _MIB, lambda: read(payload, tmp_path))
    assert isinstance(raised, ValueError), raised
    assert refusal in str(raised)
