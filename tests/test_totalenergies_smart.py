"""TotalEnergies myComfort Smart and Smart Fixe (#220): three bands of hours,
on the real December 2026 cards of the three regions, in either language."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.cohort import _cohort_legs
from custom_components.be_electricity_prices.cohort_legs import _month_indexed_leg
from custom_components.be_electricity_prices.pricing import (
    compute_breakdown,
    dso_impact_band,
    tou_slot,
)
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    _totalenergies_range,
    totalenergies,
)
from custom_components.be_electricity_prices.providers._rates import (
    SpotMonthlyRates,
    TimeOfUseRates,
)
from custom_components.be_electricity_prices.providers._settle import is_settled
from custom_components.be_electricity_prices.providers._totalenergies_smart import (
    monthly_index,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.snapshot_codec import (
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.spot_stats import (
    _energy_is_rlp_indexed,
    _rlp_blend_for,
)
from tests import fixture_text, make_entry

_SMART = "totalenergies_mycomfort_smart"
_FIXED = "totalenergies_mycomfort_smart_fixed"
_BRUSSELS = ZoneInfo("Europe/Brussels")


def _text(name: str) -> str:
    return fixture_text(f"totalenergies_{name}.pdf", layout=True)


def _parse(contract: str, name: str, region: str) -> SupplierSnapshot:
    return totalenergies.parse_snapshot(contract, _text(name), region)


def _flemish() -> SupplierSnapshot:
    return _parse(_SMART, "mycomfort_smart_v_2026-12", "flanders")


def _walloon_fixed() -> SupplierSnapshot:
    return _parse(_FIXED, "mycomfort_smart_fixed_w_2026-12", "wallonia")


@pytest.mark.parametrize(
    ("name", "region", "cev", "printed", "formulas"),
    [
        (
            "mycomfort_smart_v_2026-12",
            "flanders",
            1.57,
            (38.18, 32.25, 25.72),
            ((0.1277, 5.65), (0.1119, 3.82), (0.0907, 2.7)),
        ),
        (
            "mycomfort_smart_w_2026-12_nl",
            "wallonia",
            3.34,
            (40.42, 34.29, 27.47),
            None,
        ),
        (
            "mycomfort_smart_b_2026-12",
            "brussels",
            2.62,
            (43.72, 35.32, 26.60),
            ((0.127, 11.04), (0.1115, 6.81), (0.0879, 4.19)),
        ),
    ],
)
def test_each_band_is_read_with_its_formula(
    name: str, region: str, cev: float, printed: Any, formulas: Any
) -> None:
    """The monthly block's prices rather than the regulator's estimate above
    them, less the green contribution the card folds in, which is billed
    beside. Printed at the index the rest of the range is, 237,8 EUR/MWh."""
    snap = _parse(_SMART, name, region)
    energy = snap.energy
    assert isinstance(energy, TimeOfUseRates)
    assert [energy.peak, energy.transition, energy.offpeak] == pytest.approx(
        [(rate - cev) / 100 for rate in printed]
    )
    assert energy.yearly_fixed_fee == 90.0
    assert energy.month_indexed and energy.rlp_indexed
    assert energy.weekend_rule == "daily_bands" and energy.rlp_blend == "columns"
    assert monthly_index(_text(name)) == pytest.approx(0.2378, abs=0.0001)
    taxes = snap.taxes
    assert taxes.flanders_renewables + taxes.wallonia_renewables + (
        taxes.brussels_renewables
    ) == pytest.approx(cev / 100)
    if formulas is not None:
        pairs = (
            (energy.formula_factor_peak, energy.formula_base_peak),
            (energy.formula_factor_transition, energy.formula_base_transition),
            (energy.formula_factor_offpeak, energy.formula_base_offpeak),
        )
        for got, (factor, base) in zip(pairs, formulas, strict=True):
            assert got == pytest.approx((factor * 10.6, (base * 1.06 - cev) / 100))
    assert snap.publication_label == "décembre 2026"


@pytest.mark.parametrize(
    ("name", "region", "cev", "printed"),
    [
        ("mycomfort_smart_fixed_v_2026-12_nl", "flanders", 1.57, (27.95, 23.71, 19.41)),
        ("mycomfort_smart_fixed_w_2026-12", "wallonia", 3.34, (30.20, 25.71, 21.20)),
        ("mycomfort_smart_fixed_b_2026-12_nl", "brussels", 2.62, (33.56, 26.81, 20.59)),
    ],
)
def test_the_fixed_card_s_bands_are_the_term_s(
    name: str, region: str, cev: float, printed: Any
) -> None:
    energy = _parse(_FIXED, name, region).energy
    assert isinstance(energy, TimeOfUseRates)
    peak, transition, offpeak = ((rate - cev) / 100 for rate in printed)
    assert [energy.peak, energy.transition, energy.offpeak] == pytest.approx(
        [peak, transition, offpeak]
    )
    assert replace(energy, peak=1.0, transition=1.0, offpeak=1.0) == TimeOfUseRates(
        peak=1.0,
        transition=1.0,
        offpeak=1.0,
        yearly_fixed_fee=90.0,
        weekend_rule="daily_bands",
    )
    assert monthly_index(_text(name)) is None


@pytest.mark.parametrize(
    ("name", "region", "current", "factor"),
    [
        # The French Walloon card prints its monthly block's heading in Dutch:
        # unread, the regulator's estimate (5,21) was credited instead.
        ("injection_mycomfort_smart_w_2026-12", "wallonia", 0.0934, 0.4225),
        ("injection_mycomfort_smart_v_2026-12_nl", "flanders", 0.0680, 0.3137),
    ],
)
@pytest.mark.parametrize("contract", [_SMART, _FIXED])
def test_the_feed_in_card_is_the_smart_offer_s(
    contract: str, name: str, region: str, current: float, factor: float
) -> None:
    leg, month = totalenergies.parse_injection_card(contract, _text(name), region)
    assert leg is not None and leg.month_indexed
    assert leg.current == pytest.approx(current)
    assert (leg.factor, leg.base) == pytest.approx((factor, -0.005))
    assert month.split()[1] == "2026"


def test_another_card_at_the_address_is_refused() -> None:
    fixed = _text("mycomfort_smart_fixed_w_2026-12")
    smart = _text("mycomfort_smart_v_2026-12")
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot(_SMART, fixed, "wallonia")
    with pytest.raises(ExtractorError, match="not myComfort Smart Fixe"):
        totalenergies.parse_snapshot(_FIXED, smart, "flanders")
    with pytest.raises(ExtractorError, match="not myComfort Variable"):
        totalenergies.parse_snapshot("totalenergies_mycomfort", smart, "flanders")
    with pytest.raises(ExtractorError, match="not Injection myComfort Smart"):
        totalenergies.parse_injection_card(
            _SMART,
            _text("injection_mycomfort_v_2026-12"),
            "flanders",
        )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # Two bands swapped in the heading, a formula in the wrong band, one
        # restated in another unit, one gone.
        (
            "Heures pleines Heures creuses Heures super-creuses",
            "Heures creuses Heures pleines Heures super-creuses",
        ),
        ("0.1277 * BELPEXM_RLP + 5.65", "0.0907 * BELPEXM_RLP + 5.65"),
        ("fixe 1 (c€/kWh)", "fixe 1 (€/MWh)"),
        ("0.1119 * BELPEXM_RLP + 3.82", ""),
    ],
)
def test_a_card_whose_bands_do_not_hold_together_is_refused(old: str, new: str) -> None:
    text = _text("mycomfort_smart_v_2026-12")
    assert old in text
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot(_SMART, text.replace(old, new), "flanders")


def test_an_estimate_off_its_formulas_leaves_the_monthly_prices() -> None:
    """The regulator's row, not billed where the block is read, is spread over
    3 EUR/MWh on other cards of the range."""
    text = _text("mycomfort_smart_v_2026-12")
    assert "28,82 24,05 19,08" in text
    off = text.replace("28,82 24,05 19,08", "29,82 24,05 19,08")
    read = totalenergies.parse_snapshot(_SMART, off, "flanders")
    assert read.energy == _flemish().energy
    with pytest.raises(ExtractorError, match="one index"):
        totalenergies.parse_snapshot(
            _SMART, off.replace("prix mensuels", "prix"), "flanders"
        )


@pytest.mark.parametrize("row", ["30,20 25,71 21,20 90,00", "90,00 21,20 25,71 30,20"])
def test_a_fixed_card_s_misplaced_figures_are_refused(row: str) -> None:
    text = _text("mycomfort_smart_fixed_w_2026-12")
    assert "90,00 30,20 25,71 21,20" in text
    with pytest.raises(ExtractorError, match="out of order"):
        totalenergies.parse_snapshot(
            _FIXED, text.replace("90,00 30,20 25,71 21,20", row), "wallonia"
        )


def test_a_card_without_its_monthly_block_bills_the_table_s_row() -> None:
    text = _text("mycomfort_smart_v_2026-12").replace("prix mensuels", "prix")
    energy = totalenergies.parse_snapshot(_SMART, text, "flanders").energy
    assert isinstance(energy, TimeOfUseRates)
    assert energy.peak == pytest.approx((28.82 - 1.57) / 100)
    assert monthly_index(text) is None


def test_the_bands_are_the_cwape_ones_every_day() -> None:
    """The product page's hours: 17-22 dearest, 7-11 and 22-1 between, 1-7 and
    11-17 cheapest, on any day, a Sunday and a holiday included."""
    for day in (date(2026, 12, 23), date(2026, 12, 25), date(2026, 12, 27)):
        slots = [
            tou_slot(
                datetime(day.year, day.month, day.day, hour, tzinfo=_BRUSSELS),
                "daily_bands",
            )
            for hour in range(24)
        ]
        assert slots == (
            ["transition"]
            + ["offpeak"] * 6
            + ["transition"] * 4
            + ["offpeak"] * 6
            + ["peak"] * 5
            + ["transition"] * 2
        )
    when = datetime(2026, 12, 27, 18, tzinfo=_BRUSSELS)
    assert dso_impact_band(when) == "pic"


@pytest.mark.parametrize("mode", ["bi_horaire", "impact"])
def test_the_energy_bands_leave_the_network_tariff_alone(mode: Any) -> None:
    """The page says the two are independent: the household's own network
    configuration bills its network, whatever this contract's bands."""
    snap = _walloon_fixed()
    ores = snap.dsos["ores"]
    sunday_evening = datetime(2026, 12, 27, 18, tzinfo=_BRUSSELS)
    priced = compute_breakdown(
        snap,
        "ores",
        "wallonia",
        sunday_evening,
        meter="dynamic",
        dso_tariff_mode=mode,
    )
    assert priced.energy == pytest.approx((30.20 - 3.34) / 100)
    distribution = ores.distribution_pic if mode == "impact" else ores.distribution_peak
    assert distribution is not None
    assert priced.network == pytest.approx(distribution + ores.transport)


def test_a_day_ahead_source_prices_the_bands_on_the_load_weighted_mean() -> None:
    snap = _flemish()
    assert _energy_is_rlp_indexed(snap.energy)
    assert _rlp_blend_for(snap.energy) == "columns"
    leg = _month_indexed_leg(snap, make_entry(api_key="k"))
    assert isinstance(leg, SpotMonthlyRates)
    assert (leg.rlp_indexed, leg.rlp_blend) == (True, "columns")
    assert leg.weekend_rule == "daily_bands"
    assert leg.factor_transition == pytest.approx(0.1119 * 10.6)
    assert _month_indexed_leg(snap, make_entry()) is None


async def test_a_fixed_contract_keeps_the_bands_it_was_signed_at(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A later card's bands are other customers': billed on them, a Smart Fixe
    contract moved with every month's card."""
    freezer.move_to("2027-02-10 12:00:00+01:00")
    signed = _walloon_fixed()
    assert isinstance(signed.energy, TimeOfUseRates)
    later = replace(signed, energy=replace(signed.energy, peak=0.5, offpeak=0.3))
    entry = make_entry(
        supplier="totalenergies", contract=_FIXED, contract_start_date="2026-12-15"
    )
    with patch(
        "custom_components.be_electricity_prices.cohort.month_card",
        AsyncMock(return_value=signed),
    ):
        legs = await _cohort_legs(
            hass,
            MagicMock(),
            EXTRACTORS["totalenergies"],
            _FIXED,
            "wallonia",
            entry,
            later,
        )
    assert legs.splice(later).energy == signed.energy


async def test_a_closed_month_settles_on_the_next_card_s_index(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """These are December's cards titled for January, so December settles at
    the 237,8 they are printed at, on its own formulas."""
    freezer.move_to("2027-01-20 12:00:00+01:00")
    _totalenergies_range._RANGE_HEARD.clear()
    names = {
        "MYCOMFORT-SMART_ELECTRICITY_VL_FR": "mycomfort_smart_v_2026-12",
        "INJECTION_MYCOMFORT-SMART_ELECTRICITY_VL_FR": "injection_mycomfort_v_2026-12",
        "MYCOMFORT_ELECTRICITY_VL_FR": "mycomfort_v_2026-12",
    }

    async def serve(_session: Any, url: str) -> str:
        name = url.rsplit("/", 1)[1].removesuffix(".pdf")
        if name not in names:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        text = _text(names[name]).replace("décembre 2026", "janvier 2027")
        return text.replace(
            "TotalEnergies Injection Variable",
            "TotalEnergies Injection myComfort Smart",
        )

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", serve)
    card = _flemish()
    assert isinstance(card.energy, TimeOfUseRates)
    held = replace(card, energy=replace(card.energy, peak=0.1), provisional=True)
    settled = await totalenergies.settle_month(
        SimpleNamespace(),  # type: ignore[arg-type]
        _SMART,
        "flanders",
        date(2026, 12, 1),
        replace(held, provisional=False),
    )
    energy = settled.energy
    assert isinstance(energy, TimeOfUseRates) and is_settled(settled)
    assert energy.index_realised == pytest.approx(0.2378, abs=0.0001)
    assert energy.peak == pytest.approx(card.energy.peak, abs=0.0001)
    _totalenergies_range._RANGE_HEARD.clear()


def test_a_card_of_january_2027_is_on_the_plain_mean() -> None:
    """Served under myComfort Fixe's Dutch address in Flanders, which refuses
    it. Its formulas name BELPEXM, and its rates are at 183,4 EUR/MWh."""
    name = "mycomfort_smart_v_2027-01_nl"
    with pytest.raises(ExtractorError, match="the card is not"):
        _parse("totalenergies_mycomfort_fixed", name, "flanders")
    energy = _parse(_SMART, name, "flanders").energy
    assert isinstance(energy, TimeOfUseRates)
    assert energy.month_indexed and not energy.rlp_indexed
    assert [
        energy.formula_factor_peak,
        energy.formula_factor_transition,
        energy.formula_factor_offpeak,
    ] == pytest.approx([f * 1.06 * 10 for f in (0.1317, 0.1151, 0.0936)])
    assert monthly_index(_text(name)) == pytest.approx(0.1834, abs=0.0001)


@pytest.mark.parametrize("bands", [1, 3])
def test_the_weighted_index_is_read_with_a_hyphen(bands: int) -> None:
    text = _text("mycomfort_smart_v_2027-01_nl").replace("BELPEXM", "BELPEXM_RLP")
    card = totalenergies.parse_snapshot(_SMART, text, "flanders")
    text = text.replace("BELPEXM_RLP", "BELPEXM-RLP", bands)
    assert totalenergies.parse_snapshot(_SMART, text, "flanders").energy == card.energy
    assert getattr(card.energy, "rlp_indexed", False)


def test_bands_on_two_indices_are_refused() -> None:
    text = _text("mycomfort_smart_v_2027-01_nl").replace("BELPEXM", "BELPEXM_RLP", 1)
    with pytest.raises(ExtractorError, match="Smart formula not found"):
        totalenergies.parse_snapshot(_SMART, text, "flanders")


@pytest.mark.parametrize("snap", [_flemish, _walloon_fixed])
def test_a_card_survives_the_store_and_the_archive(snap: Any) -> None:
    card = snap()
    row = _snapshot_to_dict(card, fetched_at=datetime.now(_BRUSSELS))
    back = _snapshot_from_dict(row)
    assert back is not None
    assert (back[0] if isinstance(back, tuple) else back).energy == card.energy


def test_a_row_of_another_banded_card_gains_no_field() -> None:
    """Every Engie and Luminus row in the archive was written without them."""
    row = _snapshot_to_dict(
        replace(
            _walloon_fixed(),
            energy=TimeOfUseRates(peak=0.3, transition=0.2, offpeak=0.1),
        ),
        fetched_at=datetime.now(_BRUSSELS),
    )
    assert not {"rlp_indexed", "rlp_blend"} & set(row["energy"])


@pytest.mark.parametrize(
    "crafted",
    [
        "Heures pleines " * 20_000,
        "1" * 100_000 + " * BELPEXM_RLP + 1",
        "0.1" + " " * 100_000 + "* BELPEXM_RLP",
        "prix mensuels Heures pleines :" + " " * 100_000,
    ],
)
def test_a_crafted_smart_card_is_read_in_time_linear_in_its_length(
    crafted: str,
) -> None:
    started = time.perf_counter()
    with pytest.raises(ExtractorError):
        totalenergies.extract_smart_energy(crafted, fixed=False)
    monthly_index(crafted)
    assert time.perf_counter() - started < timedelta(seconds=2).total_seconds()
