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

"""The lines of an Eneco bill held to what the entry bills for the same days.

The bill below has the lines, periods and unit prices of a yearly Walloon
bill on the October 2022 Flex card (Eneco's public tariffs, ORES, mono meter,
compensation). Its quantities are made up.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.config_entries import ConfigSubentryDataWithId
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    bill_check,
    snapshot_months,
    snapshot_store,
)
from custom_components.be_electricity_prices.bill_check import (
    BillCheckSensor,
    check_bill,
    check_lines,
)
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.markdown_text import escape_markdown
from custom_components.be_electricity_prices.providers._rates import VariableRates
from custom_components.be_electricity_prices.sensor import async_setup_entry
from custom_components.be_electricity_prices.signing_card import SignedTerms
from tests import fixture_text, make_entry, make_snapshot
from tests.harness import (
    MockConfigEntry,
    MockEntityPlatform,
)
from tests.test_eneco import (
    _archived_flex_months,
    _index_document,
    _quarterly_card,
    _run,
)

_DATA: dict[str, Any] = {
    "contract": "power_flex",
    "tariff_card_date": "2022-10-01",
    "solar_regime": "compensation",
    "solar_kva": 5.0,
    "card_archive": True,
}

_YEAR = ("2025-02-01", "2026-01-31")


def _line(
    section: str,
    label: str,
    code: str | None,
    period: tuple[str, str],
    unit: str | None,
    price: float | None,
    vat: float = 0.06,
) -> dict[str, Any]:
    """A line as the eneco_be sensor publishes it, on a made-up quantity."""
    quantity = None if unit is None else (1.0 if unit == "year" else 300.0)
    total = round(quantity * price, 2) if quantity and price else -12.34
    return {
        "section": section,
        "label": label,
        "code": code,
        "start": period[0],
        "end": period[1],
        "quantity": quantity,
        "unit": unit,
        "unit_price": price,
        "vat": vat,
        "total": total,
    }


_ENERGY = "Energiecomponent ElectricityAplusTH"
_BILL = [
    _line("energy", "Redevance fixe", "Vaste vergoeding", _YEAR, "year", 49.59),
    _line(
        "energy", "Conso. simple", _ENERGY, ("2025-02-01", "2025-03-31"), "kWh", 0.1735
    ),
    _line(
        "energy", "Conso. simple", _ENERGY, ("2025-04-01", "2025-06-30"), "kWh", 0.1291
    ),
    _line(
        "energy", "Conso. simple", _ENERGY, ("2025-07-01", "2025-09-30"), "kWh", 0.1342
    ),
    _line(
        "energy", "Conso. simple", _ENERGY, ("2025-10-01", "2025-12-31"), "kWh", 0.1450
    ),
    _line(
        "energy", "Conso. simple", _ENERGY, ("2026-01-01", "2026-01-31"), "kWh", 0.1589
    ),
    _line(
        "energy", "Coûts énergie verte", "GSC administratiekost", _YEAR, "kWh", 0.0283
    ),
    _line(
        "network",
        "Distribution variable (kWh)",
        "Distributie variabel (per kWh)",
        ("2025-02-01", "2025-12-31"),
        "kWh",
        0.1018,
    ),
    _line(
        "network",
        "Distribution variable (kWh)",
        "Distributie variabel (per kWh)",
        ("2026-01-01", "2026-01-31"),
        "kWh",
        0.1130,
    ),
    _line(
        "network",
        "Distribution fixe",
        "Distributie vast (per jaar)",
        ("2025-02-01", "2025-02-28"),
        "year",
        13.04,
    ),
    _line(
        "network",
        "Distribution fixe",
        "Distributie vast (per jaar)",
        ("2025-03-01", "2025-12-31"),
        "year",
        13.06,
    ),
    _line(
        "network",
        "Distribution fixe",
        "Distributie vast (per jaar)",
        ("2026-01-01", "2026-01-31"),
        "year",
        13.30,
    ),
    _line(
        "network",
        "Tarif prosumer plafonnement",
        "Prosumententarief plafonnering",
        _YEAR,
        None,
        None,
    ),
    _line(
        "network",
        "Coûts de transmission (kWh)",
        "Transport variabel (per kWh)",
        ("2025-02-01", "2025-02-28"),
        "kWh",
        0.0302,
    ),
    _line(
        "network",
        "Coûts de transmission (kWh)",
        "Transport variabel (per kWh)",
        ("2025-03-01", "2025-12-31"),
        "kWh",
        0.0281,
    ),
    _line(
        "network",
        "Coûts de transmission (kWh)",
        "Transport variabel (per kWh)",
        ("2026-01-01", "2026-01-31"),
        "kWh",
        0.0259,
    ),
    _line("taxes", "Redevance de raccordement", None, _YEAR, "kWh", 0.0008, vat=0.0),
    _line("taxes", "Accise spéciale", None, _YEAR, "kWh", 0.0475),
    _line("taxes", "Cotisation sur l'énergie", None, _YEAR, "kWh", 0.0019),
]


def _checked(lines: list[Any], **data: Any) -> list[dict[str, Any]] | None:
    """``lines`` checked by an entry on the October 2022 Flex card, each month
    on its archived row and the signing card, as the month cache has them,
    or, with ``signing_read=False``, with that card's read failed just now, or,
    with ``signing_held=False``, with no archive holding it. The card of the
    month ``without_formula`` prints none. ``in_hand`` is the month of the
    current card, ``newest`` that of the last one out."""
    signing_read = data.pop("signing_read", True)
    signing_held = data.pop("signing_held", True)
    without_formula = data.pop("without_formula", None)
    in_hand = data.pop("in_hand", date(2026, 11, 1))
    newest = data.pop("newest", date(2026, 11, 1))
    signing = _quarterly_card(
        {"012210": fixture_text("eneco_flex_oct22.pdf")}, date(2022, 10, 1)
    )
    archived = _archived_flex_months()
    if without_formula is not None:
        card = archived[without_formula]
        archived[without_formula] = replace(
            card, energy=VariableRates(current=card.energy.current)
        )
    hass: Any = SimpleNamespace(data={})

    async def row(*args: Any, **_k: Any) -> Any:
        month = args[5]
        if month != date(2022, 10, 1):
            return archived.get(month) if month <= newest else None
        if not signing_held:
            return None
        if signing_read:
            return signing
        # No row, and the failure marker the read leaves.
        key = snapshot_store._month_key("eneco", "power_flex", "wallonia", month)
        snapshot_store._monthly_failed_fetches(hass)[key] = dt_util.utcnow()
        return None

    entry = make_entry(**(_DATA | data))
    coordinator = SimpleNamespace(
        hass=hass,
        entry=entry,
        _supplier_tuple=("eneco", "power_flex", "wallonia"),
        _snapshot=archived[in_hand],
        _snapshot_raw=archived[in_hand],
        _session=None,
    )
    with (
        patch.object(snapshot_months, "_month_row", new=row),
        patch(
            "custom_components.be_electricity_prices.providers._eneco_index.fetch_pdf_text",
            new=_index_document(),
        ),
    ):
        return _run(check_bill(coordinator, {"lines": lines}))  # type: ignore[arg-type]


def _outcome(results: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [(r["label"], r["start"], r["status"]) for r in results]


@pytest.mark.parametrize("keyed", [False, True], ids=["keyless", "keyed"])
def test_the_yearly_bill_on_the_october_2022_card(freezer: Any, keyed: bool) -> None:
    """Every line the entry prices comes out at the bill's figure, but the
    green cost, which the month cards print at 2,90 to 2,94 c€ before VAT
    against the 2,83 billed, and February 2025's fixed distribution term,
    which the February card prints at March's 13,06 where ORES billed 13,04.
    The prosumer cap is a flat amount and is left out."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    results = _checked(_BILL, **({"api_key": "k"} if keyed else {}))
    assert results is not None
    assert _outcome(results) == [
        ("Redevance fixe", "2025-02-01", "ok"),
        ("Conso. simple", "2025-02-01", "ok"),
        ("Conso. simple", "2025-04-01", "ok"),
        ("Conso. simple", "2025-07-01", "ok"),
        ("Conso. simple", "2025-10-01", "ok"),
        ("Conso. simple", "2026-01-01", "ok"),
        ("Coûts énergie verte", "2025-02-01", "off"),
        ("Distribution variable (kWh)", "2025-02-01", "ok"),
        ("Distribution variable (kWh)", "2026-01-01", "ok"),
        ("Distribution fixe", "2025-02-01", "off"),
        ("Distribution fixe", "2025-03-01", "ok"),
        ("Distribution fixe", "2026-01-01", "ok"),
        ("Tarif prosumer plafonnement", "2025-02-01", "not_compared"),
        ("Coûts de transmission (kWh)", "2025-02-01", "ok"),
        ("Coûts de transmission (kWh)", "2025-03-01", "ok"),
        ("Coûts de transmission (kWh)", "2026-01-01", "ok"),
        ("Redevance de raccordement", "2025-02-01", "ok"),
        ("Accise spéciale", "2025-02-01", "ok"),
        ("Cotisation sur l'énergie", "2025-02-01", "ok"),
    ]
    by_label = {(r["label"], r["start"]): r for r in results}
    green = by_label[("Coûts énergie verte", "2025-02-01")]
    # Every month's own figure, none of them a blend.
    assert green["priced"] == pytest.approx([0.028962, 0.029434])
    assert by_label[("Redevance fixe", "2025-02-01")]["priced"] == pytest.approx(
        52.56 / 1.06, abs=1e-6
    )
    # Exempt from VAT: as the card prints it, and within the bill's rounding.
    assert by_label[("Redevance de raccordement", "2025-02-01")]["priced"] == (
        pytest.approx(0.00075)
    )
    assert by_label[("Distribution fixe", "2025-02-01")]["priced"] == pytest.approx(
        13.84 / 1.06, abs=1e-6
    )
    cap = by_label[("Tarif prosumer plafonnement", "2025-02-01")]
    assert cap["reason"] == "a flat amount set by the period's volumes"


def test_the_lines_the_signing_card_prices_wait_for_its_read(freezer: Any) -> None:
    """While the October 2022 card the contract was signed on cannot be read,
    each month is priced on its own card: the standing charge and every
    energy line read off at those rates though the bill is right. Those
    lines, and the green cost beside them, are left out until the read
    works; the network and the taxes are held to the bill as ever."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    read = _checked(_BILL)
    unread = _checked(_BILL, signing_read=False)
    assert read is not None and unread is not None
    reason = "the card of 2022-10 the contract was signed on could not be read just now"
    signed = {"Redevance fixe", "Conso. simple", "Coûts énergie verte"}
    for was, now in zip(read, unread, strict=True):
        if was["label"] in signed:
            assert (now["status"], now["reason"]) == ("not_compared", reason)
        else:
            assert now == was
    assert [r["label"] for r in unread if r["status"] == "off"] == ["Distribution fixe"]


def test_the_lines_of_a_card_nothing_holds_are_left_out(freezer: Any) -> None:
    """Signed on a month no archive holds, each month is priced on its own
    card for good: the lines that card prices are left out, not read as off."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    held = _checked(_BILL)
    unheld = _checked(_BILL, signing_held=False)
    assert held is not None and unheld is not None
    signed = {"Redevance fixe", "Conso. simple", "Coûts énergie verte"}
    for was, now in zip(held, unheld, strict=True):
        if was["label"] in signed:
            assert now["status"] == "not_compared"
            assert now["reason"] == (
                "the card of 2022-10 the contract was signed on is not held, "
                "or prints no formula"
            )
        else:
            assert now == was


def test_a_card_without_a_formula_prices_the_month_it_was_signed_in(
    freezer: Any,
) -> None:
    """A later month is billed on its own card there, a new customer's price,
    so its line is left out. The month it was signed in is on that card."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    signed: dict[str, Any] = {
        "tariff_card_date": "2025-10-01",
        "contract_start_date": "2025-10-01",
        "without_formula": date(2025, 10, 1),
    }
    october = _one("Conso. simple", _ENERGY, ("2025-10-01", "2025-10-31"), **signed)
    assert (october["status"], october["reason"]) == ("off", None)
    november = _one("Conso. simple", _ENERGY, ("2025-11-01", "2025-11-30"), **signed)
    assert (november["status"], november["reason"]) == (
        "not_compared",
        "the card of 2025-10 the contract was signed on is not held, "
        "or prints no formula",
    )


def test_the_month_signed_in_is_left_out_where_no_card_of_it_is_held() -> None:
    """Eneco's Vast has no card after October 2026. Supplied from 10 November,
    the contract was signed on an earlier one the entry does not name, and the
    right line of a bill read off against October's."""
    november = date(2026, 11, 1)
    entry = make_entry(**(_DATA | {"contract_start_date": "2026-11-10"}))
    line = _line(
        "energy",
        "Conso. simple",
        _ENERGY,
        ("2026-11-10", "2026-11-30"),
        "kWh",
        0.1735,
    )
    card = AsyncMock(return_value=_archived_flex_months()[november])

    def checked(held: bool) -> dict[str, Any]:
        terms = SignedTerms(november, november, held, lasting=False)
        return _run(check_lines([line], card, entry, None, terms))[0]  # type: ignore[no-any-return]

    assert checked(held=True)["status"] == "off"
    unknown = checked(held=False)
    assert (unknown["status"], unknown["reason"]) == (
        "not_compared",
        "the card of 2026-11 the contract was signed on is not held, "
        "or prints no formula",
    )


@pytest.mark.parametrize(
    ("moved", "left_out"),
    [
        # Renewed after the bill: all of it was on the earlier card.
        ({"tariff_card_date": "2026-09-01"}, 7),
        # Renewed inside it: the lines from October on are held to the card.
        ({"tariff_card_date": "2025-10-01"}, 5),
        # An old card, supplied from a renewal inside the bill.
        ({"contract_start_date": "2025-10-01"}, 5),
    ],
)
def test_a_renewal_leaves_out_what_was_billed_before_it(
    freezer: Any, moved: dict[str, str], left_out: int
) -> None:
    """The months before the card the entry names were on the contract it
    renewed, whose prices the entry no longer knows: held to each month's new
    customer card, a right bill read off on seven lines."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    results = _checked(_BILL, **moved)
    assert results is not None
    before = [r for r in results if "billed on the terms" in (r["reason"] or "")]
    assert len(before) == left_out
    assert {r["label"] for r in before} == {
        "Redevance fixe",
        "Conso. simple",
        "Coûts énergie verte",
    }
    assert all(r["status"] == "not_compared" for r in before)


def _one(label: str, code: str | None, period: tuple[str, str], **kw: Any) -> Any:
    unit = kw.pop("unit", "kWh")
    price = kw.pop("price", 0.1735)
    results = _checked([_line("energy", label, code, period, unit, price)], **kw)
    assert results is not None
    return results[0]


def test_a_line_across_two_rates_is_held_to_each(freezer: Any) -> None:
    """March and April 2025 bill 17,35 and 12,91: a line across both at
    either figure is not a mismatch the entry can prove, one priced above both
    is, and neither is averaged."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    span = ("2025-03-01", "2025-04-30")
    at_march = _one("Conso. simple", _ENERGY, span, price=0.1735)
    assert at_march["status"] == "not_compared"
    assert at_march["reason"] == "the entry's rate changes within these dates"
    assert at_march["priced"] == pytest.approx([0.12907, 0.17351])
    above = _one("Conso. simple", _ENERGY, span, price=0.19)
    assert above["status"] == "off"
    below = _one("Conso. simple", _ENERGY, span, price=0.12)
    assert below["status"] == "off"


def test_a_line_is_matched_by_its_type_then_by_its_label(freezer: Any) -> None:
    """The hidden line type decides; the printed label stands in where the
    bill carries none, typed with either apostrophe; anything else is left
    out rather than guessed."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    march = ("2025-03-01", "2025-03-31")
    assert _one("Conso. simple", None, march)["status"] == "ok"
    assert _one("Enkelvoudig", _ENERGY, march)["status"] == "ok"
    assert (
        _one("Cotisation sur l\u2019énergie", None, march, price=0.0019)["status"]
        == "ok"
    )
    unknown = _one("Tarif prosumer", None, march)
    assert unknown["status"] == "not_compared"
    assert unknown["reason"] == "no matching charge"
    assert _one("Conso. heures pleines", None, march)["reason"] == (
        "the entry bills a single register"
    )
    assert _one("Conso. simple", _ENERGY, march, meter="bi")["reason"] == (
        "the entry bills a day and a night register"
    )
    assert _one("Conso. simple", _ENERGY, march, unit="kVA")["reason"] == (
        "billed per kVA, priced per kWh"
    )
    assert (
        _one("Distribution variable (kWh)", None, march, region="flanders")["reason"]
        == "network lines are compared on Walloon bills only"
    )


def test_a_month_without_a_card_of_its_own_is_left_out(freezer: Any) -> None:
    """December 2022 has no archived card: the current card would stand in
    for it in the cost walks, which is not what that month was billed."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    old = _one("Conso. simple", _ENERGY, ("2022-12-01", "2022-12-31"))
    assert old["status"] == "not_compared"
    assert old["reason"] == "no tariff card for 2022-12"


@pytest.mark.parametrize(
    ("in_hand", "newest", "status", "reason"),
    [
        # November's card is not out: October's bills it meanwhile.
        (10, 10, "not_compared", "no tariff card for 2026-11"),
        # Out, and not read yet: the month's own card is.
        (10, 11, "ok", None),
        (11, 11, "ok", None),
    ],
)
def test_the_running_month_waits_for_its_own_card(
    freezer: Any, in_hand: int, newest: int, status: str, reason: str | None
) -> None:
    """The first days of November 2026 at the green energy cost its Flex card
    prints, 3,34 c/kWh with VAT, where October's prints 3,25: held to
    October's, a line billed right read as off."""
    freezer.move_to("2026-11-04 12:00:00+01:00")
    line = _one(
        "Coûts énergie verte",
        "GSC administratiekost",
        ("2026-11-01", "2026-11-03"),
        price=0.0315,
        tariff_card_date=None,
        in_hand=date(2026, in_hand, 1),
        newest=date(2026, newest, 1),
    )
    assert line["status"] == status
    assert line["reason"] == reason


def test_a_line_before_the_last_supplier_switch_is_left_out(freezer: Any) -> None:
    """Those days were billed on the contract the entry held before, which
    the entry's own cards do not price."""
    freezer.move_to("2026-11-24 12:00:00+01:00")
    earlier = {
        "previous_contracts": [
            {
                "until": "2025-07-01",
                "data": {"supplier": "luminus", "contract": "x", "region": "wallonia"},
            }
        ]
    }
    results = _checked(_BILL[2:4], **earlier)
    assert results is not None
    assert [(r["start"], r["status"], r["reason"]) for r in results] == [
        (
            "2025-04-01",
            "not_compared",
            "billed under an earlier contract of this entry",
        ),
        ("2025-07-01", "ok", None),
    ]


def test_a_line_that_does_not_read_is_left_out(freezer: Any) -> None:
    freezer.move_to("2026-11-24 12:00:00+01:00")
    broken = _line(
        "energy", "Conso. simple", _ENERGY, ("2025-03-31", "2025-03-01"), "kWh", 0.17
    )
    results = _checked([broken, {"label": 3}, "x"])
    assert results is not None
    assert [r["status"] for r in results] == ["not_compared"] * 3
    assert results[0]["reason"] == "the line does not read"


def test_nothing_is_checked_without_lines_or_a_card() -> None:
    coordinator = SimpleNamespace(_snapshot=None)
    assert _run(check_bill(coordinator, {"lines": _BILL})) is None  # type: ignore[arg-type]
    coordinator = SimpleNamespace(_snapshot=object())
    assert _run(check_bill(coordinator, {})) is None  # type: ignore[arg-type]
    assert _run(check_bill(coordinator, {"lines": []})) is None  # type: ignore[arg-type]


_RESULTS = [
    {
        "label": "Conso. simple",
        "start": "2025-02-01",
        "end": "2025-03-31",
        "status": "ok",
    },
    {
        "label": "Coûts énergie verte",
        "start": "2025-02-01",
        "end": "2026-01-31",
        "status": "off",
    },
]
_BILL_ENTITY = "sensor.meter_last_bill"
_ATTRIBUTES = {
    "issued": "2026-02-12",
    "period_start": "2025-02-01",
    "period_end": "2026-01-31",
    "lines": _BILL,
}


async def test_the_sensor_counts_the_lines_off_and_raises_a_repair(
    hass: HomeAssistant,
) -> None:
    """The state counts the lines off, the lines ride unrecorded, and the
    Repairs card is up while any line is off and down once none is."""
    assert await async_setup_component(hass, "repairs", {})
    entry = make_entry(**_DATA, eneco_bill=_BILL_ENTITY)
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(make_snapshot())
    hass.states.async_set(_BILL_ENTITY, "1074.87", _ATTRIBUTES)
    checked = AsyncMock(return_value=_RESULTS)
    sensor = BillCheckSensor(coordinator, _BILL_ENTITY)
    with (
        patch.object(bill_check, "check_bill", new=checked),
        patch.object(bill_check, "signing_unread", AsyncMock(return_value=None)),
    ):
        await MockEntityPlatform(hass).async_add_entities([sensor])
        await hass.async_block_till_done(wait_background_tasks=True)
        state = hass.states.get(sensor.entity_id)
        assert state is not None
        assert state.state == "1"
        assert state.attributes["issued"] == "2026-02-12"
        assert state.attributes["period_end"] == "2026-01-31"
        assert state.attributes["lines"] == _RESULTS
        assert "lines" in sensor._unrecorded_attributes
        issue_id = f"bill_check_off_{entry.entry_id}"
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.translation_key == "bill_check_off"
        assert issue.translation_placeholders is not None
        assert issue.translation_placeholders == {
            "supplier": "Eneco",
            "contract": issue.translation_placeholders["contract"],
            # Bill text, so escaped for the markdown the card renders.
            "issued": escape_markdown("2026-02-12"),
            "count": "1",
            "lines": escape_markdown("Coûts énergie verte 2025-02-01/2026-01-31"),
        }

        # A bill sensor with nothing read, as while the eneco integration
        # starts: unknown, and the card stays, so one ignored stays ignored.
        checked.return_value = None
        hass.states.async_set(_BILL_ENTITY, "unavailable", {})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(sensor.entity_id).state == "unknown"  # type: ignore[union-attr]
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

        checked.return_value = [_RESULTS[0]]
        hass.states.async_set(_BILL_ENTITY, "1074.88", _ATTRIBUTES)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(sensor.entity_id).state == "0"  # type: ignore[union-attr]
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # Removed as an unload removes it, which stops its daily check.
    await sensor.async_remove()


async def test_no_card_is_raised_while_the_signing_card_is_not_read(
    hass: HomeAssistant,
) -> None:
    """A line still off while the card signed on cannot be read raises no
    Repairs card, and one already up stays: the next check after the read
    works settles it."""
    assert await async_setup_component(hass, "repairs", {})
    entry = make_entry(**_DATA, eneco_bill=_BILL_ENTITY)
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._set_snapshot(make_snapshot())
    hass.states.async_set(_BILL_ENTITY, "1074.87", _ATTRIBUTES)
    unread = AsyncMock(return_value=date(2022, 10, 1))
    sensor = BillCheckSensor(coordinator, _BILL_ENTITY)
    issue_id = f"bill_check_off_{entry.entry_id}"
    with (
        patch.object(bill_check, "check_bill", AsyncMock(return_value=_RESULTS)),
        patch.object(bill_check, "signing_unread", new=unread),
    ):
        await MockEntityPlatform(hass).async_add_entities([sensor])
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(sensor.entity_id).state == "1"  # type: ignore[union-attr]
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
        unread.return_value = None
        hass.states.async_set(_BILL_ENTITY, "1074.88", _ATTRIBUTES)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
        unread.return_value = date(2022, 10, 1)
        hass.states.async_set(_BILL_ENTITY, "1074.89", _ATTRIBUTES)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await sensor.async_remove()


async def test_the_card_goes_with_the_bill_sensor(hass: HomeAssistant) -> None:
    """Clearing the picker takes the Repairs card down at the next setup."""
    entry = make_entry(**_DATA)
    entry.add_to_hass(hass)
    issue_id = f"bill_check_off_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="bill_check_off",
    )
    picked = make_entry(**_DATA, eneco_bill=_BILL_ENTITY)
    picked.add_to_hass(hass)
    kept = f"bill_check_off_{picked.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        kept,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="bill_check_off",
    )
    moved = make_entry(**_DATA, eneco_bill=_BILL_ENTITY, supplier="cociter")
    moved.add_to_hass(hass)
    gone = f"bill_check_off_{moved.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        gone,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="bill_check_off",
    )
    for each in (entry, picked, moved):
        bill_check.clear_unless_checked(hass, each)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, kept) is not None
    # A switch away from Eneco leaves the picked sensor, which checks nothing.
    assert ir.async_get(hass).async_get_issue(DOMAIN, gone) is None


@pytest.mark.parametrize(
    ("picked", "count"),
    [
        ({}, 0),
        ({"eneco_bill": _BILL_ENTITY}, 1),
        ({"eneco_bill": _BILL_ENTITY, "supplier": "cociter"}, 0),
    ],
)
async def test_the_sensor_exists_only_with_a_bill_picked(
    hass: HomeAssistant, picked: dict[str, str], count: int
) -> None:
    from custom_components.be_electricity_prices.coordinator_data import (
        CoordinatorData,
    )

    entry = make_entry(**(_DATA | picked))
    entry.runtime_data = SimpleNamespace(
        data=CoordinatorData(), entry=entry, intended_unique_ids={}
    )
    added: list[Any] = []
    await async_setup_entry(
        hass,
        entry,
        lambda entities: added.extend(entities),  # type: ignore[arg-type]
    )
    found = [e for e in added if isinstance(e, BillCheckSensor)]
    assert len(found) == count
    if found:
        assert found[0].unique_id == f"{entry.entry_id}_bill_check"
        assert found[0].unique_id in entry.runtime_data.intended_unique_ids["sensor"]


async def _to_meters(
    hass: HomeAssistant, entry: Any, supplier: str, contract: str = "power_flex"
) -> Any:
    """The edit branch walked to the meters step on the entry's own answers."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "edit"}
    )
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": supplier, "region": "wallonia"},
        "contract": {"contract": contract},
        "dso": {"dso": "ores"},
        "meter": {"meter": "mono"},
        "solar": {"solar_kva": "5.0", "solar_regime": "compensation"},
    }
    while result["step_id"] != "meters":
        assert result["type"] == data_entry_flow.FlowResultType.FORM, result
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    return result


async def _to_bill(hass: HomeAssistant, entry: Any) -> Any:
    """The options menu's Check an Eneco bill item."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "bill" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "bill"}
    )
    assert result["step_id"] == "bill"
    return result


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_bill_item_takes_a_last_bill_sensor_only(
    hass: HomeAssistant,
) -> None:
    """Offered on an Eneco entry; another sensor of the eneco integration
    is refused, a last bill sensor is kept, shown again, and a blank picker
    clears it. The meters step leaves it alone."""
    registry = er.async_get(hass)
    bill = registry.async_get_or_create("sensor", "eneco_be", "meter_last_bill")
    status = registry.async_get_or_create("sensor", "eneco_be", "meter_status")
    entry = make_entry(**_DATA)
    entry.add_to_hass(hass)

    result = await _to_bill(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"eneco_bill": status.entity_id}
    )
    assert result["errors"] == {"eneco_bill": "eneco_bill_not_a_bill"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"eneco_bill": bill.entity_id}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["eneco_bill"] == bill.entity_id

    result = await _to_meters(hass, entry, "eneco")
    assert "eneco_bill" not in result["data_schema"].schema
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["eneco_bill"] == bill.entity_id

    result = await _to_bill(hass, entry)
    key = next(iter(result["data_schema"].schema))
    assert key.description == {"suggested_value": bill.entity_id}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "eneco_bill" not in entry.data


def _eneco_bills(hass: HomeAssistant) -> tuple[er.RegistryEntry, er.RegistryEntry]:
    """The last bill sensors of an Eneco login's electricity and gas meters."""
    eneco = MockConfigEntry(
        domain="eneco_be",
        subentries_data=[
            ConfigSubentryDataWithId(
                data={"ean": "541449000000000001", "energy_type": "Electricity"},
                subentry_id="power",
                subentry_type="meter",
                title="Electricity",
                unique_id=None,
            ),
            ConfigSubentryDataWithId(
                data={"ean": "541449000000000002", "energy_type": "Gas"},
                subentry_id="gas",
                subentry_type="meter",
                title="Gas",
                unique_id=None,
            ),
        ],
    )
    eneco.add_to_hass(hass)
    registry = er.async_get(hass)
    power, gas = (
        registry.async_get_or_create(
            "sensor",
            "eneco_be",
            f"{ean}_last_bill",
            config_entry=eneco,
            config_subentry_id=subentry,
        )
        for ean, subentry in (
            ("541449000000000001", "power"),
            ("541449000000000002", "gas"),
        )
    )
    return power, gas


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_bill_of_a_gas_meter_is_refused(hass: HomeAssistant) -> None:
    """The Eneco meter behind the sensor says which energy it bills: a gas
    meter's lines are refused, and an electricity meter's taken."""
    power, gas = _eneco_bills(hass)
    entry = make_entry(**_DATA)
    entry.add_to_hass(hass)

    result = await _to_bill(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"eneco_bill": gas.entity_id}
    )
    assert result["errors"] == {"eneco_bill": "eneco_bill_other_energy"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"eneco_bill": power.entity_id}
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data["eneco_bill"] == power.entity_id


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_another_supplier_is_offered_no_bill_and_drops_one(
    hass: HomeAssistant,
) -> None:
    entry = make_entry(**(_DATA | {"eneco_bill": _BILL_ENTITY}))
    entry.add_to_hass(hass)
    result = await _to_meters(hass, entry, "cociter", "cociter_variable")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert "eneco_bill" not in entry.data
    # And its menu has no Eneco bill to pick.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "bill" not in result["menu_options"]


async def test_a_gas_bill_linked_before_it_was_refused_is_not_checked(
    hass: HomeAssistant,
) -> None:
    """A gas meter's bill picked before the picker refused one stays in the
    entry's data: no sensor checks it, and its Repairs card goes."""
    from custom_components.be_electricity_prices.coordinator_data import (
        CoordinatorData,
    )

    power, gas = _eneco_bills(hass)
    found = {}
    for bill in (power, gas):
        entry = make_entry(**(_DATA | {"eneco_bill": bill.entity_id}))
        entry.add_to_hass(hass)
        issue_id = f"bill_check_off_{entry.entry_id}"
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="bill_check_off",
        )
        bill_check.clear_unless_checked(hass, entry)
        entry.runtime_data = SimpleNamespace(
            data=CoordinatorData(), entry=entry, intended_unique_ids={}
        )
        added: list[Any] = []
        await async_setup_entry(
            hass,
            entry,
            added.extend,  # type: ignore[arg-type]
        )
        found[bill.entity_id] = (
            [e for e in added if isinstance(e, BillCheckSensor)],
            ir.async_get(hass).async_get_issue(DOMAIN, issue_id),
        )
    sensors, issue = found[power.entity_id]
    assert len(sensors) == 1 and issue is not None
    sensors, issue = found[gas.entity_id]
    assert sensors == [] and issue is None


def test_the_bill_sensor_stays_out_of_the_diagnostics() -> None:
    """Its entity id is named after the meter's EAN."""
    from custom_components.be_electricity_prices.diagnostics import TO_REDACT

    assert "eneco_bill" in TO_REDACT
