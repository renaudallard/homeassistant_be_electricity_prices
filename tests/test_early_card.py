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

"""A card put up before its month began is not in force yet: EBEM and Dots
put their next card up on the last day of the month before."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import snapshot_store
from custom_components.be_electricity_prices.providers._rates import Contract
from custom_components.be_electricity_prices.providers.base import (
    SupplierExtractor,
    SupplierSnapshot,
)
from tests import make_snapshot

_LAST_DAY = "2026-11-30 20:00:00+01:00"
# The months the supplier's archive was asked for, which the code under test
# would swallow a failed assertion on.
_asked_months: list[date] = []


@pytest.fixture(autouse=True)
def _clear_asked() -> None:
    _asked_months.clear()


def _card(label: str, valid_until: date | None = None) -> SupplierSnapshot:
    return make_snapshot(
        supplier="acme",
        contract="acme_var",
        publication_label=label,
        valid_until=valid_until,
    )


def _extractor(
    online: SupplierSnapshot | list[SupplierSnapshot],
    archive: SupplierSnapshot | Exception | None = None,
    probe: list[str] | None = None,
    fetched: list[str] | None = None,
) -> SupplierExtractor:
    async def fetch(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
        card = online if isinstance(online, SupplierSnapshot) else online[0]
        if fetched is not None:
            fetched.append(card.publication_label)
        return card

    async def probe_key(_session: Any, _contract: str, _region: str) -> str:
        assert probe is not None
        return probe[0]

    async def fetch_for_month(
        _session: Any, _contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        _asked_months.append(month)
        if isinstance(archive, Exception):
            raise archive
        return archive

    return SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(
            Contract(
                id="acme_var",
                label="Var",
                kind="variable",
                regions=frozenset({"flanders"}),
            ),
        ),
        fetch=fetch,
        fetch_for_month=fetch_for_month if archive is not None else None,
        probe=probe_key if probe is not None else None,
    )


def _held(card: SupplierSnapshot) -> Any:
    # Fetched two days ago: past the TTL, so the card is asked for.
    return snapshot_store._SharedSnapshot(
        snapshot=card, fetched_at=dt_util.utcnow() - timedelta(days=2)
    )


async def _fetch(
    hass: HomeAssistant,
    extractor: SupplierExtractor,
    local: Any = None,
    *,
    stale: bool = False,
) -> snapshot_store.SharedFetch:
    return await snapshot_store.fetch_shared(
        hass,
        None,  # type: ignore[arg-type]
        extractor,
        "acme_var",
        "flanders",
        supplier="acme",
        local=local,
        local_is_stale=stale,
    )


@pytest.mark.freeze_time(_LAST_DAY)
@pytest.mark.parametrize("label", ["december 2026", "2026-12", "12/2026"])
async def test_the_running_month_s_own_card_stands_in(
    hass: HomeAssistant, label: str
) -> None:
    """EBEM's archive answers for the running month: its card bills it."""
    november = _card("2026-11")
    got = await _fetch(hass, _extractor(_card(label), november))
    assert got.source == "fetch"
    assert got.row is not None
    assert got.row.snapshot is november
    assert _asked_months == [date(2026, 11, 1)]


@pytest.mark.freeze_time(_LAST_DAY)
@pytest.mark.parametrize(
    "archive",
    [
        pytest.param(None, id="no archive"),
        pytest.param(_card("december 2026"), id="archive answers December"),
        pytest.param(_card("oktober 2026"), id="archive answers October"),
        pytest.param(RuntimeError("archive down"), id="archive fails"),
    ],
)
async def test_the_card_held_bills_until_its_month_ends(
    hass: HomeAssistant, archive: Any
) -> None:
    """Dots has no archive: the November card held bills the day out. The
    supplier answered, so the fetch is made, and the December card is kept
    for whoever holds nothing; the next tick reads it there and holds on
    again without downloading it."""
    held = _held(_card("november 2026"))
    fetched: list[str] = []
    extractor = _extractor(_card("december 2026"), archive, fetched=fetched)
    got = await _fetch(hass, extractor, held)
    assert (got.source, got.row) == ("fetch", held)
    cached = snapshot_store._shared_snapshots(hass)[("acme", "acme_var", "flanders")]
    assert cached.snapshot.publication_label == "december 2026"
    again = await _fetch(hass, extractor, held)
    assert (again.source, again.row) == ("local", held)
    assert fetched == ["december 2026"]


@pytest.mark.freeze_time(_LAST_DAY)
async def test_with_nothing_held_the_early_card_is_taken(hass: HomeAssistant) -> None:
    december = _card("december 2026")
    got = await _fetch(hass, _extractor(december))
    assert got.source == "fetch"
    assert got.row is not None
    assert got.row.snapshot is december


@pytest.mark.freeze_time(_LAST_DAY)
async def test_a_card_held_that_has_not_begun_either_gives_way(
    hass: HomeAssistant,
) -> None:
    """Wase Wind's Vast is sold from 2027 and read off its 2027 card: a held
    card of a month not begun keeps nothing back."""
    january = _card("januari 2027")
    got = await _fetch(hass, _extractor(january), _held(_card("januari 2027")))
    assert got.source == "fetch"
    assert got.row is not None
    assert got.row.snapshot is january


@pytest.mark.freeze_time("2026-12-01 00:30:00+01:00")
async def test_the_card_is_taken_once_its_month_has_begun(hass: HomeAssistant) -> None:
    december = _card("december 2026")
    got = await _fetch(hass, _extractor(december), _held(_card("november 2026")))
    assert got.source == "fetch"
    assert got.row is not None
    assert got.row.snapshot is december


@pytest.mark.freeze_time(_LAST_DAY)
async def test_a_card_of_the_running_month_is_taken_as_it_comes(
    hass: HomeAssistant,
) -> None:
    november = _card("november 2026")
    got = await _fetch(hass, _extractor(november), _held(_card("oktober 2026")))
    assert got.source == "fetch"
    assert got.row is not None
    assert got.row.snapshot is november


def test_an_unread_title_holds_nothing() -> None:
    assert not snapshot_store._not_begun(_card("tariefkaart"))
    assert not snapshot_store._not_begun(_card("2026-13"))
    assert not snapshot_store._not_begun(_card(""))


@pytest.mark.freeze_time(_LAST_DAY)
async def test_a_card_taken_early_elsewhere_does_not_reach_a_held_entry(
    hass: HomeAssistant,
) -> None:
    """A ranking sweep holds no card and takes the December card, which the
    shared cache keeps; an entry billing November on it holds on to it."""
    fetched: list[str] = []
    extractor = _extractor(_card("december 2026"), fetched=fetched)
    sweep = await _fetch(hass, extractor)
    assert sweep.row is not None
    assert sweep.row.snapshot.publication_label == "december 2026"
    held = _held(_card("november 2026"))
    got = await _fetch(hass, extractor, held)
    assert (got.source, got.row) == ("local", held)
    assert fetched == ["december 2026"]


async def test_the_running_month_s_card_is_left_once_its_month_is_over(
    hass: HomeAssistant, freezer: Any
) -> None:
    """EBEM's probe answers its newest card's address. On 31 December that
    is January's, and December's own card stood in under it: kept under that
    key, December was billed for all of January. It is kept under the key
    held to December, which spares the next tick that day the download and
    lapses once January has begun."""
    freezer.move_to("2026-12-31 20:00:00+01:00")
    probe = ["url-january"]
    fetched: list[str] = []
    january = _card("januari 2027", date(2027, 1, 31))
    december = _card("december 2026", date(2026, 12, 31))

    def extractor() -> SupplierExtractor:
        ex = _extractor(january, december, probe, fetched)

        async def fetch_for_month(
            _session: Any, _contract: str, _region: str, month: date
        ) -> SupplierSnapshot:
            _asked_months.append(month)
            return december

        return replace(ex, fetch_for_month=fetch_for_month)

    got = await _fetch(hass, extractor())
    assert got.row is not None
    assert (got.row.snapshot, got.row.probe_key) == (
        december,
        "url-january|held in 2026-12",
    )
    held = got.row
    freezer.move_to("2026-12-31 22:00:00+01:00")
    again = await _fetch(hass, extractor(), held)
    assert again.row is not None
    assert again.row.snapshot is december
    assert again.row.probe_key == "url-january|held in 2026-12"
    assert fetched == ["januari 2027"]
    assert _asked_months == [date(2026, 12, 1)]
    freezer.move_to("2027-01-01 01:00:00+01:00")
    got = await _fetch(hass, extractor(), again.row)
    assert got.row is not None
    assert (got.row.snapshot, got.row.probe_key) == (january, "url-january")
    assert fetched == ["januari 2027", "januari 2027"]


@pytest.mark.freeze_time(_LAST_DAY)
async def test_a_card_held_that_has_run_out_holds_nothing(hass: HomeAssistant) -> None:
    """October's card, held while November's never came, bills no day of
    November: the December card put up early is taken over it."""
    december = _card("december 2026")
    held = _held(_card("oktober 2026", date(2026, 10, 31)))
    got = await _fetch(hass, _extractor(december), held)
    assert got.row is not None
    assert got.row.snapshot is december


@pytest.mark.freeze_time(_LAST_DAY)
async def test_a_card_an_older_parser_read_holds_nothing(hass: HomeAssistant) -> None:
    """A card the schema gate refused and the caller replayed is no card to
    hold on to: handed back as the fetch made, it would be stamped as one
    the running parser read."""
    december = _card("december 2026")
    got = await _fetch(
        hass, _extractor(december), _held(_card("november 2026")), stale=True
    )
    assert got.row is not None
    assert got.row.snapshot is december


async def test_a_stand_in_reloaded_after_a_restart_keeps_its_month(
    hass: HomeAssistant, freezer: Any
) -> None:
    """After a restart the cache is empty and the entry's own row, saved
    under the key held to December, seeds it. Seeded under the bare key, the
    December card stood for all of January."""
    freezer.move_to("2026-12-31 20:00:00+01:00")
    probe = ["url-january"]
    fetched: list[str] = []
    january = _card("januari 2027", date(2027, 1, 31))
    december = _card("december 2026", date(2026, 12, 31))
    saved = snapshot_store._SharedSnapshot(
        snapshot=december,
        fetched_at=dt_util.utcnow(),
        probe_key="url-january|held in 2026-12",
    )
    extractor = _extractor(january, december, probe, fetched)
    got = await _fetch(hass, extractor, saved)
    assert got.row is not None
    assert (got.source, got.row.snapshot) == ("local", december)
    cached = snapshot_store._shared_snapshots(hass)[("acme", "acme_var", "flanders")]
    assert cached.probe_key == "url-january|held in 2026-12"
    assert fetched == []
    freezer.move_to("2027-01-01 00:30:00+01:00")
    got = await _fetch(hass, extractor, got.row)
    assert got.row is not None
    assert got.row.snapshot is january
    assert fetched == ["januari 2027"]
