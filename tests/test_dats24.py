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

"""Fixture-based tests for the DATS 24 extractor."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import date, datetime
from typing import Any, cast
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices.const import FLUVIUS_KEYS
from custom_components.be_electricity_prices.providers._rates import VariableRates
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.dats24 import (
    _card_url,
    fetch,
    parse_snapshot,
)
from tests import fixture_text


def _text() -> str:
    return fixture_text("dats24_groen_variabel_apr.pdf", layout=True)


def _snap(region: str) -> SupplierSnapshot:
    return parse_snapshot(_text(), "test://dats24", region)


def test_missing_wallonia_levies_are_fatal() -> None:
    # CV and the Walloon connection fee are mandatory c€/kWh charges; a
    # miss must raise rather than silently zero them.
    text = _text().replace("Waals Gewest: CV", "XXX")
    with pytest.raises(ExtractorError, match="Wallonia"):
        parse_snapshot(text, "test://dats24", "wallonia")


def test_missing_single_flanders_renewable_is_fatal() -> None:
    # GSC and WKC are both mandatory and always printed together; a single
    # miss (here the dominant GSC half) must raise rather than silently
    # substituting 0 and under-billing ~1.2 c€/kWh.
    text = _text().replace("Vlaams Gewest: GSC", "XXX")
    with pytest.raises(ExtractorError, match="GSC/WKC"):
        parse_snapshot(text, "test://dats24", "flanders")


def test_missing_yearly_fee_is_fatal() -> None:
    # The yearly standing charge is mandatory on every DATS 24 card; a
    # miss must raise rather than silently bill a zero base fee.
    text = _text().replace("VASTE VERGOEDING", "XXX")
    with pytest.raises(ExtractorError, match="yearly fixed fee"):
        parse_snapshot(text, "test://dats24", "flanders")


def test_april_card_publication_metadata() -> None:
    snap = _snap("flanders")
    assert snap.supplier == "dats24"
    assert snap.contract == "dats24_groen_variabel"
    assert snap.publication_label == "april 2026"
    # The card prints an explicit "GELDIG VAN 1 APRIL 2026 T.E.M 30 APRIL
    # 2026" header that parse_valid_until catches.
    assert snap.valid_until == date(2026, 4, 30)


def test_april_card_energy_uses_indicative_tvac_values() -> None:
    """The card prints "Afname1 12,18 13,48 10,97 10,97": the previous
    month's BE_spotRLP fed through the contract formula, 6% VAT included.
    They stay the rates billed without a key to re-price the month."""
    snap = _snap("flanders")
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1218)
    assert snap.energy.peak == pytest.approx(0.1348)
    assert snap.energy.offpeak == pytest.approx(0.1097)
    assert snap.energy.exclusive_night == pytest.approx(0.1097)
    # Vaste vergoeding 38,50 EUR/yr (residential base subscription).
    assert snap.energy.yearly_fixed_fee == pytest.approx(38.50)


def test_the_formulas_reproduce_the_card_and_re_price_the_delivery_month() -> None:
    """The contract is indexed monthly on BE_spotRLP and the card prints its
    rates at the previous month's (March, 97,64 EUR/MWh). Each register's
    formula has to give back the card's own price at that index, and with a
    key the month delivered is billed on its own index instead."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import (
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh

    snap = _snap("flanders")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    march = 0.09764
    for factor, base, printed in (
        (energy.formula_factor, energy.formula_base, energy.current),
        (energy.formula_factor_peak, energy.formula_base_peak, energy.peak),
        (energy.formula_factor_offpeak, energy.formula_base_offpeak, energy.offpeak),
        (
            energy.formula_factor_exclusive_night,
            energy.formula_base_exclusive_night,
            energy.exclusive_night,
        ),
    ):
        assert factor is not None and base is not None and printed is not None
        # The card rounds to 0,01 c/kWh, half of which is 5e-5 EUR/kWh.
        assert factor * march + base == pytest.approx(printed, abs=6e-5)
    # April's own index, as the May card states it: 84,69 EUR/MWh.
    leg = _month_indexed_leg(snap, SimpleNamespace(data={"api_key": "k"}))  # type: ignore[arg-type]
    assert leg is not None
    noon = datetime(2026, 4, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    april = energy_eur_per_kwh(leg, noon, 0.08469, meter="mono")
    assert april == pytest.approx((84.69 * 0.1124 + 0.511) * 1.06 / 100.0)


def test_a_card_whose_formulas_miss_its_prices_keeps_the_prices() -> None:
    """The hand-built May fixture prints "(BE_spotRLP x 00,000 + 0,001)" in
    every row. Formulas that do not reproduce the card's own prices are not
    read, so the month bills the printed rates as before."""
    text = fixture_text("dats24_groen_variabel_may.pdf", layout=True)
    energy = parse_snapshot(text, "test://may", "flanders").energy
    assert isinstance(energy, VariableRates)
    assert not energy.month_indexed
    assert energy.formula_factor is None
    assert energy.current == pytest.approx(0.1064)


def test_april_card_taxes_are_tvac() -> None:
    """All printed amounts (except where the card says otherwise)
    include 6% VAT, matching the project convention -- no extra
    scaling needed in compute_breakdown. Region-specific overlays are
    gated by the snapshot's region: a Flanders user does not see the
    Walloon connection fee or CV renewables, and a Wallonia user does
    not see the Flemish Energiefonds or GSC/WKC."""
    fl = _snap("flanders").taxes
    assert fl.vat_rate == 0.0
    assert fl.federal_excise == pytest.approx(0.0503288)
    assert fl.energy_contribution == pytest.approx(0.0020417)
    # Vlaams Gewest GSC + WKC = 1,183 + 0,378 = 1,561 c€/kWh.
    assert fl.flanders_renewables == pytest.approx(0.01561)
    assert fl.wallonia_renewables == 0.0
    assert fl.region_connection_fee == 0.0
    # "Hoofdverblijf (domicilie) 0,00 €/maand": the residential default
    # is zero. Second-home users should override in OptionsFlow.
    assert fl.energy_fund_eur_per_month == 0.0

    wa = _snap("wallonia").taxes
    # Federal levies are region-agnostic.
    assert wa.federal_excise == pytest.approx(0.0503288)
    assert wa.energy_contribution == pytest.approx(0.0020417)
    # Walloon side fills CV renewables + connection fee, leaves Flemish
    # overlay at 0.
    assert wa.flanders_renewables == 0.0
    assert wa.wallonia_renewables == pytest.approx(0.03032)
    assert wa.region_connection_fee == pytest.approx(0.00075)
    assert wa.energy_fund_eur_per_month == 0.0


def test_april_card_injection_carries_the_spp_formula() -> None:
    """BE_spotSPP is a MONTHLY index, so the coefficients are surfaced with
    spp_indexed: the engine resolves them against the delivery month's own
    solar-weighted mean and never hands them the hourly spot. The printed
    figure stays as ``current``, the fallback without a Synergrid profile."""
    snap = _snap("flanders")
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0326)
    assert inj.spp_indexed is True
    assert inj.factor == pytest.approx(0.766)
    assert inj.base == pytest.approx(-0.0111)
    assert "BE_spotSPP" in (inj.formula or "")


def test_injection_formula_text_retained_for_any_operator() -> None:
    """The diagnostic formula text is captured verbatim whatever the
    operator; the monthly indicative drives the price either way."""
    from custom_components.be_electricity_prices.providers.dats24 import (
        _extract_injection,
    )

    text = "Teruglevering2 (c€/kWh) 3,26\nFormula: (BE_spotSPP x 0,0766 + 0,5) c€/kWh\n"
    inj = _extract_injection(text, "flanders")
    assert inj is not None
    assert inj.current == pytest.approx(0.0326)
    # A plus operator parses into a positive base, and the text is kept too.
    assert inj.factor == pytest.approx(0.766)
    assert inj.base == pytest.approx(0.005)
    assert "+ 0,5" in (inj.formula or "")


def test_injection_is_flanders_only() -> None:
    # The card reserves the teruglevering tariff to Flemish digital-meter
    # customers; a Walloon prosumer must not accrue a feed-in credit.
    from custom_components.be_electricity_prices.providers.dats24 import (
        _extract_injection,
    )

    assert _extract_injection("Teruglevering2 (c€/kWh) 3,26\n", "wallonia") is None
    assert _snap("wallonia").injection is None
    assert _snap("flanders").injection is not None


def test_injection_indicative_handles_negative_value() -> None:
    """When BE_spotSPP is low the monthly indicative teruglevering goes
    negative. The regex must capture the leading sign; previously a
    negative value failed to match and the credit was silently dropped."""
    from custom_components.be_electricity_prices.providers.dats24 import (
        _extract_injection,
    )

    inj = _extract_injection("Teruglevering2 (c€/kWh) -0,34\n", "flanders")
    assert inj is not None
    assert inj.current == pytest.approx(-0.0034)
    # A Unicode-minus glyph must work too.
    inj_uni = _extract_injection("Teruglevering2 (c€/kWh) −0,34\n", "flanders")
    assert inj_uni is not None
    assert inj_uni.current == pytest.approx(-0.0034)
    # Positive values without a sign still parse.
    inj_pos = _extract_injection("Teruglevering2 (c€/kWh) 3,26\n", "flanders")
    assert inj_pos is not None
    assert inj_pos.current == pytest.approx(0.0326)


def test_april_card_flanders_dsos_cover_all_eight_fluvius() -> None:
    snap = _snap("flanders")
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    # Spot-check Antwerpen: capacity 52.37 EUR/kW/yr, distribution
    # 5.35 c€/kWh, data-management 18.92 EUR/yr (jaarlijks meteropname).
    a = snap.dsos["fluvius_antwerpen"]
    assert a.capacity_eur_per_kw_year == pytest.approx(52.37)
    assert a.distribution_single == pytest.approx(0.0535)
    assert a.data_management_per_year == pytest.approx(18.92)


def test_april_card_wallonia_dsos_collapse_seven_ores_subareas_to_one() -> None:
    """DATS 24 lists seven ORES sub-areas (Brabant Wallon, Est, Hainaut,
    Luxembourg, Mouscron, Namur, Verviers) with byte-identical rates;
    the integration's DSO_CHOICES has only one ORES key, so we keep
    just the first."""
    snap = _snap("wallonia")
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    # Spot-check ORES (representative, all sub-areas share these):
    # single 11,98 / day 13,27 / night 7,39 / PIC 16,57 / MED 10,83 /
    # ECO 5,09 / transport 2,74 / data 14,10 / prosumer 85,84.
    ores = snap.dsos["ores"]
    assert ores.distribution_single == pytest.approx(0.1198)
    assert ores.distribution_peak == pytest.approx(0.1327)
    assert ores.distribution_offpeak == pytest.approx(0.0739)
    assert ores.distribution_pic == pytest.approx(0.1657)
    assert ores.distribution_medium == pytest.approx(0.1083)
    assert ores.distribution_eco == pytest.approx(0.0509)
    assert ores.transport == pytest.approx(0.0274)
    assert ores.data_management_per_year == pytest.approx(14.10)
    assert ores.prosumer_eur_per_kva_year == pytest.approx(85.84)


def test_april_card_resa_uses_distinct_distribution_rates() -> None:
    """RESA's network is cheaper than ORES on most lines; this guards
    against a regex that would silently align all Walloon DSOs to the
    same row by accident."""
    snap = _snap("wallonia")
    resa = snap.dsos["resa"]
    assert resa.distribution_single == pytest.approx(0.1106)
    assert resa.prosumer_eur_per_kva_year == pytest.approx(84.22)


def test_may_card_uses_dot_decimal_separator() -> None:
    """The May 2026 card switched its decimal separator from ',' to '.'
    (Afname1 10.64 11.77 9.60 9.60 instead of 12,18 13,48 10,97 10,97).
    Without dot-tolerant regexes the parser raised "could not parse
    DATS 24 indicative afname row"."""
    text = fixture_text("dats24_groen_variabel_may.pdf", layout=True)
    snap = parse_snapshot(text, "test://may", "flanders")
    assert isinstance(snap.energy, VariableRates)
    assert snap.publication_label == "mei 2026"
    assert snap.valid_until == date(2026, 5, 31)
    assert snap.energy.current == pytest.approx(0.1064)
    assert snap.energy.peak == pytest.approx(0.1177)
    assert snap.energy.offpeak == pytest.approx(0.0960)
    assert snap.energy.exclusive_night == pytest.approx(0.0960)
    assert snap.energy.yearly_fixed_fee == pytest.approx(38.50)
    # DSOs parse without comma-dependent regexes (8 Flemish Fluvius rows).
    # Taxes are intentionally not value-asserted here: this hand-built
    # dot-decimal fixture left the excise row as a stray "000,005 c€/kWh"
    # (it is non-contiguous in the compressed stream so it can't be
    # patched, the real May card is gone, and June reverted to commas, so
    # the fixture can't be faithfully regenerated). Tax extraction is
    # value-asserted on the April fixture, and dot-decimal numeric parsing
    # is already proven by the energy asserts above, so the artifact has
    # no functional or coverage impact - do not "fix" it by asserting the
    # stray value.
    assert len(snap.dsos) == 8


# ---- card resolution ---------------------------------------------------------
#
# The old ``profile.dats24.be/api/v1/ratecard`` endpoint served one stable
# URL; the CDN that replaced it carries the month in the filename. DATS 24
# published its last card for July 2026, so that is the one card ``fetch``
# reads, and a past month is read by ``fetch_for_month``.

# A Brussels-local instant in November 2026, months after the last card.
_IN_NOVEMBER = datetime(
    2026, 11, 7, 9, 0, tzinfo=dt_util.get_time_zone("Europe/Brussels")
)


def _served(texts: dict[str, str], seen: list[str]) -> Any:
    """A ``fetch_pdf_text_layout`` serving ``texts`` by URL, recording each
    URL asked, and answering 404 for any other."""

    async def _fetch(_session: object, url: str) -> str:
        seen.append(url)
        if url not in texts:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return texts[url]

    return _fetch


def test_card_url_spells_the_month_in_the_filename() -> None:
    assert _card_url(2026, 7) == (
        "https://api.colruytgroup.com/api/static/dats24/parameters/site"
        "/2026/ELEK/NL/Elektriciteit%20Groen%20Variabel"
        "%20-%20Versie%2007%202026.pdf"
    )
    # Single-digit months are zero-padded, and the year appears twice.
    assert "Versie%2001%202025.pdf" in _card_url(2025, 1)
    assert "/2025/ELEK/NL/" in _card_url(2025, 1)


def test_fetch_reads_the_last_card_and_never_the_running_month() -> None:
    """DATS 24 publishes no card after July 2026, so asking for the running
    month and the one before it, as ``fetch`` did, raised on both 404s."""
    import custom_components.be_electricity_prices.providers.dats24 as mod

    july = fixture_text("dats24_groen_variabel_2026-07.pdf", layout=True)
    seen: list[str] = []
    with (
        patch.object(dt_util, "now", return_value=_IN_NOVEMBER),
        patch.object(
            mod, "fetch_pdf_text_layout", _served({_card_url(2026, 7): july}, seen)
        ),
    ):
        snap = asyncio.run(
            fetch(
                cast(aiohttp.ClientSession, None),
                "dats24_groen_variabel",
                "flanders",
            )
        )
    assert seen == [_card_url(2026, 7)]
    assert snap.publication_label == "juli 2026"
    assert snap.source_url == _card_url(2026, 7)
    assert isinstance(snap.energy, VariableRates)
    # The July 2026 formula, (BE_spotRLP x 0,1115 + 0,511) + 6% btw.
    assert snap.energy.formula_factor == pytest.approx(0.1115 * 10 * 1.06)
    assert snap.energy.formula_base == pytest.approx(0.511 / 100 * 1.06)


def test_fetch_reports_the_last_card_gone_as_a_missing_card() -> None:
    """Once the CDN drops the last card the 404 propagates as it reads, so
    the coordinator keeps the card it holds or reads the archive's copy
    rather than reporting a broken card."""
    import custom_components.be_electricity_prices.providers.dats24 as mod
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    seen: list[str] = []
    with (
        patch.object(mod, "fetch_pdf_text_layout", _served({}, seen)),
        pytest.raises(ExtractorError) as err,
    ):
        asyncio.run(
            fetch(
                cast(aiohttp.ClientSession, None),
                "dats24_groen_variabel",
                "wallonia",
            )
        )
    assert seen == [_card_url(2026, 7)]
    assert is_missing_card_error(str(err.value))


def test_the_last_card_is_never_asked_for_again() -> None:
    """Without a probe a card past its validity is fetched again every hour.
    The key never changes, so the last card is fetched once and held."""
    from custom_components.be_electricity_prices.providers.dats24 import (
        EXTRACTOR,
        probe,
    )

    assert EXTRACTOR.probe is probe
    keys = {
        asyncio.run(
            probe(cast(aiohttp.ClientSession, None), "dats24_groen_variabel", r)
        )
        for r in ("flanders", "wallonia")
    }
    assert keys == {"withdrawn 2026-08-01"}


def test_the_product_is_withdrawn_rather_than_the_supplier() -> None:
    """Hiding the supplier hid the product from the households EnergyVision
    took over on its terms (issue #169), and stopped every fetch. The product
    is withdrawn from the month after its last card instead, and names the
    first card whose formulas read."""
    import custom_components.be_electricity_prices.providers.dats24 as mod
    from custom_components.be_electricity_prices.providers import signing_cards

    assert mod.EXTRACTOR.deprecated_until is None
    assert mod.EXTRACTOR.deprecated_successor is None
    (contract,) = mod.EXTRACTOR.contracts
    assert contract.withdrawn == date(2026, 8, 1)
    assert "EnergyVision" in contract.label
    assert signing_cards("dats24", contract.id) == (date(2023, 4, 1), date(2026, 7, 1))
    # Nothing is sold any more, so there is no listing for the live check to
    # hold the registry against.
    assert not hasattr(mod, "discover")


@pytest.mark.parametrize("region", ["flanders", "wallonia"])
def test_the_first_signing_card_is_the_first_whose_formulas_read(region: str) -> None:
    """A signing card gives the cohort its formulas alone, so the window
    starts at the first card whose energy formula checks against the rate
    it prints and, in Flanders, whose feed-in is the BE_spotSPP formula:
    April 2023's, the March 2023 card failing on its tax block."""
    from custom_components.be_electricity_prices.providers import signing_cards

    window = signing_cards("dats24", "dats24_groen_variabel")
    assert window is not None
    first = parse_snapshot(
        fixture_text(f"dats24_groen_variabel_{window[0]:%Y-%m}.pdf", layout=True),
        "test://dats24",
        region,
    )
    assert isinstance(first.energy, VariableRates)
    assert first.energy.formula_factor == pytest.approx(0.1139 * 10 * 1.06)
    assert first.energy.month_indexed
    if region == "flanders":
        assert first.injection is not None
        assert first.injection.spp_indexed
        assert first.injection.factor == pytest.approx(0.73)
    else:
        assert first.injection is None
    with pytest.raises(ExtractorError, match="tax block"):
        parse_snapshot(
            fixture_text("dats24_groen_variabel_2023-03.pdf", layout=True),
            "test://dats24",
            region,
        )


def test_injection_resolves_the_delivery_month_not_the_most_recent_value() -> None:
    """The card fills its printed credit in from "de MEEST RECENTE waarde van
    BE_spotSPP (maart 2026: 57,11 EUR/MWh)", which on an April card is March's
    index, while the contract settles April on April's.

    The printed 3,26 c/kWh is exactly (57,11 x 0,0766 - 1,11). April's own
    BE_spotSPP was 27,95, worth 1,0310 c/kWh, so the printed figure credited
    more than three times what April owed."""
    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
        _injection_is_spot_formula,
    )

    snap = parse_snapshot(
        fixture_text("dats24_groen_variabel_apr.pdf", layout=True),
        "test://dats24",
        "flanders",
    )
    inj = snap.injection
    assert inj is not None
    assert inj.spp_indexed is True
    assert inj.factor == pytest.approx(0.766)
    assert inj.base == pytest.approx(-0.0111)

    # An SPP formula must never be resolved against an hourly spot.
    assert _injection_is_spot_formula(inj, snap.energy) is False

    assert inj.current == pytest.approx(0.0326)
    assert _historical_injection_rate(inj, 0.05711) == pytest.approx(0.0326, abs=1e-4)
    assert _historical_injection_rate(inj, 0.02795) == pytest.approx(0.010310, abs=1e-6)

    # Wallonia is paid no feed-in credit at all, and still is not.
    walloon = parse_snapshot(
        fixture_text("dats24_groen_variabel_apr.pdf", layout=True),
        "test://dats24",
        "wallonia",
    )
    assert walloon.injection is None


def test_the_maximum_tarief_column_is_kept() -> None:
    """The Flanders row captured ten columns and used nine. Column 4 is the
    VREG MAXIMUM-TARIEF, printed under "AFNAME AFNAME MAXIMUM-" with units
    "c€/kWh", and the card's footer says every price includes 6% btw, so it is
    stored TVAC like the rest."""
    snap = parse_snapshot(
        fixture_text("dats24_groen_variabel_apr.pdf", layout=True), "t://x", "flanders"
    )
    for key, overlay in snap.dsos.items():
        assert overlay.network_ceiling_eur_per_kwh == pytest.approx(0.3473, abs=1e-4), (
            key
        )


async def test_fetch_for_month_uses_the_month_keyed_cdn_url() -> None:
    """The CDN keeps every month under the URL _card_url already builds, so
    the archive needs no new resolution logic.

    It was left out on the grounds that the payoff would be one month. A
    year-to-date walk spans every month since January: proxying the current
    card into all of them ran Flanders 10,5% high over Jan-Jul, worst in May
    at 18,0%, and the backfill writes those prices into the recorder.
    """
    from datetime import date

    import custom_components.be_electricity_prices.providers.dats24 as mod

    seen: list[str] = []

    async def _fake(_session: object, url: str) -> str:
        seen.append(url)
        return fixture_text("dats24_groen_variabel_apr.pdf", layout=True)

    with patch.object(mod, "fetch_pdf_text_layout", _fake):
        snap = await mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "dats24_groen_variabel",
            "flanders",
            date(2026, 4, 1),
        )
    assert snap is not None
    assert seen == [mod._card_url(2026, 4)]
    assert snap.energy is not None


async def test_fetch_for_month_returns_none_for_an_unpublished_month() -> None:
    """A month the CDN does not hold is no card, not an error."""
    from datetime import date

    import custom_components.be_electricity_prices.providers.dats24 as mod
    from custom_components.be_electricity_prices.providers.base import ExtractorError

    async def _missing(_session: object, url: str) -> str:
        raise ExtractorError(f"HTTP 404 fetching {url}")

    with patch.object(mod, "fetch_pdf_text_layout", _missing):
        assert (
            await mod.fetch_for_month(
                None,  # type: ignore[arg-type]
                "dats24_groen_variabel",
                "flanders",
                date(2026, 6, 1),
            )
            is None
        )


async def test_fetch_for_month_asks_nothing_after_the_last_card() -> None:
    """No card was published after July 2026, so a later month is no card
    without a request: the running month's address answers 404 for good."""
    import custom_components.be_electricity_prices.providers.dats24 as mod

    seen: list[str] = []
    with patch.object(mod, "fetch_pdf_text_layout", _served({}, seen)):
        for month in (date(2026, 8, 1), date(2026, 11, 1)):
            assert (
                await mod.fetch_for_month(
                    None,  # type: ignore[arg-type]
                    "dats24_groen_variabel",
                    "flanders",
                    month,
                )
                is None
            )
    assert seen == []


@pytest.mark.parametrize("card", ["2024-08", "2025-12", "apr", "2026-07"])
def test_the_korting_is_a_lump_paid_after_a_year(card: str) -> None:
    """Section 4 of the cards of August 2024 to June 2025 and of September
    2025 to July 2026: "Je krijgt éénmalig € 50 korting als je als nieuwe
    klant elektriciteit afneemt" in August 2024, "ontvang je een eenmalige
    korting van € 50" from September 2025, each "verrekend op de eerste
    afrekeningsfactuur na dat jaar" of uninterrupted supply. The plain text
    breaks and pads those lines elsewhere than the layout the parser reads."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )
    from custom_components.be_electricity_prices.providers import dats24

    name = f"dats24_groen_variabel_{card}.pdf"
    # The offer of the month the card is valid for, and of no other.
    month = date(2026, 4, 1) if card == "apr" else date(int(card[:4]), int(card[5:]), 1)
    for region in ("flanders", "wallonia"):
        snap = parse_snapshot(fixture_text(name, layout=True), "test://", region)
        assert snap.welcome_credit_eur == pytest.approx(50.0)
        assert snap.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY
        assert snap.welcome_credit_after_months == 12
        assert not snap.welcome_credit_lump_capped
        assert snap.welcome_credit_signing_month == month
    assert dats24._extract_welcome_credit(fixture_text(name)) == pytest.approx(50.0)


def test_a_card_without_the_korting_grants_nothing() -> None:
    """The cards before August 2024, April 2023's among them, print no
    section 4, and a section that no longer says when it is paid is not read
    as that lump."""
    from custom_components.be_electricity_prices.providers import dats24

    april_2023 = fixture_text("dats24_groen_variabel_2023-04.pdf", layout=True)
    snap = parse_snapshot(april_2023, "test://", "flanders")
    assert snap.welcome_credit_eur is None
    assert snap.welcome_credit_signing_month is None
    unpaid = _text().replace("na dat jaar", "na de actie")
    assert dats24._extract_welcome_credit(unpaid) is None
    # The amount is the first one after the heading, and each phrase follows
    # the one before within _KORTING_GAP characters: a section that prices
    # something else first, or runs on past the gap, reads none.
    section = "4. KORTING Je krijgt eenmalig € 50 korting, één jaar onafgebroken klant, na dat jaar."
    assert dats24._extract_welcome_credit(section) == pytest.approx(50.0)
    priced_first = section.replace(
        "Je krijgt", "Zie § 3 voor € 12 per maand. Je krijgt"
    )
    assert dats24._extract_welcome_credit(priced_first) is None
    far = section.replace("korting,", "korting," + " x" * dats24._KORTING_GAP + ",")
    assert dats24._extract_welcome_credit(far) is None


def _korting_section(blanks: int, digits: int, tail: int) -> str:
    """A heading, a run of blanks, an amount of ``digits`` digits and eighteen
    years, with no "na dat jaar" after them."""
    return (
        "KORTING"
        + " " * blanks
        + "eenmalig € "
        + "5" * digits
        + " "
        + "een jaar onafgebroken " * 18
        + "x" * tail
    )


@pytest.mark.parametrize(
    "crafted",
    [
        # About 100,000 characters of headings: each one began a match.
        ("KORTING " * 40 + "eenmalig € 50 " + "een jaar onafgebroken " * 18 + "x" * 10)
        * 136,
        # 1.615 characters inside the section, which took 28 s: every split of
        # the blanks and every length of the amount tried every year again.
        _korting_section(400, 400, 400),
        # The same filling the whole span read after the heading.
        _korting_section(800, 800, 400),
    ],
    ids=["headings", "blanks_and_digits", "whole_span"],
)
def test_a_crafted_korting_is_read_in_time_linear_in_its_length(crafted: str) -> None:
    from custom_components.be_electricity_prices.providers import dats24

    started = time.perf_counter()
    assert dats24._extract_welcome_credit(crafted) is None
    assert time.perf_counter() - started < 2.0


def test_a_crafted_indicative_is_read_in_time_linear_in_its_length() -> None:
    """100,000 blanks after the feed-in label, where the indicative's optional
    sign stood between two runs of blanks: the run was split between them in
    every way before the figure failed."""
    from custom_components.be_electricity_prices.providers import dats24

    started = time.perf_counter()
    with contextlib.suppress(ExtractorError):
        dats24._extract_injection(
            "Teruglevering (c€/kWh) " + "\xa0" * 100_000, "flanders"
        )
    assert time.perf_counter() - started < 2.0
