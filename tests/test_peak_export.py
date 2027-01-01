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

"""The monthly peaks file Mijn Fluvius exports (#246)."""

from __future__ import annotations

import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import aiohttp
import pytest
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.be_electricity_prices.const import DOMAIN
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.coordinator_peak import _months_before
from custom_components.be_electricity_prices.peak_export import (
    PeakExportError,
    parse_peak_export,
    read_uploaded_export,
)
from tests import make_entry
from tests.harness import MockConfigEntry
from tests.test_init import _setup_with_ev_box

_SAMPLE = Path(__file__).parent / "fixtures" / "mijn_monthly_peaks.csv"
_HEADER = (
    "Van (datum);Van (tijdstip);Tot (datum);Tot (tijdstip);EAN-code;Meter;Metertype;"
    "Register;Volume;Eenheid;Validatiestatus;Omschrijving"
)


def _line(
    start: str = "01-03-2026",
    end: str = "01-04-2026",
    kw: str = "3,700",
    *,
    ean: str = '="000000000000000000"',
    register: str = "Piekvermogen",
    unit: str = "kW",
    status: str = "Uitgelezen",
) -> str:
    return (
        f"{start};00:00:00;{end};00:00:00;{ean};1SAG0000000000;Digitale meter;"
        f"{register};{kw};{unit};{status};"
    )


def _file(*lines: str, header: str = _HEADER) -> bytes:
    return ("\ufeff" + "\r\n".join((header, *lines, ""))).encode()


def test_the_sample_gives_every_month_but_the_one_without_a_peak() -> None:
    """The reporter's redacted export. Peaks under 2,5 kW stay as measured:
    the minimum is applied when the charge is worked out."""
    export = parse_peak_export(_SAMPLE.read_bytes())
    assert export.peaks == {
        "2026-01-01": 4.8,
        "2026-02-01": 3.9,
        "2026-03-01": 3.7,
        "2026-04-01": 2.3,
        "2026-05-01": 2.4,
        "2026-06-01": 2.9,
        "2026-07-01": 4.1,
        "2026-08-01": 3.2,
        "2026-09-01": 4.6,
        "2026-10-01": 5.3,
        "2026-11-01": 5.0,
    }
    assert export.missing == {"2026-12-01"}


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"", "peak_export_unreadable"),
        (b"\x89PNG\r\n\x1a\n\x00", "peak_export_unreadable"),
        (
            "Van (datum);Omschrijving\r\ncaf\u00e9".encode("cp1252"),
            "peak_export_unreadable",
        ),
        (_file(), "peak_export_unreadable"),
        (_file(_line(), header=_HEADER.replace(";", ",")), "peak_export_unreadable"),
        (
            _file(_line(), header=_HEADER.replace("Volume", "Waarde")),
            "peak_export_unreadable",
        ),
        # The daily and quarter-hour exports share the columns.
        (_file(_line(register="Afname Dag", unit="kWh")), "peak_export_unreadable"),
        (_file(_line(unit="W")), "peak_export_unreadable"),
        (_file(_line(unit="")), "peak_export_unreadable"),
        # 3,7 kW or 3700: never guessed at.
        (_file(_line(kw="3.700")), "peak_export_unreadable"),
        (_file(_line(kw="1.234,5")), "peak_export_unreadable"),
        (_file(_line(kw="1234,5")), "peak_export_unreadable"),
        (_file(_line(kw="-3,7")), "peak_export_unreadable"),
        (_file(_line(ean='"1"2')), "peak_export_unreadable"),
        (_file(_line(kw="")), "peak_export_unreadable"),
        (_file(_line(kw="nan")), "peak_export_unreadable"),
        (_file(_line(start="2026-03-01")), "peak_export_unreadable"),
        (_file(_line(start="31-02-2026")), "peak_export_unreadable"),
        (_file(_line(end="")), "peak_export_unreadable"),
        (_file(_line("01-12-9999", "01-01-9999")), "peak_export_unreadable"),
        (_file(_line(register="")), "peak_export_unreadable"),
        (_file(_line() + ";"), "peak_export_unreadable"),
        (_file(_line(), header=_HEADER + ";EAN-code"), "peak_export_unreadable"),
        # Cut off in the middle of a line, as a download that broke.
        (
            _file(_line(), _line("01-04-2026", "01-05-2026"))[:-4],
            "peak_export_unreadable",
        ),
        (_file(_line())[:-45], "peak_export_unreadable"),
        (_file('"' + _line()), "peak_export_unreadable"),
        (
            _file(_line(), _line("01-04-2026", "01-05-2026", ean='="1"')),
            "peak_export_connections",
        ),
        (_file(_line(), _line(kw="3,8")), "peak_export_conflict"),
    ],
)
def test_a_file_that_departs_from_the_layout_is_refused(
    raw: bytes, reason: str
) -> None:
    with pytest.raises(PeakExportError) as err:
        parse_peak_export(raw)
    assert err.value.reason == reason


def test_a_month_without_a_whole_peak_is_named_not_read_as_zero() -> None:
    export = parse_peak_export(
        _file(
            _line("01-01-2026", "01-02-2026", "4,8"),
            # The same line twice is one peak.
            _line("01-01-2026", "01-02-2026", "4,800"),
            # A meter replaced mid-month: neither part is the month's peak.
            _line("01-02-2026", "15-02-2026", "3,0"),
            # Nor is a part beside the whole month's own row.
            _line("01-01-2026", "15-01-2026", "3,0"),
            _line("15-02-2026", "01-03-2026", "5,0"),
            _line("01-03-2026", "01-04-2026", "0,000"),
            _line("01-04-2026", "01-05-2026", "2,2", status="Geen piekvermogen"),
            _line("01-12-2026", "01-01-2027", "6"),
            "",
            _line("01-05-2026", "01-06-2026", "2,2", status="geen piekvermogen"),
            _line("01-06-2026", "01-07-2026").replace("00:00:00", "12:00:00", 1),
            # An estimate is what Fluvius bills too.
            _line("01-07-2026", "01-08-2026", "3,1", status="Geschat"),
        )
    )
    assert export.peaks == {"2026-01-01": 4.8, "2026-07-01": 3.1, "2026-12-01": 6.0}
    assert sorted(export.missing) == [f"2026-0{month}-01" for month in range(2, 7)]


def test_a_hostile_file_is_refused_in_no_time() -> None:
    """Padding each line to a header of many columns took 27 s for 80 KB."""
    started = time.perf_counter()
    for raw in (
        b";" * 500_000 + b"\r\n" + b"a\r\n" * 160_000,
        _file() + b"\r\n" * 490_000,
        _file() + b";" * 990_000,
    ):
        with pytest.raises(PeakExportError):
            parse_peak_export(raw)
    assert time.perf_counter() - started < 5.0


def _flemish(**extra: Any) -> MockConfigEntry:
    return make_entry(
        region="flanders",
        dso="fluvius_antwerpen",
        title="Eneco (Flanders)",
        **{
            "capacity_mode": "sensor",
            "capacity_peak_sensor": "sensor.p1_meter_piekvraag",
            **extra,
        },
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_menu_offers_it_wherever_a_measured_peak_is_billed(
    hass: HomeAssistant,
) -> None:
    opts = hass.config_entries.options
    for entry, offered in (
        (_flemish(), True),
        (_flemish(capacity_mode="fixed", capacity_fixed_kw=4.0), False),
        (_flemish(analog_meter=True), False),
        (_flemish(meter="exclusive_night"), False),
        (make_entry(), False),
    ):
        entry.add_to_hass(hass)
        result = await opts.async_init(entry.entry_id)
        assert ("import_monthly_peaks" in result["menu_options"]) is offered
        opts.async_abort(result["flow_id"])


async def _open(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    opts = hass.config_entries.options
    result = await opts.async_init(entry.entry_id)
    return dict(
        await opts.async_configure(
            result["flow_id"], {"next_step_id": "import_monthly_peaks"}
        )
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_an_entry_that_is_not_loaded_imports_nothing(
    hass: HomeAssistant,
) -> None:
    entry = _flemish()
    entry.add_to_hass(hass)
    result = await _open(hass, entry)
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "compare_all_entry_reloading"


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_file_replaces_what_differs_and_keeps_the_rest(
    hass: HomeAssistant,
    hass_client: Any,
    hass_storage: dict[str, Any],
    tmp_path: Path,
) -> None:
    """Through Home Assistant's own upload: Fluvius's figure wins over one the
    entry measured, a month it has no peak for stays as measured, and nothing
    moves before the months are confirmed."""
    assert await async_setup_component(hass, "file_upload", {})
    entry = _flemish()
    entry.add_to_hass(hass)
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "homeassistant.components.file_upload.tempfile.gettempdir",
                return_value=str(tmp_path),
            )
        )
        for p in await _setup_with_ev_box(hass, entry):
            stack.enter_context(p)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        client = await hass_client()

        async def _send(result: dict[str, Any], raw: bytes) -> dict[str, Any]:
            form = aiohttp.FormData()
            form.add_field("file", raw, filename="peaks.csv")
            answer = await client.post("/api/file_upload", data=form)
            file_id = (await answer.json())["file_id"]
            return dict(
                await hass.config_entries.options.async_configure(
                    result["flow_id"], {"peak_export": file_id}
                )
            )

        coord = entry.runtime_data
        running = coord._running_month()

        def _month(n: int, kw: str, **extra: Any) -> str:
            start, end = _months_before(running, n), _months_before(running, n - 1)
            return _line(f"{start:%d-%m-%Y}", f"{end:%d-%m-%Y}", kw, **extra)

        key = {n: _months_before(running, n).isoformat() for n in range(49)}
        before = {
            key[4]: 2.1,
            key[3]: 2002 * 0.001,
            key[2]: 3.25,
            key[1]: 5.048,
        }
        coord._peak_history = dict(before)

        result = await _open(hass, entry)
        assert result["step_id"] == "import_monthly_peaks"
        # A refused file leaves the form open for the right one.
        result = await _send(result, _file(_month(2, "4.0")))
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["errors"] == {"base": "peak_export_unreadable"}
        for raw, reason in (
            (
                _file(_month(2, "4,0"), _month(3, "4,0", ean="1")),
                "peak_export_connections",
            ),
            (_file(_month(2, "4,0"), _month(2, "5,0")), "peak_export_conflict"),
        ):
            result = await _send(result, raw)
            assert result["errors"] == {"base": reason}
        result = await _send(
            result,
            _file(
                _month(48, "9,000"),
                _month(5, "2,300"),
                _month(4, "2,100"),
                # The figure measured in W, which is this one in floats.
                _month(3, "2,002"),
                _month(2, "4,125"),
                _month(1, "0,000", status="Geen piekvermogen"),
                # The month still running is not closed yet.
                _month(0, "8,000"),
            ),
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "confirm_monthly_peaks"
        assert result["description_placeholders"] == {
            "peaks": (f"- {key[5][:7]}: 2.300 kW\n- {key[2][:7]}: 3.250 kW → 4.125 kW"),
            "missing": key[1][:7],
        }
        assert coord._peak_history == before
        # Opening the form again, as a page reload does, confirms nothing.
        # Nor does the upload sent a second time.
        for resent in (None, {"peak_export": uuid4().hex}):
            again = await hass.config_entries.options.async_configure(
                result["flow_id"], resent
            )
            assert again["step_id"] == "confirm_monthly_peaks"
            assert coord._peak_history == before
        # The uploads are gone from the disk.
        assert not [p for p in tmp_path.rglob("*") if p.is_file()]

        with patch.object(
            coord, "async_tick_in_background", wraps=coord.async_tick_in_background
        ) as reprice:
            result = dict(
                await hass.config_entries.options.async_configure(result["flow_id"], {})
            )
        # Asked to price again at once, rather than at the next hour.
        reprice.assert_called_once()
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "monthly_peaks_imported"
        assert result["description_placeholders"] == {"months": "2"}
        await coord.async_refresh()
        expected = {key[5]: 2.3, **before, key[2]: 4.125}
        assert coord._peak_history == expected
        assert list(coord._peak_history) == sorted(expected)
        assert coord.data.capacity_peak_window[key[5]] == 2.3
        stored = hass_storage[f"{DOMAIN}_cache_{entry.entry_id}"]["data"]["peak"]
        assert stored["history"] == expected
        # Nothing of the file but its peaks reached the entry or its store.
        assert "1SAG0000000000" not in str(hass_storage)
        assert "peak_export" not in {**entry.data, **entry.options}

        # A month that changed hands while the form was open was not shown, so
        # it is not banked.
        result = await _send(
            await _open(hass, entry), _file(_month(6, "3,000"), _month(1, "1,500"))
        )
        coord._peak_history[key[1]] = 1.5
        result = dict(
            await hass.config_entries.options.async_configure(result["flow_id"])
        )
        assert key[1][:7] not in result["description_placeholders"]["peaks"]
        coord._peak_history[key[1]] = 5.048
        result = dict(
            await hass.config_entries.options.async_configure(result["flow_id"], {})
        )
        assert result["description_placeholders"] == {"months": "1"}
        expected = {key[6]: 3.0, **expected}
        assert coord._peak_history == expected

        # The same months again: nothing new, and it says so.
        result = await _send(await _open(hass, entry), _file(_month(2, "4,125")))
        assert result["type"] == data_entry_flow.FlowResultType.ABORT
        assert result["reason"] == "no_exported_peaks"
        assert coord._peak_history == expected
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_a_file_read_but_not_deleted_is_still_taken(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The same upload sent twice at once, or a folder that cannot be emptied:
    the peaks were read, and saying the file is gone would never end."""
    target = "homeassistant.components.file_upload.process_uploaded_file"
    for err in (KeyError("x"), PermissionError("/tmp/x")):
        with patch(target) as upload:
            upload.return_value.__enter__.return_value = _SAMPLE
            upload.return_value.__exit__.side_effect = err
            export = await hass.async_add_executor_job(read_uploaded_export, hass, "x")
        assert len(export.peaks) == 11
        assert f"could not delete an uploaded file: {type(err).__name__}" in caplog.text
    assert "1SAG0000000000" not in caplog.text


async def test_an_upload_that_is_gone_or_too_large_is_refused(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """Home Assistant deletes an upload once it is read, so a form sent twice
    names a file that is no longer there."""
    with pytest.raises(PeakExportError) as err:
        await hass.async_add_executor_job(read_uploaded_export, hass, uuid4().hex)
    assert err.value.reason == "peak_export_upload"
    large = tmp_path / "large.csv"
    large.write_bytes(_file(_line()) + b"\r\n" * 600_000)
    target = "homeassistant.components.file_upload.process_uploaded_file"
    for path, reason in (
        (large, "peak_export_unreadable"),
        (tmp_path / "gone.csv", "peak_export_upload"),
    ):
        with patch(target) as upload:
            upload.return_value.__enter__.return_value = path
            upload.return_value.__exit__.return_value = None
            with pytest.raises(PeakExportError) as err:
                await hass.async_add_executor_job(read_uploaded_export, hass, "x")
        assert err.value.reason == reason


@pytest.mark.parametrize(
    "extra",
    [{"capacity_mode": "fixed", "capacity_fixed_kw": 4.0}, {"analog_meter": True}],
)
async def test_an_entry_that_stopped_measuring_meanwhile_banks_nothing(
    hass: HomeAssistant, extra: dict[str, Any]
) -> None:
    """The settings can change while the form is open."""
    entry = _flemish(**extra)
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    month = _months_before(coord._running_month(), 2).isoformat()
    assert await coord.bank_recorded_peaks({month: 4.0}, replace=True) == 0
    assert coord._peak_history == {}
