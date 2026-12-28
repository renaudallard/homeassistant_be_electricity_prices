"""The comparison pages while Home Assistant's recorder does not answer.

A busy or locked database answers a meter read with nothing, which reads like
a meter that measured nothing. The nightly ranking publishes none of it; the
two pages somebody opens quoted a home with a year of readings on the 3.500
kWh default, with no feed-in, and told it to wire the sensors it has.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import energy_meters
from custom_components.be_electricity_prices.compare_engine import _SweepEngine
from custom_components.be_electricity_prices.compare_table import (
    DailyCompare,
    RankedRow,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS
from tests import make_entry
from tests.harness import MockConfigEntry
from tests.test_options_flow import (
    _real_coordinator,
    _skip_key_prompt,
    _stub_snapshot,
)

_PER_HOUR = {"sensor.c": 0.5, "sensor.i": 0.25}


class _Recorder:
    """A year and more of two meters, some of whose reads fail."""

    def __init__(self) -> None:
        self.silent: set[tuple[str, str]] = set()

    async def rows(
        self,
        _hass: HomeAssistant,
        entity_id: str,
        start: date,
        end: date,
        period: str,
        *_a: Any,
    ) -> list[dict[str, float]] | None:
        if (entity_id, period) in self.silent:
            return None
        step = timedelta(days=1) if period == "day" else timedelta(hours=1)
        kwh = _PER_HOUR[entity_id] * (24 if period == "day" else 1)
        out: list[dict[str, float]] = []
        at: datetime = dt_util.start_of_local_day(start)
        until = min(dt_util.start_of_local_day(end + timedelta(days=1)), dt_util.now())
        while at < until:
            out.append({"start": at.timestamp(), "change": kwh, "sum": 0.0})
            at = (
                dt_util.start_of_local_day(at.date() + step)
                if period == "day"
                else at + step
            )
        return out


@pytest.fixture
def recorder(freezer: Any) -> Iterator[_Recorder]:
    freezer.move_to("2026-04-29 13:00:00+02:00")
    held = _Recorder()
    cards = {
        sid: replace(
            ext,
            fetch=AsyncMock(return_value=_stub_snapshot(sid, "x", 0.16)),
            probe=None,
        )
        for sid, ext in EXTRACTORS.items()
    }
    whole = _SweepEngine.build_sweep

    def three(self: _SweepEngine) -> Any:
        sweep = whole(self)
        assert isinstance(sweep, dict)
        sweep["candidates"] = sweep["candidates"][:3]
        return sweep

    with (
        patch.dict(EXTRACTORS, cards),
        patch.object(_SweepEngine, "build_sweep", three),
        patch.object(energy_meters, "_query_rows", held.rows),
    ):
        yield held


def _home(
    hass: HomeAssistant, regime: str = "compensation", **meters: Any
) -> MockConfigEntry:
    entry = make_entry(
        solar_regime=regime,
        solar_kva=5.0,
        **(meters or {"consumption_kwh": "sensor.c", "injection_kwh": "sensor.i"}),
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(
        hass, entry, _stub_snapshot("eneco", "power_fix", 0.18)
    )
    return entry


async def _go(hass: HomeAssistant, result: Any, given: Any = None) -> Any:
    """Submit ``given``, leave the day-ahead source empty where one is asked,
    and wait out the progress steps that follow."""
    options = hass.config_entries.options
    result = await options.async_configure(result["flow_id"], given or {})
    result = await _skip_key_prompt(hass, result)
    while result["type"] == data_entry_flow.FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await options.async_configure(result["flow_id"])
    return result


async def _quote(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    """The one-off quote of Cociter Variable, up to the page it ends on."""
    result: Any = await hass.config_entries.options.async_init(entry.entry_id)
    for given in (
        {"next_step_id": "compare"},
        {"supplier": "cociter"},
        {"contract": "cociter_variable"},
        {"meter": "mono"},
        {"solar_regime": entry.data["solar_regime"]},
    ):
        result = await _go(hass, result, given)
    return result


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("silent", [("sensor.c", "day"), ("sensor.i", "day")])
async def test_a_quote_waits_for_the_meters(
    hass: HomeAssistant, recorder: _Recorder, silent: tuple[str, str]
) -> None:
    """One meter that did not answer is enough, and every answer given on the
    way is still there when it does."""
    entry = _home(hass)
    recorder.silent = {silent}
    result = await _quote(hass, entry)
    assert (result["step_id"], result["description_placeholders"]) == (
        "compare_unread",
        None,
    )
    result = await _go(hass, result)
    assert result["step_id"] == "compare_unread", "still not answering"
    recorder.silent = set()
    result = await _go(hass, result)
    assert result["step_id"] == "compare_result"
    page = result["description_placeholders"]
    assert page["compare_contract"] == "Cociter Tarif Variable"
    assert page["consumption_source"].startswith("measured")
    assert "consumption -= 2190 kWh" in page["solar_note"]
    assert page["current_annual"] != "-"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_quote_waits_for_the_hours_too(
    hass: HomeAssistant, recorder: _Recorder
) -> None:
    """The shape of a day weighs a card with more than one rate, and fell back
    to the clock's hours unsaid where its read alone failed."""
    recorder.silent = {("sensor.c", "hour")}
    result = await _quote(hass, _home(hass))
    assert result["step_id"] == "compare_unread"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_ranking_waits_for_the_meters(
    hass: HomeAssistant, recorder: _Recorder
) -> None:
    recorder.silent = {("sensor.c", "day"), ("sensor.i", "day")}
    result: Any = await hass.config_entries.options.async_init(_home(hass).entry_id)
    result = await _go(hass, result, {"next_step_id": "compare_all"})
    assert result["step_id"] == "compare_unread"
    recorder.silent = set()
    result = await _go(hass, result)
    assert result["step_id"] == "compare_all_result"
    ranking = result["description_placeholders"]["ranking"]
    assert ranking.startswith("Priced on a year of 4380 kWh consumed (measured")
    assert "YOUR CONTRACT" in ranking
    assert "\n4. " in ranking


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("box", ["with_ytd", "refresh"])
async def test_a_stored_ranking_outlives_a_read_that_failed(
    hass: HomeAssistant, recorder: _Recorder, box: str
) -> None:
    """The year to date asked of last night's ranking keeps the volume that
    ranking was priced on, and pricing it again reads the household anew."""
    entry = _home(hass)
    stored = DailyCompare(
        rows=(
            RankedRow(label="Mine", annual=900.0, is_own=True),
            RankedRow(label="Theirs", annual=800.0),
        ),
        own=900.0,
        priced=1,
        total=1,
        ran_at=dt_util.utcnow(),
        basis="Priced last night.",
    )
    entry.runtime_data.daily_compare = stored
    recorder.silent = {("sensor.c", "day")}
    result: Any = await hass.config_entries.options.async_init(entry.entry_id)
    result = await _go(hass, result, {"next_step_id": "compare_all"})
    assert "Priced last night." in result["description_placeholders"]["ranking"]
    result = await _go(hass, result, {box: True})
    assert result["step_id"] == "compare_unread"
    assert entry.runtime_data.daily_compare is stored
    recorder.silent = set()
    result = await _go(hass, result)
    assert result["step_id"] == "compare_all_result"
    ranking = result["description_placeholders"]["ranking"]
    if box == "with_ytd":
        assert ranking.count("Priced last night.") == 1
        assert "800,00 EUR - Theirs" in ranking
    else:
        assert "Priced on a year of 4380 kWh consumed (measured" in ranking
        assert "Theirs" not in ranking
    assert entry.runtime_data.daily_compare is stored


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("regime", ["compensation", "injection"])
@pytest.mark.parametrize("wired", [True, False])
async def test_a_home_without_a_recorder_is_still_quoted(
    hass: HomeAssistant, recorder: _Recorder, regime: str, wired: bool
) -> None:
    """Asking again never helps there, so the year is the default one, and a
    home with its sensors wired is not told to wire them."""
    entry = _home(hass, regime, **({} if wired else {"day_peak_kw": "sensor.none"}))
    recorder.silent = {(meter, "day") for meter in _PER_HOUR} | {
        (meter, "hour") for meter in _PER_HOUR
    }
    with patch.object(energy_meters, "recorder_loaded", lambda _hass: False):
        result = await _quote(hass, entry)
        if result["step_id"] == "compare_solar":
            result = await _go(hass, result, {"solar_regime": regime})
    assert result["step_id"] == "compare_result"
    page = result["description_placeholders"]
    assert page["annual_kwh"] == "3500"
    assert page["current_annual"] != "-"
    sources = {
        True: "default 3500 kWh - no usable history from your kWh sensor",
        False: "default 3500 kWh - wire a kWh sensor for a measured estimate",
    }
    assert page["consumption_source"] == sources[wired]
    meter = {
        True: "no feed-in read from your injection sensor",
        False: "no injection sensor wired",
    }
    ends = {
        "compensation": "net = consumption",
        "injection": "no injection credit applied",
    }
    assert page["solar_note"] == (
        f"{regime} regime configured but {meter[wired]} - {ends[regime]}"
    )
