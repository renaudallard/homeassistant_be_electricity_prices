"""The CREG's home charging reimbursement rate, and the sensor that carries it."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import creg_ev
from custom_components.be_electricity_prices.cohort import _CohortLegs
from custom_components.be_electricity_prices.const import (
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.coordinator_data import CoordinatorData
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.sensor import (
    EV_RATE_SENSORS,
    BePriceSensor,
    async_setup_entry,
)
from tests import FakeBody, make_entry, make_snapshot

_FIXTURE = Path(__file__).parent / "fixtures" / "creg_tariff_ev.csv"


def _csv() -> str:
    return _FIXTURE.read_text(encoding="utf-8-sig")


@pytest.fixture(autouse=True)
def _clear_creg_cache() -> Iterator[None]:
    """The module keeps one table for the life of the process.

    The lock is cleared with it, for the reason the Brugel tests give: an
    uncontended ``asyncio.Lock`` binds no loop, so one left behind fails the
    next test that contends it, and nothing before.
    """
    creg_ev._table.clear()
    creg_ev._fetched_quarter = None
    creg_ev._failed_at = None
    creg_ev._lock = None
    creg_ev._loaded = False
    yield
    creg_ev._table.clear()
    creg_ev._fetched_quarter = None
    creg_ev._failed_at = None
    creg_ev._lock = None
    creg_ev._loaded = False


def test_the_published_file_reads_as_the_page_prints_it() -> None:
    """The page prints Q4/2026 as 32,25 / 36,88 / 37,79 and Q3 as 32,22 / 37,19 / 37,83."""
    table = creg_ev.parse(_csv())
    q4 = date(2026, 10, 1)
    q3 = date(2026, 7, 1)
    assert table[REGION_FLANDERS][q4] == pytest.approx(0.3225)
    assert table[REGION_BRUSSELS][q4] == pytest.approx(0.3688)
    assert table[REGION_WALLONIA][q4] == pytest.approx(0.3779)
    assert table[REGION_WALLONIA][q3] == pytest.approx(0.3783)
    # Q1/2025, the first quarter the tolerance covered: August to October 2024.
    assert table[REGION_WALLONIA][date(2025, 1, 1)] == pytest.approx(0.3256)


def test_every_quarter_is_the_figure_the_circular_prints() -> None:
    """The SPF's own figures, from circular 2024/C/77 and its addenda.

    They are what an employer is held to, and the SPF computes them from the
    monthly prices. The CREG's mean column rounds differently and says 36,18
    for Wallonia in Q2/2025, where the circular says 36,17.
    """
    circular = {
        date(2025, 1, 1): (28.22, 32.94, 32.56),
        date(2025, 4, 1): (31.94, 35.85, 36.17),
        date(2025, 7, 1): (34.56, 37.87, 38.43),
        date(2025, 10, 1): (30.70, 33.56, 34.57),
        date(2026, 1, 1): (31.32, 34.26, 35.23),
        date(2026, 4, 1): (31.91, 35.55, 36.36),
        date(2026, 7, 1): (32.22, 37.19, 37.83),
    }
    table = creg_ev.parse(_csv())
    for quarter, cents in circular.items():
        for region, figure in zip(
            (REGION_FLANDERS, REGION_BRUSSELS, REGION_WALLONIA), cents, strict=True
        ):
            assert table[region][quarter] == round(figure / 100, 6), (
                region,
                quarter,
            )


def test_a_quarter_is_priced_off_the_three_months_before_it() -> None:
    """The rate of Q4/2026 is the mean of May, June and July.

    The three-month lead is what makes the rate known before its quarter
    starts; read a month as the rate of its own quarter and every quarter
    would be billed at the one before it.
    """
    table = creg_ev.parse(_csv())
    # May, June and July 2026 for Wallonia, as the file prints them.
    assert table[REGION_WALLONIA][date(2026, 10, 1)] == pytest.approx(
        (36.53 + 37.74 + 39.1) / 3 / 100, abs=5e-5
    )
    # And nothing lands on a month that starts no quarter.
    for rows in table.values():
        assert all(start.month in (1, 4, 7, 10) for start in rows)


def test_the_mean_column_is_not_read() -> None:
    """Blanking the CREG's means changes nothing: the monthly prices decide."""
    lines = _csv().splitlines()
    blanked = []
    for line in lines:
        cells = line.split(";")
        if len(cells) == 8 and cells[0].isdigit():
            cells[3] = cells[5] = cells[7] = ""
        blanked.append(";".join(cells))
    assert creg_ev.parse("\r\n".join(blanked)) == creg_ev.parse(_csv())


def test_a_header_a_blank_line_and_a_footnote_cost_nothing() -> None:
    text = (
        "﻿Year;Month;a;b;c;d;e;f\r\n"
        "\r\n"
        "2026;7;33,65;32,25;38,22;36,88;39,1;37,79\r\n"
        "2026;6;32,17;;36,86;;37,74;\r\n"
        "2026;5;30,93;;35,57;;36,53;\r\n"
        "Source: CREG\r\n"
    )
    table = creg_ev.parse(text)
    assert table == {
        REGION_FLANDERS: {date(2026, 10, 1): 0.3225},
        REGION_BRUSSELS: {date(2026, 10, 1): 0.3688},
        REGION_WALLONIA: {date(2026, 10, 1): 0.3779},
    }


def test_a_figure_in_the_wrong_unit_is_dropped_and_the_rest_kept() -> None:
    """One misread cell must not empty the table: 377,4 is EUR/MWh, not cents."""
    text = (
        "2026;7;33,65;32,25;38,22;36,88;39,1;37,79\r\n"
        "2026;6;32,17;;36,86;;377,4;\r\n"
        "2026;5;30,93;;35,57;;36,53;\r\n"
    )
    table = creg_ev.parse(text)
    assert REGION_WALLONIA not in table
    assert table[REGION_FLANDERS] == {date(2026, 10, 1): 0.3225}


def test_a_quarter_missing_a_month_is_not_priced() -> None:
    """Two months of three are not the SPF's figure, whatever the mean says."""
    text = (
        "2026;7;33,65;32,25;38,22;36,88;39,1;37,79\r\n2026;5;30,93;;35,57;;36,53;\r\n"
    )
    assert creg_ev.parse(text) == {}


def test_the_rate_for_a_day_is_the_rate_of_its_quarter() -> None:
    creg_ev._table.update(creg_ev.parse(_csv()))
    assert creg_ev.rate_for(REGION_WALLONIA, date(2026, 9, 23)) == pytest.approx(0.3783)
    assert creg_ev.rate_for(REGION_WALLONIA, date(2026, 10, 1)) == pytest.approx(0.3779)
    assert creg_ev.rate_for(REGION_WALLONIA, date(2026, 12, 31)) == pytest.approx(
        0.3779
    )
    assert creg_ev.rate_for(REGION_WALLONIA, date(2027, 1, 1)) is None
    assert creg_ev.rate_for("elsewhere", date(2026, 9, 23)) is None


def test_the_history_is_oldest_first() -> None:
    creg_ev._table.update(creg_ev.parse(_csv()))
    starts = [start for start, _ in creg_ev.history(REGION_FLANDERS)]
    assert starts == sorted(starts)
    assert starts[0] == date(2025, 1, 1)


class _Response:
    def __init__(self, body: bytes, status: int) -> None:
        self.status = status
        self.content_length = None
        self.headers: dict[str, str] = {}
        self.content = FakeBody(body)

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False


class _Session:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self._status = status
        self.calls = 0

    def get(self, *_a: object, **_k: object) -> _Response:
        self.calls += 1
        return _Response(self._body, self._status)


@pytest.mark.parametrize(
    ("label", "body", "status"),
    [
        ("a maintenance page answered with 200", b"<html>maintenance</html>", 200),
        ("an empty body", b"", 200),
        ("a missing file", b"", 404),
        ("bytes that are not text", b"\xff\xfe\x00\x01", 200),
    ],
)
async def test_a_body_that_is_not_the_file_never_raises(
    hass: HomeAssistant, label: str, body: bytes, status: int
) -> None:
    """The fetch runs inside the coordinator tick; nothing may escape it."""
    session = _Session(body, status)
    assert await creg_ev.ensure_rates(hass, session, date(2026, 9, 23)) is False, label  # type: ignore[arg-type]
    assert creg_ev.rate_for(REGION_WALLONIA, date(2026, 9, 23)) is None


async def test_a_failure_is_only_attempted_once(hass: HomeAssistant) -> None:
    session = _Session(b"<html>nope</html>")
    await creg_ev.ensure_rates(hass, session, date(2026, 9, 23))  # type: ignore[arg-type]
    assert creg_ev._failed_at is not None
    after_first = session.calls
    assert after_first == 1
    await creg_ev.ensure_rates(hass, session, date(2026, 9, 23))  # type: ignore[arg-type]
    assert session.calls == after_first, "the backoff did not hold"


async def test_a_good_file_is_fetched_once_a_quarter_and_kept(
    hass: HomeAssistant,
) -> None:
    """The file gains a row four times a year; a download an hour buys nothing."""
    session = _Session(_FIXTURE.read_bytes())
    assert await creg_ev.ensure_rates(hass, session, date(2026, 9, 23)) is True  # type: ignore[arg-type]
    assert session.calls == 1
    assert await creg_ev.ensure_rates(hass, session, date(2026, 9, 30)) is True  # type: ignore[arg-type]
    assert session.calls == 1, "a cached quarter was fetched twice"
    # The next quarter asks again, once.
    assert await creg_ev.ensure_rates(hass, session, date(2026, 10, 1)) is True  # type: ignore[arg-type]
    assert session.calls == 2
    assert creg_ev.rate_for(REGION_BRUSSELS, date(2026, 10, 1)) == pytest.approx(0.3688)


async def test_a_failed_refetch_keeps_last_quarters_table(hass: HomeAssistant) -> None:
    """A table that still answers is better than an empty one."""
    good = _Session(_FIXTURE.read_bytes())
    await creg_ev.ensure_rates(hass, good, date(2026, 9, 23))  # type: ignore[arg-type]
    bad = _Session(b"<html>down</html>")
    assert await creg_ev.ensure_rates(hass, bad, date(2026, 10, 1)) is True  # type: ignore[arg-type]
    assert creg_ev.rate_for(REGION_WALLONIA, date(2026, 10, 1)) == pytest.approx(0.3779)
    # And the table is asked for again once the backoff has passed, not before.
    assert creg_ev._failed_at is not None
    assert (dt_util.utcnow() - creg_ev._failed_at).total_seconds() < 5


async def test_a_file_without_the_running_quarter_is_asked_again(
    hass: HomeAssistant,
) -> None:
    """A file read before the CREG added the running quarter is not kept for
    the rest of it, or the sensor would stay unavailable for three months
    after the row appeared."""
    session = _Session(_FIXTURE.read_bytes())
    assert await creg_ev.ensure_rates(hass, session, date(2026, 12, 31)) is True  # type: ignore[arg-type]
    # The first day of Q1/2027, before the CREG has added it: the table read
    # last quarter keeps answering for the quarters it holds.
    assert await creg_ev.ensure_rates(hass, session, date(2027, 1, 1)) is False  # type: ignore[arg-type]
    assert session.calls == 2
    assert creg_ev.history(REGION_WALLONIA)[-1] == (date(2026, 10, 1), 0.3779)
    # Within the backoff, nothing more is asked.
    assert await creg_ev.ensure_rates(hass, session, date(2027, 1, 1)) is False  # type: ignore[arg-type]
    assert session.calls == 2
    # The CREG adds August to October 2026, and the backoff runs out.
    session._body += (
        b"2026;10;31,00;;36,00;;37,00;\r\n"
        b"2026;9;32,00;;37,00;;38,00;\r\n"
        b"2026;8;33,00;;38,00;;39,00;\r\n"
    )
    assert creg_ev._failed_at is not None
    creg_ev._failed_at -= timedelta(seconds=creg_ev._FAILURE_RETRY_S)
    assert await creg_ev.ensure_rates(hass, session, date(2027, 1, 2)) is True  # type: ignore[arg-type]
    assert session.calls == 3
    assert creg_ev.rate_for(REGION_WALLONIA, date(2027, 1, 2)) == pytest.approx(0.38)
    # And that file is kept for the rest of the quarter.
    assert await creg_ev.ensure_rates(hass, session, date(2027, 3, 31)) is True  # type: ignore[arg-type]
    assert session.calls == 3


async def test_a_quarter_one_region_does_not_price_yet_is_asked_again(
    hass: HomeAssistant,
) -> None:
    """A quarter was settled as soon as any region priced it, so a region
    whose cell was still empty read as unavailable until the next quarter.
    The regions the file prices answer at once, and it is read again after
    the backoff until the last one does."""
    rows = (
        b"2026;10;31,00;;36,00;;{}\r\n"
        b"2026;9;32,00;;37,00;;38,00;\r\n"
        b"2026;8;33,00;;38,00;;39,00;\r\n"
    )
    session = _Session(_FIXTURE.read_bytes() + rows.replace(b"{}", b";"))
    assert await creg_ev.ensure_rates(hass, session, date(2027, 1, 2)) is True  # type: ignore[arg-type]
    assert creg_ev.rate_for(REGION_FLANDERS, date(2027, 1, 2)) == pytest.approx(0.32)
    assert creg_ev.rate_for(REGION_WALLONIA, date(2027, 1, 2)) is None
    assert creg_ev._fetched_quarter != date(2027, 1, 1)
    # Within the backoff, nothing more is asked.
    await creg_ev.ensure_rates(hass, session, date(2027, 1, 2))  # type: ignore[arg-type]
    assert session.calls == 1
    # The CREG fills the cell in, and the backoff runs out.
    session._body = _FIXTURE.read_bytes() + rows.replace(b"{}", b"37,00;")
    assert creg_ev._failed_at is not None
    creg_ev._failed_at -= timedelta(seconds=creg_ev._FAILURE_RETRY_S)
    await creg_ev.ensure_rates(hass, session, date(2027, 1, 3))  # type: ignore[arg-type]
    assert session.calls == 2
    assert creg_ev.rate_for(REGION_WALLONIA, date(2027, 1, 3)) == pytest.approx(0.38)
    assert creg_ev._fetched_quarter == date(2027, 1, 1)


def _restart() -> None:
    """What a Home Assistant restart does to the module: the table is gone."""
    creg_ev._table.clear()
    creg_ev._fetched_quarter = None
    creg_ev._failed_at = None
    creg_ev._lock = None
    creg_ev._loaded = False


async def test_a_restart_reuses_the_quarter_already_read(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The table lived in memory only, so every restart or reload read the
    file again, which is not "once a quarter" as the box says, and a restart
    while creg.be was down left the sensor unavailable until it came back."""
    good = _Session(_FIXTURE.read_bytes())
    assert await creg_ev.ensure_rates(hass, good, date(2026, 9, 23)) is True  # type: ignore[arg-type]
    _restart()
    down = _Session(b"<html>down</html>", 503)
    assert await creg_ev.ensure_rates(hass, down, date(2026, 9, 24)) is True  # type: ignore[arg-type]
    assert down.calls == 0
    assert creg_ev.rate_for(REGION_WALLONIA, date(2026, 9, 24)) == pytest.approx(0.3783)
    # The next quarter is a new question, asked of the file once.
    assert await creg_ev.ensure_rates(hass, good, date(2026, 10, 1)) is True  # type: ignore[arg-type]
    assert good.calls == 2


async def test_a_store_read_cut_short_is_read_again(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Setup gives what the regulators publish one budget. With it spent, the
    read of the stored table was cancelled and the table taken for read, so
    the sensor had no rate until a download worked."""
    good = _Session(_FIXTURE.read_bytes())
    assert await creg_ev.ensure_rates(hass, good, date(2026, 9, 23)) is True  # type: ignore[arg-type]
    _restart()
    down = _Session(b"<html>down</html>", 503)

    async def hangs(_store: Any) -> None:
        await asyncio.sleep(3600)

    with patch.object(Store, "async_load", hangs), pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await creg_ev.ensure_rates(hass, down, date(2026, 9, 24))  # type: ignore[arg-type]
    assert await creg_ev.ensure_rates(hass, down, date(2026, 9, 24)) is True  # type: ignore[arg-type]
    assert down.calls == 0


async def test_a_stored_table_without_the_quarter_it_names_is_ignored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    hass_storage["be_electricity_prices_creg_ev"] = {
        "version": 1,
        "key": "be_electricity_prices_creg_ev",
        "data": {"quarter": "2026-07-01", "rates": {"wallonia": {"x": "y"}}},
    }
    session = _Session(_FIXTURE.read_bytes())
    assert await creg_ev.ensure_rates(hass, session, date(2026, 9, 23)) is True  # type: ignore[arg-type]
    assert session.calls == 1


async def test_the_stored_table_goes_with_the_last_entry(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    await creg_ev.ensure_rates(hass, _Session(_FIXTURE.read_bytes()), date(2026, 9, 23))  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert "be_electricity_prices_creg_ev" in hass_storage
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert "be_electricity_prices_creg_ev" not in hass_storage


def test_the_sensor_reads_the_rate_and_is_unavailable_without_one() -> None:
    (desc,) = EV_RATE_SENSORS
    assert desc.key == "ev_home_charging_rate"
    assert desc.native_unit_of_measurement == "EUR/kWh"
    assert desc.unavailable_when_none
    assert desc.value_fn(CoordinatorData()) is None
    assert (
        desc.value_fn(CoordinatorData(ev_home_charging_rate_eur_per_kwh=0.3783))
        == 0.3783
    )


@pytest.mark.parametrize("ticked", [True, False])
async def test_the_tick_fetches_and_records_the_rate_only_when_asked(
    hass: HomeAssistant, freezer: Any, ticked: bool
) -> None:
    """With the box ticked the file lands during the tick, and the record that
    tick publishes already carries its rate, beside the quarter that rate is
    for. Without it the entry never contacts creg.be."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(region=REGION_WALLONIA, ev_home_charging_rate=ticked)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(energy=FixedRates(single=0.30))
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    downloads: list[date] = []

    async def _download(_hass: object, _session: object, today: date) -> bool:
        downloads.append(today)
        creg_ev._table.update(creg_ev.parse(_csv()))
        return True

    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_tick.ensure_ev_rates",
            _download,
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_tick._cohort_legs",
            AsyncMock(return_value=_CohortLegs(None, None)),
        ),
        patch(
            "custom_components.be_electricity_prices.coordinator_costs."
            "_compute_current_year_cost",
            AsyncMock(return_value=0.0),
        ),
        patch.object(coord, "_save_persistent", AsyncMock()),
    ):
        data = await coord._update_body()

    if ticked:
        assert downloads == [date(2026, 9, 24)]
        assert data.ev_home_charging_rate_eur_per_kwh == pytest.approx(0.3783)
        assert data.ev_home_charging_quarter_start == date(2026, 7, 1)
    else:
        assert downloads == []
        assert data.ev_home_charging_rate_eur_per_kwh is None
        assert data.ev_home_charging_quarter_start is None


@pytest.mark.parametrize("ticked", [True, False])
async def test_the_sensor_exists_only_when_the_box_is_ticked(ticked: bool) -> None:
    """Some households have no company car; the box is off by default."""
    entry = make_entry(ev_home_charging_rate=ticked)
    entry.runtime_data = SimpleNamespace(
        data=CoordinatorData(),
        entry=entry,
        daily_compare=None,
        intended_unique_ids={},
    )
    added: list[Any] = []
    await async_setup_entry(
        None,  # type: ignore[arg-type]
        entry,
        lambda entities: added.extend(entities),  # type: ignore[arg-type]
    )
    keys = {e.entity_description.key for e in added if isinstance(e, BePriceSensor)}
    assert ("ev_home_charging_rate" in keys) is ticked
    # And nothing else moves with it.
    assert "current_price" in keys


def test_the_quarter_shown_is_the_quarter_of_the_rate_shown(freezer: Any) -> None:
    """At 00:00 on the first day of a quarter the slot push re-renders the
    sensor before any tick has run. It must go on naming the quarter its rate
    is for, not the one the clock has moved into."""
    creg_ev._table.update(creg_ev.parse(_csv()))
    data = CoordinatorData(
        ev_home_charging_rate_eur_per_kwh=creg_ev.rate_for(
            REGION_WALLONIA, date(2026, 9, 30)
        ),
        ev_home_charging_quarter_start=date(2026, 7, 1),
    )
    sensor = BePriceSensor(
        SimpleNamespace(  # type: ignore[arg-type]
            data=data,
            entry=SimpleNamespace(
                entry_id="x", data={"region": REGION_WALLONIA}, title="t"
            ),
            last_update_success=True,
        ),
        EV_RATE_SENSORS[0],
    )
    freezer.move_to("2026-10-01 00:00:00+02:00")
    attrs = sensor.extra_state_attributes
    assert sensor.native_value == pytest.approx(0.3783)
    assert attrs["quarter_start"] == "2026-07-01"
    # The next tick moves both at once; the history already holds the rate.
    assert {"quarter_start": "2026-10-01", "rate": 0.3779} in attrs["history"]
