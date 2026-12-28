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

"""The card an entry held as its month ended, filed as that month's own: with
the card archive switched off, a supplier keeping no past cards serves it no
more once the next one is up."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    snapshot_codec,
    snapshot_month_rows,
    snapshot_months,
)
from custom_components.be_electricity_prices.cohort import (
    _cohort_legs,
    _effective_snapshot_for_month,
    signing_month_snapshot,
)
from custom_components.be_electricity_prices.const import CONF_KEYLESS_SPOTS, DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    dots,
    ecopower,
    luminus,
    totalenergies,
)
from custom_components.be_electricity_prices.providers.base import (
    SupplierExtractor,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
from custom_components.be_electricity_prices.snapshot_codec import (
    _SNAPSHOT_SCHEMA_VERSION,
)
from custom_components.be_electricity_prices.snapshot_months import (
    ArchivedCard,
    month_card,
)
from custom_components.be_electricity_prices.snapshot_store import (
    _monthly_snapshots,
    _monthly_sources,
    recall_monthly_rows,
)
from tests import fixture_text, make_entry
from tests.harness import MockConfigEntry

_INSIGHTS = "dots_dynamic_insights"
_NOVEMBER = date(2026, 11, 1)
_LAST_TICK = "2026-11-30 23:50:00+01:00"
_FIRST_TICK = "2026-12-01 00:00:40+01:00"


def _dots(month: str) -> SupplierSnapshot:
    text = fixture_text(f"dots_dynamic_insights_{month}.pdf", aligned=True)
    return dots.parse_snapshot(_INSIGHTS, text, "t://")


def _bolt(contract: str, card: str) -> SupplierSnapshot:
    return parse_snapshot(contract, fixture_text(card, layout=True), "flanders")


def _october_editions() -> tuple[SupplierSnapshot, SupplierSnapshot]:
    """Bolt's October 2026 card and an earlier edition of it, told apart by
    their addresses alone: the one Bolt did serve before it is refused."""
    reissue = _bolt("bolt_online", "bolt_online_oct_reissue.pdf")
    return replace(reissue, source_url="t://first"), reissue


def _dots_entry(**extra: Any) -> MockConfigEntry:
    return make_entry(
        supplier="dots",
        contract=_INSIGHTS,
        region="flanders",
        dso="fluvius_antwerpen",
        **{"card_archive": False, **extra},
    )


def _bolt_entry(contract: str, **extra: Any) -> MockConfigEntry:
    return make_entry(
        supplier="bolt",
        contract=contract,
        region="flanders",
        dso="fluvius_antwerpen",
        **{"card_archive": False, **extra},
    )


@contextmanager
def _online(supplier: str, *cards: SupplierSnapshot) -> Iterator[SupplierExtractor]:
    """The real extractor but for its network calls: it serves the first of
    ``cards``, and the next once ``fetch.next()`` was called."""
    left = list(cards)

    async def fetch(*_a: Any) -> SupplierSnapshot:
        return left[0]

    async def probe(*_a: Any) -> str:
        return str(len(left))

    fetch.next = lambda: left.pop(0)  # type: ignore[attr-defined]
    extractor = replace(EXTRACTORS[supplier], fetch=fetch, probe=probe)
    with patch(
        "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
        return_value=extractor,
    ):
        yield extractor


async def _ticked(coord: BePricesCoordinator, freezer: Any, when: str) -> None:
    freezer.move_to(when)
    await coord._maybe_refresh_snapshot()


def _row(hass: HomeAssistant, entry: MockConfigEntry, month: str) -> Any:
    """The card filed for ``month``, without the mark that it may change."""
    key = (*entry.runtime_data._supplier_tuple, month)
    row = _monthly_snapshots(hass).get(key)
    return row if row is None else replace(row, provisional=False)


def _started(hass: HomeAssistant, entry: MockConfigEntry) -> BePricesCoordinator:
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    return coord


async def _restarted(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    hass.data.pop(DOMAIN, None)
    coord = _started(hass, entry)
    await coord.async_load_persistent()
    return coord


@pytest.mark.usefixtures("hass_storage")
async def test_a_contract_signed_last_month_stays_on_its_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Dots keeps no past cards: from the first tick of December a contract
    signed in November, and November itself, were billed on December's card,
    and after a restart too."""
    november, december = _dots("2026-11"), _dots("2026-12")
    entry = _dots_entry(contract_start_date="2026-11-10")
    coord = _started(hass, entry)

    async def labels(extractor: SupplierExtractor) -> tuple[str, str]:
        held = entry.runtime_data._snapshot
        args = (hass, MagicMock(), extractor, _INSIGHTS, "flanders")
        signed = await signing_month_snapshot(*args, entry, held)
        month = await _effective_snapshot_for_month(*args, _NOVEMBER, held, entry)
        return signed.publication_label, month.publication_label

    with _online("dots", november, december) as extractor:
        await _ticked(coord, freezer, _LAST_TICK)
        extractor.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, _FIRST_TICK)
        assert coord._snapshot_raw is december
        assert await labels(extractor) == ("november 2026", "november 2026")
        await coord._save_persistent()

        coord = await _restarted(hass, entry)
        assert await labels(extractor) == ("november 2026", "november 2026")
        await coord._maybe_refresh_snapshot()
        assert _row(hass, entry, "2026-11") == november


@pytest.mark.usefixtures("hass_storage")
async def test_the_months_turn_with_home_assistant_off(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The card a stopped Home Assistant left in the store is filed under its
    own month on the first tick, before Bolt's next one takes its place: its
    formula, 1,168 x Belpex + 1,69 c/kWh before VAT, is the one signed."""
    october = _bolt("bolt_online", "bolt_online_oct_reissue.pdf")
    january = _bolt("bolt_online", "bolt_online_jan_2027.pdf")
    entry = _bolt_entry(
        "bolt_online", contract_start_date="2026-10-20", **{CONF_KEYLESS_SPOTS: True}
    )
    coord = _started(hass, entry)
    with _online("bolt", october, january) as extractor:
        await _ticked(coord, freezer, "2026-10-28 12:00:00+01:00")
        await coord._save_persistent()
        extractor.fetch.next()  # type: ignore[attr-defined]
        freezer.move_to("2027-01-04 09:00:00+01:00")
        coord = await _restarted(hass, entry)
        await coord._maybe_refresh_snapshot()
        assert coord._snapshot_raw is january
        assert _row(hass, entry, "2026-10") == october
        # One card is no other month's.
        assert _row(hass, entry, "2026-12") is None
        legs = await _cohort_legs(
            hass,
            MagicMock(),
            extractor,
            "bolt_online",
            "flanders",
            entry,
            coord._snapshot,  # type: ignore[arg-type]
        )
    energy: Any = legs.energy
    assert energy.factor == pytest.approx(1.168 * 1.06)
    assert energy.base == pytest.approx(0.0169 * 1.06)


async def test_a_correction_replaces_the_card_filed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A card of the month that is over, put up again in the first days of the
    next one, is still that month's."""
    first, reissue = _october_editions()
    entry = _bolt_entry("bolt_online")
    coord = _started(hass, entry)
    with _online("bolt", first, reissue) as extractor:
        await _ticked(coord, freezer, "2026-10-31 23:50:00+01:00")
        assert _monthly_snapshots(hass) == {}
        await _ticked(coord, freezer, "2026-11-01 00:00:40+01:00")
        assert _row(hass, entry, "2026-10") == first
        extractor.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, "2026-11-02 09:00:00+01:00")
        assert _row(hass, entry, "2026-10") == reissue
        # A second entry still holding the first edition leaves it.
        other = _bolt_entry("bolt_online")
        behind = _started(hass, other)
        behind._set_snapshot(first)
        behind._snapshot_fetched_at = dt_util.utcnow()
        behind._file_ended_card(first, behind._card_read_on())
        assert _row(hass, other, "2026-10") == reissue


async def test_the_last_card_of_a_month_is_the_one_filed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt's fixed card of March 2026 was put up again on the 14th at another
    price, and the month is billed on the one in force on its last day."""
    first = _bolt("bolt_fix", "bolt_fix_2026-03.pdf")
    second = _bolt("bolt_fix", "bolt_fix_2026-03_2.pdf")
    assert first.energy != second.energy
    entry = _bolt_entry("bolt_fix")
    coord = _started(hass, entry)
    with _online("bolt", first, second) as extractor:
        await _ticked(coord, freezer, "2026-03-02 09:00:00+01:00")
        extractor.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, "2026-03-14 09:00:00+01:00")
        await _ticked(coord, freezer, "2026-04-01 00:00:40+02:00")
    assert _row(hass, entry, "2026-03") == second


async def test_a_card_served_past_its_month_is_not_the_next_one_s(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A supplier late with its next card serves last month's: it is filed
    once, under its own month, whatever month it is still served in."""
    november = _dots("2026-11")
    entry = _dots_entry()
    coord = _started(hass, entry)
    with _online("dots", november) as extractor:
        for when in (_LAST_TICK, _FIRST_TICK, "2027-01-02 09:00:00+01:00"):
            await _ticked(coord, freezer, when)
        assert [key[3] for key in _monthly_snapshots(hass)] == ["2026-11"]
        # Read since, it is not filed over again on the next tick.
        read = await month_card(
            hass, MagicMock(), extractor, _INSIGHTS, "flanders", _NOVEMBER, entry
        )
        assert read is not None
        key = (*coord._supplier_tuple, "2026-11")
        kept = _monthly_snapshots(hass)[key]
        await _ticked(coord, freezer, "2027-01-02 10:00:00+01:00")
        assert _monthly_snapshots(hass)[key] is kept


async def test_a_card_put_up_early_is_not_the_month_s_before(
    hass: HomeAssistant, freezer: Any
) -> None:
    """December's card read on 30 November by an entry set up that day."""
    entry = _dots_entry()
    coord = _started(hass, entry)
    with _online("dots", _dots("2026-12")):
        for when in (_LAST_TICK, _FIRST_TICK):
            await _ticked(coord, freezer, when)
    assert _monthly_snapshots(hass) == {}


async def test_a_card_that_names_no_month_goes_by_the_last_it_was_in_force(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt's fixed cards of early 2026 print no date. One stays in force until
    another replaces it, so it is each month's it was served in, by the day
    Bolt last confirmed it."""
    card = _bolt("bolt_fix", "bolt_fix_2026-03.pdf")
    assert (card.valid_until, card.publication_label) == (None, "")
    entry = _bolt_entry("bolt_fix")
    coord = _started(hass, entry)
    with _online("bolt", card):
        await _ticked(coord, freezer, "2026-03-31 23:50:00+02:00")
        await _ticked(coord, freezer, "2026-04-01 00:00:40+02:00")
        assert [key[3] for key in _monthly_snapshots(hass)] == ["2026-03"]
        await _ticked(coord, freezer, "2026-04-30 23:50:00+02:00")
        await _ticked(coord, freezer, "2026-05-01 00:00:40+02:00")
    assert [key[3] for key in _monthly_snapshots(hass)] == ["2026-03", "2026-04"]


async def test_a_title_naming_the_month_an_index_settled_is_no_month_s(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Ecopower's November card is out once November is over and prices the
    entry until December's is, which would file it as December's by the day
    it was last confirmed. Its site keeps each month's."""
    card = ecopower.parse_snapshot(
        fixture_text("ecopower_burgerstroom_nov.pdf", layout=True), "t://", "2026-11"
    )
    entry = make_entry(
        supplier="ecopower",
        contract="ecopower_burgerstroom",
        region="flanders",
        dso="fluvius_antwerpen",
        card_archive=False,
    )
    coord = _started(hass, entry)
    with _online("ecopower", card):
        await _ticked(coord, freezer, "2026-12-31 23:50:00+01:00")
        await _ticked(coord, freezer, "2027-01-01 00:00:40+01:00")
    assert _monthly_snapshots(hass) == {}


@pytest.mark.parametrize("case", ["archive on", "archive row", "settings moved"])
async def test_a_card_that_is_not_filed(
    hass: HomeAssistant, freezer: Any, case: str
) -> None:
    """With the archive on nothing changes. A row of it held as the entry's
    card, its reading of an image too, is no card the supplier gave, and
    settings saved since the coordinator started name another contract."""
    november, december = _dots("2026-11"), _dots("2026-12")
    entry = _dots_entry(card_archive=case == "archive on")
    coord = _started(hass, entry)
    with _online("dots", november, december) as extractor:
        await _ticked(coord, freezer, _LAST_TICK)
        extractor.fetch.next()  # type: ignore[attr-defined]
        if case == "archive row":
            coord._hold_archived_card(
                ArchivedCard(snapshot=november, read_by_ocr=True), dt_util.utcnow()
            )
        if case == "settings moved":
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "contract": "dots_dynamic"}
            )
        await _ticked(coord, freezer, _FIRST_TICK)
    assert coord._snapshot_raw is december
    assert _monthly_snapshots(hass) == {}


async def test_a_supplier_that_left_the_market_has_its_last_card_filed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Nothing is fetched for one any more, and the card held stays in hand."""
    entry = _dots_entry()
    coord = _started(hass, entry)
    with _online("dots", _dots("2026-11")):
        await _ticked(coord, freezer, _LAST_TICK)
        with patch.object(coord, "_supply_ended", return_value=True):
            await _ticked(coord, freezer, _FIRST_TICK)
    assert _row(hass, entry, "2026-11") == _dots("2026-11")


async def test_the_month_s_own_answer_takes_its_place(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The supplier is asked for the month once a day, and an entry that may
    ask the project's archive asks that first. Neither answer gives way to a
    card held."""
    november = _dots("2026-11")
    given = replace(november, source_url="the supplier's")
    stored = replace(november, source_url="the archive's")
    entry, sibling = _dots_entry(), _dots_entry(card_archive=True)
    coord = _started(hass, entry)
    asked: list[date] = []
    answers: list[SupplierSnapshot | None] = [None, given]

    async def fetch_for_month(*args: Any) -> SupplierSnapshot | None:
        asked.append(args[-1])
        return answers.pop(0)

    async def archived(*_a: Any) -> ArchivedCard:
        return ArchivedCard(snapshot=stored, read_by_ocr=False)

    corrected = replace(november, source_url="t://again")
    with _online("dots", november, corrected) as served:
        extractor = replace(served, fetch_for_month=fetch_for_month)

        async def read(reader: MockConfigEntry) -> str:
            args = (hass, MagicMock(), extractor, _INSIGHTS, "flanders", _NOVEMBER)
            card = await month_card(*args, reader)
            assert card is not None
            return card.source_url

        await _ticked(coord, freezer, _LAST_TICK)
        await _ticked(coord, freezer, _FIRST_TICK)
        assert await read(entry) == "t://" and not asked
        freezer.move_to("2026-12-02 00:01:00+01:00")
        assert [await read(entry), await read(entry)] == ["t://", "t://"]
        assert asked == [_NOVEMBER]
        freezer.move_to("2026-12-03 00:02:00+01:00")
        assert await read(entry) == "the supplier's"
        coord._filed_card = None
        await _ticked(coord, freezer, "2026-12-03 01:00:00+01:00")
        assert await read(entry) == "the supplier's"
        with patch.object(snapshot_months, "_archived_card_from_github", archived):
            assert await read(sibling) == "the archive's"
        served.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, "2026-12-03 02:00:00+01:00")
        assert coord._snapshot_raw is corrected
        assert await read(entry) == "the archive's"


async def test_a_month_settled_in_place_keeps_the_card_held(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Where months settle in place the supplier's copy of a past one lacks
    what its live card printed, so the card held is settled, as the archive's
    live capture is, and the supplier asked for nothing."""
    october = _bolt("bolt_online", "bolt_online_oct_reissue.pdf")
    entry = _bolt_entry("bolt_online")
    coord = _started(hass, entry)

    async def fetch_for_month(*_a: Any) -> SupplierSnapshot:
        raise AssertionError("the supplier was asked for its copy")

    async def settle_month(*args: Any) -> SupplierSnapshot:
        assert args[-2] == date(2026, 10, 1)
        return replace(args[-1], energy=replace(args[-1].energy, index_realised=0.1))

    with _online("bolt", october) as served:
        extractor = replace(
            served, fetch_for_month=fetch_for_month, settle_month=settle_month
        )
        await _ticked(coord, freezer, "2026-10-31 23:50:00+01:00")
        await _ticked(coord, freezer, "2026-11-01 00:00:40+01:00")
        hass.data[DOMAIN]["snapshot_cache"].clear()
        freezer.move_to("2026-11-02 00:01:00+01:00")
        await month_card(
            hass,
            MagicMock(),
            extractor,
            "bolt_online",
            "flanders",
            date(2026, 10, 1),
            entry,
        )
    row = _monthly_snapshots(hass)[(*coord._supplier_tuple, "2026-10")]
    energy: Any = october.energy
    assert row is not None and not row.provisional
    assert row == replace(october, energy=replace(energy, index_realised=0.1))


@pytest.mark.usefixtures("hass_storage")
@pytest.mark.parametrize("kept", [True, False], ids=["kept copy", "no copy"])
@pytest.mark.parametrize("how", ["update", "refresh"])
async def test_a_card_held_gives_way_once_asked_for_again(
    hass: HomeAssistant,
    freezer: Any,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    kept: bool,
) -> None:
    """TotalEnergies keeps its past cards. The refresh action, or a parser that
    reads one better, never reached a month held as it ended: nothing asked for
    it again."""
    text = fixture_text("totalenergies_mycomfort_w_2026-05.pdf", layout=True)
    card = totalenergies.parse_snapshot("totalenergies_mycomfort", text, "wallonia")
    copy = replace(card, source_url="t://the supplier's copy")
    may = date(2026, 5, 1)
    entry = make_entry(
        supplier="totalenergies",
        contract="totalenergies_mycomfort",
        region="wallonia",
        dso="aieg",
        card_archive=False,
    )
    coord = _started(hass, entry)
    asked: list[date] = []

    async def fetch_for_month(*args: Any) -> SupplierSnapshot | None:
        asked.append(args[-1])
        return copy if kept else None

    async def settle_month(*args: Any) -> SupplierSnapshot:
        return replace(args[-1], energy=replace(args[-1].energy, index_realised=0.1))

    june = replace(card, publication_label="juin 2026")
    with _online("totalenergies", card, june) as served:
        extractor = replace(
            served, fetch_for_month=fetch_for_month, settle_month=settle_month
        )

        async def read(when: str) -> str:
            freezer.move_to(when)
            contract = entry.data["contract"]
            args = (hass, MagicMock(), extractor, contract, "wallonia", may, entry)
            found = await month_card(*args)
            assert found is not None
            return found.source_url

        await _ticked(coord, freezer, "2026-05-31 23:50:00+02:00")
        served.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, "2026-06-01 00:00:40+02:00")
        assert await read("2026-06-02 00:01:00+02:00") == card.source_url
        assert await read("2026-06-20 09:00:00+02:00") == card.source_url
        assert not asked
        await coord._save_persistent()
        if how == "refresh":
            recall_monthly_rows(hass, coord._supplier_tuple)
        else:
            newer = _SNAPSHOT_SCHEMA_VERSION + 1
            for module in (snapshot_codec, snapshot_month_rows):
                monkeypatch.setattr(module, "_SNAPSHOT_SCHEMA_VERSION", newer)
            await _restarted(hass, entry)
        answer = copy.source_url if kept else card.source_url
        assert await read("2026-06-21 09:00:00+02:00") == answer
        assert asked == [may]
        assert await read("2026-09-22 09:00:00+02:00") == answer
        assert asked == [may]


@pytest.mark.usefixtures("hass_storage")
@pytest.mark.parametrize("how", ["update", "refresh"])
async def test_a_card_held_keeps_its_campaign(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Luminus serves a past month without its campaign for new customers, so
    its copy never takes the place of a card held that has one."""
    text = fixture_text("luminus_maxxfix_v_dec.pdf")
    card = luminus.parse_snapshot("luminus_maxxfix", text, "flanders", "live")
    assert card.welcome_credit_new_customers
    entry = make_entry(
        supplier="luminus",
        contract="luminus_maxxfix",
        region="flanders",
        dso="fluvius_antwerpen",
        card_archive=False,
    )
    coord = _started(hass, entry)

    async def fetch_for_month(*_a: Any) -> SupplierSnapshot:
        return replace(card, welcome_credit_kwh=None)

    january = replace(card, publication_label="janvier 2027", valid_until=None)
    with _online("luminus", card, january) as served:
        extractor = replace(served, fetch_for_month=fetch_for_month)
        await _ticked(coord, freezer, "2026-12-31 23:50:00+01:00")
        served.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, "2027-01-01 00:00:40+01:00")
        await coord._save_persistent()
        if how == "refresh":
            recall_monthly_rows(hass, coord._supplier_tuple)
        else:
            newer = _SNAPSHOT_SCHEMA_VERSION + 1
            for module in (snapshot_codec, snapshot_month_rows):
                monkeypatch.setattr(module, "_SNAPSHOT_SCHEMA_VERSION", newer)
            await _restarted(hass, entry)
        freezer.move_to("2027-01-06 09:00:00+01:00")
        args = (hass, MagicMock(), extractor, "luminus_maxxfix", "flanders")
        found = await month_card(*args, date(2026, 12, 1), entry)
    assert found is not None
    assert found.welcome_credit_kwh == card.welcome_credit_kwh == 675
    assert _row(hass, entry, "2026-12") == card


@pytest.mark.usefixtures("hass_storage")
@pytest.mark.parametrize("kept", [True, False], ids=["kept copy", "no copy"])
async def test_a_card_last_read_before_its_month_ended_is_asked_for(
    hass: HomeAssistant, freezer: Any, kept: bool
) -> None:
    """Home Assistant was off from 10 March to 2 April 2026, and Bolt put its
    fixed card up again on the 14th at another price: the supplier is asked
    which card the month ended on."""
    first = _bolt("bolt_fix", "bolt_fix_2026-03.pdf")
    second = _bolt("bolt_fix", "bolt_fix_2026-03_2.pdf")
    assert first.energy != second.energy
    entry = _bolt_entry("bolt_fix")
    coord = _started(hass, entry)
    asked: list[date] = []

    async def fetch_for_month(*args: Any) -> SupplierSnapshot | None:
        asked.append(args[-1])
        return second if kept else None

    with _online("bolt", first, second) as served:
        extractor = replace(served, fetch_for_month=fetch_for_month)
        await _ticked(coord, freezer, "2026-03-10 09:00:00+01:00")
        await coord._save_persistent()
        served.fetch.next()  # type: ignore[attr-defined]
        freezer.move_to("2026-04-02 09:00:00+02:00")
        coord = await _restarted(hass, entry)
        await coord._maybe_refresh_snapshot()
        march = date(2026, 3, 1)
        args = (hass, MagicMock(), extractor, "bolt_fix", "flanders", march, entry)
        for day in (2, 4, 20):
            freezer.move_to(f"2026-04-{day:02} 10:00:00+02:00")
            found = await month_card(*args)
            assert found is not None
            assert found.energy == (second if kept else first).energy
    assert asked == [march]


async def test_a_tick_that_ends_after_midnight_files_the_card_it_replaced(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The closing tick of the month begins at 23:59: too early to file the
    card as it began, and the next month's is in hand as it ends."""
    december = replace(
        _bolt("bolt_online", "bolt_online_oct_reissue.pdf"),
        publication_label="Décembre 2026",
    )
    january = _bolt("bolt_online", "bolt_online_jan_2027.pdf")
    entry = _bolt_entry("bolt_online")
    coord = _started(hass, entry)
    with _online("bolt", december, january) as served:
        await _ticked(coord, freezer, "2026-12-31 22:59:00+01:00")
        served.fetch.next()  # type: ignore[attr-defined]
        fetch = served.fetch

        async def slow(*args: Any) -> SupplierSnapshot:
            freezer.move_to("2027-01-01 00:00:05+01:00")
            return await fetch(*args)

        with patch(
            "custom_components.be_electricity_prices.coordinator_snapshot.get_extractor",
            return_value=replace(served, fetch=slow),
        ):
            await _ticked(coord, freezer, "2026-12-31 23:59:25+01:00")
    assert coord._snapshot_raw is january
    assert _row(hass, entry, "2026-12") == december


async def test_an_archive_without_the_month_is_asked_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The archive may file a month some days late: a second entry, which may
    ask it, bills the card held until it has one, a fixed card too, which has
    nothing left to settle."""
    october = _bolt("bolt_plenty_fix", "bolt_plenty_fix_oct.pdf")
    stored = replace(october, source_url="the archive's")
    entry = _bolt_entry("bolt_plenty_fix")
    sibling = _bolt_entry("bolt_plenty_fix", card_archive=True)
    coord = _started(hass, entry)
    answers = [None, ArchivedCard(snapshot=stored, read_by_ocr=False)]

    async def archived(*_a: Any) -> ArchivedCard | None:
        return answers.pop(0)

    async def fetch_for_month(*_a: Any) -> None:
        return None

    with (
        _online("bolt", october) as served,
        patch.object(snapshot_months, "_archived_card_from_github", archived),
    ):
        extractor = replace(served, fetch_for_month=fetch_for_month)

        async def read() -> str:
            card = await month_card(
                hass,
                MagicMock(),
                extractor,
                "bolt_plenty_fix",
                "flanders",
                date(2026, 10, 1),
                sibling,
            )
            assert card is not None
            return card.source_url

        await _ticked(coord, freezer, "2026-10-31 23:50:00+01:00")
        await _ticked(coord, freezer, "2026-11-01 00:00:40+01:00")
        assert [await read(), await read()] == [october.source_url] * 2
        freezer.move_to("2026-11-02 00:01:00+01:00")
        assert await read() == "the archive's"


async def test_a_correction_outlives_a_read_under_way(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month being read as its card is corrected answers for the card before
    it, and is asked again."""
    first, reissue = _october_editions()
    entry = _bolt_entry("bolt_online")
    coord = _started(hass, entry)
    asked, answer = asyncio.Event(), asyncio.Event()

    async def settle_month(*args: Any) -> SupplierSnapshot:
        asked.set()
        await answer.wait()
        settled: SupplierSnapshot = args[-1]
        return settled

    with _online("bolt", first, reissue) as served:
        extractor = replace(served, settle_month=settle_month)
        await _ticked(coord, freezer, "2026-10-31 23:50:00+01:00")
        await _ticked(coord, freezer, "2026-11-01 00:00:40+01:00")
        hass.data[DOMAIN]["snapshot_cache"].clear()
        args = (hass, MagicMock(), extractor, "bolt_online", "flanders")
        freezer.move_to("2026-11-02 00:01:00+01:00")
        read = hass.async_create_task(month_card(*args, date(2026, 10, 1), entry))
        await asked.wait()
        served.fetch.next()  # type: ignore[attr-defined]
        await _ticked(coord, freezer, "2026-11-02 09:00:00+01:00")
        answer.set()
        await read
    assert _row(hass, entry, "2026-10") == reissue


@pytest.mark.usefixtures("hass_storage")
async def test_the_store_keeps_a_card_held_for_a_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The store writes the running year's months and the signing one, and any
    other can be asked for again. A card held as its month ended cannot."""
    november = _dots("2026-11")
    entry = _dots_entry()
    coord = _started(hass, entry)
    with _online("dots", november):
        await _ticked(coord, freezer, _LAST_TICK)
        await _ticked(coord, freezer, "2027-01-04 09:00:00+01:00")
    await coord._save_persistent()
    freezer.move_to("2027-11-30 12:00:00+01:00")
    assert _NOVEMBER in coord._persisted_months(dt_util.now().date())
    freezer.move_to("2027-12-01 12:00:00+01:00")
    assert _NOVEMBER not in coord._persisted_months(dt_util.now().date())
    freezer.move_to("2027-01-05 09:00:00+01:00")
    await _restarted(hass, entry)
    assert _row(hass, entry, "2026-11") == november
    source = _monthly_sources(hass)[(*coord._supplier_tuple, "2026-11")]
    assert (source.giver, source.asked) == ("held", False)


async def test_a_card_held_outlives_a_schema_bump(
    hass: HomeAssistant, freezer: Any, hass_storage: dict[str, Any]
) -> None:
    """A month's row an older parser read is dropped and asked for again. No
    one may have a card held to give again, so it stays, for its own contract."""
    november = _dots("2026-11")
    entry = _dots_entry()
    coord = _started(hass, entry)
    with _online("dots", november):
        await _ticked(coord, freezer, _LAST_TICK)
        await _ticked(coord, freezer, _FIRST_TICK)
    await coord._save_persistent()
    saved = hass_storage[coord._store.key]["data"]
    row = saved["monthly_cards"]["2026-11"]
    row["_schema_version"] = _SNAPSHOT_SCHEMA_VERSION - 1
    await _restarted(hass, entry)
    assert _row(hass, entry, "2026-11") == november
    row["_giver"] = "supplier"
    await _restarted(hass, entry)
    assert _row(hass, entry, "2026-11") is None
    row["_giver"] = "held"
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "contract": "dots_dynamic"}
    )
    await _restarted(hass, entry)
    assert _monthly_snapshots(hass) == {}


async def test_the_refresh_action_leaves_the_card_held(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Recalled with the other months, it bills its month until another
    answers, and nobody does."""
    entry = _dots_entry()
    coord = _started(hass, entry)
    with _online("dots", _dots("2026-11")) as extractor:
        await _ticked(coord, freezer, _LAST_TICK)
        await _ticked(coord, freezer, _FIRST_TICK)
        recall_monthly_rows(hass, coord._supplier_tuple)
        card = await month_card(
            hass, MagicMock(), extractor, _INSIGHTS, "flanders", _NOVEMBER, entry
        )
    assert card is not None and card.publication_label == "november 2026"
