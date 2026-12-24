"""Synergrid RLP profile fetch/parse and the RLP-weighted month mean."""

from __future__ import annotations

import asyncio
import io
import tempfile
import zipfile
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from xml.sax.saxutils import escape

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import const, synergrid, synergrid_rlp
from custom_components.be_electricity_prices.coordinator import (
    BePricesCoordinator,
)
from custom_components.be_electricity_prices.coordinator_profiles import _profile_store
from custom_components.be_electricity_prices.providers._rates import RlpBlend
from custom_components.be_electricity_prices.spot_stats import (
    _bucket_by_local_month,
    _rlp_hour_weight,
    _rlp_month_mean,
    _rlp_weighted_month_mean,
)
from custom_components.be_electricity_prices.synergrid import RLP_BLENDS
from tests import FakeBody
from tests.harness import MockConfigEntry


def _rlp_weights_from_rows(rows: Iterable[list[Any]], blend: str = "distinct") -> Any:
    """One blend straight from sheet rows: the two halves the reader runs."""
    return synergrid_rlp._weights_for_blend(
        synergrid_rlp._rlp_groups_from_rows(rows), blend
    )


def _sheet(
    curves: list[list[float]], hours: int, curve_names: list[str] | None = None
) -> list[list[Any]]:
    """Rows in the RLP96UbyDGO layout: names, DGO labels, EAN codes, then one
    quarter per row for ``hours`` local clock hours of 1 July, with one
    column per curve in ``curves`` (each already summing to one)."""
    labelled = curve_names or [f"DSO {i}" for i in range(len(curves))]
    names = [None] * 7 + list(labelled)
    labels = [None] * 7 + ["DGO"] * len(curves)
    eans = ["CET", "Year", "Month", "Day", "h", "Min", "Date"] + [
        str(541448800000 + i) for i in range(len(curves))
    ]
    rows: list[list[Any]] = [names, labels, eans]
    for q in range(hours * 4):
        rows.append(
            [
                46204.0 + q / 96,
                2026.0,
                7.0,
                1.0,
                float(q // 4),
                float(15 * (q % 4)),
                46204.0,
            ]
            + [curve[q] for curve in curves]
        )
    return rows


# Three distinct curves shared by 3 / 2 / 1 columns: the same fixture priced
# three ways, one per supplier's blend.
_FLUVIUS = [0.1, 0.1, 0.1, 0.1, 0.15, 0.15, 0.15, 0.15]  # sums to 1
_WALLONIA = [0.2, 0.2, 0.2, 0.2, 0.05, 0.05, 0.05, 0.05]
_SIBELGA = [0.05, 0.05, 0.05, 0.05, 0.2, 0.2, 0.2, 0.2]
_BLEND_ROWS = _sheet(
    [_FLUVIUS, _FLUVIUS, _FLUVIUS, _WALLONIA, _WALLONIA, _SIBELGA],
    2,
    ["Fluvius Antwerpen", "GASELWEST", "IMEWO", "ORES (Namur)", "RESA", "SIBELGA"],
)


def test_rlp_weights_distinct_blend_averages_the_distinct_curves() -> None:
    """Eight identical Fluvius columns count once: the default "distinct" blend
    is the equal mean over the DISTINCT curves, keyed by local clock hour with
    the four quarters summed (Eneco's Belpex-RLP-M)."""
    weights = _rlp_weights_from_rows(_BLEND_ROWS)
    assert set(weights) == {(7, 1, 0), (7, 1, 1)}
    assert weights[(7, 1, 0)] == pytest.approx((0.4 + 0.8 + 0.2) / 3)
    assert weights[(7, 1, 1)] == pytest.approx((0.6 + 0.2 + 0.8) / 3)
    assert sum(weights.values()) == pytest.approx(1.0)


def test_rlp_weights_columns_blend_weights_each_curve_by_its_columns() -> None:
    """The "columns" blend weights every DSO column equally, i.e. each distinct
    curve by how many share it: 3 Fluvius, 2 Walloon, 1 Sibelga (energie.be)."""
    weights = _rlp_weights_from_rows(_BLEND_ROWS, "columns")
    assert weights[(7, 1, 0)] == pytest.approx((3 * 0.4 + 2 * 0.8 + 1 * 0.2) / 6)
    assert weights[(7, 1, 1)] == pytest.approx((3 * 0.6 + 2 * 0.2 + 1 * 0.8) / 6)
    assert sum(weights.values()) == pytest.approx(1.0)


def test_rlp_weights_flanders_blend_is_the_fluvius_curve_alone() -> None:
    """The "flanders" blend is the group carrying a Fluvius name (Energy
    Knights bills on the customer's DSO); a sheet without one is refused."""
    weights = _rlp_weights_from_rows(_BLEND_ROWS, "flanders")
    # Fluvius alone, four quarters summed: hour 0 = 4 x 0.1, hour 1 = 4 x 0.15.
    assert weights[(7, 1, 0)] == pytest.approx(0.4)
    assert weights[(7, 1, 1)] == pytest.approx(0.6)
    assert sum(weights.values()) == pytest.approx(1.0)
    no_fluvius = _sheet([_WALLONIA, _SIBELGA], 2, ["ORES (Namur)", "SIBELGA"])
    with pytest.raises(ValueError, match="no Fluvius curve"):
        _rlp_weights_from_rows(no_fluvius, "flanders")


def test_rlp_weights_refuse_a_sheet_that_does_not_sum_to_one() -> None:
    half = [0.125] * 4 + [0.0] * 4
    with pytest.raises(ValueError):
        _rlp_weights_from_rows(_sheet([half], 2))


def test_rlp_weights_skip_a_column_with_gaps_and_refuse_an_empty_sheet() -> None:
    full = [0.125] * 8
    gappy: list[Any] = [0.125] * 7 + [None]
    weights = _rlp_weights_from_rows(_sheet([full, gappy], 2))
    assert weights[(7, 1, 0)] == pytest.approx(0.5)
    with pytest.raises(ValueError):
        _rlp_weights_from_rows(_sheet([gappy], 2))
    with pytest.raises(ValueError):
        _rlp_weights_from_rows([[None] * 8])


def test_rlp_month_mean_weights_local_hours() -> None:
    """A UTC 10:00 price in July is the local 12:00 hour: the weight that
    applies is the local one, which is how Synergrid keys the profile and how
    Eneco's published values come out to the cent."""
    spots = {
        datetime(2026, 7, 1, 10, tzinfo=UTC): 50.0,  # local 12:00
        datetime(2026, 7, 1, 18, tzinfo=UTC): 150.0,  # local 20:00
        datetime(2026, 7, 1, 2, tzinfo=UTC): 999.0,  # local 04:00, no weight
    }
    weights = {(7, 1, 12): 1.0, (7, 1, 20): 3.0, (7, 1, 10): 100.0, (7, 1, 18): 100.0}
    bucket = _bucket_by_local_month(spots)
    assert _rlp_month_mean(bucket, weights, 2026, 7) == pytest.approx(
        (50.0 * 1.0 + 150.0 * 3.0) / 4.0
    )
    assert _rlp_weighted_month_mean(spots, weights, 2026, 7) == pytest.approx(125.0)
    assert _rlp_month_mean(bucket, weights, 2026, 6) is None
    assert _rlp_month_mean(bucket, {}, 2026, 7) is None


def test_rlp_hour_weight_halves_the_repeated_autumn_hour() -> None:
    """Synergrid's workbook is in local time: on the autumn changeover day
    the 02:00 row holds both instants' quarters (0,000173 against 0,000086
    for its neighbours in the 2026 file). Each of the two UTC hours that read
    as 02:00 gets half, so the month mean weighs the hour as the two hours it
    is and not four."""
    weights = {(10, 25, 1): 1.0, (10, 25, 2): 2.0, (10, 25, 3): 1.0}
    spots = {
        datetime(2026, 10, 24, 23, tzinfo=UTC): 10.0,  # 01:00 CEST
        datetime(2026, 10, 25, 0, tzinfo=UTC): 20.0,  # 02:00 CEST, first pass
        datetime(2026, 10, 25, 1, tzinfo=UTC): 40.0,  # 02:00 CET, second pass
        datetime(2026, 10, 25, 2, tzinfo=UTC): 30.0,  # 03:00 CET
    }
    assert _rlp_weighted_month_mean(spots, weights, 2026, 10) == pytest.approx(
        (10.0 + 20.0 + 40.0 + 30.0) / 4.0
    )
    plain = dt_util.as_local(datetime(2026, 10, 24, 23, tzinfo=UTC))
    assert _rlp_hour_weight(weights, plain) == 1.0
    assert _rlp_hour_weight(None, plain) is None
    assert _rlp_hour_weight({}, plain) is None
    unlisted = dt_util.as_local(datetime(2026, 10, 25, 5, tzinfo=UTC))
    assert _rlp_hour_weight(weights, unlisted) is None


async def test_fetch_rlp_returns_empty_on_download_error() -> None:
    session = MagicMock()
    with patch.object(
        synergrid, "_download", new=AsyncMock(side_effect=aiohttp.ClientError("boom"))
    ):
        assert await synergrid_rlp.fetch_rlp_blends(session, 2026, RLP_BLENDS) == {}


async def test_fetch_rlp_returns_empty_on_a_bad_workbook_and_cleans_up() -> None:
    with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsb") as garbage:
        garbage.write(b"not a workbook")
    session = MagicMock()
    with patch.object(
        synergrid, "_download", new=AsyncMock(return_value=Path(garbage.name))
    ):
        assert await synergrid_rlp.fetch_rlp_blends(session, 2026, RLP_BLENDS) == {}
    assert not Path(garbage.name).exists()


async def test_fetch_rlp_asks_the_parser_for_exactly_the_blends_wanted() -> None:
    seen: dict[str, Any] = {}

    def fake_parse(_path: Any, blends: Any) -> dict[str, dict[Any, float]]:
        seen["blends"] = list(blends)
        return {b: {(1, 1, 0): 1.0} for b in blends}

    with (
        patch.object(synergrid, "_download", new=AsyncMock(return_value=Path("x"))),
        patch.object(synergrid_rlp, "_parse_rlp_blends", new=fake_parse),
        patch.object(
            synergrid_rlp.asyncio,
            "to_thread",
            new=AsyncMock(side_effect=lambda f, *a: f(*a)),
        ),
    ):
        await synergrid_rlp.fetch_rlp_blends(MagicMock(), 2026, ("flanders",))
    assert seen["blends"] == ["flanders"]


async def test_fetch_rlp_blends_reads_the_workbook_once_for_every_blend() -> None:
    """The read is the expensive half and the blends are reductions of it, so
    asking for three is one download and one parse, not three of each. That is
    what lets the compare page price each card on its own index without paying
    3,4 MB per blend."""
    downloads: list[str] = []

    async def fake_download(_session: Any, url: str, **_kw: Any) -> Path:
        downloads.append(url)
        return Path("x")

    def fake_parse(_path: Any, blends: Any) -> dict[str, dict[Any, float]]:
        return {b: {(1, 1, 0): float(len(b))} for b in blends}

    with (
        patch.object(synergrid, "_download", new=fake_download),
        patch.object(synergrid_rlp, "_parse_rlp_blends", new=fake_parse),
        patch.object(
            synergrid_rlp.asyncio,
            "to_thread",
            new=AsyncMock(side_effect=lambda f, *a: f(*a)),
        ),
    ):
        out = await synergrid_rlp.fetch_rlp_blends(
            MagicMock(), 2026, ("distinct", "columns", "flanders")
        )
    assert len(downloads) == 1
    assert set(out) == {"distinct", "columns", "flanders"}


def test_one_grouping_serves_every_blend_and_a_failing_one_stands_alone() -> None:
    """The sheet is grouped once and each blend is a combination of the groups,
    which is what makes three blends one read. Only the flanders blend can fail
    on its own, when the sheet carries no Fluvius column, and it must not take
    the other two with it."""
    groups = synergrid_rlp._rlp_groups_from_rows(iter(_BLEND_ROWS))
    for blend in synergrid.RLP_BLENDS:
        assert synergrid_rlp._weights_for_blend(
            groups, blend
        ) == _rlp_weights_from_rows(iter(_BLEND_ROWS), blend)
    no_fluvius = synergrid_rlp._rlp_groups_from_rows(
        iter(_sheet([_WALLONIA, _SIBELGA], 2, ["ORES (Namur)", "SIBELGA"]))
    )
    assert synergrid_rlp._weights_for_blend(no_fluvius, "distinct")
    with pytest.raises(ValueError):
        synergrid_rlp._weights_for_blend(no_fluvius, "flanders")


async def test_fetch_rlp_asks_for_the_newest_all_dso_address_first() -> None:
    """2027's all-DSOs workbook is the XML one in the year's RLP folder; any
    other year is read off the download page."""
    seen: list[str] = []

    async def fake_download(_session: Any, url: str) -> Path:
        seen.append(url)
        raise aiohttp.ClientError("stop here")

    with patch.object(synergrid, "_download", new=fake_download):
        assert await synergrid_rlp.fetch_rlp_blends(MagicMock(), 2027, RLP_BLENDS) == {}
    assert seen == [f"{synergrid._BASE_URL}/2027/RLP/Curves%20RLPU.xlsx"]


# ---- the energy leg's month spot -----------------------------------------------


def _bucket_for(prices: dict[int, float]) -> Any:
    """A September 2026 bucket with one hourly price per given local hour of
    the 10th, a Thursday."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.spot_stats import (
        _bucket_by_local_month,
    )

    spots = {
        datetime(2026, 9, 10, h, tzinfo=dt_util.DEFAULT_TIME_ZONE).astimezone(UTC): p
        for h, p in prices.items()
    }
    return _bucket_by_local_month(spots)


def test_energy_month_spot_prefers_the_published_index() -> None:
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import _energy_month_spot

    leg = SpotMonthlyRates(
        factor=1.0, base=0.0, rlp_indexed=True, index_realised=0.1334366
    )
    bucket = _bucket_for({12: 0.05, 20: 0.15})
    cache: dict[tuple[int, int], float | None] = {}
    assert _energy_month_spot(
        leg, bucket, 2026, 9, date(2026, 9, 30), {(9, 10, 12): 1.0}, cache
    ) == pytest.approx(0.1334366)
    assert cache == {}


def test_energy_month_spot_weights_an_rlp_leg_and_falls_back_to_the_plain_mean() -> (
    None
):
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import _energy_month_spot

    bucket = _bucket_for({12: 0.05, 20: 0.15})
    weights = {(9, 10, 12): 1.0, (9, 10, 20): 3.0}
    rlp_leg = SpotMonthlyRates(factor=1.0, base=0.0, rlp_indexed=True)
    plain_leg = SpotMonthlyRates(factor=1.0, base=0.0)
    today = date(2026, 9, 30)
    # The weighted mean for an RLP leg with the profile loaded.
    assert _energy_month_spot(rlp_leg, bucket, 2026, 9, today, weights, {}) == (
        pytest.approx((0.05 + 3 * 0.15) / 4)
    )
    # The plain mean for a plain leg, and for an RLP leg without the profile.
    assert _energy_month_spot(plain_leg, bucket, 2026, 9, today, weights, {}) == (
        pytest.approx(0.10)
    )
    assert _energy_month_spot(rlp_leg, bucket, 2026, 9, today, None, {}) == (
        pytest.approx(0.10)
    )
    # Weights that cover none of the cached hours fall to the plain mean too.
    assert _energy_month_spot(
        rlp_leg, bucket, 2026, 9, today, {(1, 1, 0): 1.0}, {}
    ) == pytest.approx(0.10)
    # A closed month with two cached hours is too thin to trust, weighted or not.
    assert (
        _energy_month_spot(rlp_leg, bucket, 2026, 9, date(2026, 11, 1), weights, {})
        is None
    )
    # Memoised per month.
    cache: dict[tuple[int, int], float | None] = {}
    _energy_month_spot(rlp_leg, bucket, 2026, 9, today, weights, cache)
    assert cache == {(2026, 9): pytest.approx((0.05 + 3 * 0.15) / 4)}


# ---- coordinator lifecycle, mirroring the SPP profile ---------------------------


def _entry(**extra: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=const.DOMAIN,
        data={
            const.CONF_SUPPLIER: "eneco",
            const.CONF_CONTRACT: "power_flex",
            const.CONF_REGION: const.REGION_WALLONIA,
            const.CONF_DSO: const.DSO_ORES,
            const.CONF_API_KEY: "k",
            **extra,
        },
    )


def _fake_blends(**per_blend: float) -> AsyncMock:
    """Stand in for the multi-blend fetch: one curve per blend asked for, each
    distinguishable so a caller reading the wrong one is visible."""

    async def fetch(_session: Any, _year: int, blends: Any) -> dict[str, Any]:
        return {b: {(9, 15, 10): per_blend.get(b, 2.0)} for b in blends}

    return AsyncMock(side_effect=fetch)


async def test_ensure_rlp_weights_fetches_when_stale(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(),
    ) as mock:
        await coord._ensure_rlp_weights()
        await coord._ensure_rlp_weights()  # fresh: no second download
    assert mock.await_count == 1
    assert coord._rlp_weights == {(9, 15, 10): 2.0}
    assert coord._rlp_weights_year == 2026


async def test_two_entries_share_one_profile_download(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The RLP curve is national: one year, one blend, one file. Each entry
    used to download and parse its own copy, 18 s of it on a Raspberry Pi, and
    deferring the fetch to a background task made that worse rather than
    better because every entry then started at the same moment instead of one
    after another. The second entry must find the first one's row."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    first, second = _entry(), _entry()
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    coord_a = BePricesCoordinator(hass, first)
    coord_b = BePricesCoordinator(hass, second)
    fake = {(9, 15, 10): 2.0}
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(),
    ) as mock:
        await asyncio.gather(
            coord_a._ensure_rlp_weights("distinct"),
            coord_b._ensure_rlp_weights("distinct"),
        )
    assert mock.await_count == 1, "two entries, one national curve, one download"
    assert coord_a._rlp_weights == fake
    assert coord_b._rlp_weights == fake

    # A month later the row has aged past the entry's own refresh window, so
    # the shared layer does not hand it on.
    freezer.move_to("2026-10-20 12:00:00+02:00")
    third = _entry()
    third.add_to_hass(hass)
    coord_c = BePricesCoordinator(hass, third)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(),
    ) as mock:
        await coord_c._ensure_rlp_weights("distinct")
    assert mock.await_count == 1


async def test_one_download_serves_every_blend(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The curves differ per blend, but they are reductions of one file, so the
    entry holds all of them after a single download: switching its own blend
    re-reads nothing, and the compare page can price a foreign card on the
    blend that card names."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(distinct=1.0, columns=2.0, flanders=3.0),
    ) as mock:
        await coord._ensure_rlp_weights("distinct")
        await coord._ensure_rlp_weights("distinct")  # fresh: no second download
        await coord._ensure_rlp_weights("flanders")  # already held: no download
    assert mock.await_count == 1
    assert coord._rlp_blend == "flanders"
    assert coord._rlp_weights == {(9, 15, 10): 3.0}
    # Each blend answers its own curve, not the entry's.
    assert coord.rlp_weights_for_blend("distinct") == {(9, 15, 10): 1.0}
    assert coord.rlp_weights_for_blend("columns") == {(9, 15, 10): 2.0}
    assert coord.rlp_weights_for_blend("flanders") == {(9, 15, 10): 3.0}
    assert coord.rlp_weights_for_blend("nonesuch") is None


async def test_ensure_rlp_weights_backs_off_after_failure(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(return_value={}),
    ) as mock:
        await coord._ensure_rlp_weights()
        await coord._ensure_rlp_weights()
    assert mock.await_count == 1
    assert coord._rlp_failed_at is not None
    assert coord._rlp_weighted_month_mean(2026, 9, {}) is None


async def test_a_restart_in_a_new_year_keeps_last_years_curve(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A process running at midnight on 31 December keeps last year's curve
    while the new year's file is missing; a restart asked only for the new
    year and priced the plain mean, though the store still held last year's.
    It now takes the stored year and keeps asking for the current one."""
    freezer.move_to("2026-12-20 12:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(distinct=1.0, columns=2.0, flanders=3.0),
    ):
        await coord._ensure_rlp_weights("distinct")

    hass.data.pop(const.DOMAIN, None)
    freezer.move_to("2027-01-05 12:00:00+01:00")
    reloaded = BePricesCoordinator(hass, entry)
    await reloaded.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(return_value={}),
    ) as mock:
        await reloaded._ensure_rlp_weights("distinct")
        await reloaded._ensure_rlp_weights("distinct")
    assert mock.await_count == 1, "the 12 h back-off still applies"
    assert reloaded._rlp_weights == {(9, 15, 10): 1.0}
    assert reloaded._rlp_weights_year == 2026, "so the current year is retried"
    assert reloaded.rlp_weights_for_blend("flanders") == {(9, 15, 10): 3.0}

    freezer.move_to("2027-01-06 01:00:00+01:00")
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(distinct=5.0),
    ):
        await reloaded._ensure_rlp_weights("distinct")
    assert reloaded._rlp_weights == {(9, 15, 10): 5.0}
    assert reloaded._rlp_weights_year == 2027


async def test_an_earlier_year_is_weighted_on_its_own_curve(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The curve is keyed by local (month, day, hour) without its year and the
    coordinator holds the running year's, so a backfill reaching into 2025
    weighted it on 2026's: a load profile follows its year's weekdays, and a
    2025 month's index moved by 0,3 to 7,8% by blend. An earlier year takes
    its own file now. The year held stands in for a later one Synergrid has
    not published, and for an earlier one whose file cannot be had; only the
    year before the running one is kept."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )

    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)

    async def fetch(_session: Any, year: int, blends: Any) -> dict[str, Any]:
        return {} if year == 2024 else {b: {(9, 15, 10): float(year)} for b in blends}

    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(side_effect=fetch),
    ) as mock:
        await coord._ensure_rlp_weights("flanders")
        held = await coord.rlp_weights_for_year(2026, "flanders")
        later = await coord.rlp_weights_for_year(2027, "flanders")
        earlier = await coord.rlp_weights_for_year(2025, "flanders")
        unpublished = await coord.rlp_weights_for_year(2024, "flanders")
        older = await coord.rlp_weights_for_year(2023, "flanders")
    assert held == later == unpublished == {(9, 15, 10): 2026.0}
    assert earlier == {(9, 15, 10): 2025.0}
    assert older == {(9, 15, 10): 2023.0}
    assert [call.args[1] for call in mock.await_args_list] == [2026, 2025, 2024, 2023]
    kept = {year for _kind, year, _blend in _profile_cache(hass)}
    assert kept == {2025, 2026}
    # And says which year's curve it is, for the bill_cost action to name a
    # year weighted on another's.
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(side_effect=fetch),
    ):
        assert await coord.rlp_year_curve(2026, "flanders") == (held, True)
        assert await coord.rlp_year_curve(2027, "flanders") == (held, False)
        assert await coord.rlp_year_curve(2025, "flanders") == (earlier, True)
        assert await coord.rlp_year_curve(2024, "flanders") == (held, False)


async def test_a_closed_years_curve_stands_whatever_its_age(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A year's file is revised while it runs and not after. On the running
    year's monthly rule last year's curve was downloaded again once it was
    30 days old, and when that download failed the row held was set aside
    for the running year's curve, another year's weekdays, and asked for
    again on every call. A year the store does not hold still waits out a
    failed download before it is asked again."""
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _CLOSED_YEAR_RETRY_TTL,
        _profile_cache,
    )

    freezer.move_to("2027-03-15 10:00:00+01:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    cache = _profile_cache(hass)
    aged = dt_util.utcnow() - timedelta(days=40)
    for blend in RLP_BLENDS:
        cache[("rlp", 2026, blend)] = ({(9, 15, 10): 2026.0}, aged)

    async def fetch(_session: Any, year: int, blends: Any) -> dict[str, Any]:
        return {b: {(9, 15, 10): 2027.0} for b in blends} if year == 2027 else {}

    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=AsyncMock(side_effect=fetch),
    ) as mock:
        await coord._ensure_rlp_weights("distinct")
        last_year = [await coord.rlp_year_curve(2026, "distinct") for _ in range(3)]
        unheld = [await coord.rlp_year_curve(2025, "distinct") for _ in range(3)]
        freezer.tick(_CLOSED_YEAR_RETRY_TTL + timedelta(minutes=1))
        await coord.rlp_year_curve(2025, "distinct")
    assert last_year == [({(9, 15, 10): 2026.0}, True)] * 3
    assert unheld == [({(9, 15, 10): 2027.0}, False)] * 3
    assert [call.args[1] for call in mock.await_args_list] == [2027, 2025, 2025]
    assert cache[("rlp", 2026, "distinct")][1] == aged, "not downloaded again"


class _Page:
    def __init__(self, status: int, body: str | bytes) -> None:
        self.status = status
        self.content_length = None
        self.headers: dict[str, str] = {}
        self.history = ()
        self.request_info = MagicMock()
        self.content = FakeBody(body.encode("utf-8") if isinstance(body, str) else body)

    async def __aenter__(self) -> _Page:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False


def _site(pages: dict[str, bytes]) -> MagicMock:
    """A session serving ``pages`` by address, and a 404 for any other."""
    session = MagicMock()
    session.get = MagicMock(
        side_effect=lambda url, **_kw: (
            _Page(200, pages[str(url)]) if str(url) in pages else _Page(404, b"")
        )
    )
    return session


# Synergrid's download page as served on 8 December 2026, its two session
# values blanked.
_PAGE = Path(__file__).parent / "fixtures" / "synergrid_profiles_page.html"

# 2027's all-DSOs sheet as Synergrid lays it out: over the curve columns H to
# AC the DSO names, their DGO labels and their EAN codes, the third row also
# heading the local time columns A to G.
_RLPU_NAMES = [
    "FLUVIUS ANTWERPEN",
    "Fluvius Limburg",
    "Fluvius West",
    "Fluvius Zenne-Dijle",
    "Fluvius Halle-Vilvoorde",
    "Fluvius Imewo",
    "Fluvius Midden-Vlaanderen",
    "Fluvius Kempen",
    "ORES (Brabant Wallon)",
    "ORES (Est)",
    "ORES (Hainaut)",
    "ORES (Hainaut)",
    "ORES (Luxembourg)",
    "ORES (Mouscron)",
    "ORES (Namur)",
    "ORES (Verviers)",
    "RESA",
    "SIBELGA",
    "SIBELGA",
    "SMALL",
    "SMALL",
    "SMALL",
]
_RLPU_DGOS = [
    "Fluvius Antwerpen",
    *_RLPU_NAMES[1:10],
    "ORES (Hainaut Élec2)",
    "ORES (Hainaut Élec1)",
    *_RLPU_NAMES[12:17],
    "SIBELGA-IE",
    "SIBELGA-SE",
    "Régie de Wavre",
    "AIEG",
    "AIESH",
]
_RLPU_EANS = [
    "5414488001704",
    "5414492999998",
    "5414488002008",
    "5414488002107",
    "5414488001902",
    "5414488000707",
    "5414488000806",
    "5414488001803",
    "5414490000504",
    "5414490001105",
    "5414490000207",
    "5414490000603",
    "5414490001006",
    "5414490000801",
    "5414490000900",
    "5414490000108",
    "5414567999991",
    "5414489000102",
    "5414489000409",
    "5414557999994",
    "5499842496501",
    "5499982193704",
]
# The curve each column carries, as the model's RLP_CLcoef assigns them:
# Fluvius 1, the Walloon DSOs with the small ones 2, Sibelga 3.
_RLPU_CLUSTERS = [0] * 8 + [1] * 9 + [2] * 2 + [1] * 3
# The quarters of both changeover nights, 01:00 to 03:45 local time, as the
# sheet prints them: CET serial, month, day, hour, minute, then the Fluvius,
# Walloon and Sibelga figures. The spring night has no 02:00, the autumn one
# has it twice.
_RLPU_QUARTERS = [
    (46474.041666666664, 3, 28, 1, 0, 2.84138e-05, 2.80073e-05, 2.39758e-05),
    (46474.05208333333, 3, 28, 1, 15, 2.73461e-05, 2.7195e-05, 2.32336e-05),
    (46474.0625, 3, 28, 1, 30, 2.65298e-05, 2.642e-05, 2.25645e-05),
    (46474.072916666664, 3, 28, 1, 45, 2.57232e-05, 2.57386e-05, 2.19599e-05),
    (46474.083333333336, 3, 28, 3, 0, 2.33291e-05, 2.34544e-05, 1.98617e-05),
    (46474.09375, 3, 28, 3, 15, 2.30452e-05, 2.31374e-05, 1.95985e-05),
    (46474.10416666667, 3, 28, 3, 30, 2.28241e-05, 2.28682e-05, 1.94069e-05),
    (46474.114583333336, 3, 28, 3, 45, 2.26952e-05, 2.26647e-05, 1.92913e-05),
    (46691.0, 10, 31, 1, 0, 2.73097e-05, 2.62563e-05, 2.30627e-05),
    (46691.010416666664, 10, 31, 1, 15, 2.62844e-05, 2.5471e-05, 2.23365e-05),
    (46691.020833333336, 10, 31, 1, 30, 2.54733e-05, 2.47367e-05, 2.16943e-05),
    (46691.03125, 10, 31, 1, 45, 2.46718e-05, 2.40962e-05, 2.11103e-05),
    (46691.041666666664, 10, 31, 2, 0, 2.41309e-05, 2.37033e-05, 2.06022e-05),
    (46691.05208333333, 10, 31, 2, 15, 2.3577e-05, 2.31826e-05, 2.01356e-05),
    (46691.0625, 10, 31, 2, 30, 2.31492e-05, 2.27281e-05, 1.9723e-05),
    (46691.072916666664, 10, 31, 2, 45, 2.27329e-05, 2.23266e-05, 1.93748e-05),
    (46691.083333333336, 10, 31, 2, 0, 2.41599e-05, 2.37033e-05, 2.06022e-05),
    (46691.09375, 10, 31, 2, 15, 2.36053e-05, 2.31826e-05, 2.01356e-05),
    (46691.10416666667, 10, 31, 2, 30, 2.31757e-05, 2.27281e-05, 1.9723e-05),
    (46691.114583333336, 10, 31, 2, 45, 2.27582e-05, 2.23266e-05, 1.93748e-05),
    (46691.125, 10, 31, 3, 0, 2.25842e-05, 2.2123e-05, 1.91742e-05),
    (46691.135416666664, 10, 31, 3, 15, 2.22955e-05, 2.18334e-05, 1.89118e-05),
    (46691.145833333336, 10, 31, 3, 30, 2.20588e-05, 2.15792e-05, 1.86939e-05),
    (46691.15625, 10, 31, 3, 45, 2.19042e-05, 2.13852e-05, 1.85207e-05),
]


def _rlpu_rows() -> list[list[Any]]:
    """The sheet's rows as the binary reader yields them, each curve scaled
    to sum one over the quarters held, as a year's does over its own."""
    totals = [sum(q[5 + c] for q in _RLPU_QUARTERS) for c in range(3)]
    rows: list[list[Any]] = [
        [None] * 6 + ["RLP", *_RLPU_NAMES],
        [None] * 6 + ["DGO", *_RLPU_DGOS],
        ["CET", "Year", "Month", "Day", "h", "Min", "Date", *_RLPU_EANS],
    ]
    for cet, month, day, hour, minute, *figures in _RLPU_QUARTERS:
        curves = [figure / total for figure, total in zip(figures, totals, strict=True)]
        rows.append(
            [cet, 2027.0, float(month), float(day), float(hour), float(minute)]
            + [float(int(cet))]
            + [curves[c] for c in _RLPU_CLUSTERS]
        )
    return rows


def _letters(index: int) -> str:
    """0 -> 'A', 28 -> 'AC'."""
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


def _rlpu_workbook(rows: list[list[Any]]) -> bytes:
    """``rows`` written as Synergrid's Curves RLPU.xlsx is: one sheet,
    RLP96UbyDGO, the text in shared strings, a blank left out, the cells
    styled and every row spanning A to AC."""
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    strings: dict[str, int] = {}
    body = []
    for number, row in enumerate(rows, 1):
        cells = []
        for index, value in enumerate(row):
            ref = f"{_letters(index)}{number}"
            if value is None:
                continue
            if isinstance(value, str):
                at = strings.setdefault(value, len(strings))
                cells.append(f'<c r="{ref}" s="1" t="s"><v>{at}</v></c>')
            else:
                text = str(int(value)) if value.is_integer() else repr(value)
                cells.append(f'<c r="{ref}" s="1"><v>{text}</v></c>')
        body.append(f'<row r="{number}" spans="1:29">{"".join(cells)}</row>')
    sheet = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<worksheet {main}'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<dimension ref="A1:AC{len(rows)}"/><sheetViews><sheetView tabSelected="1"'
        ' workbookViewId="0"/></sheetViews><sheetFormatPr defaultRowHeight="12.95"/>'
        '<cols><col min="1" max="1" width="16.7109375" customWidth="1"/></cols>'
        f"<sheetData>{''.join(body)}</sheetData>"
        '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3"'
        ' footer="0.3"/></worksheet>'
    )
    table = "".join(
        f"<si><t>{escape(text)}</t></si>"
        for text in sorted(strings, key=strings.__getitem__)
    )
    parts = {
        "xl/workbook.xml": (
            f'<workbook {main} xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships"><sheets><sheet name="RLP96UbyDGO"'
            ' sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.openxml'
            'formats.org/officeDocument/2006/relationships/worksheet" Target='
            '"worksheets/sheet1.xml"/><Relationship Id="rId5" Type="http://schemas.'
            'openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
            'Target="sharedStrings.xml"/></Relationships>'
        ),
        "xl/sharedStrings.xml": (
            f'<sst {main} count="{len(strings)}" uniqueCount="{len(strings)}">'
            f"{table}</sst>"
        ),
        "xl/worksheets/sheet1.xml": sheet,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return buf.getvalue()


async def test_a_moved_workbook_is_found_on_the_download_page() -> None:
    """Synergrid has put each year's file under a new folder and name, so the
    address built for a year is a guess. When it is not served, the download
    page's link for that year is read instead."""
    page = (
        '<a href="/images/downloads/SLP-RLP-SPP/2026/RLP0N%202026%20Electricity.xlsb">'
        '<a href="/images/downloads/rlp0n2027-electricity-all-dsos.xlsb">'
        '<a href="https://elsewhere.example/rlp0n2027-electricity-all-dsos.xlsb">'
        '<a href="/images/downloads/SLP-RLP-SPP/2026/RLP0N%202026%20Electricity%20all%20DSOs.xlsb">'
    )
    session = MagicMock()
    session.get = MagicMock(return_value=_Page(200, page))
    asked: list[str] = []

    async def fake_download(_session: Any, url: str, **_kw: Any) -> Path:
        asked.append(url)
        if len(asked) == 1:
            raise aiohttp.ClientResponseError(MagicMock(), (), status=404)
        return Path("x")

    with (
        patch.object(synergrid, "_download", new=fake_download),
        patch.object(
            synergrid_rlp,
            "_parse_rlp_blends",
            new=lambda _p, b: {x: {(1, 1, 0): 1.0} for x in b},
        ),
        patch.object(
            synergrid_rlp.asyncio,
            "to_thread",
            new=AsyncMock(side_effect=lambda f, *a: f(*a)),
        ),
    ):
        out = await synergrid_rlp.fetch_rlp_blends(session, 2027, ("distinct",))
    assert out == {"distinct": {(1, 1, 0): 1.0}}
    assert asked[1] == (
        "https://www.synergrid.be/images/downloads/rlp0n2027-electricity-all-dsos.xlsb"
    )


@pytest.mark.parametrize(
    ("year", "listed"),
    [
        (2027, "SLP-RLP-SPP/2027/RLP/Curves%20RLPU.xlsx"),
        (2026, "SLP-RLP-SPP/2026/RLP0N%202026%20Electricity%20all%20DSOs.xlsb"),
        (2025, "RLP0N%202025%20Electricity%20all%20DSOs.xlsb"),
        (2024, "profielen_website/rlp0n2024_elec_all_DSOs.xlsb"),
        (2023, "rlp0n2023-electricity-all-dsos.xlsb"),
        (2022, "rlp0n2022-electricity-all-dsos.xlsb"),
        (2028, None),
    ],
)
async def test_each_years_all_dso_workbook_is_found_on_the_download_page(
    year: int, listed: str | None
) -> None:
    """On the page as served on 8 December 2026. 2027's link carries the year
    in its folder alone and the tokens in its text alone, "RLP0N 2027
    Electricity all DSOs" over Curves RLPU.xlsx, where every earlier year's
    carries both in its file name."""
    session = _site({synergrid._PAGE_URL: _PAGE.read_bytes()})
    found = await synergrid._listed_url(
        session, year, synergrid_rlp._RLP_TOKENS, synergrid_rlp._RLP_SUFFIXES
    )
    downloads = "https://www.synergrid.be/images/downloads/"
    assert found == (None if listed is None else downloads + listed)


async def test_the_solar_profiles_are_found_on_the_download_page_as_before() -> None:
    """A link's text now counts beside its file name, and the year may sit in
    its folder: the solar profile's links still resolve to the same files,
    the last revision of a year listed twice included."""
    session = _site({synergrid._PAGE_URL: _PAGE.read_bytes()})
    downloads = "https://www.synergrid.be/images/downloads/"
    for year, name in (
        (2027, "SLP-RLP-SPP/2027/SPP_ex-ante_2027.xlsx"),
        (2026, "SLP-RLP-SPP/2026/SPP_ex-ante_and_ex-post_2026.xlsx"),
        (2025, "SLP-RLP-SPP/2025/spp-2025-ex-ante-and-ex-post_v3.0.xlsx"),
        (2023, "spp-2023-ex-ante-and-ex-post-v1.1.xlsx"),
    ):
        found = await synergrid._listed_url(
            session, year, synergrid._SPP_TOKENS, ".xlsx"
        )
        assert found == downloads + name


async def test_the_2027_load_profile_is_read_off_its_xml_workbook() -> None:
    """Synergrid published 2027's all-DSOs profile on 9 November 2026 as
    RLP/Curves RLPU.xlsx in the year's folder. The address built for 2027
    asked for a binary workbook that is not there, the page's link was passed
    over for naming its year in the folder and its tokens in its text, and
    pyxlsb could not have read it, so every 2027 month stood on 2026's
    curve. The coordinator's fetch reads it now."""
    from custom_components.be_electricity_prices import coordinator_profiles

    workbook = _rlpu_workbook(_rlpu_rows())
    session = _site(
        {
            synergrid._PAGE_URL: _PAGE.read_bytes(),
            f"{synergrid._BASE_URL}/2027/RLP/Curves%20RLPU.xlsx": workbook,
        }
    )
    got = await coordinator_profiles.fetch_rlp_blends(session, 2027, RLP_BLENDS)
    assert set(got) == set(RLP_BLENDS)
    for weights in got.values():
        assert sum(weights.values()) == pytest.approx(1.0)


def test_the_2027_xml_workbook_reads_as_the_binary_one_would(tmp_path: Path) -> None:
    """The XML workbook is laid out as the binary ones were, and is streamed
    into the rows pyxlsb yields, so the same grouping and blends come out:
    three distinct curves under 8, 12 and 2 columns, keyed by local clock
    hour across both changeovers, the autumn 02:00 holding both instants."""
    rows = _rlpu_rows()
    path = tmp_path / "Curves RLPU.xlsx"
    path.write_bytes(_rlpu_workbook(rows))
    got = synergrid_rlp._parse_rlp_blends(path, RLP_BLENDS)
    groups = synergrid_rlp._rlp_groups_from_rows(rows)
    assert groups.counts == [8, 12, 2]
    assert got == {b: synergrid_rlp._weights_for_blend(groups, b) for b in RLP_BLENDS}
    hours = {(3, 28, 1), (3, 28, 3), (10, 31, 1), (10, 31, 2), (10, 31, 3)}
    assert all(set(weights) == hours for weights in got.values())
    fluvius = [row[7] for row in rows[3:]]
    walloon = [row[15] for row in rows[3:]]
    assert got["flanders"][(10, 31, 2)] == pytest.approx(sum(fluvius[12:20]))
    assert got["wallonia"][(3, 28, 3)] == pytest.approx(sum(walloon[4:8]))


async def test_a_binary_workbook_listed_for_an_earlier_year_is_read_as_one() -> None:
    """2026 and earlier are binary workbooks, found on the page when the
    newest address is not served. The file is named for its address, which
    is what hands it to pyxlsb rather than to the XML reader."""
    guess = f"{synergrid._BASE_URL}/2026/RLP/Curves%20RLPU.xlsx"
    listed = f"{synergrid._BASE_URL}/2026/RLP0N%202026%20Electricity%20all%20DSOs.xlsb"
    session = _site({synergrid._PAGE_URL: _PAGE.read_bytes(), listed: b"binary"})
    read: list[tuple[str, bytes]] = []

    def fake_xlsb(path: Path) -> Any:
        read.append((path.suffix, path.read_bytes()))
        return synergrid_rlp._rlp_groups_from_rows(iter(_BLEND_ROWS))

    with patch.object(synergrid_rlp, "_xlsb_groups", new=fake_xlsb):
        got = await synergrid_rlp.fetch_rlp_blends(session, 2026, ("distinct",))
    asked = [call.args[0] for call in session.get.call_args_list]
    assert asked == [guess, synergrid._PAGE_URL, listed]
    assert read == [(".xlsb", b"binary")]
    assert got == {"distinct": _rlp_weights_from_rows(_BLEND_ROWS)}


async def test_the_profiles_are_not_in_the_hourly_blob(hass: HomeAssistant) -> None:
    """The per-entry cache is rebuilt on every tick, and the Synergrid curves
    change once a month, so they do not belong in it. At 193 KB a curve
    and three RLP blends, carrying them cost 771 KB a tick, 18 MB a day per
    entry, on hardware that is usually a Raspberry Pi writing to an SD card."""
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._spp_weights = {(9, 15, 10): 1.0}
    coord._spp_weights_year = 2026
    coord._spp_fetched_at = datetime(2026, 9, 1, tzinfo=UTC)
    coord._rlp_blend_weights = {b: {(9, 15, 10): 1.0} for b in RLP_BLENDS}
    coord._rlp_weights = coord._rlp_blend_weights["distinct"]
    coord._rlp_weights_year = 2026
    coord._rlp_fetched_at = datetime(2026, 9, 1, tzinfo=UTC)
    entry.runtime_data = coord
    await coord._save_persistent()

    blob = await coord._store.async_load()
    assert blob is not None
    assert "rlp_weights" not in blob
    assert "spp_weights" not in blob


async def test_the_shared_store_carries_the_profiles_across_a_restart(
    hass: HomeAssistant, freezer: Any
) -> None:
    """One file for the whole installation, written when a profile is fetched
    rather than on every tick. A second entry, and the same entry after a
    restart, must find every blend in it and download nothing."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(distinct=1.0, columns=2.0, flanders=3.0),
    ) as mock:
        await coord._ensure_rlp_weights("flanders")
    assert mock.await_count == 1

    # Drop everything this process holds, as a restart does.
    hass.data.pop(const.DOMAIN, None)
    reloaded = BePricesCoordinator(hass, entry)
    await reloaded.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(),
    ) as mock:
        await reloaded._ensure_rlp_weights("flanders")
    assert mock.await_count == 0, "the shared store should have answered"
    assert reloaded._rlp_weights == {(9, 15, 10): 3.0}
    for blend, value in (("distinct", 1.0), ("columns", 2.0), ("flanders", 3.0)):
        assert reloaded.rlp_weights_for_blend(blend) == {(9, 15, 10): value}


async def test_a_blob_written_before_the_shared_store_is_adopted(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Upgrading from 0.23.2, whose blob already carried every blend, must not
    re-download them. Seeding writes the shared store too, so the curves are
    still there on the restart after, when the blob no longer carries them."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    await coord._store.async_save(
        {
            "entry_supplier": "eneco",
            "entry_contract": "power_flex",
            "entry_region": const.REGION_WALLONIA,
            "rlp_weights": {
                "year": 2026,
                "blend": "columns",
                "fetched_at": "2026-09-01T00:00:00+00:00",
                "blends": {b: {"9,15,10": 2.0} for b in RLP_BLENDS},
            },
        }
    )
    await coord.async_load_persistent()
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(),
    ) as mock:
        await coord._ensure_rlp_weights("columns")
    assert mock.await_count == 0, "the 0.23.2 blob should have been adopted"
    assert coord.rlp_weights_for_blend("columns") == {(9, 15, 10): 2.0}
    blob = await _profile_store(hass).async_load()
    assert blob is not None
    assert {r["blend"] for r in blob["profiles"]} == set(RLP_BLENDS)


async def test_the_older_one_curve_blob_is_adopted_for_the_blend_it_names(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Before 0.23.2 the blob held one curve under "weights" with its blend
    beside it. That one blend is adopted; the others were never on disk, so
    they are still fetched, which is the one file the old code would have paid
    for a blend change anyway."""
    freezer.move_to("2026-09-15 12:00:00+02:00")
    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    await coord._store.async_save(
        {
            "entry_supplier": "eneco",
            "entry_contract": "power_flex",
            "entry_region": const.REGION_WALLONIA,
            "rlp_weights": {
                "year": 2026,
                "blend": "columns",
                "fetched_at": "2026-09-01T00:00:00+00:00",
                "weights": {"9,15,10": 2.0},
            },
        }
    )
    await coord.async_load_persistent()
    from custom_components.be_electricity_prices.coordinator_profiles import (
        _profile_cache,
    )

    assert _profile_cache(hass)[("rlp", 2026, "columns")][0] == {(9, 15, 10): 2.0}
    with patch(
        "custom_components.be_electricity_prices.coordinator_profiles.fetch_rlp_blends",
        new=_fake_blends(),
    ) as mock:
        await coord._ensure_rlp_weights("columns")
    # The adopted curve is kept; only what was missing is asked for.
    assert mock.await_count == 1
    assert mock.await_args is not None
    assert sorted(mock.await_args.args[2]) == ["distinct", "flanders", "wallonia"]
    assert coord.rlp_weights_for_blend("columns") == {(9, 15, 10): 2.0}


async def test_the_compare_page_weights_a_card_on_its_own_blend(
    hass: HomeAssistant,
) -> None:
    """Three suppliers index on three reductions of the same sheet and all
    three sit in one Flanders ranking. Reading the entry's own curve for every
    row priced most of them on an index their card never names: measured on the
    August 2026 Belgian day-ahead curve the reductions stood 2,2 EUR/MWh apart,
    which is enough to reorder neighbouring rows."""
    from custom_components.be_electricity_prices import coordinator_profiles
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    entry = _entry()
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._rlp_blend_weights = {
        "distinct": {(9, 15, 10): 1.0},
        "columns": {(9, 15, 10): 2.0},
        "flanders": {(9, 15, 10): 3.0},
    }
    coord._rlp_blend = "distinct"
    coord._rlp_weights = coord._rlp_blend_weights["distinct"]
    entry.runtime_data = coord

    def _card(blend: RlpBlend) -> Any:
        return SimpleNamespace(
            energy=SpotMonthlyRates(
                factor=1.0, base=0.0, rlp_indexed=True, rlp_blend=blend
            )
        )

    # The household is on the distinct curve; each quoted card still gets its
    # own, and a card that names no RLP index gets nothing.
    cards: tuple[tuple[RlpBlend, float], ...] = (
        ("distinct", 1.0),
        ("columns", 2.0),
        ("flanders", 3.0),
    )
    with patch.object(coordinator_profiles, "month_row", AsyncMock()) as read:

        async def quoted(card: Any) -> Any:
            return await coordinator_profiles.month_index_weights(
                hass,
                None,  # type: ignore[arg-type]
                SimpleNamespace(id="mega"),  # type: ignore[arg-type]
                "mega_smart_flex",
                entry,
                card,
                date(2026, 8, 5),
                date(2026, 9, 20),
                coord.quoted_rlp_weights,
            )

        for blend, value in cards:
            assert await quoted(_card(blend)) == {(9, 15, 10): value}
        # Only a card naming none has its months read for one that does.
        assert read.await_count == 0
        plain = SimpleNamespace(energy=SpotMonthlyRates(factor=1.0, base=0.0))
        assert await quoted(plain) is None
    assert [call.args[5] for call in read.await_args_list] == [
        date(2026, 8, 1),
        date(2026, 9, 1),
    ]


async def test_the_tick_prices_energy_on_the_rlp_mean_and_injection_on_the_plain_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Eneco names two indices on one card: Belpex-RLP-M for the energy and
    Belpex-injectie, the plain mean, for the feed-in credit. One tick has to
    hold both."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        VariableRates,
    )
    from tests import make_snapshot

    freezer.move_to("2026-09-10 12:30:00+02:00")
    entry = _entry(solar_regime="injection")
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._snapshot = make_snapshot(
        supplier="eneco",
        contract="power_flex",
        energy=VariableRates(
            current=0.1761,
            formula_factor=1.0,
            formula_base=0.0,
            month_indexed=True,
            rlp_indexed=True,
        ),
        injection=InjectionRates(
            current=0.0786, factor=1.0, base=0.0, month_indexed=True
        ),
    )
    tz = dt_util.DEFAULT_TIME_ZONE
    spots = {
        datetime(2026, 9, 10, 12, tzinfo=tz).astimezone(UTC): 0.05,
        datetime(2026, 9, 10, 20, tzinfo=tz).astimezone(UTC): 0.15,
    }
    coord._maybe_refresh_snapshot = AsyncMock()  # type: ignore[method-assign]
    coord._track_monthly_peak = AsyncMock()  # type: ignore[method-assign]
    coord._historical_spots = dict(spots)
    coord._spot_cache = {}
    coord._spp_weights = {}
    coord._rlp_weights = {(9, 10, 12): 1.0, (9, 10, 20): 3.0}
    coord._rlp_weights_year = 2026
    coord._rlp_fetched_at = dt_util.utcnow()
    coord._fetch_spot_prices = AsyncMock(return_value=dict(spots))  # type: ignore[method-assign]
    coord._ensure_historical_spots = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_spp_weights = AsyncMock()  # type: ignore[method-assign]
    coord._ensure_rlp_weights = AsyncMock()  # type: ignore[method-assign]

    data = await coord._async_update_data()

    # Energy leg: factor 1, base 0 on the RLP-weighted mean (0.05 + 3 x 0.15) / 4.
    energies = [bd.energy for bd in data.hourly.values()]
    assert energies and all(e == pytest.approx(0.125) for e in energies)
    # Feed-in credit: the same coefficients on the PLAIN mean.
    assert data.injection_price_eur_per_kwh == pytest.approx(0.10)


# ---- yearly net metering allocated by the profile ------------------------------


def test_net_allocation_prices_each_register_on_its_weighted_rate() -> None:
    """Two registers, three slices. Allocated: each register's net at the
    weight-averaged rate of its slices, clamped per register. As metered: the
    slices' own products, which is the pre-profile behaviour."""
    from custom_components.be_electricity_prices.spot_stats import _NetAllocation

    netting = _NetAllocation()
    netting.add("peak", -10.0, 0.30, 1.0)  # a summer surplus at a dear rate
    netting.add("peak", 16.0, 0.10, 3.0)  # a winter draw at a cheap one
    netting.add("offpeak", -2.0, 0.20, 1.0)
    # peak: net 6 kWh at (0.30 x 1 + 0.10 x 3) / 4 = 0.15 -> 0.90; offpeak: net
    # -2 -> clamped to 0 on its own, never offsetting the peak register.
    assert netting.billed(allocated=True) == pytest.approx(0.90)
    assert netting.raw(allocated=True) == pytest.approx(0.90 - 2.0 * 0.20)
    # As metered: -3.0 + 1.6 = -1.4 on peak -> 0; offpeak -0.4 -> 0.
    assert netting.billed(allocated=False) == pytest.approx(0.0)
    assert netting.raw(allocated=False) == pytest.approx(-1.4 - 0.4)
    # A register with no weights falls back to its metered products.
    netting.add("night", 5.0, 0.20, None)
    assert netting.billed(allocated=True) == pytest.approx(0.90 + 1.0)


def test_register_for_follows_the_meter_and_the_dso_mode() -> None:
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.spot_stats import _register_for

    tz = dt_util.DEFAULT_TIME_ZONE
    wednesday_noon = datetime(2026, 9, 9, 12, tzinfo=tz)
    wednesday_evening = datetime(2026, 9, 9, 19, tzinfo=tz)
    assert _register_for(wednesday_noon, "mono", "bi_horaire", "wallonia") == "single"
    # Wallonia 2026: 11:00-17:00 is off-peak on the bi-hourly schedule.
    assert _register_for(wednesday_noon, "bi", "bi_horaire", "wallonia") == "offpeak"
    assert (
        _register_for(wednesday_evening, "dynamic", "bi_horaire", "wallonia") == "peak"
    )
    assert _register_for(wednesday_evening, "dynamic", "impact", "wallonia") == "pic"
    assert (
        _register_for(wednesday_noon, "exclusive_night", "bi_horaire", "wallonia")
        == "night"
    )


def test_a_2025_hour_of_an_impact_entry_nets_on_the_bi_hourly_registers() -> None:
    """The Impact configuration took effect on 1 January 2026. An hour of 2025
    lands in the register the bi-hourly configuration had, whatever the entry
    is on now: one for a mono meter, day or night on the classic schedule for
    a meter with two."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.spot_stats import _register_for

    tz = dt_util.DEFAULT_TIME_ZONE
    wednesday_noon = datetime(2025, 9, 10, 12, tzinfo=tz)
    saturday_evening = datetime(2025, 9, 13, 19, tzinfo=tz)
    assert _register_for(wednesday_noon, "mono", "impact", "wallonia") == "single"
    # Wallonia 2025: the classic schedule, a weekday noon is the day register.
    assert _register_for(wednesday_noon, "bi", "impact", "wallonia") == "peak"
    assert _register_for(saturday_evening, "dynamic", "impact", "wallonia") == (
        "offpeak"
    )
    assert _register_for(
        datetime(2026, 1, 1, 0, tzinfo=tz), "mono", "impact", "wallonia"
    ) == ("medium")


def test_day_register_weights_sum_the_days_hours_per_register() -> None:
    from custom_components.be_electricity_prices.spot_stats import (
        _day_register_weights,
    )

    day = date(2026, 9, 9)
    weights = {(9, 9, h): 1.0 for h in range(24)}
    assert _day_register_weights(weights, day, False, "wallonia") == {"single": 24.0}
    split = _day_register_weights(weights, day, True, "wallonia")
    # Wallonia: off-peak 22:00-07:00 (9 h) and 11:00-17:00 (6 h).
    assert split == {"peak": 9.0, "offpeak": 15.0}
    assert _day_register_weights(None, day, True, "wallonia") == {}
    # The walk is by wall clock, which is how the workbook is keyed: the
    # spring changeover day has no 02:00 row and yields 23 hours, the autumn
    # one carries both 02:00 instants under one key and its mass is whole.
    spring = date(2026, 3, 29)
    spring_weights = {(3, 29, h): 1.0 for h in range(24) if h != 2}
    assert sum(
        _day_register_weights(spring_weights, spring, False, "wallonia").values()
    ) == pytest.approx(23.0)
    autumn = date(2026, 10, 25)
    autumn_weights = {(10, 25, h): (2.0 if h == 2 else 1.0) for h in range(24)}
    assert sum(
        _day_register_weights(autumn_weights, autumn, False, "wallonia").values()
    ) == pytest.approx(25.0)


def test_rlp_weights_wallonia_blend_is_the_ores_curve_alone() -> None:
    """Bolt's printed quarterly index is the Walloon DSOs' curve, identified
    by its ORES columns, whatever the customer's region."""
    weights = _rlp_weights_from_rows(_BLEND_ROWS, "wallonia")
    assert weights[(7, 1, 0)] == pytest.approx(0.8)
    assert weights[(7, 1, 1)] == pytest.approx(0.2)
    no_ores = _sheet([_FLUVIUS, _SIBELGA], 2, ["Fluvius Antwerpen", "SIBELGA"])
    with pytest.raises(ValueError, match="no ORES curve"):
        _rlp_weights_from_rows(no_ores, "wallonia")


def test_a_quarter_indexed_leg_takes_its_quarter_to_date() -> None:
    """Bolt settles on the delivery quarter's RLP-weighted index. Every hour
    of the quarter to date counts, the months already closed and the one
    running alike; a closed month too thinly cached to average sends the
    leg back to its own month's mean rather than a skewed quarter."""
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.spot_stats import _energy_month_spot

    def hours(month: int, days: int, price: float) -> dict[datetime, float]:
        return {
            datetime(2026, month, day, hour, tzinfo=UTC): price
            for day in range(1, days + 1)
            for hour in range(8, 12)
        }

    spots = {**hours(7, 10, 0.10), **hours(8, 10, 0.20), **hours(9, 5, 0.30)}
    bucket = _bucket_by_local_month(spots)
    leg = SpotMonthlyRates(factor=1.0, base=0.0, quarter_indexed=True)
    month_leg = SpotMonthlyRates(factor=1.0, base=0.0)
    today = date(2026, 9, 5)
    cache: dict[tuple[int, int], float | None] = {}
    quarter = (40 * 0.10 + 40 * 0.20 + 20 * 0.30) / 100
    for month in (7, 8, 9):
        assert _energy_month_spot(leg, bucket, 2026, month, today, None, cache) == (
            pytest.approx(quarter)
        )
    assert cache == {(2026, -3): pytest.approx(quarter)}
    assert _energy_month_spot(month_leg, bucket, 2026, 8, today, None, {}) == (
        pytest.approx(0.20)
    )
    # Weighted by the profile when the leg names one: July's hours weigh
    # three times August's and September's.
    weights = {
        (m, d, h): (3.0 if m == 7 else 1.0)
        for m in (7, 8, 9)
        for d in range(1, 11)
        for h in range(10, 14)
    }
    rlp_leg = SpotMonthlyRates(
        factor=1.0, base=0.0, quarter_indexed=True, rlp_indexed=True
    )
    assert _energy_month_spot(rlp_leg, bucket, 2026, 9, today, weights, {}) == (
        pytest.approx((120 * 0.10 + 40 * 0.20 + 20 * 0.30) / 180)
    )
    # A closed month with too few hours: the month's own mean instead.
    thin = _bucket_by_local_month({**hours(7, 2, 0.10), **hours(8, 10, 0.20)})
    assert _energy_month_spot(leg, thin, 2026, 8, date(2026, 8, 20), None, {}) == (
        pytest.approx(0.20)
    )
