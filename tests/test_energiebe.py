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

"""Fixture-based tests for the energie.be extractor."""

from __future__ import annotations

import contextlib
import re
import time
from datetime import UTC, date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_electricity_prices.const import (
    DSO_FLUVIUS_WEST,
    FLUVIUS_KEYS,
    REGION_FLANDERS,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.energiebe import (
    _publication_label,
    _residential,
    parse_snapshot,
)
from tests import FIXTURES, fixture_text

# Where every card the APIs name sits.
_BLOB = "https://energie.blob.core.windows.net/cms/assets/"


def _text() -> str:
    return fixture_text("energiebe_dynamic_jul.pdf", layout=True)


def _snap() -> SupplierSnapshot:
    return parse_snapshot(_text(), "test://energiebe-jul")


def _var_text() -> str:
    return fixture_text("energiebe_variable_aug.pdf", layout=True)


def _var_snap() -> SupplierSnapshot:
    return parse_snapshot(_var_text(), "test://energiebe-var-aug", "energiebe_variable")


def _fixed_text() -> str:
    return fixture_text("energiebe_fixed_aug.pdf", layout=True)


def _fixed_snap() -> SupplierSnapshot:
    return parse_snapshot(_fixed_text(), "test://energiebe-fix-aug", "energiebe_fixed")


def test_energy_is_dynamic_rates() -> None:
    assert isinstance(_snap().energy, DynamicRates)


def test_energy_is_quarter_hourly() -> None:
    """The card bills 'op kwartierbasis' on the EPEX day-ahead 15-minute curve."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is True


def test_energy_formula_factor() -> None:
    """(1,04 x Belpex + 0,50) c€/kWh, Belpex in c€/kWh => factor = 1.04 * 1.06.

    energie.be prints Belpex in c€/kWh (not EUR/MWh like Frank), so the factor
    is NOT multiplied by 10.
    """
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.04 * 1.06)


def test_energy_formula_base() -> None:
    """base = 0.50 c€/kWh => 0.005 EUR/kWh, times the 1.06 VAT multiplier."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.base == pytest.approx(0.50 / 100.0 * 1.06)


def test_yearly_fixed_fee_is_already_annual() -> None:
    """Vaste vergoeding is quoted 25 EUR/jaar; carried through unscaled."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(25.0)


def test_dsos_cover_all_eight_fluvius_subareas() -> None:
    assert set(_snap().dsos) == set(FLUVIUS_KEYS)


def _without_limburg() -> str:
    lines = _text().splitlines()
    kept = [line for line in lines if "Fluvius (Limburg" not in line]
    assert len(kept) < len(lines)
    return "\n".join(kept)


async def test_a_live_card_missing_a_fluvius_row_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial table used to be adopted, persisted and shared: the entry on
    the missing area then hit a KeyError on every tick with no Repairs card,
    while the last good card was gone from the cache. The reader leaves the
    area out and the live card is refused for it."""
    from custom_components.be_electricity_prices.providers import energiebe

    short = _without_limburg()
    snap = parse_snapshot(short, "test://energiebe-jul")
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_limburg"}
    monkeypatch.setattr(
        energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=short)
    )
    with pytest.raises(
        ExtractorError, match=r"DSO rows not found for \['fluvius_limburg'\]"
    ):
        await energiebe.fetch(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            REGION_FLANDERS,
        )


def test_dso_antwerpen_distribution() -> None:
    """Antwerpen digital meter: normaal 5,35 ct/kWh, excl nacht 4,81 ct/kWh."""
    a = _snap().dsos["fluvius_antwerpen"]
    assert a.distribution_single == pytest.approx(5.35 / 100.0)
    assert a.distribution_exclusive_night == pytest.approx(4.81 / 100.0)


def test_dso_antwerpen_capacity_and_databeheer() -> None:
    a = _snap().dsos["fluvius_antwerpen"]
    assert a.capacity_eur_per_kw_year == pytest.approx(52.37)
    assert a.data_management_per_year == pytest.approx(18.92)


def test_dso_transport_is_zero() -> None:
    """Transport is bundled into distribution on energie.be's card."""
    for overlay in _snap().dsos.values():
        assert overlay.transport == 0.0


def test_dso_wrapped_label_halle_vilvoorde() -> None:
    """The label wraps as 'Fluvius (Halle-\\n<numbers>\\nVilvoorde)'; the row
    numbers still bind (normaal 5,64, cap 59,41)."""
    hv = _snap().dsos["fluvius_halle_vilvoorde"]
    assert hv.distribution_single == pytest.approx(5.64 / 100.0)
    assert hv.capacity_eur_per_kw_year == pytest.approx(59.41)


def test_dso_wrapped_label_midden_vlaanderen() -> None:
    """Midden-Vlaanderen (Intergem key) also wraps across the number row."""
    mv = _snap().dsos["fluvius_intergem"]
    assert mv.distribution_single == pytest.approx(5.28 / 100.0)
    assert mv.capacity_eur_per_kw_year == pytest.approx(53.13)


def test_long_labels_printed_on_one_line_still_bind() -> None:
    """Only the wrap kept the two long rows readable: asked for by their
    leading token, "Fluvius (Halle-Vilvoorde)" on one line scores below
    numeric_row's threshold and a re-render that stopped wrapping refused
    the card. Each must still bind to its own figures."""
    import re

    text = _text()
    joined = re.sub(
        r"(Fluvius \((?:Halle|Midden)-)\n([^\n]+)\n(Vilvoorde|Vlaanderen) ?\)",
        r"\1\3) \2",
        text,
    )
    assert "Fluvius (Halle-Vilvoorde) 18,92 59,41" in joined
    assert "Fluvius (Midden-Vlaanderen) 18,92 53,13" in joined
    assert "Fluvius (Halle-\n" not in joined
    assert "Fluvius (Midden-\n" not in joined
    snap = parse_snapshot(joined, "test://energiebe-jul")
    assert snap.dsos == _snap().dsos


def test_injection_factor() -> None:
    """(1 x Belpex - 0,98), Belpex in c€/kWh, VAT-exempt => factor = 1.0."""
    snap = _snap()
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)


def test_injection_base() -> None:
    """base = -0.98 c€/kWh => -0.0098 EUR/kWh (no *10, no VAT)."""
    snap = _snap()
    assert snap.injection is not None
    assert snap.injection.base == pytest.approx(-0.98 / 100.0)


def test_injection_current_is_none() -> None:
    """Spot-indexed injection: priced off the live spot, no monthly indicative."""
    snap = _snap()
    assert snap.injection is not None
    assert snap.injection.current is None


def test_taxes_federal_excise() -> None:
    assert _snap().taxes.federal_excise == pytest.approx(5.0329 / 100.0)


def test_taxes_energy_contribution() -> None:
    """'Bijdrage op de Energie' 0,2042 c€/kWh."""
    assert _snap().taxes.energy_contribution == pytest.approx(0.2042 / 100.0)


def test_taxes_flanders_renewables_gsc_plus_wkk() -> None:
    """Residential GSC 1,17 + WKK 0,39 = 1,56 c€/kWh."""
    assert _snap().taxes.flanders_renewables == pytest.approx((1.17 + 0.39) / 100.0)


def test_taxes_energy_fund_residential_zero() -> None:
    assert _snap().taxes.energy_fund_eur_per_month == pytest.approx(0.0)


def test_taxes_vat_rate_zero() -> None:
    """The energy leg is pre-scaled to VAT-inclusive, so vat_rate stays 0.0."""
    assert _snap().taxes.vat_rate == 0.0


def test_only_residential_block_is_parsed() -> None:
    """The PDF appends a professional block (GSC 1,10 / WKK 0,36, databeheer
    17,85). None of it may leak into the residential snapshot."""
    snap = _snap()
    assert snap.taxes.flanders_renewables == pytest.approx((1.17 + 0.39) / 100.0)
    for overlay in snap.dsos.values():
        assert overlay.data_management_per_year == pytest.approx(18.92)


def test_the_october_2026_professional_block_is_cut_off() -> None:
    """The October 2026 card titles its professional block "Elektriciteit
    dynamisch professioneel online", without the "tarief" the cut was
    anchored on, so the whole professional block stayed in the residential
    text. The cut lands on that header, after the residential page's list of
    current products, which names the same product without a month."""
    from custom_components.be_electricity_prices.providers.energiebe import (
        _residential,
    )

    text = fixture_text("energiebe_dynamic_oct.pdf", layout=True)
    section = _residential(text)
    assert "professioneel online – oktober 2026" not in section
    assert "Elektriciteit dynamisch professioneel online\n" in section
    assert "17,85" not in section
    # The July card's header still cuts where it did.
    july = _text()
    cut = july.index("Elektriciteit dynamisch tarief professioneel")
    assert _residential(july) == july[:cut]


def test_dot_decimal_render_matches_comma() -> None:
    # A dot-decimal PDF re-render must extract identical values, not truncate a
    # mandatory value to its integer part as a comma-only regex would.
    comma = _snap()
    dot = parse_snapshot(_text().replace(",", "."), "test://energiebe-jul")
    assert isinstance(comma.energy, DynamicRates)
    assert isinstance(dot.energy, DynamicRates)
    assert dot.energy.factor == pytest.approx(comma.energy.factor)
    assert dot.energy.base == pytest.approx(comma.energy.base)
    assert dot.taxes.federal_excise == pytest.approx(comma.taxes.federal_excise)
    assert dot.injection is not None and comma.injection is not None
    assert dot.injection.base == pytest.approx(comma.injection.base)


def test_missing_fee_is_fatal() -> None:
    # The vaste vergoeding standing charge is mandatory; a miss must raise.
    text = _text().replace("Vaste vergoeding", "XXX")
    with pytest.raises(ExtractorError, match="vaste vergoeding"):
        parse_snapshot(text, "test://energiebe-jul")


def test_missing_gsc_wkk_is_fatal() -> None:
    # energie.be dynamic is Flanders-only, so GSC + WKK are mandatory; a miss
    # must raise rather than silently zero the renewables levy.
    text = _text().replace("GSC", "XXX").replace("WKK", "YYY")
    with pytest.raises(ExtractorError, match="GSC/WKK"):
        parse_snapshot(text, "test://energiebe-jul")


def test_missing_injection_is_fatal() -> None:
    # Every card prints the terugleveringsvergoeding; a miss must raise rather
    # than silently zero the solar feed-in credit. The parser anchors on the
    # section header, which both products share, rather than on the body
    # wording, which does not ("injectievergoeding" on the dynamic card,
    # "terugleververgoeding" on the variable one).
    text = _text().replace("Terugleveringsvergoeding", "XXX")
    with pytest.raises(ExtractorError, match="injection formula"):
        parse_snapshot(text, "test://energiebe-jul")


@pytest.mark.parametrize(
    ("reader", "crafted"),
    [
        pytest.param(
            "_extract_sentence_injection", "injectievergoeding " * 5_300, id="sentence"
        ),
        pytest.param(
            "_extract_injection", "Terugleveringsvergoeding " * 8_000, id="header"
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    reader: str, crafted: str
) -> None:
    """About 100,000 characters of the word the feed-in sentence starts with,
    and 200,000 of the header the older cards' formula follows, since each
    costs less, with no formula: each was read to the end of the card again."""
    from custom_components.be_electricity_prices.providers import energiebe

    started = time.perf_counter()
    with pytest.raises(ExtractorError, match="injection formula"):
        getattr(energiebe, reader)(crafted)
    assert time.perf_counter() - started < 2.0


_ROW = "Energieprijs Vaste vergoeding Terugleveringsvergoeding GSC WKK\n0 0"


def _fee_of(text: str) -> None:
    """The standing charge reader on ``text``, whatever it makes of it."""
    from custom_components.be_electricity_prices.providers import energiebe

    with contextlib.suppress(ExtractorError):
        energiebe._yearly_fee(text)


@pytest.mark.parametrize(
    ("pattern", "crafted"),
    [
        pytest.param(
            "_ENERGY_RE", "formule (excl BTW)" + "\xa0" * 100_000, id="energy formula"
        ),
        pytest.param("_ROW_HEADS_RE", _ROW + "\xa0" * 100_000, id="row heads"),
        pytest.param(
            "_INJECTION_CURRENT_RE", "Zonnestroom " + "\n" * 100_000, id="indicative"
        ),
        pytest.param(
            "_EXCISE_RE",
            "Bijzondere accijns op Energie () " + "\xa0" * 100_000,
            id="excise blanks",
        ),
        pytest.param(
            "_EXCISE_RE", "Bijzondere accijns op Energie (" * 32_000, id="excise labels"
        ),
        pytest.param(
            "_CONTRIB_RE",
            "Bijdrage op de Energie (a" * 40_000,
            id="contribution labels",
        ),
        pytest.param(
            "_FUND_RE",
            "Bijdrage Energiefonds Residentieel ()" + "\n" * 100_000,
            id="fund blanks",
        ),
        pytest.param(
            "_FUND_RE",
            "Bijdrage Energiefonds Residentieel (" * 28_000,
            id="fund labels",
        ),
        pytest.param(
            "_INDEX_UNIT_RE",
            "methodologie: 1 " + "c" * 100_000,
            id="index unit",
        ),
    ],
)
def test_a_crafted_row_is_read_in_time_linear_in_its_length(
    pattern: str, crafted: str
) -> None:
    """Runs of blanks where a row expects its figure, and labels of a row with
    no closing bracket, about 100,000 characters each and a million for the
    labels, which each cost less: each was read again from every place a
    match could start. A run of letters after the index value, with no slash
    to make it a unit, was split between the unit's two words in every way."""
    from custom_components.be_electricity_prices.providers import (
        _energiebe_overlays,
        energiebe,
    )

    # The levy rows' patterns sit beside the network table reader.
    levies = ("_EXCISE_RE", "_CONTRIB_RE", "_FUND_RE")
    module = _energiebe_overlays if pattern in levies else energiebe
    started = time.perf_counter()
    getattr(module, pattern).search(crafted)
    assert time.perf_counter() - started < 2.0


_PLAIN_HEADS = "Energieprijs Vaste vergoeding GSC WKK\n"


@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param(_PLAIN_HEADS + " \n" * 50_000, id="blank lines"),
        pytest.param(_PLAIN_HEADS + "1" * 100_000, id="digits"),
        pytest.param(_PLAIN_HEADS + "1 c€/kWh " * 20_000, id="values"),
        pytest.param("GSC" + " " * 100_000, id="blanks after a head"),
        pytest.param("GSC WKK\n" * 20_000, id="head lines"),
        pytest.param(
            _PLAIN_HEADS
            + "18,59\nc€/kWh\n15\n€/jaar\n1,17\nc€/kWh\n0,39\nc€/kWh\n"
            + "Terugleveringsvergoeding\n"
            + " " * 100_000,
            id="blanks before the feed-in",
        ),
    ],
)
def test_a_crafted_plain_row_is_read_in_time_linear_in_its_length(
    crafted: str,
) -> None:
    """The plain reading's price row on runs of blank lines, digits, values
    or heads where its parts are expected, each about 100,000 characters. The
    blanks ahead of the feed-in's optional sign were split between the runs
    either side of it in every way."""
    from custom_components.be_electricity_prices.providers import _energiebe_row

    started = time.perf_counter()
    _energiebe_row._PLAIN_ROW_RE.search(crafted)
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param("Vaste vergoeding 0" + "0" * 100_000, id="digits"),
        pytest.param("Vaste vergoeding 0(j" * 5_000, id="labels"),
        pytest.param("Vaste vergoeding 1 " + "(" * 100_000, id="brackets"),
        pytest.param("Vaste vergoeding 1" + " " * 100_000, id="blanks"),
    ],
)
def test_a_crafted_standing_charge_is_read_in_time_linear_in_its_length(
    crafted: str,
) -> None:
    """A long number, a line of labels, a line of opening brackets and a run
    of blanks after the label, about 100,000 characters each: the number was
    read again from every digit, the line from every label and every
    bracket, and the blanks split in every way."""
    started = time.perf_counter()
    _fee_of(crafted)
    assert time.perf_counter() - started < 2.0


def test_dynamic_body_wording_alone_is_not_the_anchor() -> None:
    """The two products word the same row differently; neither wording is load-bearing."""
    text = _text().replace("injectievergoeding", "terugleververgoeding")
    snap = parse_snapshot(text, "test://energiebe-jul")
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)


def test_supplier_and_contract_metadata() -> None:
    snap = _snap()
    assert snap.supplier == "energiebe"
    assert snap.contract == "energiebe_dynamic"
    assert snap.publication_label == "juli 2026"


# ---- registration ---------------------------------------------------------------


def test_energiebe_is_registered() -> None:
    assert "energiebe" in EXTRACTORS
    assert EXTRACTORS["energiebe"].label == "energie.be"
    contract_ids = {c.id for c in EXTRACTORS["energiebe"].contracts}
    assert contract_ids == {
        "energiebe_dynamic",
        "energiebe_variable",
        "energiebe_fixed",
    }


def test_contract_kinds_and_flanders_only() -> None:
    kinds = {c.id: c.kind for c in EXTRACTORS["energiebe"].contracts}
    assert kinds == {
        "energiebe_dynamic": "dynamic",
        # Not "variable": the card resolves the month from a monthly index and
        # prints only a forecast of it, so the price has to be computed from
        # the index rather than read off the card.
        "energiebe_variable": "spot_monthly",
        # The one card of the three that prints a rate, so it needs no key.
        "energiebe_fixed": "fixed",
    }
    for c in EXTRACTORS["energiebe"].contracts:
        assert c.regions == frozenset({"flanders"})


def test_an_abolished_contribution_row_no_longer_takes_the_supplier_offline() -> None:
    """The three Flemish tax extractors had drifted on one policy.

    The federal contribution dropped to zero on 2026-08-01 and suppliers
    answered by deleting the row. Frank and EnergyVision were taught to read an
    absent row as the abolished levy; energie.be still required it, so it would
    have raised on every fetch the moment its card followed suit -- taking the
    entry offline over a levy that is no longer billed. The shared helper holds
    that policy for all three now.

    The rows that ARE still billed stay mandatory: a miss there is a real
    layout drift that would silently under-bill.
    """
    import re

    from custom_components.be_electricity_prices.providers.base import ExtractorError
    from custom_components.be_electricity_prices.providers.energiebe import (
        _extract_taxes,
    )

    text = _text()
    # Today's card still prints the row, zeroed by the supplier.
    assert _extract_taxes(text).energy_contribution == pytest.approx(0.0020420)

    without = re.sub(r"[^\n]*Bijdrage\s+op\s+de\s+Energie[^\n]*\n", "", text)
    assert without != text
    taxes = _extract_taxes(without)
    assert taxes.energy_contribution == 0.0
    # Everything else on the card is untouched by the missing row.
    assert taxes.federal_excise == pytest.approx(0.050329)
    assert taxes.flanders_renewables == pytest.approx(0.0156)

    for pattern in (
        r"[^\n]*Bijzondere\s+accijns[^\n]*\n",
        r"[^\n]*\bGSC\b[^\n]*\n",
        r"[^\n]*\bWKK\b[^\n]*\n",
    ):
        broken = re.sub(pattern, "", text)
        assert broken != text, pattern
        with pytest.raises(ExtractorError):
            _extract_taxes(broken)


# ---- variable contract ----------------------------------------------------------


def test_variable_energy_is_spot_monthly_rates() -> None:
    """(1,12 x Belpex_RLP + 0,80) is a monthly index, not a per-slot spot."""
    energy = _var_snap().energy
    assert isinstance(energy, SpotMonthlyRates)
    # Belpex_RLP is the column-weighted mean of the DSO profiles, which the
    # card reads literally; the "columns" blend reproduces its published table.
    assert energy.rlp_indexed is True
    assert energy.rlp_blend == "columns"


def test_variable_energy_formula_factor() -> None:
    """Belpex_RLP prints in c€/kWh like the dynamic card's Belpex: no *10."""
    snap = _var_snap()
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.factor == pytest.approx(1.12 * 1.06)


def test_variable_energy_formula_base() -> None:
    """base = 0.80 c€/kWh => 0.008 EUR/kWh, times the 1.06 VAT multiplier."""
    snap = _var_snap()
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.base == pytest.approx(0.80 / 100.0 * 1.06)


def test_variable_yearly_fixed_fee() -> None:
    """35 EUR/jaar, and the row's unit label is a line below its number.

    The variable card wraps a sentence of body text between the two ("35
    methodologie): 12,75c €/kWh."), which a same-line pattern misses.
    """
    snap = _var_snap()
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(35.0)


@pytest.mark.parametrize(
    "unit",
    ["( € / jaar )", "(EUR/jaar)", "(euro/jaar)", "(€/jaar )", "(?/jaar)"],
)
def test_fee_unit_spelling_is_not_load_bearing(unit: str) -> None:
    r"""Any "…/jaar" unit must bind the fee, however the renderer spells it.

    The same cards already render the sibling energy-fund unit as
    "(EUR/maand )" with a stray space, and a PDF re-render can drop the € glyph
    entirely. A missing fee is fatal by design, so pinning the exact spelling
    would take BOTH energie.be contracts offline over a font quirk - which is
    why the tax regexes match the unit as `\([^)]*\)` and this one follows them.
    """
    text = _var_text().replace("(€/jaar)", unit)
    snap = parse_snapshot(text, "test://energiebe-var-aug", "energiebe_variable")
    assert isinstance(snap.energy, SpotMonthlyRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(35.0)


def test_fee_row_on_a_single_line_still_binds() -> None:
    """The unit may also sit on the number's own line.

    Only the variable card wraps body text between the two; the dynamic card
    prints them on consecutive lines and a future re-render could collapse
    them. Pinning the wrap would silently make the collapsed form fatal.
    """
    text = _text().replace("Vaste vergoeding", "Vaste vergoeding 25 (€/jaar) XX", 1)
    snap = parse_snapshot(text, "test://energiebe-jul")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(25.0)


def test_negative_injection_indicative_is_read_not_fatal() -> None:
    """(0,60 x Belpex_SPP - 0,80) prints NEGATIVE below 1,33 c€/kWh SPP.

    energie.be's own published index table bottoms out at 1,65, so this is one
    sunny spring away. InjectionRates and live_check's _validate_injection both
    state a monthly indicative is allowed to settle negative; a sign-blind
    column pattern would not mis-credit such a card, it would fail to read it
    and take the whole contract offline.
    """
    for rendered in ("-0,15", "–0,15"):  # hyphen and the en dash the card uses
        text = _var_text().replace("3,43 een variabele", f"{rendered} een variabele")
        snap = parse_snapshot(text, "test://energiebe-var-aug", "energiebe_variable")
        assert snap.injection is not None
        assert snap.injection.current == pytest.approx(-0.0015)


def test_variable_energy_coefficients_are_the_formula_not_the_printed_price() -> None:
    """The card's 15,98 c€/kWh is the VNR forecast, and must not reach pricing.

    The July 2026 card printed 13,13 c€/kWh on a forecast index of 10,34 while
    the month settled at a realized Belpex_RLP of 11,42 - a rate of 14,41.

    Pinned by evaluating the parsed coefficients AT the card's own forecast
    index: they must reproduce the printed price exactly, which is what proves
    they are the formula's and not back-derived from the price. Asserting the
    absence of a ``current`` attribute instead would pass whatever the parser
    did - ``SpotMonthlyRates`` has no such field for any instance.
    """
    snap = _var_snap()
    assert isinstance(snap.energy, SpotMonthlyRates)
    forecast_index = 12.75 / 100.0  # "ingeschatte index (VNR methodologie)"
    printed = 15.98 / 100.0  # the Energieprijs column, incl. VAT
    assert snap.energy.factor * forecast_index + snap.energy.base == pytest.approx(
        printed,
        abs=1e-4,  # the card rounds its printed price to two decimals
    )
    # And the printed price itself is nowhere in the leg: a parser that stored
    # it as the base would satisfy neither this nor the factor test.
    assert snap.energy.base != pytest.approx(printed)


def test_variable_injection_carries_the_spp_formula_and_its_fallback() -> None:
    """(0,60 x Belpex_SPP - 0,80), plus Zonnestroom 3,43 c€/kWh as fallback.

    All three parts matter. The formula is what makes the credit exact; the
    printed indicative is what gets credited while the Synergrid profile is
    unavailable; and ``spp_indexed`` is what keeps the formula off the energy
    leg's mean, which indexes on Belpex_RLP - 11,42 c€/kWh in July 2026
    against the SPP's 6,34, so resolving it there would roughly double the
    credit. Belpex prints in c€/kWh on this card, so no x10 and no VAT.
    """
    snap = _var_snap()
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(3.43 / 100.0)
    assert snap.injection.factor == pytest.approx(0.60)
    assert snap.injection.base == pytest.approx(-0.80 / 100.0)
    assert snap.injection.spp_indexed is True


@pytest.mark.parametrize("weights", [None, {}])
def test_variable_injection_falls_back_to_the_card_without_a_profile(
    weights: dict[tuple[int, int, int], float] | None,
) -> None:
    """No Synergrid profile means the card's indicative, never the energy mean.

    Both states a failed profile leaves behind are covered: never fetched
    (``None``) and fetched-but-empty (``{}``, what the back-off leaves). The
    historical walk must answer "no spot" for either, so the credit falls
    through to the printed indicative. Handing back the energy leg's Belpex_RLP
    mean instead would pay 6,05 c€/kWh against a contract that owes 3,00.
    """
    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _injection_is_spp_indexed,
        _spp_injection_spot,
    )

    snap = _var_snap()
    assert snap.injection is not None
    rlp_mean = 11.42 / 100.0  # July 2026's energy index - the wrong one here
    spot = _spp_injection_spot(
        rlp_mean,
        monthly_mean=True,
        spp_weights=weights,
        historical_spots={},
        year=2026,
        month=7,
        today=date(2026, 8, 22),
        cache={},
        strict=_injection_is_spp_indexed(snap),
    )
    assert spot is None
    credited = _historical_injection_rate(snap.injection, spot, energy=snap.energy)
    assert credited == pytest.approx(3.43 / 100.0)


def test_variable_injection_never_prices_off_an_hourly_spot() -> None:
    """Carrying factor/base must not turn the credit into an hourly one.

    ``_injection_is_spot_formula`` fires only when the energy leg is dynamic
    or the card prints no indicative; this card is neither, so the live
    sensor keeps the flat monthly value whatever the current hour costs. That
    guard predates this contract and is now load-bearing for a second reason:
    the formula it would otherwise resolve indexes on a MONTHLY solar-weighted
    mean, so pricing it per hour is the wrong axis entirely, not merely noisy.
    """
    from datetime import datetime

    from custom_components.be_electricity_prices.injection import (
        _injection_price_for_slot,
    )

    snap = _var_snap()
    assert snap.injection is not None
    when = datetime(2026, 8, 19, 13, 0, tzinfo=UTC)
    flat = 3.43 / 100.0
    for spot in (0.30, -0.02, 0.0, None):
        assert _injection_price_for_slot(
            snap.injection, snap.energy, spot, when
        ) == pytest.approx(flat)


def test_variable_injection_resolves_exactly_on_the_spp_mean() -> None:
    """The whole point of carrying the formula: July 2026 owed 3,00 c€/kWh.

    Belpex_SPP settled at 6,34 that month and Belpex_RLP at 11,42. Baking the
    formula against the SPP mean reproduces the contract exactly; against the
    energy leg's mean it pays 6,05, and the card's own indicative (a VNR
    forecast) pays 2,77.
    """
    from custom_components.be_electricity_prices.injection import (
        _bake_monthly_injection,
    )

    snap = _var_snap()
    on_spp = _bake_monthly_injection(snap, 6.34 / 100.0).injection
    on_rlp = _bake_monthly_injection(snap, 11.42 / 100.0).injection
    assert on_spp is not None and on_rlp is not None
    assert on_spp.current == pytest.approx(3.004 / 100.0, abs=1e-6)
    assert on_rlp.current == pytest.approx(6.052 / 100.0, abs=1e-6)


def test_variable_injection_formula_is_kept_for_display() -> None:
    snap = _var_snap()
    assert snap.injection is not None
    assert snap.injection.formula is not None
    assert "Belpex_SPP" in snap.injection.formula


def test_variable_dsos_cover_all_eight_fluvius_subareas() -> None:
    assert set(_var_snap().dsos) == set(FLUVIUS_KEYS)


def test_variable_shares_the_regulated_overlays_with_the_dynamic_card() -> None:
    """DSO and tax rows are regulated: same month, same values, both products.

    Pinned because the two cards are separate PDFs published independently;
    a parse that drifted on one would show up as a difference here.
    """
    var, dyn = _var_snap(), _snap()
    # The DSO table is a regulated, supplier- and product-independent
    # publication that did not change between the two fixtures' months, so the
    # two cards must yield the SAME overlays, row for row. This is the real
    # cross-check: literals alone would pass even if one parser drifted onto
    # the wrong columns in exactly the way the other did.
    assert var.dsos == dyn.dsos
    # The tax block DID change on 2026-08-01, and the two fixtures straddle it:
    # the excise went flat and the federal contribution was folded into it.
    assert dyn.taxes.federal_excise == pytest.approx(5.0329 / 100.0)
    assert var.taxes.federal_excise == pytest.approx(4.8760 / 100.0)
    assert dyn.taxes.energy_contribution == pytest.approx(0.2042 / 100.0)
    assert var.taxes.energy_contribution == pytest.approx(0.0)
    # Everything else on the regulated half is shared.
    assert var.taxes.flanders_renewables == dyn.taxes.flanders_renewables
    assert var.taxes.energy_fund_eur_per_month == pytest.approx(0.0)
    assert var.taxes.vat_rate == 0.0


def test_variable_metadata_and_publication_label() -> None:
    snap = _var_snap()
    assert snap.supplier == "energiebe"
    assert snap.contract == "energiebe_variable"
    assert snap.publication_label == "augustus 2026"


def test_the_october_2026_title_names_the_month() -> None:
    """The October 2026 dynamic card renamed its title to "Elektriciteit
    dynamisch online - oktober 2026", dropping the "tarief particulier" the
    label was anchored on. The month is what dates a card that prints no
    validity date, and the archive cross-checks it."""
    text = fixture_text("energiebe_dynamic_oct.pdf", layout=True)
    assert parse_snapshot(text, "t://x").publication_label == "oktober 2026"
    # The professional title names the same month; it is not read as one.
    pro = "Elektriciteit dynamisch professioneel online – oktober 2026"
    assert _publication_label(pro) == ""


def test_variable_abolished_contribution_row_is_read_as_zero() -> None:
    """The August 2026 card prints the abolished federal contribution as 0."""
    assert _var_snap().taxes.energy_contribution == pytest.approx(0.0)


def test_variable_missing_fee_is_fatal() -> None:
    text = _var_text().replace("Vaste vergoeding", "XXX")
    with pytest.raises(ExtractorError, match="vaste vergoeding"):
        parse_snapshot(text, "test://energiebe-var-aug", "energiebe_variable")


def test_variable_missing_injection_is_fatal() -> None:
    text = _var_text().replace("Zonnestroom", "XXX")
    with pytest.raises(ExtractorError, match="injection indicative"):
        parse_snapshot(text, "test://energiebe-var-aug", "energiebe_variable")


def test_variable_missing_energy_formula_is_fatal() -> None:
    text = _var_text().replace("Belpex_RLP", "XXX")
    with pytest.raises(ExtractorError, match="variable energy formula"):
        parse_snapshot(text, "test://energiebe-var-aug", "energiebe_variable")


def test_variable_dot_decimal_render_matches_comma() -> None:
    comma = _var_snap()
    dot = parse_snapshot(
        _var_text().replace(",", "."), "test://energiebe-var-aug", "energiebe_variable"
    )
    assert isinstance(comma.energy, SpotMonthlyRates)
    assert isinstance(dot.energy, SpotMonthlyRates)
    assert dot.energy.factor == pytest.approx(comma.energy.factor)
    assert dot.energy.base == pytest.approx(comma.energy.base)
    assert dot.energy.yearly_fixed_fee == pytest.approx(comma.energy.yearly_fixed_fee)
    assert dot.injection is not None and comma.injection is not None
    assert dot.injection.current == pytest.approx(comma.injection.current)


def test_a_card_served_for_the_wrong_product_is_rejected() -> None:
    """The index parameter's name is the only thing in the text that says
    which product a card belongs to.

    Both cards print the same "formule (excl. btw): (N x Belpex... +/- N)"
    row; only the parameter differs - bare ``Belpex`` per slot on the dynamic
    card, monthly ``Belpex_RLP`` on the variable one. Tolerating either
    spelling for either contract means a card served at the wrong URL parses
    silently into the other product's coefficients, and a dynamic entry then
    bills the variable formula against the per-slot spot. This supplier
    already serves one stale card at a legacy document key, so a mixed-up URL
    is not hypothetical - and the failure is a wrong price, not a missing one.
    """
    with pytest.raises(ExtractorError, match="Belpex_RLP \\(variable\\) card"):
        parse_snapshot(_var_text(), "test://x", "energiebe_dynamic")
    with pytest.raises(ExtractorError, match="without Belpex_RLP"):
        parse_snapshot(_text(), "test://x", "energiebe_variable")


def test_variable_injection_must_be_indexed_on_spp() -> None:
    """The injection half of the same discriminator.

    A variable card whose injection stopped naming Belpex_SPP would be
    resolved against the SPP-weighted mean anyway, because ``spp_indexed`` is
    set unconditionally. Better to fail than to weight by a profile the card
    no longer references.
    """
    text = _var_text().replace("Belpex_SPP", "Belpex")
    with pytest.raises(ExtractorError, match="not indexed on Belpex_SPP"):
        parse_snapshot(text, "test://x", "energiebe_variable")


def test_dynamic_injection_cannot_bind_the_energy_row() -> None:
    """On the dynamic card both formulas print the bare "Belpex".

    Only their order separates them, and nothing enforced that until now.
    Deleting the injection section leaves the energy row as the first match
    after the anchor; binding it would credit a solar user the CONSUMPTION
    rate instead of failing.
    """
    text = _text().replace("(1 x Belpex", "(XXX")
    with pytest.raises(ExtractorError):
        parse_snapshot(text, "test://energiebe-jul")


def test_an_unknown_contract_is_rejected() -> None:
    """parse_snapshot defaults to the dynamic shape; fetch guards the id."""
    import asyncio

    from custom_components.be_electricity_prices.providers.energiebe import fetch

    with pytest.raises(ExtractorError, match=r"unknown energie\.be contract"):
        asyncio.run(fetch(None, "energiebe_nope", "flanders"))  # type: ignore[arg-type]


# ---- variable card URL resolution -----------------------------------------------


def _resolve(body: str, tariff_type: str = "Variable") -> str:
    """Run _resolve_card_url against a canned contracts-API body."""
    import asyncio

    from custom_components.be_electricity_prices.providers import energiebe

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        return body

    original = energiebe.fetch_text
    energiebe.fetch_text = _fake_fetch_text  # type: ignore[assignment]
    try:
        return asyncio.run(
            energiebe._resolve_card_url(None, tariff_type)  # type: ignore[arg-type]
        )
    finally:
        energiebe.fetch_text = original  # type: ignore[assignment]


_GOOD_BODY = (
    '{"contracts": ['
    '{"tariffType": "Fixed", "contractTypeElRes": {"elecAndInjectionCombinedDocument": "https://energie.blob.core.windows.net/cms/assets/vast.pdf"}},'
    '{"tariffType": "Variable", "contractTypeElRes": {"elecAndInjectionCombinedDocument": "https://energie.blob.core.windows.net/cms/assets/var.pdf"},'
    ' "contractTypeElPro": {"elecAndInjectionCombinedDocument": "https://energie.blob.core.windows.net/cms/assets/var-pro.pdf"}}]}'
)


def test_resolver_picks_the_residential_variable_document() -> None:
    """Not the fixed sibling, and not the professional edition of the same product."""
    assert _resolve(_GOOD_BODY) == _BLOB + "var.pdf"


@pytest.mark.parametrize(
    "body",
    [
        '{"contracts": null}',
        '{"contracts": 5}',
        '{"contracts": "Variable"}',
        "[]",
        "7",
        "<html>login</html>",
        '{"contracts": []}',
        '{"contracts": ["Variable"]}',
        '{"contracts": [{"tariffType": "Fixed", "contractTypeElRes": {"elecAndInjectionCombinedDocument": "https://energie.blob.core.windows.net/cms/assets/a.pdf"}}]}',
        '{"contracts": [{"tariffType": "Variable", "contractTypeElRes": null}]}',
        '{"contracts": [{"tariffType": "Variable", "contractTypeElRes": {"elecAndInjectionCombinedDocument": {"u": 1}}}]}',
        '{"contracts": [{"tariffType": "Variable", "contractTypeElRes": {"elecAndInjectionCombinedDocument": "http://energie.blob.core.windows.net/cms/assets/a.pdf"}}]}',
    ],
)
def test_resolver_funnels_every_bad_shape_into_extractor_error(body: str) -> None:
    """Callers catch ExtractorError and nothing else.

    A payload that is well-formed JSON but the wrong shape used to walk into
    ``for contract in contracts`` and raise a bare TypeError, which escapes the
    extractor contract and surfaces as an unhandled error rather than a failed
    fetch. A non-string document link was worse: ``str()`` turned it into a
    nonsense URL that was then fetched.
    """
    with pytest.raises(ExtractorError):
        _resolve(body)


def test_resolver_selects_by_tariff_type() -> None:
    """The tariffType is a parameter now, so a fixed contract must not be able
    to pick up the variable document (or vice versa) from the same payload."""
    assert _resolve(_GOOD_BODY, "Variable") == _BLOB + "var.pdf"
    assert _resolve(_GOOD_BODY, "Fixed") == _BLOB + "vast.pdf"


@pytest.mark.parametrize(
    ("contract_id", "expected_url"),
    [
        ("energiebe_variable", _BLOB + "var.pdf"),
        ("energiebe_fixed", _BLOB + "vast.pdf"),
    ],
)
def test_fetch_asks_the_contracts_api_for_this_contracts_card(
    contract_id: str, expected_url: str
) -> None:
    """The half `_resolve` cannot cover: it takes the tariffType as a literal,
    so nothing pinned the contract id -> tariffType map or fetch()'s dispatch.
    Swap the two entries and every unit test still passes while both products
    silently bill the other card's rates.
    """
    import asyncio

    from custom_components.be_electricity_prices.providers import energiebe

    fetched: list[str] = []

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        return _GOOD_BODY

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        fetched.append(url)
        return _fixed_text() if contract_id == "energiebe_fixed" else _var_text()

    original_text = energiebe.fetch_text
    original_pdf = energiebe.fetch_pdf_text_layout
    energiebe.fetch_text = _fake_fetch_text  # type: ignore[assignment]
    energiebe.fetch_pdf_text_layout = _fake_pdf  # type: ignore[assignment]
    try:
        snap = asyncio.run(energiebe.fetch(None, contract_id, REGION_FLANDERS))  # type: ignore[arg-type]
    finally:
        energiebe.fetch_text = original_text  # type: ignore[assignment]
        energiebe.fetch_pdf_text_layout = original_pdf  # type: ignore[assignment]
    assert fetched == [expected_url]
    assert snap.contract == contract_id


def test_fetch_reads_the_dynamic_card_from_the_document_api() -> None:
    """The dynamic product is not in the tariffType map at all: its card has
    its own document key, so fetch must not go through the contracts API."""
    import asyncio

    from custom_components.be_electricity_prices.providers import energiebe

    fetched: list[str] = []

    async def _boom(session: object, url: str, **kwargs: object) -> str:
        raise AssertionError("the dynamic card must not use the contracts API")

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        fetched.append(url)
        return _text()

    original_text = energiebe.fetch_text
    original_pdf = energiebe.fetch_pdf_text_layout
    energiebe.fetch_text = _boom  # type: ignore[assignment]
    energiebe.fetch_pdf_text_layout = _fake_pdf  # type: ignore[assignment]
    try:
        asyncio.run(energiebe.fetch(None, "energiebe_dynamic", REGION_FLANDERS))  # type: ignore[arg-type]
    finally:
        energiebe.fetch_text = original_text  # type: ignore[assignment]
        energiebe.fetch_pdf_text_layout = original_pdf  # type: ignore[assignment]
    assert fetched == [energiebe._CARD_URL]


def test_resolver_never_falls_back_to_another_card() -> None:
    """There is deliberately no fallback.

    The ``?key=Tariffs`` document key still answers 200 with an April 2024 card
    whose DSO sub-areas no longer exist. Being offline for a tick is the better
    failure, so a body with no residential variable entry must raise rather
    than return some other product's URL.
    """
    body = (
        '{"contracts": [{"tariffType": "Dynamic",'
        ' "contractTypeElRes": {"elecAndInjectionCombinedDocument": "https://energie.blob.core.windows.net/cms/assets/dyn.pdf"}}]}'
    )
    with pytest.raises(ExtractorError, match="no residential Variable card"):
        _resolve(body)


# ---- fixed contract -------------------------------------------------------------


def test_fixed_energy_is_a_flat_vat_inclusive_rate() -> None:
    """18,26 c€/kWh, and NOT grossed by the VAT multiplier.

    The other two products print their formula "(excl. btw)" and have to be
    grossed; this column carries no such marker, and the card header says every
    price on it is VAT-inclusive unless marked. Running it through _VAT_MULT
    anyway would bill 19,36 c€/kWh - a 6% overcharge that looks entirely
    plausible on a bill.
    """
    snap = _fixed_snap()
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(18.26 / 100.0)
    assert snap.energy.single != pytest.approx(18.26 / 100.0 * 1.06)
    assert snap.energy.yearly_fixed_fee == pytest.approx(35.0)
    assert snap.taxes.vat_rate == 0.0


def test_fixed_card_publishes_one_rate_for_every_meter() -> None:
    """No peak / offpeak or exclusive-night column exists on this card.

    Leaving them None is what makes the pricing engine fall back to ``single``
    for a bi-hourly meter, which is correct here rather than an approximation.
    """
    snap = _fixed_snap()
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.peak is None
    assert snap.energy.offpeak is None
    assert snap.energy.exclusive_night is None
    assert snap.energy.yearly_fixed_fee_exclusive_night is None


def test_fixed_injection_resolves_the_spp_formula() -> None:
    """A FIXED energy leg does not make the feed-in credit fixed.

    The card carries the same Belpex_SPP formula as the variable one and says
    the compensation is indexed on that parameter, settled on the month being
    billed. Storing only the printed indicative froze the credit at the VNR
    forecast: 3,6x the contractual credit in April 2026 against energie.be's
    own published realized index, and 0,56x in January.
    """
    snap = _fixed_snap()
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.60)
    assert snap.injection.base == pytest.approx(-0.80 / 100.0)
    assert snap.injection.spp_indexed is True
    # the printed indicative is kept as the no-profile fallback
    assert snap.injection.current == pytest.approx(3.43 / 100.0)
    assert snap.injection.formula is not None
    assert "Belpex_SPP" in snap.injection.formula


def test_fixed_and_variable_publish_identical_injection_terms() -> None:
    """Same formula, same index, same fallback: the two products differ on the
    ENERGY leg only. Two entries whose cards print the same feed-in terms must
    not diverge in what they credit."""
    assert _fixed_snap().injection == _var_snap().injection


def test_fixed_contract_offers_the_optional_injection_key() -> None:
    """Its energy needs no spot, its injection does, so the key is offered
    after the solar step and is skippable - the Cociter Variable shape."""
    contract = next(
        c for c in EXTRACTORS["energiebe"].contracts if c.id == "energiebe_fixed"
    )
    assert contract.spot_indexed_injection is True


def test_fixed_shares_the_regulated_overlays() -> None:
    snap = _fixed_snap()
    assert snap.dsos == _var_snap().dsos
    assert snap.taxes.federal_excise == pytest.approx(4.8760 / 100.0)
    assert snap.taxes.flanders_renewables == pytest.approx((1.17 + 0.39) / 100.0)
    assert snap.publication_label == "augustus 2026"
    assert snap.contract == "energiebe_fixed"


@pytest.mark.parametrize(
    ("text_fn", "contract", "match"),
    [
        ("var", "energiebe_fixed", "indexed \\(variable/dynamic\\) card"),
        ("dyn", "energiebe_fixed", "indexed \\(variable/dynamic\\) card"),
        ("fix", "energiebe_variable", "variable energy formula"),
        ("fix", "energiebe_dynamic", "energie.be energy formula"),
    ],
)
def test_a_fixed_card_and_an_indexed_card_are_not_interchangeable(
    text_fn: str, contract: str, match: str
) -> None:
    """The fixed card prints a RATE where the other two print a formula, and
    all three use the identical "Energieprijs" column label.

    So the rate alone cannot say which card this is: the guard is the absence
    of an indexation formula plus the card's own "vaste prijs" wording. Without
    it a fixed entry served the variable card would bill 15,98 c€/kWh as though
    it were locked, and a variable entry served the fixed card would find no
    formula at all.
    """
    text = {"var": _var_text, "dyn": _text, "fix": _fixed_text}[text_fn]()
    with pytest.raises(ExtractorError, match=match):
        parse_snapshot(text, "test://x", contract)


def test_a_flat_rate_card_without_the_vaste_prijs_wording_is_refused() -> None:
    """The second half of the fixed-card guard, which the formula check cannot
    stand in for.

    A card carrying no indexation formula is not thereby the fixed
    ELECTRICITY card - it could be any other flat-rate card energie.be
    publishes. Deleting this guard leaves the formula check green, so pin it
    on a card whose only defect is the missing wording.
    """
    text = _fixed_text().replace("is een vaste prijs", "is een prijs")
    with pytest.raises(ExtractorError, match="does not print a 'vaste prijs'"):
        parse_snapshot(text, "test://x", "energiebe_fixed")


def test_fixed_contract_is_registered() -> None:
    contracts = {c.id: c.kind for c in EXTRACTORS["energiebe"].contracts}
    assert contracts["energiebe_fixed"] == "fixed"
    assert {c.id for c in EXTRACTORS["energiebe"].contracts} == {
        "energiebe_dynamic",
        "energiebe_variable",
        "energiebe_fixed",
    }


def test_the_residential_maximumtarief_is_captured() -> None:
    """ "Voor digitale meters geldt een maximumtarief van 0,3472738 EUR/kWh
    (excl. databeheer)." The VREG ceiling caps the network leg, and without it
    a low-volume connection is over-quoted.

    Scoped to the residential Nettarieven block: the dynamic card carries a
    SECOND, professional table printing its own ceiling HTVA (0,3276168), and
    a whole-document search hands a residential entry a figure 6% low.
    pdfplumber also splits the word as "maxi mumtarief" on the August cards
    and not on the July one, so the space has to be optional or only one
    generation matches.
    """
    for fixture, cid in (
        ("energiebe_fixed_aug.pdf", "energiebe_fixed"),
        ("energiebe_variable_aug.pdf", "energiebe_variable"),
        ("energiebe_dynamic_jul.pdf", "energiebe_dynamic"),
    ):
        snap = parse_snapshot(fixture_text(fixture, layout=True), "t://x", cid)
        for key, overlay in snap.dsos.items():
            assert overlay.network_ceiling_eur_per_kwh == pytest.approx(0.3472738), (
                f"{fixture}/{key}"
            )


# ---- month archive (fetch_for_month) ------------------------------------------


def _listing(*months: tuple[str, str]) -> str:
    """The archive listing as the site serves it: one row per month."""
    import json

    return json.dumps(
        {
            "tariffCards": [
                {"date": d, "nameNl": "x", "electricityDocument": url}
                for d, url in months
            ],
            "success": True,
        }
    )


async def test_archive_resolves_the_months_card_from_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contract start date is only worth setting on a supplier that can
    retrieve the signing month's card. energie.be publishes one PDF per month
    per product on its tariff-cards listing, in arrears; a July signing on the
    June card was billed September's formula until this was wired up."""
    from custom_components.be_electricity_prices.providers import energiebe

    fetched: list[str] = []

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        fetched.append(url)
        assert "tariffType=Dynamic" in url and "isProfessional=false" in url
        return _listing(
            ("2026/08", _BLOB + "Augustus_Dynamisch.pdf"),
            ("2026/07", _BLOB + "Juli_Dynamisch.pdf"),
            ("2026/06", _BLOB + "Juni_Dynamisch.pdf"),
        )

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        fetched.append(url)
        return _text()  # the July 2026 card

    monkeypatch.setattr(energiebe, "fetch_text", _fake_fetch_text)
    monkeypatch.setattr(energiebe, "fetch_pdf_text_layout", _fake_pdf)
    snap = await energiebe.fetch_for_month(
        None,  # type: ignore[arg-type]
        "energiebe_dynamic",
        REGION_FLANDERS,
        date(2026, 7, 15),
    )
    assert snap is not None
    assert fetched[-1] == _BLOB + "Juli_Dynamisch.pdf"
    assert snap.publication_label == "juli 2026"
    assert isinstance(snap.energy, DynamicRates)
    # (1,04 x Belpex + 0,50) c€/kWh ex-VAT, stored VAT-inclusive in EUR/kWh.
    assert snap.energy.factor == pytest.approx(1.04 * 1.06)
    assert snap.energy.base == pytest.approx(0.0050 * 1.06)
    assert snap.injection is not None and snap.injection.factor == pytest.approx(1.0)
    assert len(snap.dsos) == 8


async def test_a_november_card_is_downloaded_once_for_its_two_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The November 2026 template is read laid out for its tables and plain
    for its sentences, and each reading downloaded the card again, about a
    megabyte more on every fetch (live check #159). One download serves
    both now. The readings are served through the render hook, as the card
    archive serves them, so the test spends no time laying the card out."""
    from custom_components.be_electricity_prices.providers import _pdf, energiebe
    from tests import FIXTURES

    name = "energiebe_variable_nov.pdf"
    payload = (FIXTURES / name).read_bytes()
    url = _BLOB + "November_Variabel.pdf"
    downloads: list[str] = []

    async def _download(_session: Any, asked: str, **_kw: Any) -> bytes:
        downloads.append(asked)
        return payload

    async def _render(variant: str, _url: str, data: bytes, _renderer: Any) -> str:
        assert data is payload
        return fixture_text(name, layout=variant == "layout")

    monkeypatch.setattr(_pdf, "_fetch_validated_pdf_bytes", _download)
    monkeypatch.setattr(energiebe, "_resolve_card_url", AsyncMock(return_value=url))
    with _pdf.render_through(_render):
        snap = await energiebe.fetch(None, "energiebe_variable", REGION_FLANDERS)  # type: ignore[arg-type]
    assert downloads == [url]
    assert snap.publication_label.lower().startswith("november 2026")


async def test_a_past_month_keeps_a_short_network_table(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A past month's card is what the month is billed on, so a table short
    of an area keeps the card; the month cache bills the missing area on the
    nearest card printing it. The reader refused it, and the month fell back
    to today's card for every area. As the running month's card it is
    refused, as ``fetch`` refuses it."""
    from custom_components.be_electricity_prices.providers import energiebe

    listing = _listing(("2026/07", _BLOB + "Juli_Dynamisch.pdf"))
    monkeypatch.setattr(energiebe, "fetch_text", AsyncMock(return_value=listing))
    monkeypatch.setattr(
        energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_without_limburg())
    )
    freezer.move_to("2026-10-16 12:00:00+02:00")
    snap = await energiebe.fetch_for_month(
        None,  # type: ignore[arg-type]
        "energiebe_dynamic",
        REGION_FLANDERS,
        date(2026, 7, 1),
    )
    assert snap is not None
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_limburg"}
    freezer.move_to("2026-07-20 12:00:00+02:00")
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            REGION_FLANDERS,
            date(2026, 7, 1),
        )
        is None
    )


@pytest.mark.parametrize(
    ("contract", "card"),
    [
        (
            "energiebe_dynamic",
            "Energie_be_ELEK_Particulier_dynamisch_online_6c3d6cd1ad.pdf",
        ),
        (
            "energiebe_variable",
            "Energie_be_ELEK_Particulier_variabel_online_7be4a2a1f9.pdf",
        ),
        ("energiebe_fixed", "Energie_be_ELEK_Particulier_vast_online_78cec40a19.pdf"),
    ],
)
async def test_archive_reads_the_row_of_the_contracts_own_product(
    monkeypatch: pytest.MonkeyPatch, contract: str, card: str
) -> None:
    """On 17 December 2026 the listing answered every product whatever
    tariffType asked for, the Dynamic row first in November: the first row of
    the month gave the variable and fixed contracts the dynamic card."""
    from custom_components.be_electricity_prices.providers import energiebe

    body = (FIXTURES / "energiebe_tariff_cards_2026_12_17.json").read_text()
    monkeypatch.setattr(energiebe, "fetch_text", AsyncMock(return_value=body))
    url = await energiebe._resolve_archive_url(
        None,  # type: ignore[arg-type]
        energiebe._ARCHIVE_TARIFF_TYPE[contract],
        date(2026, 11, 1),
    )
    assert url == _BLOB + card


async def test_archive_answers_none_for_a_month_the_listing_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The running month is never on the listing (published in arrears), and
    that has to come back as None without a PDF fetch: the month cache keeps a
    None row provisional and asks again, where a raised error would be cached
    as a transient failure."""
    from custom_components.be_electricity_prices.providers import energiebe

    pdf_calls: list[str] = []

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        return _listing(("2026/08", _BLOB + "Augustus_Dynamisch.pdf"))

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        pdf_calls.append(url)
        return _text()

    monkeypatch.setattr(energiebe, "fetch_text", _fake_fetch_text)
    monkeypatch.setattr(energiebe, "fetch_pdf_text_layout", _fake_pdf)
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            REGION_FLANDERS,
            date(2026, 9, 1),
        )
        is None
    )
    assert pdf_calls == []


async def test_archive_rejects_a_card_that_names_another_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The card prints no validity date, so the month it names in its title is
    the cross-check: a listing row pointing at the wrong PDF must not bill a
    past month at another month's formula."""
    from custom_components.be_electricity_prices.providers import energiebe

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        return _listing(("2026/03", _BLOB + "Maart_Dynamisch.pdf"))

    async def _fake_pdf(session: object, url: str, **kwargs: object) -> str:
        return _text()  # says "juli 2026"

    monkeypatch.setattr(energiebe, "fetch_text", _fake_fetch_text)
    monkeypatch.setattr(energiebe, "fetch_pdf_text_layout", _fake_pdf)
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            REGION_FLANDERS,
            date(2026, 3, 1),
        )
        is None
    )


async def test_archive_swallows_an_unreadable_or_unreachable_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mid-2025 cards are page images and a listing can go away; either
    is one month's answer, never the whole year's."""
    from custom_components.be_electricity_prices.providers import energiebe
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
        ExtractorError,
    )

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        return _listing(("2025/06", _BLOB + "Juni_2025.pdf"))

    async def _images(session: object, url: str, **kwargs: object) -> str:
        raise CardNotReadableError("card has no text layer")

    monkeypatch.setattr(energiebe, "fetch_text", _fake_fetch_text)
    monkeypatch.setattr(energiebe, "fetch_pdf_text_layout", _images)
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            REGION_FLANDERS,
            date(2025, 6, 1),
        )
        is None
    )

    async def _boom(session: object, url: str, **kwargs: object) -> str:
        raise ExtractorError("listing down")

    monkeypatch.setattr(energiebe, "fetch_text", _boom)
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            REGION_FLANDERS,
            date(2026, 6, 1),
        )
        is None
    )


async def test_archive_is_flanders_only_and_per_product(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each product has its own listing, named by the same tariffType word the
    dynamic one included, and nothing is fetched for a region or contract the
    supplier does not sell."""
    from custom_components.be_electricity_prices.providers import energiebe

    asked: list[str] = []

    async def _fake_fetch_text(session: object, url: str, **kwargs: object) -> str:
        asked.append(url)
        return _listing()

    monkeypatch.setattr(energiebe, "fetch_text", _fake_fetch_text)
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_dynamic",
            "wallonia",
            date(2026, 6, 1),
        )
        is None
    )
    assert (
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            "energiebe_gas",
            REGION_FLANDERS,
            date(2026, 6, 1),
        )
        is None
    )
    assert asked == []
    for contract_id, word in (
        ("energiebe_dynamic", "Dynamic"),
        ("energiebe_variable", "Variable"),
        ("energiebe_fixed", "Fixed"),
    ):
        await energiebe.fetch_for_month(
            None,  # type: ignore[arg-type]
            contract_id,
            REGION_FLANDERS,
            date(2026, 6, 1),
        )
        assert asked[-1].endswith(f"tariffType={word}")
    assert EXTRACTORS["energiebe"].fetch_for_month is energiebe.fetch_for_month


# ---- the November 2026 template --------------------------------------------


def _nov(name: str) -> tuple[str, str]:
    """A November 2026 card's layout reading and plain reading."""
    return fixture_text(name, layout=True), fixture_text(name)


def test_the_november_2026_dynamic_card_is_read() -> None:
    """From November 2026 the prices sit in one row under their column heads
    and the formulas run in three columns, which the layout reading runs
    together: "formule vervullen van onze verplichtingen ... (excl. BTW): (
    1,02 x Belpex + 0,34)". The formulas come off the plain reading. The
    feed-in sentence now comes before the energy one there, and the heading
    the older reader anchored the feed-in on heads the price row, where it
    read the energy formula as the feed-in. The card bundles a professional
    block (1,04 x Belpex + 0,50), which is cut off."""
    layout, plain = _nov("energiebe_dynamic_nov.pdf")
    # Both readings carry "Tariefkaart november 2026 - Professioneel".
    for reading in (layout, plain):
        assert "Professioneel" in reading
        assert "Professioneel" not in _residential(reading)
    snap = parse_snapshot(layout, "t://x", plain=plain)
    assert snap.publication_label == "november 2026"
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(1.02 * 1.06)
    assert energy.base == pytest.approx(0.34 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(15.0)
    injection = snap.injection
    assert injection is not None
    assert injection.factor == pytest.approx(1.01)
    assert injection.base == pytest.approx(-0.0098)
    # "GSC 1,17" and "WKK 0,39" are the row's last two values.
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert snap.taxes.federal_excise == pytest.approx(0.044732)
    # "Fluvius (West)" is printed on the line under its figures.
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    west = snap.dsos[DSO_FLUVIUS_WEST]
    assert west.distribution_single == pytest.approx(0.067)
    assert west.capacity_eur_per_kw_year == pytest.approx(60.53)


def test_the_november_2026_variable_card_is_read() -> None:
    """The variable card's formula breaks across the layout reading's lines
    ("(1,12 x Belpex_RLP + groene stroom en WKK, ...", its "0,80)" two lines
    on), and its feed-in indicative moved from the Zonnestroom row to the
    price row."""
    layout, plain = _nov("energiebe_variable_nov.pdf")
    snap = parse_snapshot(layout, "t://x", "energiebe_variable", plain=plain)
    assert snap.publication_label == "november 2026"
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.rlp_indexed
    assert energy.factor == pytest.approx(1.12 * 1.06)
    assert energy.base == pytest.approx(0.80 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    injection = snap.injection
    assert injection is not None and injection.spp_indexed
    assert injection.factor == pytest.approx(0.60)
    assert injection.base == pytest.approx(-0.008)
    assert injection.current == pytest.approx(0.0483)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_the_november_2026_fixed_card_is_read() -> None:
    """The fixed card took the new template at 17:18 UTC on 3 November 2026,
    hours after the other two. Its rate and standing charge sit in the price
    row, where the older reader looked for "Energieprijs 23,12" and met the
    column heads (issue #155). The rate stays VAT inclusive: the card says so
    of every price it does not mark."""
    layout, plain = _nov("energiebe_fixed_nov.pdf")
    snap = parse_snapshot(layout, "t://x", "energiebe_fixed", plain=plain)
    assert snap.publication_label == "november 2026"
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert energy.single == pytest.approx(0.2312)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    injection = snap.injection
    assert injection is not None and injection.spp_indexed
    assert injection.factor == pytest.approx(0.60)
    assert injection.base == pytest.approx(-0.008)
    assert injection.current == pytest.approx(0.0483)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert snap.taxes.federal_excise == pytest.approx(0.044732)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


@pytest.mark.parametrize(
    ("name", "contract", "match"),
    [
        (
            "energiebe_variable_nov.pdf",
            "energiebe_fixed",
            "indexed \\(variable/dynamic\\) card",
        ),
        (
            "energiebe_dynamic_nov.pdf",
            "energiebe_fixed",
            "indexed \\(variable/dynamic\\) card",
        ),
        ("energiebe_fixed_nov.pdf", "energiebe_variable", "variable energy formula"),
        ("energiebe_fixed_nov.pdf", "energiebe_dynamic", "energie.be energy formula"),
    ],
)
def test_november_2026_fixed_and_indexed_cards_are_not_interchangeable(
    name: str, contract: str, match: str
) -> None:
    """The guard of test_a_fixed_card_and_an_indexed_card_are_not_interchangeable
    on the new template. Its formula check reads the plain text there: the
    layout reading breaks an indexed card's formula apart, which would leave
    the "vaste prijs" wording as the only check refusing such a card."""
    layout, plain = _nov(name)
    with pytest.raises(ExtractorError, match=match):
        parse_snapshot(layout, "t://x", contract, plain=plain)


_FIXED_PRICE = "18,26 looptijd van het contract .\n(c€/kWh)"
_ZONNESTROOM = "3,43 een variabele terugleververgoeding volgens de formule:\n(c€/kWh)"


@pytest.mark.parametrize(
    ("name", "contract", "printed", "restated"),
    [
        (
            "energiebe_fixed_aug.pdf",
            "energiebe_fixed",
            _FIXED_PRICE,
            _FIXED_PRICE.replace("18,26", "0,1826").replace("(c€/kWh)", "(€/kWh)"),
        ),
        ("energiebe_fixed_aug.pdf", "energiebe_fixed", _FIXED_PRICE, "18,26 looptijd"),
        (
            "energiebe_fixed_aug.pdf",
            "energiebe_fixed",
            _ZONNESTROOM,
            _ZONNESTROOM.replace("3,43", "0,0343").replace("(c€/kWh)", "(€/kWh)"),
        ),
        (
            "energiebe_variable_aug.pdf",
            "energiebe_variable",
            _ZONNESTROOM,
            _ZONNESTROOM.replace("3,43", "0,0343").replace("(c€/kWh)", "(€/kWh)"),
        ),
    ],
    ids=["fixed price", "fixed price unsaid", "fixed feed-in", "variable feed-in"],
)
def test_a_price_restated_in_another_unit_is_refused(
    name: str, contract: str, printed: str, restated: str
) -> None:
    """The bracket under a price is the only statement of its unit: read
    without it, a price restated in €/kWh was a hundredth of itself."""
    text = fixture_text(name, layout=True)
    assert printed in text
    parse_snapshot(text, "t://x", contract)
    with pytest.raises(ExtractorError, match="expected 'c€/kWh'"):
        parse_snapshot(text.replace(printed, restated), "t://x", contract)


def _restated(text: str, pattern: str, restated: str) -> str:
    """``text`` with the one statement ``pattern`` finds restated. Found by
    pattern, not spelled out: pypdf 6.20 prints the fixed card's row
    "23,12c€/kWh 35€/jaar", pypdf 7 "23,12 c€/kWh 35 €/jaar"."""
    changed, found = re.subn(pattern, restated, text)
    assert found == 1, (pattern, found)
    return changed


# The fixed card's row on the plain reading, each value with its unit.
@pytest.mark.parametrize(
    ("pattern", "restated"),
    [
        (r"23,12[ \t]*c€/kWh", "0,2312 €/kWh"),
        (r"35[ \t]*€/jaar", "2,92 €/maand"),
        (r"\n4,83\nc€/kWh", "\n0,0483\n€/kWh"),
        (r"(?<=c€/kWh)([ \t]*35)[ \t]*€/jaar", r"\1"),
    ],
    ids=["price", "fee", "feed-in", "unit missing"],
)
def test_a_november_2026_row_restated_in_another_unit_is_refused(
    pattern: str, restated: str
) -> None:
    """Each value of the price row is printed with its unit, its only
    statement: restated in another, or with none, the card is refused."""
    layout, plain = _nov("energiebe_fixed_nov.pdf")
    parse_snapshot(layout, "t://x", "energiebe_fixed", plain=plain)
    with pytest.raises(ExtractorError, match="price row"):
        parse_snapshot(
            layout,
            "t://x",
            "energiebe_fixed",
            plain=_restated(plain, pattern, restated),
        )


def test_a_november_2026_row_s_fee_unit_is_held_to_a_year_alone() -> None:
    """As the older template's standing charge is: a render dropping the
    € of "€/jaar" leaves the card read."""
    layout, plain = _nov("energiebe_fixed_nov.pdf")
    text = _restated(plain, r"(?<=35)([ \t]*)€/jaar", r"\1?/jaar")
    snap = parse_snapshot(layout, "t://x", "energiebe_fixed", plain=text)
    assert snap.energy.yearly_fixed_fee == pytest.approx(35.0)


def test_the_price_row_is_read_by_its_heads_not_by_position() -> None:
    """The plain reading lists the heads in the order of the values under
    them, the fixed card's levies first. With the standing charge's head and
    value put before the price's, each is still read under its own head,
    where a reader by position would take 35 €/jaar for the price."""
    layout, plain = _nov("energiebe_fixed_nov.pdf")
    heads = "GSC WKKEnergieprijs Vaste vergoeding"
    assert heads in plain
    swapped = _restated(
        plain.replace(heads, "GSC WKKVaste vergoeding Energieprijs"),
        r"(23,12)([ \t]*c€/kWh)([ \t]*)(35)([ \t]*€/jaar)",
        r"\4\5\3\1\2",
    )
    snap = parse_snapshot(layout, "t://x", "energiebe_fixed", plain=swapped)
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.2312)
    assert snap.energy.yearly_fixed_fee == pytest.approx(35.0)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    with pytest.raises(ExtractorError, match="heads"):
        parse_snapshot(
            layout,
            "t://x",
            "energiebe_fixed",
            plain=plain.replace(heads, "GSC GSCEnergieprijs Vaste vergoeding"),
        )


def test_a_row_value_on_the_next_line_is_never_read_as_a_levy() -> None:
    """The December 2026 dynamic card prints its feed-in figure on the line
    under the other four values of the row. Read across the line break the
    values went by position: the feed-in 8,49 here became the WKK levy and
    the green certificate 1,17 the feed-in. The row comes off the plain
    reading, by its heads, whatever the layout reading makes of it."""
    layout, plain = _nov("energiebe_dynamic_nov.pdf")
    row = "19,83 15 8,49 1,17 0,39"
    assert row in layout
    moved = layout.replace(row, "19,83 15 1,17 0,39\n8,49")
    snap = parse_snapshot(moved, "t://x", plain=plain)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert snap.energy.yearly_fixed_fee == pytest.approx(15.0)


def _dec(card: str) -> SupplierSnapshot:
    """A December 2026 card, read off its two readings."""
    name = f"energiebe_{card}_dec.pdf"
    return parse_snapshot(
        fixture_text(name, layout=True),
        "t://x",
        f"energiebe_{card}",
        plain=fixture_text(name),
    )


def test_the_december_2026_dynamic_card_is_read() -> None:
    """The December 2026 cards keep the November heading line, and the
    dynamic one prints its feed-in figure 7,78 on the line under the other
    values, where it was read as the WKK levy: taxes of 12,64 c€/kWh where
    the card bills 6,03."""
    snap = _dec("dynamic")
    assert snap.publication_label == "december 2026"
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.factor == pytest.approx(1.02 * 1.06)
    assert energy.base == pytest.approx(0.34 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(15.0)
    injection = snap.injection
    assert injection is not None
    assert injection.factor == pytest.approx(1.01)
    assert injection.base == pytest.approx(-0.0098)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert snap.taxes.federal_excise == pytest.approx(0.044732)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_the_december_2026_fixed_card_is_read() -> None:
    """The fixed card prints its levies on the first line under the heads
    and its rate, standing charge and feed-in on the next, where they were
    read as an energy price of 0,0117, a standing charge of 0,39 and levies
    of 39,41 c€/kWh."""
    snap = _dec("fixed")
    assert snap.publication_label == "december 2026"
    energy = snap.energy
    assert isinstance(energy, FixedRates)
    assert energy.single == pytest.approx(0.2083)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    injection = snap.injection
    assert injection is not None and injection.spp_indexed
    assert injection.current == pytest.approx(0.0441)
    assert injection.factor == pytest.approx(0.60)
    assert injection.base == pytest.approx(-0.008)
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


def test_the_december_2026_variable_card_is_read() -> None:
    """The variable card's feed-in figure is on the next line too, and its
    feed-in sentence drops the closing parenthesis, "(0,60 x Belpex_SPP –
    0,80 c€/kWh.", which kept the card from being read at all."""
    snap = _dec("variable")
    assert snap.publication_label == "december 2026"
    energy = snap.energy
    assert isinstance(energy, SpotMonthlyRates)
    assert energy.rlp_indexed
    assert energy.factor == pytest.approx(1.12 * 1.06)
    assert energy.base == pytest.approx(0.80 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    injection = snap.injection
    assert injection is not None and injection.spp_indexed
    assert injection.current == pytest.approx(0.0441)
    assert injection.factor == pytest.approx(0.60)
    assert injection.base == pytest.approx(-0.008)
    assert injection.formula == "(0,60 x Belpex_SPP – 0,80)"
    assert snap.taxes.flanders_renewables == pytest.approx(0.0156)
    assert set(snap.dsos) == set(FLUVIUS_KEYS)


@pytest.mark.parametrize(
    ("card", "levy", "feed_in"),
    [
        ("dynamic", "0,39", "7,78"),
        ("dynamic", "1,17", "7,78"),
        ("fixed", "0,39", "4,41"),
        ("fixed", "1,17", "4,41"),
        ("variable", "0,39", "4,41"),
        ("variable", "1,17", "4,41"),
    ],
)
def test_an_absurd_green_levy_is_refused(card: str, levy: str, feed_in: str) -> None:
    """GSC plus WKK print 1,56 c€/kWh on every card: the card's feed-in
    figure read in the place of either, as the dynamic card's 7,78 once was
    for WKK, is refused rather than billed, on the fixed and variable cards
    too, where it gives 4,80 or 5,58."""
    name = f"energiebe_{card}_dec.pdf"
    layout, plain = fixture_text(name, layout=True), fixture_text(name)
    misread = _restated(plain, rf"(?<=\n){levy}(?=\nc€/kWh)", feed_in)
    with pytest.raises(ExtractorError, match="GSC and WKK"):
        parse_snapshot(layout, "t://x", f"energiebe_{card}", plain=misread)


@pytest.mark.parametrize(
    ("card", "printed", "restated"),
    [
        ("dynamic", "18,59\nc€/kWh", "19,59\nc€/kWh"),
        ("dynamic", "methodologie: 16,86", "methodologie: 15,86"),
        ("variable", "20,87\nc€/kWh", "21,87\nc€/kWh"),
        ("variable", "methodologie): 16,86", "methodologie): 17,86"),
    ],
    ids=["dynamic price", "dynamic index", "variable price", "variable index"],
)
def test_an_energy_price_that_is_not_the_formula_s_is_refused(
    card: str, printed: str, restated: str
) -> None:
    """The indexed cards print their price at the index they name: 18,59
    c€/kWh is (1,02 x 16,86 + 0,34) x 1,06 on the December 2026 dynamic card.
    A price or an index that does not agree with the formula, to the cent the
    two are rounded to, is a misread."""
    name = f"energiebe_{card}_dec.pdf"
    layout, plain = fixture_text(name, layout=True), fixture_text(name)
    # The dynamic card's professional block, cut off, prints the same index.
    assert _residential(plain).count(printed) == 1
    with pytest.raises(ExtractorError, match="printed energy price"):
        parse_snapshot(
            layout,
            "t://x",
            f"energiebe_{card}",
            plain=plain.replace(printed, restated, 1),
        )


def test_a_feed_in_formula_without_its_parenthesis_needs_its_unit() -> None:
    """The missing parenthesis is taken only where "c€/kWh" follows the
    base on the same line: with another unit there the feed-in formula is
    not read at all, and the card is refused for lacking it."""
    name = "energiebe_variable_dec.pdf"
    layout, plain = fixture_text(name, layout=True), fixture_text(name)
    # One blank before the unit on pypdf 7, two on pypdf 6.20.
    restated = _restated(
        plain, r"(\(0,60 x Belpex_SPP – 0,80)([ \t]+)c€/kWh\.", r"\1\2€/MWh."
    )
    with pytest.raises(ExtractorError, match="injection indicative row not found"):
        parse_snapshot(layout, "t://x", "energiebe_variable", plain=restated)


def test_a_november_2026_card_without_its_plain_text_is_refused() -> None:
    layout, _plain = _nov("energiebe_dynamic_nov.pdf")
    with pytest.raises(ExtractorError, match="plain text"):
        parse_snapshot(layout, "t://x")


@pytest.mark.parametrize(
    ("name", "plain_read"),
    [("energiebe_dynamic_nov.pdf", True), ("energiebe_dynamic_oct.pdf", False)],
)
async def test_the_plain_text_is_fetched_for_the_november_2026_template_only(
    monkeypatch: pytest.MonkeyPatch, name: str, plain_read: bool
) -> None:
    """The plain reading is a second download of the card, so it is asked for
    only when the layout reading shows the November price row."""
    from custom_components.be_electricity_prices.providers import energiebe

    asked: list[str] = []

    async def layout(_session: Any, _url: str, **_kw: Any) -> str:
        return fixture_text(name, layout=True)

    async def plain(_session: Any, url: str, **_kw: Any) -> str:
        asked.append(url)
        return fixture_text(name)

    monkeypatch.setattr(energiebe, "fetch_pdf_text_layout", layout)
    monkeypatch.setattr(energiebe, "fetch_pdf_text", plain)
    snap = await energiebe.fetch(None, "energiebe_dynamic", REGION_FLANDERS)  # type: ignore[arg-type]
    assert bool(asked) is plain_read
    assert snap.publication_label == ("november 2026" if plain_read else "oktober 2026")


def _parse_restated(
    card: str, printed: str = "", restated: str = ""
) -> SupplierSnapshot:
    """The fixture ``card`` with ``printed`` restated as ``restated`` in the
    reading its formulas come off, the plain one on the November template."""
    name = f"energiebe_{card}.pdf"
    contract = f"energiebe_{card.split('_')[0]}"
    layout = fixture_text(name, layout=True)
    if not card.endswith("_nov"):
        assert printed in _residential(layout)
        return parse_snapshot(layout.replace(printed, restated), "t://x", contract)
    plain = fixture_text(name)
    assert printed in _residential(plain)
    text = plain.replace(printed, restated)
    return parse_snapshot(layout, "t://x", contract, plain=text)


# What each formula reads on the untouched card, (factor, base) as stored.
_UNTOUCHED = {
    ("dynamic_oct", "energy"): (1.02 * 1.06, 0.0049 * 1.06),
    ("dynamic_nov", "energy"): (1.02 * 1.06, 0.0034 * 1.06),
    ("variable_aug", "energy"): (1.12 * 1.06, 0.008 * 1.06),
    ("variable_nov", "energy"): (1.12 * 1.06, 0.008 * 1.06),
    ("dynamic_oct", "injection"): (1.01, -0.0098),
    ("dynamic_nov", "injection"): (1.01, -0.0098),
    ("fixed_aug", "injection"): (0.60, -0.008),
    ("fixed_nov", "injection"): (0.60, -0.008),
}


@pytest.mark.parametrize(
    ("card", "leg", "printed", "restated", "refusal"),
    [
        # The unit after each reader's formula, on each template.
        ("dynamic_oct", "energy", "0,49) c€/kWh", "0,49) EUR/MWh", "unit is 'EUR/MWh'"),
        (
            "dynamic_nov",
            "energy",
            "0,34) c€/\nkWh",
            "0,34) EUR/MWh",
            "unit is 'EUR/MWh'",
        ),
        (
            "variable_aug",
            "energy",
            "+ 0,80) c€/kWh",
            "+ 0,80) €/kWh",
            "unit is '€/kWh'",
        ),
        (
            "variable_nov",
            "energy",
            "+ \n0,80) c€/kWh",
            "+ \n0,80) EUR/MWh",
            "unit is 'EUR/MWh'",
        ),
        (
            "dynamic_oct",
            "injection",
            "0,98) c€/kWh",
            "0,98) EUR/MWh",
            "unit is 'EUR/MWh'",
        ),
        (
            "dynamic_nov",
            "injection",
            "0,98) \nc€/kWh",
            "0,98) \nEUR/MWh",
            "unit is 'EUR/MWh'",
        ),
        ("fixed_aug", "injection", "0,80) c€/kWh", "0,80) €/kWh", "unit is '€/kWh'"),
        (
            "fixed_nov",
            "injection",
            "0,80) c€/kWh",
            "0,80) EUR/MWh",
            "unit is 'EUR/MWh'",
        ),
        # Without its own unit, not the price column's "(c€/kWh)" heading
        # the layout reading puts on the next line.
        ("variable_aug", "energy", "+ 0,80) c€/kWh.", "+ 0,80).", "unit is None"),
        # The unit of the index value each price is worked out at.
        (
            "dynamic_oct",
            "energy",
            ": 15,09 c€/kWh",
            ": 150,9 €/MWh",
            "index unit is '€/MWh'",
        ),
        (
            "variable_nov",
            "energy",
            ": 18,00 c€/kWh",
            ": 180,0 €/MWh",
            "index unit is '€/MWh'",
        ),
        (
            "dynamic_oct",
            "injection",
            ": 7,95 c€/kWh",
            ": 79,5 EUR/MWh",
            "index unit is 'EUR/MWh'",
        ),
        (
            "dynamic_nov",
            "injection",
            ": 9,38 c€/kWh",
            ": 93,8 EUR/MWh",
            "index unit is 'EUR/MWh'",
        ),
        ("fixed_aug", "injection", "): 7,05 c€/kWh", ").", "index unit is None"),
    ],
)
def test_a_formula_stated_in_another_unit_is_refused(
    card: str, leg: str, printed: str, restated: str, refusal: str
) -> None:
    """Every card prints the unit of its formulas right after the closing
    parenthesis, "c€/kWh", and gives the index value its price is worked out
    at in c€/kWh too, the scale the readers take both on. Restated in EUR/MWh
    a formula would parse clean with its base ten times too large, so a card
    stating anything else, or nothing, is refused. One case per reader on
    each template; "12,75c €/kWh" on the untouched August variable card is
    the other spelling the cards print."""
    snap = _parse_restated(card)
    rates: Any = snap.energy if leg == "energy" else snap.injection
    assert (rates.factor, rates.base) == pytest.approx(_UNTOUCHED[card, leg])
    with pytest.raises(ExtractorError, match=f"the {leg} formula's {refusal}"):
        _parse_restated(card, printed, restated)


# ---- the cards of 16 December 2026 ----------------------------------------------


def _combined(kind: str, **kwargs: Any) -> Any:
    """The card the contracts API named for ``kind`` on 17 December 2026,
    the electricity card with its feed-in page after it, read as ``fetch``
    reads it."""
    from custom_components.be_electricity_prices.providers import energiebe

    name = f"energiebe_{kind}_dec_combined.pdf"
    return energiebe.parse_snapshot(
        fixture_text(name, layout=True),
        "test://energiebe",
        f"energiebe_{kind}",
        plain=fixture_text(name),
        words=fixture_text(name, words=True),
        **kwargs,
    )


def test_the_contracts_api_names_the_combined_card() -> None:
    """On 17 December 2026 each residential entry dropped tariffDocument for
    one document per energy and leg; the electricity card with the feed-in
    is the one read."""
    body = (FIXTURES / "energiebe_contracts_2026_12_17.json").read_text()
    assert _resolve(body, "Variable") == (
        _BLOB + "elec_plus_injection_variable_residential_653aaf132d_cfab6c1b95.pdf"
    )
    assert _resolve(body, "Fixed") == (
        _BLOB + "elec_plus_injection_fixed_residential_9935f46e17_482b8e3a93.pdf"
    )


def test_an_answer_of_before_17_december_still_names_its_card() -> None:
    """The card archive's rows of September to mid-December 2026 hold the
    contracts API's answer as it was, each entry naming its card as
    tariffDocument; their replay reads the card that answer named. A key of
    the 17 December shape wins where an entry names both."""
    import json

    body = (FIXTURES / "energiebe_contracts_2026_11.json").read_text()
    assert _resolve(body, "Variable") == (
        _BLOB + "Energie_be_Elek_Particulier_845a8a2ff1.pdf"
    )
    assert _resolve(body, "Fixed") == (
        _BLOB + "VAST_Energie_be_RES_ELEK_pdf_f716a0f366.pdf"
    )
    both = json.loads((FIXTURES / "energiebe_contracts_2026_12_17.json").read_text())
    for contract in both["contracts"]:
        contract["contractTypeElRes"]["tariffDocument"] = (
            _BLOB + "Energie_be_Elek_Particulier_845a8a2ff1.pdf"
        )
    assert _resolve(json.dumps(both), "Variable") == (
        _BLOB + "elec_plus_injection_variable_residential_653aaf132d_cfab6c1b95.pdf"
    )


def test_a_card_the_older_answer_names_off_energie_be_s_host_is_none() -> None:
    """The old key is held to the card host as the new one is: a document
    it names elsewhere is no card of energie.be's."""
    import json

    old = json.loads((FIXTURES / "energiebe_contracts_2026_11.json").read_text())
    for contract in old["contracts"]:
        contract["contractTypeElRes"]["tariffDocument"] = "https://evil.test/card.pdf"
    with pytest.raises(ExtractorError, match="no residential Variable card"):
        _resolve(json.dumps(old), "Variable")


def test_the_archive_reads_the_combined_card_where_a_month_has_one() -> None:
    """The month's electricity card held the feed-in until December 2026,
    whose row names the combined card beside it."""
    import asyncio

    from custom_components.be_electricity_prices.providers import energiebe

    body = (FIXTURES / "energiebe_tariff_cards_2026_12_17.json").read_text()

    async def _month(month: date) -> str | None:
        with patch.object(energiebe, "fetch_text", AsyncMock(return_value=body)):
            return await energiebe._resolve_archive_url(None, "Fixed", month)  # type: ignore[arg-type]

    assert asyncio.run(_month(date(2026, 12, 1))) == (
        _BLOB + "elec_plus_injection_fixed_residential_9935f46e17_482b8e3a93.pdf"
    )
    assert asyncio.run(_month(date(2026, 11, 1))) == (
        _BLOB + "Energie_be_ELEK_Particulier_vast_online_78cec40a19.pdf"
    )


def test_the_december_fixed_card_reads_as_the_one_it_replaced() -> None:
    """Put up on 16 December 2026, it prints the levies above the price and
    the standing charge, two lines the layout reading cannot assign to their
    columns, and its heads out of order on the plain reading. Read off the
    words' positions it is the card it replaced, figure for figure."""
    from dataclasses import asdict

    from custom_components.be_electricity_prices.providers import energiebe

    new = _combined("fixed")
    old = energiebe.parse_snapshot(
        fixture_text("energiebe_fixed_dec.pdf", layout=True),
        "test://energiebe",
        "energiebe_fixed",
        plain=fixture_text("energiebe_fixed_dec.pdf"),
    )
    assert asdict(new) == asdict(old)
    assert new.energy.single == pytest.approx(0.2083)
    assert new.injection is not None
    assert new.injection.current == pytest.approx(0.0441)


@pytest.mark.parametrize(
    ("kind", "printed", "worked"),
    [("variable", "20.87", "18.76"), ("dynamic", "18.59", "16.83")],
)
def test_a_december_indexed_card_whose_price_is_not_its_formula_is_refused(
    kind: str, printed: str, worked: str
) -> None:
    """The variable and dynamic cards put up on 16 December 2026 print the
    price the cards before them did, at an index of 16,86 c€/kWh, but name
    15,09 after the formula, and the dynamic one a base of 0,49 for 0,34:
    the card does not agree with itself and is not billed."""
    with pytest.raises(
        ExtractorError,
        match=f"printed energy price {printed} is not the formula's {worked}",
    ):
        _combined(kind)


def test_a_december_card_read_without_its_word_positions_is_refused() -> None:
    from custom_components.be_electricity_prices.providers import energiebe

    name = "energiebe_fixed_dec_combined.pdf"
    with pytest.raises(ExtractorError, match="without its plain text and word"):
        energiebe.parse_snapshot(
            fixture_text(name, layout=True),
            "test://energiebe",
            "energiebe_fixed",
            plain=fixture_text(name),
        )


def test_a_price_off_its_column_or_its_unit_is_refused() -> None:
    """Each value and its unit are the first two words under their head, so
    a value moved out of its column or a unit restated is refused."""
    from custom_components.be_electricity_prices.providers._energiebe_row import (
        price_row_by_position,
    )

    name = "energiebe_fixed_dec_combined.pdf"
    words, plain = fixture_text(name, words=True), fixture_text(name)
    assert price_row_by_position(words, plain).fee == 35.0
    with pytest.raises(ExtractorError, match="'€/maand' for Vaste vergoeding"):
        price_row_by_position(words.replace("\t€/jaar", "\t€/maand", 1), plain)
    lines = words.splitlines()
    moved = next(i for i, line in enumerate(lines) if line.endswith("\t35"))
    top, _x0, text = lines[moved].split("\t")
    lines[moved] = f"{top}\t600.0\t{text}"
    with pytest.raises(ExtractorError, match="no price under 'Vaste vergoeding'"):
        price_row_by_position("\n".join(lines), plain)
    with pytest.raises(ExtractorError, match="a word read as"):
        price_row_by_position("not a number\t46.0\tEnergieprijs", plain)
    with pytest.raises(ExtractorError, match="feed-in price not found"):
        price_row_by_position(words, plain.replace("Terugleververgoeding", "x"))


def test_a_crafted_feed_in_heading_is_read_in_time_linear_in_its_length() -> None:
    """The feed-in heading's pattern runs over the whole plain reading. A
    long run of blanks after the heading with no figure, or a long run of
    headings, must not take time in its square."""
    from custom_components.be_electricity_prices.providers._energiebe_row import (
        _FEED_IN_RE,
    )

    def timed(text: str) -> float:
        """The best of five reads: whatever else runs holds one up."""
        times = []
        for _ in range(5):
            start = time.perf_counter()
            _FEED_IN_RE.search(text)
            times.append(time.perf_counter() - start)
        return min(times)

    for unit in ("Terugleververgoeding\n" + " " * 50, "Terugleververgoeding\n"):
        small = timed(unit * 2_000)
        large = timed(unit * 32_000)
        assert large < max(small, 1e-4) * 64, (unit[:25], small, large)


async def test_a_december_card_is_downloaded_once_for_its_three_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cards of 16 December 2026 are read laid out, plain and by word
    position, off the one download, and the fixed one is priced off the
    contracts API's combined card."""
    from custom_components.be_electricity_prices.providers import _pdf, energiebe

    name = "energiebe_fixed_dec_combined.pdf"
    payload = (FIXTURES / name).read_bytes()
    body = (FIXTURES / "energiebe_contracts_2026_12_17.json").read_text()
    downloads: list[str] = []
    variants: list[str] = []

    async def _download(_session: Any, asked: str, **_kw: Any) -> bytes:
        downloads.append(asked)
        return payload

    async def _render(variant: str, _url: str, data: bytes, _renderer: Any) -> str:
        assert data is payload
        variants.append(variant)
        return fixture_text(name, layout=variant == "layout", words=variant == "words")

    monkeypatch.setattr(_pdf, "_fetch_validated_pdf_bytes", _download)
    monkeypatch.setattr(energiebe, "fetch_text", AsyncMock(return_value=body))
    with _pdf.render_through(_render):
        snap = await energiebe.fetch(None, "energiebe_fixed", REGION_FLANDERS)  # type: ignore[arg-type]
    assert downloads == [
        _BLOB + "elec_plus_injection_fixed_residential_9935f46e17_482b8e3a93.pdf"
    ]
    assert variants == ["layout", "plain", "words"]
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.2083)
