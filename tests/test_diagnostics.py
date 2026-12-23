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

"""Tests for the diagnostics platform."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.coordinator_data import CoordinatorData
from custom_components.be_electricity_prices.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.be_electricity_prices.pricing import PriceBreakdown
from custom_components.be_electricity_prices.providers.base import ExtractorError
from tests import make_entry
from tests.harness import MockConfigEntry


def _entry_with_data(api_key: str = "secret-token") -> MockConfigEntry:
    return make_entry(
        contract="power_dynamic",
        meter="dynamic",
        title="Eneco - Eneco Zon & Wind Dynamisch (Wallonia)",
        options={"api_key": api_key},
        api_key=api_key,
    )


def _coordinator_data() -> CoordinatorData:
    hour = datetime(2026, 4, 29, 12, 0, tzinfo=UTC)
    return CoordinatorData(
        hourly={
            hour: PriceBreakdown(energy=0.18, network=0.065, taxes=0.067, all_in=0.312)
        },
        snapshot_publication="april 2026",
        snapshot_age_hours=1.5,
        snapshot_stale=False,
        snapshot_valid_until=date(2026, 4, 30),
        last_error="",
        monthly_peak_kw=3.2,
        monthly_peak_month=date(2026, 4, 1),
        capacity_cost_eur=12.34,
        prosumer_cost_eur=0.0,
        yearly_fixed_fee_eur=72.0,
        energy_fund_eur_per_month=0.0,
        injection_price_eur_per_kwh=0.045,
        current_year_cost_eur=345.67,
    )


async def test_diagnostics_redacts_api_key(hass: HomeAssistant) -> None:
    entry = _entry_with_data(api_key="THIS-IS-A-SECRET")
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["entry"]["data"]["api_key"] != "THIS-IS-A-SECRET"
    assert dump["entry"]["options"]["api_key"] != "THIS-IS-A-SECRET"
    assert "THIS-IS-A-SECRET" not in str(dump)


async def test_diagnostics_redacts_the_household_sensors(hass: HomeAssistant) -> None:
    """The meters and the capacity peak sensor are the household's own entity
    ids, kept out of the dump wherever they are stored, a recorded switch's
    earlier contract included."""
    meters = {
        "day_consumption_kwh": "sensor.home_day",
        "night_consumption_kwh": "sensor.home_night",
        "day_injection_kwh": "sensor.home_day_out",
        "night_injection_kwh": "sensor.home_night_out",
        "consumption_kwh": "sensor.home_total",
        "injection_kwh": "sensor.home_total_out",
        "capacity_peak_sensor": "sensor.home_peak",
    }
    entry = make_entry(
        region="flanders",
        dso="fluvius_antwerpen",
        options=dict(meters),
        previous_contracts=[{"supplier": "bolt", **meters}],
        **meters,
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert "sensor." not in str(dump)
    assert set(meters) <= set(dump["entry"]["data"])
    assert dump["entry"]["data"]["previous_contracts"][0]["supplier"] == "bolt"


async def test_diagnostics_redacts_a_typed_title(hass: HomeAssistant) -> None:
    """The title is free text the user can type, a name or an address, and
    was dumped verbatim beside meters redacted as too identifying. The one
    the integration gave the entry names only its supplier, contract and
    region, which the data shows anyway, so it stays: support can still tell
    the two apart."""
    generated = "Eneco - Eneco Zon & Wind Dynamisch (Wallonia)"
    for title, shown in (
        ("Jan Peeters, Kerkstraat 12 Gent", "**REDACTED**"),
        (generated, generated),
    ):
        entry = make_entry(contract="power_dynamic", meter="dynamic", title=title)
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(
            _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
        )
        dump = await async_get_config_entry_diagnostics(hass, entry)
        assert dump["entry"]["title"] == shown
        if shown != title:
            assert "Peeters" not in str(dump)


async def test_diagnostics_keeps_contract_dates(hass: HomeAssistant) -> None:
    """Contract start/end dates are not secrets and must survive redaction."""
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "contract_start_date": "2025-11-15",
            "contract_end_date": "2027-11-14",
        },
    )
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["entry"]["data"]["contract_start_date"] == "2025-11-15"
    assert dump["entry"]["data"]["contract_end_date"] == "2027-11-14"


async def test_diagnostics_scrubs_api_key_from_last_error(hass: HomeAssistant) -> None:
    from dataclasses import replace

    secret = "TOKEN-IN-ERROR-TEXT"
    entry = _entry_with_data(api_key=secret)
    entry.add_to_hass(hass)
    # Where the flow keeps the key: in data, and not in options, so a scrub
    # reading the wrong one is caught here rather than found by nobody.
    hass.config_entries.async_update_entry(entry, options={})
    data = replace(_coordinator_data(), last_error=f"ENTSO-E error url=...{secret}...")
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=data
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert secret not in str(dump)
    assert "**REDACTED**" in dump["coordinator"]["last_error"]


async def test_diagnostics_scrubs_api_key_when_there_is_no_snapshot(
    hass: HomeAssistant,
) -> None:
    """The early return for an entry with no price table handed back the
    coordinator's last error as it stood, where the full dump scrubs the key
    out of the same text: the one path of three the defence-in-depth
    missed."""
    secret = "TOKEN-IN-ERROR-TEXT"
    entry = _entry_with_data(api_key=secret)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={})
    entry.runtime_data = SimpleNamespace(
        _historical_spots={},
        _historical_spot_quarters={},
        data=None,
        _last_error=f"ENTSO-E error url=...{secret}...",
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert secret not in str(dump)
    assert dump["last_error"] == "ENTSO-E error url=...**REDACTED**..."


async def test_diagnostics_includes_snapshot_and_hourly(hass: HomeAssistant) -> None:
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    coord = dump["coordinator"]
    assert coord["snapshot_publication"] == "april 2026"
    assert coord["snapshot_age_hours"] == 1.5
    assert coord["snapshot_valid_until"] == "2026-04-30"
    assert coord["monthly_peak_kw"] == 3.2
    assert coord["monthly_peak_month"] == "2026-04-01"
    assert coord["capacity_cost_eur"] == 12.34
    assert coord["yearly_fixed_fee_eur"] == 72.0
    assert coord["energy_fund_eur_per_month"] == 0.0
    assert coord["injection_price_eur_per_kwh"] == 0.045
    assert coord["current_year_cost_eur"] == 345.67
    assert len(coord["hourly"]) == 1
    assert coord["hourly"][0]["all_in"] == 0.312
    # Under 90 days of meter, so the household default, and no year of export.
    assert (coord["annual_kwh_priced"], coord["annual_kwh_netted"]) == (3500.0, 0.0)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "solar_regime": "compensation"}
    )
    entry.runtime_data._annual_injection_kwh = 2000.0
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["coordinator"]["annual_kwh_netted"] == 2000.0


async def test_diagnostics_reports_the_injection_price_the_entity_shows(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The dump carries both injection numbers: the one the last tick resolved
    and the one the entity is showing. They diverge as soon as the clock leaves
    the tick's slot, and a triage dump that only had the former would not match
    the sensor the reporter is complaining about."""
    from dataclasses import replace

    midnight = datetime(2026, 7, 22, tzinfo=UTC)
    inj = {midnight + timedelta(hours=h): 0.01 * h for h in range(24)}
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    data = replace(
        _coordinator_data(), injection_hourly=inj, injection_price_eur_per_kwh=0.045
    )
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=data
    )

    freezer.move_to("2026-07-22T09:30:00+00:00")
    coord = (await async_get_config_entry_diagnostics(hass, entry))["coordinator"]
    assert coord["injection_price_eur_per_kwh"] == 0.045  # what the tick resolved
    assert coord["injection_price_current_slot"] == pytest.approx(0.09)


async def test_diagnostics_includes_consumption_and_monthly_labels(
    hass: HomeAssistant,
) -> None:
    """The new top-level keys (consumption / monthly_snapshot_labels /
    shared_failure) must appear in the dump so a bug reporter can see
    whether the recorder has data, which past months are cached, and
    whether sibling-coordinator backoff is currently active."""
    from datetime import UTC, datetime
    from unittest.mock import patch

    from custom_components.be_electricity_prices.snapshot_store import (
        FailedFetch,
        _monthly_snapshots,
        _shared_failed_fetches,
    )
    from tests import make_snapshot

    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )

    # Seed the per-month archive cache for this entry's tuple so the
    # diagnostics dump should surface its publication label.
    archived = make_snapshot(
        supplier="eneco",
        contract="power_dynamic",
        source_url="test://archived",
        publication_label="march 2026",
    )
    _monthly_snapshots(hass)[("eneco", "power_dynamic", "wallonia", "2026-03")] = (
        archived
    )
    # And one for a different tuple that must NOT leak into our dump.
    _monthly_snapshots(hass)[("bolt", "bolt_fix", "wallonia", "2026-03")] = archived
    # Seed a shared-failure marker for our tuple.
    _shared_failed_fetches(hass)[("eneco", "power_dynamic", "wallonia")] = FailedFetch(
        datetime(2026, 5, 4, 10, 0, tzinfo=UTC),
        "transient HTTP 503 from supplier",
        1,
        ExtractorError("transient HTTP 503 from supplier"),
    )

    async def _fake_recorder_daily_kwh(
        _hass: HomeAssistant, entity_id: str, start: object, end: object
    ) -> dict[object, float]:
        # No kWh sensors configured on the test entry, so this won't
        # be called. Patch returns empty defensively.
        return {}

    with patch(
        "custom_components.be_electricity_prices.diagnostics._recorder_daily_kwh",
        new=_fake_recorder_daily_kwh,
    ):
        dump = await async_get_config_entry_diagnostics(hass, entry)

    # Consumption + injection blocks always present, values None when no
    # sensor wired.
    assert dump["consumption"]["rolling_year_kwh"] is None
    assert dump["consumption"]["ytd_kwh"] is None
    assert dump["injection"]["rolling_year_kwh"] is None
    assert dump["injection"]["ytd_kwh"] is None
    # Per-month archive labels: only this entry's tuple, not bolt's.
    assert dump["monthly_snapshot_labels"] == {"2026-03": "march 2026"}
    # Shared-failure marker round-tripped.
    assert dump["shared_failure"]["error"] == "transient HTTP 503 from supplier"


async def test_diagnostics_wired_zero_kwh_reports_zero_not_missing(
    hass: HomeAssistant,
) -> None:
    # A wired consumption sensor whose window totals zero must report 0.0,
    # not None, so the dump distinguishes an unconfigured sensor (missing)
    # from a wired one that reads zero.
    from unittest.mock import patch

    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "consumption_kwh": "sensor.meter"}
    )

    async def _empty_recorder(
        _hass: HomeAssistant, entity_id: str, start: object, end: object
    ) -> dict[object, float]:
        return {}

    with patch(
        "custom_components.be_electricity_prices.diagnostics._recorder_daily_kwh",
        new=_empty_recorder,
    ):
        dump = await async_get_config_entry_diagnostics(hass, entry)

    # Wired sensor, zero rows -> 0.0 (not None).
    assert dump["consumption"]["rolling_year_kwh"] == 0.0
    assert dump["consumption"]["ytd_kwh"] == 0.0
    # No injection sensor wired -> still None.
    assert dump["injection"]["rolling_year_kwh"] is None


async def test_diagnostics_counts_the_year_to_date_from_where_the_sensor_does(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The dump says it mirrors what current_year_cost reads, and it summed
    from 1 January even for an entry billing from its contract start: 181
    days too many for a July start, so a bug report set the sensor beside a
    total it never covered."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices.const import (
        CONF_CONTRACT_START_DATE,
        CONF_YTD_FROM_CONTRACT_START,
    )

    freezer.move_to("2026-09-22T10:00:00+00:00")
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "consumption_kwh": "sensor.meter",
            "injection_kwh": "sensor.export",
            CONF_CONTRACT_START_DATE: "2026-07-01",
            CONF_YTD_FROM_CONTRACT_START: True,
        },
    )
    starts: list[tuple[str, date]] = []

    async def _recorder(
        _hass: HomeAssistant, entity_id: str, start: date, end: date
    ) -> dict[object, float]:
        starts.append((entity_id, start))
        return {}

    with patch(
        "custom_components.be_electricity_prices.diagnostics._recorder_daily_kwh",
        new=_recorder,
    ):
        await async_get_config_entry_diagnostics(hass, entry)

    # The rolling year, then the year to date from the contract start, on
    # both sides: the two are read through separate calls, and a test wiring
    # only the consumption side let the injection one go back to 1 January.
    # The rolling year is the sensors' 365 days with today, where it used to
    # read 366 and so never matched rolling_year_sensor_kwh beside it.
    for sensor in ("sensor.meter", "sensor.export"):
        assert sorted(start for eid, start in starts if eid == sensor) == [
            date(2025, 9, 23),
            date(2026, 7, 1),
        ], sensor


async def test_diagnostics_summarises_the_spot_cache_by_month(
    hass: HomeAssistant,
) -> None:
    """The replayed day-ahead cache has to be visible somewhere.

    current_year_cost is priced off this cache and nothing surfaced it, so a
    replay billing off wrong stored prices could not be told apart from a wrong
    tariff or wrong kWh without another round of screenshots. Counts and
    extremes rather than the hours themselves: a year is about 8760 values and
    the only question being asked is whether they look like the market."""
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    spots = {
        datetime(2026, 3, 1, 0, tzinfo=UTC) + timedelta(hours=i): 0.10 + i * 0.01
        for i in range(3)
    }
    spots[datetime(2026, 4, 2, 10, tzinfo=UTC)] = 0.40
    # Only the two March hours carry their 15-minute slots, which is what a
    # partly refilled floored entry looks like and the one thing the hourly
    # summary beside it cannot show.
    quarters = {
        datetime(2026, 3, 1, 0, tzinfo=UTC): [0.09, 0.10, 0.11, 0.10],
        datetime(2026, 3, 1, 1, tzinfo=UTC): [0.10, 0.11, 0.12, 0.11],
    }
    entry.runtime_data = SimpleNamespace(
        _historical_spots=spots,
        _historical_spot_quarters=quarters,
        data=_coordinator_data(),
    )

    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["spot_quarter_hours_by_month"] == {"2026-03": 2}
    by_month = dump["spot_cache_by_month"]
    assert set(by_month) == {"2026-03", "2026-04"}
    assert by_month["2026-03"] == {
        "hours": 3,
        "mean": 0.11,
        "min": 0.10,
        "max": 0.12,
    }
    # One outlying month stands out at a glance, which is the whole point.
    assert by_month["2026-04"]["mean"] == 0.40


async def test_diagnostics_spot_cache_empty_when_nothing_cached(
    hass: HomeAssistant,
) -> None:
    """A static contract caches no spots and must not grow a bogus row."""
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={}, _historical_spot_quarters={}, data=_coordinator_data()
    )
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["spot_cache_by_month"] == {}


async def test_diagnostics_returns_placeholder_when_runtime_data_undefined(
    hass: HomeAssistant,
) -> None:
    """A user clicking 'Download diagnostics' mid-reload (entry.runtime_data
    absent, as Home Assistant deletes it on unload) must get a structured
    placeholder rather than an AttributeError on coordinator.data."""
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    # Don't assign runtime_data: it is absent, as mid-reload.
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump == {"status": "coordinator_not_ready"}


async def test_diagnostics_returns_placeholder_when_there_is_no_snapshot(
    hass: HomeAssistant,
) -> None:
    """An entry can now be LOADED with no price table at all.

    A supplier publishing page images is not worth retrying setup over, so the
    entry stays up with unavailable sensors. Raising on coordinator.data here
    would block the very bug report the user is trying to file.
    """
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={},
        _historical_spot_quarters={},
        data=None,
        _last_error="card has no text layer: 348 characters across 5 page(s)",
    )
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump == {
        "status": "no_snapshot",
        "last_error": "card has no text layer: 348 characters across 5 page(s)",
    }


async def test_diagnostics_names_the_sensors_the_bill_reads(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The raw sums add up every wired sensor, which is not what the bill
    reads: in discussion #66 they showed the right kWh while the year was
    billed off an empty totals sensor. The dump now says which sensors each
    side is billed off, the kWh the last bill priced, and which side went
    silent.

    Here the day register missed one hour but still reports every day, so
    the pair keeps the side, judged on days as the per-day walk judges it,
    and the feed-in stopped after three days, so only those three are
    credited while the consumption is billed throughout."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices import energy_meters

    freezer.move_to("2026-01-11 12:00:00+01:00")
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={},
        _historical_spot_quarters={},
        data=replace(
            _coordinator_data(),
            ytd_diagnostics={
                "hours_seen": 240.0,
                "consumption_ytd_kwh": 480.0,
                "injection_ytd_kwh": 36.0,
            },
        ),
    )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "consumption_kwh": "sensor.total",
            "injection_kwh": "sensor.inj",
            "solar_regime": "injection",
        },
    )
    first = datetime(2025, 12, 31, 23, tzinfo=UTC)
    hours = [first + timedelta(hours=i) for i in range(240)]
    series = {
        "sensor.day": hours[:5] + hours[6:],
        "sensor.night": hours,
        "sensor.total": hours,
        "sensor.inj": hours[:72],
    }

    async def _hourly(
        _hass: HomeAssistant, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        kwh = {"sensor.inj": 0.5, "sensor.total": 2.0}.get(entity_id, 1.0)
        return dict.fromkeys(series.get(entity_id, []), kwh)

    async def _daily(
        _hass: HomeAssistant, _entity_id: str, _start: object, _end: object
    ) -> dict[object, float]:
        return {}

    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch(
            "custom_components.be_electricity_prices.diagnostics._recorder_daily_kwh",
            new=_daily,
        ),
    ):
        dump = await async_get_config_entry_diagnostics(hass, entry)

    assert dump["consumption"]["billed_from"] == [
        "day_consumption_kwh",
        "night_consumption_kwh",
    ]
    assert dump["consumption"]["billed_ytd_kwh"] == pytest.approx(480.0)
    assert dump["injection"]["billed_from"] == ["injection_kwh"]
    assert dump["injection"]["billed_ytd_kwh"] == pytest.approx(36.0)
    assert dump["silent_meter"] == ["injection_kwh"]
    assert dump["consumption"]["read_once_a_day"] is False
    assert "sensor." not in str(dump)


async def test_diagnostics_billed_kwh_leave_out_a_month_the_bill_dropped(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A month whose card has no row for the entry's DSO is left out of the
    per-day bill whole, and the dump summed every day it read all the same:
    310 kWh more than the year to date priced. It gives the kWh the bill
    priced now, beside the sensors it read them off."""
    from unittest.mock import patch

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import energy_meters
    from custom_components.be_electricity_prices.pricing import FixedRates
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_fetched_at,
        _monthly_snapshots,
    )
    from custom_components.be_electricity_prices.ytd_cost import (
        _compute_current_year_cost,
    )
    from tests import make_snapshot, make_stub_extractor

    freezer.move_to("2026-09-26 12:00:00+02:00")
    today = date(2026, 9, 26)
    entry = make_entry(meter="mono", consumption_kwh="sensor.cons")
    entry.add_to_hass(hass)
    ores = make_snapshot().dsos["ores"]
    energy = FixedRates(single=0.20, peak=0.22, offpeak=0.16)
    snap = make_snapshot(energy=energy, dsos={"ores": ores})
    key = ("test", "power_fix", "wallonia", "2026-03")
    _monthly_snapshots(hass)[key] = make_snapshot(energy=energy, dsos={"x": ores})
    _monthly_fetched_at(hass)[key] = dt_util.utcnow()

    async def _daily(
        _hass: object, _entity_id: str, start: date, end: date
    ) -> dict[date, float]:
        days = (end - start).days + 1
        return {start + timedelta(days=i): 10.0 for i in range(days)}

    breakdown: dict[str, float] = {}
    with (
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch(
            "custom_components.be_electricity_prices.diagnostics._recorder_daily_kwh",
            new=_daily,
        ),
    ):
        await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            snap,
            entry,
            breakdown=breakdown,
        )
        entry.runtime_data = SimpleNamespace(
            _historical_spots={},
            _historical_spot_quarters={},
            data=replace(_coordinator_data(), ytd_diagnostics=dict(breakdown)),
        )
        dump = await async_get_config_entry_diagnostics(hass, entry)
    days = (today - date(2026, 1, 1)).days + 1
    assert breakdown["days_priced"] == days - 31
    assert dump["consumption"]["billed_from"] == ["consumption_kwh"]
    assert dump["consumption"]["billed_ytd_kwh"] == pytest.approx(10.0 * (days - 31))


async def test_diagnostics_names_the_sensors_a_per_day_bill_reads(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A fixed or variable contract is billed day by day, and the per-day walk
    decides the pair against the totals sensor on days, not hours. One hour the
    night register missed put the hourly reader on the totals sensor while the
    bill read the pair, so the dump named a sensor the bill never read. The
    feed-in stops after three days: the consumption is still billed on every
    day, the feed-in only on those three, and the feed-in meter is named as
    silent."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices import energy_meters

    freezer.move_to("2026-01-11 12:00:00+01:00")
    entry = _entry_with_data()
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        _historical_spots={},
        _historical_spot_quarters={},
        data=replace(
            _coordinator_data(),
            ytd_diagnostics={
                "days_seen": 10.0,
                "days_elapsed": 11.0,
                "consumption_ytd_kwh": 100.0,
                "injection_ytd_kwh": 1.5,
            },
        ),
    )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "contract": "power_fixed",
            "meter": "mono",
            "day_consumption_kwh": "sensor.day",
            "night_consumption_kwh": "sensor.night",
            "consumption_kwh": "sensor.total",
            "injection_kwh": "sensor.inj",
            "solar_regime": "injection",
        },
    )
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(10)]
    first = datetime(2025, 12, 31, 23, tzinfo=UTC)
    hours = [first + timedelta(hours=i) for i in range(240)]
    per_day = {
        "sensor.day": 6.0,
        "sensor.night": 4.0,
        "sensor.total": 9.0,
        "sensor.inj": 0.5,
    }

    async def _hourly(
        _hass: HomeAssistant, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        seen = hours[:3] + hours[4:] if entity_id == "sensor.night" else hours
        return dict.fromkeys(seen, per_day[entity_id] / 24)

    async def _daily(
        _hass: HomeAssistant, entity_id: str, _start: object, _end: object
    ) -> dict[date, float]:
        seen = days[:3] if entity_id == "sensor.inj" else days
        return dict.fromkeys(seen, per_day[entity_id])

    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_hourly),
        patch.object(energy_meters, "_recorder_daily_kwh", new=_daily),
        patch(
            "custom_components.be_electricity_prices.diagnostics._recorder_daily_kwh",
            new=_daily,
        ),
    ):
        dump = await async_get_config_entry_diagnostics(hass, entry)

    assert dump["consumption"]["billed_from"] == [
        "day_consumption_kwh",
        "night_consumption_kwh",
    ]
    assert dump["consumption"]["billed_ytd_kwh"] == pytest.approx(100.0)
    assert dump["consumption"]["read_once_a_day"] is None
    assert dump["injection"]["billed_from"] == ["injection_kwh"]
    assert dump["injection"]["billed_ytd_kwh"] == pytest.approx(1.5)
    assert dump["silent_meter"] == ["injection_kwh"]
