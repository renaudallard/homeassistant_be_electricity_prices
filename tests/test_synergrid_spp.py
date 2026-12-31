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

"""Synergrid SPP profile fetch/parse and SPP-weighted custom injection."""

from __future__ import annotations

import asyncio
import tempfile
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util.file import WriteError

from custom_components.be_electricity_prices import const, energy_meters, synergrid
from custom_components.be_electricity_prices.coordinator import (
    BePricesCoordinator,
)
from custom_components.be_electricity_prices.flow_schemas_custom import (
    _custom_injection_schema,
)
from custom_components.be_electricity_prices.providers._rates import (
    InjectionRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers._resolve import (
    apply_vat,
    resolve_excise_band,
)
from custom_components.be_electricity_prices.providers.base import (
    SupplierExtractor,
    TaxOverlay,
)
from custom_components.be_electricity_prices.providers.custom import build_snapshot
from custom_components.be_electricity_prices.spot_stats import (
    _spp_weighted_month_mean,
    _spp_weighting_enabled,
)
from custom_components.be_electricity_prices.ytd_cost import (
    _compute_current_year_cost,
)
from tests import fixture_text, make_snapshot, make_stub_extractor
from tests.harness import MockConfigEntry

# ---- minimal xlsx fixture (built with the stdlib, no openpyxl) ---------------

_HEADERS = ("UTC", "Year", "Month", "Day", "Hour", "Min", "SPPExanteBE")
_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def _col(i: int) -> str:
    return chr(ord("A") + i)


_EXCEL_EPOCH = datetime(1899, 12, 30)


def _build_xlsx(
    rows: list[tuple[datetime, float]],
    *,
    sheet_name: str = "SPP_ex-ante_2026",
    headers: tuple[str, ...] = _HEADERS,
) -> bytes:
    """A one-sheet workbook mimicking the Synergrid ex-ante layout.

    Column A (UTC) carries the true UTC instant as an Excel serial; the
    Year/Month/Day/Hour columns are written as a deliberately-wrong LOCAL time
    (UTC + 2h) so a test can prove the parser keys on the UTC column. The
    last column carries the row's value and any between it and the time
    columns 99.0, as 2025's per-area curves stand beside its national one.
    """
    header_cells = "".join(
        f'<c r="{_col(i)}1" t="s"><v>{i}</v></c>' for i in range(len(headers))
    )
    body = f'<row r="1">{header_cells}</row>'
    for n, (utc_dt, value) in enumerate(rows, start=2):
        serial = (utc_dt - _EXCEL_EPOCH).total_seconds() / 86400.0
        local = utc_dt + timedelta(hours=2)  # wrong on purpose
        vals = (
            serial,
            utc_dt.year,
            local.month,
            local.day,
            local.hour,
            utc_dt.minute,
            *[99.0] * (len(headers) - 7),
            value,
        )
        cells = "".join(
            f'<c r="{_col(j)}{n}"><v>{v}</v></c>' for j, v in enumerate(vals)
        )
        body += f'<row r="{n}">{cells}</row>'
    sheet = f'<?xml version="1.0"?><worksheet {_NS}><sheetData>{body}</sheetData></worksheet>'
    shared = (
        f'<?xml version="1.0"?><sst {_NS} count="{len(headers)}" '
        f'uniqueCount="{len(headers)}">'
        + "".join(f"<si><t>{h}</t></si>" for h in headers)
        + "</sst>"
    )
    workbook = (
        f'<?xml version="1.0"?><workbook {_NS} '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    wb_rels = (
        '<?xml version="1.0"?><Relationships '
        'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
        'officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    with (
        tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as buf,
        zipfile.ZipFile(buf, "w") as z,
    ):
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/sharedStrings.xml", shared)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    data = Path(buf.name).read_bytes()
    Path(buf.name).unlink()
    return data


def _write_xlsx(rows: list[tuple[datetime, float]], **layout: Any) -> Path:
    with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
        tmp.write(_build_xlsx(rows, **layout))
    return Path(tmp.name)


# ---- parser ------------------------------------------------------------------


def test_parse_keys_by_utc_not_local() -> None:
    # Every row's local Month/Day/Hour columns are UTC+2h; the parser must key
    # on the UTC column so the weight lands on the UTC hour, not the local one.
    path = _write_xlsx(
        [
            (datetime(2026, 6, 15, 8, 0), 0.5),
            (datetime(2026, 6, 15, 8, 15), 0.5),
            (datetime(2026, 6, 15, 8, 30), 0.5),
            (datetime(2026, 6, 15, 8, 45), 0.5),  # UTC hour 8 -> 2.0
            (datetime(2026, 6, 15, 0, 0), 0.0),  # UTC hour 0 -> 0.0
            (datetime(2026, 5, 1, 10, 0), 0.3),
            (datetime(2026, 5, 1, 10, 15), 0.3),  # other-month UTC hour 10 -> 0.6
        ]
    )
    try:
        weights = synergrid._parse_hourly_weights(path)
    finally:
        path.unlink(missing_ok=True)
    assert weights[(6, 15, 8)] == pytest.approx(2.0)
    assert (6, 15, 10) not in weights  # the wrong local hour is never used
    assert weights[(6, 15, 0)] == pytest.approx(0.0)
    assert weights[(5, 1, 10)] == pytest.approx(0.6)


def test_parse_missing_value_column_raises() -> None:
    # A sheet whose header lacks SPPExanteBE must raise (caught by fetch).
    path = _write_xlsx(
        [(datetime(2026, 6, 1, 12, 0), 1.0)],
        headers=("UTC", "Year", "Month", "Day", "Hour", "Min", "Other"),
    )
    try:
        with pytest.raises(KeyError):
            synergrid._parse_hourly_weights(path)
    finally:
        path.unlink(missing_ok=True)


# 2025's header row, two of its grid areas' EAN columns standing in for all.
_HEADERS_2025 = (
    "UTC",
    "Year",
    "Month",
    "Day",
    "Hour",
    "Minute",
    "5414488000608",
    "5414488000707",
    "ModelBE",
)


def test_the_2025_layout_is_read_off_its_national_model() -> None:
    """2025's workbook names its sheet "Ex-ante 2025 (IP8)" and carries one
    curve per grid area beside the national model, ModelBE. The suppliers
    settled 2025 on one national figure, which that column reproduces: read
    by the 2026 names alone the file came out empty, and a backfill into
    2025 was credited on 2026's curve."""
    path = _write_xlsx(
        [
            (datetime(2025, 6, 15, 8, 0), 0.5),
            (datetime(2025, 6, 15, 8, 15), 0.25),
        ],
        sheet_name="Ex-ante 2025 (IP8)",
        headers=_HEADERS_2025,
    )
    try:
        weights = synergrid._parse_hourly_weights(path)
    finally:
        path.unlink(missing_ok=True)
    assert weights == {(6, 15, 8): pytest.approx(0.75)}


def test_a_sheet_with_the_grid_areas_alone_is_refused() -> None:
    """2024's ex-ante sheet has the per-area curves and no national one, and
    Energy Knights published 8 to 11 different figures a month by area that
    year. Read off any one column it would be one area's index billed to
    every other, so the header refuses it."""
    path = _write_xlsx(
        [(datetime(2024, 6, 15, 8, 0), 0.5)],
        sheet_name="Ex-ante 2024 (IP8)",
        headers=_HEADERS_2025[:-1],
    )
    try:
        with pytest.raises(KeyError):
            synergrid._parse_hourly_weights(path)
    finally:
        path.unlink(missing_ok=True)


# ---- fetch degradation -------------------------------------------------------


async def test_fetch_returns_empty_on_download_error() -> None:
    session = MagicMock()
    with patch.object(
        synergrid, "_download", new=AsyncMock(side_effect=aiohttp.ClientError("boom"))
    ):
        assert await synergrid.fetch_spp_weights(session, 2026) == {}


async def test_fetch_returns_empty_on_bad_payload() -> None:
    with tempfile.NamedTemporaryFile(delete=False) as garbage:
        garbage.write(b"not a zip")
    session = MagicMock()
    with patch.object(
        synergrid, "_download", new=AsyncMock(return_value=Path(garbage.name))
    ):
        assert await synergrid.fetch_spp_weights(session, 2026) == {}
    # the fetcher must have cleaned the temp file up
    assert not Path(garbage.name).exists()


async def test_fetch_returns_empty_on_index_error() -> None:
    # A malformed shared-string index raises IndexError inside the parse; the
    # fetcher must still degrade to {} rather than tear down the tick.
    with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
        pass
    session = MagicMock()
    with (
        patch.object(
            synergrid, "_download", new=AsyncMock(return_value=Path(tmp.name))
        ),
        patch.object(
            synergrid, "_parse_hourly_weights", side_effect=IndexError("bad index")
        ),
    ):
        assert await synergrid.fetch_spp_weights(session, 2026) == {}
    assert not Path(tmp.name).exists()


async def test_fetch_returns_empty_on_overflow_error() -> None:
    # An out-of-range Excel date serial raises OverflowError; it must degrade
    # to {} (caught via ArithmeticError), not tear down the tick.
    with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
        pass
    session = MagicMock()
    with (
        patch.object(
            synergrid, "_download", new=AsyncMock(return_value=Path(tmp.name))
        ),
        patch.object(
            synergrid,
            "_parse_hourly_weights",
            side_effect=OverflowError("date value out of range"),
        ),
    ):
        assert await synergrid.fetch_spp_weights(session, 2026) == {}
    assert not Path(tmp.name).exists()


# ---- weighting math + gating -------------------------------------------------


def test_spp_weighted_month_mean_downweights_night() -> None:
    spots = {
        datetime(2026, 6, 15, 10, tzinfo=UTC): 0.10,
        datetime(2026, 6, 15, 11, tzinfo=UTC): 0.30,
        datetime(2026, 6, 15, 2, tzinfo=UTC): 1.00,  # night, expensive
    }
    weights = {(6, 15, 10): 3.0, (6, 15, 11): 1.0, (6, 15, 2): 0.0}
    # weighted mean ignores the zero-weight night hour
    assert _spp_weighted_month_mean(spots, weights, 2026, 6) == pytest.approx(
        (0.10 * 3 + 0.30 * 1) / 4
    )
    # no weights or no month overlap -> None (caller uses the flat mean)
    assert _spp_weighted_month_mean(spots, {}, 2026, 6) is None
    assert _spp_weighted_month_mean(spots, weights, 2026, 5) is None


def test_spp_weighting_enabled_gating() -> None:
    base = {
        const.CONF_SUPPLIER: const.SUPPLIER_CUSTOM,
        const.CONF_CONTRACT: const.CUSTOM_CONTRACT_MONTHLY,
        const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED: True,
        const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
        const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_FORMULA,
    }
    assert _spp_weighting_enabled(SimpleNamespace(data=base))  # type: ignore[arg-type]
    fixed = {**base, const.CONF_CONTRACT: const.CUSTOM_CONTRACT_FIXED}
    assert _spp_weighting_enabled(SimpleNamespace(data=fixed))  # type: ignore[arg-type]
    for override in (
        {const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_NONE},
        {const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED: False},
        {const.CONF_SUPPLIER: "mega"},
        # tightened gate: not a month-mean contract, or flat-rate injection
        {const.CONF_CONTRACT: const.CUSTOM_CONTRACT_DYNAMIC},
        {const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_CURRENT},
    ):
        entry = SimpleNamespace(data={**base, **override})
        assert not _spp_weighting_enabled(entry)  # type: ignore[arg-type]


def test_spp_weighting_enabled_for_a_card_that_indexes_on_spp() -> None:
    """A scraped card can require SPP weighting without any user opt-in.

    energie.be Variabel indexes its injection on Belpex_SPP; that is a
    property of the publication, so the profile has to be fetched for the
    entry whatever its supplier is and with no flag to set. Still gated on the
    injection regime - nothing else reads the credit, and the profile is a
    52 MB download.
    """
    from custom_components.be_electricity_prices.providers._rates import InjectionRates
    from tests import make_snapshot

    entry = SimpleNamespace(
        data={
            const.CONF_SUPPLIER: "energiebe",
            const.CONF_CONTRACT: "energiebe_variable",
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
        }
    )
    spp = make_snapshot(
        injection=InjectionRates(
            current=0.0343, factor=0.60, base=-0.008, spp_indexed=True
        )
    )
    plain = make_snapshot(injection=InjectionRates(current=0.0343))
    assert _spp_weighting_enabled(entry, spp)  # type: ignore[arg-type]
    assert not _spp_weighting_enabled(entry, plain)  # type: ignore[arg-type]
    assert not _spp_weighting_enabled(entry)  # type: ignore[arg-type]
    off_regime = SimpleNamespace(
        data={**entry.data, const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_NONE}
    )
    assert not _spp_weighting_enabled(off_regime, spp)  # type: ignore[arg-type]


def test_spp_injection_spot_is_strict_for_an_spp_indexed_card() -> None:
    """No profile means NO spot for such a card, not the energy leg's mean.

    The custom contract opted into SPP weighting as a refinement, so it falls
    back to the flat mean. A card that INDEXES on Belpex_SPP cannot: the flat
    mean is a different number, not a coarser one (11,42 against 6,34 c€/kWh
    in July 2026), so returning it would roughly double the credit. Returning
    None instead routes _historical_injection_rate to the card's own printed
    indicative.
    """
    from custom_components.be_electricity_prices.spot_stats import (
        _spp_injection_spot,
    )

    flat_mean = 0.1142
    loose = _spp_injection_spot(
        flat_mean,
        monthly_mean=True,
        spp_weights=None,
        year=2026,
        month=7,
        today=date(2026, 8, 22),
        cache={},
        strict=False,
    )
    strict = _spp_injection_spot(
        flat_mean,
        monthly_mean=True,
        spp_weights=None,
        year=2026,
        month=7,
        today=date(2026, 8, 22),
        cache={},
        strict=True,
    )
    assert loose == flat_mean
    assert strict is None


def test_a_month_indexed_credit_never_resolves_at_an_hours_spot() -> None:
    """The caller's ``spot`` is the hour's own price whenever the ENERGY leg
    is not month-priced, and that is the shape of every card indexing only its
    credit monthly. Echoing it back resolved a month formula per hour: real
    backfilled August rows for Eneco Flex spanned -3,48 to +25,66 c/kWh for a
    month whose contractual credit is one number. The unweighted average of
    those rows is exactly right, which is how it passed review.
    """
    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
        _spp_injection_spot,
    )

    # A month of hourly spots that averages 0.10, plus one wild hour.
    spots = {
        datetime(2026, 7, d, h, tzinfo=UTC): 0.10
        for d in range(1, 29)
        for h in range(24)
    }
    spots[datetime(2026, 7, 15, 18, tzinfo=UTC)] = 0.90
    bucket = _bucket_by_local_month(spots)

    common = dict(
        monthly_mean=True,
        spp_weights=None,
        bucket=bucket,
        year=2026,
        month=7,
        today=date(2026, 8, 22),
        strict=False,
    )
    cache: dict[tuple[int, int, bool], float | None] = {}
    quiet = _spp_injection_spot(0.10, cache=cache, **common)  # type: ignore[arg-type]
    wild = _spp_injection_spot(0.90, cache=cache, **common)  # type: ignore[arg-type]

    # Same month, same answer, whatever the hour handed in happened to cost.
    assert quiet == wild
    assert quiet == pytest.approx(0.101190, abs=1e-6)


def test_the_daily_path_resolves_a_month_mean_it_was_not_given() -> None:
    """The static-energy daily walk has no per-hour spot to offer and passes
    None. That used to come straight back out, so the credit fell to the
    card's printed figure - the previous month's - for every day of the year.
    """
    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
        _spp_injection_spot,
    )

    spots = {
        datetime(2026, 7, d, h, tzinfo=UTC): 0.12
        for d in range(1, 29)
        for h in range(24)
    }
    resolved = _spp_injection_spot(
        None,
        monthly_mean=True,
        spp_weights=None,
        bucket=_bucket_by_local_month(spots),
        year=2026,
        month=7,
        today=date(2026, 8, 22),
        cache={},
        strict=False,
    )
    assert resolved == pytest.approx(0.12)


def test_a_formula_only_monthly_injection_is_never_priced_per_hour() -> None:
    """Skipping the month-mean bake must stay limited to SPP-indexed cards.

    A leg with factor/base and NO printed indicative is exactly the shape
    _injection_is_spot_formula reads as "price this per hour". Leaving it
    standing when the month mean is unavailable turns a flat monthly credit
    into an hourly one at whatever the current slot costs - 27,9 c/kWh on a
    0,30 EUR/kWh hour, against a contract that pays a monthly rate. The bake
    wipes the leg instead, which reads as "no credit yet".
    """
    from datetime import datetime

    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
        _injection_price_for_slot,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    snap = make_snapshot(
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(factor=0.96, base=-0.009),
    )
    baked = _bake_monthly_injection(snap, None).injection
    assert baked is not None
    assert baked.factor is None and baked.base is None and baked.current is None
    assert (
        _injection_price_for_slot(
            baked,
            snap.energy,
            0.30,
            datetime(2026, 8, 19, 13, 0, tzinfo=UTC),
        )
        is None
    )


def test_strict_survives_the_missing_historical_spots_shortcut() -> None:
    """The early return for "no spots to bucket" must honour strict too.

    It is a second exit from the same function and it was handing back the
    energy leg's mean, which for an SPP-indexed card is the wrong index.
    """
    from custom_components.be_electricity_prices.spot_stats import (
        _spp_injection_spot,
    )

    args = dict(
        monthly_mean=True,
        spp_weights={},
        historical_spots=None,
        year=2026,
        month=7,
        today=date(2026, 8, 22),
    )
    assert (
        _spp_injection_spot(0.1142, cache={}, strict=False, **args)  # type: ignore[arg-type]
        == 0.1142
    )
    assert (
        _spp_injection_spot(0.1142, cache={}, strict=True, **args) is None  # type: ignore[arg-type]
    )


# ---- coordinator refresh + persistence --------------------------------------


def _entry(**extra: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=const.DOMAIN,
        data={
            const.CONF_SUPPLIER: const.SUPPLIER_CUSTOM,
            const.CONF_CONTRACT: const.CUSTOM_CONTRACT_MONTHLY,
            const.CONF_REGION: const.REGION_FLANDERS,
            const.CONF_DSO: const.DSO_FLUVIUS_ANTWERPEN,
            **extra,
        },
    )


async def test_ensure_spp_weights_fetches_when_stale(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fake = {(6, 15, 10): 2.0}
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value=fake),
    ) as mock:
        await coord._ensure_spp_weights()
    assert mock.await_count == 1
    assert coord._spp_weights == fake
    assert coord._spp_weights_year == 2026


async def test_ensure_spp_weights_skips_when_fresh(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-07-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._spp_weights = {(6, 15, 10): 2.0}
    coord._spp_weights_year = 2026
    coord._spp_fetched_at = datetime(2026, 7, 10, tzinfo=UTC)  # 5 days old
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value={}),
    ) as mock:
        await coord._ensure_spp_weights()
    assert mock.await_count == 0  # still fresh, no re-download


async def test_ensure_spp_weights_backs_off_after_failure(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A failed fetch (empty) must back off, not re-download every tick."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value={}),
    ) as mock:
        await coord._ensure_spp_weights()  # attempt 1 fails
        await coord._ensure_spp_weights()  # within the retry TTL: no re-fetch
    assert mock.await_count == 1
    assert coord._spp_failed_at is not None


async def test_the_spp_profile_survives_a_restart_through_the_shared_store(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The curve is national and changes monthly, so it lives in the store
    shared by the whole installation rather than in the per-entry blob, which is
    rebuilt on every hourly tick. A restart must find it there and not
    download the 52 MB workbook again."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fake = {(6, 15, 10): 2.0, (1, 1, 12): 1.5}
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value=fake),
    ) as mock:
        await coord._ensure_spp_weights()
    assert mock.await_count == 1

    # Drop everything this process holds, as a restart does.
    hass.data.pop(const.DOMAIN, None)
    reloaded = BePricesCoordinator(hass, entry)
    await reloaded.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value={}),
    ) as mock:
        await reloaded._ensure_spp_weights()
    assert mock.await_count == 0, "the shared store should have answered"
    assert reloaded._spp_weights == fake
    assert reloaded._spp_weights_year == 2026


async def test_a_disk_that_refuses_the_profile_leaves_it_in_use(
    hass: HomeAssistant, freezer: Any
) -> None:
    """From 2027.1 HA's Store raises a failed write out of async_save. The
    curve just downloaded is held in memory and prices the feed-in all the
    same."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fake = {(6, 15, 10): 2.0}
    with (
        patch(
            "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
            new=AsyncMock(return_value=fake),
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            side_effect=WriteError("disk full"),
        ) as save,
    ):
        await coord._ensure_spp_weights()
    assert save.await_count == 1
    assert coord._spp_weights == fake


async def test_a_restart_in_a_new_year_keeps_last_years_spp_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The SPP sibling of the RLP rollover: after a restart in a year whose
    workbook is not out, the stored year stands in rather than nothing."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    fake = {(6, 15, 10): 2.0}
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value=fake),
    ):
        await coord._ensure_spp_weights()

    hass.data.pop(const.DOMAIN, None)
    freezer.move_to("2027-01-05 12:00:00+01:00")
    reloaded = BePricesCoordinator(hass, entry)
    await reloaded.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value={}),
    ) as mock:
        await reloaded._ensure_spp_weights()
    assert mock.await_count == 1
    assert reloaded._spp_weights == fake
    assert reloaded._spp_weights_year == 2026
    assert reloaded._spp_failed_at is not None


async def test_an_earlier_year_is_credited_on_its_own_solar_curve(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The solar curve is keyed by UTC (month, day, hour) without its year, and
    the coordinator holds the running year's, so a backfill reaching into 2025
    credited it on 2026's: 0,01 to 0,14 EUR/MWh off the Belpex-SPP-M Energy
    Knights published for those months, which 2025's own curve reproduces to
    0,004. An earlier year takes its own file now. The year held stands in
    for a later one and for an earlier one whose file cannot be read."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def fetch(_session: Any, year: int) -> dict[tuple[int, int, int], float]:
        return {} if year == 2024 else {(6, 15, 10): float(year)}

    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(side_effect=fetch),
    ) as mock:
        assert await coord.spp_weights_for_year(2025) is None  # nothing held yet
        await coord._ensure_spp_weights()
        held = await coord.spp_weights_for_year(2026)
        later = await coord.spp_weights_for_year(2027)
        earlier = await coord.spp_weights_for_year(2025)
        unread = await coord.spp_weights_for_year(2024)
    assert held == later == unread == {(6, 15, 10): 2026.0}
    assert earlier == {(6, 15, 10): 2025.0}
    assert [call.args[1] for call in mock.await_args_list] == [2026, 2025, 2024]
    assert {year for _kind, year, _blend in _profile_cache(hass)} == {2025, 2026}
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(side_effect=fetch),
    ):
        assert await coord.spp_year_curve(2026) == (held, True)
        assert await coord.spp_year_curve(2027) == (held, False)
        assert await coord.spp_year_curve(2025) == (earlier, True)
        assert await coord.spp_year_curve(2024) == (held, False)


async def test_a_closed_years_solar_curve_stands_whatever_its_age(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The solar sibling of the load profile's rule: last year's curve is not
    downloaded again on the running year's monthly rule, 52 MB at a time, nor
    set aside for the running year's when that download fails, and a year
    the store does not hold waits out a failed download."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _CLOSED_YEAR_RETRY_TTL,
        _profile_cache,
    )

    freezer.move_to("2027-03-15 10:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    cache = _profile_cache(hass)
    aged = datetime(2027, 2, 3, 9, tzinfo=UTC)  # 40 days old
    cache[("spp", 2026, "")] = ({(6, 15, 10): 2026.0}, aged)

    async def fetch(_session: Any, year: int) -> dict[tuple[int, int, int], float]:
        return {(6, 15, 10): 2027.0} if year == 2027 else {}

    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(side_effect=fetch),
    ) as mock:
        await coord._ensure_spp_weights()
        last_year = [await coord.spp_year_curve(2026) for _ in range(3)]
        unheld = [await coord.spp_year_curve(2025) for _ in range(3)]
        freezer.tick(_CLOSED_YEAR_RETRY_TTL + timedelta(minutes=1))
        await coord.spp_year_curve(2025)
    assert last_year == [({(6, 15, 10): 2026.0}, True)] * 3
    assert unheld == [({(6, 15, 10): 2027.0}, False)] * 3
    assert [call.args[1] for call in mock.await_args_list] == [2027, 2025, 2025]
    assert cache[("spp", 2026, "")][1] == aged, "not downloaded again"


async def test_the_shared_store_keeps_this_year_and_the_last(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: Any
) -> None:
    """Each year adds about 0,77 MB of curves to the shared file and to memory,
    and nothing read a year before the last one, so they were kept for good."""
    from custom_components.be_electricity_prices import coordinator_profiles as cp

    freezer.move_to("2027-03-01 12:00:00+01:00")
    stamp = datetime(2027, 3, 1, tzinfo=UTC)
    cache = cp._profile_cache(hass)
    for year in (2025, 2026, 2027):
        cache[("spp", year, "")] = ({(6, 1, 12): 1.0}, stamp)

    await cp._save_profile_cache(hass)

    assert sorted(cache) == [("spp", 2026, ""), ("spp", 2027, "")]
    stored = hass_storage[f"{const.DOMAIN}_profiles"]["data"]["profiles"]
    assert sorted(row["year"] for row in stored) == [2026, 2027]

    # A file written before the prune existed loses the old year on load, and
    # one whose read a cancelled setup cut short is read by the next.
    stored.append({**stored[0], "year": 2025})
    hass.data.pop(const.DOMAIN, None)
    with (
        patch.object(cp, "_profile_store") as store,
        pytest.raises(asyncio.CancelledError),
    ):
        store.return_value.async_load = AsyncMock(side_effect=asyncio.CancelledError)
        await cp._load_profile_cache(hass)
    await cp._load_profile_cache(hass)
    assert sorted(cp._profile_cache(hass)) == [("spp", 2026, ""), ("spp", 2027, "")]


async def test_an_spp_blob_written_before_the_shared_store_is_adopted(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Upgrading must not re-download the workbook the entry already had."""
    freezer.move_to("2026-07-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    await coord._store.async_save(
        {
            "entry_supplier": entry.data[const.CONF_SUPPLIER],
            "entry_contract": entry.data[const.CONF_CONTRACT],
            "entry_region": entry.data[const.CONF_REGION],
            "spp_weights": {
                "year": 2026,
                "fetched_at": "2026-07-01T00:00:00+00:00",
                "weights": {"6,15,10": 2.0},
            },
        }
    )
    await coord.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_spp_weights",
        new=AsyncMock(return_value={}),
    ) as mock:
        await coord._ensure_spp_weights()
    assert mock.await_count == 0, "the legacy blob should have been adopted"
    assert coord._spp_weights == {(6, 15, 10): 2.0}


# ---- fixed-fee VAT gross-up --------------------------------------------------


@pytest.mark.parametrize(
    ("vat_rate", "factor"),
    [(0.06, 1.06), (0.0, 1.0)],  # custom grosses up; scraped (vat 0) is a no-op
)
def test_custom_bakes_fixed_fees_vat_inclusive(vat_rate: float, factor: float) -> None:
    # apply_vat bakes the fixed fees (so every consumption path, live, YTD,
    # backfill and compare, reads the correct value); per-kWh values stay
    # excl-VAT and keep vat_rate for compute_breakdown to gross up.
    data = {
        const.CONF_CONTRACT: const.CUSTOM_CONTRACT_FIXED,
        const.CONF_CUSTOM_ENERGY_SINGLE: 0.30,
        const.CONF_CUSTOM_YEARLY_FIXED_FEE: 100.0,
        const.CONF_CUSTOM_TAX_ENERGY_FUND_PER_MONTH: 5.0,
        const.CONF_CUSTOM_DSO_DATA_MANAGEMENT_PER_YEAR: 15.0,
        const.CONF_CUSTOM_DSO_CAPACITY_EUR_PER_KW_YEAR: 40.0,
        const.CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE: 0.05,
        const.CONF_CUSTOM_VAT_RATE: vat_rate,
    }
    snap = apply_vat(
        build_snapshot(data, const.REGION_FLANDERS, const.DSO_FLUVIUS_ANTWERPEN),
        include_vat=True,
    )
    ov = snap.dsos[const.DSO_FLUVIUS_ANTWERPEN]
    assert snap.energy.yearly_fixed_fee == pytest.approx(100.0 * factor)
    # The Flemish energy fund is levied VAT-free, so it is never baked: the
    # cards say so outright (Engie "Vous ne payez pas de TVA sur ces couts",
    # DATS 24 "Niet aan btw onderworpen").
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(5.0)
    assert ov.data_management_per_year == pytest.approx(15.0 * factor)
    assert ov.capacity_eur_per_kw_year == pytest.approx(40.0 * factor)
    # per-kWh values are untouched; vat_rate is preserved for the gross-up
    assert ov.distribution_single == pytest.approx(0.05)
    assert snap.taxes.vat_rate == pytest.approx(vat_rate)


def test_energy_fund_is_never_grossed_on_a_scraped_professional_card() -> None:
    """The Flemish energy fund is levied VAT-free and must be billed exactly
    as the card prints it.

    The suppliers say so on the cards themselves, with the footnote marker on
    the fund row: Engie prints ``Cotisation Fonds Energie Region Flamande(8)``
    with ``(8) Vous ne payez pas de TVA sur ces couts``, and DATS 24 prints
    ``Bijdrage Energiefonds Vlaams Gewest8`` with ``8Niet aan btw
    onderworpen``. Grossing it charged a professional Flanders entry 12,18
    EUR/month against an invoiced 10,07, about 25 EUR/yr on current_year_cost,
    the compare quote and the config-flow estimate alike.

    Checked on a real card rather than a synthetic overlay, because the whole
    professional lane only bites on a scraped ex-VAT snapshot.
    """
    from custom_components.be_electricity_prices.providers import engie

    snap = engie.parse_snapshot(
        "engie_pro_easy_variable",
        {const.REGION_FLANDERS: fixture_text("engie_pro_easy_indexed_v.pdf")},
    )
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    printed = snap.taxes.energy_fund_eur_per_month
    assert printed == pytest.approx(10.07)

    for include in (True, False):
        out = apply_vat(snap, include_vat=include)
        assert out.taxes.energy_fund_eur_per_month == pytest.approx(printed)

    # The VAT-able neighbours on the same card must still be grossed, or this
    # would have swapped one mis-price for another.
    dso_key = next(iter(snap.dsos))
    before = snap.dsos[dso_key].data_management_per_year
    after = apply_vat(snap, include_vat=True).dsos[dso_key].data_management_per_year
    assert after == pytest.approx(before * 1.21)


def test_apply_vat_excluded_leaves_the_card_as_printed() -> None:
    # A business that deducts VAT bears the ex-VAT cost: no fee is baked and
    # the per-kWh gross-up is switched off with it.
    data = {
        const.CONF_CONTRACT: const.CUSTOM_CONTRACT_FIXED,
        const.CONF_CUSTOM_ENERGY_SINGLE: 0.30,
        const.CONF_CUSTOM_YEARLY_FIXED_FEE: 100.0,
        const.CONF_CUSTOM_TAX_ENERGY_FUND_PER_MONTH: 5.0,
        const.CONF_CUSTOM_DSO_DATA_MANAGEMENT_PER_YEAR: 15.0,
        const.CONF_CUSTOM_DSO_CAPACITY_EUR_PER_KW_YEAR: 40.0,
        const.CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE: 0.05,
        const.CONF_CUSTOM_VAT_RATE: 0.21,
    }
    snap = apply_vat(
        build_snapshot(data, const.REGION_FLANDERS, const.DSO_FLUVIUS_ANTWERPEN),
        include_vat=False,
    )
    ov = snap.dsos[const.DSO_FLUVIUS_ANTWERPEN]
    assert snap.energy.yearly_fixed_fee == pytest.approx(100.0)
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(5.0)
    assert ov.data_management_per_year == pytest.approx(15.0)
    assert ov.capacity_eur_per_kw_year == pytest.approx(40.0)
    assert ov.distribution_single == pytest.approx(0.05)
    assert snap.taxes.vat_rate == pytest.approx(0.0)


def test_apply_vat_is_identity_on_a_vat_inclusive_card() -> None:
    # Every residential card prints VAT-incl and carries vat_rate 0; the
    # preference cannot change it, and the snapshot is not even copied.
    snap = build_snapshot(
        {
            const.CONF_CONTRACT: const.CUSTOM_CONTRACT_FIXED,
            const.CONF_CUSTOM_ENERGY_SINGLE: 0.30,
            const.CONF_CUSTOM_YEARLY_FIXED_FEE: 100.0,
            const.CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE: 0.05,
            const.CONF_CUSTOM_VAT_RATE: 0.0,
        },
        const.REGION_FLANDERS,
        const.DSO_FLUVIUS_ANTWERPEN,
    )
    assert apply_vat(snap, include_vat=True) is snap
    assert apply_vat(snap, include_vat=False) is snap


# ---- config-flow toggle ------------------------------------------------------


def _has_spp_toggle(contract: str) -> bool:
    schema = _custom_injection_schema({const.CONF_CONTRACT: contract})
    return any(
        getattr(key, "schema", None) == const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED
        for key in schema.schema
    )


def test_spp_toggle_only_on_a_month_mean_formula() -> None:
    """The monthly mode's formula and the fixed mode's both settle on the
    month's mean, which the profile weights; the dynamic one runs per hour."""
    assert _has_spp_toggle(const.CUSTOM_CONTRACT_MONTHLY)
    assert _has_spp_toggle(const.CUSTOM_CONTRACT_FIXED)
    assert not _has_spp_toggle(const.CUSTOM_CONTRACT_DYNAMIC)


# ---- YTD dual-mean: energy flat, injection SPP-weighted ----------------------


def _stub_extractor() -> SupplierExtractor:
    async def _fetch(
        _s: aiohttp.ClientSession, _c: str, _r: str
    ) -> Any:  # pragma: no cover
        raise NotImplementedError

    return make_stub_extractor(extractor_id="custom", label="Custom", fetch=_fetch)


async def test_ytd_injection_uses_spp_not_flat_mean(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Year-to-date injection credit must use the SPP-weighted month mean
    while energy stays on the flat mean.

    Anchored inside the delivery month so the mean is the RUNNING one, which
    is exempt from the closed-month coverage gate the two legs now share."""

    freezer.move_to("2026-06-20 12:00:00+02:00")
    snap = make_snapshot(
        supplier="custom",
        contract=const.CUSTOM_CONTRACT_MONTHLY,
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(factor=0.5, base=0.0, floor_at_zero=False),
    )
    entry = _entry(
        **{
            # match make_snapshot's default "ores" DSO overlay so the hour
            # is priced rather than skipped on a missing-DSO KeyError.
            const.CONF_REGION: const.REGION_WALLONIA,
            const.CONF_DSO: const.DSO_ORES,
            const.CONF_METER: const.METER_MONO,
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_CONSUMPTION_KWH: "sensor.cons_total",
            const.CONF_INJECTION_KWH: "sensor.inj_total",
            const.CONF_DSO_TARIFF_MODE: const.DSO_MODE_BI_HORAIRE,
            # The opt-in this test is ABOUT. It carries no card flag (a
            # hand-entered contract has no card to read one off), so the
            # answer lives on the entry, and both keys are load-bearing:
            # _spp_weighting_enabled wants the monthly contract on the formula
            # injection mode with the box ticked. Without them the engine is
            # right to ignore a profile nobody asked for, and the coordinator
            # would never have passed one for such an entry either.
            const.CONF_CUSTOM_INJECTION_SPP_WEIGHTED: True,
            const.CONF_CUSTOM_INJECTION_MODE: const.CUSTOM_INJECTION_MODE_FORMULA,
        }
    )
    # flat mean 0.20; SPP-weighted 0.15 (hour 10 weighted 3x vs hour 11)
    spots = {
        datetime(2026, 6, 15, 10, tzinfo=UTC): 0.10,
        datetime(2026, 6, 15, 11, tzinfo=UTC): 0.30,
    }
    weights = {(6, 15, 10): 3.0, (6, 15, 11): 1.0}

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {datetime(2026, 6, 15, 10, tzinfo=UTC): 1.0}
        if entity_id == "sensor.cons_total":
            return {datetime(2026, 6, 15, 10, tzinfo=UTC): 0.0}
        return {}

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=spots,
            spp_weights=weights,
        )
    # 1 kWh injected, nothing drawn: cost = -(1 * 0.5 * spp_mean).
    # spp_mean = 0.15 -> -0.075; the flat mean 0.20 would give -0.10.
    assert cost == pytest.approx(-(0.5 * 0.15))


async def test_ytd_credits_the_card_indicative_for_an_spp_card_without_a_profile(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The strict= wiring at the YTD call site, end to end.

    An SPP-indexed card may only resolve its injection formula against the
    SPP-weighted mean. With no Synergrid profile there is none, so the credit
    falls through to the card's printed indicative. Dropping strict= would
    silently resolve it against the ENERGY leg's mean instead: 0,5 x 0,20 =
    0,10 EUR/kWh here, against a card that says 0,03.
    """
    freezer.move_to("2026-07-15 12:00:00+02:00")
    snap = make_snapshot(
        supplier="energiebe",
        contract="energiebe_variable",
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=InjectionRates(current=0.03, factor=0.5, base=0.0, spp_indexed=True),
    )
    entry = _entry(
        **{
            const.CONF_REGION: const.REGION_WALLONIA,
            const.CONF_DSO: const.DSO_ORES,
            const.CONF_METER: const.METER_MONO,
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_CONSUMPTION_KWH: "sensor.cons_total",
            const.CONF_INJECTION_KWH: "sensor.inj_total",
            const.CONF_DSO_TARIFF_MODE: const.DSO_MODE_BI_HORAIRE,
        }
    )
    spots = {
        datetime(2026, 6, 15, 10, tzinfo=UTC): 0.10,
        datetime(2026, 6, 15, 11, tzinfo=UTC): 0.30,
    }

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {datetime(2026, 6, 15, 10, tzinfo=UTC): 1.0}
        if entity_id == "sensor.cons_total":
            return {datetime(2026, 6, 15, 10, tzinfo=UTC): 0.0}
        return {}

    with patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=spots,
            spp_weights=None,  # the profile never arrived
        )
    # 1 kWh injected, nothing drawn: the card's own 0,03, not 0,5 x 0,20.
    assert cost == pytest.approx(-0.03)


@pytest.mark.parametrize("today_on_spp", [False, True])
async def test_ytd_weighs_a_cohort_feed_in_on_the_index_its_own_card_names(
    hass: HomeAssistant, freezer: Any, today_on_spp: bool
) -> None:
    """A signing cohort credits the feed-in on the formula its signing card
    prints, and the live tick and the backfill decide the solar profile on
    that leg. The year-to-date walk asked today's card instead, so a cohort
    signed on a Belpex_SPP formula under a card now on the plain mean had the
    profile dropped and was credited the printed figure, while a cohort on
    the plain mean under a card now on Belpex_SPP was weighted by it."""
    from custom_components.be_electricity_prices import cohort, ytd_cost
    from custom_components.be_electricity_prices.cohort import _CohortLegs

    freezer.move_to("2026-06-20 12:00:00+02:00")
    plain = InjectionRates(current=0.03, factor=0.5, base=0.0, month_indexed=True)
    spp = InjectionRates(current=0.03, factor=0.5, base=0.0, spp_indexed=True)
    snap = make_snapshot(
        supplier="octaplus",
        contract="octaplus_fixed",
        energy=SpotMonthlyRates(factor=1.0, base=0.0),
        injection=spp if today_on_spp else plain,
    )
    entry = _entry(
        **{
            const.CONF_SUPPLIER: "octaplus",
            const.CONF_CONTRACT: "octaplus_fixed",
            const.CONF_REGION: const.REGION_WALLONIA,
            const.CONF_DSO: const.DSO_ORES,
            const.CONF_METER: const.METER_MONO,
            const.CONF_SOLAR_REGIME: const.SOLAR_REGIME_INJECTION,
            const.CONF_CONSUMPTION_KWH: "sensor.cons_total",
            const.CONF_INJECTION_KWH: "sensor.inj_total",
            const.CONF_DSO_TARIFF_MODE: const.DSO_MODE_BI_HORAIRE,
        }
    )
    # flat mean 0.20; SPP-weighted 0.15 (hour 10 weighted 3x vs hour 11)
    spots = {
        datetime(2026, 6, 15, 10, tzinfo=UTC): 0.10,
        datetime(2026, 6, 15, 11, tzinfo=UTC): 0.30,
    }
    weights = {(6, 15, 10): 3.0, (6, 15, 11): 1.0}
    signed = plain if today_on_spp else spp

    async def _legs(*_a: object, **_k: object) -> _CohortLegs:
        return _CohortLegs(energy=None, injection=signed)

    async def _fake_hourly(
        _hass: object, entity_id: str, _start: date, _end: date
    ) -> dict[datetime, float]:
        if entity_id == "sensor.inj_total":
            return {datetime(2026, 6, 15, 10, tzinfo=UTC): 1.0}
        if entity_id == "sensor.cons_total":
            return {datetime(2026, 6, 15, 10, tzinfo=UTC): 0.0}
        return {}

    with (
        patch.object(energy_meters, "_recorder_hourly_kwh", new=_fake_hourly),
        patch.object(cohort, "_cohort_legs", new=_legs),
        patch.object(ytd_cost, "_cohort_legs", new=_legs),
    ):
        cost = await _compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            _stub_extractor(),
            snap,
            entry,
            historical_spots=spots,
            # Handed whenever the live tick loaded it, as for an SPP cohort.
            spp_weights=weights,
        )
    # 1 kWh injected, nothing drawn. The SPP cohort on its weighted mean
    # 0,15; the plain one on the flat mean 0,20, never on the profile.
    assert cost == pytest.approx(-(0.5 * (0.20 if today_on_spp else 0.15)))


def test_workbook_xml_entity_expansion_is_refused() -> None:
    """The four parses here run over a REMOTE workbook.

    Note what the risk actually is: the stdlib parser already refuses an
    EXTERNAL entity (ParseError, it never fetches the URL), so swapping to
    defusedxml buys nothing there. What the stdlib DOES do is expand nested
    INTERNAL entities, which is a memory DoS on a file we do not control.
    This pins that the parse refuses such a payload rather than expanding it.
    """
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE r ['
        '<!ENTITY a "AAAAAAAAAA">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">'
        '<!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">'
        "]><r>&d;</r>"
    )
    with (
        tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as buf,
        zipfile.ZipFile(buf, "w") as z,
    ):
        z.writestr("xl/workbook.xml", bomb)
    path = Path(buf.name)
    try:
        with (
            pytest.raises(Exception) as excinfo,
            synergrid.WorkbookZip(path, 1 << 20) as workbook,
        ):
            synergrid._resolve_sheet_path(workbook)
        assert "Entities" in type(excinfo.value).__name__, (
            f"expansion must be refused, got {type(excinfo.value).__name__}"
        )
    finally:
        path.unlink(missing_ok=True)


async def test_fetch_spp_weights_still_never_raises_on_a_hostile_payload() -> None:
    """fetch_spp_weights promises it never raises. defusedxml's exceptions are
    not ParseError subclasses, so confirm a hostile workbook still degrades to
    an empty mapping and the coordinator falls back to the plain mean."""
    with (
        tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as buf,
        zipfile.ZipFile(buf, "w") as z,
    ):
        z.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?>'
            '<!DOCTYPE r [<!ENTITY a "AA"><!ENTITY b "&a;&a;&a;">]><r>&b;</r>',
        )
    path = Path(buf.name)

    async def _fake_download(_session: object, _url: str) -> Path:
        return path

    with patch.object(synergrid, "_download", _fake_download):
        out = await synergrid.fetch_spp_weights(MagicMock(), 2026)
    assert out == {}


# ---- degressive federal excise ----------------------------------------------


@pytest.mark.parametrize(
    ("annual_kwh", "expected"),
    [
        (0.0, 0.01421),  # a fresh connection is priced at the first band
        (3500.0, 0.01421),  # wholly inside the first tranche
        (20_000.0, 0.01421),  # exactly fills it
        # Past the first tranche the rate is a blend, not the next band:
        # 20 000 at 1,421 + 10 000 at 1,209, over 30 000 kWh.
        (30_000.0, (20_000 * 0.01421 + 10_000 * 0.01209) / 30_000),
        (50_000.0, (20_000 * 0.01421 + 30_000 * 0.01209) / 50_000),
        (
            750_000.0,
            (20_000 * 0.01421 + 30_000 * 0.01209 + 700_000 * 0.01139) / 750_000,
        ),
        # Past the card's ceiling the last rate extends; it never invents one.
        (
            5_000_000.0,
            (20_000 * 0.01421 + 30_000 * 0.01209 + 4_950_000 * 0.01139) / 5_000_000,
        ),
    ],
)
def test_resolve_excise_blends_the_schedule_over_the_volume(
    annual_kwh: float, expected: float
) -> None:
    """The cards call it "un tarif degressif PAR TRANCHE de consommation,
    calcule sur une base annuelle", so each slice of the year is billed at its
    own band. Billing the whole volume at the band the total lands in is a
    different and always cheaper number: 30 000 kWh was billed 362,70 EUR
    where the schedule charges 405,10."""
    # The bands are Engie's August 2026 professional schedule, in EUR/kWh.
    snap = make_snapshot(
        taxes=TaxOverlay(
            federal_excise=0.0,
            energy_contribution=0.0019261,
            federal_excise_bands=(
                (20_000.0, 0.01421),
                (50_000.0, 0.01209),
                (1_000_000.0, 0.01139),
            ),
        )
    )
    assert resolve_excise_band(snap, annual_kwh).taxes.federal_excise == pytest.approx(
        expected
    )


def test_resolve_excise_bills_each_tranche_at_its_own_rate() -> None:
    """The annual total, spelled out in euros rather than in a blended rate."""
    from custom_components.be_electricity_prices.providers._resolve import (
        blended_excise_rate,
    )

    bands = ((20_000.0, 0.01421), (50_000.0, 0.01209), (1_000_000.0, 0.01139))
    assert blended_excise_rate(bands, 30_000.0) * 30_000 == pytest.approx(405.10)
    # What it used to bill, for the record: the whole volume at one band.
    assert pytest.approx(362.70) == 30_000 * 0.01209


def test_resolve_excise_band_is_identity_without_bands() -> None:
    # Every residential card prints one rate; the resolver must not copy.
    snap = make_snapshot(
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002)
    )
    assert resolve_excise_band(snap, 3500.0) is snap
    assert resolve_excise_band(snap, 900_000.0) is snap


# EV-0926-GS1800V-nl: 1.800 kWh at 10,60 c/kWh, the remainder on
# "1,12 x Belpex-RLP-M + 20 EUR/MWh" excl. btw against a VAT-inclusive card.
_TIER_KWH, _TIER_RATE = 1800.0, 0.1060
_TIER_FACTOR, _TIER_BASE = 1.12 * 1.06, 0.020 * 1.06


def _tiered_snapshot() -> Any:
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    return make_snapshot(
        energy=SpotMonthlyRates(
            factor=_TIER_FACTOR,
            base=_TIER_BASE,
            tier_kwh=_TIER_KWH,
            tier_rate=_TIER_RATE,
            yearly_fixed_fee=50.0,
            rlp_indexed=True,
            rlp_blend="flanders",
        )
    )


@pytest.mark.parametrize("annual_kwh", [2500.0, 3500.0, 6000.0])
@pytest.mark.parametrize("mean", [0.060, 0.090])
def test_resolve_volume_tier_reproduces_the_annual_bill(
    annual_kwh: float, mean: float
) -> None:
    """The tranche blended into the formula has to cost what the card bills.

    EnergyVision's Voordeelzekerheid settles the year so the full 1.800 kWh is
    charged at the fixed rate whenever the volume allowed it, so the year costs
    ``1800 x fixed + rest x formula`` however the pro-rata-per-day allowance
    fell across the months. The blend is that number exactly rather than an
    approximation of it, which is what lets the engine keep pricing one
    formula and never learn about tranches.
    """
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_volume_tier,
    )

    resolved = resolve_volume_tier(_tiered_snapshot(), annual_kwh)
    rate = energy_eur_per_kwh(
        resolved.energy, datetime(2026, 3, 4, 9, tzinfo=UTC), mean
    )
    variable = _TIER_FACTOR * mean + _TIER_BASE
    billed = _TIER_KWH * _TIER_RATE + (annual_kwh - _TIER_KWH) * variable
    assert rate * annual_kwh == pytest.approx(billed)
    # And the tranche is spent, so a second pass cannot charge it twice.
    again = resolve_volume_tier(resolved, annual_kwh)
    assert again.energy == resolved.energy


def test_resolve_volume_tier_inside_the_tranche_drops_the_formula() -> None:
    """A household that never leaves the tranche is on a flat rate, and has to
    come back as one. Leaving it here with a zeroed factor prices correctly and
    still demands a monthly mean, so a month with no cached spot would fail the
    tick over a coefficient that cannot matter."""
    from custom_components.be_electricity_prices.providers._rates import FixedRates
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_volume_tier,
    )

    resolved = resolve_volume_tier(_tiered_snapshot(), 1200.0)
    assert isinstance(resolved.energy, FixedRates)
    assert resolved.energy.single == pytest.approx(_TIER_RATE)
    # The standing charge rides along; it is not part of the tranche.
    assert resolved.energy.yearly_fixed_fee == pytest.approx(50.0)


def test_resolve_volume_tier_is_identity_without_a_tranche() -> None:
    """Every card but EnergyVision's tiered range prices its whole volume one
    way, and a resolver that copied them would churn every snapshot read."""
    from custom_components.be_electricity_prices.providers._rates import (
        FixedRates,
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_volume_tier,
    )

    plain = make_snapshot(energy=SpotMonthlyRates(factor=1.0, base=0.0))
    assert resolve_volume_tier(plain, 3500.0) is plain
    flat = make_snapshot(energy=FixedRates(single=0.2))
    assert resolve_volume_tier(flat, 3500.0) is flat
    # No volume to measure the tranche against: leave the card alone rather
    # than guess which side of it the household sits on.
    tiered = _tiered_snapshot()
    assert resolve_volume_tier(tiered, 0.0) is tiered


def test_resolve_excise_band_leaves_the_rest_of_the_card_alone() -> None:
    snap = make_snapshot(
        taxes=TaxOverlay(
            federal_excise=0.0,
            energy_contribution=0.0019261,
            flanders_renewables=0.01466,
            energy_fund_eur_per_month=10.07,
            vat_rate=0.21,
            federal_excise_bands=((20_000.0, 0.01421), (50_000.0, 0.01209)),
        )
    )
    out = resolve_excise_band(snap, 30_000.0)
    assert out.taxes.federal_excise == pytest.approx(
        (20_000 * 0.01421 + 10_000 * 0.01209) / 30_000
    )
    assert out.taxes.energy_contribution == pytest.approx(0.0019261)
    assert out.taxes.flanders_renewables == pytest.approx(0.01466)
    assert out.taxes.energy_fund_eur_per_month == pytest.approx(10.07)
    assert out.taxes.vat_rate == pytest.approx(0.21)
    assert out.energy is snap.energy
    assert out.dsos is snap.dsos


# ---- professional injection is credited as printed ------------------------


def _pro_snapshot(*, vat_applies: bool) -> Any:
    return make_snapshot(
        taxes=TaxOverlay(
            federal_excise=0.01421, energy_contribution=0.0019261, vat_rate=0.21
        ),
        injection=InjectionRates(
            current=0.05, factor=1.0, base=-0.013, vat_applies=vat_applies
        ),
    )


@pytest.mark.parametrize("taxed", [True, False])
@pytest.mark.parametrize("include_vat", [True, False])
def test_apply_vat_never_grosses_an_injection(taxed: bool, include_vat: bool) -> None:
    """The cards tax it "sauf si votre entreprise n'est pas assujettie TVA, ou
    bien si elle en est exemptee". An entry priced with VAT is a business that
    cannot deduct it, so one of those: it was credited 21% too much."""
    snap = _pro_snapshot(vat_applies=taxed)
    out = apply_vat(snap, include_vat=include_vat)
    assert out.injection is snap.injection
    assert out.taxes.vat_rate == (0.21 if include_vat else 0.0)


def test_resolve_volume_tier_withholds_the_tranche_from_a_night_circuit() -> None:
    """Footnote a grants the tranche and withholds it in the same breath:
    *"van toepassing op de eerste 1.800 kWh verbruik van je enkelvoudig tarief
    ... Niet van toepassing op het exclusief nacht tarief."* The card prints no
    per-register formula, so an exclusive-night entry falls through to the mono
    pair, and folding the tranche into that pair handed a night circuit a
    discount the card never gives it."""
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.providers._resolve import (
        resolve_volume_tier,
    )

    resolved = resolve_volume_tier(_tiered_snapshot(), 3500.0, meter="exclusive_night")
    energy = resolved.energy
    assert isinstance(energy, SpotMonthlyRates)
    # The formula as the card prints it, untouched by the tranche.
    assert energy.factor == pytest.approx(_TIER_FACTOR)
    assert energy.base == pytest.approx(_TIER_BASE)
    # And spent, so no later pass can fold it in after all.
    assert energy.tier_kwh is None
    assert energy.tier_rate is None
    # A mono entry on the same card still gets it.
    mono = resolve_volume_tier(_tiered_snapshot(), 3500.0).energy
    assert isinstance(mono, SpotMonthlyRates)
    assert mono.factor != pytest.approx(_TIER_FACTOR)
