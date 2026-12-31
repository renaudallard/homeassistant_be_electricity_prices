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

"""Fixture-based tests for the Ecopower extractor."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
from custom_components.be_electricity_prices.providers import (
    _ecopower_cards,
    _ecopower_overlays,
    ecopower,
)
from custom_components.be_electricity_prices.providers._ecopower_cards import (
    _extract_energy,
    _extract_injection,
    _fixed_note_in_effect,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    InjectionRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._resolve import apply_vat
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.ecopower import (
    _card_stamp_keys,
    _resolve_latest_dbs_pdf,
    _resolve_latest_pdf,
    fetch_for_month,
    parse_dbs_snapshot,
    parse_snapshot,
)
from tests import fixture_text, make_text_session


def _text(name: str) -> str:
    return fixture_text(name, layout=True)


def _april_snap() -> SupplierSnapshot:
    return parse_snapshot(
        _text("ecopower_burgerstroom_apr.pdf"),
        "test://ecopower-apr",
        "april 2026",
    )


def test_empty_dso_overlay_is_fatal() -> None:
    # Section header present but no DSO row parses (label drift) -> raise,
    # so the backfill path can't silently skip the month.
    text = _text("ecopower_burgerstroom_apr.pdf").replace("Fluvius", "XXX")
    with pytest.raises(ExtractorError, match="no DSO row read in the digital block"):
        parse_snapshot(text, "test://ecopower-apr", "april 2026")


# Per card: the contract, the fixture, its reader and the block it reads.
_CARDS = [
    (
        "ecopower_burgerstroom",
        "ecopower_burgerstroom_jul.pdf",
        parse_snapshot,
        "digital",
    ),
    (
        "ecopower_dynamische_burgerstroom",
        "ecopower_dynamische_burgerstroom_jan.pdf",
        parse_dbs_snapshot,
        "dynamic",
    ),
]


def _without_west(fixture: str) -> str:
    text = _text(fixture)
    relabelled = text.replace("Fluvius West", "Fluvius West-Vlaanderen")
    assert relabelled != text
    return relabelled


@pytest.mark.parametrize(("contract_id", "fixture", "parse", "block"), _CARDS)
async def test_a_live_card_with_one_area_unread_is_refused(
    contract_id: str, fixture: str, parse: Any, block: str
) -> None:
    """One relabelled row dropped its area, and the card was adopted with
    seven: the entry on Fluvius West was left with no network overlay. The
    reader leaves the area out and the live card is refused for it."""
    assert len(parse(_text(fixture), "test://ecopower", "2026").dsos) == len(
        FLUVIUS_KEYS
    )
    short = _without_west(fixture)
    assert set(parse(short, "test://ecopower", "2026").dsos) == FLUVIUS_KEYS - {
        "fluvius_west"
    }
    resolved = AsyncMock(return_value=("test://ecopower", "2026"))
    with (
        patch.object(ecopower, "_resolve_latest_pdf", resolved),
        patch.object(ecopower, "_resolve_latest_dbs_pdf", resolved),
        patch.object(ecopower, "fetch_pdf_text_layout", AsyncMock(return_value=short)),
        pytest.raises(
            ExtractorError,
            match=rf"DSO rows not found for \['fluvius_west'\] in the {block} block",
        ),
    ):
        await ecopower.fetch(None, contract_id, "flanders")  # type: ignore[arg-type]


@pytest.mark.parametrize(("contract_id", "fixture", "parse", "block"), _CARDS)
async def test_a_past_month_keeps_a_short_network_table(
    freezer: Any, contract_id: str, fixture: str, parse: Any, block: str
) -> None:
    """A past month's card is what the month is billed on, so a table short
    of an area keeps the card; the month cache bills the missing area on the
    nearest card printing it. The reader refused it, and the month fell back
    to today's card for every area. As the running month's card it is
    refused, as ``fetch`` refuses it."""
    month = date(2026, 7, 1) if block == "digital" else date(2026, 1, 1)
    kind = "gbs" if block == "digital" else "dbs"
    listing = (
        f'<a href="https://cdn.nimbu.io/{month:%Y%m}_{kind}_tariefkaart.pdf">x</a>'
    )
    session = make_text_session(listing)
    with patch.object(
        ecopower,
        "fetch_pdf_text_layout",
        AsyncMock(return_value=_without_west(fixture)),
    ):
        freezer.move_to("2026-10-16 12:00:00+02:00")
        snap = await fetch_for_month(session, contract_id, "flanders", month)
        assert snap is not None
        assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_west"}
        freezer.move_to(f"{month:%Y-%m}-20 12:00:00+02:00")
        assert await fetch_for_month(session, contract_id, "flanders", month) is None


def test_missing_gsc_or_wkk_surcharge_is_fatal() -> None:
    # GSC/WKK are the mandatory Flanders renewable surcharge; a relabel must
    # fail loud rather than silently zeroing a per-kWh charge.
    for label in ("Kost GSC", "Kost WKK"):
        text = _text("ecopower_burgerstroom_apr.pdf").replace(label, "XXX")
        with pytest.raises(ExtractorError, match="GSC/WKK"):
            parse_snapshot(text, "test://ecopower-apr", "april 2026")


def _may_snap() -> SupplierSnapshot:
    return parse_snapshot(
        _text("ecopower_burgerstroom_may.pdf"),
        "test://ecopower-may",
        "mei 2026",
    )


def test_april_card_energy_is_groene_burgerstroom_resolved_rate() -> None:
    """The card prints '(50% vast aan 0,17 euro + 50% variabel aan
    0,08472117 euro)   0,1274 euro/kWh'. We use the resolved rate."""
    snap = _april_snap()
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1274)


def test_april_card_dsos_cover_all_eight_fluvius_subareas() -> None:
    snap = _april_snap()
    expected = set(FLUVIUS_KEYS)
    assert set(snap.dsos) == expected


def test_april_card_extracts_distribution_and_capacity_for_antwerpen() -> None:
    """Spot-check Fluvius Antwerpen against the printed values:
    databeheer 17.85, capacity 49.40 EUR/kW/yr, distribution 0.0505027.
    The card is HTVA and declares vat_rate=0.06, so the snapshot stores
    the flat fees exactly as printed and _resolve.apply_vat grosses them
    once per entry (17.85 -> 18.92, the same Fluvius fee the other
    suppliers print TVAC)."""
    snap = _april_snap()
    a = snap.dsos["fluvius_antwerpen"]
    assert a.distribution_single == pytest.approx(0.0505027)
    assert a.capacity_eur_per_kw_year == pytest.approx(49.40)
    assert a.data_management_per_year == pytest.approx(17.85)
    # Ecopower rolls Elia transport into the network distribution; the
    # card has no separate transport line, so ``transport`` stays 0
    # rather than being silently double-counted via a guess.
    assert a.transport == 0.0


def test_april_card_extracts_imewo_with_optional_max_column() -> None:
    """Imewo's row carries an optional 'Maximumtarief' value
    (``0,3276168``) inserted between the off-peak rate and the
    trailing dash. The regex must skip past it without mis-aligning
    the distribution rate."""
    snap = _april_snap()
    assert snap.dsos["fluvius_imewo"].distribution_single == pytest.approx(0.0522864)
    # 54.20 EUR/kW/yr as printed; apply_vat grosses it per entry.
    assert snap.dsos["fluvius_imewo"].capacity_eur_per_kw_year == pytest.approx(54.20)


def test_flat_fees_are_grossed_exactly_once_end_to_end() -> None:
    """The card is the only residential one that declares vat_rate=0.06, so
    it is the only one where apply_vat is not a no-op. The extractor used to
    bake the 6% as well, billing it twice: Fluvius Antwerpen's databeheer was
    served at 17,85 x 1,06^2 = 20,06 instead of 18,92, and capacity at 55,51
    instead of 52,36, overstating a 4 kW entry by about 13,70 EUR/yr."""
    snap = _april_snap()
    a = snap.dsos["fluvius_antwerpen"]
    assert a.data_management_per_year == pytest.approx(17.85)
    assert a.capacity_eur_per_kw_year == pytest.approx(49.40)

    served = apply_vat(snap, include_vat=True).dsos["fluvius_antwerpen"]
    assert served.data_management_per_year == pytest.approx(17.85 * 1.06)
    assert served.capacity_eur_per_kw_year == pytest.approx(49.40 * 1.06)

    # A business that deducts VAT keeps the card's printed figures.
    net = apply_vat(snap, include_vat=False).dsos["fluvius_antwerpen"]
    assert net.data_management_per_year == pytest.approx(17.85)
    assert net.capacity_eur_per_kw_year == pytest.approx(49.40)


def test_dbs_subscription_is_grossed_exactly_once_end_to_end() -> None:
    """Same for the dynamic card's Abonnementskost: 5,00/month HTVA is
    stored as 60,00 and served as 63,60, not 67,42."""
    snap = _dbs_snap()
    assert snap.energy.yearly_fixed_fee == pytest.approx(60.0)
    served = apply_vat(snap, include_vat=True)
    assert served.energy.yearly_fixed_fee == pytest.approx(63.6)


def test_april_card_taxes_are_htva_with_vat_06() -> None:
    """Ecopower publishes HTVA values; vat_rate=0.06 instructs
    compute_breakdown to scale to TVAC."""
    snap = _april_snap()
    t = snap.taxes
    assert t.vat_rate == 0.06
    assert t.federal_excise == pytest.approx(0.04748)
    assert t.energy_contribution == pytest.approx(0.0019261)
    # GSC + WKK = 0.0110 + 0.00392 = 0.01492.
    assert t.flanders_renewables == pytest.approx(0.01492)
    # The card prints "Bijdrage Energiefonds 0,006 euro/maand 10,07 euro/maand":
    # 0,00 for a domiciled residential customer, then a SUPERSCRIPT footnote
    # marker, then the non-residential column. The marker is the footnote's
    # number, so reading it as a decimal made the levy drift card to card
    # (0,004 / 0,005 / 0,006 across the fixtures) instead of staying 0.
    assert t.energy_fund_eur_per_month == pytest.approx(0.0)
    # Wallonia / Brussels surcharges stay 0: Ecopower is Flanders-only.
    assert t.wallonia_renewables == 0.0
    assert t.brussels_renewables == 0.0


def test_july_card_splits_the_credit_fixed_and_spp() -> None:
    """From July 2026 the credit is half fixed and half indexed: "VAST 50% x
    0,02 euro / VARIABEL +50% x 0,04638137 euro deze waarde volgt de formule
    0,9 x 0,06264597 [EPEX SPP 2] - 0,01", footnote 2 naming the index as "het
    werkelijke SPP gewogen gemiddelde van de Day Ahead EPEX ... voor de maand
    juli".

    The two halves blend into one pair: 0,50 x 0,02 + 0,50 x (0,9 SPP - 0,01)
    = 0,45 SPP + 0,005. No unit conversion, because this card's index is
    already EUR/kWh - unlike the dynamic sibling, which prints EUR/MWh.
    """
    snap = parse_snapshot(
        fixture_text("ecopower_burgerstroom_jul.pdf", layout=True), "t://x", "2026-07"
    )
    inj = snap.injection
    assert inj is not None
    assert inj.factor == pytest.approx(0.45)
    assert inj.base == pytest.approx(0.005)
    assert inj.spp_indexed is True
    # "De terugleververgoeding kan nooit negatief zijn." - on this card only.
    assert inj.floor_at_zero is True
    # Round-trips to the card's own printed figure at its own index.
    assert inj.factor is not None and inj.base is not None
    assert inj.factor * 0.06264597 + inj.base == pytest.approx(0.0332, abs=1e-4)
    assert inj.current == pytest.approx(0.0332)


def test_the_pre_july_and_split_cards_keep_a_flat_credit() -> None:
    """Two separate reasons not to surface coefficients.

    Feb/Apr/May are 100% fixed at 0,020 and the May card says the change is
    still ahead: "Vanaf 1 juli 2026 wordt de prijs van de terugleververgoeding
    50% variabel." The June card prints the formula but pins the credit,
    "OPGELET t.e.m. 30 juni is de terugleververgoeding 0,020 euro/kWh en 100%
    vast", and its own index is a twelve-month VNR forecast rather than a
    settled month - it must never be surfaced as one.

    This matters beyond today: fetch_for_month re-parses each past month, so a
    year-to-date walk crosses all of these.
    """
    for fixture in (
        "ecopower_burgerstroom_feb.pdf",
        "ecopower_burgerstroom_apr.pdf",
        "ecopower_burgerstroom_may.pdf",
        "ecopower_burgerstroom_jun_split.pdf",
    ):
        snap = parse_snapshot(fixture_text(fixture, layout=True), "t://x", "2026-01")
        inj = snap.injection
        assert inj is not None, fixture
        assert inj.current == pytest.approx(0.02), fixture
        assert inj.factor is None, fixture
        assert inj.spp_indexed is False, fixture
        assert inj.floor_at_zero is False, fixture


def test_april_card_injection_is_positive_credit() -> None:
    """The terugleververgoeding is a feed-in credit the customer
    receives. The card prints it as a negative cost
    ('Terugleververgoeding (digitale meter): -0,0200 euro/kWh'); the
    parser negates that so ``current`` is the positive +0.02 credit."""
    snap = _april_snap()
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.02)


def _split_snap() -> SupplierSnapshot:
    return parse_snapshot(
        _text("ecopower_burgerstroom_jun_split.pdf"),
        "test://ecopower-split",
        "juni 2026",
    )


def test_split_layout_card_parses_energy_and_injection() -> None:
    """Mid-2026 cards moved the resolved energy and injection rates onto
    the line below their label (the 50/50-split layout, previewed on the
    June estimation card). Energy is the blended 50/50 rate (0,1378
    euro/kWh). Injection is still 100% fixed until 30 June, and the card
    says so explicitly ("OPGELET t.e.m. 30 juni is de terugleververgoeding
    0,020 euro/kWh en 100% vast"); the parser must credit that fixed
    0,020 rather than the 0,0329 variable-formula value printed on the
    line below the label, which only applies once injection goes variable."""
    snap = _split_snap()
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1378)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.020)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_energy_regex_ignores_same_line_injection_in_split_layout() -> None:
    """Split-layout energy (resolved value on the line below the label)
    together with a same-line injection value must not bind the energy rate
    to the injection figure. The unanchored 'Groene burgerstroom' pattern
    also matched the 'Injectie Groene Burgerstroom ... euro/kWh' line and
    won before the split fallback ran, pricing energy ~7x too low."""
    text = (
        "Afname Groene Burgerstroom (50% vast aan 0,17 euro + 50% variabel "
        "aan 0,10558785 euro)\n"
        "0,1378 euro/kWh\n"
        "Injectie Groene Burgerstroom (terugleververgoeding)2 -0,0200 euro/kWh\n"
    )
    energy = _extract_energy(text)
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.1378)


@pytest.mark.parametrize(
    "sign",
    ["-", "‐", "‑", "‒", "–", "—", "−"],
)
def test_injection_normalises_every_minus_glyph(sign: str) -> None:
    """The injection regex admits every SIGN_CHARS minus glyph, so the value
    normalisation must strip all of them. U+2010 and U+2011 slipped past the
    hand-rolled variant list and reached to_float unnormalised, raising
    ValueError and crashing the refresh."""
    text = (
        f"Injectie Groene Burgerstroom (terugleververgoeding)2 {sign}0,0200 euro/kWh\n"
    )
    inj = _extract_injection(text)
    assert inj is not None
    assert inj.current == pytest.approx(0.02)


def test_energy_regex_tolerates_a_bullet_prefix() -> None:
    """A re-render that prefixes the consumption line with a bullet must still
    parse. The line anchor allows a leading run of punctuation but cannot
    consume the leading word of "Injectie", so the injection line on the next
    line stays excluded and the energy rate binds to the bulleted line."""
    text = (
        "• Afname Groene burgerstroom (50% vast aan 0,17 euro) 0,1341 euro/kWh\n"
        "Injectie Groene Burgerstroom (terugleververgoeding)2 -0,0200 euro/kWh\n"
    )
    energy = _extract_energy(text)
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.1341)


def _july_snap() -> SupplierSnapshot:
    return parse_snapshot(
        _text("ecopower_burgerstroom_jul.pdf"),
        "test://ecopower-jul",
        "juli 2026",
    )


def test_variabel_layout_card_parses_energy_and_injection() -> None:
    """The July 2026 card broke the 50/50 split onto its own VAST and
    VARIABEL lines, with the resolved rate trailing the VARIABEL half
    instead of sitting on the label line or the one below it. Both the
    same-line and next-line regexes missed: energy raised and took the
    whole supplier offline, while injection quietly returned None, which
    costs a solar user their entire feed-in credit without any error."""
    snap = _july_snap()
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1422)
    assert snap.injection is not None
    # Injection went 50% variable from 1 July, so the resolved -0,0332
    # printed as a negative cost is credited as +0.0332.
    assert snap.injection.current == pytest.approx(0.0332)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_variabel_layout_does_not_capture_the_wkk_levy() -> None:
    """The VARIABEL fallback must anchor on the literal VAST / VARIABEL
    rows, not merely skip a line. A looser 'label, then one or two lines'
    pattern matched 'Kost WKK 0,00392 euro/kWh' two lines under the label
    on the same-line cards, which would bill the cogeneration levy as the
    commodity rate the moment the same-line regex missed."""
    for fixture, expected in (
        ("ecopower_burgerstroom_feb.pdf", 0.1287),
        ("ecopower_burgerstroom_apr.pdf", 0.1274),
        ("ecopower_burgerstroom_may.pdf", 0.1341),
        ("ecopower_burgerstroom_jun_split.pdf", 0.1378),
    ):
        energy = _extract_energy(_text(fixture))
        assert isinstance(energy, VariableRates)
        assert energy.current == pytest.approx(expected)


def test_stale_fixed_injection_note_is_ignored_on_a_later_card() -> None:
    """The '100% vast' note declares its own expiry (t.e.m. 30 juni). If a
    later month's card still carries the stale note while already printing
    the variable formula, the note must NOT win -- the parser falls back
    to the variable value. Relabel the June split card as a July card to
    simulate the carried-over note."""
    text = _text("ecopower_burgerstroom_jun_split.pdf").replace(
        "Tariefkaart juni 2026", "Tariefkaart juli 2026"
    )
    snap = parse_snapshot(text, "test://ecopower-stale", "juli 2026")
    assert snap.injection is not None
    # July is past the note's 30 June expiry, so the variable-formula
    # value (0,0329) is credited instead of the stale fixed 0,020.
    assert snap.injection.current == pytest.approx(0.0329)


@pytest.mark.parametrize(
    ("card", "expiry", "in_effect"),
    [
        ("december 2026", "31 januari", True),
        ("januari 2027", "31 december", False),
        ("juni 2026", "30 juni", True),
        ("juli 2026", "30 juni", False),
    ],
)
def test_fixed_injection_note_expiry_crosses_the_year_end(
    card: str, expiry: str, in_effect: bool
) -> None:
    """The note names no year. A December card's "t.e.m. 31 januari" runs
    into the next January and a January card's "t.e.m. 31 december" is the
    past one, so the expiry is read as the one nearest the card's month."""
    text = (
        f"Tariefkaart {card}\n"
        f"OPGELET t.e.m. {expiry} is de terugleververgoeding 0,020 euro/kWh "
        "en 100% vast\n"
    )
    assert _fixed_note_in_effect(text) is in_effect


def test_may_card_injection_label_is_matched() -> None:
    """Issue #31: the May 2026 card renamed the injection row from
    'Terugleververgoeding (digitale meter)' to
    'Injectie Groene Burgerstroom (terugleververgoeding)', which the
    old regex missed, so the injection price went unavailable. The
    value is the card's printed figure (sign corrected separately)."""
    snap = _may_snap()
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.02)


def test_april_card_publication_and_supplier_metadata() -> None:
    snap = _april_snap()
    assert snap.supplier == "ecopower"
    assert snap.contract == "ecopower_burgerstroom"
    assert snap.publication_label == "april 2026"


# ---- Dynamische burgerstroom (dynamic) -----------------------------------------


def _dbs_snap() -> SupplierSnapshot:
    return parse_dbs_snapshot(
        _text("ecopower_dynamische_burgerstroom_jan.pdf"),
        "test://ecopower-dbs",
        "2026-01",
    )


def test_dbs_card_energy_is_dynamic_formula_htva() -> None:
    """The card prints 'elk kwartier 0,00102 × EPEX DA +0,004 euro/kWh'.
    EPEX DA is in EUR/MWh, so the factor scales by 1000 to act on the
    EUR/kWh spot (1,02). The base (0,004) and factor stay HTVA --
    vat_rate=0.06 scales the energy to TVAC in the pricing engine."""
    snap = _dbs_snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.02)
    assert snap.energy.base == pytest.approx(0.004)
    assert snap.energy.quarter_hourly is True


def test_dbs_card_subscription_fee_is_vat_inclusive_annual() -> None:
    """Abonnementskost 5,00 euro/maand HTVA -> the 12-month total, still
    HTVA: _resolve.apply_vat grosses every flat annual fee once per entry."""
    snap = _dbs_snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(60.0)


def test_dbs_card_injection_is_dynamic_formula() -> None:
    """Injection 'Terugleververgoeding elk kwartier 0,00098 × EPEX DA -
    0,015 euro/kWh' -> factor 0.98, base -0.015. The base is negative
    (the credit drops below zero at low spot), and injection is stored
    unscaled (residential injection is VAT-exempt)."""
    snap = _dbs_snap()
    assert isinstance(snap.injection, InjectionRates)
    assert snap.injection.current is None
    assert snap.injection.factor == pytest.approx(0.98)
    assert snap.injection.base == pytest.approx(-0.015)


def test_a_dbs_card_settled_per_hour_is_stored_as_the_hourly_product() -> None:
    """Up to September 2025 the card said "elk uur": the product settled on
    the hourly EPEX DA price until the day-ahead market moved to
    quarter-hours. Both formulas required "elk kwartier", so the archive could
    not store that month, and the feed-in formula alone would have dropped
    out without a word. Same coefficients, on the hourly grid."""
    snap = parse_dbs_snapshot(
        _text("ecopower_dynamische_burgerstroom_2025-09.pdf"),
        "test://ecopower-dbs",
        "2025-09",
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is False
    assert snap.energy.factor == pytest.approx(1.02)
    assert snap.energy.base == pytest.approx(0.004)
    assert snap.energy.yearly_fixed_fee == pytest.approx(60.0)
    assert isinstance(snap.injection, InjectionRates)
    assert snap.injection.factor == pytest.approx(0.98)
    assert snap.injection.base == pytest.approx(-0.015)
    assert len(snap.dsos) == 8


def test_dbs_card_dsos_cover_all_eight_fluvius_subareas() -> None:
    """The narrower dynamic card wraps 'Fluvius Midden-Vlaanderen' across
    its data row; the label-stitch must keep all eight sub-areas."""
    snap = _dbs_snap()
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_dbs_card_dso_row_columns_for_antwerpen() -> None:
    """The dynamic row layout (databeheer | capacity | enkelvoudig |
    uitsluitend-nacht | injectietarief) parses the same four columns the
    gbs parser keeps; the trailing injection network tariff is ignored."""
    snap = _dbs_snap()
    a = snap.dsos["fluvius_antwerpen"]
    # Stored as printed; apply_vat grosses both once per entry.
    assert a.data_management_per_year == pytest.approx(17.85)
    assert a.capacity_eur_per_kw_year == pytest.approx(49.40)
    assert a.distribution_single == pytest.approx(0.0505027)
    assert a.distribution_exclusive_night == pytest.approx(0.0454058)
    assert a.transport == 0.0


def test_dbs_card_wrapped_midden_vlaanderen_row_parses() -> None:
    """The stitched 'Fluvius Midden-Vlaanderen' row keeps its real rates
    rather than dropping the sub-area or mis-aligning a neighbour's."""
    snap = _dbs_snap()
    mv = snap.dsos["fluvius_intergem"]
    assert mv.distribution_single == pytest.approx(0.0498061)
    # 50.12 EUR/kW/yr as printed; apply_vat grosses it per entry.
    assert mv.capacity_eur_per_kw_year == pytest.approx(50.12)


def test_dbs_card_taxes_are_htva_with_vat_06() -> None:
    snap = _dbs_snap()
    t = snap.taxes
    assert t.vat_rate == 0.06
    assert t.federal_excise == pytest.approx(0.04748)
    assert t.energy_contribution == pytest.approx(0.0019261)
    # GSC + WKK = 0.0110 + 0.00392 = 0.01492.
    assert t.flanders_renewables == pytest.approx(0.01492)


def test_the_november_2026_dbs_card_reads_the_flattened_excise() -> None:
    """From November 2026 the card prints the household excise as one rate
    over three rows, the first "tussen 0 en 20.000 kWh: 0,0422 euro/kWh",
    where August's started "tussen 0 en 3.000 kWh". The pattern pinned to the
    3.000 bound refused the card, so entries kept August's."""
    snap = parse_dbs_snapshot(
        _text("ecopower_dynamische_burgerstroom_nov.pdf"),
        "test://ecopower-dbs",
        "2026-11",
    )
    t = snap.taxes
    assert t.federal_excise == pytest.approx(0.0422)
    # Every row carries the same rate, so there is no table to blend.
    assert t.federal_excise_bands is None
    assert t.energy_contribution == pytest.approx(0.0)
    assert t.flanders_renewables == pytest.approx(0.01492)
    assert t.vat_rate == 0.06
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.02)
    assert snap.energy.base == pytest.approx(0.004)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_the_november_2026_card_without_the_energy_contribution_row() -> None:
    """The November 2026 gbs card no longer prints "Bijdrage op de energie",
    folded into the excise since August 2026. Requiring the row refused the
    card ("could not parse Ecopower federal tax block")."""
    text = _text("ecopower_burgerstroom_nov.pdf")
    assert "Bijdrage op de energie" not in text
    snap = parse_snapshot(text, "test://ecopower-nov", "2026-11")
    t = snap.taxes
    assert t.energy_contribution == 0.0
    assert t.federal_excise == pytest.approx(0.0422)
    assert t.federal_excise_bands is None
    assert t.flanders_renewables == pytest.approx(0.01492)
    assert t.vat_rate == 0.06
    assert isinstance(snap.energy, VariableRates)
    # 0,5 x 0,23779468 [EPEX RLP] + 0,5 x 0,17 = 0,2039, as printed.
    assert snap.energy.current == pytest.approx(0.2039)
    assert snap.energy.formula_factor == pytest.approx(0.5)
    assert snap.energy.formula_base == pytest.approx(0.085)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    # The excise row is still required.
    with pytest.raises(ExtractorError, match="federal tax block"):
        parse_snapshot(
            text.replace("Bijzondere accijns", "XXX"), "test://ecopower-nov", "2026-11"
        )


def test_dbs_card_supplier_and_contract_metadata() -> None:
    snap = _dbs_snap()
    assert snap.supplier == "ecopower"
    assert snap.contract == "ecopower_dynamische_burgerstroom"
    assert snap.publication_label == "2026-01"


# ---- fetch_for_month -----------------------------------------------------------


_LISTING_HTML = """
<a href="https://cdn.nimbu.io/202601_gbs_tariefkaart.pdf">January</a>
<a href="https://cdn.nimbu.io/202602_gbs_tariefkaart.pdf">February</a>
<a href="https://cdn.nimbu.io/202603_gbs_tariefkaart.pdf">March</a>
<a href="https://cdn.nimbu.io/202604_gbs_tariefkaart.pdf">April</a>
<a href="https://cdn.nimbu.io/202605_gbs_inschatting_tariefkaart_ecopower.pdf">May preview</a>
"""


def test_fetch_for_month_returns_snapshot_when_listing_has_url() -> None:
    """The Feb-2026 fixture parses cleanly and the listing URL with
    matching YYYYMM prefix is what fetch_for_month must surface."""
    text = _text("ecopower_burgerstroom_feb.pdf")
    with patch(
        "custom_components.be_electricity_prices.providers.ecopower.fetch_pdf_text_layout",
        new=AsyncMock(return_value=text),
    ):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
                "ecopower_burgerstroom",
                "flanders",
                date(2026, 2, 1),
            )
        )
    assert snap is not None
    assert snap.publication_label == "2026-02"
    assert isinstance(snap.energy, VariableRates)


def _july_for_month(text: str) -> SupplierSnapshot | None:
    listing = '<a href="https://cdn.nimbu.io/202607_gbs_tariefkaart.pdf">July</a>'
    with patch(
        "custom_components.be_electricity_prices.providers.ecopower.fetch_pdf_text_layout",
        new=AsyncMock(return_value=text),
    ):
        return asyncio.run(
            fetch_for_month(
                make_text_session(listing),  # type: ignore[arg-type]
                "ecopower_burgerstroom",
                "flanders",
                date(2026, 7, 1),
            )
        )


def test_a_closed_month_settles_the_credit_on_the_spp_its_card_prints() -> None:
    """The definitive card is published once its month has ended and prints
    that month's settled SPP: "0,9 x 0,06264597 [EPEX SPP 2]", footnote 2
    naming July. The engine's own hourly mean runs above it."""
    snap = _july_for_month(fixture_text("ecopower_burgerstroom_jul.pdf", layout=True))
    assert snap is not None and not snap.provisional
    inj = snap.injection
    assert inj is not None
    assert inj.index_realised == pytest.approx(0.06264597)
    assert inj.current == pytest.approx(0.45 * 0.06264597 + 0.005)


def test_the_live_card_leaves_its_index_to_the_running_month() -> None:
    """fetch() serves last month's card for the running month, whose own
    index is not that one."""
    snap = parse_snapshot(
        fixture_text("ecopower_burgerstroom_jul.pdf", layout=True), "t://x", "2026-07"
    )
    assert snap.injection is not None
    assert snap.injection.index_realised is None
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.index_realised is None


@pytest.mark.parametrize(
    ("name", "index"),
    [
        ("ecopower_burgerstroom_feb.pdf", 0.08744530),
        ("ecopower_burgerstroom_apr.pdf", 0.08472117),
        ("ecopower_burgerstroom_may.pdf", 0.09810780),
        ("ecopower_burgerstroom_jun_split.pdf", 0.10558785),
        ("ecopower_burgerstroom_jul.pdf", 0.11444616),
    ],
)
def test_the_energy_price_is_indexed_on_the_delivery_month(
    name: str, index: float
) -> None:
    """ "50% vast aan 0,17 euro + 50% variabel aan <index>": half the price is
    the RLP-weighted EPEX mean of the card's own month, and the card served
    while a month runs is last month's. The formula reproduces the rate each
    card prints at the index it prints."""
    energy = parse_snapshot(fixture_text(name, layout=True), "t://x", "x").energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    assert energy.rlp_blend == "columns"
    factor, base = energy.formula_factor, energy.formula_base
    assert factor is not None and base is not None
    assert (factor, base) == pytest.approx((0.5, 0.085))
    assert factor * index + base == pytest.approx(energy.current, abs=5e-5)


def test_a_closed_month_settles_the_energy_on_the_rlp_its_card_prints() -> None:
    snap = _july_for_month(fixture_text("ecopower_burgerstroom_jul.pdf", layout=True))
    assert snap is not None and not snap.provisional
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.index_realised == pytest.approx(0.11444616)
    assert snap.energy.current == pytest.approx(0.085 + 0.5 * 0.11444616)


def test_a_card_resolved_on_an_estimate_settles_nothing() -> None:
    """The early June 2026 card resolved its rate on the regulator's yearly
    estimate ("Dit is de inschatting die de VNR maandelijks maakt"), not on
    June's settled index."""
    text = fixture_text("ecopower_burgerstroom_jun_split.pdf", layout=True)
    snap = ecopower._settled(
        parse_snapshot(text, "t://x", "2026-06"), text, date(2026, 6, 1)
    )
    assert snap.provisional
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.index_realised is None


def test_groene_burgerstroom_is_flagged_month_indexed() -> None:
    contracts = {c.id: c for c in ecopower.EXTRACTOR.contracts}
    assert contracts["ecopower_burgerstroom"].month_indexed_energy
    assert not contracts["ecopower_dynamische_burgerstroom"].month_indexed_energy


def test_a_card_that_does_not_name_its_index_month_is_asked_again() -> None:
    text = fixture_text("ecopower_burgerstroom_jul.pdf", layout=True)
    footnote = (
        "SPP gewogen gemiddelde van de Day Ahead EPEX (EPEX DA) voor de maand juli"
    )
    assert footnote in text
    snap = _july_for_month(text.replace(footnote, "SPP gewogen gemiddelde"))
    assert snap is not None and snap.provisional
    assert snap.injection is not None
    assert snap.injection.index_realised is None


# The unit a card states after the figures of its formulas.


def _restate(name: str, old: str, new: str) -> tuple[str, str]:
    """The card as printed, and the same card with ``old`` reading ``new``."""
    text = _text(name)
    assert text.count(old) == 1, old
    return text, text.replace(old, new)


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        # The fixed price and the index of the VAST / VARIABEL cards.
        ("ecopower_burgerstroom_jul.pdf", "× 0,17 euro\n", "× 0,17 eurocent\n"),
        ("ecopower_burgerstroom_jul.pdf", "0,11444616 euro ", "0,11444616 euro/MWh "),
        # The index of the bracket cards, past its footnote mark, and dropped.
        ("ecopower_burgerstroom_may.pdf", "0,09810780 1 euro)", "0,09810780 1 c€)"),
        ("ecopower_burgerstroom_may.pdf", "0,09810780 1 euro)", "0,09810780 1)"),
    ],
)
def test_an_energy_formula_in_another_unit_bills_the_printed_rate(
    name: str, old: str, new: str
) -> None:
    """Each figure of the burgerstroom formula is followed by "euro" on every
    card. A card stating another unit, or none, is not read on the old scale:
    the formula is left out and the rate the card prints bills, as when the
    formula does not read at all, and no index settles a month."""
    text, restated = _restate(name, old, new)
    energy = _extract_energy(text)
    assert isinstance(energy, VariableRates)
    assert (energy.formula_factor, energy.formula_base) == pytest.approx((0.5, 0.085))
    assert energy.month_indexed
    assert _ecopower_cards.printed_rlp_index(text) is not None
    kept = _extract_energy(restated)
    assert isinstance(kept, VariableRates)
    assert kept.current == pytest.approx(energy.current)
    assert kept.formula_factor is None and kept.formula_base is None
    assert not kept.month_indexed
    assert _ecopower_cards.printed_rlp_index(restated) is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # The units the card prints after the fixed and the variable values.
        ("× 0,02 euro\n", "× 0,02 eurocent\n"),
        ("0,04638137 euro ", "0,04638137 eurocent "),
        # The SPP formula's base, multiplier and index, ten times out.
        ("[EPEX SPP 2] - 0,01.", "[EPEX SPP 2] - 0,1."),
        ("formule 0,9 ×", "formule 9 ×"),
        ("× 0,06264597 [EPEX", "× 0,6264597 [EPEX"),
    ],
)
def test_a_feed_in_formula_on_another_scale_keeps_the_printed_credit(
    old: str, new: str
) -> None:
    """The July card prints "euro" after both halves' values and the variable
    one's value is what its SPP formula gives at the index printed in it: "0,9
    x 0,06264597 [EPEX SPP 2] - 0,01" is 0,04638137. A card breaking either
    keeps its printed credit and no formula, as one whose formula does not
    read."""
    text, restated = _restate("ecopower_burgerstroom_jul.pdf", old, new)
    inj = _extract_injection(text)
    assert inj is not None and inj.spp_indexed
    assert (inj.factor, inj.base) == pytest.approx((0.45, 0.005))
    kept = _extract_injection(restated)
    assert kept is not None
    assert kept.current == pytest.approx(0.0332)
    assert kept.factor is None and kept.base is None
    assert not kept.spp_indexed


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        # 0,9 x 0,06264597 - 0,01 is 0,046381373: 1,7e-8 off, then 2,7e-8.
        ("0,04638139", True),
        ("0,04638140", False),
    ],
)
def test_the_spp_formula_is_held_to_the_rounding_of_its_figures(
    value: str, kept: bool
) -> None:
    """Printed to eight decimals, the formula lands within 9e-9 of the value
    on every card and is allowed 2e-8."""
    text = _restate(
        "ecopower_burgerstroom_jul.pdf", "0,04638137 euro ", f"{value} euro "
    )[1]
    inj = _extract_injection(text)
    assert inj is not None
    assert inj.spp_indexed is kept


@pytest.mark.parametrize(
    ("value", "index", "credit"),
    [
        # 0,9 x 0,01120003 - 0,01 is 0,000080027, printed to eight decimals.
        ("0,00008003", "0,01120003", "0,0100"),
        # 0,9 x 0,01000003 - 0,01 is -0,000999973, under zero.
        ("-0,00099997", "0,01000003", "0,0095"),
    ],
)
def test_a_variable_half_near_or_under_zero_is_held_to_its_rounding(
    value: str, index: str, credit: str
) -> None:
    """Under an SPP index of 11,1 EUR/MWh the variable half of the credit goes
    below zero. Printed to eight decimals, a value near zero is out by more
    than any share of it, so the formula is held to that rounding and the
    value read with its sign; a base ten times out is still refused."""
    old = (
        "× 0,04638137 euro deze waarde volgt de formule 0,9 × 0,06264597 "
        "[EPEX SPP 2] - 0,01. -0,0332 euro/kWh"
    )
    new = (
        f"× {value} euro deze waarde volgt de formule 0,9 × {index} "
        f"[EPEX SPP 2] - 0,01. -{credit} euro/kWh"
    )
    text = _restate("ecopower_burgerstroom_jul.pdf", old, new)[1]
    inj = _extract_injection(text)
    assert inj is not None and inj.spp_indexed
    assert (inj.factor, inj.base) == pytest.approx((0.45, 0.005))
    assert inj.current == pytest.approx(float(credit.replace(",", ".")))
    slipped = _extract_injection(text.replace("] - 0,01.", "] - 0,1."))
    assert slipped is not None and slipped.factor is None


@pytest.mark.parametrize(
    "new", ["(uitgedrukt in euro/kWh)", "(uitgedrukt in c€/kWh)", "(in euro/MWh)"]
)
def test_a_dynamic_card_stating_epex_da_in_another_unit_is_refused(new: str) -> None:
    """The dynamic formula leaves EPEX DA's unit to page 2, "(uitgedrukt in
    euro/MWh)", which is what scales its factor by 1000. A card stating
    another unit, or none, is refused, as one whose formula does not read."""
    text, restated = _restate(
        "ecopower_dynamische_burgerstroom_jan.pdf", "(uitgedrukt in euro/MWh)", new
    )
    snap = parse_dbs_snapshot(text, "t://x", "2026-01")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.02)
    with pytest.raises(ExtractorError, match="EPEX DA"):
        parse_dbs_snapshot(restated, "t://x", "2026-01")


@pytest.mark.parametrize(
    "new", ["(uitgedrukt in euro/kWh)", "(uitgedrukt in c€/kWh)", "(in euro/MWh)"]
)
def test_a_dynamic_credit_with_epex_da_in_another_unit_is_refused(new: str) -> None:
    """The feed-in formula multiplies the same EPEX DA as the consumption one,
    and the card is refused when it does not read."""
    text, restated = _restate(
        "ecopower_dynamische_burgerstroom_jan.pdf", "(uitgedrukt in euro/MWh)", new
    )
    inj = ecopower._extract_dbs_injection(text)
    assert (inj.factor, inj.base) == pytest.approx((0.98, -0.015))
    with pytest.raises(ExtractorError, match="dynamic feed-in formula not found"):
        ecopower._extract_dbs_injection(restated)


def test_fetch_for_month_skips_inschatting_preview() -> None:
    """The next-month preview (gbs_inschatting) is on the listing but
    is not a billable card. fetch_for_month must not return it as the
    historical snapshot for any month."""
    snap = asyncio.run(
        fetch_for_month(
            make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
            "ecopower_burgerstroom",
            "flanders",
            date(2026, 5, 1),
        )
    )
    assert snap is None


def test_fetch_for_month_returns_none_when_listing_has_no_match() -> None:
    """Months Ecopower doesn't carry on the listing return None so the
    coordinator falls back to the proxy. Ecopower keeps only the last
    few months around."""
    snap = asyncio.run(
        fetch_for_month(
            make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
            "ecopower_burgerstroom",
            "flanders",
            date(2024, 6, 1),
        )
    )
    assert snap is None


def test_fetch_for_month_unknown_contract_returns_none() -> None:
    snap = asyncio.run(
        fetch_for_month(
            make_text_session(_LISTING_HTML),  # type: ignore[arg-type]
            "ecopower_zakelijk",
            "flanders",
            date(2026, 2, 1),
        )
    )
    assert snap is None


_DBS_LISTING_HTML = """
<a href="https://cdn.nimbu.io/202406_dbs_tariefkaart_ecopower.pdf">2024-06</a>
<a href="https://cdn.nimbu.io/202501b_dbs_tariefkaart.pdf">2025-01</a>
<a href="https://cdn.nimbu.io/202510_dbs_tariefkaart.pdf">2025-10</a>
<a href="https://cdn.nimbu.io/202601_dbs_tariefkaart.pdf">2026-01</a>
"""


def test_dbs_fetch_for_month_picks_card_in_effect() -> None:
    """Dynamic cards don't rotate monthly. For Nov 2025 the card in
    effect is the Oct 2025 one (202510), not the Jan 2026 card published
    later, so a year-boundary rate change is billed to the right months."""
    text = _text("ecopower_dynamische_burgerstroom_jan.pdf")
    with patch(
        "custom_components.be_electricity_prices.providers.ecopower.fetch_pdf_text_layout",
        new=AsyncMock(return_value=text),
    ):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(_DBS_LISTING_HTML),  # type: ignore[arg-type]
                "ecopower_dynamische_burgerstroom",
                "flanders",
                date(2025, 11, 1),
            )
        )
    assert snap is not None
    assert snap.contract == "ecopower_dynamische_burgerstroom"
    assert snap.publication_label == "2025-10"


def test_dbs_fetch_for_month_returns_none_before_first_card() -> None:
    """Months before the earliest published dynamic card return None so
    the coordinator falls back to the proxy snapshot."""
    snap = asyncio.run(
        fetch_for_month(
            make_text_session(_DBS_LISTING_HTML),  # type: ignore[arg-type]
            "ecopower_dynamische_burgerstroom",
            "flanders",
            date(2024, 1, 1),
        )
    )
    assert snap is None


def test_dbs_fetch_for_month_returns_none_on_an_unreadable_card() -> None:
    """A dynamic card that does not parse is a month without a card, as on
    the Groene Burgerstroom path, not an error that escapes the month cache
    and is refetched every time the failure expires."""
    text = _text("ecopower_dynamische_burgerstroom_jan.pdf").replace("Fluvius", "")
    with patch(
        "custom_components.be_electricity_prices.providers.ecopower.fetch_pdf_text_layout",
        new=AsyncMock(return_value=text),
    ):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(_DBS_LISTING_HTML),  # type: ignore[arg-type]
                "ecopower_dynamische_burgerstroom",
                "flanders",
                date(2026, 2, 1),
            )
        )
    assert snap is None


_DBS_LISTING_HTML_DATED = """
<a href="https://cdn.nimbu.io/202510_dbs_tariefkaart.pdf">2025-10</a>
<a href="https://cdn.nimbu.io/202601_dbs_tariefkaart.pdf">2026-01</a>
<a href="https://cdn.nimbu.io/20260801_dbs_tariefkaart.pdf">2026-08</a>
"""


_GBS_LISTING_DATED = """
<a href="https://cdn.nimbu.io/202607_gbs_tariefkaart.pdf">July</a>
<a href="https://cdn.nimbu.io/20260715_gbs_tariefkaart.pdf">July reissue</a>
<a href="https://cdn.nimbu.io/202608_gbs_inschatting_tariefkaart_ecopower.pdf">Aug preview</a>
"""


def test_gbs_resolver_takes_the_dated_reissue_and_skips_the_preview() -> None:
    # The gbs half of the widened pattern: a month can carry both a bare
    # and a dated card, and the dated reissue is the one billing. The
    # next-month inschatting preview is still not a billable card.
    url, label = asyncio.run(
        _resolve_latest_pdf(
            make_text_session(_GBS_LISTING_DATED),  # type: ignore[arg-type]
        )
    )
    assert url.endswith("20260715_gbs_tariefkaart.pdf")
    assert label == "2026-07"


def test_gbs_fetch_for_month_prefers_the_dated_reissue() -> None:
    # docs/providers/ecopower.md states this explicitly ("take the highest
    # stamp among them"), and nothing pinned it.
    text = _text("ecopower_burgerstroom_jul.pdf")
    with patch(
        "custom_components.be_electricity_prices.providers.ecopower.fetch_pdf_text_layout",
        new=AsyncMock(return_value=text),
    ):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(_GBS_LISTING_DATED),  # type: ignore[arg-type]
                "ecopower_burgerstroom",
                "flanders",
                date(2026, 7, 1),
            )
        )
    assert snap is not None
    assert snap.source_url.endswith("20260715_gbs_tariefkaart.pdf")


def test_dbs_resolver_reads_the_dated_yyyymmdd_card() -> None:
    # Ecopower switched the dynamic card to a YYYYMMDD filename with the
    # August 2026 issue. A six-digit pattern cannot match eight digits, so
    # the resolver silently kept serving the January card, and it parsed
    # fine, so nothing failed. The month label must stay YYYY-MM.
    url, label = asyncio.run(
        _resolve_latest_dbs_pdf(
            make_text_session(_DBS_LISTING_HTML_DATED),  # type: ignore[arg-type]
        )
    )
    assert url.endswith("20260801_dbs_tariefkaart.pdf")
    assert label == "2026-08"


def test_dbs_dated_card_sorts_above_the_bare_month_form() -> None:
    # Both filename forms are live on the page at once, so they have to
    # order against each other rather than within their own shape.
    assert _card_stamp_keys("202601") == ("20260100", "202601")
    assert _card_stamp_keys("20260801") == ("20260801", "202608")
    assert _card_stamp_keys("202608") < _card_stamp_keys("20260801")
    assert _card_stamp_keys("20260801") < _card_stamp_keys("202609")


@pytest.mark.parametrize(
    ("month", "expected"),
    [
        pytest.param(date(2026, 7, 1), "2026-01", id="before-the-dated-card"),
        pytest.param(date(2026, 8, 1), "2026-08", id="the-dated-card-month"),
        pytest.param(date(2026, 9, 1), "2026-08", id="after-the-dated-card"),
    ],
)
def test_dbs_fetch_for_month_spans_both_filename_forms(
    month: date, expected: str
) -> None:
    # The archive comparison was string-vs-YYYYMM, which excluded a
    # YYYYMMDD card from its own month: "20260801" > "202608".
    text = _text("ecopower_dynamische_burgerstroom_jan.pdf")
    with patch(
        "custom_components.be_electricity_prices.providers.ecopower.fetch_pdf_text_layout",
        new=AsyncMock(return_value=text),
    ):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(_DBS_LISTING_HTML_DATED),  # type: ignore[arg-type]
                "ecopower_dynamische_burgerstroom",
                "flanders",
                month,
            )
        )
    assert snap is not None
    assert snap.publication_label == expected


# The four card links on the dynamic product page as Ecopower served it on
# 8 December 2026: the November card relinked under its first and last day.
_DBS_LISTING_HTML_RANGED = """
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/3sc3hbx/files/1796053242756/20261101-1231_dbs_tariefkaart.pdf?71qudjr=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/1slcny6/files/1785767305340/20260801_dbs_tariefkaart.pdf?q127ge0=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/kj1so6k/files/176734829989/202601_dbs_tariefkaart.pdf?74tduqb=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/vjybw50/files/1753861944456/202510_dbs_tariefkaart.pdf?lmuahla=&dl=1" target="_blank" class="btn-sm btn-secundary btn-download">Download</a>
"""
# The same page once a January 2027 card is named the same way.
_DBS_LISTING_HTML_2027 = (
    '<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/x/files/1/'
    '20270101-1231_dbs_tariefkaart.pdf?a=&dl=1">Download</a>' + _DBS_LISTING_HTML_RANGED
)


@pytest.mark.parametrize(
    ("page", "card", "label"),
    [
        pytest.param(
            _DBS_LISTING_HTML_RANGED, "20261101-1231", "2026-11", id="2026-11"
        ),
        pytest.param(_DBS_LISTING_HTML_2027, "20270101-1231", "2027-01", id="2027-01"),
    ],
)
async def test_dbs_resolver_reads_a_card_named_with_its_last_day(
    page: str, card: str, label: str
) -> None:
    # The pattern wanted the card name straight after the first day, so the
    # resolver went back to the August card, which still downloads and
    # parses, and the probe keyed on it too.
    url, got = await _resolve_latest_dbs_pdf(make_text_session(page))
    assert f"/{card}_dbs_tariefkaart.pdf?" in url
    assert got == label
    assert (
        await ecopower.probe(
            make_text_session(page), "ecopower_dynamische_burgerstroom", "flanders"
        )
        == url
    )


@pytest.mark.parametrize(
    ("page", "month", "card"),
    [
        pytest.param(
            _DBS_LISTING_HTML_RANGED, date(2026, 10, 1), "20260801", id="2026-10"
        ),
        pytest.param(
            _DBS_LISTING_HTML_RANGED, date(2026, 11, 1), "20261101-1231", id="2026-11"
        ),
        pytest.param(
            _DBS_LISTING_HTML_RANGED, date(2026, 12, 1), "20261101-1231", id="2026-12"
        ),
        pytest.param(
            _DBS_LISTING_HTML_2027,
            date(2026, 12, 1),
            "20261101-1231",
            id="2026-12-before-the-2027-card",
        ),
        pytest.param(
            _DBS_LISTING_HTML_2027, date(2027, 3, 1), "20270101-1231", id="2027-03"
        ),
    ],
)
def test_dbs_fetch_for_month_reads_a_card_named_with_its_last_day(
    page: str, month: date, card: str
) -> None:
    # Cards order by their first day, which also names their month.
    read = AsyncMock(return_value=_text("ecopower_dynamische_burgerstroom_nov.pdf"))
    with patch.object(ecopower, "fetch_pdf_text_layout", read):
        snap = asyncio.run(
            fetch_for_month(
                make_text_session(page),  # type: ignore[arg-type]
                "ecopower_dynamische_burgerstroom",
                "flanders",
                month,
            )
        )
    assert snap is not None
    (asked,) = read.await_args_list
    assert f"/{card}_dbs_tariefkaart.pdf?" in asked.args[1]
    assert snap.publication_label == f"{card[:4]}-{card[4:6]}"


async def test_discover_reads_a_family_named_with_its_last_day() -> None:
    # The relinked November card is still the dbs family, not a new product,
    # and a new family named the same way is reported rather than unseen.
    page = _DBS_LISTING_HTML_RANGED + (
        '<a href="https://cdn.nimbu.io/s/4tn7vz5/channelentries/x/files/1/'
        '20270101-1231_xyz_tariefkaart.pdf?a=&dl=1">Download</a>'
    )
    assert await ecopower.discover(make_text_session(page)) == {
        "ecopower_dbs",
        "ecopower_xyz",
    }


def test_energy_fund_marker_is_not_read_as_a_third_decimal() -> None:
    """The footnote number after the value changes between cards, so reading
    it made a fixed levy look like it moved every month."""
    for fixture in (
        "ecopower_burgerstroom_feb.pdf",
        "ecopower_burgerstroom_apr.pdf",
        "ecopower_burgerstroom_jul.pdf",
    ):
        snap = parse_snapshot(fixture_text(fixture, layout=True), "t://", "x")
        assert snap.taxes.energy_fund_eur_per_month == pytest.approx(0.0), fixture


def test_the_optional_maximumtarief_column_is_kept() -> None:
    """The 7th column slides in only on rows where Fluvius publishes a
    maximum. It was matched to keep the row aligned and then thrown away.

    Stored HTVA as printed, like every per-kWh figure on this card: 0,3276168
    here against the 0,3472738 the TVAC cards print, and apply_vat is what
    turns one into the other.
    """
    snap = parse_snapshot(
        fixture_text("ecopower_burgerstroom_apr.pdf", layout=True), "t://x", "2026-04"
    )
    imewo = snap.dsos["fluvius_imewo"]
    assert imewo.network_ceiling_eur_per_kwh == pytest.approx(0.3276168)
    # A row without the column keeps None rather than borrowing a neighbour's.
    assert snap.dsos["fluvius_antwerpen"].network_ceiling_eur_per_kwh is None


async def test_probe_keys_on_the_card_the_fetcher_resolves() -> None:
    """The price pages send a Last-Modified that is the time of the request,
    so a header key never matched and every tick refetched the card. The key
    is the card URL the fetcher picks: stable while nothing is published, and
    None when the page cannot be read, which leaves the TTL in charge."""
    from custom_components.be_electricity_prices.providers.ecopower import probe

    gbs = make_text_session(_GBS_LISTING_DATED)
    first = await probe(gbs, "ecopower_burgerstroom", "flanders")
    assert first == "https://cdn.nimbu.io/20260715_gbs_tariefkaart.pdf"
    assert await probe(gbs, "ecopower_burgerstroom", "flanders") == first
    dbs = make_text_session(_DBS_LISTING_HTML_DATED)
    assert await probe(dbs, "ecopower_dynamische_burgerstroom", "flanders") == (
        "https://cdn.nimbu.io/20260801_dbs_tariefkaart.pdf"
    )
    assert await probe(make_text_session(""), "ecopower_burgerstroom", "x") is None
    assert await probe(gbs, "unknown", "flanders") is None


def _quietly(read: Callable[[str], object]) -> Callable[[str], None]:
    """``read``, whatever it makes of the text: these cards print nothing."""

    def call(text: str) -> None:
        with contextlib.suppress(ExtractorError):
            read(text)

    return call


def _listing(read: Callable[[Any], Any]) -> Callable[[str], None]:
    """``read`` on a price page that serves ``html``, whatever it finds."""

    def call(html: str) -> None:
        with contextlib.suppress(ExtractorError):
            asyncio.run(read(make_text_session(html)))

    return call


_FEED_IN = "Injectie Groene Burgerstroom (terugleververgoeding)"


# Card text and price pages a host could serve instead, about 100,000
# characters each or more where one piece costs little, on which a pattern was
# tried again from every place it could start, split or backtrack to: digits
# after the energy and feed-in labels, blanks around a sign or a plus, a long
# digit run under a wrapped network label, excise bands over and over, labels
# repeated on one line, an unclosed SPP bracket, "digitale meter" with no
# figure after it, and listings of links with no closing quote, of schemes
# with no card name and of card names with no ".pdf" after them, and of card
# links with no closing quote across the line break between the two pages.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("read", "crafted"),
    [
        pytest.param(
            _quietly(_extract_energy),
            "Groene burgerstroom" + "," * 100_000,
            id="energy digits",
        ),
        pytest.param(
            _quietly(_extract_energy),
            "Afname Groene burgerstroom\nVAST\nVARIABEL" + "," * 100_000,
            id="variabel digits",
        ),
        pytest.param(
            _quietly(_extract_energy),
            "Afname Groene burgerstroom " * 20_000,
            id="energy labels",
        ),
        pytest.param(
            _ecopower_cards._energy_formula,
            "VAST 0%×,euro\nVARIABEL " + "\xa0" * 100_000,
            id="formula plus",
        ),
        pytest.param(
            _ecopower_cards._energy_formula,
            "VAST 1% x 1 euro " * 30_000,
            id="formula rows",
        ),
        pytest.param(
            _quietly(ecopower._extract_dbs_energy),
            "Dynamische burgerstroom elk kwartier ,×EPEXDA " + "\xa0" * 100_000,
            id="dynamic sign",
        ),
        pytest.param(
            _quietly(ecopower._extract_dbs_injection),
            "Terugleververgoeding elk kwartier ,×EPEXDA " + "\xa0" * 100_000,
            id="dynamic feed-in sign",
        ),
        pytest.param(
            _quietly(_extract_injection), _FEED_IN + "," * 100_000, id="feed-in digits"
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN + "\na" + "0" * 100_000,
            id="split digits",
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN + "\n" + " " * 100_000 + "0x",
            id="split blanks",
        ),
        pytest.param(
            _quietly(_extract_injection), _FEED_IN * 2_000, id="feed-in labels"
        ),
        pytest.param(
            _quietly(_extract_injection),
            "Terugleververgoeding (digitale meter) " * 3_000,
            id="older labels",
        ),
        pytest.param(
            _quietly(_extract_injection),
            "Terugleververgoeding " + "digitale meter " * 7_000,
            id="digitale meter",
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN
            + " -0,02 euro/kWh\nVAST 1% x 1 euro\nVARIABEL 1% formule 1 x 1 ["
            + "SPP " * 25_000,
            id="spp bracket",
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN
            + " -0,02 euro/kWh\nVAST 1% x 1 euro\nVARIABEL 1% formule 1 x 1 [SPP]"
            + "\xa0" * 100_000,
            id="spp sign",
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN
            + " -0,02 euro/kWh\nVAST 1% x 1 euro\nVARIABEL 1% x 1 "
            + "formule 1 x 1 [" * 7_000,
            id="spp formulas on a line",
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN
            + " -0,02 euro/kWh\nVAST 1% x 1 euro\nVARIABEL 1% x 1 "
            + "formule 1 x 1 [SPP " * 5_000,
            id="unclosed spp brackets",
        ),
        pytest.param(
            _quietly(_extract_injection),
            _FEED_IN
            + " -0,02 euro/kWh\nVAST 1% x 1 euro\nVARIABEL 1% x "
            + "1" * 100_000,
            id="variable value digits",
        ),
        pytest.param(
            _ecopower_cards._energy_formula,
            "VAST 50% x 0,17 euro\nVARIABEL +50% x 0,1" + "\xa0" * 100_000 + "euro RLP",
            id="blanks after a figure",
        ),
        pytest.param(
            _quietly(ecopower._extract_dbs_energy),
            "Dynamische burgerstroom elk kwartier 0,001 × EPEX DA +0,004 euro/kWh "
            + "EPEX DA notering " * 6_000,
            id="index statements",
        ),
        pytest.param(
            _ecopower_cards.printed_spp_index,
            "formule 1 x 1 [" * 7_000,
            id="spp formulas",
        ),
        pytest.param(
            _ecopower_cards.printed_spp_index,
            "formule 1 x 1 [SPP] werkelijke SPP gewogen gemiddelde " * 6_000,
            id="spp footnotes",
        ),
        pytest.param(
            _quietly(_ecopower_overlays._extract_dbs_dsos),
            "Nettarieven\nFluvius X-\n" + "0" * 100_000 + "\nHeffingen",
            id="wrapped label",
        ),
        pytest.param(
            _quietly(_ecopower_overlays._extract_taxes),
            "Bijzondere accijns " + "tussen 0 en 1 kWh " * 6_000,
            id="excise bands",
        ),
        pytest.param(
            _listing(_resolve_latest_pdf),
            "http://a/200000_gbs_tariefkaart.pdf" * 3_000,
            id="unclosed links",
        ),
        pytest.param(
            _listing(_resolve_latest_pdf), '"' + "http://a/" * 12_000, id="schemes"
        ),
        pytest.param(
            _listing(_resolve_latest_dbs_pdf),
            "http://a/200000_dbs_tariefkaart.pdf" * 3_000,
            id="unclosed dynamic links",
        ),
        pytest.param(
            _listing(_resolve_latest_dbs_pdf),
            '"http://a/x.pdf' + "/200000_dbs_tariefkaart" * 20_000 + '"',
            id="names with no pdf",
        ),
        pytest.param(
            _listing(ecopower.discover),
            "/200000_tariefkaart" * 6_000,
            id="families",
        ),
        pytest.param(
            _listing(ecopower.discover),
            "http://a/20000101-0000_dbs_tariefkaart.pdf" * 4_000,
            id="unclosed families",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[str], object], crafted: str
) -> None:
    started = time.perf_counter()
    read(crafted)
    assert time.perf_counter() - started < 2.0


def test_a_month_name_only_unicode_folds_to_is_not_a_month() -> None:
    """A long s or a dotless i matches a month name under IGNORECASE but is
    no key of the month table: the card is read as naming no month."""
    from custom_components.be_electricity_prices.providers import _ecopower_cards

    assert _ecopower_cards._fixed_note_in_effect(
        "OPGELET t.e.m. 30 juni\nTariefkaart jul\u0131 2026"
    )
    assert (
        _ecopower_cards.printed_spp_index(
            "formule 1 x 0,05 [EPEX SPP]\n"
            "werkelijke SPP gewogen gemiddelde voor de maand augu\u017ftu\u017f"
        )
        is None
    )
