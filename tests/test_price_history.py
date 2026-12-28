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

"""The price history written again once a month's index has settled."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import price_history as ph
from custom_components.be_electricity_prices.const import (
    CONF_CONTRACT_START_DATE,
    CONF_SIGNED_ON_CARD_DATE,
    CONF_TARIFF_CARD_DATE,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settle import (
    is_settled,
    with_settled_legs,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from tests import make_entry, make_snapshot

_TODAY = date(2026, 12, 19)
_SINCE = date(2026, 1, 1)


def _card(
    index: float | None = None, *, fee: float = 52.56, **extra: Any
) -> SupplierSnapshot:
    """A card on a quarter's index, settled at ``index`` or not yet."""
    energy = SpotMonthlyRates(
        factor=1.06,
        base=0.063,
        quarter_indexed=True,
        index_realised=index,
        yearly_fixed_fee=fee,
    )
    return make_snapshot(
        supplier="eneco", contract="power_flex", energy=energy, **extra
    )


def _coordinator(hass: HomeAssistant, entry: Any) -> Any:
    return SimpleNamespace(
        hass=hass,
        entry=entry,
        _snapshot=_card(),
        _priced=None,
        _snapshot_raw=None,
        _session=None,
        _backfill_retry_from=None,
        _historical_spots={},
        _rlp_weights={},
        _rlp_failed_at=None,
        _spp_weights={},
        _spp_failed_at=None,
        _price_history={},
        _price_history_day=None,
        _price_history_since=_SINCE,
        _price_history_indexed=None,
        _price_history_task=None,
        _unloaded=False,
        _save_persistent=AsyncMock(),
    )


_SID = "sensor.eneco_energy_component"
_SERIES = ("current_price", "energy_component", "network_component", "taxes_component")


def _series_id(_hass: Any, _entry: Any, key: str) -> str:
    return f"sensor.eneco_{key}"


def _hours(month: date, following: date) -> int:
    start = dt_util.start_of_local_day(month).astimezone(UTC)
    end = dt_util.start_of_local_day(following).astimezone(UTC)
    return (end - start) // timedelta(hours=1)


def _whole(month: date, following: date) -> dict[str, Any]:
    """Every price series written for each hour of the month, the feed-in
    price on all but the hours with no day-ahead price."""
    hours = _hours(month, following)
    sensors = {f"sensor.eneco_{key}": hours for key in _SERIES}
    sensors["sensor.eneco_injection_price"] = hours - 30
    return {"sensors": sensors}


@contextmanager
def _world(
    cards: dict[date, SupplierSnapshot],
    *,
    rows: Any = True,
    own: Any = True,
    result: Any = None,
) -> Iterator[AsyncMock]:
    """Each month priced on ``cards``, a recorder answering ``rows`` (or per
    month, as a dict), a month card of its own per ``own``, and the backfill
    writing each month whole unless ``result`` says otherwise; yields the
    backfill's mock."""

    def card_for_factory(*_a: Any, **_k: Any) -> Any:
        async def card_for(day: date) -> SupplierSnapshot:
            return cards.get(day, cards[day.replace(day=1)])

        return card_for

    async def probe(_hass: Any, sid: str, anchor: datetime) -> bool | None:
        month = dt_util.as_local(anchor).date().replace(day=1)
        if isinstance(rows, dict) and sid in rows:
            answer: bool | None = rows[sid]
            return answer
        return rows.get(month, True) if isinstance(rows, dict) else rows

    async def has_own(_coordinator: Any, month: date) -> bool:
        return own.get(month, True) if isinstance(own, dict) else own

    async def write(_h: Any, _e: Any, month: date, following: date, **_k: Any) -> Any:
        return result if result is not None else _whole(month, following)

    backfill = AsyncMock(side_effect=write)
    with (
        patch.object(ph, "_month_snapshot_cache", new=card_for_factory),
        patch.object(ph, "_existing_stat_window", new=probe),
        patch.object(ph, "has_own_card", new=has_own),
        patch.object(ph, "backfill_range", new=backfill),
        patch.object(ph, "_stat_id", new=_series_id),
        patch.object(ph, "_compiled", return_value=True),
        patch.object(ph.energy_meters, "recorder_loaded", return_value=True),
    ):
        yield backfill


def _open_year() -> dict[date, SupplierSnapshot]:
    """Every month settled on its quarter, as the history check writes it."""
    return {month: _card(0.1) for month in ph.watched_months(_TODAY)}


def _written(backfill: AsyncMock) -> list[date]:
    return [call.args[2] for call in backfill.await_args_list]


def _entry() -> Any:
    return make_entry(contract="power_flex")


def test_the_watch_is_the_last_twelve_closed_months() -> None:
    months = ph.watched_months(_TODAY)
    assert months == [date(2025, 12, 1)] + [date(2026, m, 1) for m in range(1, 12)]
    assert ph.watched_months(date(2022, 6, 3)) == [
        date(2022, m, 1) for m in range(2, 6)
    ]
    assert ph.watched_months(_TODAY, date(2026, 10, 1)) == [
        date(2026, 10, 1),
        date(2026, 11, 1),
    ]
    assert ph.watched_months(_TODAY, date(2026, 12, 1)) == []


def test_the_present_terms_start_on_the_first_whole_month() -> None:
    assert ph.first_whole_month(date(2026, 3, 1)) == date(2026, 3, 1)
    assert ph.first_whole_month(date(2026, 3, 2)) == date(2026, 4, 1)
    assert ph.first_whole_month(date(2026, 12, 15)) == date(2027, 1, 1)
    assert ph.terms_start({}) == ph._BACKFILL_FIRST_MONTH
    # Renewed on November's card: the months before were the old terms. The
    # field names a card's month, any day of it, unless the entry signed on
    # that day.
    assert ph.terms_start({CONF_TARIFF_CARD_DATE: "2026-11-01"}) == date(2026, 11, 1)
    assert ph.terms_start({CONF_TARIFF_CARD_DATE: "2026-11-15"}) == date(2026, 11, 1)
    assert ph.terms_start(
        {CONF_TARIFF_CARD_DATE: "2026-11-15", CONF_SIGNED_ON_CARD_DATE: True}
    ) == date(2026, 12, 1)
    assert ph.terms_start(
        {CONF_TARIFF_CARD_DATE: "2022-10-01", CONF_CONTRACT_START_DATE: "2026-05-14"}
    ) == date(2026, 6, 1)
    assert ph.terms_start({CONF_CONTRACT_START_DATE: "not a date"}) == (
        ph._BACKFILL_FIRST_MONTH
    )
    # The last switch recorded, in the year before or this one.
    with patch.object(ph, "current_period_start", return_value=date(2025, 12, 15)):
        assert ph.terms_start({}) == date(2026, 1, 1)


def test_only_an_indexed_leg_is_watched() -> None:
    assert ph.indexed(_card())
    assert ph.indexed(_card(0.1))
    assert not ph.indexed(make_snapshot(energy=FixedRates(single=0.2)))
    # A fixed card crediting the feed-in on the month's solar-weighted mean
    # (OCTA+ Boost Fix).
    assert ph.indexed(
        make_snapshot(
            energy=FixedRates(single=0.2),
            injection=InjectionRates(factor=1.0, base=-0.01, spp_indexed=True),
        )
    )
    # A cohort leg on the day-ahead's mean, with no index to wait for.
    assert ph.indexed(make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.1)))
    assert ph.indexed(
        make_snapshot(energy=VariableRates(current=0.2, month_indexed=True))
    )
    assert not ph.indexed(make_snapshot(energy=VariableRates(current=0.2)))
    assert ph.indexed(
        make_snapshot(
            energy=FixedRates(single=0.2),
            injection=InjectionRates(current=0.05, month_indexed=True),
        )
    )


def test_a_month_is_settled_once_every_indexed_leg_is() -> None:
    assert ph.settled(_card(0.13715))
    assert not ph.settled(_card())
    assert ph.settled(make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.1)))
    open_feed_in = InjectionRates(factor=1.0, base=-0.01, month_indexed=True)
    assert not ph.settled(_card(0.13715, injection=open_feed_in))
    settled_feed_in = InjectionRates(
        factor=1.0, base=-0.01, month_indexed=True, index_realised=0.09
    )
    assert ph.settled(_card(0.13715, injection=settled_feed_in))


def test_a_leg_is_taken_where_it_settled_and_the_cards_own_did_not() -> None:
    """Mega's October 2026 card states what September's energy came to on the
    professional Smart Flex and prints no formula to work its index out from:
    settled all the same. A leg that settled already keeps its own figure."""
    estimate = VariableRates(current=0.21, month_indexed=True)
    stated = dataclasses.replace(estimate, current=0.23, settled_as_stated=True)
    feed_in = InjectionRates(current=0.0604, month_indexed=True, index_realised=0.09)
    card = make_snapshot(energy=estimate, injection=feed_in)
    other = make_snapshot(
        energy=stated, injection=dataclasses.replace(feed_in, current=0.05)
    )
    assert is_settled(other) and not is_settled(card)
    assert with_settled_legs(card, other) == dataclasses.replace(card, energy=stated)
    assert with_settled_legs(other, card) is other


def test_the_settlement_is_the_realised_index_alone() -> None:
    """An edited fee, credit or address moves nothing; the index settling,
    or a printed rate giving way to the settled leg, does."""
    assert ph.settlement([_card()]) == ph.settlement(
        [_card(fee=65.0, source_url="https://other/", welcome_credit_eur=35.0)]
    )
    assert ph.settlement([_card()]) != ph.settlement([_card(0.13715)])
    assert ph.settlement([_card(0.13715)]) != ph.settlement([_card(0.13716)])
    printed = make_snapshot(energy=VariableRates(current=0.2078, month_indexed=True))
    assert ph.settlement([printed]) != ph.settlement([_card()])
    # A month on two meters is two cards, in their order.
    assert ph.settlement([_card(), _card(0.1)]) != ph.settlement([_card(0.1), _card()])
    # Feed-in figures per register settle on their mark (Bolt).
    figures = InjectionRates(current=0.05, spp_redistributed=True)
    assert ph.settlement([_card(0.1, injection=figures)]) != ph.settlement(
        [_card(0.1, injection=dataclasses.replace(figures, spp_settled=True))]
    )


async def test_each_month_is_written_once_settled_and_again_if_revised(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, _entry())
    cards = _open_year()
    # Still open, September is written once on what is known, two weeks on.
    cards[date(2026, 9, 1)] = _card()
    with _world(cards) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 11
        assert _written(backfill) == [date(2026, m, 1) for m in range(1, 12)]
        call = backfill.await_args_list[0]
        assert call.args[3] == date(2026, 2, 1)
        assert call.kwargs == {"prices_only": True}
        assert coordinator._save_persistent.await_count == 11
        backfill.reset_mock()
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
        # A fee edited on every card moves nothing.
        cards.update({m: _card(fee=65.0) for m in cards})
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
        backfill.assert_not_awaited()
        # September's quarter is published: only it is written again.
        cards[date(2026, 9, 1)] = _card(0.13715)
        assert await ph.settle_price_history(coordinator, _TODAY) == 1
        assert _written(backfill) == [date(2026, 9, 1)]
        backfill.reset_mock()
        # The index list does not read after a restart: settled no longer,
        # September keeps the settled history rather than take the
        # provisional rate again; read again, it is the figure already held.
        cards[date(2026, 9, 1)] = _card()
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
        cards[date(2026, 9, 1)] = _card(0.13715)
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
        # A revised figure is written.
        cards[date(2026, 9, 1)] = _card(0.13716)
        assert await ph.settle_price_history(coordinator, _TODAY) == 1


async def test_a_month_that_cannot_move_is_never_written(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, _entry())
    fixed = {m: make_snapshot(energy=FixedRates(single=0.2)) for m in _open_year()}
    with _world(fixed) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
    backfill.assert_not_awaited()
    assert coordinator._price_history == {}


async def test_a_month_on_today_s_card_is_never_written(hass: HomeAssistant) -> None:
    """A month no archive kept a card of is billed on today's card, which
    says nothing of it: its history stays as the live sensors wrote it, and
    is written once its own card turns up."""
    coordinator = _coordinator(hass, _entry())
    cards = _open_year()
    own = {date(2026, m, 1): False for m in range(1, 12)}
    with _world(cards, own=own) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
        backfill.assert_not_awaited()
        assert coordinator._price_history == {}
        own[date(2026, 6, 1)] = True
        assert await ph.settle_price_history(coordinator, _TODAY) == 1
    assert _written(backfill) == [date(2026, 6, 1)]


async def test_no_month_before_the_watch_or_the_present_terms_is_written(
    hass: HomeAssistant,
) -> None:
    renewed: dict[str, Any] = {CONF_TARIFF_CARD_DATE: "2026-09-10"}
    entry = make_entry(contract="power_flex", **renewed)
    coordinator = _coordinator(hass, entry)
    with _world(_open_year()) as backfill:
        await ph.settle_price_history(coordinator, _TODAY)
    # Renewed on September's card: September is the first month on it.
    assert _written(backfill) == [
        date(2026, 9, 1),
        date(2026, 10, 1),
        date(2026, 11, 1),
    ]
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history_since = date(2026, 11, 1)
    with _world(_open_year()) as backfill:
        await ph.settle_price_history(coordinator, _TODAY)
    assert _written(backfill) == [date(2026, 11, 1)]


async def test_a_month_not_written_whole_is_tried_again(hass: HomeAssistant) -> None:
    """Days left out on a failed read, an hour short (the recorder had not
    compiled the month's last yet, or an hour could not be priced), nothing
    written, or the price sensor checked not written at all."""
    hours = _hours(date(2026, 11, 1), date(2026, 12, 1))
    results: list[dict[str, Any]] = [
        {"retry": ["2026-11-03..2026-11-04: read failed"], "sensors": {_SID: 672}},
        {"sensors": {_SID: hours - 1}},
        {"sensors": {_SID: 0}},
        {"sensors": {"sensor.other": hours}},
    ]
    for result in results:
        coordinator = _coordinator(hass, _entry())
        coordinator._price_history_since = date(2026, 11, 1)
        with _world(_open_year(), result=result) as backfill:
            assert await ph.settle_price_history(coordinator, _TODAY) == 0
        assert _written(backfill) == [date(2026, 11, 1)]
        assert coordinator._price_history == {}
        coordinator._save_persistent.assert_not_awaited()


async def test_a_month_the_recorder_holds_nothing_of_is_left_alone(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A month the recorder holds no row of keeps the history it has, none;
    one it did not answer for is asked again the next day, and says so."""
    coordinator = _coordinator(hass, _entry())
    rows: dict[date, bool | None] = {date(2026, m, 1): False for m in range(1, 7)}
    rows[date(2026, 10, 1)] = None
    caplog.set_level(logging.DEBUG, logger=ph.__name__)
    with _world(_open_year(), rows=rows) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 4
    waits = [r.getMessage() for r in caplog.records if "waits" in r.getMessage()]
    assert waits == [
        "price history for 2026-10 waits: the recorder did not answer for "
        f"sensor.eneco_{ph._PRICE_SENSOR_KEYS[0]}"
    ]
    assert _written(backfill) == [
        date(2026, 7, 1),
        date(2026, 8, 1),
        date(2026, 9, 1),
        date(2026, 11, 1),
    ]
    assert "2026-10" not in coordinator._price_history
    assert "2026-01" in coordinator._price_history
    # One save per month written, the months only noted before it going with
    # the first.
    assert coordinator._save_persistent.await_count == 4
    coordinator = _coordinator(hass, _entry())
    with _world(_open_year(), rows=False) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
    assert len(coordinator._price_history) == 11
    assert coordinator._save_persistent.await_count == 1


async def test_nothing_is_checked_while_the_automatic_backfill_has_days_to_write(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, _entry())
    coordinator._backfill_retry_from = date(2026, 10, 1)
    with _world(_open_year()) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
    backfill.assert_not_awaited()


async def test_an_unload_midway_stops_and_keeps_what_was_written(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, _entry())

    async def unload_after_three(
        _h: Any, _e: Any, month: date, following: date, **_k: Any
    ) -> Any:
        if backfill.await_count == 3:
            coordinator._unloaded = True
        return _whole(month, following)

    with _world(_open_year()) as backfill:
        backfill.side_effect = unload_after_three
        assert await ph.settle_price_history(coordinator, _TODAY) == 3
    assert len(coordinator._price_history) == 3


async def test_months_that_left_the_watch_are_dropped(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history = {"2025-11": "x", "2026-01": "y"}
    with _world(_open_year()):
        await ph.settle_price_history(coordinator, _TODAY)
    assert "2025-11" not in coordinator._price_history
    assert coordinator._price_history["2026-01"] != "y"


async def test_a_month_on_two_meters_is_settled_on_both_cards(
    hass: HomeAssistant,
) -> None:
    """A month an analog meter was replaced in prices each part on its own
    card, and the second part settling moves the month."""
    coordinator = _coordinator(hass, _entry())
    cards = _open_year()
    cards[date(2026, 6, 15)] = _card()
    with _world(cards) as backfill:
        await ph.settle_price_history(coordinator, _TODAY)
        backfill.reset_mock()
        cards[date(2026, 6, 15)] = _card(0.098)
        await ph.settle_price_history(coordinator, _TODAY)
    assert _written(backfill) == [date(2026, 6, 1)]


async def test_the_check_runs_once_a_day_from_the_running_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The first day it runs on a coordinator holding no record of it, a new
    entry or an update, the watch begins with the running month: nothing is
    written before it. From the next day it runs once a day, never twice at
    once."""
    freezer.move_to("2026-12-19 10:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry)
    coordinator._price_history_since = None
    started: list[date] = []
    gate = asyncio.Event()

    async def settle(_coordinator: Any, today: date) -> int:
        started.append(today)
        await gate.wait()
        return 0

    with patch.object(ph, "settle_price_history", new=settle):
        ph.schedule_price_history(coordinator)
        await hass.async_block_till_done()
        assert coordinator._price_history_since == date(2026, 12, 1)
        assert started == []
        freezer.move_to("2026-12-20 03:00:00+01:00")
        ph.schedule_price_history(coordinator)
        await asyncio.sleep(0)
        assert started == [date(2026, 12, 20)]
        ph.schedule_price_history(coordinator)
        freezer.move_to("2026-12-21 03:00:00+01:00")
        # Still running from yesterday: not started twice.
        ph.schedule_price_history(coordinator)
        await asyncio.sleep(0)
        assert started == [date(2026, 12, 20)]
        gate.set()
        await hass.async_block_till_done()
        ph.schedule_price_history(coordinator)
        await asyncio.sleep(0)
        assert started == [date(2026, 12, 20), date(2026, 12, 21)]
        await hass.async_block_till_done()
    coordinator._snapshot = None
    freezer.move_to("2026-12-22 03:00:00+01:00")
    with patch.object(ph, "settle_price_history", new=settle):
        ph.schedule_price_history(coordinator)
    assert coordinator._price_history_day == date(2026, 12, 21)


async def test_the_check_is_kept_across_a_restart(hass: HomeAssistant) -> None:
    """What the coordinator stores is what the next setup reads; stored under
    other settings, an edit that reloaded the entry, the watch begins with the
    first month the present ones cover whole."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    entry.runtime_data = coordinator
    coordinator._price_history_day = date(2026, 12, 19)
    coordinator._price_history_since = date(2026, 3, 1)
    coordinator._price_history_indexed = date(2026, 11, 1)
    coordinator._price_history = {"2026-09": "abc", "2026-10": "def"}
    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coordinator._store, "async_save", new=_fake_save):
        await coordinator._save_persistent()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    assert fresh._price_history_day == date(2026, 12, 19)
    assert fresh._price_history_since == date(2026, 3, 1)
    assert fresh._price_history_indexed == date(2026, 11, 1)
    assert fresh._price_history == {"2026-09": "abc", "2026-10": "def"}
    other = BePricesCoordinator(hass, entry)
    moved = dict(saved)
    moved["price_history"] = dict(saved["price_history"]) | {"settings": "other"}
    with (
        patch.object(other._store, "async_load", AsyncMock(return_value=moved)),
        patch.object(
            ph.dt_util, "now", return_value=datetime(2026, 12, 19, 12, tzinfo=UTC)
        ),
    ):
        await other.async_load_persistent()
    assert other._price_history == {}
    assert other._price_history_since == date(2027, 1, 1)
    # An edit saved while the coordinator before it still runs is stored with
    # that coordinator's settings, not with the edit's: the next restores it
    # as edited and begins the watch again.
    hass.config_entries.async_update_entry(entry, data={**entry.data, "dso": "resa"})
    # Something moved, as a tick's save has, or the blob is not written.
    coordinator._price_history_day = date(2026, 12, 20)
    edited: dict[str, Any] = {}

    async def _edited_save(payload: dict[str, Any]) -> None:
        edited.update(payload)

    with patch.object(coordinator._store, "async_save", new=_edited_save):
        await coordinator._save_persistent()
    after = BePricesCoordinator(hass, entry)
    with (
        patch.object(after._store, "async_load", AsyncMock(return_value=edited)),
        patch.object(
            ph.dt_util, "now", return_value=datetime(2026, 12, 19, 12, tzinfo=UTC)
        ),
    ):
        await after.async_load_persistent()
    assert after._price_history == {}
    assert after._price_history_since == date(2027, 1, 1)
    garbled = BePricesCoordinator(hass, entry)
    bad = dict(saved)
    bad["price_history"] = dict(saved["price_history"]) | {"day": "19/12/2026"}
    with patch.object(garbled._store, "async_load", AsyncMock(return_value=bad)):
        await garbled.async_load_persistent()
    assert garbled._price_history_day is None
    assert garbled._price_history == {}
    older = BePricesCoordinator(hass, entry)
    blob = {k: v for k, v in saved.items() if k != "price_history"}
    with patch.object(older._store, "async_load", AsyncMock(return_value=blob)):
        await older.async_load_persistent()
    assert older._price_history_day is None
    assert older._price_history_since is None
    assert older._price_history == {}


async def test_a_month_held_at_its_start_alone_is_written(hass: HomeAssistant) -> None:
    """Home Assistant off for a month's last two days still holds the rest."""
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history_since = date(2026, 11, 1)
    asked: list[date] = []

    async def probe(_hass: Any, _sid: str, anchor: datetime) -> bool:
        day = dt_util.as_local(anchor).date()
        asked.append(day)
        return day.day == 1

    # Entered after the world's probe, so it is the one asked.
    with (
        _world(_open_year()) as backfill,
        patch.object(ph, "_existing_stat_window", new=probe),
    ):
        assert await ph.settle_price_history(coordinator, _TODAY) == 1
    # Each series asked at both ends, the end first.
    assert asked == [date(2026, 11, 29), date(2026, 11, 1)] * len(_SERIES)
    assert _written(backfill) == [date(2026, 11, 1)]


async def test_nothing_is_checked_without_a_card_a_recorder_or_a_series(
    hass: HomeAssistant,
) -> None:
    for blocked in ("snapshot", "recorder", "series"):
        coordinator = _coordinator(hass, _entry())
        if blocked == "snapshot":
            coordinator._snapshot = None
        with (
            _world(_open_year()) as backfill,
            patch.object(
                ph.energy_meters,
                "recorder_loaded",
                return_value=blocked != "recorder",
            ),
            patch.object(ph, "_compiled", return_value=blocked != "series"),
        ):
            assert await ph.settle_price_history(coordinator, _TODAY) == 0
        backfill.assert_not_awaited()


async def test_a_month_that_never_settles_is_written_once_two_weeks_on(
    hass: HomeAssistant,
) -> None:
    """A feed-in on the month's solar-weighted mean (OCTA+) never carries a
    settled figure, the integration working it out from the day-ahead: the
    month is written once, two weeks after it closed, and not again."""
    entry = make_entry(contract="power_flex", solar_regime="injection")
    coordinator = _coordinator(hass, entry)
    coordinator._price_history_since = date(2026, 11, 1)
    feed_in = InjectionRates(factor=1.0, base=-0.01, spp_indexed=True)
    cards = {m: _card(0.1, injection=feed_in) for m in _open_year()}
    with _world(cards) as backfill:
        assert await ph.settle_price_history(coordinator, date(2026, 12, 14)) == 0
        assert await ph.settle_price_history(coordinator, date(2026, 12, 15)) == 1
        assert await ph.settle_price_history(coordinator, date(2026, 12, 16)) == 0
    assert _written(backfill) == [date(2026, 11, 1)]
    assert coordinator._price_history["2026-11"].startswith("open ")


async def test_a_feed_in_counts_only_where_the_entry_has_a_feed_in_price(
    hass: HomeAssistant,
) -> None:
    """Off the injection regime there is no feed-in price: a month whose
    energy settled is written whatever its feed-in leg awaits."""
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history_since = date(2026, 11, 1)
    feed_in = InjectionRates(factor=1.0, base=-0.01, spp_indexed=True)
    cards = {m: _card(0.1, injection=feed_in) for m in _open_year()}
    with _world(cards) as backfill:
        assert await ph.settle_price_history(coordinator, date(2026, 12, 2)) == 1
    assert coordinator._price_history["2026-11"].startswith("settled ")
    assert _written(backfill) == [date(2026, 11, 1)]


def test_a_feed_in_credited_per_quarter_hour_settles_on_nothing() -> None:
    """Bolt's variable contract settled per quarter-hour credits each slot at
    its own price: its closed months were written again, each hour's minimum
    and maximum replaced by its mean."""
    leg = InjectionRates(
        current=None, factor=0.97, base=-0.01, spp_indexed=True, spp_redistributed=True
    )
    card = make_snapshot(energy=DynamicRates(factor=1.0, base=0.0), injection=leg)
    assert ph.indexed(ph.priced_legs(card, True))
    slots = dataclasses.replace(
        card, injection=dataclasses.replace(leg, slot_indexed=True)
    )
    assert not ph.indexed(ph.priced_legs(slots, True))


def test_a_mean_worked_out_on_the_day_ahead_is_told_apart() -> None:
    on_mean = make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.1))
    assert ph.on_day_ahead(on_mean)
    assert not ph.on_day_ahead(_card(0.1))
    # Waiting for its quarter's figure, it is billed on the mean meanwhile.
    assert ph.on_day_ahead(_card())
    spp = InjectionRates(factor=1.0, base=-0.01, spp_indexed=True)
    assert ph.on_day_ahead(_card(0.1, injection=spp))
    named = dataclasses.replace(spp, index_realised=0.08)
    assert not ph.on_day_ahead(_card(0.1, injection=named))
    start = dt_util.start_of_local_day(date(2026, 11, 1)).astimezone(UTC)
    spots = {start + timedelta(hours=h): 0.1 for h in range(-5, 30)}
    assert ph.day_ahead_hours(spots, date(2026, 11, 1)) == 30


async def test_a_month_on_the_day_ahead_counts_once_its_spots_are_in(
    hass: HomeAssistant,
) -> None:
    """A cohort leg on the month's day-ahead mean, priced on the hours the
    write fetched: short of the month, the mean moves once the rest is in,
    so the month is written again the next day."""
    entry = make_entry(contract="power_flex", api_key="k")
    coordinator = _coordinator(hass, entry)
    coordinator._price_history_since = date(2026, 11, 1)
    november = date(2026, 11, 1)
    on_mean = make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.1))
    cards = {m: on_mean for m in _open_year()}
    start = dt_util.start_of_local_day(november).astimezone(UTC)
    hours = _hours(november, date(2026, 12, 1))
    with _world(cards) as backfill:
        coordinator._historical_spots = {
            start + timedelta(hours=h): 0.1 for h in range(hours - 7)
        }
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
        assert coordinator._price_history == {}
        coordinator._historical_spots = {
            start + timedelta(hours=h): 0.1 for h in range(hours - 6)
        }
        assert await ph.settle_price_history(coordinator, _TODAY) == 1
    assert _written(backfill) == [november, november]
    assert "2026-11" in coordinator._price_history
    # An entry with no day-ahead source has none to wait for.
    keyless = _coordinator(hass, _entry())
    keyless._price_history_since = november
    with _world(cards):
        assert await ph.settle_price_history(keyless, _TODAY) == 1


async def test_a_contract_with_nothing_indexed_reads_no_card(
    hass: HomeAssistant,
) -> None:
    """A fixed-price contract has no month to settle: the check returns
    before any month's card is read. The leg the tick prices counts, the
    signing terms in it, so a fixed card signed on indexed terms is checked."""
    coordinator = _coordinator(hass, _entry())
    fixed = make_snapshot(energy=FixedRates(single=0.2))
    coordinator._snapshot = fixed
    read = AsyncMock()
    # Off the injection regime a feed-in indexed on the month moves no price.
    coordinator._priced = make_snapshot(
        energy=FixedRates(single=0.2),
        injection=InjectionRates(factor=1.0, base=-0.01, spp_indexed=True),
    )
    with (
        _world(_open_year()) as backfill,
        patch.object(ph, "_month_snapshot_cache", new=read),
    ):
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
    read.assert_not_called()
    backfill.assert_not_awaited()
    coordinator._priced = _card()
    with _world(_open_year()) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 11


async def test_every_price_series_is_probed_on_its_own(hass: HomeAssistant) -> None:
    """A series enabled after the month holds none of it, while the others
    hold its provisional rows: the month is written all the same, and done
    once every series holding it was written for each hour."""
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history_since = date(2026, 11, 1)
    rows = {"sensor.eneco_current_price": False}
    asked: list[str] = []
    with _world(_open_year(), rows=rows) as backfill:
        real = ph._existing_stat_window

        async def recording(hass_: Any, sid: str, anchor: datetime) -> Any:
            asked.append(sid)
            return await real(hass_, sid, anchor)

        with patch.object(ph, "_existing_stat_window", new=recording):
            assert await ph.settle_price_history(coordinator, _TODAY) == 1
    assert _written(backfill) == [date(2026, 11, 1)]
    assert {f"sensor.eneco_{key}" for key in _SERIES} <= set(asked)
    assert "sensor.eneco_injection_price" not in asked


async def test_a_month_is_done_only_once_each_series_holding_it_is_whole(
    hass: HomeAssistant,
) -> None:
    """One series an hour short is not done; the feed-in price, which has no
    row for an hour without a day-ahead price, needs rows, not every hour."""
    november = date(2026, 11, 1)
    hours = _hours(november, date(2026, 12, 1))
    entry = make_entry(contract="power_flex", solar_regime="injection")
    whole = _whole(november, date(2026, 12, 1))["sensors"]
    for sensors, done in (
        ({**whole, "sensor.eneco_taxes_component": hours - 1}, False),
        ({**whole, "sensor.eneco_injection_price": 0}, False),
        ({**whole, "sensor.eneco_injection_price": 5}, True),
    ):
        coordinator = _coordinator(hass, entry)
        coordinator._price_history_since = november
        with _world(_open_year(), result={"sensors": sensors}):
            assert await ph.settle_price_history(coordinator, _TODAY) == int(done)
        assert ("2026-11" in coordinator._price_history) is done


async def test_a_recorder_silent_for_one_series_asks_again_tomorrow(
    hass: HomeAssistant,
) -> None:
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history_since = date(2026, 11, 1)
    with _world(
        _open_year(), rows={"sensor.eneco_network_component": None}
    ) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
    backfill.assert_not_awaited()
    assert coordinator._price_history == {}


async def test_a_card_that_stops_being_indexed_leaves_its_months_watched(
    hass: HomeAssistant,
) -> None:
    """Mega Pro Smart Flex stopped printing its formula from October 2026:
    the months before, still to settle, stay watched until the last month
    its leg was indexed has left the twelve, and then nothing is read."""
    coordinator = _coordinator(hass, _entry())
    coordinator._price_history_since = date(2026, 9, 1)
    coordinator._priced = _card()
    with _world(_open_year()):
        await ph.settle_price_history(coordinator, date(2026, 11, 20))
    assert coordinator._price_history_indexed == date(2026, 11, 1)
    coordinator._priced = make_snapshot(energy=FixedRates(single=0.2))
    coordinator._price_history = {}
    with _world(_open_year()) as backfill:
        assert await ph.settle_price_history(coordinator, _TODAY) == 3
    assert _written(backfill) == [date(2026, m, 1) for m in (9, 10, 11)]
    read = AsyncMock()
    with (
        _world(_open_year()) as backfill,
        patch.object(ph, "_month_snapshot_cache", new=read),
    ):
        assert await ph.settle_price_history(coordinator, date(2027, 12, 2)) == 0
    read.assert_not_called()


async def test_a_feed_in_held_alone_is_not_done_with_days_left_out(
    hass: HomeAssistant,
) -> None:
    """With the feed-in price the only series holding a month, its rows
    alone cannot tell a write with days left out on a failed read."""
    november = date(2026, 11, 1)
    entry = make_entry(contract="power_flex", solar_regime="injection")
    coordinator = _coordinator(hass, entry)
    coordinator._price_history_since = november
    rows: dict[str, bool | None] = {f"sensor.eneco_{key}": False for key in _SERIES}
    left_out = {
        "retry": ["2026-11-03..2026-11-04: read failed"],
        "sensors": {"sensor.eneco_injection_price": 400},
    }
    with _world(_open_year(), rows=rows, result=left_out):
        assert await ph.settle_price_history(coordinator, _TODAY) == 0
    assert "2026-11" not in coordinator._price_history
