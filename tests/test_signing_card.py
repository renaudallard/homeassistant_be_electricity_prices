"""The signing card read by the day the contract was signed (signing_card.py)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import cohort
from custom_components.be_electricity_prices.const import (
    CONF_SIGNED_ON_CARD_DATE,
    CONF_TARIFF_CARD_DATE,
    DOMAIN,
)
from custom_components.be_electricity_prices.period_cards import PeriodCard
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.providers.base import ExtractorError
from custom_components.be_electricity_prices.signing_card import (
    cached_signing_card,
    restore_signing_rows,
    signing_card_cached,
    signing_card_failed,
    signing_day_card,
    signing_rows_to_store,
)
from custom_components.be_electricity_prices.signing_month import signing_day_of
from custom_components.be_electricity_prices.snapshot_codec import (
    _SNAPSHOT_SCHEMA_VERSION,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_store import (
    _monthly_snapshots,
    recall_monthly_rows,
)
from tests import make_entry, make_snapshot, make_stub_extractor
from tests.harness import MockConfigEntry

MARCH = date(2026, 3, 1)
FIRST = make_snapshot(
    supplier="bolt", contract="bolt_fix", energy=FixedRates(single=0.1298)
)
REISSUE = make_snapshot(
    supplier="bolt", contract="bolt_fix", energy=FixedRates(single=0.1561)
)


def _extractor(on_day: Any = None) -> Any:
    return replace(
        make_stub_extractor(extractor_id="bolt"),
        fetch_for_month=AsyncMock(return_value=FIRST),
        fetch_on_day=on_day,
    )


def _entry(day: str | None = "2026-03-20", *, signed: bool = True, **extra: Any) -> Any:
    data: dict[str, Any] = {
        "supplier": "bolt",
        "contract": "bolt_fix",
        "region": "wallonia",
        "dso": "ores",
        "meter": "mono",
        **extra,
    }
    if day is not None:
        data[CONF_TARIFF_CARD_DATE] = day
    if signed:
        data[CONF_SIGNED_ON_CARD_DATE] = True
    return MockConfigEntry(domain=DOMAIN, data=data)


def _began(start: str, day: str | None = None) -> Any:
    """An entry that types when its supply began and not the day it signed."""
    return _entry(day, signed=False, contract_start_date=start)


async def _day_card(hass: HomeAssistant, extractor: Any, entry: Any, **kw: Any) -> Any:
    return await signing_day_card(
        hass, MagicMock(), extractor, "bolt_fix", "wallonia", MARCH, entry, **kw
    )


def test_the_day_signed_is_the_one_typed_or_the_start_of_supply() -> None:
    """The tariff card date has always been any day of its month: its day is
    the signing day only where the household says so. Where it does not, the
    day its supply began is the last it can have signed on."""
    signed = _entry("2026-03-20", contract_start_date="2026-03-05")
    assert signing_day_of(signed.data) == date(2026, 3, 20)
    began = _began("2026-03-05", "2026-03-20")
    assert signing_day_of(began.data) == date(2026, 3, 5)
    assert signing_day_of(_entry(signed=False).data) is None
    assert signing_day_of({CONF_SIGNED_ON_CARD_DATE: True}) is None


@pytest.mark.parametrize(
    ("entry", "billed"),
    [
        (_began("2026-03-01"), FIRST),
        (_began("2026-03-13", "2026-03-31"), FIRST),
        (_began("2026-03-14"), REISSUE),
        (_entry("2026-03-14", contract_start_date="2026-03-01"), REISSUE),
        (_entry("2026-03-13", contract_start_date="2026-04-01"), FIRST),
        (_began("2026-04-01", "2026-03-01"), REISSUE),
    ],
    ids=[
        "began on the 1st",
        "began on the first card's last day",
        "began on the reissue's day",
        "signed after moving in",
        "signed on the first card for April",
        "began in April, on March's card",
    ],
)
async def test_a_card_issued_after_supply_began_is_not_the_one_signed(
    hass: HomeAssistant, freezer: Any, entry: Any, billed: Any
) -> None:
    """Without the day it signed, a supply that began on 1 March was billed the
    month's card, which came out on the 14th. The month's stands for a supply
    that began in a later month: nothing says on which of them it signed."""
    freezer.move_to("2026-12-10 12:00:00+01:00")

    async def on_day(*args: Any) -> Any:
        return FIRST if args[-1] < date(2026, 3, 14) else REISSUE

    with patch.object(cohort, "month_card", AsyncMock(return_value=REISSUE)):
        legs = await cohort._cohort_legs(
            hass,
            MagicMock(),
            _extractor(on_day),
            "bolt_fix",
            "wallonia",
            entry,
            make_snapshot(energy=FixedRates(single=0.2)),
        )
    assert legs.energy == billed.energy


@pytest.mark.parametrize(
    ("entry", "contract"),
    [
        (_entry(signed=False), "bolt_fix"),
        (_entry(), "bolt_plenty_fix"),
        (_entry("2026-12-02"), "bolt_fix"),
        (_began("2026-12-02", "2026-12-02"), "bolt_fix"),
        (_began("2026-04-01", "2026-03-20"), "bolt_fix"),
        (_began("2025-03-20", "2026-03-20"), "bolt_fix"),
    ],
    ids=[
        "box not ticked",
        "another contract",
        "running month",
        "began in the running month",
        "began the month after",
        "renewed on that month's card",
    ],
)
async def test_no_day_is_read_where_none_picks_the_card(
    hass: HomeAssistant, freezer: Any, entry: Any, contract: str
) -> None:
    """No day named, a contract that is not the entry's own (a candidate on
    the comparison page), a day in the running month, whose card is the
    current one, or a supply that began in another month than the card's:
    nothing is read by the day."""
    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=REISSUE)
    start = date(2026, 12, 1) if "12-02" in entry.data[CONF_TARIFF_CARD_DATE] else MARCH
    got = await signing_day_card(
        hass, MagicMock(), _extractor(on_day), contract, "wallonia", start, entry
    )
    assert got is None
    on_day.assert_not_called()


async def test_the_day_s_card_is_read_once(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=REISSUE)
    extractor, entry = _extractor(on_day), _entry()
    first = await _day_card(hass, extractor, entry)
    again = await _day_card(hass, extractor, entry)
    assert first is not None and again is not None
    assert first.energy == again.energy == REISSUE.energy
    on_day.assert_awaited_once()
    assert on_day.await_args is not None
    assert on_day.await_args.args[1:] == ("bolt_fix", "wallonia", date(2026, 3, 20))
    assert signing_card_cached(hass, extractor, "bolt_fix", "wallonia", MARCH, entry)
    held = cached_signing_card(hass, extractor, "bolt_fix", "wallonia", MARCH, entry)
    assert held is REISSUE


async def test_a_month_with_one_card_answers_none(
    hass: HomeAssistant, freezer: Any
) -> None:
    """None from the supplier is a month with one card: the month's own card
    stands, and the answer is kept rather than asked again."""
    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=None)
    extractor, entry = _extractor(on_day), _entry()
    assert await _day_card(hass, extractor, entry) is None
    assert await _day_card(hass, extractor, entry) is None
    on_day.assert_awaited_once()
    assert not signing_card_failed(
        hass, extractor, "bolt_fix", "wallonia", MARCH, entry
    )


@pytest.mark.parametrize("first", [FIRST, None], ids=["a card", "one card a month"])
async def test_the_refresh_action_asks_for_the_day_again(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch, first: Any
) -> None:
    """A day read wrong, or found to have no card of its own, was kept until
    the snapshot schema moved, the refresh action included. What is held bills
    until the answer is in, over a failed read and a restart too."""
    from custom_components.be_electricity_prices import signing_card

    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=first)
    extractor, entry = _extractor(on_day), _entry()
    monkeypatch.setitem(signing_card.EXTRACTORS, "bolt", extractor)
    where = ("bolt", "bolt_fix", "wallonia")
    held = await _day_card(hass, extractor, entry)
    recall_monthly_rows(hass, where)
    assert await _day_card(hass, extractor, entry, cached_only=True) == held
    on_day.assert_awaited_once()
    on_day.side_effect = ExtractorError("network error fetching x: timeout")
    assert await _day_card(hass, extractor, entry) == held
    assert await _day_card(hass, extractor, entry) == held
    assert on_day.await_count == 2

    # Restarted before the next read: a card comes back to be asked again, and
    # the marker of a month with one card, which holds no date, not at all.
    rows = signing_rows_to_store(hass, *where, entry)
    assert list(rows) == ([] if first is None else ["2026-03-20"])
    _monthly_snapshots(hass).clear()
    restore_signing_rows(hass, *where, rows)
    freezer.move_to("2026-12-10 12:31:00+01:00")
    on_day.side_effect = None
    on_day.return_value = REISSUE
    got = await _day_card(hass, extractor, entry)
    assert got is not None and got.energy == REISSUE.energy
    assert await _day_card(hass, extractor, entry) is not None
    assert on_day.await_count == 3


async def test_a_failed_read_falls_back_and_is_reported(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A read that failed leaves the month's card to price the contract, is
    not asked again inside the failure marker, and says it failed, so the
    backfill leaves the window for a later run."""
    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(side_effect=ExtractorError("network error fetching x: timeout"))
    extractor, entry = _extractor(on_day), _entry()
    assert await _day_card(hass, extractor, entry) is None
    assert await _day_card(hass, extractor, entry) is None
    on_day.assert_awaited_once()
    assert signing_card_failed(hass, extractor, "bolt_fix", "wallonia", MARCH, entry)
    freezer.move_to("2026-12-10 12:31:00+01:00")
    on_day.side_effect = None
    on_day.return_value = REISSUE
    assert await _day_card(hass, extractor, entry) is not None
    assert not signing_card_failed(
        hass, extractor, "bolt_fix", "wallonia", MARCH, entry
    )


@pytest.mark.parametrize("ticked", [True, False], ids=["the box", "a start date"])
async def test_the_backfill_gives_up_a_day_that_keeps_failing(
    hass: HomeAssistant, freezer: Any, ticked: bool
) -> None:
    """A product Mega's listing dropped fails for good, and a new entry had no
    price history for as long. Twelve hours of failures leave the day to the
    month's card there, for as long as it fails. Two outages a night apart do
    not add up to that, the refresh service does not begin them again, and every
    other reader is told for as long as the day fails."""
    on_day = AsyncMock(side_effect=ExtractorError("Mega: could not look for the card"))
    extractor = _extractor(on_day)
    entry = _entry() if ticked else _began("2026-03-20")
    where = ("bolt_fix", "wallonia", MARCH, entry)

    async def given_up_at(when: str) -> bool:
        freezer.move_to(f"2026-12-{when}:00+01:00")
        assert await _day_card(hass, extractor, entry) is None
        assert signing_card_failed(hass, extractor, *where)
        return not signing_card_failed(hass, extractor, *where, give_up=True)

    assert not await given_up_at("10 12:00")
    assert not await given_up_at("11 12:00")
    assert not await given_up_at("11 20:00")
    recall_monthly_rows(hass, ("bolt", "bolt_fix", "wallonia"))
    assert await given_up_at("12 00:00")
    assert await given_up_at("14 00:00")
    assert on_day.await_count == 5

    # Read at last, it prices the contract, and a later failure counts anew.
    freezer.move_to("2026-12-14 01:00:00+01:00")
    on_day.side_effect, on_day.return_value = None, REISSUE
    got = await _day_card(hass, extractor, entry)
    assert got is not None and got.energy == REISSUE.energy
    _monthly_snapshots(hass).clear()
    on_day.side_effect = ExtractorError("Mega: could not look for the card")
    assert not await given_up_at("14 02:00")


async def test_a_day_not_held_is_not_read_under_cached_only(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=REISSUE)
    extractor, entry = _extractor(on_day), _entry()
    assert await _day_card(hass, extractor, entry, cached_only=True) is None
    on_day.assert_not_called()
    assert not signing_card_cached(
        hass, extractor, "bolt_fix", "wallonia", MARCH, entry
    )


async def test_an_entry_without_the_box_takes_today_s_path(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The cohort reads the month's card exactly as it did, and the supplier
    is never asked by the day; with the box ticked it bills the day's."""
    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=REISSUE)
    extractor = _extractor(on_day)
    month = AsyncMock(return_value=FIRST)
    today = make_snapshot(
        supplier="bolt", contract="bolt_fix", energy=FixedRates(single=0.2)
    )
    with patch.object(cohort, "month_card", new=month):
        plain = await cohort._cohort_legs(
            hass,
            MagicMock(),
            extractor,
            "bolt_fix",
            "wallonia",
            _entry(signed=False),
            today,
        )
        signed = await cohort._cohort_legs(
            hass, MagicMock(), extractor, "bolt_fix", "wallonia", _entry(), today
        )
    assert plain.energy == FIRST.energy
    assert signed.energy == REISSUE.energy
    assert on_day.await_count == 1
    assert month.await_count == 1


async def test_the_day_s_row_is_kept_on_disk(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Written under its own key until the snapshot schema moves, the marker
    of a month with one card too; nothing for the running month."""
    from custom_components.be_electricity_prices import signing_card

    freezer.move_to("2026-12-10 12:00:00+01:00")
    extractor, entry = _extractor(AsyncMock(return_value=REISSUE)), _entry()
    monkeypatch.setitem(signing_card.EXTRACTORS, "bolt", extractor)
    await _day_card(hass, extractor, entry)
    rows = signing_rows_to_store(hass, "bolt", "bolt_fix", "wallonia", entry)
    assert list(rows) == ["2026-03-20"]
    cache = _monthly_snapshots(hass)
    cache.clear()
    assert restore_signing_rows(hass, "bolt", "bolt_fix", "wallonia", rows) == 1
    assert cache[("bolt", "bolt_fix", "wallonia", "2026-03-20")] == REISSUE

    cache.clear()
    absent = {
        "2026-03-20": {"_absent": True, "_schema_version": _SNAPSHOT_SCHEMA_VERSION}
    }
    assert restore_signing_rows(hass, "bolt", "bolt_fix", "wallonia", absent) == 1
    assert cache[("bolt", "bolt_fix", "wallonia", "2026-03-20")] is None
    assert signing_rows_to_store(hass, "bolt", "bolt_fix", "wallonia", entry) == absent

    cache.clear()
    stale = {
        "2026-03-20": {
            "_absent": True,
            "_schema_version": _SNAPSHOT_SCHEMA_VERSION - 1,
        },
        "2026-02-10": _snapshot_to_dict(
            REISSUE, dt_util.utcnow(), schema_version=_SNAPSHOT_SCHEMA_VERSION - 1
        ),
        "2026-12-02": _snapshot_to_dict(REISSUE, dt_util.utcnow()),
    }
    assert restore_signing_rows(hass, "bolt", "bolt_fix", "wallonia", stale) == 0
    assert not cache
    assert (
        signing_rows_to_store(
            hass, "bolt", "bolt_fix", "wallonia", _entry(signed=False)
        )
        == {}
    )


async def test_a_failed_day_read_holds_the_backfill_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The signing card prices every month of the window, so a day that could
    not be read just now leaves the whole window for a later run, as a month
    card that could not be read does."""
    from custom_components.be_electricity_prices import backfill_window, signing_card

    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(side_effect=ExtractorError("network error fetching x: timeout"))
    extractor = _extractor(on_day)
    entry = _entry()
    today = make_snapshot(
        supplier="bolt", contract="bolt_fix", energy=FixedRates(single=0.2)
    )
    with (
        patch.object(backfill_window, "get_extractor", return_value=extractor),
        patch.object(signing_card, "month_card", AsyncMock(return_value=FIRST)),
        patch.object(
            backfill_window, "_snapshot_for_month", AsyncMock(return_value=FIRST)
        ),
    ):
        spans = await backfill_window._months_not_read(
            hass, MagicMock(), entry, today, date(2026, 4, 1), date(2026, 4, 30)
        )
    assert [(s[0], s[1], s[3]) for s in spans] == [
        (date(2026, 4, 1), date(2026, 4, 30), True)
    ]
    assert "2026-03" in spans[0][2]


async def test_the_automatic_backfill_gives_up_an_earlier_contract_s_day_too(
    hass: HomeAssistant,
) -> None:
    """The window of a year with a switch asks for both contracts, and one
    that waited for good kept the retry running for the other as well."""
    from custom_components.be_electricity_prices import backfill_window

    held = {**_began("2026-03-20").data}
    entry = make_entry(previous_contracts=[{"until": "2026-07-01", "data": held}])
    card = make_snapshot()
    coord: Any = SimpleNamespace(_session=None, _snapshot=card)
    earlier: Any = SimpleNamespace(data=held)
    asked = AsyncMock(return_value=[])
    with (
        patch.object(
            backfill_window,
            "period_card",
            AsyncMock(return_value=PeriodCard(earlier, make_stub_extractor(), card)),
        ),
        patch.object(backfill_window, "_months_not_read", asked),
    ):
        for give_up in (True, False):
            await backfill_window._stand_in_spans(
                hass,
                entry,
                coord,
                date(2026, 1, 1),
                date(2026, 11, 30),
                give_up=give_up,
            )
    assert [(call.args[2], call.kwargs["give_up"]) for call in asked.mock_calls] == [
        (earlier, True),
        (entry, True),
        (earlier, False),
        (entry, False),
    ]


async def test_a_held_day_card_is_no_failure_whatever_the_month_s(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The day's card prices the contract, so a month card that failed just
    now does not hold the backfill window."""
    from custom_components.be_electricity_prices.snapshot_store import (
        _month_key,
        _monthly_failed_fetches,
    )

    freezer.move_to("2026-12-10 12:00:00+01:00")
    extractor, entry = _extractor(AsyncMock(return_value=REISSUE)), _entry()
    _monthly_failed_fetches(hass)[_month_key("bolt", "bolt_fix", "wallonia", MARCH)] = (
        dt_util.utcnow()
    )
    assert signing_card_failed(hass, extractor, "bolt_fix", "wallonia", MARCH, entry)
    await _day_card(hass, extractor, entry)
    assert not signing_card_failed(
        hass, extractor, "bolt_fix", "wallonia", MARCH, entry
    )


async def test_a_day_card_read_after_the_first_year_closed_prices_it_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The closed first year a lump is held to is kept until a card it was
    priced on moves, and the day's card is one of them."""

    from custom_components.be_electricity_prices import first_year

    freezer.move_to("2027-06-10 12:00:00+02:00")
    extractor, entry = _extractor(AsyncMock(return_value=REISSUE)), _entry()
    entry.runtime_data = SimpleNamespace(_first_year_memo={})
    walked = AsyncMock(side_effect=[171.0, 172.0])

    async def charges() -> float | None:
        return await first_year.first_year_charges(
            hass,
            MagicMock(),
            extractor,
            FIRST,
            entry,
            date(2026, 4, 1),
            date(2027, 3, 31),
        )

    with patch.object(first_year, "_walked_charges", walked):
        assert await charges() == 171.0
        assert await charges() == 171.0
        await _day_card(hass, extractor, entry)
        assert await charges() == 172.0
    assert walked.await_count == 2


@pytest.mark.parametrize(
    ("entry", "day"),
    [(_entry(), "2026-03-20"), (_began("2026-03-05"), "2026-03-05")],
    ids=["day signed", "start of supply"],
)
async def test_the_coordinator_keeps_the_day_s_card_across_a_restart(
    hass: HomeAssistant,
    freezer: Any,
    monkeypatch: pytest.MonkeyPatch,
    entry: Any,
    day: str,
) -> None:
    """Saved under ``signing_cards`` beside the month cards and restored on
    load, so a restart reads none of the supplier's PDFs again."""
    from custom_components.be_electricity_prices import signing_card
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    freezer.move_to("2026-12-10 12:00:00+01:00")
    extractor = _extractor(AsyncMock(return_value=REISSUE))
    monkeypatch.setitem(signing_card.EXTRACTORS, "bolt", extractor)
    entry.add_to_hass(hass)
    await _day_card(hass, extractor, entry)
    coord = BePricesCoordinator(hass, entry)
    saved: dict[str, Any] = {}

    async def save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=save):
        await coord._save_persistent()
    assert list(saved["signing_cards"]) == [day]

    cache = _monthly_snapshots(hass)
    cache.clear()
    restored = BePricesCoordinator(hass, entry)
    with patch.object(restored._store, "async_load", AsyncMock(return_value=saved)):
        await restored.async_load_persistent()
    assert cache[("bolt", "bolt_fix", "wallonia", day)] == REISSUE


@pytest.mark.parametrize(
    "entry", [_entry(), _began("2026-03-20")], ids=["day signed", "start of supply"]
)
async def test_setup_s_first_tick_reads_no_day_and_the_next_one_prices_it(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch, entry: Any
) -> None:
    """Setup waits on the first tick, and finding a day's card can mean
    reading several of the supplier's PDFs: that tick prices the month's
    card, the day is read in the background and priced again once it is in,
    and the tick after prices the day's card, which the tick's direct-debit
    question reads too."""
    from custom_components.be_electricity_prices import coordinator_tick
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    freezer.move_to("2026-12-10 12:00:00+01:00")
    on_day = AsyncMock(return_value=REISSUE)
    monkeypatch.setitem(
        EXTRACTORS, "bolt", replace(EXTRACTORS["bolt"], fetch_on_day=on_day)
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="bolt", contract="bolt_fix", energy=FixedRates(single=0.2)
    )
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._price_previous = AsyncMock()  # type: ignore[method-assign]
    reprice = AsyncMock()
    coord.async_request_reprice = reprice  # type: ignore[method-assign]
    scheduled: list[Any] = []

    def background(_hass: Any, job: Any, name: str, **_kw: Any) -> None:
        if "signing_day" in name:
            scheduled.append(job)
        else:
            job.close()

    read = MagicMock(wraps=coordinator_tick.billed_signing_card)
    with (
        patch.object(cohort, "month_card", AsyncMock(return_value=FIRST)),
        patch.object(entry, "async_create_background_task", side_effect=background),
        patch.object(coordinator_tick, "billed_signing_card", read),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs._compute_projected_year_cost",
            AsyncMock(return_value=None),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        await coord._update_body()
        assert coord._priced is not None
        assert coord._priced.energy == FIRST.energy
        on_day.assert_not_called()
        assert len(scheduled) == 1
        # The deferral is the first tick's alone: the next one reads the day
        # itself, the background read not done yet.
        await coord._update_body()
        assert coord._priced.energy == REISSUE.energy
        on_day.assert_awaited_once()
        assert len(scheduled) == 1
        await scheduled[0]
        on_day.assert_awaited_once()
        reprice.assert_awaited_once()
    assert read.call_args.args[-2] is entry
