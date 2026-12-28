"""Bolt's variable cards billed on each month's own register indices (#223).

Real data throughout: the October 2026 Bolt cards, the 2026 load (wallonia
blend) and solar profile rows as the integration reads them, and the
energy-charts BE day-ahead of the third quarter of 2026, of the days around
both 2026 clock changes, of December 2026 to the 20th and of December 2025
(``bolt_register_months_2026.json``).
"""

from __future__ import annotations

import json
from calendar import monthrange
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.cohort_legs import (
    _cohort_energy_from_archived,
    _on_settled_quarter,
)
from custom_components.be_electricity_prices.month_registers import (
    RegisterSource,
    register_means,
    registers_from,
    resolve_month_registers,
    wants_month_registers,
)
from custom_components.be_electricity_prices.providers._rates import (
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settle import (
    settled_registers,
    settled_spp_registers,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
from custom_components.be_electricity_prices.providers.luminus import (
    parse_snapshot as parse_luminus,
)
from custom_components.be_electricity_prices.spot_stats import (
    _bucket_by_local_month,
    _bucket_spots_by_hour,
    _rlp_hour_weight,
    _rlp_month_mean,
    _SpotMonthBucket,
    _spp_month_mean,
    spots_available,
)
from custom_components.be_electricity_prices.synergrid import spp_hour_weight
from tests import fixture_text

_FIXTURE = Path(__file__).parent / "fixtures" / "bolt_register_months_2026.json"
# The table the October 2026 cards print, "Belpex Q3 2026", in EUR/MWh.
_CARD_ENERGY = {
    "current": 139.36,
    "peak": 147.78,
    "offpeak": 132.12,
    "impact_eco": 102.42,
    "impact_medium": 153.31,
    "impact_pic": 180.89,
}
_CARD_FEED_IN = {
    "current": 78.09,
    "peak": 96.66,
    "offpeak": 31.37,
    "impact_eco": 58.97,
    "impact_medium": 109.62,
    "impact_pic": 128.38,
}


def _weights(rows: dict[str, float]) -> dict[tuple[int, int, int], float]:
    return {
        (int(m), int(d), int(h)): w
        for key, w in rows.items()
        for m, d, h in [key.split("-")]
    }


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    raw = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    slots: dict[datetime, float] = {}
    for block in raw["spots"]:
        for i, price in enumerate(block["price"]):
            if price is not None:
                ts = datetime.fromtimestamp(block["start"] + i * block["step"], UTC)
                slots[ts] = price / 1000.0
    return {
        # Hourly, as the coordinator's cache holds them.
        "spots": _bucket_spots_by_hour(slots),
        "rlp": _weights(raw["rlp_wallonia"]),
        "spp": _weights(raw["spp"]),
    }


def _source(data: dict[str, Any], today: date) -> RegisterSource:
    return RegisterSource(
        _bucket_by_local_month(data["spots"]),
        today,
        data["rlp"],
        data["spp"],
        "wallonia",
    )


def _quarter(data: dict[str, Any]) -> _SpotMonthBucket:
    """The third quarter's hours under one key, so a register mean over it
    is the quarter's."""
    bucket = _bucket_by_local_month(data["spots"])
    return {(2026, 7): [e for m in (7, 8, 9) for e in bucket[(2026, m)]]}


def _hold_curves(coord: Any, data: dict[str, Any]) -> None:
    """The 2026 curves held as the entry's own, as its tick loads them."""
    coord._rlp_blend = "wallonia"
    coord._rlp_weights = data["rlp"]
    coord._rlp_weights_year = 2026
    coord._spp_weights = data["spp"]
    coord._spp_weights_year = 2026


def _card(region: str = "flanders") -> SupplierSnapshot:
    return parse_snapshot(
        "bolt_online", fixture_text("bolt_online_oct_reissue.pdf", layout=True), region
    )


def _entry(**data: Any) -> Any:
    return SimpleNamespace(
        data={"supplier": "bolt", "region": "flanders", **data}, runtime_data=None
    )


def test_the_third_quarter_reproduces_the_card_s_table(data: dict[str, Any]) -> None:
    """On the weekday 07:00-22:00 day and the CWaPE bands, weighted by the
    load profile and by the solar one, the third quarter's hours give back
    the table the October cards print, to the hourly cache's known gaps:
    0,1 to 0,6 EUR/MWh for the energy, about 1 for the feed-in registers and
    the Eco band. The feed-in bands that hold the solar ramps sit further
    over, 2,1 on Medium and 3,2 on Pic, where the hour's weight stands in for
    four quarter-hours of a curve that moves within it. Taken as the running
    month's, as the three months stand under one key here."""
    today = date(2026, 7, 1)
    energy = register_means(
        _quarter(data),
        2026,
        7,
        today,
        lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
    )
    feed_in = register_means(
        _quarter(data),
        2026,
        7,
        today,
        lambda ts, _local: spp_hour_weight(data["spp"], ts),
    )
    assert energy is not None and feed_in is not None
    for register, printed in _CARD_ENERGY.items():
        assert energy[register] * 1000 == pytest.approx(printed, abs=0.6), register
    over = {"impact_medium": 2.2, "impact_pic": 3.3}
    for register, printed in _CARD_FEED_IN.items():
        gap = feed_in[register] * 1000 - printed
        assert 0 < gap < over.get(register, 1.1), register


def test_each_month_has_its_own_indices(data: dict[str, Any]) -> None:
    """The months of a quarter are not its mean: July 2026's night register
    stood above its day one, September's well below. The feed-in figures the
    card's formula gives at each month's SPP-weighted means are the ones the
    household's July and September invoices credit (issue #223), 0,06266 by
    day in July and 0,03387 by night in September, to about 1 EUR/MWh."""
    today = date(2026, 12, 21)
    bucket = _bucket_by_local_month(data["spots"])

    def energy(month: int) -> dict[str, float]:
        out = register_means(
            bucket,
            2026,
            month,
            today,
            lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
        )
        assert out is not None
        return out

    def feed_in(month: int) -> dict[str, float]:
        out = register_means(
            bucket,
            2026,
            month,
            today,
            lambda ts, _local: spp_hour_weight(data["spp"], ts),
        )
        assert out is not None
        return out

    assert energy(7)["offpeak"] > energy(7)["peak"]
    assert energy(9)["offpeak"] < energy(9)["peak"]
    assert (0.94 * feed_in(7)["peak"] - 0.01133) * 1000 == pytest.approx(62.66, abs=1.5)
    assert (0.94 * feed_in(9)["offpeak"] - 0.01133) * 1000 == pytest.approx(
        33.87, abs=1.5
    )


@pytest.mark.parametrize("month", [3, 10])
def test_the_clock_change_days_weigh_as_the_month_mean_does(
    data: dict[str, Any], month: int
) -> None:
    """Across the spring and autumn changes the single register is weighted
    exactly as the month mean every other card is (``_rlp_month_mean``,
    ``_spp_month_mean``): the missing 02:00 and the doubled one alike. The
    fixture holds the month's last days alone, so it is read as running."""
    today = date(2026, month, 31)
    bucket = _bucket_by_local_month(data["spots"])
    day = 29 if month == 3 else 25
    hours = [ts for ts, _ in bucket[(2026, month)] if dt_util.as_local(ts).day == day]
    assert len(hours) == (23 if month == 3 else 25)
    energy = register_means(
        bucket,
        2026,
        month,
        today,
        lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
    )
    feed_in = register_means(
        bucket, 2026, month, today, lambda ts, _local: spp_hour_weight(data["spp"], ts)
    )
    assert energy is not None and feed_in is not None
    assert energy["current"] == pytest.approx(
        _rlp_month_mean(bucket, data["rlp"], 2026, month), rel=1e-12
    )
    assert feed_in["current"] == pytest.approx(
        _spp_month_mean(bucket, data["spp"], 2026, month), rel=1e-12
    )


def test_a_closed_month_is_rebuilt_on_its_own_indices(data: dict[str, Any]) -> None:
    """Every rate is the card's formula at the month's register index, the
    night circuit at the night one, the leg billed as month indexed with no
    settled index, which drops the quarter a row was settled on. The feed-in
    figures move the same way."""
    snap = _card()
    entry = _entry(api_key="k")
    assert wants_month_registers(entry, snap)
    with registers_from(_source(data, date(2026, 12, 21))):
        out = resolve_month_registers(snap, entry, date(2026, 9, 1))
    bucket = _bucket_by_local_month(data["spots"])
    energy = register_means(
        bucket,
        2026,
        9,
        date(2026, 12, 21),
        lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
    )
    feed_in = register_means(
        bucket,
        2026,
        9,
        date(2026, 12, 21),
        lambda ts, _local: spp_hour_weight(data["spp"], ts),
    )
    assert energy is not None and feed_in is not None
    leg, card = out.energy, snap.energy
    assert isinstance(leg, VariableRates) and isinstance(card, VariableRates)
    assert card.formula_factor is not None and card.formula_base is not None
    assert leg.register_months and leg.month_indexed and not leg.quarter_indexed
    # No index: the walks take the month's mean off the same hours.
    assert leg.index_realised is None
    for field in (
        "current",
        "peak",
        "offpeak",
        "impact_eco",
        "impact_medium",
        "impact_pic",
    ):
        assert getattr(leg, field) == pytest.approx(
            card.formula_factor * energy[field] + card.formula_base
        ), field
    assert leg.exclusive_night == pytest.approx(leg.offpeak)
    inj = out.injection
    assert inj is not None and inj.spp_settled
    assert inj.peak == pytest.approx(0.94 * feed_in["peak"] - 0.01133)
    assert inj.offpeak == pytest.approx(0.94 * feed_in["offpeak"] - 0.01133)
    # And the month-indexed leg the walks bill on keeps the month's spreads.
    monthly = _cohort_energy_from_archived(out)
    assert isinstance(monthly, SpotMonthlyRates) and not monthly.quarter_indexed


def test_the_running_month_records_no_index(data: dict[str, Any]) -> None:
    """The running month is rebuilt on its days so far and records no index:
    its month mean resolves on the tick, and its projections still read it
    as open."""
    with registers_from(_source(data, date(2026, 10, 31))):
        out = resolve_month_registers(_card(), _entry(api_key="k"), date(2026, 10, 31))
    leg = out.energy
    assert isinstance(leg, VariableRates) and leg.register_months
    assert leg.index_realised is None


def test_what_stays_on_the_quarter(data: dict[str, Any]) -> None:
    """A closed month too thin to average, an entry with no day-ahead source
    and a Luminus ComfyFlex card, which bills its quarter itself, all come
    back as they were."""
    snap = _card()
    thin = RegisterSource(
        {(2026, 9): _bucket_by_local_month(data["spots"])[(2026, 9)][:23]},
        date(2026, 12, 21),
        data["rlp"],
        data["spp"],
        "wallonia",
    )
    with registers_from(thin):
        assert (
            resolve_month_registers(snap, _entry(api_key="k"), date(2026, 9, 1)) is snap
        )
    comfyflex = parse_luminus(
        "luminus_comfyflex", fixture_text("luminus_comfyflex_w_oct.pdf"), "wallonia"
    )
    assert getattr(comfyflex.energy, "quarter_indexed", False)
    with registers_from(_source(data, date(2026, 12, 21))):
        assert resolve_month_registers(snap, _entry(), date(2026, 9, 1)) is snap
    # On a source of the load curve it names, only its supplier keeps it.
    blend = getattr(comfyflex.energy, "rlp_blend", "")
    with registers_from(replace(_source(data, date(2026, 12, 21)), blend=blend)):
        assert (
            resolve_month_registers(
                comfyflex, _entry(api_key="k", supplier="luminus"), date(2026, 9, 1)
            )
            is comfyflex
        )
        # And without the load profile, the card stands.
    blind = replace(thin, bucket=_bucket_by_local_month(data["spots"]), rlp=None)
    with registers_from(blind):
        assert (
            resolve_month_registers(snap, _entry(api_key="k"), date(2026, 9, 1)) is snap
        )


def test_a_signing_card_is_rebuilt_on_the_month_billed(data: dict[str, Any]) -> None:
    """A cohort's signing card, on a formula of its own, is rebuilt on the
    indices of the month billed: its own formula at that month's register
    indices, billed as month indexed and settled where the month is."""
    signed = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    entry = _entry(api_key="k", region="wallonia")
    with registers_from(_source(data, date(2026, 12, 21))):
        held = resolve_month_registers(_card("wallonia"), entry, date(2026, 9, 1))
    out = _on_settled_quarter(signed, held)
    leg, card, month = out.energy, signed.energy, held.energy
    assert isinstance(leg, VariableRates) and isinstance(card, VariableRates)
    assert isinstance(month, VariableRates) and month.formula_factor is not None
    assert card.formula_factor is not None and card.formula_base is not None
    assert leg.register_months and not leg.quarter_indexed
    assert leg.index_realised == month.index_realised
    for field in ("current", "peak", "offpeak", "impact_pic"):
        index = (
            getattr(month, field) - (month.formula_base or 0.0)
        ) / month.formula_factor
        assert getattr(leg, field) == pytest.approx(
            card.formula_factor * index + card.formula_base
        ), field


async def test_the_live_feed_in_follows_the_running_month(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """The entry's own card is resolved on the running month's day-ahead so
    far, not on the previous quarter's printed figures (0,0795304 by day on
    the October cards), and again on the tick after the day-ahead grew."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        api_key="k",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)
    held = _profile_cache(hass)
    held[("rlp", 2026, "wallonia")] = (data["rlp"], dt_util.utcnow())
    held[("spp", 2026, "")] = (data["spp"], dt_util.utcnow())
    october = {
        ts: v for ts, v in data["spots"].items() if dt_util.as_local(ts).month == 10
    }

    def day_figure() -> float:
        bucket = _bucket_by_local_month(coord._historical_spots)
        means = register_means(
            bucket,
            2026,
            10,
            date(2026, 10, 31),
            lambda ts, _local: spp_hour_weight(data["spp"], ts),
        )
        assert means is not None
        return 0.94 * means["peak"] - 0.01133

    coord._historical_spots = {
        ts: v for ts, v in october.items() if dt_util.as_local(ts).day <= 27
    }
    coord._set_snapshot(_card())
    inj = coord._snapshot.injection if coord._snapshot else None
    assert inj is not None and inj.bi_hourly
    assert inj.peak != pytest.approx(0.0795304, abs=1e-4)
    assert inj.peak == pytest.approx(day_figure())
    first = inj.peak
    coord._historical_spots = dict(october)
    coord._reresolve_snapshot()
    inj = coord._snapshot.injection if coord._snapshot else None
    assert inj is not None and inj.peak != pytest.approx(first)
    assert inj.peak == pytest.approx(day_figure())


def _page(hass: Any, coord: Any, own: Any) -> Any:
    """The comparison page's household mixin over the coordinator ``coord``
    of the entry ``own``."""
    from functools import partial

    from custom_components.be_electricity_prices import compare_household

    page = SimpleNamespace(
        hass=hass,
        config_entry=SimpleNamespace(runtime_data=coord, data=own.data),
        _quoted_months={},
        _compare={},
    )
    for name in ("_quote_registers", "_page_month", "_page_day_ahead"):
        setattr(
            page,
            name,
            partial(getattr(compare_household._HouseholdMixin, name), page),
        )
    return page


async def test_a_quote_is_priced_on_the_month_it_fetched(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A Bolt variable card quoted on the comparison page, whose proxy has no
    coordinator, is resolved on the running month's register indices, taken
    from the month fetched into a copy of the household's day-ahead."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import compare_household
    from custom_components.be_electricity_prices.compare_inputs import _QuoteEntry
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    own = make_entry(region="flanders", dso="fluvius_antwerpen", api_key="k")
    own.add_to_hass(hass)
    coord = BePricesCoordinator(hass, own)
    held = _profile_cache(hass)
    held[("rlp", 2026, "wallonia")] = (data["rlp"], dt_util.utcnow())
    held[("spp", 2026, "")] = (data["spp"], dt_util.utcnow())
    october = {
        ts: v for ts, v in data["spots"].items() if dt_util.as_local(ts).month == 10
    }

    fetched: list[int] = []

    async def fetch(self: Any, *_args: Any, **_kwargs: Any) -> None:
        fetched.append(1)
        self._historical_spots.update(october)

    page = _page(hass, coord, own)
    quote = _QuoteEntry(
        data={**own.data, "supplier": "bolt", "contract": "bolt_online"}
    )
    with (
        patch.object(compare_household, "ensure_delivery_year_sheet", AsyncMock()),
        patch.object(BePricesCoordinator, "_ensure_historical_spots", fetch),
    ):
        out = await compare_household._HouseholdMixin._resolve_quoted(
            page,  # type: ignore[arg-type]
            quote,  # type: ignore[arg-type]
            _card(),
            {},
        )
        again = await compare_household._HouseholdMixin._resolve_quoted(
            page,  # type: ignore[arg-type]
            quote,  # type: ignore[arg-type]
            _card(),
            {},
        )
        # The month mean the household's sides bill reads the same copy.
        month = await page._page_month(coord, {})
    leg = out.energy
    assert isinstance(leg, VariableRates) and leg.register_months
    assert again.energy == leg
    assert month is page._quoted_months[date(2026, 10, 1)][1]
    # Fetched once for the page, into the copy, not into the household's own
    # cache.
    assert fetched == [1]
    assert coord._historical_spots == {}


async def test_a_page_month_that_failed_is_fetched_again(
    hass: Any, freezer: Any
) -> None:
    """A fetch of the page's month that failed is not kept for the page, so
    the next ask fetches again, and one that went through is; the page's own
    day-ahead window is among its hours from the first ask."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    own = make_entry(region="flanders", dso="fluvius_antwerpen", api_key="k")
    own.add_to_hass(hass)
    coord = BePricesCoordinator(hass, own)
    page = _page(hass, coord, own)
    fetched: list[int] = []

    async def fetch(_self: Any, *_args: Any, **_kwargs: Any) -> None:
        fetched.append(1)
        if len(fetched) == 1:
            raise RuntimeError("ENTSO-E down")

    window = {datetime(2026, 10, 31, 10, tzinfo=UTC): 0.1}
    with patch.object(BePricesCoordinator, "_ensure_historical_spots", fetch):
        failed = await page._page_month(coord, window)
        assert set(window) <= set(failed._register_hours()[0])
        kept = await page._page_month(coord, {})
        assert kept is not failed
        assert await page._page_month(coord, {}) is kept
    assert fetched == [1, 1]


async def test_the_page_month_follows_the_keyless_box_ticked_on_the_page(
    hass: Any, freezer: Any
) -> None:
    """The keyless box ticked on the comparison page is a new day-ahead
    source: the page's month is fetched again, on the keyless sources."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices.const import CONF_KEYLESS_SPOTS
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    own = make_entry(region="flanders", dso="fluvius_antwerpen")
    own.add_to_hass(hass)
    coord = BePricesCoordinator(hass, own)
    own.runtime_data = coord
    page = _page(hass, coord, own)
    asked: list[bool] = []

    async def fetch(_self: Any, *_args: Any, keyless: bool = False) -> None:
        asked.append(keyless)

    with patch.object(BePricesCoordinator, "_ensure_historical_spots", fetch):
        await page._page_month(coord, {})
        page._compare[CONF_KEYLESS_SPOTS] = True
        await page._page_month(coord, {})
        await page._page_month(coord, {})
    assert asked == [False, True]


async def test_a_quote_takes_the_page_s_window_whoever_asks_first(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A quote resolved before the household's month mean is read takes the
    page's day-ahead window all the same: every caller of the page's month
    hands it in, rather than the first leaving it on the view."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    freezer.move_to("2026-10-31 12:00:00+01:00")
    own = _keyed_bolt()
    own.add_to_hass(hass)
    coord = BePricesCoordinator(hass, own)
    own.runtime_data = coord
    _hold_curves(coord, data)
    coord._historical_spots = {
        ts: v for ts, v in data["spots"].items() if dt_util.as_local(ts).day != 31
    }
    page = _page(hass, coord, own)
    window = {
        ts: v for ts, v in data["spots"].items() if dt_util.as_local(ts).day == 31
    }
    with patch.object(BePricesCoordinator, "_ensure_historical_spots", AsyncMock()):
        source = await page._quote_registers(_card(), window)
    assert source is not None
    assert window
    assert set(window) <= {ts for month in source.bucket.values() for ts, _ in month}


def test_a_month_s_indices_are_taken_once_per_source(data: dict[str, Any]) -> None:
    """Each month of a walk is resolved again on every tick: its indices are
    kept with the source, one for each curve, and a source is kept for as long
    as the hours and curves it was built on stand (``registers_for``)."""
    from custom_components.be_electricity_prices.month_registers import (
        registers_for,
    )

    today = date(2026, 12, 21)
    source = registers_for(data["spots"], today, data["rlp"], data["spp"], "wallonia")
    first = source.indices(2026, 9, solar=False)
    assert first is not None
    assert source.indices(2026, 9, solar=False) is first
    assert source.indices(2026, 9, solar=True) != first
    assert len(source.memo) == 2
    again = registers_for(
        dict(data["spots"]), today, data["rlp"], data["spp"], "wallonia"
    )
    assert again is source


def test_the_sources_asked_for_are_kept_and_an_earlier_day_s_are_not(
    data: dict[str, Any],
) -> None:
    """The tick's source and a walk's on another curve are both kept as they
    alternate, so neither is bucketed again; a source of the day before is
    not kept once the next day's is built."""
    from custom_components.be_electricity_prices import month_registers

    today = date(2026, 12, 21)
    other = dict(data["rlp"])

    def source(rlp: Any, day: date = today) -> RegisterSource:
        return month_registers.registers_for(
            data["spots"], day, rlp, data["spp"], "wallonia"
        )

    tick, walk = source(data["rlp"]), source(other)
    assert source(data["rlp"]) is tick and source(other) is walk
    source(data["rlp"], date(2026, 12, 22))
    assert not any(held is tick for _, held in month_registers._HELD)


def test_a_source_follows_the_hours_it_is_handed(data: dict[str, Any]) -> None:
    """The comparison page hands a walk the household's cache itself, which
    the coordinator changes in place, and a proxy with no coordinator to
    count the changes: a price or an hour moved there is a new source, and
    so is another day or another solar curve."""

    from custom_components.be_electricity_prices.compare_inputs import _QuoteEntry
    from custom_components.be_electricity_prices.month_registers import (
        registers_for,
        walk_registers,
    )

    today, card, spots = date(2026, 12, 21), _card(), dict(data["spots"])
    quote = _QuoteEntry(
        data={
            "supplier": "bolt",
            "contract": "bolt_online",
            "region": "flanders",
            "api_key": "k",
        }
    )

    def walk() -> RegisterSource | None:
        return walk_registers(
            quote,  # type: ignore[arg-type]
            card,
            spots,
            today,
            data["rlp"],
            data["spp"],
        )

    first = walk()
    assert first is not None and walk() is first
    before = first.indices(2026, 9, solar=False)
    assert before is not None
    hour = next(ts for ts in spots if dt_util.as_local(ts).month == 9)
    spots[hour] += 0.1
    moved = walk()
    assert moved is not None and moved is not first
    after = moved.indices(2026, 9, solar=False)
    assert after is not None and after["current"] > before["current"]
    # The last hour held moved to another, its price kept.
    spots[datetime(2030, 1, 1, tzinfo=UTC)] = spots.pop(next(reversed(spots)))
    assert walk() is not moved
    tomorrow = today + timedelta(days=1)
    later = registers_for(spots, tomorrow, data["rlp"], data["spp"], "wallonia")
    assert later.today == tomorrow
    solar = dict(data["spp"])
    assert registers_for(spots, today, data["rlp"], solar, "wallonia").spp is solar


def test_a_register_the_running_month_has_no_hour_of_takes_the_month_s(
    data: dict[str, Any],
) -> None:
    """August 2026 opened on a Saturday: until Monday 07:00 its day register
    has no hour, and stands at the month's single index so far rather than
    sending the whole month back to the quarter. A closed month still needs
    every register."""
    bucket = _bucket_by_local_month(data["spots"])
    weekend = {
        (2026, 8): [
            e for e in bucket[(2026, 8)] if dt_util.as_local(e[0]).day in (1, 2)
        ]
    }

    def means(today: date) -> dict[str, float] | None:
        return register_means(
            weekend,
            2026,
            8,
            today,
            lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
        )

    running = means(date(2026, 8, 2))
    assert running is not None
    assert running["peak"] == running["current"]
    assert running["offpeak"] == running["current"]  # every weekend hour is night
    assert running["impact_pic"] != running["current"]
    assert means(date(2026, 9, 1)) is None
    # Every day of a closed month, but only its night hours: no day register.
    nights = {
        (2026, 8): [
            e for e in bucket[(2026, 8)] if 2 <= dt_util.as_local(e[0]).hour < 6
        ]
    }
    assert len(nights[(2026, 8)]) == 31 * 4
    assert register_means(nights, 2026, 8, date(2026, 9, 1), lambda *_: 1.0) is None


def test_a_register_the_curve_has_no_rows_for_takes_the_month_s(
    data: dict[str, Any],
) -> None:
    """A closed month whose day hours the load curve holds no row for, as a
    curve short of some of its rows, is rebuilt still: its coverage is judged
    on the hours held, and the day register stands at the month's single
    index."""
    curve = {
        key: weight
        for key, weight in data["rlp"].items()
        if not (
            key[0] == 9
            and key[1] <= 30
            and date(2026, 9, key[1]).weekday() < 5
            and 7 <= key[2] < 22
        )
    }
    source = RegisterSource(
        _bucket_by_local_month(data["spots"]),
        date(2026, 12, 21),
        curve,
        None,
        "wallonia",
    )
    means = source.indices(2026, 9, solar=False)
    assert means is not None
    assert means["peak"] == means["current"]


async def test_a_month_no_archive_holds_bills_its_own_indices(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A month billed on today's card standing in for it takes that month's
    own register indices and feed-in figures, not the running month's, and
    a month that cannot be averaged goes back to the quarter's printed ones.
    The reference card the quarter would settle on is then not read."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.snapshot_feed_in import (
        stand_in_for_month,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _proxy_for_month,
        _resolve_snapshot,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        api_key="k",
    )
    raw = _card()
    source = _source(data, date(2026, 10, 31))
    with registers_from(source):
        current = _resolve_snapshot(entry, raw)
        july = _proxy_for_month(entry, current, raw, date(2026, 7, 1))
        may = _proxy_for_month(entry, current, raw, date(2026, 5, 1))
        row = AsyncMock()
        with patch.object(snapshot_months, "_month_row", row):
            stood = await stand_in_for_month(
                hass,
                None,  # type: ignore[arg-type]
                EXTRACTORS["bolt"],
                "bolt_online",
                "flanders",
                date(2026, 7, 1),
                current,
                entry,
                current_raw=raw,
            )
    energy = register_means(
        source.bucket,
        2026,
        7,
        source.today,
        lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
    )
    feed_in = register_means(
        source.bucket,
        2026,
        7,
        source.today,
        lambda ts, _local: spp_hour_weight(data["spp"], ts),
    )
    assert energy is not None and feed_in is not None
    leg, card, now = july.energy, raw.energy, current.energy
    assert isinstance(leg, VariableRates) and isinstance(card, VariableRates)
    assert isinstance(now, VariableRates) and now.register_months
    assert card.formula_factor is not None and card.formula_base is not None
    assert leg.register_months and leg.index_realised is None
    assert leg.peak == pytest.approx(
        card.formula_factor * energy["peak"] + card.formula_base
    )
    assert leg.peak != pytest.approx(now.peak)
    assert july.injection is not None and july.injection.spp_settled
    assert july.injection.peak == pytest.approx(0.94 * feed_in["peak"] - 0.01133)
    # May holds no day-ahead here: the quarter's printed rates come back.
    back = may.energy
    assert isinstance(back, VariableRates)
    assert back.quarter_indexed and not back.register_months
    assert back.peak == pytest.approx(card.peak)
    assert stood.injection == july.injection
    row.assert_not_awaited()


def test_a_rebuilt_quote_takes_no_printed_rate_caveat() -> None:
    """A Bolt card rebuilt on the running month bills that month's own rates
    so far, not a figure printed on an earlier index, so the comparison says
    nothing of the kind, where the card as printed still says the quarter's."""
    from custom_components.be_electricity_prices.compare_table import _card_caveats

    printed = _card()
    energy = printed.energy
    assert isinstance(energy, VariableRates)
    rebuilt = replace(
        printed,
        energy=replace(
            energy, quarter_indexed=False, month_indexed=True, register_months=True
        ),
    )
    assert any("printed on its card" in c for c in _card_caveats(printed, "Bolt"))
    assert not any("printed on its card" in c for c in _card_caveats(rebuilt, "Bolt"))


async def test_a_quote_walk_takes_the_household_s_source(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A comparison's proxy, on another settlement or regime than the
    household, has no coordinator of its own: its walk resolves a Bolt
    variable month on the hours and curves it is handed. The household's own
    card, on the quarter-hour settlement, is billed per slot and not
    rebuilt."""
    from custom_components.be_electricity_prices.compare_inputs import _quote_entry
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.month_registers import (
        walk_registers,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    own = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        api_key="k",
        quarter_hourly=True,
    )
    own.add_to_hass(hass)
    coord = BePricesCoordinator(hass, own)
    own.runtime_data = coord
    _hold_curves(coord, data)
    coord._historical_spots = dict(data["spots"])
    coord._set_snapshot(_card())
    quote = _quote_entry(own, "compensation", quarter_hourly=False, meter="bi")
    assert getattr(quote, "runtime_data", None) is None
    walk = walk_registers(
        quote,
        _card(),
        coord._historical_spots,
        date(2026, 10, 31),
        data["rlp"],
        data["spp"],
    )
    with registers_from(walk):
        leg = _resolve_snapshot(quote, _card(), delivery_month=date(2026, 8, 1)).energy
    assert isinstance(leg, VariableRates) and leg.register_months
    assert leg.index_realised is None
    # Its own card, on the quarter-hour settlement, is not rebuilt at all:
    # each slot is credited on its own spot, not on a month's figures.
    assert coord._snapshot is not None
    assert not getattr(coord._snapshot.energy, "register_months", False)
    assert coord._snapshot.injection is not None
    assert not coord._snapshot.injection.spp_settled


def test_a_profile_replaced_by_one_as_long_is_a_change(data: dict[str, Any]) -> None:
    """Another curve of the same length is another source, which an ``id``
    taken over by the new one could not tell: the sources held keep theirs."""
    from custom_components.be_electricity_prices.month_registers import (
        registers_for,
    )

    today = date(2026, 12, 21)
    first = registers_for(data["spots"], today, data["rlp"], None, "wallonia")
    other = {
        key: weight * (1.5 if key[2] < 12 else 1.0)
        for key, weight in data["rlp"].items()
    }
    second = registers_for(data["spots"], today, other, None, "wallonia")
    one, two = first.indices(2026, 9, solar=False), second.indices(2026, 9, solar=False)
    assert one is not None and two is not None
    assert two["current"] != pytest.approx(one["current"])


async def test_the_card_is_resolved_again_on_a_curve_as_long(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """The stamp holds the curves the source reads, so the year's own curve
    taking over from one of the same length re-resolves the running month."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from custom_components.be_electricity_prices.month_registers import (
        register_stamp,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        api_key="k",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)
    held = _profile_cache(hass)
    held[("rlp", 2026, "wallonia")] = (data["rlp"], dt_util.utcnow())
    coord._historical_spots = dict(data["spots"])
    coord._set_snapshot(_card())
    before = register_stamp(coord)
    assert before is not None and before == coord._snapshot_registers
    other = {key: weight * 1.5 for key, weight in data["rlp"].items()}
    coord._rlp_weights = other
    assert len(other) == len(data["rlp"])
    assert register_stamp(coord) != before


def test_a_closed_month_the_cache_cuts_short_keeps_the_quarter(
    data: dict[str, Any],
) -> None:
    """A closed month the cache does not hold from its first day to its last
    is another month's mean, and is not rebuilt; gaps inside it are as the
    thin-month rule allows."""
    today = date(2026, 12, 21)
    september = _bucket_by_local_month(data["spots"])[(2026, 9)]

    def means(keep: Any) -> dict[str, float] | None:
        bucket = {(2026, 9): [e for e in september if keep(dt_util.as_local(e[0]).day)]}
        return register_means(
            bucket,
            2026,
            9,
            today,
            lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
        )

    assert means(lambda day: day > 1) is None
    assert means(lambda day: day < 30) is None
    assert means(lambda day: not 10 <= day <= 12) is not None


def test_the_price_history_takes_a_rebuilt_month_as_the_day_ahead_s(
    data: dict[str, Any],
) -> None:
    """The leg a rebuilt month bills carries no settled index, so the price
    history waits for the day-ahead to cover the month and keeps no figure
    that moves with it (``on_day_ahead``, ``settlement``)."""
    from custom_components.be_electricity_prices.price_history import (
        on_day_ahead,
        settlement,
    )

    with registers_from(_source(data, date(2026, 12, 21))):
        out = resolve_month_registers(_card(), _entry(api_key="k"), date(2026, 9, 1))
    leg = _cohort_energy_from_archived(out)
    assert isinstance(leg, SpotMonthlyRates)
    billed = replace(out, energy=leg)
    assert on_day_ahead(billed)
    assert json.loads(settlement([billed]))[0][1] is None


async def test_the_cache_is_bucketed_again_when_a_price_moves(
    hass: Any, data: dict[str, Any]
) -> None:
    """A day fetched again on the other product changes prices without moving
    the cache's size or its latest hour; the generation it bumps is what the
    bucket and the stamp are told by."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests import make_entry

    entry = make_entry(supplier="bolt", contract="bolt_online", api_key="k")
    coord = BePricesCoordinator(hass, entry)
    coord._historical_spots = dict(data["spots"])
    first = coord.month_register_source()
    september = first.bucket[(2026, 9)]
    hour = september[0][0]
    coord._historical_spots[hour] += 0.05
    assert coord.month_register_source().bucket is first.bucket
    coord._spot_generation += 1
    again = coord.month_register_source()
    assert again.bucket is not first.bucket
    assert dict(again.bucket[(2026, 9)])[hour] == pytest.approx(
        dict(september)[hour] + 0.05
    )


def test_a_rebuilt_signing_card_bills_a_quarter_month_on_its_quarter(
    data: dict[str, Any],
) -> None:
    """A signing card rebuilt on its own month, billed in a month that was
    not, goes onto that month's quarter path: its formula at the indices the
    month's card prints, quarter indexed, not its signing month's spreads."""
    signed_raw = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    entry = _entry(api_key="k", region="wallonia")
    with registers_from(_source(data, date(2026, 12, 21))):
        signed = resolve_month_registers(signed_raw, entry, date(2026, 9, 1))
    held = _card("wallonia")
    assert isinstance(signed.energy, VariableRates) and signed.energy.register_months
    out = _on_settled_quarter(signed, held)
    leg, card, month = out.energy, signed_raw.energy, held.energy
    assert isinstance(leg, VariableRates) and isinstance(card, VariableRates)
    assert isinstance(month, VariableRates) and month.formula_factor is not None
    assert card.formula_factor is not None and card.formula_base is not None
    assert leg.quarter_indexed and not leg.register_months
    for field in ("current", "peak", "impact_pic"):
        index = (
            getattr(month, field) - (month.formula_base or 0.0)
        ) / month.formula_factor
        assert getattr(leg, field) == pytest.approx(
            card.formula_factor * index + card.formula_base
        ), field
    # Once the next quarter's card has settled the month (``bolt.settle_month``),
    # the month bills the quarter's index it settled at.
    quarter = {register: mwh / 1000 for register, mwh in _CARD_ENERGY.items()}
    settled = settled_registers(
        month, {**quarter, "exclusive_night": quarter["offpeak"]}
    )
    assert settled is not None and settled.index_realised is not None
    leg = _on_settled_quarter(signed, replace(held, energy=settled)).energy
    assert isinstance(leg, VariableRates)
    assert leg.index_realised == settled.index_realised


@pytest.mark.parametrize("api_key", ["k", None], ids=["keyed", "keyless"])
@pytest.mark.parametrize(
    ("household", "credited"),
    [
        ({}, ("current", "peak", "offpeak")),
        (
            {
                "region": "wallonia",
                "dso": "ores",
                "meter": "mono",
                "dso_tariff_mode": "impact",
            },
            ("current", "impact_pic", "impact_medium", "impact_eco"),
        ),
    ],
    ids=["day and night", "Impact bands"],
)
async def test_a_signed_feed_in_formula_credits_every_register_and_band(
    hass: Any,
    freezer: Any,
    data: dict[str, Any],
    household: dict[str, str],
    credited: tuple[str, ...],
    api_key: str | None,
) -> None:
    """A contract signed on the October card is credited the months after it
    on that card's formula, each figure at the index the later card's own
    stands at. The later cards are made up, their pair and November's
    indices: every variable card on file prints 0,94 x Belpex - 1,133 c."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _month_snapshot_cache,
    )
    from custom_components.be_electricity_prices.providers import get as get_extractor
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )

    freezer.move_to("2026-12-21 12:00:00+01:00")
    entry = _keyed_bolt(contract_start_date="2026-10-10", api_key=api_key, **household)
    region = entry.data["region"]
    signed = _card(region)
    assert signed.injection is not None
    assert (signed.injection.factor, signed.injection.base) == (0.94, -0.01133)
    printed = {register: mwh / 1000 for register, mwh in _CARD_FEED_IN.items()}
    closed = {register: index + 0.05 for register, index in printed.items()}
    other = replace(signed.injection, factor=0.8, base=-0.015)
    november = replace(signed, injection=settled_spp_registers(other, closed))
    december = replace(
        signed,
        injection=replace(settled_spp_registers(other, printed), spp_settled=False),
    )

    async def row(*args: Any, **_kwargs: Any) -> SupplierSnapshot:
        return {10: signed, 11: november}[args[5].month]

    source = _source(data, date(2026, 12, 21))
    with registers_from(source), patch.object(snapshot_months, "month_row", row):
        current = _resolve_snapshot(entry, december)
        where = (hass, None, get_extractor("bolt"), "bolt_online", region)
        legs = await _cohort_legs(*where, entry, current)  # type: ignore[arg-type]
        month_card = _month_snapshot_cache(*where, current, entry)  # type: ignore[arg-type]
        held = (await month_card(date(2026, 11, 15))).injection
    live = legs.splice(current).injection
    assert live is not None and held is not None
    running = source.indices(2026, 12, solar=True) if api_key else printed
    assert running is not None
    for leg, indices in ((live, running), (held, closed)):
        for register in credited:
            assert getattr(leg, register) == pytest.approx(
                0.94 * indices[register] - 0.01133
            ), register
        # Still a leg no spot is put on.
        assert leg.factor is None and leg.base is None and not leg.slot_indexed
    # Settled where the month billed is, whatever the signing card says.
    assert held.spp_settled and live.spp_settled is bool(api_key)


def test_a_month_on_its_own_feed_in_wants_no_reference_card(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A month no archive holds credited its own feed-in figures has the
    fixed card of the quarter after neither read nor waited for; a month the
    day-ahead does not hold still is."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.providers import EXTRACTORS
    from custom_components.be_electricity_prices.snapshot_feed_in import (
        _reference,
        reference_failed,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_entry

    freezer.move_to("2026-12-21 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        api_key="k",
    )
    bolt = EXTRACTORS["bolt"]
    assert bolt.stand_in_reference is not None
    # On 21 December the third quarter's fixed card of the quarter after is
    # out, so July would read it: it does not, as July bills its own.
    assert bolt.stand_in_reference("bolt_online", date(2026, 7, 1), date(2026, 12, 21))
    with registers_from(_source(data, date(2026, 12, 21))):
        current = _resolve_snapshot(entry, _card())
        assert _reference(bolt, "bolt_online", date(2026, 7, 1), current, entry) is None
        assert _reference(bolt, "bolt_online", date(2026, 5, 1), current, entry)
        entry.runtime_data = SimpleNamespace(_snapshot=current)
        # Its read failed: a month on its own feed-in does not wait for it,
        # one that would take it does.
        with patch.object(snapshot_months, "month_card_failed", return_value=True):
            assert not reference_failed(
                hass, "bolt", "bolt_online", "flanders", date(2026, 7, 1), entry
            )
            assert reference_failed(
                hass, "bolt", "bolt_online", "flanders", date(2026, 5, 1), entry
            )


def test_a_december_s_feed_in_takes_its_unlit_band_at_the_month_s_index(
    data: dict[str, Any],
) -> None:
    """The solar profile weighs the whole evening Pic band of December at
    nothing, the 2026 curve's own rows: a closed December, here 2025's on that
    curve as a year not held is weighted, is still rebuilt, its Pic feed-in
    figure at the month's single index (credited on no kWh), not left on the
    quarter's printed 0,0795304 by day."""
    bucket = _bucket_by_local_month(data["spots"])
    pic = [
        ts for ts, _ in bucket[(2025, 12)] if dt_util.as_local(ts).hour in range(17, 22)
    ]
    assert pic and all(spp_hour_weight(data["spp"], ts) == 0.0 for ts in pic)
    feed_in = register_means(
        bucket,
        2025,
        12,
        date(2026, 12, 21),
        lambda ts, _local: spp_hour_weight(data["spp"], ts),
    )
    assert feed_in is not None
    assert feed_in["impact_pic"] == feed_in["current"]
    assert feed_in["impact_eco"] != feed_in["current"]
    with registers_from(_source(data, date(2026, 12, 21))):
        out = resolve_month_registers(_card(), _entry(api_key="k"), date(2025, 12, 1))
    inj = out.injection
    assert inj is not None and inj.spp_settled
    assert inj.peak == pytest.approx(0.94 * feed_in["peak"] - 0.01133)
    assert inj.peak != pytest.approx(0.0795304, abs=1e-4)


async def test_the_tick_prices_the_month_on_the_spots_it_just_fetched(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """On the tick that brings a month's first day-ahead, the card is
    resolved again on it and priced with it, rather than on the quarter
    until the next tick; a tick that fetches nothing new resolves nothing."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from tests import make_entry

    freezer.move_to("2026-12-02 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        api_key="k",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)
    held = _profile_cache(hass)
    held[("rlp", 2026, "wallonia")] = (data["rlp"], dt_util.utcnow())
    held[("spp", 2026, "")] = (data["spp"], dt_util.utcnow())
    december = {
        ts: v
        for ts, v in data["spots"].items()
        if (local := dt_util.as_local(ts)).year == 2026
        and local.month == 12
        and local.day <= 2
    }
    coord._set_snapshot(_card())
    assert coord._snapshot is not None
    assert not getattr(coord._snapshot.energy, "register_months", False)

    async def fetched(_priced: Any) -> dict[Any, float]:
        # As the fetch does: a generation only where a price moved.
        if not december.items() <= coord._historical_spots.items():
            coord._spot_generation += 1
        coord._historical_spots.update(december)
        return {}

    profiles = AsyncMock(return_value=(True, True, False))
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            AsyncMock(return_value=_CohortLegs(None, None)),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_maybe_refresh_snapshot", AsyncMock()),
        patch.object(coord, "_tick_spot_prices", fetched),
        patch.object(coord, "_tick_profiles", profiles),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        await coord._update_body()
        priced = coord._priced
        assert priced is not None and priced.energy == coord._snapshot.energy
        assert getattr(coord._snapshot.energy, "register_months", False)
        resolved = coord._snapshot
        await coord._update_body()
    assert coord._snapshot is resolved


async def test_the_tick_bills_its_index_on_the_hours_its_registers_take(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A day the tick's curve brings and the cache does not hold yet, as over
    a day-ahead outage at midnight, is in the hours the running month's
    registers are rebuilt on and in the single index it bills alike, so
    each register's spread is taken on the same hours as its index."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests import make_entry

    freezer.move_to("2026-12-02 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
        api_key="k",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)

    def days(*wanted: int) -> dict[Any, float]:
        return {
            ts: v
            for ts, v in data["spots"].items()
            if (local := dt_util.as_local(ts)).year == 2026
            and local.month == 12
            and local.day in wanted
        }

    coord._historical_spots = days(1)
    coord._set_snapshot(_card())

    async def curve(_priced: Any) -> dict[Any, float]:
        return days(2)

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_maybe_refresh_snapshot", AsyncMock()),
        patch.object(coord, "_tick_spot_prices", curve),
        patch.object(
            coord, "_tick_profiles", AsyncMock(return_value=(True, True, False))
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        out = await coord._update_body()
    both = register_means(
        _bucket_by_local_month(days(1, 2)),
        2026,
        12,
        date(2026, 12, 2),
        lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
    )
    assert both is not None
    card, leg = _card().energy, coord._snapshot.energy if coord._snapshot else None
    assert isinstance(card, VariableRates) and isinstance(leg, VariableRates)
    assert card.formula_factor is not None and card.formula_base is not None
    assert leg.register_months
    assert leg.peak == pytest.approx(
        card.formula_factor * both["peak"] + card.formula_base
    )
    assert out.energy_index_mtd == pytest.approx(both["current"])


async def test_a_restart_rebuilds_nothing_before_the_entry_holds_its_curve(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """After a restart the installation holds the curves before the entry
    loads its own, and the tick's index then runs on the plain mean: the
    card is not rebuilt on the installation's curve meanwhile, and is once
    the entry holds its own."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        api_key="k",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    held = _profile_cache(hass)
    held[("rlp", 2026, "wallonia")] = (data["rlp"], dt_util.utcnow())
    held[("spp", 2026, "")] = (data["spp"], dt_util.utcnow())
    coord._historical_spots = dict(data["spots"])
    coord._set_snapshot(_card())
    assert coord._snapshot is not None
    assert not getattr(coord._snapshot.energy, "register_months", False)
    _hold_curves(coord, data)
    coord._reresolve_snapshot()
    assert getattr(coord._snapshot.energy, "register_months", False)


async def test_the_tick_s_source_is_the_hours_and_curves_it_bills(
    hass: Any, data: dict[str, Any]
) -> None:
    """The tick's source holds the cache with the curve the tick fetched and
    the entry's own curves, the ones its month mean is taken on, and none
    while the entry holds none."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests import make_entry

    coord = BePricesCoordinator(
        hass, make_entry(supplier="bolt", contract="bolt_online", api_key="k")
    )
    assert coord.month_register_source().rlp is None
    _hold_curves(coord, data)
    cache = {ts: v for ts, v in data["spots"].items() if dt_util.as_local(ts).day != 2}
    tick = {ts: v for ts, v in data["spots"].items() if dt_util.as_local(ts).day == 2}
    coord._historical_spots = cache
    coord._tick_spots = tick
    source = coord.month_register_source()
    assert source.rlp is data["rlp"] and source.spp is data["spp"]
    assert source.blend == "wallonia"
    held = {ts for month in source.bucket.values() for ts, _ in month}
    assert set(tick) <= held


async def test_a_quote_takes_the_curves_its_month_mean_is_taken_on(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A household on Bolt's quarter-hour settlement loads no load curve of
    its own, its leg being priced per slot: a Bolt variable quote on the page
    is rebuilt on the installation's, the curve the comparison's month mean
    is taken on, and on the page's month."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import compare_household
    from custom_components.be_electricity_prices.compare_inputs import _QuoteEntry
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from tests import make_entry

    freezer.move_to("2026-10-31 12:00:00+01:00")
    own = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        api_key="k",
        quarter_hourly=True,
    )
    own.add_to_hass(hass)
    coord = BePricesCoordinator(hass, own)
    own.runtime_data = coord
    held = _profile_cache(hass)
    held[("rlp", 2026, "wallonia")] = (data["rlp"], dt_util.utcnow())
    held[("spp", 2026, "")] = (data["spp"], dt_util.utcnow())
    coord._historical_spots = dict(data["spots"])
    assert not coord._rlp_weights
    page = _page(hass, coord, own)
    quote = _QuoteEntry(data={**own.data, "quarter_hourly": False})
    with (
        patch.object(compare_household, "ensure_delivery_year_sheet", AsyncMock()),
        patch.object(BePricesCoordinator, "_ensure_historical_spots", AsyncMock()),
    ):
        source = await page._quote_registers(_card(), {})
        out = await compare_household._HouseholdMixin._resolve_quoted(
            page,  # type: ignore[arg-type]
            quote,  # type: ignore[arg-type]
            _card(),
            {},
        )
    assert source is not None and source.rlp is data["rlp"]
    leg = out.energy
    assert isinstance(leg, VariableRates) and leg.register_months


async def test_the_year_walk_rebuilds_on_the_curves_it_is_handed(
    freezer: Any, data: dict[str, Any]
) -> None:
    """``_compute_current_year_cost`` resolves a Bolt variable month on the
    hours it is handed, the curve it takes the index on, else its load shape,
    its solar curve and the day it is handed, which the tick crossing
    midnight hands as the day before; and the backfill's month lookup the
    same."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices import ytd_cost
    from custom_components.be_electricity_prices.month_registers import (
        _source_for,
        resolving_on,
        walk_registers,
    )

    entry = _entry(api_key="k", contract="bolt_online", dso="fluvius_antwerpen")
    other = {key: weight * 2.0 for key, weight in data["rlp"].items()}
    seen: list[Any] = []
    freezer.move_to("2026-12-22 00:05:00+01:00")

    class _Seen(Exception):
        pass

    async def first_step(*_args: Any, **_kwargs: Any) -> Any:
        # The walk's first await: what it resolves its months on from here.
        seen.append(_source_for(entry))
        raise _Seen

    with patch.object(ytd_cost, "_cohort_legs", first_step):
        for index in (other, None):
            with pytest.raises(_Seen):
                await ytd_cost._compute_current_year_cost(
                    None,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    _card(),
                    entry,  # type: ignore[arg-type]
                    historical_spots=data["spots"],
                    rlp_weights=data["rlp"],
                    rlp_index_weights=index,
                    spp_weights=data["spp"],
                    today=date(2026, 12, 21),
                )
    assert seen[0].rlp is other and seen[1].rlp is data["rlp"]
    assert seen[0].today == date(2026, 12, 21)
    assert seen[0].spp is data["spp"]
    assert {ts for m in seen[0].bucket.values() for ts, _ in m} == set(data["spots"])
    source = walk_registers(
        entry, _card(), data["spots"], date(2026, 12, 21), other, data["spp"]
    )

    async def lookup(_day: date) -> Any:
        return _source_for(entry)

    assert await resolving_on(lambda _day: source, lookup)(date(2026, 9, 1)) is source


def test_a_walk_that_lacks_an_input_is_refused_as_declared() -> None:
    """A year walk renamed away from an argument its source is built from is
    refused where it is declared, not on its first call."""
    from custom_components.be_electricity_prices.month_registers import (
        walking_registers,
    )

    async def walk(
        entry: Any,
        snapshot: Any,
        *,
        historical_spots: Any = None,
        rlp_weights: Any = None,
        rlp_index_weights: Any = None,
        spp_weights: Any = None,
    ) -> None:
        return None

    with pytest.raises(TypeError, match="takes no today"):
        walking_registers(walk)


def _keyed_bolt(**data: Any) -> Any:
    from tests import make_entry

    return make_entry(
        **{
            "supplier": "bolt",
            "contract": "bolt_online",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "bi",
            "solar_regime": "injection",
            "api_key": "k",
            **data,
        }
    )


async def test_the_ranking_hands_a_bolt_row_the_solar_curve(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """The ranking's year column walks a Bolt variable candidate on the card
    it bills, resolved for the row, though the sweep holds it as parsed: it
    is handed the solar curve, so its months credit their own figures per
    register, as the household's row does. A keyed Bolt injection entry
    loads that curve; one without a day-ahead source does not."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import compare_engine, ytd_cost
    from custom_components.be_electricity_prices.compare_table import RankedRow
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _spp_weighting_enabled,
    )

    freezer.move_to("2026-12-21 12:00:00+01:00")
    entry = _keyed_bolt()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)
    coord._historical_spots = dict(data["spots"])
    raw = _card()
    resolved = _resolve_snapshot(entry, raw)
    hh = SimpleNamespace(
        today_local=date(2026, 12, 21),
        # The month the fixture has every day of so far.
        ytd_from=date(2026, 12, 1),
        spot_dict={},
        raw_snapshot=None,
        peak_kw=0.0,
        monthly_peaks={},
        current_snapshot=resolved,
        quote_entry=entry,
        parsed_snapshot=raw,
        regime="injection",
        rolling_inj_kwh=2000.0,
    )
    sweep = {
        "household": hh,
        "region": "flanders",
        "rows": [RankedRow(label="Bolt Online", annual=1000.0)],
        "labels": {"Bolt Online": ("bolt", "bolt_online", False)},
    }
    engine = compare_engine._SweepEngine(hass, entry, {})
    handed: dict[str, Any] = {}

    async def walk(*_args: Any, **kwargs: Any) -> float:
        # The household's own year comes first.
        handed.clear()
        handed.update(kwargs)
        return 900.0

    with (
        patch.object(
            compare_engine,
            "_sweep_rows",
            return_value={("flanders", "bolt", "bolt_online"): (raw, False)},
        ),
        patch.object(
            engine,
            "_target_side",
            AsyncMock(return_value=("bi", "bi_horaire", entry, resolved)),
        ),
        patch.object(ytd_cost, "_compute_current_year_cost", walk),
        patch.object(BePricesCoordinator, "_ensure_historical_spots", AsyncMock()),
    ):
        (row,) = await engine.fill_ytd_column(sweep, coord)
    assert (row.ytd, row.ytd_gap) == (900.0, "")
    assert handed["snapshot_raw"] is raw
    assert handed["spp_weights"] is data["spp"]
    assert _spp_weighting_enabled(entry, resolved)
    sourceless = _keyed_bolt(api_key=None)
    assert not _spp_weighting_enabled(sourceless, _resolve_snapshot(sourceless, raw))


def test_a_source_on_another_curve_rebuilds_nothing(data: dict[str, Any]) -> None:
    """A source weighed on another load curve than the one the card names is
    not taken for it; and a month credits its own feed-in only where the
    solar curve gives figures too (``bills_own_month``)."""
    from custom_components.be_electricity_prices.month_registers import (
        bills_own_month,
    )

    snap, entry = _card(), _entry(api_key="k")
    other = replace(_source(data, date(2026, 12, 21)), blend="distinct", memo={})
    with registers_from(other):
        assert resolve_month_registers(snap, entry, date(2026, 9, 1)) is snap
    unlit = replace(_source(data, date(2026, 12, 21)), spp=None, memo={})
    with registers_from(unlit):
        assert not bills_own_month(entry, snap, date(2026, 9, 1))
    with registers_from(_source(data, date(2026, 12, 21))):
        assert bills_own_month(entry, snap, date(2026, 9, 1))


def test_a_walloon_card_older_than_its_bands_takes_them(data: dict[str, Any]) -> None:
    """A Walloon card whose feed-in printed no figures per CWaPE band yet
    takes them on its month's own band means, where a Walloon entry on the
    Impact tariff is credited per band."""
    snap = _card("wallonia")
    inj = snap.injection
    assert inj is not None
    older = replace(
        snap,
        injection=replace(inj, impact_eco=None, impact_medium=None, impact_pic=None),
    )
    with registers_from(_source(data, date(2026, 12, 21))):
        out = resolve_month_registers(
            older, _entry(api_key="k", region="wallonia"), date(2026, 9, 1)
        )
    assert out.injection is not None and out.injection.impact_pic is not None


def test_a_stored_row_never_carries_the_rebuilt_flag(data: dict[str, Any]) -> None:
    """``register_months`` is set on a resolved leg only, and left out of
    every row the store and the card archive write while it is off, so an
    older release, whose leg has no such field, still reads them; a row
    without it reads back off."""
    from datetime import UTC, datetime

    from custom_components.be_electricity_prices.snapshot_codec import (
        _snapshot_from_dict,
        _snapshot_to_dict,
    )

    row = _snapshot_to_dict(_card(), datetime(1970, 1, 1, tzinfo=UTC))
    assert "register_months" not in json.dumps(row)
    back = _snapshot_from_dict(row)
    assert isinstance(back.energy, VariableRates) and not back.energy.register_months


def test_a_closed_month_of_a_few_hours_is_too_thin(data: dict[str, Any]) -> None:
    """A closed month held on its first and last day and in every register,
    but on fewer hours than a day's, is too thin to average; the same hours
    of the running month are its days so far."""
    september = _bucket_by_local_month(data["spots"])[(2026, 9)]
    few = [
        e
        for e in september
        if dt_util.as_local(e[0]).day in (1, 30)
        and dt_util.as_local(e[0]).hour in (3, 8, 12, 19, 23)
    ]
    assert 10 <= len(few) < 24

    def means(today: date) -> dict[str, float] | None:
        return register_means(
            {(2026, 9): few},
            2026,
            9,
            today,
            lambda _ts, local: _rlp_hour_weight(data["rlp"], local),
        )

    running = means(date(2026, 9, 30))
    assert running is not None and running["peak"] != running["offpeak"]
    assert means(date(2026, 12, 21)) is None


async def test_a_backfill_rebuilds_on_its_own_year_s_curves(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A backfill reaching into an earlier year takes that year's curves for a
    month's index (``rlp_weights_for_year``), and rebuilds the month's
    registers on them too, not on the tick's; the hours of a contract held
    earlier likewise."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import backfill_window
    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.month_registers import _source_for

    freezer.move_to("2026-12-21 12:00:00+01:00")
    entry = _keyed_bolt()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)
    coord._historical_spots = dict(data["spots"])
    coord._set_snapshot(_card())
    earlier = {key: weight * 2.0 for key, weight in data["rlp"].items()}

    def lookup_factory(*_args: Any, **_kwargs: Any) -> Any:
        async def lookup(_day: date) -> Any:
            return _source_for(entry)

        return lookup

    with (
        patch.object(
            backfill_window,
            "_cohort_legs",
            AsyncMock(return_value=_CohortLegs(None, None)),
        ),
        patch.object(backfill_window, "_month_snapshot_cache", lookup_factory),
        patch.object(backfill_window, "signing_month_snapshot", AsyncMock()),
        patch.object(backfill_window, "first_year_volume", AsyncMock()),
        patch.object(backfill_window, "ensure_year_sheets", AsyncMock()),
        patch.object(coord, "_ensure_spp_weights", AsyncMock()),
        patch.object(coord, "_ensure_rlp_weights", AsyncMock()),
        patch.object(
            coord, "spp_weights_for_year", AsyncMock(return_value=data["spp"])
        ),
        patch.object(coord, "rlp_weights_for_year", AsyncMock(return_value=earlier)),
    ):
        hours = [datetime(2025, 12, 1, tzinfo=UTC)]
        ctx = await backfill_window._build_context(hass, entry, coord, hours)
        source = await ctx.snap_for(date(2025, 12, 1))
        held = await backfill_window._build_context(
            hass, entry, coord, hours, snapshot=_card()
        )
        contract = await held.snap_for(date(2025, 12, 1))
    assert source is not None and source.rlp is earlier
    assert source.spp is data["spp"]
    assert contract is not None and contract.rlp is earlier
    assert coord.month_register_source().rlp is data["rlp"]


async def _rate_cards(
    hass: Any,
    data: dict[str, Any],
    cache: dict[datetime, float],
    curves: dict[int, Any],
    month: date,
    expected: list[tuple[dict[datetime, float], Any]],
    *,
    last: date | None = None,
) -> tuple[dict[date, SupplierSnapshot], list[SupplierSnapshot]]:
    """The cards the energy_rate action prices each month from ``month`` to
    ``last`` (``month`` alone by default) of a keyed Bolt variable entry on,
    set up as its tick leaves it: holding ``cache``, the running year's curve
    of ``curves`` (each year's load curve) and the leg it priced, the action
    fetching every hour of the fixture up to today. With them, ``month``'s
    card resolved on each of ``expected``, hours and the curve they are
    weighed on."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import energy_rate, snapshot_months
    from custom_components.be_electricity_prices.cohort import (
        _cohort_legs,
        _month_snapshot_cache,
    )
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.providers import get as get_extractor

    entry = _keyed_bolt()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    _hold_curves(coord, data)
    coord._rlp_weights = curves[dt_util.now().year]
    today = dt_util.now().date()
    coord._historical_spots = {
        ts: v for ts, v in cache.items() if dt_util.as_local(ts).date() <= today
    }
    coord._set_snapshot(_card())
    assert coord._snapshot is not None
    extractor = get_extractor("bolt")
    # The leg the tick prices, the cohort's splice of its card.
    cohort = await _cohort_legs(
        hass,
        None,  # type: ignore[arg-type]
        extractor,
        "bolt_online",
        "flanders",
        entry,
        coord._snapshot,
    )
    coord._priced = cohort.splice(coord._snapshot)
    assert isinstance(coord._priced.energy, SpotMonthlyRates)
    seen: dict[date, SupplierSnapshot] = {}

    def year_curve(*_args: Any) -> Any:
        async def curve_of(year: int) -> Any:
            return curves[year], True

        return curve_of

    def priced(card: SupplierSnapshot, *_args: Any, **_kwargs: Any) -> Any:
        seen[_args[2].date().replace(day=1)] = card
        return SimpleNamespace(energy=0.1)

    async def fetched(*_args: Any) -> Any:
        held = data["spots"].items()
        return {ts: v for ts, v in held if dt_util.as_local(ts).date() <= today}, {}

    async def on(hours: dict[datetime, float], curve: Any) -> SupplierSnapshot:
        source = RegisterSource(
            _bucket_by_local_month(hours),
            dt_util.now().date(),
            curve,
            None,
            "wallonia",
        )
        card_for = _month_snapshot_cache(
            hass,
            None,  # type: ignore[arg-type]
            extractor,
            "bolt_online",
            "flanders",
            coord._snapshot,  # type: ignore[arg-type]
            entry,
            current_raw=coord._snapshot_raw,
        )
        with registers_from(source):
            return await card_for(month)

    with (
        patch.object(snapshot_months, "month_row", AsyncMock(return_value=_card())),
        patch.object(energy_rate, "_year_curve", year_curve),
        patch.object(energy_rate, "_ensure_dynamic_spots", fetched),
        patch.object(energy_rate, "compute_breakdown", priced),
        patch.object(energy_rate, "has_own_card", AsyncMock(return_value=True)),
        patch.object(
            energy_rate, "signing_card_not_read", AsyncMock(return_value=None)
        ),
    ):
        end = (last or month).replace(
            day=monthrange((last or month).year, (last or month).month)[1]
        )
        await energy_rate.energy_rates(coord, month, end)
        return seen, [await on(*pair) for pair in expected]


async def test_the_energy_rate_action_rebuilds_a_month_on_its_own_hours(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A month older than the coordinator's cache, which the action fetches,
    is rebuilt on its own register indices as the backfill bills it, rather
    than kept on the quarter for want of the tick's hours."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    december = date(2025, 12, 1)
    cache = {ts: v for ts, v in data["spots"].items() if ts.year == 2026}
    cards, (own, tick) = await _rate_cards(
        hass,
        data,
        cache,
        {2025: data["rlp"], 2026: data["rlp"]},
        december,
        [(data["spots"], data["rlp"]), (cache, data["rlp"])],
    )
    assert cards[december].energy == own.energy
    # And credited its own feed-in, so no reference card is read for it.
    feed_in = cards[december].injection
    assert feed_in is not None and feed_in.spp_settled
    assert cards[december].energy != tick.energy


async def test_the_energy_rate_action_takes_each_year_s_curve(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """In January the tick holds the new year's curve: the December the
    action prices takes its registers on its own year's curve, the one its
    single index is weighed on, not on the tick's."""
    freezer.move_to("2026-01-05 12:00:00+01:00")
    december = date(2025, 12, 1)
    newer = {
        key: weight * (1.5 if key[2] < 12 else 1.0)
        for key, weight in data["rlp"].items()
    }
    cards, (own, tick) = await _rate_cards(
        hass,
        data,
        dict(data["spots"]),
        {2025: data["rlp"], 2026: newer},
        december,
        [(data["spots"], data["rlp"]), (data["spots"], newer)],
    )
    assert cards[december].energy == own.energy
    assert cards[december].energy != tick.energy


async def test_a_month_ahead_takes_the_last_closed_month_s_spreads(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A month ahead is priced at the last closed month's single index, and
    at that month's register spreads with it: the same on 1, 3 and 7 August
    2026, where the running month's so far moved the day spread by 0, +16,6
    and -10,9 EUR/MWh."""
    september: list[Any] = []
    for day in (1, 3, 7):
        freezer.move_to(f"2026-08-0{day} 23:30:00+02:00")
        cards, (printed,) = await _rate_cards(
            hass,
            data,
            dict(data["spots"]),
            {2026: data["rlp"]},
            date(2026, 8, 1),
            [(data["spots"], None)],
            last=date(2026, 9, 1),
        )
        september.append(cards[date(2026, 9, 1)].energy)
        # Rebuilt, not on the card's printed rates.
        assert september[-1] != printed.energy
    assert september[0] == september[1] == september[2]


async def _bolt_quote(
    hass: Any,
    data: dict[str, Any],
    curves: tuple[str, ...],
    *,
    export: float = 3000.0,
    typed: str | None = None,
    own: SupplierSnapshot | None = None,
    picked: str | None = None,
    with_year: bool = False,
    **settings: Any,
) -> tuple[dict[str, str], Any]:
    """Bolt's variable card on the one-off page, under the solar regime
    ``picked``, and in the ranking, on 21 December 2026, for a Walloon home
    that sells ``export`` kWh a year, on a fixed contract or on the card
    ``own``, whose own row is given where that is the card quoted. The installation
    holds ``curves``, and a source, the entry's or the key ``typed`` on the
    page, gives December's day-ahead to the 20th, after a flat October and
    November."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_electricity_prices import (
        api,
        compare_flow,
        compare_household,
    )
    from custom_components.be_electricity_prices.compare_engine import (
        _sweep_rows,
        _SweepEngine,
    )
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )
    from custom_components.be_electricity_prices.meter_daily import MeasuredKwh
    from tests import make_entry
    from tests.test_options_flow import (
        _compare_placeholders,
        _real_coordinator,
        _stub_snapshot,
    )

    held = _profile_cache(hass)
    held.clear()
    for curve, blend in (("rlp", "wallonia"), ("spp", "")):
        if curve in curves:
            held[(curve, 2026, blend)] = (data[curve], dt_util.utcnow())
    start = dt_util.start_of_local_day(date(2026, 10, 1)).astimezone(UTC)
    quarter = {start + timedelta(hours=h): 0.1 for h in range(61 * 24 + 1)}
    quarter |= {
        ts: price
        for ts, price in data["spots"].items()
        if (local := dt_util.as_local(ts)).year == 2026 and local.month == 12
    }

    async def fetch(
        self: Any, start: date, _end: date, key: Any = None, *, keyless: bool = False
    ) -> None:
        if key or keyless:
            self._historical_spots.update(
                (ts, price)
                for ts, price in quarter.items()
                if dt_util.as_local(ts).date() >= start
            )

    async def measured(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        return MeasuredKwh(export if side == "injection" else 3500.0, 365)

    card = _card("wallonia")
    pick = ("bolt", "bolt_online", False)
    own = own or _stub_snapshot("eneco", "power_fix", 0.18)
    entry = make_entry(
        **{
            "supplier": own.supplier,
            "contract": own.contract,
            "solar_regime": "injection",
            "consumption_kwh": "sensor.c",
            "injection_kwh": "sensor.i",
            **settings,
        }
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, own)
    entry.runtime_data = coord
    if spots_available(entry.data):
        coord._historical_spots = dict(quarter)
    if own.supplier == "bolt":
        # As a tick leaves it: the curves it loads, then the card.
        coord._rlp_blend, coord._rlp_weights_year = "wallonia", 2026
        coord._rlp_weights = data["rlp"] if "rlp" in curves else {}
        if entry.data["solar_regime"] == "injection" and "spp" in curves:
            coord._spp_weights, coord._spp_weights_year = data["spp"], 2026
        coord._set_snapshot(own)
    with (
        patch.object(BePricesCoordinator, "_ensure_historical_spots", fetch),
        patch.object(compare_household, "_measured_kwh", measured),
        patch.object(compare_flow, "_validate_entsoe_key", AsyncMock()) as validate,
        patch.object(
            api, "fetch_day_ahead_or_fallback", AsyncMock(return_value=({}, ""))
        ),
    ):
        validate.return_value = None
        page = await _compare_placeholders(
            hass,
            entry,
            supplier="bolt",
            contract="bolt_online",
            target_snapshot=card,
            api_key=typed or " ",
            solar_regime=picked,
        )
        engine = _SweepEngine(hass, entry, {"api_key": typed} if typed else {})
        hh = await engine._resolve_household(coord, candidates=[pick])
        if own.contract == pick[1]:
            return page, await engine._sweep_own_row(hh)
        _sweep_rows(hass, entry.entry_id, "wallonia")[("wallonia", *pick[:2])] = (
            card,
            False,
        )
        sweep = {"region": "wallonia", "household": hh, "listings": {}}
        row = await engine._sweep_one(sweep, *pick)
        if with_year:
            sweep |= {"rows": [row], "labels": {row.label: pick}}
            (row,) = await engine.fill_ytd_column(sweep, coord)
    assert row.annual is not None
    assert page["compare_annual"] == f"{row.annual:.2f}"
    return page, row


@pytest.mark.parametrize("curves", [("rlp",), ("spp",), ()])
@pytest.mark.usefixtures("quiet_recorder")
async def test_a_bolt_quote_short_of_a_curve_stays_whole_on_its_quarter(
    hass: Any, freezer: Any, data: dict[str, Any], curves: tuple[str, ...]
) -> None:
    """Without the solar curve a Bolt card's registers cannot be credited on
    the running month, and without the load curve its energy cannot be billed
    on it: a home selling its export was quoted December's energy beside a
    feed-in at the third quarter's index. The card then stays whole at the
    quarter it prints, as for a home with no day-ahead source, and the page and
    the ranking say so."""
    freezer.move_to("2026-12-21 12:00:00+01:00")
    _page, printed = await _bolt_quote(hass, data, ("rlp", "spp"))
    page, row = await _bolt_quote(hass, data, curves, api_key="k")
    assert row.annual == pytest.approx(printed.annual)
    assert row.profile_missing
    note = page["card_note"]
    assert ("solar profile" in note) is ("spp" not in curves)
    assert ("load profile" in note) is ("rlp" not in curves)
    assert "computed on last quarter's index" in note
    assert "plain monthly mean" not in note
    # Both held: the running month on both legs, and nothing to say.
    page, whole = await _bolt_quote(hass, data, ("rlp", "spp"), api_key="k")
    assert whole.annual != pytest.approx(printed.annual, abs=50)
    assert not whole.profile_missing and "profile" not in page["card_note"]
    # With no export to sell the energy alone makes the bill: on the running
    # month, or on the quarter's plain mean where its curve is not held.
    _page, alone = await _bolt_quote(hass, data, curves, api_key="k", export=0.0)
    _page, still = await _bolt_quote(hass, data, (), export=0.0)
    assert alone.annual != pytest.approx(still.annual, abs=20)
    assert alone.profile_missing is ("rlp" not in curves)


@pytest.mark.parametrize("curves", [("rlp", "spp"), ("rlp",), ("spp",), ()])
@pytest.mark.parametrize("key", ["k", None])
@pytest.mark.usefixtures("quiet_recorder")
async def test_a_bolt_contract_quoted_on_itself_reads_no_difference(
    hass: Any,
    freezer: Any,
    data: dict[str, Any],
    curves: tuple[str, ...],
    key: str | None,
) -> None:
    """A quote that changes nothing costs what the home's own side does,
    whatever its tick holds: the contract as configured is priced on the
    entry's own source on both sides."""
    freezer.move_to("2026-12-21 12:00:00+01:00")
    page, own = await _bolt_quote(
        hass, data, curves, own=_card("wallonia"), api_key=key
    )
    assert page["delta_annual"] == "+0.00"
    assert page["current_annual"] == f"{own.annual:.2f}"
    assert own.profile_missing is (key is not None and len(curves) < 2)


@pytest.mark.parametrize("curves", [("rlp", "spp"), ("rlp",), ("spp",), ()])
@pytest.mark.parametrize("export", [3000.0, 0.0])
@pytest.mark.parametrize("key", ["k", None])
@pytest.mark.usefixtures("quiet_recorder")
async def test_a_bolt_card_is_quoted_as_the_own_bolt_contract_is_billed(
    hass: Any,
    freezer: Any,
    data: dict[str, Any],
    curves: tuple[str, ...],
    export: float,
    key: str | None,
) -> None:
    """The formula a home already pays, on another Bolt contract's card, costs
    it the same. Short of a curve its sensors keep December's energy beside a
    feed-in at the third quarter's index, and the other card was quoted whole
    on that quarter, hundreds of euros a year cheaper."""
    freezer.move_to("2026-12-21 12:00:00+01:00")
    own = replace(_card("wallonia"), contract="bolt_variable")
    page, row = await _bolt_quote(
        hass, data, curves, own=own, api_key=key, export=export
    )
    assert page["delta_annual"] == "+0.00"
    needed = {"rlp", "spp"} if export else {"rlp"}
    assert row.profile_missing is (key is not None and not needed <= {*curves})


@pytest.mark.parametrize("export", [3000.0, 0.0])
@pytest.mark.usefixtures("quiet_recorder")
async def test_a_key_typed_on_the_page_rebuilds_a_quoted_bolt_card(
    hass: Any, freezer: Any, data: dict[str, Any], export: float
) -> None:
    """The key typed on the page is the quoted card's source: it is priced on
    the running month's own indices, as for a home that holds the key. The page
    fetched the month with it and the card was not told, so a home selling its
    export was quoted the quarter printed, and one selling none the plain mean
    of the quarter so far. Kept for the page alone: the entry holds no key."""
    freezer.move_to("2026-12-21 12:00:00+01:00")
    both = ("rlp", "spp")
    kept, held = await _bolt_quote(hass, data, both, api_key="k", export=export)
    page, row = await _bolt_quote(hass, data, both, typed="typed", export=export)
    assert row.annual == pytest.approx(held.annual)
    assert page["card_note"] == kept["card_note"]
    (entry,) = [
        e for e in hass.config_entries.async_entries() if "api_key" not in e.data
    ]
    assert not spots_available(entry.data)
    # Short of a curve it is whole on its quarter, as for that home.
    page, row = await _bolt_quote(hass, data, ("rlp",), typed="typed", export=export)
    kept, held = await _bolt_quote(hass, data, ("rlp",), api_key="k", export=export)
    assert row.annual == pytest.approx(held.annual)
    assert row.profile_missing is held.profile_missing is (export > 0)
    assert page["card_note"] == kept["card_note"]


@pytest.mark.usefixtures("quiet_recorder")
async def test_a_typed_key_leaves_a_bolt_card_printed_beside_a_printed_own_side(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A home with no source on a month indexed card is billed the rate that
    card prints, whatever key is typed, so a Bolt card beside it keeps its own,
    and no profile is named for it."""
    from tests.test_options_flow import _stub_snapshot

    freezer.move_to("2026-12-21 12:00:00+01:00")
    own = replace(
        _stub_snapshot("cociter", "cociter_variable", 0.1),
        energy=VariableRates(
            current=0.10, formula_factor=1.0, formula_base=0.02, month_indexed=True
        ),
    )
    _page, printed = await _bolt_quote(hass, data, (), own=own)
    page, row = await _bolt_quote(hass, data, (), own=own, typed="typed")
    assert row.annual == pytest.approx(printed.annual)
    assert not row.profile_missing
    assert "which this installation has not downloaded" not in page["card_note"]


@pytest.mark.parametrize("signed", ["2026-12-01", "2026-10-05"])
async def test_a_bolt_year_to_date_on_a_typed_key_is_the_held_one_s(
    hass: Any, freezer: Any, data: dict[str, Any], signed: str
) -> None:
    """The year so far of a Bolt card on a typed key, for a home billed since
    ``signed``, is each month's on its own indices, as for a home whose own
    pricing holds them: the days fetched open on the quarter, none of whose
    months has a later card to settle it. It was left out, the walk being told
    of no source."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices import energy_meters
    from tests import hold_month_cards
    from tests.test_compare_unread import _Recorder

    freezer.move_to("2026-12-21 12:00:00+01:00")
    both = ("rlp", "spp")
    since: dict[str, Any] = {
        "contract_start_date": signed,
        "ytd_from_contract_start": True,
    }
    hold_month_cards(hass, "bolt", "bolt_online", _card("wallonia"), range(10, 13))
    with patch.object(energy_meters, "_query_rows", _Recorder().rows):
        held, row = await _bolt_quote(
            hass, data, both, api_key="k", with_year=True, **since
        )
        page, ranked = await _bolt_quote(
            hass, data, both, typed="typed", with_year=True, **since
        )
    assert row.ytd is not None and held["compare_ytd"] == f"{row.ytd:.2f}"
    assert page["compare_ytd"] == held["compare_ytd"]
    assert ranked.ytd == pytest.approx(row.ytd)


def test_a_quote_s_proxy_says_its_source_without_the_key() -> None:
    """A source given on the page is said by the keyless setting, and one taken
    away takes the key and the setting: the proxy never holds a key typed."""
    from custom_components.be_electricity_prices.compare_inputs import _quote_entry
    from tests import make_entry

    bare = make_entry(solar_regime="none")
    assert _quote_entry(bare, "none", meter=None) is bare
    assert _quote_entry(bare, "none", meter=None, day_ahead=False) is bare
    given = _quote_entry(bare, "none", meter=None, day_ahead=True)
    assert given.data["keyless_spots"] is True and "api_key" not in given.data
    for source in ({"api_key": "k"}, {"keyless_spots": True}):
        own = make_entry(solar_regime="none", **source)
        assert _quote_entry(own, "none", meter=None, day_ahead=True) is own
        taken = _quote_entry(own, "none", meter=None, day_ahead=False)
        assert not {"api_key", "keyless_spots"} & set(taken.data)


@pytest.mark.usefixtures("quiet_recorder")
async def test_a_regime_picked_for_an_own_bolt_contract_takes_the_curves_held(
    hass: Any, freezer: Any, data: dict[str, Any]
) -> None:
    """A home on compensation loads no solar curve, so with the injection
    tariff picked on the page its own Bolt card kept its feed-in at the quarter
    before's beside December's energy. It takes the curve the installation
    holds, and costs what a home billed that way costs; with none held both
    sides are whole on the quarter printed, and the note says why."""
    freezer.move_to("2026-12-21 12:00:00+01:00")
    own, both = _card("wallonia"), ("rlp", "spp")
    netted: dict[str, Any] = {
        "api_key": "k",
        "solar_regime": "compensation",
        "solar_kva": 5.0,
    }
    billed, _row = await _bolt_quote(
        hass, data, both, own=own, api_key="k", solar_kva=5.0
    )
    page, _row = await _bolt_quote(
        hass, data, both, own=own, picked="injection", **netted
    )
    assert page["current_annual"] == billed["current_annual"]
    assert page["delta_annual"] == "+0.00"
    assert "Synergrid" not in page["card_note"]
    printed, _row = await _bolt_quote(hass, data, both, own=own, solar_kva=5.0)
    page, _row = await _bolt_quote(
        hass, data, ("rlp",), own=own, picked="injection", **netted
    )
    assert page["current_annual"] == printed["current_annual"]
    assert page["delta_annual"] == "+0.00"
    assert "solar profile" in page["card_note"]
