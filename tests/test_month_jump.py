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

"""A card's figures held to its contract's card of the month before."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import live_check as lc  # type: ignore[import-not-found]
import month_jump  # type: ignore[import-not-found]

FIXTURES = Path(__file__).parent / "fixtures"


def _row(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (FIXTURES / f"archive_row_{name}.json").read_text(encoding="utf-8")
    )
    return data


@pytest.fixture(autouse=True)
def _clean_checks() -> None:
    lc.CHECKS.clear()


def test_the_mega_pv_forfait_misread_is_the_one_figure_that_jumped() -> None:
    # The archive's April and May 2025 Cosy Flex rows in Flanders: May took
    # the next row's 90,75 for a PV forfait of 7 a month.
    moved = month_jump.jumps(
        _row("mega_cosy_flex_flanders_2025_04"), _row("mega_cosy_flex_flanders_2025_05")
    )
    assert moved == [
        month_jump.Jump("supplier_prosumer_eur_per_kva_year", 88.08, 1089.0)
    ]


def test_figures_skip_bookkeeping_and_flags() -> None:
    row = {"_schema_version": 97, "a": {"b": 1.5, "flag": True, "c": None}, "d": 2}
    assert dict(month_jump.figures(row)) == {"a.b": 1.5, "d": 2.0}


@pytest.mark.parametrize(
    ("before", "after", "jumped"),
    [
        (0.0156, 0.0817, True),  # more than three times
        (0.02, 0.06, False),  # three times, not more
        (0.001, 0.005, False),  # five times, but by less than a cent
        (0.0, 70.0, True),  # from nothing
        (0.0303, 0.0, True),  # to nothing
        (-0.02, 0.025, True),  # changed sign
        (100.0, 15.0, True),
        (90.1, 95.0, False),
    ],
)
def test_a_figure_jumps_by_factor_sign_or_zero(
    before: float, after: float, jumped: bool
) -> None:
    moved = month_jump.jumps({"energy": {"x": before}}, {"energy": {"x": after}})
    assert bool(moved) is jumped


@pytest.mark.parametrize(
    "path",
    [
        ("injection", "current"),
        ("injection", "impact_eco"),
        ("injection", "index_realised"),
        ("energy", "index_realised"),
        ("welcome_credit_eur",),
        ("taxes", "energy_contribution"),
        ("taxes", "federal_excise"),
    ],
)
def test_figures_that_move_every_month_are_not_compared(path: tuple[str, ...]) -> None:
    def nest(value: float) -> dict[str, Any]:
        out: dict[str, Any] = {path[-1]: value}
        for key in reversed(path[:-1]):
            out = {key: out}
        return out

    assert month_jump.jumps(nest(0.05), nest(0.5)) == []


def test_a_figure_only_one_card_holds_is_not_compared() -> None:
    assert month_jump.jumps({}, {"energy": {"x": 1.0}}) == []
    assert month_jump.jumps({"energy": {"x": 1.0}}, {}) == []


def _archive(root: Path, rows: dict[str, dict[str, Any]]) -> Path:
    for name, row in rows.items():
        path = root / "cards" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding="utf-8")
    return root


def _fee(value: float) -> dict[str, Any]:
    return {"energy": {"yearly_fixed_fee": value}}


def test_the_newest_row_is_held_to_the_month_before(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path,
        {
            "s/c/flanders/2026-10": _fee(10.0),
            "s/c/flanders/2026-11": _fee(100.0),
            "s/c/flanders/2026-12": _fee(100.0),
            "s/d/flanders/2026-11": _fee(10.0),
            "s/d/flanders/2026-12": _fee(100.0),
        },
    )
    lc._check_month_jumps(archive, date(2026, 12, 5))
    assert [(c.label, c.ok, c.kind) for c in lc.CHECKS] == [
        (
            "s/d/flanders: energy.yearly_fixed_fee moved from 10.0 to 100.0 in 2026-12",
            False,
            "jump",
        )
    ]
    assert not lc.CHECKS[0].expected


@pytest.mark.parametrize(
    ("rows", "why"),
    [
        (
            {"s/c/flanders/2026-09": _fee(10.0), "s/c/flanders/2026-10": _fee(100.0)},
            "a newest row two months old is a withdrawn product's",
        ),
        (
            {"s/c/flanders/2026-10": _fee(10.0), "s/c/flanders/2026-12": _fee(100.0)},
            "a gap leaves no month before to compare with",
        ),
        ({"s/c/flanders/2026-12": _fee(100.0)}, "a first card has nothing before it"),
    ],
)
def test_rows_with_nothing_to_compare_are_left_out(
    tmp_path: Path, rows: dict[str, dict[str, Any]], why: str
) -> None:
    lc._check_month_jumps(_archive(tmp_path, rows), date(2026, 12, 5))
    assert lc.CHECKS == [], why


@pytest.mark.parametrize(
    "broken", ["{not json", "[1.0, 2.0]", b"\xff\xfe"], ids=["json", "list", "bytes"]
)
def test_a_row_that_is_no_card_leaves_the_others_judged(
    tmp_path: Path, broken: str | bytes
) -> None:
    archive = _archive(
        tmp_path,
        {
            "a/bad/flanders/2026-11": _fee(10.0),
            "s/c/flanders/2026-11": _fee(10.0),
            "s/c/flanders/2026-12": _fee(100.0),
        },
    )
    newest = archive / "cards" / "a" / "bad" / "flanders" / "2026-12.json"
    if isinstance(broken, bytes):
        newest.write_bytes(broken)
    else:
        newest.write_text(broken, encoding="utf-8")
    lc._check_month_jumps(archive, date(2026, 12, 5))
    assert [c.label.split(":")[0] for c in lc.CHECKS] == ["s/c/flanders"]


def test_a_card_of_the_month_before_or_after_is_judged(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path,
        {
            "s/late/flanders/2026-10": _fee(10.0),
            "s/late/flanders/2026-11": _fee(100.0),
            "s/ahead/flanders/2026-12": _fee(10.0),
            "s/ahead/flanders/2027-01": _fee(100.0),
        },
    )
    lc._check_month_jumps(archive, date(2026, 12, 5))
    assert sorted(c.label.split(":")[0] for c in lc.CHECKS) == [
        "s/ahead/flanders",
        "s/late/flanders",
    ]


def test_a_structural_network_figure_is_left_out(tmp_path: Path) -> None:
    def data_fee(value: float) -> dict[str, Any]:
        return {"dsos": {"ores": {"data_management_per_year": value}}}

    archive = _archive(
        tmp_path,
        {
            "cociter/cociter_variable_impact/wallonia/2026-09": data_fee(14.1),
            "cociter/cociter_variable_impact/wallonia/2026-10": data_fee(0.0),
            "cociter/cociter_dynamic/wallonia/2026-09": data_fee(14.1),
            "cociter/cociter_dynamic/wallonia/2026-10": data_fee(0.0),
        },
    )
    lc._check_month_jumps(archive, date(2026, 10, 5))
    assert [c.label.split(":")[0] for c in lc.CHECKS] == [
        "cociter/cociter_dynamic/wallonia"
    ]


@pytest.mark.parametrize("moved_in", [True, False])
def test_a_green_cost_moved_into_the_price_is_no_jump(moved_in: bool) -> None:
    """Bolt's Flemish card of January 2027, 0,0156 EUR/kWh the month before.
    One that reads zero with the price not said to hold it is a misread."""

    def taxes(cost: float, in_price: bool) -> dict[str, Any]:
        return {
            "taxes": {
                "flanders_renewables": cost,
                "renewables_in_energy": in_price,
                "card_vat_rate": 0.06,
            }
        }

    apart, inside = taxes(0.0156, False), taxes(0.0, moved_in)
    expected = [] if moved_in else ["taxes.flanders_renewables"]
    assert [j.field for j in month_jump.jumps(apart, inside)] == expected
    assert [j.field for j in month_jump.jumps(inside, apart)] == expected


def test_another_regions_green_cost_is_left_out(tmp_path: Path) -> None:
    """Eneco's cards were one for both regions until December 2026."""

    def taxes(flanders: float, wallonia: float) -> dict[str, Any]:
        return {
            "taxes": {"flanders_renewables": flanders, "wallonia_renewables": wallonia}
        }

    archive = _archive(
        tmp_path,
        {
            "s/c/wallonia/2026-12": taxes(0.0151, 0.0335),
            "s/c/wallonia/2027-01": taxes(0.0, 0.0335),
            "s/d/wallonia/2026-12": taxes(0.0151, 0.0335),
            "s/d/wallonia/2027-01": taxes(0.0151, 0.0),
        },
    )
    lc._check_month_jumps(archive, date(2027, 1, 5))
    assert [c.label.split(":")[0] for c in lc.CHECKS] == ["s/d/wallonia"]


def test_a_known_jump_is_expected_until_it_lapses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lc,
        "_KNOWN_JUMPS",
        {
            ("c", "flanders", "energy.yearly_fixed_fee", 15.0, 100.0): (
                date(2027, 1, 1),
                "the card prints 100,00",
            )
        },
    )
    rows = {
        "s/c/flanders/2026-11": _fee(15.0),
        "s/c/flanders/2026-12": _fee(100.0),
        "s/c/flanders/2027-01": _fee(15.0),
        "s/c/flanders/2027-02": _fee(100.0),
    }
    archive = _archive(
        tmp_path, {k: v for k, v in rows.items() if k < "s/c/flanders/2027"}
    )
    lc._check_month_jumps(archive, date(2026, 12, 5))
    assert [c.expected for c in lc.CHECKS] == [True]
    assert lc.CHECKS[0].detail.startswith(lc._ALLOWED_JUMP_MARKER)
    lc.CHECKS.clear()
    lc._check_month_jumps(_archive(tmp_path / "later", rows), date(2027, 2, 5))
    assert [c.expected for c in lc.CHECKS] == [False]


def test_another_move_of_an_allowed_figure_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lc,
        "_KNOWN_JUMPS",
        {
            ("c", "flanders", "energy.yearly_fixed_fee", 15.0, 100.0): (
                date(2027, 1, 1),
                "the card prints 100,00",
            )
        },
    )
    archive = _archive(
        tmp_path,
        {"s/c/flanders/2026-11": _fee(15.0), "s/c/flanders/2026-12": _fee(110.0)},
    )
    lc._check_month_jumps(archive, date(2026, 12, 5))
    assert [c.expected for c in lc.CHECKS] == [False]


def test_month_arithmetic_crosses_the_year() -> None:
    assert lc._month_before("2027-01") == "2026-12"
    assert lc._month_after("2026-12") == "2027-01"
    assert lc._month_before("2026-10") == "2026-09"
