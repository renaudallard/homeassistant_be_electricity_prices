"""The price history of months a backfill wrote without their Synergrid curve.

Real cards, the 2026 load and solar curves and the third quarter's day-ahead
(``test_month_registers``). On its curves Bolt's variable card bills July and
August 2026 at 0,16009 and 0,18524 EUR/kWh over their hours. A backfill made
while Synergrid did not answer wrote 0,17488 and 0,17410, for good.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from statistics import fmean
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import backfill as bf
from custom_components.be_electricity_prices import (
    backfill_window,
    coordinator_profiles,
    snapshot_months,
)
from custom_components.be_electricity_prices import price_history as ph
from custom_components.be_electricity_prices.cohort_legs import (
    _cohort_energy_from_archived,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settle import (
    settled_registers,
    settled_spp_registers,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
from custom_components.be_electricity_prices.snapshot_store import _monthly_snapshots
from tests import fixture_text, hold_month_cards, make_entry, make_snapshot
from tests.test_backfill import _register_sensors
from tests.test_backfill_pending import _recorder, _Store
from tests.test_bill_cost import _eneco_card
from tests.test_energyknights import _essentia
from tests.test_month_registers import (
    _CARD_ENERGY,
    _CARD_FEED_IN,
    _card,
    _keyed_bolt,
    data,
)

__all__ = ["data"]

NOW = "2026-10-28 23:30:00+01:00"
QUARTER = ["2026-07", "2026-08", "2026-09"]
_HOME = {
    "region": "flanders",
    "dso": "fluvius_antwerpen",
    "meter": "bi",
    "solar_regime": "injection",
    "api_key": "k",
}
_BOLT = {**_HOME, "supplier": "bolt", "contract": "bolt_online"}


def _bolt_settled() -> SupplierSnapshot:
    """A third quarter card settled on the table October's prints."""
    card = _card()
    energy, feed_in = (
        {register: index / 1000 for register, index in table.items()}
        for table in (_CARD_ENERGY, _CARD_FEED_IN)
    )
    assert isinstance(card.energy, VariableRates) and card.injection is not None
    leg = settled_registers(
        card.energy, {**energy, "exclusive_night": energy["offpeak"]}
    )
    assert leg is not None
    return replace(
        card,
        energy=leg,
        injection=settled_spp_registers(card.injection, feed_in, bands=False),
    )


# The card of the third quarter's months, on the load curve and, but for
# Eneco's, a feed-in on the solar one: Bolt's rebuilt per register, its quarter
# settled or not, the others on the month's mean.
_HOMES: dict[str, tuple[Any, dict[str, Any]]] = {
    "bolt": (_card, _BOLT),
    "bolt settled": (_bolt_settled, _BOLT),
    "eneco": (
        lambda: _eneco_card("power_flex", "2026-10"),
        {
            **_HOME,
            "supplier": "eneco",
            "contract": "power_flex",
            "region": "wallonia",
            "dso": "ores",
        },
    ),
    "energyknights": (
        _essentia,
        {**_HOME, "supplier": "energyknights", "contract": "essentia_online"},
    ),
}


class _World:
    """One home, the recorder and the store it keeps, and Synergrid: ``down``
    holds the profiles that cannot be downloaded, ``asked`` the downloads."""

    def __init__(
        self,
        hass: HomeAssistant,
        data: dict[str, Any],
        home: str = "bolt",
        *,
        cards: Iterable[int] = (7, 8, 9),
        **settings: Any,
    ) -> None:
        self.hass, self.data = hass, data
        self.down: set[str] = set()
        self.asked: list[tuple[str, int]] = []
        self.rows: _Store = {}
        self.imports: list[Any] = []
        self.kept: dict[str, Any] | None = None
        card, home_data = _HOMES[home]
        self.card = _card() if home_data is _BOLT else card()
        self.entry = make_entry(
            **{
                **home_data,
                "contract_start_date": "2026-07-01",
                "ytd_from_contract_start": True,
                **settings,
            }
        )
        self.entry.add_to_hass(hass)
        held = (home_data["supplier"], home_data["contract"], card(), set(cards))
        hold_month_cards(hass, *held, home_data["region"])
        self.ids = _register_sensors(
            hass, self.entry, ["energy_component", "injection_price"]
        )

    async def _load(self, _session: Any, year: int, blends: Any) -> dict[str, Any]:
        self.asked.append(("load", year))
        await asyncio.sleep(0)
        return {} if "load" in self.down else dict.fromkeys(blends, self.data["rlp"])

    async def _solar(self, _session: Any, year: int) -> dict[Any, float]:
        self.asked.append(("solar", year))
        await asyncio.sleep(0)
        return {} if "solar" in self.down else self.data["spp"]

    @contextmanager
    def up(self) -> Iterator[None]:
        with (
            _recorder(self.rows, self.imports),
            patch.object(bf, "BePricesCoordinator", BePricesCoordinator),
            patch.object(BePricesCoordinator, "_ensure_historical_spots", AsyncMock()),
            patch.object(
                BePricesCoordinator, "async_request_refresh_after_tick", AsyncMock()
            ),
            patch.object(backfill_window, "ensure_year_sheets", AsyncMock()),
            patch.object(
                snapshot_months,
                "_archived_card_from_github",
                AsyncMock(return_value=None),
            ),
            patch.object(coordinator_profiles, "fetch_rlp_blends", self._load),
            patch.object(coordinator_profiles, "fetch_spp_weights", self._solar),
        ):
            yield

    async def start(self) -> BePricesCoordinator:
        """The coordinator a setup, or a restart, builds from its store."""
        coordinator = BePricesCoordinator(self.hass, self.entry)

        async def save(data: dict[str, Any]) -> None:
            self.kept = data

        with patch.object(
            coordinator._store, "async_load", AsyncMock(return_value=self.kept)
        ):
            await coordinator.async_load_persistent()
        coordinator._store.async_save = save  # type: ignore[method-assign]
        coordinator._set_snapshot(self.card)
        now = dt_util.now()
        coordinator._historical_spots = {
            hour: price for hour, price in self.data["spots"].items() if hour <= now
        }
        self.entry.runtime_data = coordinator
        # Setup's own tick, which leaves the profiles to a task.
        await self.tick(check=False)
        return coordinator

    async def tick(self, *, check: bool = True) -> None:
        """A tick, as far as the profiles and the daily check go."""
        coordinator = self.entry.runtime_data
        await coordinator._tick_profiles(coordinator._snapshot, {})
        await self.hass.async_block_till_done(wait_background_tasks=True)
        if check:
            ph.schedule_price_history(coordinator)
            await self.hass.async_block_till_done(wait_background_tasks=True)
            await coordinator._save_persistent()

    def lose_curves(self) -> None:
        coordinator_profiles._profile_cache(self.hass).clear()

    def written(self) -> list[str]:
        """The months of the quarter imported, one for each series."""
        return [
            month
            for _sid, at in self.imports
            if (month := f"{dt_util.as_local(at):%Y-%m}") < "2026-10"
        ]

    def closed(self) -> dict[str, dict[datetime, float]]:
        """Each series' rows of the third quarter."""
        end = dt_util.start_of_local_day(date(2026, 10, 1))
        return {
            key: {h: row["mean"] for h, row in self.rows[sid].items() if h < end}
            for key, sid in self.ids.items()
            if sid in self.rows
        }

    async def written_right(self) -> dict[str, dict[datetime, float]]:
        """The closed months written on their curves and noted by the check,
        the recorder left holding them."""
        coordinator = await self.start()
        coordinator._price_history_day = date(2026, 10, 1)
        coordinator._price_history_since = date(2026, 7, 1)
        await bf.backfill_range(self.hass, self.entry)
        await self.tick()
        assert set(coordinator._price_history) == set(QUARTER)
        return self.closed()


def _month_means(rows: dict[datetime, float]) -> dict[int, float]:
    return {
        month: round(
            fmean(v for h, v in rows.items() if dt_util.as_local(h).month == month), 5
        )
        for month in (7, 8)
    }


@pytest.mark.parametrize("service", [False, True])
@pytest.mark.parametrize(
    ("home", "missing"),
    [
        ("bolt", "load"),
        ("bolt", "solar"),
        ("bolt settled", "load"),
        ("bolt settled", "solar"),
        ("eneco", "load"),
        ("energyknights", "load"),
        ("energyknights", "solar"),
    ],
)
async def test_the_daily_check_writes_them_right_once_the_curve_is_in(
    hass: HomeAssistant,
    freezer: Any,
    data: dict[str, Any],
    home: str,
    missing: str,
    service: bool,
) -> None:
    """The backfill leaves no gap and no retry, and the check writes nothing
    while the profile is out, over a restart before its first run too. Then
    each month once, by setup's backfill as by a service call."""
    freezer.move_to(NOW)
    world = _World(hass, data, home)
    with world.up():
        right = await world.written_right()
        world.rows.clear()
        world.lose_curves()
        world.kept = None
        world.down.add(missing)
        coordinator = await world.start()
        if service:
            result = await bf.backfill_range(hass, world.entry)
        else:
            result = await bf.backfill_if_missing(hass, world.entry) or {}
        assert "retry" not in result
        assert coordinator._backfill_retry_from is None
        plain = world.closed()
        assert {k: set(v) for k, v in plain.items()} == {
            k: set(v) for k, v in right.items()
        }
        assert plain != right
        await world.start()
        world.imports.clear()
        for _ in range(3):
            freezer.tick(timedelta(days=1))
            await world.tick()
        assert world.written() == []
        world.down.clear()
        for _ in range(3):
            freezer.tick(timedelta(days=1))
            await world.tick()
    assert world.closed() == right
    if home.startswith("bolt"):
        assert _month_means(right["energy_component"]) == {7: 0.16009, 8: 0.18524}
    assert sorted(world.written()) == sorted(QUARTER * 2)


@pytest.mark.parametrize("moved", ["", "another card", "other levies"])
async def test_a_month_with_no_card_of_its_own_is_written_on_its_curve_too(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any], moved: str
) -> None:
    """No archive holds a Bolt variable card from before September 2026. The
    backfill bills July and August on the card in hand, and the check, which
    writes no month on one, left them on the plain mean and marked. Another
    card in hand by then says nothing of them: written on Bolt's of January
    2027, August moved from 0,5 to 2,1 c/kWh off its bill."""
    freezer.move_to(NOW)
    world = _World(hass, data, cards=[9])
    with world.up():
        await world.start()
        await bf.backfill_range(hass, world.entry)
        right = world.closed()
        world.rows.clear()
        world.lose_curves()
        world.kept = None
        world.down.add("load")
        coordinator = await world.start()
        await bf.backfill_if_missing(hass, world.entry)
        plain = world.closed()
        assert plain != right
        coordinator = await world.start()
        if moved == "another card":
            text = fixture_text("bolt_online_jan_2027.pdf", layout=True)
            coordinator._set_snapshot(parse_snapshot("bolt_online", text, "flanders"))
        elif moved:
            taxes = replace(world.card.taxes, energy_contribution=0.001)
            coordinator._set_snapshot(replace(world.card, taxes=taxes))
        world.imports.clear()
        world.down.clear()
        for _ in range(3):
            freezer.tick(timedelta(days=1))
            await world.tick()
    after = {}
    for key, rows in right.items():
        first = dt_util.start_of_local_day(date(2026, 9, 1))
        held = plain[key] if moved else rows
        after[key] = {h: (held if h < first else rows)[h] for h in rows}
    assert world.closed() == after
    written = QUARTER[2:] if moved else QUARTER
    assert sorted(world.written()) == sorted(written * 2)
    assert not coordinator._price_history


async def test_a_failed_read_of_its_card_leaves_a_month_to_the_check(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any]
) -> None:
    """With the next card in hand, a month whose own could not be read that day
    passed for one that has none, and was never written on its curve."""
    freezer.move_to(NOW)
    world = _World(hass, data, "energyknights")
    with world.up():
        await world.start()
        await bf.backfill_range(hass, world.entry)
        right = world.closed()
        world.rows.clear()
        world.lose_curves()
        world.kept = None
        world.down.add("load")
        coordinator = await world.start()
        await bf.backfill_range(hass, world.entry)
        assert world.closed() != right
        energy: Any = replace(world.card.energy, base=0.05)  # type: ignore[call-arg]
        coordinator._set_snapshot(replace(world.card, energy=energy))
        kept = dict(_monthly_snapshots(hass))
        _monthly_snapshots(hass).clear()
        world.down.clear()
        archive = AsyncMock(side_effect=ExtractorError("HTTP 503"))
        with patch.object(snapshot_months, "_archived_card_from_github", archive):
            freezer.tick(timedelta(days=1))
            await world.tick()
        assert archive.await_count and world.closed() != right
        _monthly_snapshots(hass).update(kept)
        freezer.tick(timedelta(days=1))
        await world.tick()
    assert world.closed() == right


@pytest.mark.parametrize("curves", ["in the store", "lost", "last year's"])
@pytest.mark.parametrize("home", list(_HOMES))
async def test_a_month_on_its_curve_is_never_written_without_it(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any], home: str, curves: str
) -> None:
    """After a restart the curve is read back from the store, lost with it and
    not to be had again, or, the new year's not published, last year's."""
    freezer.move_to(NOW)
    world = _World(hass, data, home)
    with world.up():
        right = await world.written_right()
        world.imports.clear()
        world.down |= {"load", "solar"}
        if curves == "lost":
            world.lose_curves()
        if curves == "last year's":
            freezer.move_to("2027-01-05 12:00:00+01:00")
        coordinator = await world.start()
        for _ in range(3):
            freezer.tick(timedelta(days=1))
            await world.tick()
        assert world.written() == []
        # Nor taken for written: had it still to be, it is on what is held.
        coordinator._price_history.clear()
        freezer.tick(timedelta(days=1))
        await world.tick()
    assert bool(world.written()) is (curves != "lost")
    assert world.closed() == right


@pytest.mark.parametrize(
    ("settings", "window", "marked"),
    [
        ({}, (), set(QUARTER)),
        # A window that ends before the watch: August on are not the call's.
        ({}, (date(2026, 7, 1), date(2026, 8, 1)), {"2026-07"}),
        # Only a part of July is.
        ({}, (date(2026, 7, 10),), {"2026-08", "2026-09"}),
        # Signed in July: the check never writes the month it was signed in.
        ({"contract_start_date": "2026-07-10"}, (), {"2026-08", "2026-09"}),
        # Nor an earlier contract's.
        (
            {
                "contract_start_date": "2026-08-01",
                "ytd_from_contract_start": False,
                "previous_contracts": [
                    {
                        "until": "2026-08-01",
                        "data": dict(
                            _keyed_bolt(
                                contract_start_date="2026-07-01",
                                ytd_from_contract_start=True,
                            ).data
                        ),
                    }
                ],
            },
            (),
            {"2026-08", "2026-09"},
        ),
    ],
)
async def test_only_whole_months_on_the_present_terms_are_left_to_the_check(
    hass: HomeAssistant,
    freezer: Any,
    data: dict[str, Any],
    settings: dict[str, Any],
    window: tuple[date, ...],
    marked: set[str],
) -> None:
    freezer.move_to(NOW)
    world = _World(hass, data, **settings)
    with world.up():
        world.down.add("load")
        coordinator = await world.start()
        await bf.backfill_range(hass, world.entry, *window)
        assert set(coordinator._price_history) == marked
        assert coordinator._price_history_since == date(2026, 10, 1)
        world.down.clear()
        world.imports.clear()
        freezer.tick(timedelta(days=1))
        await world.tick()
    assert set(world.written()) == marked


async def test_an_edit_leaves_them_as_they_are(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any]
) -> None:
    """Edited since, the entry no longer has the terms they were priced on."""
    freezer.move_to(NOW)
    world = _World(hass, data)
    with world.up():
        world.down.add("load")
        await world.start()
        await bf.backfill_range(hass, world.entry)
        hass.config_entries.async_update_entry(
            world.entry, data={**world.entry.data, "dso": "fluvius_west"}
        )
        world.down.clear()
        world.imports.clear()
        coordinator = await world.start()
        freezer.tick(timedelta(days=1))
        await world.tick()
    assert coordinator._price_history == {}
    assert coordinator._price_history_since == date(2026, 11, 1)
    assert world.imports == []


async def test_a_stop_before_the_rows_leaves_the_months_to_the_check(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any]
) -> None:
    """They are stored first: after a stop past the first row nothing else
    would tell them from months priced right."""
    freezer.move_to(NOW)
    world = _World(hass, data)
    with world.up():
        world.down.add("load")
        await world.start()
        with (
            patch(
                "homeassistant.components.recorder.statistics.async_import_statistics",
                side_effect=RuntimeError("stopped"),
            ),
            pytest.raises(RuntimeError, match="stopped"),
        ):
            await bf.backfill_range(hass, world.entry)
        coordinator = await world.start()
    assert set(coordinator._price_history) == set(QUARTER)


async def test_a_curve_that_lands_during_the_backfill_does_not_hide_its_months(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any]
) -> None:
    """Setup's tick downloads the profiles beside the backfill: one that fails
    for the run and comes through for the tick a moment later was not in what
    the run priced."""
    freezer.move_to(NOW)
    world = _World(hass, data)
    with world.up():
        world.down.add("load")
        coordinator = await world.start()

        async def lands(*_a: Any) -> None:
            world.down.clear()
            await coordinator._ensure_rlp_weights("wallonia")

        with patch.object(backfill_window, "ensure_year_sheets", lands):
            await bf.backfill_range(hass, world.entry)
    assert coordinator._rlp_weights
    assert set(coordinator._price_history) == set(QUARTER)


async def test_a_curve_the_check_alone_asks_for_and_misses(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any]
) -> None:
    """The write asks for it, so a month is written before it is known missing,
    and is not taken as done."""
    freezer.move_to(NOW)
    world = _World(hass, data)
    with world.up():
        world.down.add("load")
        await world.start()
        await bf.backfill_range(hass, world.entry)
        coordinator = await world.start()
        coordinator._rlp_failed_at = None
        world.imports.clear()
        assert await ph.settle_price_history(coordinator, dt_util.now().date()) == 0
    assert world.written() == ["2026-07"] * 2
    assert set(coordinator._price_history.values()) == {ph._no_curve(coordinator)}


async def test_months_left_by_a_backfill_outlive_a_card_no_longer_indexed(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any]
) -> None:
    """The check reads no card of a contract with nothing indexed for a year,
    but for these."""
    freezer.move_to(NOW)
    world = _World(hass, data, "eneco")
    with world.up():
        world.down.add("load")
        coordinator = await world.start()
        coordinator._priced = make_snapshot(energy=FixedRates(single=0.25))
        await bf.backfill_range(hass, world.entry)
        world.down.clear()
        world.imports.clear()
        freezer.tick(timedelta(days=1))
        await world.tick()
    assert sorted(world.written()) == sorted(QUARTER * 2)


@pytest.mark.parametrize(
    "settings",
    [
        # No day-ahead source: each month bills the card's printed figures.
        {"api_key": None},
        # Settled per quarter-hour, energy and feed-in; the load curve a
        # compensation entry spreads its net on prices nothing.
        {"quarter_hourly": True},
        {"quarter_hourly": True, "solar_regime": "compensation"},
    ],
)
async def test_a_home_priced_on_no_curve_leaves_nothing_to_the_check(
    hass: HomeAssistant, freezer: Any, data: dict[str, Any], settings: dict[str, Any]
) -> None:
    freezer.move_to(NOW)
    world = _World(hass, data, **settings)
    with world.up():
        world.down |= {"load", "solar"}
        coordinator = await world.start()
        await bf.backfill_if_missing(hass, world.entry)
    assert world.imports
    assert coordinator._price_history == {}
    assert coordinator._price_history_since is None


@pytest.mark.parametrize("index", [None, 0.12])
async def test_a_month_on_its_settled_index_lacks_no_curve(
    hass: HomeAssistant, index: float | None
) -> None:
    """Eneco Flex bills the month's load weighted mean until the next card
    prints it, and what that one prints from then on."""
    card = _eneco_card("power_flex", "2026-10")
    leg = _cohort_energy_from_archived(card)
    assert isinstance(leg, SpotMonthlyRates)
    entry = make_entry(**_HOMES["eneco"][1])
    coordinator = BePricesCoordinator(hass, entry)
    coordinator._snapshot = card
    coordinator._rlp_failed_at = dt_util.utcnow()
    billed = replace(card, energy=replace(leg, index_realised=index))
    assert ph.lacks_curve(entry, coordinator, billed) is (index is None)
