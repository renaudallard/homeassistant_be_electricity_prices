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

"""Tests for the opt-in daily supplier ranking and the sensor it feeds."""

from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.compare_table import (
    DailyCompare,
    RankedRow,
)
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator_data import CoordinatorData
from custom_components.be_electricity_prices.pricing import MeterType
from custom_components.be_electricity_prices.sensor import (
    PotentialSavingSensor,
    async_setup_entry,
)
from tests import device_info_field, make_entry
from tests.harness import MockConfigEntry

_RAN_AT = datetime(2026, 8, 30, 3, 17, tzinfo=dt_util.UTC)

# A household for a sweep whose rows are stubbed: the volume the ranking names.
_HOME = SimpleNamespace(
    placeholders={
        "annual_kwh": "3500",
        "consumption_source": "365 days measured",
        "solar_note": "",
    },
    ytd_kwh=3400.0,
    signing_unread=None,
)


async def _past_progress(hass: Any, result: Any) -> Any:
    """The first step after the progress steps of an options flow."""
    for _ in range(400):
        if result["type"] is not FlowResultType.SHOW_PROGRESS:
            break
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    return result


def _result(**kw: Any) -> DailyCompare:
    rows = kw.pop(
        "rows",
        (
            RankedRow("Mega Online Fixed", 1102.75),
            RankedRow("Eneco Zon & Wind Flex", 1272.75, is_own=True),
            RankedRow("Luminus Comfy Fixed", 1310.20),
            RankedRow("Ecofix Fix 1 jaar", None, None, "card not readable"),
        ),
    )
    return DailyCompare(
        rows=rows,
        own=kw.pop("own", 1272.75),
        priced=kw.pop("priced", 2),
        total=kw.pop("total", 3),
        ran_at=kw.pop("ran_at", _RAN_AT),
    )


def _coord(
    entry: MockConfigEntry, result: DailyCompare | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        data=CoordinatorData(),
        entry=entry,
        daily_compare=result,
        intended_unique_ids={},
    )


def _coord_with_spots(spots: dict[datetime, float]) -> SimpleNamespace:
    """The only thing the year-to-date pass asks a coordinator for."""
    return SimpleNamespace(
        _historical_spots=spots,
        _historical_spot_quarters={},
    )


def test_saving_is_measured_against_the_household_not_the_field() -> None:
    """The saving is own minus cheapest ALTERNATIVE. Ranking the own row as
    the cheapest and subtracting it from itself would report zero on exactly
    the household that has nothing to gain, which is indistinguishable from
    a sweep that failed."""
    result = _result()
    assert result.cheapest is not None
    assert result.cheapest.label == "Mega Online Fixed"
    assert result.saving == 1272.75 - 1102.75


def test_own_row_is_never_offered_as_the_cheapest() -> None:
    """A household already on the best contract in its region: the cheapest
    ALTERNATIVE is the runner-up, and the saving goes negative to say so."""
    result = _result(
        rows=(
            RankedRow("Eneco Zon & Wind Flex", 900.00, is_own=True),
            RankedRow("Mega Online Fixed", 1102.75),
        ),
        own=900.00,
    )
    assert result.cheapest is not None
    assert result.cheapest.label == "Mega Online Fixed"
    assert result.saving == 900.00 - 1102.75
    assert result.saving < 0


def test_no_own_row_reports_unknown_rather_than_zero() -> None:
    """A cold entry whose own card has not resolved has no baseline. Zero
    would read as "nothing to save" when the truth is "not known yet"."""
    result = _result(
        rows=(RankedRow("Mega Online Fixed", 1102.75),),
        own=None,
    )
    assert result.cheapest is not None
    assert result.saving is None


def test_nothing_priced_reports_unknown() -> None:
    result = _result(rows=(RankedRow("Ecofix", None, None, "unreachable"),), own=1000.0)
    assert result.cheapest is None
    assert result.saving is None


def test_sensor_publishes_the_saving_and_the_ranking() -> None:
    entry = make_entry(daily_compare=True)
    sensor = PotentialSavingSensor(_coord(entry, _result()))  # type: ignore[arg-type]
    assert sensor.native_value == 170.0
    attrs = sensor.extra_state_attributes
    assert attrs["cheapest"] == "Mega Online Fixed"
    assert attrs["cheapest_annual_eur"] == 1102.75
    assert attrs["own_annual_eur"] == 1272.75
    assert attrs["priced"] == 2
    assert attrs["total"] == 3
    assert attrs["last_run"] == _RAN_AT.isoformat()
    assert attrs["volume_basis"] is None

    # Cheapest first, and a row that could not be priced sorts last with its
    # reason rather than being dropped: a missing row reads as "not
    # competitive", which is the one thing it does not mean.
    labels = [r["label"] for r in attrs["ranking"]]
    assert labels[0] == "Mega Online Fixed"
    assert labels[-1] == "Ecofix Fix 1 jaar"
    assert attrs["ranking"][-1]["status"] == "card not readable"
    assert attrs["ranking"][-1]["annual_eur"] is None
    # The own row is flagged so a dashboard can pick it out.
    assert [r["label"] for r in attrs["ranking"] if r["is_own"]] == [
        "Eneco Zon & Wind Flex"
    ]


def test_the_ranking_carries_the_year_to_date_and_is_not_recorded() -> None:
    """The nightly sweep fills a year-to-date figure per row, and it has to
    reach somewhere a user can read it.

    It used to exist only on the options page while that page was open: the
    scheduled sweep never computed it, the dialog that did never stored what
    it computed, and the sensor dropped the field even when it was set. All
    three had to change together for the number to be visible at all.
    """
    rows = (
        RankedRow("Mega Online Fixed", 1102.75, ytd=612.40),
        RankedRow("Eneco Zon & Wind Flex", 1272.75, ytd=708.11, is_own=True),
        # No archive deep enough to answer honestly: the column stays absent
        # rather than carrying a figure built on different months.
        RankedRow("Luminus Comfy Fixed", 1310.20),
    )
    entry = make_entry(daily_compare=True)
    # Ran just now: an earlier year's column is left out.
    result = _result(rows=rows, ran_at=dt_util.utcnow())
    sensor = PotentialSavingSensor(_coord(entry, result))  # type: ignore[arg-type]
    ranking = sensor.extra_state_attributes["ranking"]
    assert [r.get("ytd_eur") for r in ranking] == [612.40, 708.11, None]

    # And the table stays out of the recorder. It is replaced wholesale every
    # night, so storing a snapshot of every row daily forever answers nothing,
    # and excluding it is also what keeps the small keys beside it safe from
    # the 16 KB cap, which an over-cap state would cost their history entirely.
    assert "ranking" in PotentialSavingSensor._unrecorded_attributes
    assert "cheapest_annual_eur" not in PotentialSavingSensor._unrecorded_attributes


async def test_the_own_row_year_to_date_is_priced_on_the_raw_card(
    hass: HomeAssistant,
) -> None:
    """The page's own row must answer the same question as the sensor.

    ``_compute_current_year_cost`` re-resolves the cohort itself, so the page
    handed it the already-spliced card and called that idempotent. It is not:
    the splice has turned a spot-monthly leg into a variable one by then, the
    month-indexed re-price finds nothing to do, and every past month falls
    back to the figure its card printed, which is the PREVIOUS month's index.
    The coordinator hands the same function ``coord._snapshot``, so the page
    hands it the raw card too.
    """
    from custom_components.be_electricity_prices import compare_engine

    entry = MockConfigEntry(domain=DOMAIN, data={"supplier": "eneco", "contract": "x"})
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    spliced = object()
    raw = object()
    sweep = {
        "region": "wallonia",
        "rows": [RankedRow(label="Eneco Zon & Wind Flex", annual=1272.75, is_own=True)],
        "labels": {},
        "household": SimpleNamespace(
            spot_dict={},
            today_local=dt_util.now().date(),
            ytd_from=date(dt_util.now().year, 1, 1),
            current_snapshot=spliced,
            raw_snapshot=raw,
            parsed_snapshot=None,
            quote_entry=entry,
            peak_kw=4.0,
            monthly_peaks={"2026-01-01": 3.3},
        ),
    }
    seen: list[object] = []
    peaks: list[object] = []

    async def _capture(_hass, _session, _extractor, snapshot, *a, **k):  # type: ignore[no-untyped-def]
        seen.append(snapshot)
        peaks.append(k.get("monthly_peaks"))
        return 708.11

    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _capture,
        ),
        patch.object(
            compare_engine, "_coordinator_rlp_weights", lambda *_a, **_k: None
        ),
        patch.object(
            compare_engine, "_coordinator_rlp_index_weights", lambda *_a, **_k: None
        ),
    ):
        await engine.fill_ytd_column(sweep, None)

    assert seen, "the own row's year-to-date was never computed"
    assert seen[0] is raw
    assert seen[0] is not spliced
    # Each month's own capacity peak, as the sensor bills it (#203).
    assert peaks[0] == {"2026-01-01": 3.3}


async def test_the_own_row_carries_the_year_to_date_it_is_compared_against(
    hass: HomeAssistant,
) -> None:
    """Every other year-to-date figure is only readable against this one.

    The own row never carried it: the candidate list drops the household's own
    contract by design, so its label is absent from the label map the pass
    looks rows up in, and it fell through the same branch as a row that could
    not be priced. The number was being computed at the top of the pass, to
    warm the month cache, and thrown away.
    """
    from custom_components.be_electricity_prices import compare_engine

    entry = MockConfigEntry(domain=DOMAIN, data={"supplier": "eneco", "contract": "x"})
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    own = RankedRow(label="Eneco Zon & Wind Flex", annual=1272.75, is_own=True)
    other = RankedRow(label="Mega Online Fixed", annual=1102.75)
    sweep = {
        "region": "wallonia",
        "rows": [own, other],
        # The own label is deliberately NOT here, exactly as build_sweep
        # leaves it: that is the condition the bug lived in.
        "labels": {"Mega Online Fixed": ("mega", "online_fixed", False)},
        "household": SimpleNamespace(
            spot_dict={},
            # In January no month has closed, and the gate below is open.
            today_local=date(2026, 9, 20),
            ytd_from=date(2026, 1, 1),
            current_snapshot=object(),
            raw_snapshot=object(),
            parsed_snapshot=None,
            quote_entry=entry,
            peak_kw=4.0,
            monthly_peaks={},
        ),
    }

    # The pass imports these inside the function, so they patch at the source.
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            AsyncMock(return_value=708.11),
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            return_value=set(),
        ),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(engine, "_sweep_card", AsyncMock()) as sweep_card,
        patch.object(compare_engine, "_sweep_rows", return_value={}),
    ):
        rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))

    by_label = {r.label: r for r in rows}
    assert by_label["Eneco Zon & Wind Flex"].ytd == 708.11
    # The alternative still answers to the coverage gate, which an empty
    # baseline closes before its card is read: no archived months, no figure.
    assert by_label["Mega Online Fixed"].ytd is None
    sweep_card.assert_not_awaited()


async def test_the_pass_prices_a_row_on_the_same_target_side_as_its_annual_figure(
    hass: HomeAssistant,
) -> None:
    """The annual row quotes a candidate on the meter its kind forces, on
    Tarif Impact mode for a Tarif Impact card, and on the card resolved per
    entry. The year-to-date pass handed the engine the household's own proxy
    entry and the raw card instead, so a Tarif Impact row was billed on the
    bi-horaire columns plus the terme fixe the tariff does not charge, and
    an ex-VAT card's running month carried fees short of VAT: one row, two
    answers, in a column the table sorts.
    """
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.providers._rates import ImpactRates
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_snapshot

    seen: dict[str, Any] = {}

    async def _capture(
        hass_: Any, session: Any, ext: Any, snap: Any, entry: Any, **kw: Any
    ) -> float:
        seen["snapshot"] = snap
        seen["entry"] = entry
        seen.update(kw)
        return 2386.52

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "luminus",
            "contract": "luminus_smartflex",
            "region": "wallonia",
            "dso": "ores",
            "meter": "dynamic",
            "dso_tariff_mode": "bi_horaire",
            "solar_regime": "none",
        },
    )
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    # A card printed ex-VAT, so resolving it per entry changes its figures.
    raw = make_snapshot(
        supplier="octaplus",
        contract="octaplus_fixed_impact",
        energy=ImpactRates(pic=0.30, medium=0.20, eco=0.10),
        taxes=TaxOverlay(federal_excise=0.04, energy_contribution=0.0, vat_rate=0.21),
    )
    household = SimpleNamespace(
        spot_dict={},
        today_local=dt_util.now().date(),
        ytd_from=date(dt_util.now().year, 1, 1),
        current_snapshot=object(),
        raw_snapshot=object(),
        parsed_snapshot=None,
        quote_entry=entry,
        peak_kw=4.0,
        monthly_peaks={"2026-01-01": 3.3},
        current_meter="dynamic",
        dso_mode="bi_horaire",
        regime="none",
    )
    sweep = {
        "region": "wallonia",
        "rows": [RankedRow(label="OCTA+ Fixed Impact", annual=3376.46)],
        "labels": {"OCTA+ Fixed Impact": ("octaplus", "octaplus_fixed_impact", False)},
        "household": household,
    }
    months = [date(2026, m, 1) for m in range(1, 10)]
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _capture,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            return_value={(m.year, m.month) for m in months},
        ),
        # The January warm-up fetch the pass makes before asking about
        # coverage; its result is discarded, the cache it fills is stubbed.
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            "._snapshot_for_month",
            AsyncMock(return_value=raw),
        ),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(
            compare_engine,
            "_sweep_rows",
            return_value={
                ("wallonia", "octaplus", "octaplus_fixed_impact"): (raw, False)
            },
        ),
    ):
        rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))

    assert rows[0].ytd == 2386.52
    # Tarif Impact mode for a Tarif Impact card, on the meter its kind forces.
    assert seen["entry"].data["dso_tariff_mode"] == "impact"
    assert seen["meter_override"] == "dynamic"
    # Billed the household's own capacity peaks, as its own row is (#203).
    assert seen["monthly_peaks"] is household.monthly_peaks
    # On the day the household was read, whatever the clock says by now.
    assert seen["today"] == household.today_local
    # And the card as this entry resolves it, not as the supplier printed it.
    assert seen["snapshot"] == _resolve_snapshot(seen["entry"], raw)
    assert seen["snapshot"] != raw


async def test_a_household_billing_from_its_start_date_gets_a_year_to_date_too(
    hass: HomeAssistant,
) -> None:
    """The pass measured coverage over January to today while the engine walks
    the entry's own window, which starts at the contract start date when the
    option is ticked. The candidate was fetched January as the cheap reject,
    so its covered set carried a month the baseline could never have, the
    two could never be equal, and no candidate row ever printed a figure for
    exactly the households the option exists for.
    """
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.cohort import ytd_window_start
    from tests import make_snapshot

    today = date(2026, 9, 16)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "contract_start_date": "2026-04-15",
            "ytd_from_contract_start": True,
        },
    )
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    # A month cache the way the real one behaves: written by the walk and by
    # the pass's warm-up fetch, read back by the coverage check, per contract.
    cache: dict[str, set[date]] = {}

    async def _walk(
        hass_: Any, session: Any, ext: Any, snap: Any, e: Any, **kw: Any
    ) -> float:
        contract = kw.get("contract_override") or e.data["contract"]
        start = ytd_window_start(e, today)
        cache.setdefault(contract, set()).update(
            date(today.year, m, 1) for m in range(start.month, today.month + 1)
        )
        return 2426.56

    async def _warm(
        hass_: Any,
        session: Any,
        ext: Any,
        contract: str,
        region: str,
        month: date,
        *a: Any,
        **kw: Any,
    ) -> Any:
        cache.setdefault(contract, set()).add(month)
        return object()

    def _present(
        hass_: Any, supplier: str, contract: str, region: str, months: Any
    ) -> set[tuple[int, int]]:
        return {(m.year, m.month) for m in months if m in cache.get(contract, set())}

    household = SimpleNamespace(
        spot_dict={},
        today_local=today,
        ytd_from=ytd_window_start(entry, today),
        current_snapshot=object(),
        raw_snapshot=object(),
        parsed_snapshot=None,
        quote_entry=entry,
        peak_kw=4.0,
        monthly_peaks={},
        current_meter="mono",
        dso_mode="bi_horaire",
        regime="none",
    )
    sweep = {
        "region": "wallonia",
        "rows": [
            RankedRow(label="Eneco Zon & Wind Flex", annual=1272.75, is_own=True),
            RankedRow(label="Engie Easy Fixed", annual=3432.93),
        ],
        "labels": {"Engie Easy Fixed": ("engie", "engie_easy_fixed", False)},
        "household": household,
    }
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _walk,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            "._snapshot_for_month",
            _warm,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            _present,
        ),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(
            compare_engine,
            "_sweep_rows",
            return_value={
                ("wallonia", "engie", "engie_easy_fixed"): (make_snapshot(), False)
            },
        ),
    ):
        rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))

    assert household.ytd_from == date(2026, 4, 15)
    assert [r.ytd for r in rows] == [2426.56, 2426.56]
    # And nothing before the window was ever asked for.
    assert min(cache["engie_easy_fixed"]) == date(2026, 4, 1)


@pytest.mark.parametrize(
    ("old_sensor", "candidate_ytd"),
    [("sensor.cons", 1000.0), ("sensor.old_cons", None)],
)
async def test_a_household_that_switched_supplier_keeps_its_year_to_date(
    hass: HomeAssistant, old_sensor: str, candidate_ytd: float | None
) -> None:
    """After a recorded switch the own walk starts on the switch day, so the
    own contract's cards are fetched only from that month on, while each
    candidate is walked from 1 January. Held to the own contract's months
    alone, no candidate could ever match and the whole column went blank. The
    months before the switch are the earlier contract's, priced on its own
    cards, and a candidate is asked to replay every one of them.

    Unless the switch rewired the meter: a candidate replays the window on
    the entry's sensors, which then hold none of the earlier contract's days,
    and it billed them at its fees alone. Its column is left blank.
    """
    from custom_components.be_electricity_prices import (
        compare_engine,
        contract_periods,
    )
    from custom_components.be_electricity_prices.cohort import ytd_window_start
    from tests import make_snapshot

    today = date(2026, 9, 16)
    held = {
        **make_entry(supplier="engie", contract="engie_easy_fixed").data,
        "consumption_kwh": old_sensor,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
            "consumption_kwh": "sensor.cons",
            "contract_start_date": "2026-06-15",
            "previous_contracts": [{"until": "2026-06-15", "data": held}],
        },
    )
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    cache: dict[str, set[date]] = {}
    walked_from: dict[str, date | None] = {}

    async def _walk(
        hass_: Any, session: Any, ext: Any, snap: Any, e: Any, **kw: Any
    ) -> float:
        # As the real walk does: from the override when one is given.
        contract = kw.get("contract_override") or e.data["contract"]
        walked_from[contract] = kw.get("window_start_override")
        start = kw.get("window_start_override") or ytd_window_start(e, today)
        cache.setdefault(contract, set()).update(
            date(today.year, m, 1) for m in range(start.month, today.month + 1)
        )
        return 1000.0

    async def _warm(
        hass_: Any,
        session: Any,
        ext: Any,
        contract: str,
        region: str,
        month: date,
        *a: Any,
        **kw: Any,
    ) -> Any:
        cache.setdefault(contract, set()).add(month)
        return object()

    def _present(
        hass_: Any, supplier: str, contract: str, region: str, months: Any
    ) -> set[tuple[int, int]]:
        return {(m.year, m.month) for m in months if m in cache.get(contract, set())}

    async def _with_previous(*a: Any, **kw: Any) -> float | None:
        own = a[5]
        return None if own is None else own + 250.0

    household = SimpleNamespace(
        spot_dict={},
        today_local=today,
        ytd_from=ytd_window_start(entry, today),
        current_snapshot=object(),
        raw_snapshot=object(),
        parsed_snapshot=None,
        quote_entry=entry,
        peak_kw=4.0,
        monthly_peaks={},
        current_meter="mono",
        dso_mode="bi_horaire",
        regime="none",
    )
    sweep = {
        "region": "wallonia",
        "rows": [
            RankedRow(label="Eneco Zon & Wind Flex", annual=1272.75, is_own=True),
            RankedRow(label="Engie Easy Fixed", annual=3432.93),
        ],
        "labels": {"Engie Easy Fixed": ("engie", "engie_easy_fixed", False)},
        "household": household,
    }
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _walk,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            "._snapshot_for_month",
            _warm,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            _present,
        ),
        patch.object(contract_periods, "with_previous_contracts", _with_previous),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(
            compare_engine,
            "_sweep_rows",
            return_value={
                ("wallonia", "engie", "engie_easy_fixed"): (make_snapshot(), False)
            },
        ),
    ):
        rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))
        assert [r.ytd for r in rows] == [1250.0, candidate_ytd]
        if candidate_ytd is None:
            return
        # A candidate covers the own row's days, which after a switch the
        # entry's settings no longer give it.
        assert walked_from["engie_easy_fixed"] == household.ytd_from
        # A candidate missing a month before the switch is still refused.
        cache.clear()
        cache["engie_easy_fixed"] = {date(2026, m, 1) for m in range(1, 10) if m != 3}

        async def _gap(
            hass_: Any, session: Any, ext: Any, snap: Any, e: Any, **kw: Any
        ) -> float:
            if kw.get("contract_override"):
                return 1000.0
            return await _walk(hass_, session, ext, snap, e, **kw)

        with patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _gap,
        ):
            rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))
    assert [r.ytd for r in rows] == [1250.0, None]


@pytest.mark.parametrize(
    ("own", "candidate"),
    [
        # Eneco answers the running month by date, a Mega candidate never does.
        (("eneco", "power_flex"), ("mega", "mega_smart_flex")),
        # And the other way round.
        (("mega", "mega_smart_flex"), ("eneco", "power_flex")),
    ],
)
async def test_the_running_month_does_not_split_the_year_to_date_column(
    hass: HomeAssistant, own: tuple[str, str], candidate: tuple[str, str]
) -> None:
    """Coverage was compared over every month of the window, the running one
    included. The walk prices that month on the current card whatever the
    month cache holds, so it is like for like on both sides, but whether a
    supplier answers it by date is only how it addresses its cards: Mega never
    does, Eneco and Engie do. The column split on that alone, at the start of
    every month and for good between a Mega and an Eneco household. A closed
    month a candidate cannot replay still keeps its figure out.
    """
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.cohort import ytd_window_start
    from tests import make_snapshot

    today = date(2026, 10, 1)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": own[0],
            "contract": own[1],
            "region": "wallonia",
            "dso": "ores",
            "meter": "mono",
            "solar_regime": "none",
        },
    )
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    gaps: dict[str, set[date]] = {}

    def _months(contract: str) -> set[date]:
        """What the walk leaves in the month cache: every closed month bar
        the gaps, and the running month only where the supplier dates it,
        which of these two only Eneco does."""
        held = {date(2026, m, 1) for m in range(1, 10)} - gaps.get(contract, set())
        if contract == "power_flex":
            held.add(date(2026, 10, 1))
        return held

    async def _walk(
        hass_: Any, session: Any, ext: Any, snap: Any, e: Any, **kw: Any
    ) -> float:
        return 1000.0

    async def _warm(*a: Any, **kw: Any) -> Any:
        return object()

    def _present(
        hass_: Any, supplier: str, contract: str, region: str, months: Any
    ) -> set[tuple[int, int]]:
        return {(m.year, m.month) for m in months if m in _months(contract)}

    household = SimpleNamespace(
        spot_dict={},
        today_local=today,
        ytd_from=ytd_window_start(entry, today),
        current_snapshot=object(),
        raw_snapshot=object(),
        parsed_snapshot=None,
        quote_entry=entry,
        peak_kw=4.0,
        monthly_peaks={},
        current_meter="mono",
        dso_mode="bi_horaire",
        regime="none",
    )
    sweep = {
        "region": "wallonia",
        "rows": [
            RankedRow(label="Own", annual=1272.75, is_own=True),
            RankedRow(label="Candidate", annual=1300.0),
        ],
        "labels": {"Candidate": (*candidate, False)},
        "household": household,
    }
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _walk,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            "._snapshot_for_month",
            _warm,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            _present,
        ),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(
            compare_engine,
            "_sweep_rows",
            return_value={("wallonia", *candidate): (make_snapshot(), False)},
        ),
    ):
        rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))
        assert [r.ytd for r in rows] == [1000.0, 1000.0]
        # A closed month the candidate cannot replay still keeps it out.
        gaps[candidate[1]] = {date(2026, 9, 1)}
        rows = await engine.fill_ytd_column(sweep, _coord_with_spots({}))
    assert [r.ytd for r in rows] == [1000.0, None]


def _one_hour_a_day(first: date, last: date) -> dict[datetime, float]:
    """A spot cache holding one hour of every local day in [first, last]."""
    out: dict[datetime, float] = {}
    day = first
    while day <= last:
        out[dt_util.start_of_local_day(day) + timedelta(hours=12)] = 0.08
        day += timedelta(days=1)
    return out


@pytest.mark.parametrize(
    ("key", "covering", "opens", "handed"),
    [
        # An entry with a key keeps its cache current: handed as held, even
        # when ENTSO-E left a day out.
        ("k", False, date(2026, 1, 1), True),
        # A keyless entry holding what an earlier key left: stale, so the
        # candidates read it as no cache, the state a never-keyed entry is
        # priced in.
        (None, False, date(2026, 1, 1), False),
        # Keyless, but the cache still reaches yesterday: still good.
        (None, True, date(2026, 1, 1), True),
        # Covers a window opening on 20 May from that day only: a candidate
        # indexed on the month or the quarter reads from 1 April.
        (None, True, date(2026, 5, 20), False),
    ],
)
async def test_the_pass_hands_the_engine_the_spots_it_credits_feed_in_from(
    hass: HomeAssistant,
    freezer: Any,
    key: str | None,
    covering: bool,
    opens: date,
    handed: bool,
) -> None:
    """A spot-indexed feed-in is dropped whole, not approximated, without them.

    _ytd_spot_injection_credit returns 0.0 on an empty cache, so a row priced
    without spots is a solar household's bill with no solar in it. The
    one-to-one page has always passed them; this pass did not, which put the
    household's OWN row at odds with its current_year_cost sensor.

    The own row reads the household's own day-ahead, as its sensor does:
    the cache with a key, none without a source, whose cache can only be an
    earlier contract's. Only the candidates drop a keyless entry's stale one.
    """
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.providers._rates import ImpactRates
    from tests import make_snapshot

    # Mid-year, so a cache holding 1 January alone is short of the window: on
    # 1 or 2 January that window is a day or less and the same cache covers it.
    freezer.move_to("2026-06-15 12:00:00+02:00")
    today = dt_util.now().date()
    ytd_from = opens
    last = today - timedelta(days=1) if covering else ytd_from
    spots = _one_hour_a_day(ytd_from, last)
    handed_to: dict[str, Any] = {}

    async def _capture(*args: Any, **kw: Any) -> float:
        side = "candidate" if kw.get("contract_override") else "own"
        handed_to[side] = (kw["historical_spots"], kw["spot_quarters"])
        return 708.11

    data: dict[str, Any] = {
        "supplier": "luminus",
        "contract": "luminus_smartflex",
        "region": "wallonia",
        "dso": "ores",
        "meter": "dynamic",
        "dso_tariff_mode": "bi_horaire",
        "solar_regime": "none",
    }
    if key is not None:
        data["api_key"] = key
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    raw = make_snapshot(
        supplier="octaplus",
        contract="octaplus_fixed_impact",
        energy=ImpactRates(pic=0.30, medium=0.20, eco=0.10),
    )
    sweep = {
        "region": "wallonia",
        "rows": [
            RankedRow(label="Luminus SmartFlex", annual=1272.75, is_own=True),
            RankedRow(label="OCTA+ Fixed Impact", annual=1102.75),
        ],
        "labels": {"OCTA+ Fixed Impact": ("octaplus", "octaplus_fixed_impact", False)},
        "household": SimpleNamespace(
            spot_dict={},
            today_local=today,
            ytd_from=ytd_from,
            current_snapshot=object(),
            raw_snapshot=object(),
            parsed_snapshot=None,
            quote_entry=entry,
            peak_kw=4.0,
            monthly_peaks={},
            current_meter="dynamic",
            dso_mode="bi_horaire",
            regime="none",
        ),
    }
    months = [date(today.year, m, 1) for m in range(1, today.month + 1)]
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            _capture,
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            ".archived_months_present",
            return_value={(m.year, m.month) for m in months},
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months"
            "._snapshot_for_month",
            AsyncMock(return_value=raw),
        ),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(
            compare_engine,
            "_sweep_rows",
            return_value={
                ("wallonia", "octaplus", "octaplus_fixed_impact"): (raw, False)
            },
        ),
    ):
        await engine.fill_ytd_column(sweep, _coord_with_spots(spots))

    assert handed_to["own"] == ((spots, {}) if key else ({}, {}))
    assert handed_to["candidate"] == ((spots, {}) if handed else ({}, {}))


@pytest.mark.parametrize("held", [True, False], ids=["year held", "a day short"])
async def test_a_spot_priced_row_takes_a_figure_once_the_window_s_spots_are_held(
    hass: HomeAssistant, freezer: Any, held: bool
) -> None:
    """A dynamic household's alternatives are all spot-priced, and the pass
    skipped every one: the box filled its own row alone. The one-off quote
    replays the same pair on the day-ahead the entry holds."""
    from custom_components.be_electricity_prices import compare_engine
    from tests import make_snapshot

    freezer.move_to("2026-03-20T12:00:00+01:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"supplier": "eneco", "contract": "power_dynamic", "api_key": "k"},
    )
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})
    first = date(2026, 1, 1)
    sweep = {
        "region": "flanders",
        "rows": [RankedRow(label="Luminus Dynamic", annual=1300.0)],
        "labels": {"Luminus Dynamic": ("luminus", "luminus_dynamic", False)},
        "household": SimpleNamespace(
            today_local=date(2026, 3, 20),
            ytd_from=first,
            raw_snapshot=None,
            quote_entry=entry,
            peak_kw=0.0,
            monthly_peaks={},
        ),
    }
    card = make_snapshot()
    spots = _one_hour_a_day(first, date(2026, 3, 19 if held else 18))
    base = "custom_components.be_electricity_prices."
    with (
        patch(
            base + "ytd_cost._compute_current_year_cost", AsyncMock(return_value=9.5)
        ),
        patch(base + "snapshot_months._snapshot_for_month", AsyncMock()),
        patch(
            base + "snapshot_months.archived_months_present",
            return_value={(2026, 1), (2026, 2)},
        ),
        patch.object(engine, "_sweep_card", AsyncMock(return_value=(card, False, ""))),
        patch.object(
            engine,
            "_target_side",
            AsyncMock(return_value=("dynamic", "bi_horaire", entry, card)),
        ),
    ):
        (row,) = await engine.fill_ytd_column(sweep, _coord_with_spots(spots))
    assert row.ytd == (9.5 if held else None)


async def test_a_row_needing_spots_that_are_absent_prints_no_figure(
    hass: HomeAssistant,
) -> None:
    """Better no figure than a solar bill with the solar silently missing.

    The contract-kind test above describes the ENERGY leg only, so a static
    card whose injection alone is spot-indexed walks straight past it.
    """
    from custom_components.be_electricity_prices import compare_inputs
    from custom_components.be_electricity_prices.providers._rates import InjectionRates

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"supplier": "cociter", "contract": "x", "solar_regime": "injection"},
    )
    entry.add_to_hass(hass)
    snap = SimpleNamespace(
        injection=InjectionRates(current=None, factor=1.0, base=0.0),
        energy=SimpleNamespace(),
    )
    # Needs spots and has none: no figure.
    assert compare_inputs._needs_missing_spots(snap, entry, {}) is True  # type: ignore[arg-type]
    # The same card once the cache holds something.
    spots = {datetime(2026, 1, 1, tzinfo=dt_util.UTC): 0.08}
    assert compare_inputs._needs_missing_spots(snap, entry, spots) is False  # type: ignore[arg-type]
    # A printed monthly indicative needs no spot at all.
    monthly = SimpleNamespace(
        injection=InjectionRates(current=0.05, factor=1.0, base=0.0),
        energy=SimpleNamespace(),
    )
    assert compare_inputs._needs_missing_spots(monthly, entry, {}) is False  # type: ignore[arg-type]


async def test_the_pass_reads_the_meter_once_for_every_candidate(
    hass: HomeAssistant,
) -> None:
    """The household's kWh does not depend on the supplier being priced.

    _compute_current_year_cost re-reads the recorder on every call and nothing
    memoised it, so pricing N candidates against one household made N+1
    identical full-window queries in a job that runs nightly and unattended.
    """
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.energy_meters import (
        _sum_hourly_kwh,
        memoise_meter_reads,
    )

    reads: list[tuple[Any, ...]] = []

    async def _counting_recorder(
        _hass: Any, entity_id: str, start: Any, end: Any
    ) -> dict[Any, float]:
        reads.append((entity_id, start, end))
        return {}

    target = (
        "custom_components.be_electricity_prices.energy_meters._recorder_hourly_kwh"
    )
    ids = ["sensor.cons"]
    start, end = date(2026, 1, 1), date(2026, 9, 3)

    # Without the memo, every caller hits the recorder.
    with patch(target, _counting_recorder):
        for _ in range(5):
            await _sum_hourly_kwh(hass, ids, start, end)
    assert len(reads) == 5

    # Inside one, the first read answers the rest.
    reads.clear()
    with patch(target, _counting_recorder), memoise_meter_reads({}):
        for _ in range(5):
            await _sum_hourly_kwh(hass, ids, start, end)
    assert len(reads) == 1, f"expected one recorder read, got {len(reads)}"

    # A different window is a different question and is still read.
    reads.clear()
    with patch(target, _counting_recorder), memoise_meter_reads({}):
        await _sum_hourly_kwh(hass, ids, start, end)
        await _sum_hourly_kwh(hass, ids, date(2026, 7, 1), end)
    assert len(reads) == 2

    # And the pass turns the memo on rather than leaving it to a caller.
    assert "memoise_meter_reads" in inspect.getsource(
        compare_engine._SweepEngine.fill_ytd_column
    )


async def test_the_pass_reads_the_live_day_once_for_every_candidate(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Today's kWh comes from a walk of every state the meter recorded since
    midnight, which on a meter storing a row per Wh is tens of thousands of
    rows by evening. The year-to-date pass asked it again for each hourly
    billed candidate, so a late run read the same day a hundred times.

    Inside one memo the day is read once per meter; a new memo, which the next
    run opens, reads it afresh, so no tick is served a stale live figure.
    """
    from unittest.mock import MagicMock

    from homeassistant.core import State

    from custom_components.be_electricity_prices.energy_meters import (
        _live_today_kwh,
        memoise_meter_reads,
    )

    freezer.move_to("2026-07-16 18:00:00+02:00")
    attrs = {
        "unit_of_measurement": "kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
    }
    hass.states.async_set("sensor.a", "150.0", attrs)
    hass.states.async_set("sensor.b", "40.0", attrs)
    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(
        return_value={
            "sensor.a": [State("sensor.a", "100.0")],
            "sensor.b": [State("sensor.b", "30.0")],
        }
    )
    today = date(2026, 7, 16)
    target = "homeassistant.components.recorder.get_instance"

    with patch(target, return_value=instance):
        for _ in range(5):
            assert await _live_today_kwh(hass, "sensor.a", today) == 50.0
    assert instance.async_add_executor_job.await_count == 5

    instance.async_add_executor_job.reset_mock()
    with patch(target, return_value=instance), memoise_meter_reads({}):
        for _ in range(5):
            assert await _live_today_kwh(hass, "sensor.a", today) == 50.0
        # Another meter is another question.
        assert await _live_today_kwh(hass, "sensor.b", today) == 10.0
    assert instance.async_add_executor_job.await_count == 2

    # The next run opens its own memo and reads the meter again.
    hass.states.async_set("sensor.a", "160.0", attrs)
    instance.async_add_executor_job.reset_mock()
    with patch(target, return_value=instance), memoise_meter_reads({}):
        assert await _live_today_kwh(hass, "sensor.a", today) == 60.0
    assert instance.async_add_executor_job.await_count == 1


async def test_the_memo_key_separates_households_that_must_not_share(
    hass: HomeAssistant,
) -> None:
    """A memo is only safe while its key names everything the answer depends on.

    The daily reader's answer turns on the meter type, the region and the six
    sensor ids, all read off entry.data, plus the window. Keyed short of any
    of those, a sweep would hand one household's kWh to another's pricing,
    which is the one way this optimisation could reach a bill.
    """
    from custom_components.be_electricity_prices.energy_meters import (
        memoise_meter_reads,
    )
    from custom_components.be_electricity_prices.meter_daily import _resolve_daily_kwh

    calls: list[str] = []

    async def _counting(
        _hass: Any, entity_id: str, start: date, _end: date
    ) -> dict[date, float]:
        calls.append(entity_id)
        return {start: 1.0}

    def _entry(**over: Any) -> MockConfigEntry:
        return MockConfigEntry(
            domain=DOMAIN,
            data={
                "meter": "mono",
                "region": "wallonia",
                "consumption_kwh": "sensor.a",
                **over,
            },
        )

    today = date(2026, 9, 3)
    target = "custom_components.be_electricity_prices.energy_meters._recorder_daily_kwh"
    with patch(target, _counting), memoise_meter_reads({}):
        await _resolve_daily_kwh(hass, _entry(), today)
        assert len(calls) == 1
        # The same question again is the memo's whole purpose.
        await _resolve_daily_kwh(hass, _entry(), today)
        assert len(calls) == 1
        # Every dimension the answer turns on is a different question, and
        # the meter is one of them whether it comes from the entry or from
        # the override a comparison quotes a target contract on.
        cases: tuple[tuple[dict[str, Any], date | None, MeterType | None], ...] = (
            ({"consumption_kwh": "sensor.b"}, None, None),
            ({"meter": "bi"}, None, None),
            ({"region": "flanders"}, None, None),
            ({}, date(2026, 7, 1), None),
            ({}, None, "exclusive_night"),
        )
        for over, start, meter in cases:
            before = len(calls)
            await _resolve_daily_kwh(hass, _entry(**over), today, start, meter=meter)
            assert len(calls) > before, (
                f"{over or start or meter} must not hit the memo"
            )

        # ...and the key is on the EFFECTIVE meter, so an override that lands
        # where another entry's own meter already did shares its answer. That
        # is the point of keying on the meter rather than on where it came
        # from: the band split, and so the recorder work, is identical.
        before = len(calls)
        await _resolve_daily_kwh(hass, _entry(), today, meter="bi")
        assert len(calls) == before


def test_sensor_reads_unknown_before_the_first_sweep() -> None:
    entry = make_entry(daily_compare=True)
    sensor = PotentialSavingSensor(_coord(entry, None))  # type: ignore[arg-type]
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {}


def test_sensor_survives_a_failed_price_fetch() -> None:
    """The ranking comes from the nightly sweep, not the hourly price fetch,
    so an hour where the supplier was unreachable must not hide last night's
    answer behind "unavailable"."""
    entry = make_entry(daily_compare=True)
    coord = _coord(entry, _result())
    coord.last_update_success = False
    sensor = PotentialSavingSensor(coord)  # type: ignore[arg-type]
    assert sensor.available is True
    assert sensor.native_value == 170.0


def test_metadata_matches_conventions() -> None:
    entry = make_entry(daily_compare=True)
    sensor = PotentialSavingSensor(_coord(entry))  # type: ignore[arg-type]
    assert sensor.device_class == SensorDeviceClass.MONETARY
    assert sensor.translation_key == "potential_saving"
    assert sensor.unique_id == f"{entry.entry_id}_potential_saving"
    assert sensor.device_info is not None
    assert (DOMAIN, entry.entry_id) in device_info_field(
        sensor.device_info, "identifiers"
    )
    # No state_class: a standing comparison is not metered, and a monthly
    # mean of it would be meaningless in long-term statistics.
    assert sensor.state_class is None


async def test_sensor_appears_only_when_the_option_is_on() -> None:
    on = make_entry(daily_compare=True)
    on.runtime_data = _coord(on)
    added: list[Any] = []
    await async_setup_entry(
        None,  # type: ignore[arg-type]
        on,
        lambda entities: added.extend(entities),  # type: ignore[arg-type]
    )
    assert sum(isinstance(e, PotentialSavingSensor) for e in added) == 1

    # Default off: an entry that never opted in gets no sensor, and no daily
    # fetching either.
    off = make_entry()
    off.runtime_data = _coord(off)
    added_off: list[Any] = []
    await async_setup_entry(
        None,  # type: ignore[arg-type]
        off,
        lambda entities: added_off.extend(entities),  # type: ignore[arg-type]
    )
    assert not any(isinstance(e, PotentialSavingSensor) for e in added_off)


async def test_dialog_shows_the_stored_ranking_without_sweeping(
    hass: Any,
) -> None:
    """The point of the daily option: opening the page answers immediately
    instead of moving the two-minute wait somewhere else. It must land on the
    result step directly, never on a progress step."""
    from homeassistant import data_entry_flow

    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord.daily_compare = _result()
    entry.runtime_data = coord

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare_all"}
    )
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "compare_all_result"
    ranking = result["description_placeholders"]["ranking"]
    # The stored rows, and the table dates itself so a reader can tell a
    # night-old answer from one priced just now.
    assert "Mega Online Fixed" in ranking
    assert "Ranked " in ranking
    # A stored ranking priced the whole cell, so nothing is reported pending.
    assert "not priced yet" not in ranking
    # The page names no region or group: those are English slugs
    # ("wallonia", "static") that read as prose in every translation.
    assert set(result["description_placeholders"]) == {"ranking"}


async def test_refresh_box_reprices_instead_of_serving_the_stored_rows(
    hass: Any,
) -> None:
    """Ticking refresh must actually sweep, not re-render what was stored."""
    from dataclasses import replace
    from unittest.mock import AsyncMock, patch

    from homeassistant import data_entry_flow

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord.daily_compare = _result()
    entry.runtime_data = coord

    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    with patch.dict(EXTRACTORS, patched):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        assert result["step_id"] == "compare_all_result"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"refresh": True}
        )
        # It really swept: a progress step is the proof, since the stored
        # path never reaches one.
        saw_progress = result["type"] is data_entry_flow.FlowResultType.SHOW_PROGRESS
        result = await _past_progress(hass, result)
        assert saw_progress
        assert result["step_id"] == "compare_all_result"
        # Freshly priced rows, so the stored run's timestamp is gone.
        assert "Ranked " not in result["description_placeholders"]["ranking"]


async def test_year_to_date_works_on_a_stored_ranking(hass: Any) -> None:
    """The year-to-date box is offered on a stored ranking, so it has to work
    there. The progress step used to be the only place the household was
    resolved, and a stored ranking skips it: ticking the box raised
    KeyError('household') on the one page whose whole job is to be slow but
    correct."""
    from homeassistant import data_entry_flow

    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord.daily_compare = _result()
    entry.runtime_data = coord

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare_all"}
    )
    assert result["step_id"] == "compare_all_result"
    # The box is on offer, so it must not blow up when ticked.
    assert "with_ytd" in result["data_schema"].schema

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"with_ytd": True}
    )
    # Behind a progress step, not in one silent request a proxy gives up on.
    assert result["type"] is data_entry_flow.FlowResultType.SHOW_PROGRESS
    result = await _past_progress(hass, result)
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "compare_all_result"
    # Having run, the pass does not offer itself again.
    assert "with_ytd" not in result["data_schema"].schema


async def test_a_stored_ranking_with_a_year_to_date_does_not_offer_it_again(
    hass: Any,
) -> None:
    """The scheduled run fills the year-to-date column before it stores the
    ranking, so a page serving those rows already shows the column. Offering
    the box anyway re-ran a pass whose answer was on screen."""
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord.daily_compare = _result(
        rows=(
            RankedRow("Mega Online Fixed", 1102.75, ytd=812.40),
            RankedRow("Eneco Zon & Wind Flex", 1272.75, is_own=True, ytd=930.10),
        ),
        ran_at=dt_util.utcnow(),
    )
    entry.runtime_data = coord

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare_all"}
    )
    assert result["step_id"] == "compare_all_result"
    assert "with_ytd" not in result["data_schema"].schema
    # Refresh is still there: the stored answer can always be priced again.
    assert "refresh" in result["data_schema"].schema


async def test_last_year_s_year_to_date_is_not_shown_as_this_year_s(
    hass: Any, freezer: Any
) -> None:
    """The night's ranking of 31 December, read on 1 January before the next
    one: its year-to-date figures are the old year's, printed as "this year so
    far" on the page and in the sensor. They go, and the pass is offered."""
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord.daily_compare = replace(
        _result(
            rows=(RankedRow("Eneco Zon & Wind Flex", 1272.75, is_own=True, ytd=9.1),)
        ),
        ran_at=datetime(2026, 12, 31, 22, 50, tzinfo=dt_util.UTC),
    )
    entry.runtime_data = coord
    sensor = PotentialSavingSensor(coord)
    for moment, shown in (
        ("2026-12-31T22:55:00", True),
        ("2026-12-31T23:05:00", False),
    ):
        freezer.move_to(moment + "+00:00")
        (row,) = sensor.extra_state_attributes["ranking"]
        assert ("ytd_eur" in row) is shown
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        assert ("YTD" in result["description_placeholders"]["ranking"]) is shown
        assert ("with_ytd" in result["data_schema"].schema) is not shown


async def test_a_ranking_run_over_new_year_shows_no_year_so_far(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A night's run that starts before midnight on 31 December walks the year
    then ending, whatever the hour it is done at: stamped with that hour, the
    year's figures were shown as the new one's so far."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    freezer.move_to("2026-12-31 23:57:00+01:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord

    async def slow(_self: Any, _sweep: Any, *candidate: Any) -> RankedRow:
        freezer.tick(timedelta(minutes=5))
        return RankedRow(str(candidate), 900.0, ytd=None)

    with (
        patch.object(_SweepEngine, "_sweep_one", slow),
        patch(
            "custom_components.be_electricity_prices.ytd_cost"
            "._compute_current_year_cost",
            AsyncMock(return_value=987.65),
        ),
    ):
        result = await _SweepEngine(hass, entry, {}).run_full_sweep(coord)
    assert isinstance(result, DailyCompare)
    assert dt_util.now().year == 2027
    assert [row.ytd for row in result.rows if row.is_own] == [987.65]
    assert [row.ytd for row in result.current_rows if row.is_own] == [None]


async def test_a_ranking_hands_the_event_loop_a_turn_per_row(
    hass: HomeAssistant,
) -> None:
    """With the cards cached nothing in either pass waited, and Home Assistant
    stood still for the whole of it: 1,7 to 3,6 s on a build machine, every
    night, for a year walked by each of 50 contracts."""
    import asyncio

    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    turns = 0
    seen: list[int] = []

    async def ticking() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    async def priced(_self: Any, _sweep: Any, *candidate: Any) -> RankedRow:
        seen.append(turns)
        return RankedRow(str(candidate), None)

    task = hass.async_create_task(ticking())
    engine = _SweepEngine(hass, entry, {})
    with patch.object(_SweepEngine, "_sweep_one", priced):
        result = await engine.run_full_sweep(coord)
        assert not isinstance(result, str)
        assert len(set(seen)) == len(seen) == result.total
        sweep = engine.build_sweep()
        assert isinstance(sweep, dict)
        sweep["rows"] = list(result.rows)
        sweep["household"] = await engine._resolve_household(
            coord, candidates=sweep["candidates"]
        )
        before = turns
        await engine.fill_ytd_column(sweep, coord)
        assert turns - before >= len(result.rows)
    task.cancel()


async def test_the_year_to_date_pass_reads_again_a_card_dropped_since(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The cards a ranking read are dropped by any other sweep of the entry,
    by a reload and by a restart. A page ticking the box after one lost every
    figure but its own row's, and nothing said why."""
    from custom_components.be_electricity_prices.compare_engine import (
        _sweep_rows,
        _SweepEngine,
        evict_sweep_rows,
    )
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    freezer.move_to("2026-01-15T12:00:00+01:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    engine = _SweepEngine(hass, entry, {})
    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    with patch.dict(EXTRACTORS, patched):
        result = await engine.run_full_sweep(coord)
        assert not isinstance(result, str)
        region = entry.data["region"]
        ranked = set(_sweep_rows(hass, entry.entry_id, region))
        assert ranked
        evict_sweep_rows(hass, entry.entry_id)
        sweep = engine.build_sweep()
        assert isinstance(sweep, dict)
        sweep["rows"] = list(result.rows)
        sweep["household"] = await engine._resolve_household(
            coord, candidates=sweep["candidates"]
        )
        await engine.fill_ytd_column(sweep, coord)
    assert set(_sweep_rows(hass, entry.entry_id, region)) == ranked


async def test_the_ranking_says_what_volume_it_is_priced_on(
    hass: HomeAssistant,
) -> None:
    """A home with no meter wired is ranked on the default 3.500 kWh, with fees
    alone as its year to date, and the page called both its measured volumes.
    The night's ranking keeps the line, across a restart too."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.coordinator_persist import (
        _daily_compare_from_dict,
        _daily_compare_to_dict,
    )
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    priced = AsyncMock(return_value=RankedRow("Mega Online Fixed", 900.0))

    async def page() -> str:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        result = await _past_progress(hass, result)
        return str(result["description_placeholders"]["ranking"])

    with patch.object(_SweepEngine, "_sweep_one", priced):
        live = await page()
        night = await _SweepEngine(hass, entry, {}).run_full_sweep(coord)
    first = live.splitlines()[0]
    assert first.startswith("Priced on a year of 3500 kWh consumed (default 3500 kWh")
    assert first.endswith("so a YTD figure holds fees alone.")
    assert isinstance(night, DailyCompare)
    assert night.basis == first
    restored = _daily_compare_from_dict(_daily_compare_to_dict(night))
    coord.daily_compare = restored
    assert (await page()).splitlines()[0] == first
    assert PotentialSavingSensor(coord).extra_state_attributes["volume_basis"] == first
    # One stored before the line existed has none, rather than today's volume.
    coord.daily_compare = replace(night, basis="")
    assert "Priced on" not in await page()


async def test_a_ranking_waits_one_night_for_the_signing_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A night the archive did not answer put the own row on the month's card
    until the next one, and the saving with it. Last night's ranking stands
    for it. An older one does not, or an archive out of reach for good would
    freeze the ranking: that night's goes out and says what its own row is."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    freezer.move_to("2026-12-23T03:17:00+01:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    unread = AsyncMock(return_value=date(2025, 6, 1))
    engine = _SweepEngine(hass, entry, {})
    said = (
        "The card of 06/2025, on which your contract was signed, could not be read"
        " just now, so your own contract is priced without it"
    )
    with (
        patch.object(
            _SweepEngine, "_sweep_one", AsyncMock(return_value=RankedRow("Mega", 900.0))
        ),
        patch(
            "custom_components.be_electricity_prices.compare_household"
            ".signing_card_not_read",
            unread,
        ),
    ):
        for held, published in (
            (None, True),
            (timedelta(days=1), False),
            (timedelta(days=2), True),
        ):
            coord.daily_compare = (
                None if held is None else _result(ran_at=dt_util.utcnow() - held)
            )
            result = await engine.run_full_sweep(coord)
            assert isinstance(result, DailyCompare) is published, held
            if isinstance(result, DailyCompare):
                assert said in result.basis
        # Read again, last night's is no reason to wait.
        unread.return_value = None
        coord.daily_compare = _result(ran_at=dt_util.utcnow() - timedelta(days=1))
        result = await engine.run_full_sweep(coord)
    assert isinstance(result, DailyCompare)
    assert "signed" not in result.basis


async def test_a_sweep_out_of_time_goes_on_from_its_own_page(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The page told the reader to reopen it for the rows left, which on an
    entry with a stored ranking serves that one again. The box goes on, with
    a budget of its own: on the spent one it priced a single row."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.const import COMPARE_SWEEP_BUDGET_S
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    asked: list[str] = []

    async def slow_once(_self: Any, _sweep: Any, *candidate: Any) -> RankedRow:
        if not asked:
            freezer.tick(COMPARE_SWEEP_BUDGET_S)
        asked.append(str(candidate))
        return RankedRow(str(candidate), 900.0)

    with patch.object(_SweepEngine, "_sweep_one", slow_once):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        result = await _past_progress(hass, result)
        assert "more not priced yet" in result["description_placeholders"]["ranking"]
        assert "refresh" in result["data_schema"].schema
        first = len(asked)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"refresh": True}
        )
        result = await _past_progress(hass, result)
    assert "not priced yet" not in result["description_placeholders"]["ranking"]
    assert "refresh" not in result["data_schema"].schema
    assert first == 1 and len(set(asked)) == len(asked) - first > first


async def test_refresh_after_the_year_to_date_pass_keeps_the_own_row(
    hass: Any,
) -> None:
    """Refresh on a stored ranking, after the year-to-date box was ticked,
    ranked the alternatives with no baseline: the progress step appends the
    household's own row only when it resolves the household itself, and the
    year-to-date pass had already resolved it. Refresh has to drop the
    household with the rows, and offer the year-to-date pass again on the
    rows it just priced."""
    from dataclasses import replace
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    coord.daily_compare = _result()
    entry.runtime_data = coord
    patched = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    with patch.dict(EXTRACTORS, patched):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        assert result["step_id"] == "compare_all_result"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"with_ytd": True}
        )
        result = await _past_progress(hass, result)
        assert result["step_id"] == "compare_all_result"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"refresh": True}
        )
        result = await _past_progress(hass, result)
        assert result["step_id"] == "compare_all_result"

    ranking = result["description_placeholders"]["ranking"]
    assert "YOUR CONTRACT" in ranking
    assert "with_ytd" in result["data_schema"].schema


async def test_the_sweep_persists_its_ranking_at_once(
    hass: HomeAssistant,
) -> None:
    """The sweep runs once a day and takes minutes. Left for the next hourly
    tick to write, a restart inside that window threw away a ranking that had
    just been built."""
    from custom_components.be_electricity_prices.compare_sweep_flow import (
        async_run_daily_compare,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    saved: list[str] = []

    class _Coord:
        daily_compare: Any = None

        def async_update_listeners(self) -> None:
            saved.append("published")

        async def _save_persistent(self) -> None:
            saved.append("persisted")

    coord = _Coord()
    ranking = _result(
        rows=(RankedRow(label="Mine", annual=1400.0, is_own=True),), own=1400.0
    )
    with patch(
        "custom_components.be_electricity_prices.compare_sweep_flow._SweepEngine"
    ) as engine:
        engine.return_value.run_full_sweep = AsyncMock(return_value=ranking)
        await async_run_daily_compare(hass, entry, coord)

    assert coord.daily_compare is ranking
    assert saved == ["published", "persisted"]


async def test_the_scheduled_sweep_fills_the_year_to_date_column(
    hass: HomeAssistant,
) -> None:
    """The column was reachable only by clicking through the options page.

    The scheduled run is the right place for a pass that replays a year per
    candidate: it is the one with all night and nobody watching a progress
    bar, which is the same argument run_full_sweep's own docstring makes for
    doing the expensive thing there.
    """
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    engine = _SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    priced = RankedRow(label="Mega Online Fixed", annual=1102.75)

    async def _fake_fill(_self: Any, sweep: Any, coord: Any) -> list[RankedRow]:
        # The pass sees the rows the sweep just priced, and enriches them,
        # and it is handed the coordinator whose spot cache it credits from.
        assert coord is not None
        assert [r.label for r in sweep["rows"]] == ["Mega Online Fixed"]
        return [
            RankedRow(label=r.label, annual=r.annual, ytd=612.40) for r in sweep["rows"]
        ]

    with (
        patch.object(
            _SweepEngine,
            "build_sweep",
            return_value={"candidates": [("mega", "x", False)], "rows": []},
        ),
        patch.object(_SweepEngine, "_resolve_household", AsyncMock(return_value=_HOME)),
        patch.object(_SweepEngine, "_sweep_own_row", AsyncMock(return_value=None)),
        patch.object(_SweepEngine, "_sweep_one", AsyncMock(return_value=priced)),
        patch.object(_SweepEngine, "fill_ytd_column", _fake_fill),
    ):
        result = await engine.run_full_sweep(_coord(entry))
    assert not isinstance(result, str)
    assert [r.ytd for r in result.rows] == [612.40]


async def test_the_scheduled_sweep_records_the_settings_it_ran_on(
    hass: HomeAssistant,
) -> None:
    """The restart gate compares this with the entry's settings, so the sweep
    has to state them, read before it prices anything."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.coordinator_persist import (
        settings_digest,
    )

    entry = make_entry()
    entry.add_to_hass(hass)
    engine = _SweepEngine(hass, entry, {})
    with (
        patch.object(
            _SweepEngine,
            "build_sweep",
            return_value={"candidates": [], "rows": []},
        ),
        patch.object(_SweepEngine, "_resolve_household", AsyncMock(return_value=_HOME)),
        patch.object(_SweepEngine, "_sweep_own_row", AsyncMock(return_value=None)),
        patch.object(_SweepEngine, "fill_ytd_column", AsyncMock(return_value=[])),
    ):
        result = await engine.run_full_sweep(_coord(entry))
    assert not isinstance(result, str)
    assert result.inputs == settings_digest(entry)


async def test_a_failed_year_to_date_pass_keeps_the_annual_ranking(
    hass: HomeAssistant,
) -> None:
    """The column is an extra, not the ranking. A pass that raises must leave
    the annual figures standing rather than cost the whole night's sweep,
    which async_run_daily_compare would otherwise discard wholesale."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    engine = _SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    priced = RankedRow(label="Mega Online Fixed", annual=1102.75)

    async def _boom(_self: Any, sweep: Any) -> list[RankedRow]:
        raise RuntimeError("archive went away mid-pass")

    with (
        patch.object(
            _SweepEngine,
            "build_sweep",
            return_value={"candidates": [("mega", "x", False)], "rows": []},
        ),
        patch.object(_SweepEngine, "_resolve_household", AsyncMock(return_value=_HOME)),
        patch.object(_SweepEngine, "_sweep_own_row", AsyncMock(return_value=None)),
        patch.object(_SweepEngine, "_sweep_one", AsyncMock(return_value=priced)),
        patch.object(_SweepEngine, "fill_ytd_column", _boom),
    ):
        result = await engine.run_full_sweep(_coord(entry))
    assert not isinstance(result, str)
    assert [r.annual for r in result.rows] == [1102.75]
    assert [r.ytd for r in result.rows] == [None]


@pytest.mark.parametrize("busy", ["household", "row"])
async def test_a_busy_recorder_keeps_yesterday_s_ranking(
    hass: HomeAssistant, busy: str
) -> None:
    """A busy recorder answers each read with nothing, which priced the
    household's year on the 3.500 kWh default: a 1.500 kWh household read
    1250,61 EUR for its own contract where it pays 678,69, and every gap and
    the potential saving moved with it. The ranking is kept until the next
    night and across restarts, so a run that could not read the meters, for
    the household or for a row, publishes nothing and yesterday's stands."""
    from custom_components.be_electricity_prices import energy_meters
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.compare_sweep_flow import (
        async_run_daily_compare,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"consumption_kwh": "sensor.cons"})
    entry.add_to_hass(hass)
    yesterday = _result(
        rows=(RankedRow(label="Mine", annual=678.69, is_own=True),), own=678.69
    )
    coord = SimpleNamespace(
        daily_compare=yesterday,
        async_update_listeners=lambda: None,
        _save_persistent=AsyncMock(),
    )

    async def household(*_a: Any, **_k: Any) -> Any:
        if busy == "household":
            energy_meters._note_failed_read("sensor.cons")
        return _HOME

    async def row(*_a: Any, **_k: Any) -> RankedRow:
        if busy == "row":
            energy_meters._note_failed_read("sensor.cons")
        return RankedRow(label="Mega Online Fixed", annual=1148.86)

    with (
        patch.object(
            _SweepEngine,
            "build_sweep",
            return_value={"candidates": [("mega", "x", False)], "rows": []},
        ),
        patch.object(_SweepEngine, "_resolve_household", household),
        patch.object(
            _SweepEngine,
            "_sweep_own_row",
            AsyncMock(
                return_value=RankedRow(label="Mine", annual=1250.61, is_own=True)
            ),
        ),
        patch.object(_SweepEngine, "_sweep_one", row),
        patch.object(_SweepEngine, "fill_ytd_column", AsyncMock(return_value=[])),
    ):
        reason = await _SweepEngine(hass, entry, {}).run_full_sweep(coord)
        await async_run_daily_compare(hass, entry, coord)
    # Named by its setting, since the scheduled run logs the reason.
    assert reason == "the recorder did not answer for consumption_kwh"
    assert coord.daily_compare is yesterday
    coord._save_persistent.assert_not_awaited()


async def test_a_busy_recorder_leaves_the_year_to_date_column_out(
    hass: HomeAssistant,
) -> None:
    """The year-to-date pass reads a year of meter per row. A read the
    recorder did not answer, in the own row's walk or a candidate's, priced
    that row's year on part of it: the candidates fell to their fees, 180 to
    250 EUR against 500 to 575, beside an own row that kept its figure. The
    annual figures still stand; the column goes out empty, as when the pass
    fails outright."""
    from custom_components.be_electricity_prices import energy_meters
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    priced = RankedRow(label="Mega Online Fixed", annual=1102.75)

    async def busy_pass(_self: Any, sweep: Any, _coord: Any) -> list[RankedRow]:
        energy_meters._note_failed_read("sensor.cons")
        return [
            RankedRow(label=r.label, annual=r.annual, ytd=210.09) for r in sweep["rows"]
        ]

    with (
        patch.object(
            _SweepEngine,
            "build_sweep",
            return_value={"candidates": [("mega", "x", False)], "rows": []},
        ),
        patch.object(_SweepEngine, "_resolve_household", AsyncMock(return_value=_HOME)),
        patch.object(_SweepEngine, "_sweep_own_row", AsyncMock(return_value=None)),
        patch.object(_SweepEngine, "_sweep_one", AsyncMock(return_value=priced)),
        patch.object(_SweepEngine, "fill_ytd_column", busy_pass),
    ):
        result = await _SweepEngine(hass, entry, {}).run_full_sweep(_coord(entry))
    assert not isinstance(result, str)
    assert [r.annual for r in result.rows] == [1102.75]
    assert [r.ytd for r in result.rows] == [None]


async def test_a_failed_save_does_not_undo_the_published_ranking(
    hass: HomeAssistant,
) -> None:
    """The ranking is live in this session either way and the next tick writes
    it again, so a Store that will not write must not cost the run its
    result."""
    from custom_components.be_electricity_prices.compare_sweep_flow import (
        async_run_daily_compare,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    class _Coord:
        daily_compare: Any = None

        def async_update_listeners(self) -> None:
            return None

        async def _save_persistent(self) -> None:
            raise OSError("disk full")

    coord = _Coord()
    ranking = _result(
        rows=(RankedRow(label="Mine", annual=1400.0, is_own=True),), own=1400.0
    )
    with patch(
        "custom_components.be_electricity_prices.compare_sweep_flow._SweepEngine"
    ) as engine:
        engine.return_value.run_full_sweep = AsyncMock(return_value=ranking)
        await async_run_daily_compare(hass, entry, coord)

    assert coord.daily_compare is ranking


async def test_a_card_published_as_images_is_priced_from_the_archive_reading(
    hass: HomeAssistant,
) -> None:
    """The live tick answers an unreadable card with the archive's OCR
    reading, and the ranking did not, so a supplier publishing page images
    read "card has no text layer" on the one screen that says whether to
    switch to it. Ecofix's four contracts did exactly that.

    Only for that failure: every other one is a supplier unreachable or
    broken, where a stale reading would be the wrong answer, which is why the
    fallback tests the exception type rather than its message.
    """
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
        ExtractorError,
    )
    from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
    from tests import make_snapshot

    entry = MockConfigEntry(domain=DOMAIN, data={"supplier": "eneco", "contract": "x"})
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})  # type: ignore[arg-type]
    archived = ArchivedCard(snapshot=make_snapshot(), read_by_ocr=True)

    unreadable = SimpleNamespace(
        error=CardNotReadableError("card has no text layer: 348 characters"),
        error_message="card has no text layer",
    )
    with patch(
        "custom_components.be_electricity_prices.snapshot_stand_ins"
        ".card_for_unreadable_month",
        AsyncMock(return_value=archived),
    ):
        got = await engine._ocr_fallback(
            "ecofix", "ecofix_flexy", "flanders", unreadable
        )
    assert got is archived

    # A supplier that is simply down gets no stale reading.
    down = SimpleNamespace(error=ExtractorError("HTTP 503"), error_message="HTTP 503")
    with patch(
        "custom_components.be_electricity_prices.snapshot_stand_ins"
        ".card_for_unreadable_month",
        AsyncMock(side_effect=AssertionError("must not ask the archive")),
    ):
        assert await engine._ocr_fallback("bolt", "bolt_fix", "flanders", down) is None


def test_a_row_priced_from_a_reading_is_tagged_in_the_ranking() -> None:
    """A figure someone might switch supplier over must not hide that it was
    read off a picture of the card. The live entry gets a Repairs card saying
    so; the ranking row says it inline."""
    from custom_components.be_electricity_prices.compare_table import _ranking_table

    rows = (
        RankedRow(label="Eneco Zon & Wind Flex", annual=1200.0, is_own=True),
        RankedRow(label="Ecofix Flexy", annual=1100.0, read_by_ocr=True),
        RankedRow(label="Mega Online Fixed", annual=1150.0),
    )
    text = _ranking_table(rows, ran_at=None, deferred=0)
    ecofix = next(line for line in text.splitlines() if "Ecofix" in line)
    mega = next(line for line in text.splitlines() if "Mega" in line)
    assert "`OCR`" in ecofix
    assert "`OCR`" not in mega


def test_a_row_short_of_its_feed_in_credit_is_tagged_and_explained() -> None:
    """Short of a full year a per-slot feed-in credit is left out of the
    figure, which then sits a year of that credit above cards credited beside
    it. The row says so inline, the table says once what the tag means, and
    the sensor carries it for an automation. A table with no such row carries
    no explanation."""
    from custom_components.be_electricity_prices.compare_table import _ranking_table

    rows = (
        RankedRow(label="Eneco Zon & Wind Flex", annual=1200.0, is_own=True),
        RankedRow(label="Bolt Fixe", annual=1366.0, feed_in_uncredited=True),
        RankedRow(label="Mega Online Fixed", annual=1150.0, provisional=True),
    )
    lines = _ranking_table(rows, ran_at=None, deferred=0).splitlines()
    bolt = next(line for line in lines if "Bolt" in line)
    mega = next(line for line in lines if "Mega" in line)
    assert bolt.endswith("`NO FEED-IN`")
    assert "`NO FEED-IN`" not in mega
    legend = [line for line in lines if line.startswith("`NO FEED-IN`")]
    assert len(legend) == 1 and "a year of day-ahead" in legend[0]
    assert "NO FEED-IN" not in _ranking_table(rows[::2], ran_at=None, deferred=0)

    entry = make_entry(daily_compare=True)
    sensor = PotentialSavingSensor(_coord(entry, _result(rows=rows)))  # type: ignore[arg-type]
    ranking = sensor.extra_state_attributes["ranking"]
    assert [r.get("feed_in_uncredited") for r in ranking] == [None, None, True]
    assert [r.get("provisional") for r in ranking] == [True, None, None]


def test_every_annual_row_on_the_page_clamps_per_register() -> None:
    """The compare page prices each row through ``_annual_bill``.

    Under compensation that function clamps per meter register, but only when
    the caller hands it the household's day/night split; without it the whole
    year is netted and clamped once, which is the shape a reversing meter
    does not have. The clamp shipped wired into the projection alone, so the
    page kept the old arithmetic and printed an annual figure beside a
    year-to-date computed by the real walk: measured at 60,00 against 356,51
    on a net-exporting bi-hourly Walloon install, and the ranking inverted.

    Source-level on purpose. The defect was a call site nobody passed the
    argument at, so what has to be pinned is that no call site is missed
    again, not the arithmetic of any one of them, in any compare module.
    """
    from tests import compare_page_calls

    calls = compare_page_calls("_annual_bill")
    assert calls, "the page no longer prices rows through _annual_bill"
    missing = [
        f"{name}:{call.lineno}"
        for name, call in calls
        if "register_weights" not in {kw.arg for kw in call.keywords}
    ]
    assert not missing, (
        f"{len(missing)} of {len(calls)} _annual_bill calls on the compare page "
        f"pass no register_weights, so those rows are netted and clamped once: "
        f"{missing}"
    )


def _rate_switchable_extractors(rate: dict[str, float]) -> dict[str, Any]:
    """Every extractor, fetching a stub card at whatever ``rate`` holds."""
    from dataclasses import replace

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from tests.test_options_flow import _stub_snapshot

    async def _fetch(*_a: Any, **_k: Any) -> Any:
        return _stub_snapshot("x", "x", rate["v"])

    return {
        sid: replace(ext, fetch=AsyncMock(side_effect=_fetch), probe=None)
        for sid, ext in EXTRACTORS.items()
    }


def _alternatives(rows: Any) -> dict[str, float | None]:
    return {r.label: r.annual for r in rows if not r.is_own}


async def test_the_nightly_sweep_prices_the_cards_published_since_the_last_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The sweep's card scratch outlived the sweep. From the second night on
    every alternative was priced on the card the first run after a restart
    fetched, so after a monthly card change the ranking set this month's own
    contract against last month's market until the next restart."""
    from custom_components.be_electricity_prices.compare_engine import _SweepEngine
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    freezer.move_to("2026-09-30 03:00:00+02:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    rate = {"v": 0.16}
    with patch.dict(EXTRACTORS, _rate_switchable_extractors(rate)):
        first = await _SweepEngine(hass, entry, {}).run_full_sweep(coord)
        # The next month's cards are out by the following night.
        rate["v"] = 0.30
        freezer.tick(timedelta(days=1))
        second = await _SweepEngine(hass, entry, {}).run_full_sweep(coord)
    assert not isinstance(first, str)
    assert not isinstance(second, str)
    before = _alternatives(first.rows)
    after = _alternatives(second.rows)
    assert before
    priced = [label for label, annual in before.items() if annual is not None]
    assert priced
    for label in priced:
        assert after[label] is not None
        assert after[label] > before[label], label  # type: ignore[operator]


async def test_a_new_dialog_sweep_prices_the_cards_published_since_the_last_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The dialog read the same scratch, so a ranking opened again days later
    in the same Home Assistant session re-priced the old cards."""

    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from tests.test_options_flow import _make_entry, _real_coordinator, _stub_snapshot

    async def _sweep() -> str:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        result = await _past_progress(hass, result)
        assert result["step_id"] == "compare_all_result"
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        ranking: str = placeholders["ranking"]
        await hass.config_entries.options.async_configure(result["flow_id"], {})
        return ranking

    freezer.move_to("2026-09-30 13:00:00+02:00")
    entry = _make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    rate = {"v": 0.16}
    with patch.dict(EXTRACTORS, _rate_switchable_extractors(rate)):
        first = await _sweep()
        rate["v"] = 0.30
        freezer.tick(timedelta(days=2))
        second = await _sweep()
    assert first != second


async def test_the_page_and_the_ranking_resolve_a_target_on_its_own_dso_mode(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A Tarif Impact card is quoted on the Impact configuration whatever the
    household is on. The one-off page priced it on that mode but resolved
    the card, and credited its feed-in, on the household's own, so a feed-in
    pair the card credits per band under Impact was credited on the meter's
    registers there and per band on the ranking."""
    from custom_components.be_electricity_prices import compare_household, ytd_cost
    from custom_components.be_electricity_prices.compare_engine import (
        _sweep_rows,
        _SweepEngine,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh
    from custom_components.be_electricity_prices.providers._rates import (
        ImpactRates,
        InjectionRates,
    )
    from tests.test_options_flow import (
        _compare_placeholders,
        _real_coordinator,
        _stub_snapshot,
    )

    freezer.move_to("2026-12-02 13:00:00+01:00")
    card = replace(
        _stub_snapshot("octaplus", "octaplus_boostfix_impact", 0.2),
        energy=ImpactRates(pic=0.30, medium=0.20, eco=0.10),
        injection=InjectionRates(
            current=0.05,
            peak=0.08,
            offpeak=0.02,
            bi_hourly=True,
            day_night_under_impact=True,
        ),
    )
    entry = make_entry(
        solar_regime="injection",
        solar_kva=5.0,
        api_key="k",
        consumption_kwh="sensor.c",
        injection_kwh="sensor.i",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, _stub_snapshot("eneco", "power_fix", 0.18))
    entry.runtime_data = coord
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hours = [now - timedelta(hours=h) for h in range(1, 370 * 24)]
    # Export at 23:00 only, which the night register credits at the night
    # figure and Impact's MEDIUM band at the day one.
    export = {t: 1.0 if dt_util.as_local(t).hour == 23 else 0.0 for t in hours}

    async def hourly(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        return export if side == "injection" else None

    async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
        return MeasuredKwh(sum(export.values()) if side == "injection" else 3500.0, 365)

    with (
        patch.object(compare_household, "_measured_hourly", hourly),
        patch.object(compare_household, "_measured_kwh", total),
        patch.object(type(coord), "_ensure_historical_spots", AsyncMock()),
        patch.object(
            ytd_cost, "_compute_current_year_cost", AsyncMock(return_value=100.0)
        ),
    ):
        page = await _compare_placeholders(
            hass,
            entry,
            supplier="octaplus",
            contract="octaplus_boostfix_impact",
            target_snapshot=card,
            meter="mono",
        )
        engine = _SweepEngine(hass, entry, {})
        household = await engine._resolve_household(
            coord, candidates=[("octaplus", "octaplus_boostfix_impact", False)]
        )
        _sweep_rows(hass, entry.entry_id, "wallonia")[
            ("wallonia", "octaplus", "octaplus_boostfix_impact")
        ] = (card, False)
        row = await engine._sweep_one(
            {"region": "wallonia", "household": household, "listings": {}},
            "octaplus",
            "octaplus_boostfix_impact",
        )
    assert row.annual is not None
    assert page["compare_annual"] == f"{row.annual:.2f}"


@pytest.mark.parametrize(
    ("contract", "november_held", "figure"),
    [
        # Withdrawn on 30 October 2026: November is billed on its last card.
        ("mega_offpeak_fixed", False, 700.0),
        ("mega_offpeak_fixed", True, 700.0),
        # On sale: a month with no card of its own is a stand-in.
        ("mega_smart_fixed", False, None),
    ],
)
async def test_a_withdrawn_product_s_months_after_its_last_card_keep_the_column(
    hass: HomeAssistant,
    freezer: Any,
    contract: str,
    november_held: bool,
    figure: float | None,
) -> None:
    """The months after a withdrawn product's last card are billed on that
    card for good, so they hold no card of their own. Left out of the own
    contract's baseline, every candidate covering November missed it and
    lost its year-to-date figure. A product still sold is unchanged."""
    from custom_components.be_electricity_prices import compare_engine
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )
    from tests import make_snapshot

    freezer.move_to("2026-12-10 12:00:00+01:00")
    today = dt_util.now().date()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "mega",
            "contract": contract,
            "region": "wallonia",
            "dso": "ores",
            "meter": "digital",
            "dso_tariff_mode": "bi_horaire",
            "solar_regime": "none",
        },
    )
    entry.add_to_hass(hass)
    engine = compare_engine._SweepEngine(hass, entry, {})
    cand = make_snapshot(
        supplier="octaplus", contract="octaplus_boostfix", energy=FixedRates(single=0.2)
    )
    own = make_snapshot(
        supplier="mega", contract=contract, energy=FixedRates(single=0.2)
    )
    cache = _monthly_snapshots(hass)
    for month in range(1, 12):
        key = f"2026-{month:02d}"
        cache[("octaplus", "octaplus_boostfix", "wallonia", key)] = cand
        held = month <= 10 or november_held
        cache[("mega", contract, "wallonia", key)] = own if held else None
    household = SimpleNamespace(
        spot_dict={},
        today_local=today,
        ytd_from=date(2026, 1, 1),
        current_snapshot=own,
        raw_snapshot=own,
        parsed_snapshot=None,
        quote_entry=entry,
        peak_kw=4.0,
        monthly_peaks={},
        current_meter="digital",
        dso_mode="bi_horaire",
        regime="none",
    )
    sweep = {
        "region": "wallonia",
        "rows": [
            RankedRow(label="Mega", annual=1000.0, is_own=True),
            RankedRow(label="OCTA+ Boost Fix", annual=900.0),
        ],
        "labels": {"OCTA+ Boost Fix": ("octaplus", "octaplus_boostfix", False)},
        "household": household,
    }
    rows_held = {("wallonia", "octaplus", "octaplus_boostfix"): (cand, False)}
    with (
        patch(
            "custom_components.be_electricity_prices.ytd_cost._compute_current_year_cost",
            AsyncMock(return_value=700.0),
        ),
        patch(
            "custom_components.be_electricity_prices.snapshot_months._snapshot_for_month",
            AsyncMock(return_value=cand),
        ),
        patch.object(compare_engine, "get_extractor", return_value=object()),
        patch.object(compare_engine, "_sweep_rows", return_value=rows_held),
        patch.object(
            compare_engine, "_coordinator_rlp_weights", lambda *_a, **_k: None
        ),
        patch.object(
            compare_engine, "_coordinator_rlp_index_weights", lambda *_a, **_k: None
        ),
        patch.object(
            compare_engine, "_coordinator_spp_weights", lambda *_a, **_k: None
        ),
    ):
        rows = await engine.fill_ytd_column(
            sweep,
            SimpleNamespace(_historical_spots={}, _historical_spot_quarters={}),
        )
    assert {row.label: row.ytd for row in rows} == {
        "Mega": 700.0,
        "OCTA+ Boost Fix": figure,
    }
