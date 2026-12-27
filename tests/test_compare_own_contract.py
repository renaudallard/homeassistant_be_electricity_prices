"""Quoting the household's own contract on the comparison page.

The picker offers the entry's own contract so a household can ask what the
same contract costs on another meter or solar regime. Quoted against itself
with nothing changed, the two sides are one bill and the difference is zero.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.meter_daily import MeasuredKwh
from tests import make_entry
from tests.test_options_flow import (
    _compare_placeholders,
    _real_coordinator,
    _stub_snapshot,
)

pytestmark = pytest.mark.usefixtures("quiet_recorder")


@pytest.mark.parametrize(
    "extra",
    [
        {},
        # Signed at 0,12 where today's card prints 0,18.
        {"contract_start_date": "2025-06-01", "manual_energy_single": 0.12},
    ],
)
async def test_the_own_contract_against_itself_costs_nothing_more(
    hass: HomeAssistant, freezer: Any, extra: dict[str, Any]
) -> None:
    """The target side is the contract the household signed, at the rates it
    locked in, not today's card for a new signer: 210 EUR a year apart at
    3500 kWh before."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = make_entry(**extra)
    entry.add_to_hass(hass)
    card = _stub_snapshot("eneco", "power_fix", 0.18)
    entry.runtime_data = _real_coordinator(hass, entry, card)
    p = await _compare_placeholders(
        hass,
        entry,
        supplier="eneco",
        contract="power_fix",
        target_snapshot=card,
        meter="mono",
    )
    assert p["current_annual"] == p["compare_annual"]
    assert float(p["delta_annual"]) == 0.0
    assert float(p["delta_ytd"]) == 0.0


async def test_a_quote_says_its_own_side_is_not_on_the_signing_card(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With the archive out of reach the own side falls to the month's card,
    and the page set it against the alternative as what the household pays."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = make_entry(contract_start_date="2025-06-15")
    entry.add_to_hass(hass)
    card = _stub_snapshot("eneco", "power_fix", 0.18)
    entry.runtime_data = _real_coordinator(hass, entry, card)
    notes = []
    for unread in (date(2025, 6, 1), None):
        with patch(
            "custom_components.be_electricity_prices.compare_household"
            ".signing_card_not_read",
            AsyncMock(return_value=unread),
        ):
            p = await _compare_placeholders(
                hass,
                entry,
                supplier="mega",
                contract="mega_online_fixed",
                target_snapshot=_stub_snapshot("mega", "mega_online_fixed", 0.16),
                meter="mono",
            )
        notes.append(p["card_note"])
    assert "the card of 06/2025, on which your contract was signed" in notes[0]
    assert "signed" not in notes[1]


async def test_a_held_contract_is_not_granted_a_new_welcome_credit(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Signed in 2024, so the first year is long over: the 100 EUR the card
    grants a new signer is not the household's to collect again."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    entry = make_entry(contract_start_date="2024-01-01")
    entry.add_to_hass(hass)
    card = replace(_stub_snapshot("eneco", "power_fix", 0.18), welcome_credit_eur=100.0)
    entry.runtime_data = _real_coordinator(hass, entry, card)
    p = await _compare_placeholders(
        hass,
        entry,
        supplier="eneco",
        contract="power_fix",
        target_snapshot=card,
        meter="mono",
    )
    assert p["current_annual"] == p["compare_annual"]
    assert float(p["delta_annual"]) == 0.0


async def test_a_quote_grants_a_new_customers_credit_to_new_customers(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Luminus's campaign on a contract quoted to a household Luminus already
    supplies: it changes tariff, and earns none of it."""
    freezer.move_to("2026-04-29 13:00:00+02:00")
    target = replace(
        _stub_snapshot("luminus", "luminus_comfy", 0.18),
        welcome_credit_eur=100.0,
        welcome_credit_new_customers=True,
    )
    quoted = []
    for supplier, contract in (
        ("eneco", "power_fix"),
        ("luminus", "luminus_comfy_plus"),
    ):
        entry = make_entry(supplier=supplier, contract=contract)
        entry.add_to_hass(hass)
        entry.runtime_data = _real_coordinator(
            hass, entry, _stub_snapshot(supplier, contract, 0.18)
        )
        p = await _compare_placeholders(
            hass,
            entry,
            supplier="luminus",
            contract="luminus_comfy",
            target_snapshot=target,
            meter="mono",
        )
        assert p["error"] == ""
        quoted.append(float(p["compare_annual"]))
    assert quoted[1] - quoted[0] == pytest.approx(100.0, abs=0.01)


# Laying out the Bolt Variable card took 90 s on a Raspberry Pi 4 at load 10
# with its text not cached yet, past the suite's 60 s.
@pytest.mark.timeout(180)
async def test_a_per_slot_feed_in_is_not_baked_on_the_own_contract(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Bolt bills its feed-in per slot while its energy rides the delivery
    quarter. With a key the own side gets a month-mean energy leg spliced on,
    and the target side, spliced the same way, was asked whether its credit
    rides a month mean on the spliced card alone. It answered yes and credited
    the month mean, so the contract quoted against itself read a delta."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
    from tests import fixture_text

    freezer.move_to("2026-04-29 13:00:00+02:00")
    card = parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    )
    entry = make_entry(
        supplier="bolt",
        contract="bolt_variable",
        solar_regime="injection",
        solar_kva=5.0,
        api_key="k",
        injection_kwh="sensor.i",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, card)
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    # A year of day-ahead, dearer in the evening, and of midday export, so
    # the per-slot credit and the month mean are far apart.
    hours = [now - timedelta(hours=h) for h in range(1, 370 * 24)]
    coord._historical_spots = {
        t: 0.15 if 17 <= dt_util.as_local(t).hour <= 21 else 0.05 for t in hours
    }
    coord._spot_cache = {now + timedelta(hours=h): 0.08 for h in range(24)}
    entry.runtime_data = coord
    export = {t: 1.0 if 11 <= dt_util.as_local(t).hour <= 15 else 0.0 for t in hours}

    async def hourly(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        return export if side == "injection" else None

    async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
        return MeasuredKwh(sum(export.values()) if side == "injection" else 3500.0, 365)

    household = "custom_components.be_electricity_prices.compare_household."
    with (
        patch(household + "_measured_hourly", hourly),
        patch(household + "_measured_kwh", total),
    ):
        p = await _compare_placeholders(
            hass,
            entry,
            supplier="bolt",
            contract="bolt_variable",
            target_snapshot=card,
            meter="mono",
            solar_regime="injection",
        )
    assert p["current_annual"] != "-"
    assert p["current_annual"] == p["compare_annual"]
    assert float(p["delta_annual"]) == 0.0


async def test_the_year_to_date_walks_the_card_before_the_cohort_splice(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The walk behind current_year_cost resolves the cohort per month itself
    and bills a month before the signing month on its own card, or on the
    current one where no archive holds it. The page handed its own row, and
    the own contract quoted on another meter, the current card with the
    signed feed-in leg already laid on, so January to August of an Eneco
    Power Flex One signed in September were credited on the signed formula:
    13,61 EUR under the sensor at 10 kWh exported a day."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import cohort, ytd_cost
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-10-15 13:00:00+02:00")
    card = replace(
        _stub_snapshot("eneco", "power_fix", 0.18),
        injection=InjectionRates(current=0.05),
    )
    signed = InjectionRates(current=0.02, fixed_for_term=True)
    entry = make_entry(
        solar_regime="injection",
        solar_kva=5.0,
        contract_start_date="2026-09-05",
        api_key="k",
        injection_kwh="sensor.i",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, card)
    # The page fetches a year of day-ahead for a feed-in it reads as spot
    # indexed when the entry holds none.
    coord._historical_spots = {dt_util.utcnow() - timedelta(days=1): 0.08}
    entry.runtime_data = coord
    walked: list[Any] = []
    peaks: list[Any] = []

    async def walk(
        _hass: Any, _session: Any, _ext: Any, snap: Any, *_a: Any, **_k: Any
    ) -> float:
        walked.append(snap)
        peaks.append(_k.get("monthly_peaks"))
        return 100.0

    with (
        patch.object(ytd_cost, "_compute_current_year_cost", walk),
        patch.object(
            cohort,
            "_cohort_legs",
            AsyncMock(return_value=cohort._CohortLegs(None, signed)),
        ),
    ):
        p = await _compare_placeholders(
            hass,
            entry,
            supplier="eneco",
            contract="power_fix",
            target_snapshot=card,
            meter="bi",
            solar_regime="injection",
        )
    assert p["current_ytd"] != "-"
    assert len(walked) == 2
    assert walked[0] is coord._snapshot
    assert all(snap.injection != signed for snap in walked)
    # Both rows on the household's capacity peaks, none in Wallonia (#203).
    assert peaks == [{}, {}]


async def test_a_what_if_into_injection_credits_the_card_s_own_index(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A what-if into the injection tariff prices the own side on the quote
    proxy, and which month index its feed-in settles on was asked of the real
    entry, still on compensation. An SPP-indexed credit read as plain there
    and was resolved on the arithmetic month mean, so Mega Smart Flex quoted
    against itself read 172 EUR a year apart on a Walloon household."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import ytd_cost
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-10-23 13:00:00+02:00")
    card = replace(
        _stub_snapshot("mega", "mega_smart_flex", 0.18),
        injection=InjectionRates(
            current=0.0604, factor=0.8, base=-0.02, spp_indexed=True
        ),
    )
    entry = make_entry(
        supplier="mega",
        contract="mega_smart_flex",
        solar_regime="compensation",
        solar_kva=5.0,
        api_key="k",
        consumption_kwh="sensor.c",
        injection_kwh="sensor.i",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, card)
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    first = dt_util.start_of_local_day(dt_util.now().replace(day=1))
    hours = [
        first + timedelta(hours=h)
        for h in range(int((now - first).total_seconds() // 3600))
    ]

    def spot(t: Any) -> float:
        hour = dt_util.as_local(t).hour
        return 0.03 if 11 <= hour <= 15 else 0.20 if 17 <= hour <= 21 else 0.08

    # Cheap at midday and dear in the evening, so the solar weighting and the
    # plain mean of the month are far apart.
    coord._historical_spots = {t: spot(t) for t in hours}
    coord._spot_cache = {
        now + timedelta(hours=h): spot(now + timedelta(hours=h)) for h in range(24)
    }
    weights = {
        (t.month, t.day, t.hour): 1.0 if 9 <= t.hour <= 13 else 0.0 for t in hours
    }
    coord._spp_weights = weights
    entry.runtime_data = coord
    walked: list[Any] = []

    async def walk(*_a: Any, spp_weights: Any = None, **_k: Any) -> float:
        walked.append(spp_weights)
        return 100.0

    async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
        return MeasuredKwh(3000.0 if side == "injection" else 3500.0, 365)

    async def hourly(*_a: Any, **_k: Any) -> Any:
        return None

    household = "custom_components.be_electricity_prices.compare_household."
    with (
        patch(household + "_measured_hourly", hourly),
        patch(household + "_measured_kwh", total),
        patch.object(ytd_cost, "_compute_current_year_cost", walk),
    ):
        p = await _compare_placeholders(
            hass,
            entry,
            supplier="mega",
            contract="mega_smart_flex",
            target_snapshot=card,
            meter="mono",
            solar_regime="injection",
        )
    assert p["current_annual"] != "-"
    assert p["current_annual"] == p["compare_annual"]
    assert float(p["delta_annual"]) == 0.0
    # The year to date walks the own side under the proxy too, so it is handed
    # the solar weighting on the same terms as the target.
    assert walked == [weights, weights]


async def test_a_household_with_no_source_quotes_none_of_an_earlier_contract_s_days(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A household with no day-ahead source that switched away from a keyed
    contract holds that contract's days, fetched to price it. The page took
    the switch month's days before the switch for the month, and credited
    the feed-in of its own contract and of every alternative on them, where
    its sensor and a household that never had a source bill the printed
    figure. Its quote is the same whatever the cache holds."""
    from datetime import UTC, datetime, timedelta

    from custom_components.be_electricity_prices import ytd_cost
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-10-24 12:00:00+02:00")
    card = replace(
        _stub_snapshot("eneco", "power_flex", 0.20),
        injection=InjectionRates(
            current=0.0904, factor=0.77, base=-0.03, month_indexed=True
        ),
    )
    quotes = []
    oct1 = datetime(2026, 9, 30, 22, 0, tzinfo=UTC)
    for cache in ({oct1 + timedelta(hours=h): 0.20 for h in range(48)}, {}):
        entry = make_entry(
            supplier="eneco",
            contract="power_flex",
            solar_regime="injection",
            consumption_kwh="sensor.c",
            injection_kwh="sensor.i",
        )
        entry.add_to_hass(hass)
        coord = _real_coordinator(hass, entry, card)
        coord._historical_spots = dict(cache)
        entry.runtime_data = coord

        async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
            return MeasuredKwh(3000.0 if side == "injection" else 3500.0, 365)

        async def hourly(*_a: Any, **_k: Any) -> Any:
            return None

        household = "custom_components.be_electricity_prices.compare_household."
        with (
            patch(household + "_measured_hourly", hourly),
            patch(household + "_measured_kwh", total),
            patch.object(
                ytd_cost, "_compute_current_year_cost", AsyncMock(return_value=100.0)
            ),
        ):
            quotes.append(
                await _compare_placeholders(
                    hass,
                    entry,
                    supplier="eneco",
                    contract="power_flex",
                    target_snapshot=card,
                    meter="mono",
                    # Left blank: the page lends no key.
                    api_key=" ",
                )
            )
    held, never = quotes
    assert held["current_annual"] != "-"
    assert held["current_annual"] == never["current_annual"]
    assert held["compare_annual"] == never["compare_annual"]


async def test_the_own_side_follows_its_sensor_when_a_key_is_typed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A key typed on the page prices the alternative on the month it fetches.
    The household's own side follows its sensor, which bills the printed
    figure for an entry with no source of its own, so the same contract
    quoted against itself may differ by what the typed key fetched."""
    from datetime import UTC, datetime, timedelta

    from custom_components.be_electricity_prices import compare_flow, ytd_cost
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-10-24 12:00:00+02:00")
    card = replace(
        _stub_snapshot("eneco", "power_flex", 0.20),
        injection=InjectionRates(
            current=0.0904, factor=0.77, base=-0.03, month_indexed=True
        ),
    )
    oct1 = datetime(2026, 9, 30, 22, 0, tzinfo=UTC)
    month = {oct1 + timedelta(hours=h): 0.10 for h in range(23 * 24)}

    async def _fetch(
        self: Any, start: Any, end: Any, api_key: Any = None, *, keyless: bool = False
    ) -> None:
        if api_key:
            self._historical_spots.update(month)

    async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
        return MeasuredKwh(3000.0 if side == "injection" else 3500.0, 365)

    async def hourly(*_a: Any, **_k: Any) -> Any:
        return None

    quotes = []
    for typed in (" ", "TESTKEY"):
        entry = make_entry(
            supplier="eneco",
            contract="power_flex",
            solar_regime="injection",
            consumption_kwh="sensor.c",
            injection_kwh="sensor.i",
        )
        entry.add_to_hass(hass)
        coord = _real_coordinator(hass, entry, card)
        entry.runtime_data = coord
        household = "custom_components.be_electricity_prices.compare_household."
        with (
            patch(household + "_measured_hourly", hourly),
            patch(household + "_measured_kwh", total),
            patch.object(type(coord), "_ensure_historical_spots", _fetch),
            patch.object(
                compare_flow, "_validate_entsoe_key", AsyncMock(return_value=None)
            ),
            patch(
                "custom_components.be_electricity_prices.api"
                ".fetch_day_ahead_or_fallback",
                AsyncMock(return_value=({}, "entsoe")),
            ),
            patch.object(
                ytd_cost, "_compute_current_year_cost", AsyncMock(return_value=100.0)
            ),
        ):
            quotes.append(
                await _compare_placeholders(
                    hass,
                    entry,
                    supplier="eneco",
                    contract="power_flex",
                    target_snapshot=card,
                    meter="mono",
                    api_key=typed,
                )
            )
    blank, keyed = quotes
    # The own side is the sensor's either way; the alternative is credited on
    # the fetched month, 0,77 x 0,10 - 0,03 against the printed 0,0904.
    assert keyed["current_annual"] == blank["current_annual"]
    assert keyed["compare_annual"] != blank["compare_annual"]


async def test_the_own_row_credits_none_of_an_earlier_contract_s_year(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An entry with no day-ahead source of its own can hold the year a keyed
    contract it left fetched. Its sensor and its projection never read that
    year, so a per-slot spot feed-in on its own card is left out there, while
    the page and the ranking credited it on that year: 144 EUR a year on Bolt
    Fix ten days after the switch. The own contract quoted against itself is
    priced the same way, so a quote that changes nothing reads zero; the
    ranking's alternatives still read the held year."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import ytd_cost
    from custom_components.be_electricity_prices.compare_engine import (
        _sweep_rows,
        _SweepEngine,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-12-02 13:00:00+01:00")
    card = replace(
        _stub_snapshot("bolt", "bolt_fix", 0.18),
        injection=InjectionRates(
            current=0.03, factor=1.0, base=-0.01, slot_indexed=True
        ),
    )
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hours = [now - timedelta(hours=h) for h in range(1, 370 * 24)]
    export = {t: 1.0 if 11 <= dt_util.as_local(t).hour <= 15 else 0.0 for t in hours}
    # A year of day-ahead that stopped ten days ago, dearer at midday than
    # the card's printed figure.
    stale = {t - timedelta(days=10): 0.12 for t in hours}

    async def hourly(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        return export if side == "injection" else None

    async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
        return MeasuredKwh(sum(export.values()) if side == "injection" else 3500.0, 365)

    quotes = []
    rows = []
    alternatives = []
    for cache in (stale, {}):
        entry = make_entry(
            supplier="bolt",
            contract="bolt_fix",
            solar_regime="injection",
            solar_kva=5.0,
            consumption_kwh="sensor.c",
            injection_kwh="sensor.i",
        )
        entry.add_to_hass(hass)
        coord = _real_coordinator(hass, entry, card)
        coord._historical_spots = dict(cache)
        entry.runtime_data = coord
        household = "custom_components.be_electricity_prices.compare_household."
        with (
            patch(household + "_measured_hourly", hourly),
            patch(household + "_measured_kwh", total),
            patch.object(type(coord), "_ensure_historical_spots", AsyncMock()),
            patch.object(
                ytd_cost, "_compute_current_year_cost", AsyncMock(return_value=100.0)
            ),
        ):
            quotes.append(
                await _compare_placeholders(
                    hass,
                    entry,
                    supplier="bolt",
                    contract="bolt_fix",
                    target_snapshot=card,
                    meter="mono",
                    api_key=" ",
                )
            )
            engine = _SweepEngine(hass, entry, {})
            hh = await engine._resolve_household(
                coord, candidates=[("bolt", "bolt_fix", False)]
            )
            rows.append(await engine._sweep_own_row(hh))
            _sweep_rows(hass, entry.entry_id, "wallonia")[
                ("wallonia", "bolt", "bolt_fix")
            ] = (card, False)
            alternatives.append(
                await engine._sweep_one(
                    {"region": "wallonia", "household": hh, "listings": {}},
                    "bolt",
                    "bolt_fix",
                )
            )
    held, never = quotes
    assert held["current_annual"] != "-"
    assert held["current_annual"] == never["current_annual"]
    assert held["compare_annual"] == held["current_annual"]
    assert float(held["delta_annual"]) == 0.0
    # Both sides leave the same credit out, and the note says it once.
    assert held["solar_note"].count("nothing is credited there") == 1
    held_row, never_row = rows
    assert held_row is not None and never_row is not None
    assert held_row.annual is not None
    assert held_row.annual == pytest.approx(never_row.annual)
    # The same card ranked as an alternative is credited on the held year.
    held_alt, never_alt = alternatives
    assert held_alt.annual is not None and never_alt.annual is not None
    assert held_alt.annual < never_alt.annual


async def test_a_feed_in_left_out_on_both_sides_is_said_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The own contract quoted against itself with no day-ahead year held
    leaves the same per-slot feed-in out on both sides, and the solar note
    said so twice in a row."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import ytd_cost
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )

    freezer.move_to("2026-12-02 13:00:00+01:00")
    card = replace(
        _stub_snapshot("bolt", "bolt_fix", 0.18),
        injection=InjectionRates(
            current=0.03, factor=1.0, base=-0.01, slot_indexed=True
        ),
    )
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hours = [now - timedelta(hours=h) for h in range(1, 370 * 24)]
    export = {t: 1.0 if 11 <= dt_util.as_local(t).hour <= 15 else 0.0 for t in hours}

    async def hourly(*_a: Any, side: str = "consumption", **_k: Any) -> Any:
        return export if side == "injection" else None

    async def total(*_a: Any, side: str = "consumption", **_k: Any) -> MeasuredKwh:
        return MeasuredKwh(sum(export.values()) if side == "injection" else 3500.0, 365)

    entry = make_entry(
        supplier="bolt",
        contract="bolt_fix",
        solar_regime="injection",
        solar_kva=5.0,
        consumption_kwh="sensor.c",
        injection_kwh="sensor.i",
    )
    entry.add_to_hass(hass)
    coord = _real_coordinator(hass, entry, card)
    entry.runtime_data = coord
    household = "custom_components.be_electricity_prices.compare_household."
    with (
        patch(household + "_measured_hourly", hourly),
        patch(household + "_measured_kwh", total),
        patch.object(type(coord), "_ensure_historical_spots", AsyncMock()),
        patch.object(
            ytd_cost, "_compute_current_year_cost", AsyncMock(return_value=100.0)
        ),
    ):
        p = await _compare_placeholders(
            hass,
            entry,
            supplier="bolt",
            contract="bolt_fix",
            target_snapshot=card,
            meter="mono",
            api_key=" ",
        )
    assert p["solar_note"].count("nothing is credited there") == 1


# What Eneco's CDN answers for Zon & Wind Vast since its November issue: the
# product was withdrawn on 30 October 2026 and its file is gone.
_CARD_GONE = (
    "HTTP 404 fetching https://cdn.eneco.be/downloads/nl/general/tk/"
    "BC_032_012612_NL_ENECO_POWER_FIX.pdf"
)


@pytest.mark.parametrize(
    ("supplier", "contract", "meter", "extra"),
    [
        ("eneco", "power_fix", "mono", {}),
        # The what-if the picker keeps a withdrawn contract for.
        ("eneco", "power_fix", "bi", {}),
        # A professional card priced excluding VAT: the entry's basis, not
        # the one the card prints on.
        (
            "totalenergies",
            "totalenergies_pro_procomfort_fixed",
            "bi",
            {"include_vat": False},
        ),
    ],
)
async def test_the_own_contract_is_quoted_off_the_card_held(
    hass: HomeAssistant,
    freezer: Any,
    supplier: str,
    contract: str,
    meter: str,
    extra: dict[str, Any],
) -> None:
    """The picker offers a withdrawn contract to the entry on it, for its own
    what-if, and the coordinator keeps pricing the card it holds once the
    supplier takes the file down. The page forced a download and showed every
    target figure as "-" with the 404. It now quotes the card held, resolved
    as a downloaded one is: the page reads as if the fetch had returned it."""
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    freezer.move_to("2026-12-03 13:00:00+01:00")
    entry = make_entry(supplier=supplier, contract=contract, **extra)
    entry.add_to_hass(hass)
    card = _stub_snapshot(supplier, contract, 0.18)
    entry.runtime_data = _real_coordinator(hass, entry, card)
    # The failing quote first: a fetch that succeeds seeds the shared cache.
    held = await _compare_placeholders(
        hass,
        entry,
        supplier=supplier,
        contract=contract,
        target_snapshot=None,
        meter=meter,
        fetch_error=ExtractorError(_CARD_GONE),
    )
    fetched = await _compare_placeholders(
        hass,
        entry,
        supplier=supplier,
        contract=contract,
        target_snapshot=card,
        meter=meter,
    )
    assert held["error"] == ""
    assert held["compare_annual"] != "-"
    assert held == fetched


async def test_a_quote_with_no_card_held_names_the_failure(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With no card in hand there is nothing to fall back on, and the page
    says what the supplier answered."""
    from custom_components.be_electricity_prices.markdown_text import (
        escape_markdown,
    )
    from custom_components.be_electricity_prices.providers.base import (
        ExtractorError,
    )

    freezer.move_to("2026-12-03 13:00:00+01:00")
    entry = make_entry()
    entry.add_to_hass(hass)
    entry.runtime_data = _real_coordinator(hass, entry, None)
    p = await _compare_placeholders(
        hass,
        entry,
        supplier="eneco",
        contract="power_fix",
        target_snapshot=None,
        meter="bi",
        fetch_error=ExtractorError(_CARD_GONE),
    )
    assert p["error"] == f"could not fetch quote: {escape_markdown(_CARD_GONE)}"
    assert p["compare_annual"] == "-"
