"""The social tariff (``providers/social.py``): the CREG's quarterly card, the
protected customer's excise and the feed-in two suppliers publish."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import excise_law, snapshot_months
from custom_components.be_electricity_prices.const import (
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    WALLONIA_DSO_KEYS,
)
from custom_components.be_electricity_prices.injection import (
    _bake_monthly_injection,
    _historical_injection_rate,
    _injection_price_for_slot,
    _tou_injection_rate,
)
from custom_components.be_electricity_prices.pricing import MeterType, compute_breakdown
from custom_components.be_electricity_prices.providers import social
from custom_components.be_electricity_prices.providers._rates import (
    InjectionRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._resolve import (
    omits_brussels_power_term,
    resolve_federal_excise,
    resolve_vreg_network_ceiling,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from tests import FLUVIUS_CEILINGS, fixture_text

BRUSSELS = ZoneInfo("Europe/Brussels")
OCT = date(2026, 10, 1)


def _card(name: str) -> social.CregCard:
    return social.parse_creg(fixture_text(name))


def test_the_q4_2026_card_reads_as_the_creg_prints_it() -> None:
    card = _card("creg_social_2026_q4.pdf")
    assert card.quarter == OCT
    assert card.vat == pytest.approx(0.06)
    assert (card.mono.total, card.mono.network) == pytest.approx((26.851, 11.727))
    assert (card.day.total, card.night.total) == pytest.approx((26.851, 25.660))
    assert (card.excl_night.total, card.excl_night.network) == pytest.approx(
        (22.214, 8.594)
    )


def test_a_card_printing_distribution_and_transport_apart_is_read_whole() -> None:
    """Until 2025 the network is two rows, distribution and transport, and
    both are the network: 6,656 + 1,000 on the single register in Q4 2022."""
    card = _card("creg_social_2022_q4.pdf")
    assert card.quarter == date(2022, 10, 1)
    assert card.mono.total == pytest.approx(26.510)
    assert card.mono.network == pytest.approx(7.656)
    assert card.night.network == pytest.approx(6.029)


def test_a_card_whose_rows_do_not_add_up_is_refused() -> None:
    text = fixture_text("creg_social_2026_q4.pdf")
    broken = text.replace(
        "Total (€cent/kWh) 25,331 26,851", "Total (€cent/kWh) 25,331 27,851", 1
    )
    assert broken != text
    with pytest.raises(ExtractorError, match="add up"):
        social.parse_creg(broken)


def test_the_protected_excise_follows_the_law_month_by_month() -> None:
    """Exempt until the law of 19 March 2023, at 0 through its transition to
    30 June 2023, 23,62 EUR/MWh from July, and the 1 EUR/MWh the law of 30
    May 2026 set from August 2026, which is read from Justel."""
    assert excise_law.protected_excise(date(2022, 12, 1)) == 0.0
    assert excise_law.protected_excise(date(2023, 6, 1)) == 0.0
    assert excise_law.protected_excise(date(2023, 7, 1)) == pytest.approx(0.02362)
    assert excise_law.protected_excise(date(2026, 7, 1)) == pytest.approx(0.02362)
    assert excise_law.protected_excise(date(2026, 8, 1)) == pytest.approx(0.001)
    excise_law._HELD.clear()
    # Unread, a month the law's text in force covers is not known, and is
    # never billed at the old rate.
    assert excise_law.protected_excise(date(2026, 8, 1)) is None
    assert excise_law.protected_excise(date(2026, 7, 1)) == pytest.approx(0.02362)


def _wallonia(month: date = OCT) -> SupplierSnapshot:
    return social.build_snapshot(
        social.CONTRACT_OTHER,
        REGION_WALLONIA,
        _card("creg_social_2026_q4.pdf"),
        month,
        injection=None,
        connection_fee=0.00075,
        source_url="t://",
    )


def test_a_walloon_household_pays_the_creg_price_the_excise_and_the_fee() -> None:
    """26,851 c/kWh for the energy and the network, 0,106 of excise and the
    0,075 connection fee: 27,032 c/kWh, and nothing a year."""
    snap = _wallonia()
    assert set(snap.dsos) == WALLONIA_DSO_KEYS
    assert snap.energy.yearly_fixed_fee == 0.0
    overlay = snap.dsos["ores"]
    assert overlay.data_management_per_year == 0.0
    assert overlay.capacity_eur_per_kw_year is None
    assert overlay.prosumer_eur_per_kva_year == 0.0
    when = datetime(2026, 10, 14, 12, tzinfo=BRUSSELS)
    price = compute_breakdown(snap, "ores", REGION_WALLONIA, when)
    assert price.energy + price.network == pytest.approx(0.26851)
    assert price.all_in == pytest.approx(0.26851 + 0.00106 + 0.00075)
    night = compute_breakdown(
        snap, "ores", REGION_WALLONIA, when, meter="exclusive_night"
    )
    assert night.energy + night.network == pytest.approx(0.22214)


def test_impact_bills_the_day_and_night_prices_by_band() -> None:
    """Engie's social card maps its day rate onto PIC-MEDIUM and its night
    rate onto ECO; the network part is the same in every band."""
    snap = _wallonia()
    eco = datetime(2026, 10, 14, 12, tzinfo=BRUSSELS)
    pic = datetime(2026, 10, 14, 18, tzinfo=BRUSSELS)
    for when, total in ((eco, 0.25660), (pic, 0.26851)):
        price = compute_breakdown(
            snap, "ores", REGION_WALLONIA, when, meter="bi", dso_tariff_mode="impact"
        )
        assert price.energy + price.network == pytest.approx(total)


async def _engie_month(creg: str, engie: str, first: date) -> SupplierSnapshot | None:
    """Engie's Walloon social snapshot for ``first``, the CREG card and
    Engie's served from the fixtures."""
    creg_text, engie_text = fixture_text(creg), fixture_text(engie)

    async def pdf(_session: object, url: str, **_kw: object) -> str:
        return creg_text if "creg.be" in url else engie_text

    with (
        patch.object(social, "fetch_pdf_text", side_effect=pdf),
        patch.object(
            social.dt_util, "now", return_value=datetime(2026, 10, 9, tzinfo=BRUSSELS)
        ),
    ):
        return await social.fetch_for_month(
            AsyncMock(), social.CONTRACT_ENGIE, REGION_WALLONIA, first
        )


async def test_engie_s_walloon_card_bands_both_prices_whatever_the_meter() -> None:
    """Since April 2026 Engie's Walloon social card heads its day and night
    prices "Bihoraire / IMPACT (19) Heures pleines / PIC-MEDIUM | Heures
    creuses / ECO", as Engie's own cards do: a protected household on Tarif
    Impact pays the night price in ECO and the day price in PIC and MEDIUM
    whatever meter it answered, where the mono answer was billed the single
    price in every band. The September 2023 card prints no such head."""
    october = await _engie_month(
        "creg_social_2026_q4.pdf", "engie_social_w_2026-10.pdf", OCT
    )
    assert october is not None
    assert isinstance(october.energy, VariableRates)
    assert october.energy.day_night_under_impact
    eco = datetime(2026, 10, 14, 12, tzinfo=BRUSSELS)
    pic = datetime(2026, 10, 14, 18, tzinfo=BRUSSELS)
    for when, total in ((eco, 0.25660), (pic, 0.26851)):
        price = compute_breakdown(
            october,
            "ores",
            REGION_WALLONIA,
            when,
            meter="mono",
            dso_tariff_mode="impact",
        )
        assert price.energy + price.network == pytest.approx(total), when
    older = await _engie_month(
        "creg_social_2023_q3.pdf", "engie_social_w_2023-09.pdf", date(2023, 9, 1)
    )
    assert older is not None
    assert isinstance(older.energy, VariableRates)
    assert not older.energy.day_night_under_impact
    assert older.injection is not None
    assert not older.injection.day_night_under_impact


async def test_engie_s_walloon_feed_in_pair_is_credited_by_band_on_impact() -> None:
    """The card's feed-in row sits under the same head as its prices,
    "Injection 9,935 11,687 4,836" in October 2026, so an Impact connection
    is credited the night figure in ECO and the day one in PIC and MEDIUM
    whatever its meter, a night circuit excepted. A mono meter was credited
    the Normal figure every hour: 298,05 EUR where the head gives 200,57, on
    3000 kWh of solar export over 2026. An entry on the bi-hourly tariff
    keeps its registers, and the two band sensors, which price a register,
    carry the credit of the slot instead of a constant on Impact."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.injection import (
        _static_injection_bands,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests.harness import MockConfigEntry

    raw = await _engie_month(
        "creg_social_2026_q4.pdf", "engie_social_w_2026-10.pdf", OCT
    )
    assert raw is not None and raw.injection is not None
    assert raw.injection.day_night_under_impact

    def entry(mode: str, meter: str) -> MockConfigEntry:
        return MockConfigEntry(
            domain=DOMAIN,
            data={
                "supplier": "social",
                "contract": social.CONTRACT_ENGIE,
                "region": REGION_WALLONIA,
                "dso": "ores",
                "meter": meter,
                "dso_tariff_mode": mode,
                "solar_regime": "injection",
            },
        )

    impact = _resolve_snapshot(entry("impact", "mono"), raw, delivery_month=OCT)
    plain = _resolve_snapshot(entry("bi_horaire", "bi"), raw, delivery_month=OCT)
    assert impact.injection is not None and plain.injection is not None
    assert impact.injection.day_night_under_impact
    assert not plain.injection.day_night_under_impact
    eco = datetime(2026, 10, 14, 13, tzinfo=BRUSSELS)
    # 23:00 is MEDIUM on Impact and a night hour on the day/night schedule.
    medium = datetime(2026, 10, 14, 23, tzinfo=BRUSSELS)
    meters: tuple[MeterType, ...] = ("mono", "bi")
    for meter in meters:
        for when, rate, month_rate in (
            (eco, 0.04836, 0.03722),
            (medium, 0.11687, 0.08978),
        ):
            live = _injection_price_for_slot(
                impact.injection,
                impact.energy,
                None,
                when,
                meter=meter,
                region=REGION_WALLONIA,
            )
            assert live == pytest.approx(rate), (meter, when)
            # On the month walks, the register's formula at the month's mean.
            walked = _historical_injection_rate(
                impact.injection,
                0.120,
                energy=impact.energy,
                when=when,
                meter=meter,
                region=REGION_WALLONIA,
            )
            assert walked == pytest.approx(month_rate), (meter, when)
    night_circuit = _injection_price_for_slot(
        impact.injection,
        impact.energy,
        None,
        eco,
        meter="exclusive_night",
        region=REGION_WALLONIA,
    )
    assert night_circuit == pytest.approx(0.09935)
    registers: tuple[tuple[MeterType, float], ...] = (
        ("mono", 0.09935),
        ("bi", 0.04836),
    )
    for meter, rate in registers:
        assert _injection_price_for_slot(
            plain.injection,
            plain.energy,
            None,
            medium,
            meter=meter,
            region=REGION_WALLONIA,
        ) == pytest.approx(rate)
    assert _static_injection_bands(impact.injection) == (None, None)
    assert _static_injection_bands(plain.injection) == pytest.approx((0.11687, 0.04836))
    # The compare estimate averages the pair over the bands by the household's
    # export shape: all of it midday, so all of it ECO.
    midday = dict.fromkeys(range(11, 17), 1.0)
    credit = _compare_injection_credit(
        impact, entry("impact", "mono"), {}, None, inj_hour_weights=midday
    )
    assert credit == pytest.approx(0.04836)


def test_a_card_built_before_the_law_is_read_carries_the_gap(
    excise_law_table: dict[str, tuple[tuple[date, float], ...]],
) -> None:
    """The project's archive builds its rows where Justel cannot be read, so a
    card for a month the law decides carries no excise and says so; the
    resolver fills it once the law is held."""
    excise_law._HELD.clear()
    snap = _wallonia()
    assert snap.taxes.protected_excise_unread
    assert snap.taxes.federal_excise == 0.0
    assert resolve_federal_excise(snap, OCT, professional=False) is snap
    excise_law._HELD.update(excise_law_table)
    resolved = resolve_federal_excise(snap, OCT, professional=False)
    assert not resolved.taxes.protected_excise_unread
    assert resolved.taxes.federal_excise == pytest.approx(0.001 * 1.06)


async def test_nothing_is_published_until_the_law_is_read(
    hass: HomeAssistant,
    excise_law_table: dict[str, tuple[tuple[date, float], ...]],
) -> None:
    """Without the law a social entry would leave the excise out or bill the
    household rate, and neither is the bill: the tick refuses, and a Repairs
    card says why until the law is read."""
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests.harness import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "social",
            "contract": social.CONTRACT_OTHER,
            "region": REGION_WALLONIA,
            "dso": "ores",
            "meter": "mono",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    excise_law._HELD.clear()
    card = _wallonia()
    coord._set_snapshot(card)
    coord._snapshot_fetched_at = dt_util.utcnow()
    issue_id = f"excise_law_unread_{entry.entry_id}"
    with (
        patch.object(coord, "_maybe_refresh_snapshot", AsyncMock()),
        pytest.raises(UpdateFailed, match="excise"),
    ):
        await coord._update_body()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    excise_law._HELD.update(excise_law_table)
    coord._reresolve_snapshot()
    assert coord._snapshot is not None
    assert not coord._snapshot.taxes.protected_excise_unread


def test_the_protected_excise_is_billed_whatever_the_card_month() -> None:
    """The quarter's card is resolved per delivery month: July 2026 owes the
    23,62 EUR/MWh and August the 1 EUR/MWh, on the same Q3 card."""
    card = _card("creg_social_2026_q3.pdf")
    snap = social.build_snapshot(
        social.CONTRACT_OTHER,
        REGION_FLANDERS,
        card,
        date(2026, 9, 1),
        injection=None,
        connection_fee=None,
        source_url="t://",
    )
    july = resolve_federal_excise(snap, date(2026, 7, 1), professional=False)
    assert july.taxes.federal_excise == pytest.approx(0.02362 * 1.06)
    august = resolve_federal_excise(snap, date(2026, 8, 1), professional=False)
    assert august.taxes.federal_excise == pytest.approx(0.001 * 1.06)


def test_the_network_rules_of_the_operators_do_not_reach_it() -> None:
    """The CREG's network component replaces the operator's tariffs: no VREG
    ceiling in Flanders, and no Sibelga power term in Brussels, where the
    social cards print none."""
    card = _card("creg_social_2026_q4.pdf")
    flanders = social.build_snapshot(
        social.CONTRACT_OTHER,
        REGION_FLANDERS,
        card,
        OCT,
        injection=None,
        connection_fee=None,
        source_url="t://",
    )
    ceiling = FLUVIUS_CEILINGS[2026]
    assert resolve_vreg_network_ceiling(flanders, OCT, ceiling) is flanders
    brussels = social.build_snapshot(
        social.CONTRACT_OTHER,
        REGION_BRUSSELS,
        card,
        OCT,
        injection=None,
        connection_fee=None,
        source_url="t://",
    )
    assert not omits_brussels_power_term(brussels, terms=(47.24, 94.48), month=OCT)
    assert brussels.taxes.region_connection_fee == 0.0
    assert not brussels.taxes.region_connection_fee_unavailable


def test_engie_prints_its_feed_in_and_the_formulas_behind_it() -> None:
    card = _card("creg_social_2026_q4.pdf")
    injection, fee = social.parse_engie(
        fixture_text("engie_social_w_2026-10.pdf"), card
    )
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.09935, 0.11687, 0.04836)
    )
    assert injection.bi_hourly and injection.month_indexed
    assert (injection.factor, injection.base) == pytest.approx((0.632, 0.0005))
    assert fee == pytest.approx(0.00075)


def test_engie_s_day_and_night_feed_in_follow_the_month_too() -> None:
    """The card gives one month formula per register, so a two-register meter
    is credited on the delivery month's EPEXDAM like a single one, on the live
    bake and on the historical walk, instead of at the printed rates (last
    month's index). At a 120 EUR/MWh month: day 0,05 + 0,0744 x 120 = 8,978,
    night 0,05 + 0,0306 x 120 = 3,722 c/kWh."""
    card = _card("creg_social_2026_q4.pdf")
    injection, fee = social.parse_engie(
        fixture_text("engie_social_w_2026-10.pdf"), card
    )
    snap = social.build_snapshot(
        social.CONTRACT_ENGIE,
        REGION_WALLONIA,
        card,
        OCT,
        injection=injection,
        connection_fee=fee,
        source_url="t://",
    )
    mean = 0.120
    baked = _bake_monthly_injection(snap, mean)
    assert baked.injection is not None
    day = datetime(2026, 10, 14, 19, tzinfo=BRUSSELS)
    night = datetime(2026, 10, 14, 23, tzinfo=BRUSSELS)
    for when, expected in ((day, 0.08978), (night, 0.03722)):
        live = _injection_price_for_slot(
            baked.injection,
            baked.energy,
            None,
            when,
            meter="bi",
            region=REGION_WALLONIA,
        )
        walked = _historical_injection_rate(
            injection,
            mean,
            energy=snap.energy,
            when=when,
            meter="bi",
            region=REGION_WALLONIA,
        )
        assert live == pytest.approx(expected)
        assert walked == pytest.approx(expected)
    # A single register keeps its own formula.
    assert baked.injection.current == pytest.approx(0.0005 + 0.632 * mean)


async def test_the_day_and_night_feed_in_sensors_show_what_is_credited(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The two band sensors are the rates the Energy dashboard prices each
    return register at, so they read the leg the tick credits, baked on the
    month, not the printed pair (last month's index)."""
    from custom_components.be_electricity_prices.cohort import _CohortLegs
    from custom_components.be_electricity_prices.const import DOMAIN
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from tests.harness import MockConfigEntry

    freezer.move_to("2026-10-14 12:00:00+02:00")
    card = _card("creg_social_2026_q4.pdf")
    injection, fee = social.parse_engie(
        fixture_text("engie_social_w_2026-10.pdf"), card
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "social",
            "contract": social.CONTRACT_ENGIE,
            "region": REGION_WALLONIA,
            "dso": "ores",
            "meter": "bi",
        },
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    coord._set_snapshot(
        social.build_snapshot(
            social.CONTRACT_ENGIE,
            REGION_WALLONIA,
            card,
            OCT,
            injection=injection,
            connection_fee=fee,
            source_url="t://",
        )
    )
    coord._snapshot_fetched_at = dt_util.utcnow()
    with (
        patch.object(coord, "_maybe_refresh_snapshot", AsyncMock()),
        patch.object(coord, "_track_monthly_peak", AsyncMock()),
        patch.object(coord, "_tick_spot_prices", AsyncMock(return_value={})),
        patch.object(
            coord, "_tick_profiles", AsyncMock(return_value=(False, False, False))
        ),
        patch.object(coord, "_tick_month_means", Mock(return_value=(0.120, 0.120))),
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
    assert data.static_injection_peak == pytest.approx(0.08978)
    assert data.static_injection_offpeak == pytest.approx(0.03722)


async def test_a_start_date_puts_no_signing_cohort_on_the_social_tariff() -> None:
    """The social tariff is the same card for every protected customer each
    month, so a contract start date freezes nothing: Engie's feed-in pairs on
    a June signer's October bill are October's, not cleared or replaced by the
    signing card's."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import cohort

    card = _card("creg_social_2026_q4.pdf")
    injection, fee = social.parse_engie(
        fixture_text("engie_social_w_2026-10.pdf"), card
    )
    october = social.build_snapshot(
        social.CONTRACT_ENGIE,
        REGION_WALLONIA,
        card,
        OCT,
        injection=injection,
        connection_fee=fee,
        source_url="t://",
    )
    july = social.build_snapshot(
        social.CONTRACT_ENGIE,
        REGION_WALLONIA,
        _card("creg_social_2026_q3.pdf"),
        date(2026, 7, 1),
        injection=injection,
        connection_fee=fee,
        source_url="t://",
    )
    entry = SimpleNamespace(
        entry_id="x",
        data={
            "supplier": "social",
            "contract": social.CONTRACT_ENGIE,
            "region": REGION_WALLONIA,
            "contract_start_date": "2026-07-15",
            "meter": "bi",
        },
    )
    with (
        patch.object(cohort, "month_card", AsyncMock(return_value=july)),
        patch.object(cohort, "_month_card_retrievable", lambda *_: True),
    ):
        legs = await cohort._cohort_legs(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            social.EXTRACTOR,
            social.CONTRACT_ENGIE,
            REGION_WALLONIA,
            entry,  # type: ignore[arg-type]
            october,
        )
    assert legs.splice(october) == october


def test_a_register_pair_without_formulas_is_still_credited_as_printed() -> None:
    """Trevion Vast prints a day and night feed-in pair and no formula: the
    month mean must not move it."""
    pair = InjectionRates(current=0.05, peak=0.06, offpeak=0.04, bi_hourly=True)
    day = datetime(2026, 10, 14, 19, tzinfo=BRUSSELS)
    rate = _tou_injection_rate(
        pair, VariableRates(current=0.2), day, 0.120, meter="bi", region="flanders"
    )
    assert rate == pytest.approx(0.06)


def test_a_supplier_card_of_another_quarter_is_refused() -> None:
    """Its consumption row is the CREG's for the quarter it was written in,
    which is what dates it: October's Engie card against the Q3 prices."""
    with pytest.raises(ExtractorError, match="quarter"):
        social.parse_engie(
            fixture_text("engie_social_w_2026-10.pdf"),
            _card("creg_social_2026_q3.pdf"),
        )


def test_luminus_prints_its_feed_in_and_the_walloon_fee() -> None:
    card = _card("creg_social_2026_q4.pdf")
    injection, fee = social.parse_luminus(
        fixture_text("luminus_social_w_2026-10.pdf"), card
    )
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.0688, 0.0885, 0.0385)
    )
    assert injection.bi_hourly
    # "0,0644 x Belpex - 1,5900", day and night on factors of their own.
    assert injection.month_indexed
    assert (injection.factor, injection.base) == pytest.approx((0.644, -0.0159))
    assert (injection.factor_peak, injection.base_peak) == pytest.approx(
        (0.794, -0.0159)
    )
    assert (injection.factor_offpeak, injection.base_offpeak) == pytest.approx(
        (0.414, -0.0159)
    )
    assert fee == pytest.approx(0.00075)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Formule tarifaire de", "Calcul de"),
        ("0,0794 x Belpex", "0,794 x Belpex"),
        ("0,0414 x Belpex", "0,0414 x Endex"),
        ("131,39 €/MWh", "13,139 c€/kWh"),
    ],
)
def test_a_luminus_formula_that_does_not_give_the_printed_rate_is_not_kept(
    old: str, new: str
) -> None:
    text = fixture_text("luminus_social_w_2026-10.pdf")
    assert text.count(old) == 1
    injection, _ = social.parse_luminus(
        text.replace(old, new), _card("creg_social_2026_q4.pdf")
    )
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.0688, 0.0885, 0.0385)
    )
    assert injection.factor is injection.factor_peak is None
    assert not injection.month_indexed


async def test_another_suppliers_household_reads_the_fee_off_the_luminus_card() -> None:
    """The Walloon connection fee is the same whoever supplies, so a household
    on another supplier reads it on Luminus's social card, with no feed-in;
    if that card cannot be read the fee is disclosed as missing, not billed
    at a guess."""
    creg = fixture_text("creg_social_2026_q4.pdf")
    luminus = fixture_text("luminus_social_w_2026-10.pdf")
    products = '[{"Product": "Tarif social Electricité", "ProductId": "x"}]'

    async def pdf(_session: object, url: str, **_kw: object) -> str:
        return creg if "creg.be" in url else luminus

    with (
        patch.object(social, "fetch_pdf_text", side_effect=pdf),
        patch.object(social, "fetch_text", AsyncMock(return_value=products)),
        patch.object(
            social.dt_util, "now", return_value=datetime(2026, 10, 9, tzinfo=BRUSSELS)
        ),
    ):
        snap = await social.fetch(AsyncMock(), social.CONTRACT_OTHER, REGION_WALLONIA)
    assert snap.injection is None
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert snap.publication_label == "Q4 2026"
    # The quarter's card, but a snapshot of the month: October's ends with it.
    assert snap.valid_until == date(2026, 10, 31)

    with (
        patch.object(social, "fetch_pdf_text", side_effect=pdf),
        patch.object(
            social, "fetch_text", AsyncMock(side_effect=ExtractorError("HTTP 404"))
        ),
        patch.object(
            social.dt_util, "now", return_value=datetime(2026, 10, 9, tzinfo=BRUSSELS)
        ),
    ):
        snap = await social.fetch(AsyncMock(), social.CONTRACT_OTHER, REGION_WALLONIA)
    assert snap.taxes.region_connection_fee == 0.0
    assert snap.taxes.region_connection_fee_unavailable


@pytest.mark.parametrize(
    "contract", [social.CONTRACT_ENGIE, social.CONTRACT_LUMINUS, social.CONTRACT_OTHER]
)
async def test_a_supplier_s_card_that_is_late_holds_no_creg_price_back(
    contract: str,
) -> None:
    """The CREG's card of a quarter is out weeks ahead, Engie's and Luminus's
    on the day or after: until then the feed-in and the Walloon fee stand on
    the card of the month before, and the new price is billed. Refused with
    the late card, 26,851 c/kWh stayed for the 29,536 of 1 January 2027. From
    the 6th the card is missing, not late."""
    products = '[{"Product": "Tarif social Electricité", "ProductId": "x"}]'

    async def pdf(_session: object, url: str, **_kw: object) -> str:
        if "creg.be" in url:
            quarter = "2027_q1" if "2027-Q1" in url else "2026_q4"
            return fixture_text(f"creg_social_{quarter}.pdf")
        if "engie" in url:
            return fixture_text("engie_social_w_2026-10.pdf")
        if "2027-01" in url:
            return "Pour les contrats conclus en Octobre-Décembre 2026"
        return fixture_text("luminus_social_w_2026-10.pdf")

    async def fetch(day: int) -> SupplierSnapshot:
        with (
            patch.object(social, "fetch_pdf_text", side_effect=pdf),
            patch.object(social, "fetch_text", AsyncMock(return_value=products)),
            patch.object(
                social.dt_util,
                "now",
                return_value=datetime(2027, 1, day, 9, tzinfo=BRUSSELS),
            ),
        ):
            return await social.fetch(AsyncMock(), contract, REGION_WALLONIA)

    snap = await fetch(1)
    assert isinstance(snap.energy, VariableRates)
    network = snap.dsos["ores"].distribution_single + snap.dsos["ores"].transport
    assert snap.energy.current + network == pytest.approx(0.29536)
    assert snap.publication_label == "Q1 2027"
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)
    assert not snap.taxes.region_connection_fee_unavailable
    if contract == social.CONTRACT_OTHER:
        assert snap.injection is None
        assert (await fetch(6)).taxes.region_connection_fee_unavailable
        return
    assert snap.injection is not None and snap.injection.current is not None
    with pytest.raises(ExtractorError, match="not this quarter's CREG prices"):
        await fetch(6)


async def test_an_engie_card_naming_another_month_is_not_that_month_s() -> None:
    """The month offset counts back from the newest card Engie serves, so on
    the 1st, before December's card is out, the offset for November reaches
    October's card. It names its month ("contrats conclus en Octobre 2026")
    and is refused for November rather than billed as November's."""
    creg = fixture_text("creg_social_2026_q4.pdf")
    engie = fixture_text("engie_social_w_2026-10.pdf")

    async def pdf(_session: object, url: str, **_kw: object) -> str:
        return creg if "creg.be" in url else engie

    async def month(today: datetime, first: date) -> SupplierSnapshot | None:
        with (
            patch.object(social, "fetch_pdf_text", side_effect=pdf),
            patch.object(social.dt_util, "now", return_value=today),
        ):
            return await social.fetch_for_month(
                AsyncMock(), social.CONTRACT_ENGIE, REGION_WALLONIA, first
            )

    first_of_december = datetime(2026, 12, 1, 9, tzinfo=BRUSSELS)
    assert await month(first_of_december, date(2026, 11, 1)) is None
    october = await month(first_of_december, date(2026, 10, 1))
    assert october is not None
    assert october.valid_until == date(2026, 10, 31)


async def test_a_month_before_the_creg_archive_has_no_card() -> None:
    assert (
        await social.fetch_for_month(
            AsyncMock(), social.CONTRACT_OTHER, REGION_FLANDERS, date(2022, 9, 1)
        )
        is None
    )


@pytest.mark.parametrize(
    ("name", "quarter", "mono"),
    [
        ("creg_social_2022_q4.pdf", date(2022, 10, 1), 26.510),
        # Its totals carry two asterisks, for a second footnote.
        ("creg_social_2023_q1.pdf", date(2023, 1, 1), 28.579),
        ("creg_social_2023_q3.pdf", date(2023, 7, 1), 22.238),
        ("creg_social_2025_q2.pdf", date(2025, 4, 1), 22.538),
        ("creg_social_2026_q3.pdf", date(2026, 7, 1), 24.927),
        ("creg_social_2026_q4.pdf", date(2026, 10, 1), 26.851),
    ],
)
def test_every_layout_the_creg_has_used_is_read(
    name: str, quarter: date, mono: float
) -> None:
    card = _card(name)
    assert card.quarter == quarter
    assert card.mono.total == pytest.approx(mono)


def test_engie_s_2023_card_spells_its_formula_without_parentheses() -> None:
    """The 2023 cards print "Normal = 0,0500 + 0,0632 x EPEX DAM", with a
    space and no parentheses, and the footnote marks sit on the line under
    each label. The formula is read all the same: the feed-in follows the
    delivery month's index, not the August figure the card prints at."""
    injection, fee = social.parse_engie(
        fixture_text("engie_social_w_2023-09.pdf"), _card("creg_social_2023_q3.pdf")
    )
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.05862, 0.06892, 0.02864)
    )
    assert injection.month_indexed
    assert (injection.factor, injection.base) == pytest.approx((0.632, 0.0005))
    assert fee == pytest.approx(0.00075)


@pytest.mark.parametrize(
    ("statement", "restated"),
    [
        ("EPEXDAM sont exprimées en\n€/MWh", "EPEXDAM sont exprimées en\nc€/kWh"),
        ("Les cotations journalières EPEXDAM sont exprimées en\n€/MWh.", ""),
        ("montant exprimé en c€/kWh", "montant exprimé en €/MWh"),
        ("\nLe résultat de ces formules est un montant exprimé en c€/kWh.", ""),
    ],
    ids=["index", "index-dropped", "result", "result-dropped"],
)
def test_engie_s_feed_in_formulas_in_another_unit_are_not_credited(
    statement: str, restated: str
) -> None:
    """Engie's social card says its formulas are worked on EPEXDAM "exprimées
    en €/MWh" and, since October 2025, that they give "un montant exprimé en
    c€/kWh". A card saying otherwise, no longer naming the index's unit, or
    for October 2026 no longer saying what they give, is credited its
    printed rates, as one printing no formula is."""
    card = _card("creg_social_2026_q4.pdf")
    text = fixture_text("engie_social_w_2026-10.pdf")
    injection, _ = social.parse_engie(text, card)
    assert injection.month_indexed
    assert (injection.factor, injection.base) == pytest.approx((0.632, 0.0005))
    assert text.count(statement) == 1
    injection, fee = social.parse_engie(text.replace(statement, restated), card)
    assert not injection.month_indexed
    assert (injection.factor, injection.base, injection.formula) == (None, None, None)
    assert (injection.factor_peak, injection.factor_offpeak) == (None, None)
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.09935, 0.11687, 0.04836)
    )
    assert fee == pytest.approx(0.00075)


def test_engie_s_2023_card_is_held_to_its_own_spelling_of_the_index() -> None:
    """The 2023 cards write "EPEX DAM sont exprimées en €/MWh", with a space,
    and print no sentence under the formulas: they keep their formulas, and
    one restating the index's unit is credited as printed."""
    card = _card("creg_social_2023_q3.pdf")
    text = fixture_text("engie_social_w_2023-09.pdf")
    statement = "EPEX DAM sont\nexprimées en €/MWh"
    assert text.count(statement) == 1
    assert "montant exprimé en" not in text
    injection, _ = social.parse_engie(text, card)
    assert injection.month_indexed
    restated = text.replace(statement, "EPEX DAM sont\nexprimées en c€/kWh")
    injection, _ = social.parse_engie(restated, card)
    assert not injection.month_indexed
    assert (injection.factor, injection.base, injection.formula) == (None, None, None)
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.05862, 0.06892, 0.02864)
    )


def test_luminus_s_card_of_a_change_of_rate_bills_its_own_month() -> None:
    """The June 2025 card prints the feed-in "jusqu'au 30/6/2025" and the
    one "à partir du 1/7/2025"; June is billed on the first."""
    injection, _ = social.parse_luminus(
        fixture_text("luminus_social_w_2025-06.pdf"), _card("creg_social_2025_q2.pdf")
    )
    assert (injection.current, injection.peak, injection.offpeak) == pytest.approx(
        (0.0621, 0.0786, 0.0368)
    )
    assert (injection.factor, injection.base) == pytest.approx((0.66, -0.0105))
    assert injection.month_indexed


@contextmanager
def _served(cards: dict[str, str]) -> Iterator[list[str]]:
    """The supplier's social cards, ``cards`` the fixture each month's address
    serves, beside the CREG's and with none in the card archive. Yields the
    months asked."""
    asked: list[str] = []
    today = dt_util.now().date()

    async def pdf(_session: object, url: str, **_kw: object) -> str:
        if "creg.be" in url:
            year, quarter = url[-11:-4].split("-Q")
            return fixture_text(f"creg_social_{year}_q{quarter}.pdf")
        if "monthOffset=" in url:
            offset = int(url.split("monthOffset=")[1].split("&")[0])
            back = today.year * 12 + today.month - 1 - offset
            month = f"{back // 12}-{back % 12 + 1:02d}"
        else:
            month = url.split("&date=")[1][:7]
        asked.append(month)
        if month not in cards:
            raise ExtractorError("HTTP 404")
        return fixture_text(cards[month])

    products = '[{"Product": "Tarif social Electricité", "ProductId": "x"}]'
    with (
        patch.object(social, "fetch_pdf_text", side_effect=pdf),
        patch.object(social, "fetch_text", AsyncMock(return_value=products)),
        patch.object(
            snapshot_months,
            "fetch_text",
            AsyncMock(side_effect=ExtractorError("HTTP 404")),
        ),
    ):
        yield asked


async def _month(
    hass: HomeAssistant, contract: str, first: date
) -> SupplierSnapshot | None:
    """``first`` as the month cache holds it for ``contract`` in Wallonia."""
    return await snapshot_months.month_card(
        hass, MagicMock(), social.EXTRACTOR, contract, REGION_WALLONIA, first
    )


_Q2_2025 = {
    "2025-06": "luminus_social_w_2025-06.pdf",
    "2025-07": "luminus_social_w_2025-07.pdf",
}


async def test_a_closed_quarter_settles_luminus_s_social_feed_in(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The second quarter of 2025 is printed at the first's 110,01 EUR/MWh and
    closed at 66,53, which July's card names: 3,34 c/kWh, day 4,34 and night
    1,81, where it was credited 6,21, 7,86 and 3,68 for good."""
    freezer.move_to("2025-08-10 12:00:00+02:00")
    with _served(_Q2_2025) as asked:
        snap = await _month(hass, social.CONTRACT_LUMINUS, date(2025, 6, 1))
    assert snap is not None and snap.injection is not None
    assert not snap.provisional
    inj = snap.injection
    assert inj.index_realised == pytest.approx(0.06653)
    assert (inj.current, inj.peak, inj.offpeak) == pytest.approx(
        (0.0334098, 0.0433893, 0.0181079)
    )
    assert asked == ["2025-06", "2025-07"]


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize(
    ("meter", "credit"),
    [("mono", 300 * 0.0334098), ("bi", 189 * 0.0433893 + 111 * 0.0181079)],
)
async def test_a_settled_quarter_is_billed_with_a_key_or_without(
    hass: HomeAssistant, freezer: Any, meter: str, credit: float, keyed: bool
) -> None:
    """June 2025, 10 kWh a day fed in, 9 of them around noon, on the night
    register over its 9 weekend days. The day-ahead an entry holds stands in
    for the quarter's index only until it is named."""
    from custom_components.be_electricity_prices import energy_meters
    from custom_components.be_electricity_prices.ytd_cost import (
        _compute_current_year_cost,
    )
    from tests import make_entry

    freezer.move_to("2025-08-10 12:00:00+02:00")
    first, last = date(2025, 6, 1), date(2025, 6, 30)
    days = [date(2025, 6, day) for day in range(1, 31)]
    kwh = {"sensor.inj": 10.0, "sensor.inj_day": 9.0, "sensor.inj_night": 1.0}

    async def daily(_hass: Any, entity: str, *_window: Any) -> dict[date, float]:
        return dict.fromkeys(days, kwh.get(entity, 0.0))

    async def hourly(_hass: Any, entity: str, *_window: Any) -> dict[datetime, float]:
        hour = 1 if entity == "sensor.inj_night" else 10
        return {
            datetime(2025, 6, day.day, hour, tzinfo=UTC): kwh.get(entity, 0.0)
            for day in days
        }

    meters: dict[str, Any] = (
        {"consumption_kwh": "sensor.cons", "injection_kwh": "sensor.inj"}
        if meter == "mono"
        else {
            "day_consumption_kwh": "sensor.cons_day",
            "night_consumption_kwh": "sensor.cons_night",
            "day_injection_kwh": "sensor.inj_day",
            "night_injection_kwh": "sensor.inj_night",
        }
    )
    entry = make_entry(
        supplier="social",
        contract=social.CONTRACT_LUMINUS,
        meter=meter,
        solar_regime="injection",
        **meters,
    )
    midnight = datetime(2025, 6, 1, tzinfo=BRUSSELS).astimezone(UTC)
    spots = {midnight + timedelta(hours=hour): 0.0701 for hour in range(30 * 24)}
    breakdown: dict[str, float] = {}
    with (
        _served(_Q2_2025),
        patch.object(energy_meters, "_recorder_daily_kwh", new=daily),
        patch.object(energy_meters, "_recorder_hourly_kwh", new=hourly),
    ):
        held = await _month(hass, social.CONTRACT_LUMINUS, first)
        assert held is not None
        await _compute_current_year_cost(
            hass,
            MagicMock(),
            social.EXTRACTOR,
            held,
            entry,
            historical_spots=spots if keyed else None,
            breakdown=breakdown,
            window_start_override=first,
            window_end=last,
        )
    assert breakdown["injection_credit_ytd_eur"] == pytest.approx(credit, abs=1e-3)


async def test_a_running_quarter_stands_at_the_printed_feed_in(freezer: Any) -> None:
    """Its index is not known yet: the month is asked again, and no card is
    downloaded for it."""
    freezer.move_to("2025-06-20 12:00:00+02:00")
    held = social.build_snapshot(
        social.CONTRACT_LUMINUS,
        REGION_WALLONIA,
        _card("creg_social_2025_q2.pdf"),
        date(2025, 5, 1),
        injection=social.parse_luminus(
            fixture_text("luminus_social_w_2025-06.pdf"),
            _card("creg_social_2025_q2.pdf"),
        )[0],
        connection_fee=0.00075,
        source_url="t://",
    )
    with patch.object(social, "fetch_text", AsyncMock(side_effect=AssertionError)):
        out = await social.settle_month(
            MagicMock(),
            social.CONTRACT_LUMINUS,
            REGION_WALLONIA,
            date(2025, 5, 1),
            held,
        )
    assert out.provisional and out.injection == held.injection


async def test_a_closed_month_settles_engie_s_social_feed_in(
    hass: HomeAssistant, freezer: Any
) -> None:
    """October 2026 is printed at September's EPEXDAM, 9,935 c/kWh, and
    credited what November's card prints, October's own: 11,072, day 13,025
    and night 5,387. That card leaves the index out, and its rates tell it."""
    freezer.move_to("2026-12-10 12:00:00+01:00")
    cards = {
        "2026-10": "engie_social_w_2026-10.pdf",
        "2026-11": "engie_social_w_2026-11.pdf",
    }
    with _served(cards) as asked:
        snap = await _month(hass, social.CONTRACT_ENGIE, OCT)
    assert snap is not None and snap.injection is not None
    assert not snap.provisional
    inj = snap.injection
    assert inj.index_realised == pytest.approx(0.1744, abs=1e-5)
    assert (inj.current, inj.peak, inj.offpeak) == pytest.approx(
        (0.11072, 0.13025, 0.05387), abs=1e-5
    )
    # The Impact connection keeps its pair.
    assert inj.day_night_under_impact
    assert asked == ["2026-10", "2026-11"]


@pytest.mark.parametrize(
    ("contract", "today", "cards"),
    [
        # Engie's address still serves October's card on the 1st of November.
        (
            social.CONTRACT_ENGIE,
            "2026-11-01 09:00:00+01:00",
            {
                "2026-10": "engie_social_w_2026-10.pdf",
                "2026-11": "engie_social_w_2026-10.pdf",
            },
        ),
        # Luminus's card for January still names the third quarter.
        (
            social.CONTRACT_LUMINUS,
            "2027-01-10 09:00:00+01:00",
            {
                "2026-10": "luminus_social_w_2026-10.pdf",
                "2027-01": "luminus_social_w_2027-01.pdf",
            },
        ),
    ],
)
async def test_a_next_card_of_another_period_settles_no_social_feed_in(
    hass: HomeAssistant,
    freezer: Any,
    contract: str,
    today: str,
    cards: dict[str, str],
) -> None:
    freezer.move_to(today)
    with _served(cards) as asked:
        snap = await _month(hass, contract, OCT)
    assert snap is not None and snap.injection is not None
    assert snap.provisional
    assert snap.injection.index_realised is None
    assert asked == list(cards)


async def test_a_social_contract_paid_no_feed_in_asks_no_next_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to("2026-12-10 12:00:00+01:00")
    with _served({"2026-10": "luminus_social_w_2026-10.pdf"}) as asked:
        snap = await _month(hass, social.CONTRACT_OTHER, OCT)
    assert snap is not None and snap.injection is None
    assert not snap.provisional
    assert asked == ["2026-10"]


def test_a_crafted_luminus_feed_in_row_is_read_in_time_linear_in_its_length() -> None:
    """100,000 blanks after the feed-in unit, where the footnote and the date
    each stood between runs of blanks of their own: the run was split between
    them in every way before the figures failed."""
    started = time.perf_counter()
    social._LUMINUS_INJECTION_RE.search(
        "Tarif de l'énergie injectée (c€/kWh) " + "\xa0" * 100_000
    )
    assert time.perf_counter() - started < 2.0
