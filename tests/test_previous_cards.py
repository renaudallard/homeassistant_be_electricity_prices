"""The card of the month an earlier contract of the year ended in: kept from
one day's pricing to the next, over a restart and over the month's end, by the
entry alone."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    contract_periods,
    energy_meters,
    period_cards,
    snapshot_months,
)
from custom_components.be_electricity_prices.backfill_window import _stand_in_spans
from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.contract_periods import (
    PricedPeriods,
    keep_settled,
    periods_key,
    previous_periods,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.period_cards import (
    KeptCards,
    _kept_card,
    kept_cards_from_store,
    kept_cards_to_store,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS, bolt
from custom_components.be_electricity_prices.providers._rates import (
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
    InjectionRates,
    SupplierExtractor,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from custom_components.be_electricity_prices.snapshot_store import (
    evict_shared_caches,
)
from tests import fixture_text, make_entry, make_snapshot
from tests.harness import MockConfigEntry

pytestmark = pytest.mark.usefixtures("hass_storage")

_MEGA = ("mega", "mega_smart_flex", "wallonia")


def _card(month: str, rate: float, **fields: Any) -> SupplierSnapshot:
    first = date.fromisoformat(f"{month}-01")
    return make_snapshot(
        **{
            "supplier": "mega",
            "contract": "mega_smart_flex",
            "energy": FixedRates(single=rate),
            "valid_until": (first + timedelta(days=31)).replace(day=1)
            - timedelta(days=1),
            **fields,
        }
    )


_ESTIMATED = InjectionRates(current=0.05, formula="", month_indexed=True)
_PRINTED = InjectionRates(current=0.05, formula="")
_INDEXED = VariableRates(current=0.2, month_indexed=True)


class _World:
    """What the old supplier's site and the card archive answer, by month."""

    def __init__(self, live: str = "", row: str | None = None) -> None:
        self.live, self.row = live, row
        self.rates = {"2026-12": 0.19, "2027-01": 0.20, "2027-02": 0.25}
        self.kwh = 10.0
        self.fields: dict[str, Any] = {}
        # What the supplier's own past cards answer: nothing, "down" or a rate.
        self.settled: str | float | None = None
        self.asked: list[tuple[str, str]] = []

    def card(self, month: str) -> SupplierSnapshot:
        return _card(month, self.rates.get(month, 0.20), **self.fields)

    async def fetch(self, *_a: Any, **_k: Any) -> SupplierSnapshot:
        if self.live == "down":
            raise ExtractorError("network error fetching the card")
        if self.live == "gone":
            raise ExtractorError("HTTP 404 fetching the card")
        return self.card(self.live)

    async def past(self, _s: Any, _c: str, _r: str, month: date) -> Any:
        self.asked.append(("supplier", f"{month:%Y-%m}"))
        if self.settled == "down":
            raise ExtractorError("network error fetching the card")
        if not isinstance(self.settled, float):
            return None
        return _card(f"{month:%Y-%m}", self.settled)

    async def archive(self, _s: Any, _i: str, _c: str, _r: str, month: date) -> Any:
        name = f"{month:%Y-%m}"
        self.asked.append(("archive", name))
        if self.row in ("down", f"{name} down"):
            raise ExtractorError("network error fetching the row")
        row = self.row or "only none"
        if row.startswith("only") and row != f"only {name}":
            return None
        return ArchivedCard(self.card(name), read_by_ocr=False)

    async def daily(self, _h: Any, entity: str, start: date, end: date) -> Any:
        kwh = self.kwh / 2 if entity == "sensor.inj" else self.kwh
        return {start + timedelta(days=i): kwh for i in range((end - start).days + 1)}


@contextmanager
def _around(world: _World, *, past: bool = False) -> Iterator[SupplierExtractor]:
    mega = dataclasses.replace(
        EXTRACTORS["mega"],
        fetch=world.fetch,
        fetch_for_month=world.past if past else None,
        settle_month=None,
        probe=None,
    )
    with (
        patch.object(snapshot_months, "_archived_card_from_github", world.archive),
        patch.object(period_cards, "get_extractor", lambda _id: mega),
        patch.object(period_cards, "ensure_delivery_year_sheet", AsyncMock()),
        patch.object(energy_meters, "_recorder_daily_kwh", new=world.daily),
    ):
        yield mega


def _switched(
    hass: HomeAssistant,
    until: str,
    *,
    archive_on: bool = True,
    left: tuple[str, str] = _MEGA[:2],
    **extra: Any,
) -> MockConfigEntry:
    """An entry that left ``left`` on ``until``."""
    facts = {"consumption_kwh": "sensor.cons", "card_archive": archive_on, **extra}
    held = make_entry(supplier=left[0], contract=left[1], **facts).data
    entry = make_entry(
        previous_contracts=[{"until": until, "data": dict(held)}], **facts
    )
    entry.add_to_hass(hass)
    return entry


async def _restarted(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    hass.data.pop(DOMAIN, None)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    await coord.async_load_persistent()
    coord._set_snapshot(make_snapshot(energy=FixedRates(single=0.40)))
    return coord


async def _priced(hass: HomeAssistant, coord: Any) -> float:
    """The day's pricing of the earlier contracts, kept and stored as
    ``_price_previous`` does."""
    today = dt_util.now().date()
    periods = previous_periods(coord.entry.data, date(today.year, 1, 1), today)
    month = today.replace(day=1)
    rows = await contract_periods.price_previous_periods(
        hass, coord._session, coord, periods, month_start=month
    )
    key = periods_key(periods)
    kept = keep_settled(coord._previous_priced, key, rows)
    coord._previous_priced = PricedPeriods(key=key, day=today, month=month, rows=kept)
    await coord._save_persistent()
    assert kept[0].cost is not None
    return round(kept[0].cost, 2)


async def _over(
    hass: HomeAssistant,
    freezer: Any,
    entry: MockConfigEntry,
    days: Sequence[tuple[str, str, str | None]],
    world: _World | None = None,
) -> list[float]:
    """The cost on each of ``days``: the day, the month the supplier's site
    shows the card of and the archive's answer. Home Assistant restarts before
    each."""
    world = world or _World()
    seen = []
    with _around(world):
        for day, world.live, world.row in days:
            freezer.move_to(f"{day} 09:00:00+01:00")
            seen.append(await _priced(hass, await _restarted(hass, entry)))
    return seen


@pytest.mark.parametrize(
    ("archive_on", "rows"),
    [
        # The archive does not answer for a while, or once Home Assistant has
        # restarted on what it had read.
        (True, ["held", "down", "down", "held"]),
        (True, ["held", "held", "down", "down"]),
        # It never had January's, or this household does not ask it.
        (True, [None, None, None, None]),
        (False, ["held", "held", "held", "held"]),
    ],
)
async def test_the_month_a_contract_was_left_in_stays_on_its_own_card(
    hass: HomeAssistant, freezer: Any, archive_on: bool, rows: list[str | None]
) -> None:
    """From 1 February the supplier shows February's card, and January was
    billed on it until its own could be read, or for good."""
    days = [
        ("2027-01-31", "2027-01"),
        *((f"2027-02-0{d}", "2027-02") for d in (1, 2, 5)),
    ]
    plan = [(day, live, row) for (day, live), row in zip(days, rows, strict=True)]
    entry = _switched(hass, "2027-01-16", archive_on=archive_on)
    seen = await _over(hass, freezer, entry, plan)
    assert seen == [seen[0]] * 4
    # First priced in February it has nothing kept: January's where it is read,
    # else what the site shows.
    late = _switched(hass, "2027-01-16", archive_on=archive_on)
    alone = await _over(hass, freezer, late, plan[1:])
    assert [cost == seen[0] for cost in alone] == [
        archive_on and row == "held" for row in rows[1:]
    ]


async def test_a_site_showing_an_older_card_again_moves_no_price(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The guard against that was on the entry's own card alone."""
    january = [(f"2027-01-{day}", "2027-01", None) for day in (18, 24)]
    again = [(f"2027-01-{day}", "2026-12", None) for day in (20, 22)]
    away = [("2027-01-23", "down", "down")]
    entry = _switched(hass, "2027-01-16")
    seen = await _over(
        hass, freezer, entry, [january[0], *again, *away, january[1], *away]
    )
    assert seen == [seen[0]] * 6
    assert entry.runtime_data._previous_priced.rows[0].settled
    # December's is what there is until January's is up.
    late = _switched(hass, "2027-01-16")
    first, second, last = await _over(hass, freezer, late, [*again, january[1]])
    assert first == second != last == seen[0]
    # The archive had January's while the site was down.
    down = _switched(hass, "2027-01-16")
    plan = [("2027-01-18", "down", "held"), *again]
    assert await _over(hass, freezer, down, plan) == [seen[0]] * 3


async def test_a_card_still_shown_after_its_month_is_kept_for_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A supplier brings February's card out late: a contract first priced on
    2 February was billed January on its own card, and on February's from the
    day that was out."""
    entry = _switched(hass, "2027-01-16", archive_on=False)
    plan = [
        ("2027-02-02", "2027-01", None),
        ("2027-02-04", "2027-02", None),
        ("2027-06-04", "2027-06", None),
    ]
    seen = await _over(hass, freezer, entry, plan)
    assert seen == [seen[0]] * 3
    january = _switched(hass, "2027-01-16", archive_on=False)
    assert await _over(hass, freezer, january, [("2027-01-20", "2027-01", None)]) == [
        seen[0]
    ]


async def test_a_card_kept_is_not_a_price_kept(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Its peak reset, the meter's statistics corrected or the supplier's card
    put right in February still reach a contract left in January."""
    entry = _switched(
        hass,
        "2027-01-16",
        archive_on=False,
        region="flanders",
        dso="fluvius_antwerpen",
        capacity_mode="sensor",
    )
    world = _World()
    world.fields = {
        "dsos": {
            "fluvius_antwerpen": DsoOverlay(
                distribution_single=0.05, transport=0.0, capacity_eur_per_kw_year=52.0
            )
        }
    }
    peak = 8.0
    with (
        patch.object(BePricesCoordinator, "_billed_peak_kw", lambda _self: peak),
        patch.object(BePricesCoordinator, "_billed_peaks_by_month", lambda _self: {}),
    ):
        [high] = await _over(
            hass, freezer, entry, [("2027-01-31", "2027-01", None)], world
        )
        peak = 3.0
        [low] = await _over(
            hass, freezer, entry, [("2027-02-02", "2027-02", None)], world
        )
        # 5 kW less over 15 days of the year.
        assert high - low == pytest.approx(5 * 52.0 * 15 / 365, abs=0.02)
        world.kwh = 5.0
        [half] = await _over(
            hass, freezer, entry, [("2027-02-03", "2027-02", None)], world
        )
        assert half < low
        world.kwh = 10.0
        world.rates["2027-01"] = 0.10
        [right] = await _over(
            hass, freezer, entry, [("2027-02-04", "2027-01", None)], world
        )
        assert low - right == pytest.approx(150 * 0.10, rel=0.1)
        # And stays once February's is shown again.
        assert await _over(
            hass, freezer, entry, [("2027-02-05", "2027-02", None)], world
        ) == [right]


async def test_the_month_s_settled_card_goes_before_the_one_kept(
    hass: HomeAssistant, freezer: Any, hass_storage: dict[str, Any]
) -> None:
    """The card kept prints January's estimate. Filed as January's own it took
    the settled card's place after a schema bump or once the month cache was
    emptied, for a day or two each time."""
    entry = _switched(hass, "2027-01-16", archive_on=False)
    world = _World("2027-01")
    seen: list[float] = []
    with _around(world, past=True):
        freezer.move_to("2027-01-31 09:00:00+01:00")
        coord = await _restarted(hass, entry)
        estimate = await _priced(hass, coord)
        world.live, world.settled = "2027-02", 0.30
        for day, how in (
            ("01", ""),
            ("02", "bump"),
            ("03", ""),
            ("04", "evict"),
            ("05", "restart"),
        ):
            freezer.move_to(f"2027-02-{day} 09:00:00+01:00")
            if how == "evict":
                evict_shared_caches(hass, _MEGA, "mega")
            elif how:
                if how == "bump":
                    _age_schema(hass_storage)
                coord = await _restarted(hass, entry)
            seen.append(await _priced(hass, coord))
        assert seen == [seen[0]] * 5
        assert seen[0] - estimate == pytest.approx(150 * 0.10, rel=0.1)
        # Neither the settled card nor the site to be had after a restart: the
        # pricing on the settled one stands, and is asked for again.
        world.live = world.settled = "down"
        freezer.move_to("2027-02-06 09:00:00+01:00")
        coord = await _restarted(hass, entry)
        assert await _priced(hass, coord) == seen[0]
        found = await _found(hass, coord)
        assert found.read_failed and not found.stand_in
        assert found.raw == world.card("2027-01")


@pytest.mark.parametrize("row", ["down", "2027-01 down", "2027-02 down"])
async def test_an_earlier_month_not_read_keeps_the_pricing_on_its_own_card(
    hass: HomeAssistant, freezer: Any, row: str
) -> None:
    """Home Assistant back before the network is, in the month a contract of
    several was left in: its earlier months went to that month's card, and the
    pricing passed for settled until the next day. One of them read hid that
    another was not."""
    entry = _switched(hass, "2027-03-15")
    world = _World()
    world.rates["2027-03"] = 0.35
    plan = [
        ("2027-03-16", "2027-03", "held"),
        ("2027-03-17", "down", row),
        ("2027-03-18", "2027-03", "held"),
    ]
    settled = []
    seen = []
    for day in plan:
        seen += await _over(hass, freezer, entry, [day], world)
        coord = entry.runtime_data
        with _around(world):
            settled.append(not (await _found(hass, coord)).read_failed)
    assert seen == [seen[0]] * 3
    assert settled == [True, False, True]


async def test_the_other_months_stay_on_the_card_kept_too(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Nobody has any card of a contract held from January to 14 March: all of
    it was billed on March's, and on each newer one the site showed since."""
    entry = _switched(hass, "2027-03-15", archive_on=False)
    world = _World()
    world.rates |= {"2027-03": 0.35, "2027-04": 0.50, "2027-05": 0.10}
    plan = [
        ("2027-03-20", "2027-03", None),
        ("2027-04-01", "2027-04", None),
        ("2027-05-02", "2027-05", None),
    ]
    seen = await _over(hass, freezer, entry, plan, world)
    assert seen == [seen[0]] * 3


@pytest.mark.parametrize("archive_on", [False, True])
async def test_a_price_the_next_card_settles_is_not_held(
    hass: HomeAssistant, freezer: Any, archive_on: bool
) -> None:
    """Bolt's variable card prints the quarter before's price until the next
    quarter's card says what this one came to, and Bolt gives no past card. A
    contract left on 16 September stayed on the estimate for good."""
    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    october = dataclasses.replace(
        bolt.parse_snapshot("bolt_online", text, "flanders"), contract="bolt_variable"
    )
    september = dataclasses.replace(
        bolt.parse_snapshot(
            "bolt_variable",
            fixture_text("bolt_variable_impact_w.pdf", layout=True),
            "flanders",
        ),
        publication_label="september 2026",
    )
    shown = [september]

    async def archive(_s: Any, _i: str, _c: str, _r: str, month: date) -> Any:
        if month not in (date(2026, 8, 1), date(2026, 9, 1)):
            return None
        return ArchivedCard(september, False, captured_live=True)

    fetch = AsyncMock(side_effect=lambda *_a: shown[0])
    supplier = dataclasses.replace(EXTRACTORS["bolt"], fetch=fetch)
    facts: dict[str, Any] = {
        "region": "flanders",
        "dso": "fluvius_antwerpen",
        "contract_start_date": "2026-08-01",
        "ytd_from_contract_start": True,
    }

    def left() -> MockConfigEntry:
        return _switched(
            hass,
            "2026-09-16",
            archive_on=archive_on,
            left=("bolt", "bolt_variable"),
            **facts,
        )

    async def on(day: str, entry: MockConfigEntry) -> float:
        freezer.move_to(f"{day} 09:00:00+02:00")
        return await _priced(hass, await _restarted(hass, entry))

    with (
        _around(_World()),
        patch.object(snapshot_months, "_archived_card_from_github", archive),
        patch.object(period_cards, "get_extractor", lambda _id: supplier),
        patch.object(bolt, "_fetch_pdf_text", AsyncMock(return_value=("url", text))),
    ):
        entry = left()
        estimate = await on("2026-09-20", entry)
        assert entry.runtime_data._previous_cards
        shown[0] = october
        # As one that never read September's card is billed.
        assert await on("2026-10-02", entry) == await on("2026-10-02", left())
        settled = await on("2026-12-20", entry)
        assert settled > estimate + 10
        # And stays there where Bolt's site no longer has the contract.
        fetch.side_effect = ExtractorError("HTTP 404 fetching the card")
        assert await on("2026-12-21", entry) == settled


async def test_a_feed_in_settled_later_leaves_the_energy_price(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus Comfy prints its price and estimates its feed-in, which the next
    card states. The whole contract moved to that card for it."""
    world = _World()
    seen = {}
    for regime in ("none", "compensation", "injection"):
        entry = _switched(
            hass,
            "2027-01-16",
            archive_on=False,
            solar_regime=regime,
            injection_kwh="sensor.inj",
        )
        for day, live, current in (
            ("2027-01-31", "2027-01", 0.05),
            ("2027-02-02", "2027-02", 0.08),
        ):
            world.fields = {
                "injection": dataclasses.replace(_ESTIMATED, current=current)
            }
            [cost] = await _over(hass, freezer, entry, [(day, live, None)], world)
            seen[regime, live] = cost
    for regime in ("none", "compensation"):
        assert seen[regime, "2027-02"] == seen[regime, "2027-01"]
    # 5 kWh a day over 15 days, 3 cents more each.
    assert seen["injection", "2027-01"] - seen["injection", "2027-02"] == (
        pytest.approx(75 * 0.03, abs=0.01)
    )


@pytest.mark.parametrize("injection", [None, _ESTIMATED])
async def test_a_backfill_waits_for_what_a_later_card_settles(
    hass: HomeAssistant, freezer: Any, injection: InjectionRates | None
) -> None:
    """The site down on 2 February: hours on an estimate are left for a later
    run, as they were, and those on prices printed are not."""
    entry = _switched(hass, "2027-01-16", archive_on=False)
    world = _World()
    world.fields = {"injection": injection}
    await _over(hass, freezer, entry, [("2027-01-31", "2027-01", None)], world)
    world.live = "down"
    freezer.move_to("2027-02-02 09:00:00+01:00")
    with _around(world):
        coord = await _restarted(hass, entry)
        spans = await _stand_in_spans(
            hass,
            cast(ConfigEntry, entry),
            coord,
            date(2027, 1, 1),
            date(2027, 1, 15),
        )
    want = [(date(2027, 1, 1), date(2027, 1, 15), True)] if injection else []
    assert [(first, last, failed) for first, last, _why, failed in spans] == want


@pytest.mark.parametrize("fields", [{"injection": _ESTIMATED}, {"energy": _INDEXED}])
async def test_an_estimate_takes_no_settled_price_s_place(
    hass: HomeAssistant, freezer: Any, fields: dict[str, Any]
) -> None:
    """The site down, or without the contract, once February's card had said
    what January came to: the estimate of January's was billed again."""
    entry = _switched(
        hass,
        "2027-01-16",
        archive_on=False,
        solar_regime="injection",
        injection_kwh="sensor.inj",
    )
    world = _World()
    seen = []
    for day, live, rate in (
        ("2027-01-18", "2027-01", 0.05),
        ("2027-01-25", "down", 0.05),
        ("2027-02-02", "2027-02", 0.09),
        ("2027-02-03", "gone", 0.05),
        ("2027-02-04", "down", 0.05),
        ("2027-02-05", "gone", 0.05),
    ):
        world.fields = {
            name: dataclasses.replace(leg, current=rate) for name, leg in fields.items()
        }
        seen += await _over(hass, freezer, entry, [(day, live, None)], world)
        with _around(world):
            found = await _found(hass, entry.runtime_data)
        assert found.stand_in == (live in ("down", "gone"))
    assert seen[0] == seen[1] != seen[2]
    assert seen[2:] == [seen[2]] * 4


@pytest.mark.parametrize("live", ["down", "gone"])
@pytest.mark.parametrize("fields", [{"injection": _ESTIMATED}, {"energy": _INDEXED}])
async def test_an_older_card_of_the_archive_settles_no_feed_in(
    hass: HomeAssistant, freezer: Any, live: str, fields: dict[str, Any]
) -> None:
    """The archive has January's card alone of a contract left in March. Its
    feed-in took the place of March's, as if it were the next card's."""
    entry = _switched(hass, "2027-03-15")
    world = _World()
    world.fields = fields
    plan = [("2027-03-20", "2027-03", "only 2027-01")]
    await _over(hass, freezer, entry, plan, world)
    [march] = entry.runtime_data._previous_cards.values()
    world.live, world.row = live, "only 2027-01"
    world.fields = {
        name: dataclasses.replace(leg, current=0.03) for name, leg in fields.items()
    }
    freezer.move_to("2027-04-03 09:00:00+02:00")
    with _around(world):
        found = await _found(hass, await _restarted(hass, entry))
    # An energy price that follows an index is left to it, as it was.
    want = march.snapshot if "injection" in fields else world.card("2027-01")
    assert found.raw == want
    assert found.read_failed == (live == "down")


async def test_a_what_if_leaves_the_card_be(hass: HomeAssistant, freezer: Any) -> None:
    """Quoting panels moved the price of the energy too: the page took the
    card shown now where the sensor beside it stood on the one kept."""
    entry = _switched(hass, "2027-01-16", archive_on=False)
    world = _World()
    world.fields = {"injection": _ESTIMATED}
    plan = [("2027-01-31", "2027-01", None), ("2027-02-02", "2027-02", None)]
    await _over(hass, freezer, entry, plan, world)
    coord = entry.runtime_data
    [period] = previous_periods(entry.data, date(2027, 1, 1), date(2027, 2, 2))
    with _around(world):
        for overrides in ({}, {"solar_regime": "injection"}):
            found = await period_cards.period_card(
                hass, coord._session, coord, period, overrides
            )
            assert found.raw == world.card("2027-01")


async def test_the_credit_and_the_price_come_off_one_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Nobody has the card a contract was signed on: its welcome credit is
    read off the one that stands in, and moved with each newer one shown."""
    entry = _switched(
        hass, "2027-01-16", archive_on=False, contract_start_date="2026-11-10"
    )
    world = _World()
    seen = []
    for day, live, credit in (
        ("2027-01-20", "2027-01", 200.0),
        ("2027-02-02", "2027-02", 0.0),
        ("2027-03-02", "2027-03", 300.0),
    ):
        world.fields = {"welcome_credit_eur": credit}
        seen += await _over(hass, freezer, entry, [(day, live, None)], world)
    assert seen == [seen[0]] * 3
    bare = _switched(hass, "2027-01-16", archive_on=False)
    [full] = await _over(hass, freezer, bare, [("2027-01-20", "2027-01", None)])
    assert seen[0] < full


@pytest.mark.parametrize(
    ("kept", "shown", "want"),
    [
        ({}, {}, "kept"),
        ({}, "down", "kept"),
        ({}, "gone", "kept"),
        # An older parser read the card kept without its index, or as another
        # kind of price: billed on it, a month's own card came to nothing.
        (
            {"energy": VariableRates(current=0.2)},
            {"energy": VariableRates(current=0.2, quarter_indexed=True)},
            "shown",
        ),
        ({}, {"energy": VariableRates(current=0.2)}, "shown"),
        ({"energy": _INDEXED}, {"energy": _INDEXED}, "shown"),
        ({"energy": _INDEXED}, {"energy": VariableRates(current=0.3)}, "shown"),
        # Mega's Pro card of Flanders gives no formula.
        (
            {"energy": VariableRates(current=0.2, rlp_indexed=True)},
            {"energy": VariableRates(current=0.3, rlp_indexed=True)},
            "shown",
        ),
        # An estimate stands in for nothing where no card is shown.
        ({"energy": _INDEXED}, "down", None),
        ({"energy": VariableRates(current=0.2, rlp_indexed=True)}, "down", None),
        ({"energy": _INDEXED}, "gone", None),
        ({"injection": _ESTIMATED}, "down", None),
        ({"injection": _ESTIMATED}, "gone", None),
        ({"injection": _ESTIMATED}, {}, "kept"),
        ({"injection": _ESTIMATED}, {"injection": _ESTIMATED}, "feed-in"),
        ({"injection": _PRINTED}, {"injection": _ESTIMATED}, "feed-in"),
        ({"injection": _ESTIMATED}, {"injection": _PRINTED}, "feed-in"),
        ({"injection": _PRINTED}, {"injection": _PRINTED}, "kept"),
    ],
)
async def test_the_card_kept_once_its_month_is_over(
    hass: HomeAssistant,
    freezer: Any,
    kept: dict[str, Any],
    shown: dict[str, Any] | str,
    want: str | None,
) -> None:
    entry = _switched(hass, "2027-01-16", archive_on=False)
    world = _World("2027-01")
    with _around(world):
        world.fields = kept
        freezer.move_to("2027-01-20 09:00:00+01:00")
        coord = await _restarted(hass, entry)
        await _found(hass, coord)
        january = world.card("2027-01")
        freezer.move_to("2027-02-02 09:00:00+01:00")
        world.live = shown if isinstance(shown, str) else "2027-02"
        world.fields = {} if isinstance(shown, str) else dict(shown)
        if world.fields.get("injection"):
            world.fields["injection"] = dataclasses.replace(
                world.fields["injection"], current=0.09
            )
        february = world.card("2027-02")
        found = await _found(hass, coord)
    assert found.stand_in == (want is None)
    assert found.read_failed == (shown == "down")
    cards = {
        "kept": january,
        "shown": february,
        "feed-in": dataclasses.replace(january, injection=february.injection),
    }
    if want is not None:
        assert found.raw == cards[want]


async def test_a_card_kept_writes_the_store_no_more_often(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Each tick saves what has changed, and the time the card was written
    under changed with every one."""
    entry = _switched(hass, "2027-01-16", archive_on=False)
    [_] = await _over(hass, freezer, entry, [("2027-01-20", "2027-01", None)])
    coord = entry.runtime_data
    assert coord._previous_cards
    with patch.object(coord._store, "async_save", AsyncMock()) as save:
        for hour in range(10, 13):
            freezer.move_to(f"2027-01-20 {hour}:00:00+01:00")
            await coord._save_persistent()
        assert not save.await_count
        coord._previous_cards.clear()
        await coord._save_persistent()
        assert save.await_count == 1


@pytest.mark.parametrize("archive_on", [True, False])
async def test_a_card_without_the_network_area_is_not_kept(
    hass: HomeAssistant, freezer: Any, archive_on: bool
) -> None:
    """The days are billed nothing on it. February's prints the area."""
    entry = _switched(hass, "2027-01-16", archive_on=archive_on)
    world = _World()
    with_area, world.fields = world.fields, {"dsos": {}}
    [nothing] = await _over(
        hass, freezer, entry, [("2027-01-20", "2027-01", None)], world
    )
    assert not entry.runtime_data._previous_cards
    world.fields = with_area
    [billed] = await _over(
        hass, freezer, entry, [("2027-02-02", "2027-02", None)], world
    )
    assert billed > nothing == 0.0


def _age_schema(blob: Any) -> None:
    """Every stored card as the release before wrote it."""
    if isinstance(blob, dict):
        if isinstance(blob.get("_schema_version"), int):
            blob["_schema_version"] -= 1
        for value in blob.values():
            _age_schema(value)
    elif isinstance(blob, list):
        for value in blob:
            _age_schema(value)


async def _found(hass: HomeAssistant, coord: Any) -> period_cards.PeriodCard:
    today = dt_util.now().date()
    [period] = previous_periods(coord.entry.data, date(today.year, 1, 1), today)
    return await period_cards.period_card(hass, coord._session, coord, period)


@pytest.mark.parametrize("past", [False, True])
@pytest.mark.parametrize("archive_on", [False, True])
@pytest.mark.parametrize("live", ["2027-01", "2027-02"])
async def test_another_entry_on_the_contract_never_sees_the_card_kept(
    hass: HomeAssistant, freezer: Any, live: str, archive_on: bool, past: bool
) -> None:
    """The month cache is every entry's. The card one of them kept, filed
    there, billed another's January on February's for good, and its restored
    rows made that entry ask for its whole year again."""

    async def january(earlier: bool) -> tuple[Any, ...]:
        hass.data.pop(DOMAIN, None)
        world = _World(live)
        other = make_entry(
            supplier="mega", contract="mega_smart_flex", card_archive=archive_on
        )
        other.add_to_hass(hass)
        read = []
        with _around(world, past=past) as mega:
            freezer.move_to("2027-01-31 18:00:00+01:00")
            left = _switched(hass, "2027-01-16", archive_on=archive_on)
            mine = await _restarted(hass, left)
            if earlier:
                await _priced(hass, mine)
            for day, world.settled in (
                ("02-01", None),
                ("02-03", 0.30),
                ("03-10", 0.30),
            ):
                freezer.move_to(f"2027-{day} 09:00:00+01:00")
                world.live = f"2027-{day[:2]}"
                world.asked.clear()
                if earlier:
                    await _priced(hass, mine)
                    assert mine._previous_cards
                row = await snapshot_months.month_row(
                    hass,
                    mine._session,
                    mega,
                    *_MEGA[1:],
                    date(2027, 1, 1),
                    cast(ConfigEntry, other),
                )
                read.append((row, sorted(world.asked)))
        return tuple(read)

    alone = await january(False)
    assert await january(True) == alone


async def test_a_card_first_read_off_the_archive_is_kept_as_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Ecofix's cards are page images, read by the archive alone: the days
    stay named as read by OCR once the card is the one kept."""
    entry = _switched(hass, "2027-01-16")
    world = _World("2027-01")
    freezer.move_to("2027-01-20 09:00:00+01:00")
    unreadable = ExtractorError("network error fetching the card")
    with (
        _around(world),
        patch.object(
            period_cards,
            "card_for_unreadable_month",
            AsyncMock(
                return_value=ArchivedCard(
                    world.card("2027-01"), True, schema_version=100
                )
            ),
        ),
    ):
        world.live = "down"
        coord = await _restarted(hass, entry)
        assert (await _found(hass, coord)).read_by_ocr
        await coord._save_persistent()
        freezer.move_to("2027-01-21 09:00:00+01:00")
        coord = await _restarted(hass, entry)
        with patch.object(
            period_cards, "card_for_unreadable_month", side_effect=unreadable
        ):
            found = await _found(hass, coord)
    assert found.read_by_ocr and found.read_failed
    assert found.raw == world.card("2027-01")
    [row] = coord._previous_cards.values()
    assert row.schema_version == 100


async def test_with_a_card_kept_no_older_one_is_looked_for(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The archive's of December would be asked for month by month, and name
    the days as billed on it."""
    entry = _switched(hass, "2027-01-16")
    world = _World("2027-01")
    freezer.move_to("2027-01-20 09:00:00+01:00")
    with _around(world):
        coord = await _restarted(hass, entry)
        await _found(hass, coord)
        for day, world.live in (("01-21", "down"), ("02-02", "down")):
            freezer.move_to(f"2027-{day} 09:00:00+01:00")
            world.row = None
            world.asked.clear()
            found = await _found(hass, coord)
            assert found.raw == world.card("2027-01")
            assert not found.stand_in and found.older is None
            assert found.read_failed
            assert ("archive", "2026-12") not in world.asked


_JANUARY = _card("2027-01", 0.20)
_FEBRUARY = _card("2027-02", 0.25)
_QUARTER = _card("2027-03", 0.20)
_UNDATED = _card("2027-01", 0.21, valid_until=None)
_AHEAD = _card("2027-02", 0.25, valid_until=None, publication_label="februari 2027")


@pytest.mark.parametrize(
    ("day", "held", "found", "failed", "want"),
    [
        # January's own is kept, and a reissue of it takes its place.
        ("2027-01-20", None, _JANUARY, False, "found"),
        ("2027-01-20", _card("2027-01", 0.30), _JANUARY, False, "found"),
        ("2027-01-20", _JANUARY, _UNDATED, False, "found"),
        # December's, February's put up early, and none at all do not.
        ("2027-01-20", _JANUARY, _card("2026-12", 0.19), False, "held"),
        ("2027-01-31", _JANUARY, _FEBRUARY, False, "held"),
        ("2027-01-31", _JANUARY, _AHEAD, False, "held"),
        ("2027-01-31", None, _AHEAD, False, None),
        ("2027-01-20", _JANUARY, None, True, "held"),
        ("2027-01-20", _JANUARY, None, False, "held"),
        # Nor does the archive's copy where the supplier did not answer.
        ("2027-01-20", _JANUARY, _card("2027-01", 0.22), True, "held"),
        ("2027-01-20", None, _JANUARY, True, "found"),
        # A quarter's card, and one that names no month, are January's while
        # it runs.
        ("2027-01-20", None, _QUARTER, False, "found"),
        ("2027-01-20", _QUARTER, _card("2027-03", 0.22), False, "found"),
        ("2027-01-20", _UNDATED, _QUARTER, False, "found"),
        # Ecopower's names the month its index settled.
        (
            "2027-01-20",
            None,
            _card("2026-12", 0.2, valid_until=None, publication_label="2026-12"),
            False,
            None,
        ),
        ("2027-01-20", None, _card("2026-12", 0.19), False, None),
        ("2027-01-20", None, None, True, None),
        # Once it is over, January's alone is.
        ("2027-02-02", None, _JANUARY, False, "found"),
        ("2027-02-02", _card("2027-01", 0.30), _JANUARY, False, "found"),
        ("2027-02-02", _JANUARY, _FEBRUARY, False, "held"),
        ("2027-02-02", _JANUARY, _UNDATED, False, "held"),
        ("2027-02-02", _JANUARY, None, True, "held"),
        # Or the quarter's kept, put right.
        ("2027-02-05", _QUARTER, _card("2027-03", 0.22), False, "found"),
        ("2027-04-02", _QUARTER, _card("2027-06", 0.40), False, "held"),
        ("2027-02-05", None, _QUARTER, False, None),
        # None without the network area, held or found.
        ("2027-01-20", None, _card("2027-01", 0.20, dsos={}), False, None),
        ("2027-01-20", _JANUARY, _card("2027-01", 0.20, dsos={}), False, "held"),
        ("2027-01-20", _card("2027-01", 0.20, dsos={}), _JANUARY, False, "found"),
        ("2027-02-02", None, _FEBRUARY, False, None),
        ("2027-02-02", None, _UNDATED, False, None),
    ],
)
def test_the_card_nearest_the_month_is_kept(
    freezer: Any,
    day: str,
    held: SupplierSnapshot | None,
    found: SupplierSnapshot | None,
    failed: bool,
    want: str | None,
) -> None:
    freezer.move_to(f"{day} 09:00:00+01:00")
    key = (*_MEGA, "2027-01")
    kept: KeptCards = {} if held is None else {key: ArchivedCard(held, True)}
    entry = make_entry(supplier="mega", contract="mega_smart_flex")
    got = _kept_card(
        kept,
        cast(ConfigEntry, entry),
        date(2027, 1, 1),
        day < "2027-02",
        None if found is None else ArchivedCard(found, False),
        failed,
    )
    want_card = {"held": held, "found": found, None: None}[want]
    assert (got and got.snapshot) == want_card
    assert got is None or got.read_by_ocr == (want == "held")
    assert kept == ({} if got is None else {key: got})


@pytest.mark.parametrize(
    ("zone", "at"),
    [
        # February in Belgium and January here, and the other way round.
        ("America/New_York", "2027-02-01 00:30:00+00:00"),
        ("Asia/Tokyo", "2027-01-31 16:00:00+00:00"),
    ],
)
async def test_the_month_is_belgium_s(
    hass: HomeAssistant, freezer: Any, zone: str, at: str
) -> None:
    """A card names no zone and bills from midnight in Belgium."""
    await hass.config.async_set_time_zone(zone)
    freezer.move_to("2027-01-20 12:00:00+00:00")
    entry = _switched(hass, "2027-01-16", archive_on=False)
    world = _World("2027-01")
    world.fields = {"valid_until": None}
    with _around(world):
        coord = await _restarted(hass, entry)
        before = await _priced(hass, coord)
        freezer.move_to(at)
        world.rates["2027-01"] = 0.10
        hass.data.pop(DOMAIN, None)
        after = await _priced(hass, coord)
    # Undated, it is January's while January runs in Belgium and no longer.
    assert (after == before) == (zone == "America/New_York")


async def test_a_damaged_store_gives_no_card(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to("2027-01-20 09:00:00+01:00")
    key = (*_MEGA, "2027-01")
    kept: KeptCards = {
        key: ArchivedCard(_JANUARY, True, schema_version=100),
        (*_MEGA, "2025-12"): ArchivedCard(_JANUARY, False),
    }
    stored = json.loads(json.dumps(kept_cards_to_store(kept)))
    name = "/".join(key)
    assert list(stored) == [name]
    assert kept_cards_from_store(stored) == {key: kept[key]}
    good = stored[name]
    blob: Any
    for blob in (
        None,
        [],
        "x",
        {"mega/2027-01": good},
        {"a/b/c/d": good},
        {name: None},
        {name: []},
        {name: {}},
        {name: {**good, "energy": None}},
        {name: {**good, "_schema_version": 1}},
        {name: {**good, "_schema_version": None}},
    ):
        assert kept_cards_from_store(blob) == {}, blob
    # One that does not read back takes no other along.
    assert list(kept_cards_from_store({"a/b/c/d": 1, **stored})) == [key]
    # Nor the entry: it loads without.
    entry = _switched(hass, "2027-01-16")
    coord = await _restarted(hass, entry)
    assert coord._previous_cards == {}
