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

"""Fixture-based tests for the Frank Energie extractor."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_electricity_prices import (
    snapshot_resolve,
)
from custom_components.be_electricity_prices.const import FLUVIUS_KEYS, REGION_FLANDERS
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    effective_kind,
    frank,
    offers_quarter_hourly,
)
from custom_components.be_electricity_prices.providers._frank_variable import (
    variable_energy,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settlement_grid import (
    resolve_settlement_grid,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.frank import (
    _card_select,
    _matches_suffix,
    parse_snapshot,
)
from tests import fixture_text

# A Frank card laid out with no text cached took up to 55 s on a loaded
# Raspberry Pi 4, too close to the suite's 60 s.
pytestmark = pytest.mark.timeout(180)


def _text() -> str:
    return fixture_text("frank_dynamic_apr.pdf", layout=True)


def _snap() -> SupplierSnapshot:
    return parse_snapshot(
        _text(),
        "test://frank-apr",
        "frank_dynamic",
        "april 2026",
    )


def test_energy_is_dynamic_rates() -> None:
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)


def test_dynamic_bills_per_clock_hour() -> None:
    """Frank settles on the hourly Belpex, so the contract belongs on the
    hourly ENTSO-E product. Unpinned until now: nothing in this file read
    ``quarter_hourly``, so a flip would have gone green."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is False


def test_energy_formula_factor() -> None:
    """(0,1068 x BELPEX + 1,500) x 1,06 => factor = 0.1068 * 1.06 * 10."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(0.1068 * 1.06 * 10.0)


def test_energy_formula_base() -> None:
    """base = 1.500 * 1.06 / 100."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.base == pytest.approx(1.500 * 1.06 / 100.0)


def test_yearly_fixed_fee() -> None:
    """2,92 EUR/month => 35.04 EUR/year."""
    snap = _snap()
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(2.92 * 12.0)


def test_dsos_cover_all_eight_fluvius_subareas() -> None:
    snap = _snap()
    expected = set(FLUVIUS_KEYS)
    assert set(snap.dsos) == expected


def _without_limburg() -> str:
    lines = _text().splitlines()
    kept = [line for line in lines if "Limburg" not in line]
    assert len(kept) < len(lines)
    return "\n".join(kept)


def _served(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    resolve = AsyncMock(return_value=("test://frank-apr", "april 2026"))
    monkeypatch.setattr(frank, "_resolve_pdf_url", resolve)
    monkeypatch.setattr(frank, "fetch_pdf_text_layout", AsyncMock(return_value=text))


async def test_a_live_card_missing_a_fluvius_row_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial table used to be adopted, persisted and shared: the entry on
    the missing area then hit a KeyError on every tick with no Repairs card,
    while the last good card was gone from the cache. The reader leaves the
    area out and the live card is refused for it."""
    short = _without_limburg()
    snap = parse_snapshot(short, "test://frank-apr", "frank_dynamic", "april 2026")
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_limburg"}
    _served(monkeypatch, short)
    with pytest.raises(
        ExtractorError, match=r"DSO rows not found for \['fluvius_limburg'\]"
    ):
        await frank.fetch(None, "frank_dynamic", REGION_FLANDERS)  # type: ignore[arg-type]


async def test_a_past_month_keeps_a_short_network_table(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A past month's card is what the month is billed on, so a table short
    of an area keeps the card; the month cache bills the missing area on the
    nearest card printing it. The reader refused it, and the month fell back
    to today's card for every area. As the running month's card it is
    refused, as ``fetch`` refuses it."""
    _served(monkeypatch, _without_limburg())
    freezer.move_to("2026-10-16 12:00:00+02:00")
    snap = await frank.fetch_for_month(
        None,  # type: ignore[arg-type]
        "frank_dynamic",
        REGION_FLANDERS,
        date(2026, 4, 1),
    )
    assert snap is not None
    assert set(snap.dsos) == FLUVIUS_KEYS - {"fluvius_limburg"}
    freezer.move_to("2026-04-20 12:00:00+02:00")
    assert (
        await frank.fetch_for_month(
            None,  # type: ignore[arg-type]
            "frank_dynamic",
            REGION_FLANDERS,
            date(2026, 4, 1),
        )
        is None
    )


def test_a_misprinted_zenne_dijle_label_still_reads() -> None:
    """The January 2026 card prints the area as "Zenne-Dijke", its figures in
    place under the misprint. The strict table check refused that whole card,
    which left its five archive rows unreplayable and billed a January
    signing cohort on the current card's taxes instead."""
    text = _text()
    assert text.count("Zenne-Dijle") == 2
    misprinted = parse_snapshot(
        text.replace("Zenne-Dijle", "Zenne-Dijke"),
        "test://frank-apr",
        "frank_dynamic",
        "april 2026",
    )
    assert misprinted.dsos["fluvius_zenne_dijle"] == _snap().dsos["fluvius_zenne_dijle"]


def test_dso_antwerpen_distribution() -> None:
    """Antwerpen digital meter: normaal 5,35 ct/kWh, excl nacht 4,81 ct/kWh."""
    snap = _snap()
    a = snap.dsos["fluvius_antwerpen"]
    assert a.distribution_single == pytest.approx(5.35 / 100.0)
    assert a.distribution_exclusive_night == pytest.approx(4.81 / 100.0)


def test_dso_antwerpen_capacity_and_databeheer() -> None:
    snap = _snap()
    a = snap.dsos["fluvius_antwerpen"]
    assert a.capacity_eur_per_kw_year == pytest.approx(52.37)
    assert a.data_management_per_year == pytest.approx(18.92)


def test_dso_transport_is_zero() -> None:
    """Transport is bundled into distribution on Frank Energie's card."""
    snap = _snap()
    for overlay in snap.dsos.values():
        assert overlay.transport == 0.0


def test_dso_kempen_despite_bracket_artifact() -> None:
    """The PDF renders 'Fluvius [Kempen)' with a mismatched bracket."""
    snap = _snap()
    assert "fluvius_iveka" in snap.dsos
    k = snap.dsos["fluvius_iveka"]
    assert k.distribution_single == pytest.approx(6.34 / 100.0)


def test_taxes_federal_excise() -> None:
    """5,0328 EURct/kWh VAT-inclusive."""
    snap = _snap()
    assert snap.taxes.federal_excise == pytest.approx(5.0328 / 100.0)


def test_taxes_energy_contribution() -> None:
    snap = _snap()
    assert snap.taxes.energy_contribution == pytest.approx(0.2042 / 100.0)


def test_dot_decimal_render_matches_comma() -> None:
    # A dot-decimal PDF re-render must extract identical values, not
    # truncate a mandatory tax row / the VAT multiplier to the integer
    # part as the comma-only regex did.
    comma = _snap()
    dot = parse_snapshot(
        _text().replace(",", "."), "test://frank-apr", "frank_dynamic", "april 2026"
    )
    assert dot.taxes.energy_contribution == pytest.approx(
        comma.taxes.energy_contribution
    )
    assert dot.taxes.federal_excise == pytest.approx(comma.taxes.federal_excise)
    assert isinstance(dot.energy, DynamicRates)
    assert isinstance(comma.energy, DynamicRates)
    assert dot.energy.factor == pytest.approx(comma.energy.factor)
    assert dot.energy.base == pytest.approx(comma.energy.base)


def test_august_card_drops_the_energy_contribution_row() -> None:
    # The federal "bijdrage op de energie" fell to zero on 2026-08-01 and
    # Frank deleted the row from the card. Parsing must still succeed and
    # report a zero contribution instead of taking the supplier offline.
    snap = parse_snapshot(
        fixture_text("frank_dynamic_aug.pdf", layout=True),
        "test://frank-aug",
        "frank_dynamic",
        "augustus 2026",
    )
    assert "Bijdrage op Energie" not in fixture_text(
        "frank_dynamic_aug.pdf", layout=True
    )
    assert snap.taxes.energy_contribution == 0.0
    # The excise moved in the same reform and is still billed.
    assert snap.taxes.federal_excise == pytest.approx(4.876 / 100.0)
    assert snap.taxes.flanders_renewables == pytest.approx((1.166 + 0.371) / 100.0)


def test_missing_federal_excise_is_fatal() -> None:
    # The excise is still billed, so a miss there is a real layout drift
    # and must not be softened along with the abolished contribution.
    text = _text().replace("Bijzondere accijns", "XXX")
    with pytest.raises(ExtractorError, match="tax block"):
        parse_snapshot(text, "test://frank-apr", "frank_dynamic", "april 2026")


def test_missing_monthly_fee_is_fatal() -> None:
    # The Abonnementskost standing charge is mandatory; a miss must raise.
    text = _text().replace("Abonnementskost", "XXX")
    with pytest.raises(ExtractorError, match="monthly fixed fee"):
        parse_snapshot(text, "test://frank-apr", "frank_dynamic", "april 2026")


def test_missing_gsc_wkk_is_fatal() -> None:
    # Frank is Flanders-only, so GSC + WKK are mandatory; a miss must
    # raise rather than silently zero the renewables levy.
    text = _text().replace("GSC", "XXX").replace("WKK", "YYY")
    with pytest.raises(ExtractorError, match="GSC/WKK"):
        parse_snapshot(text, "test://frank-apr", "frank_dynamic", "april 2026")


def test_missing_injection_is_fatal() -> None:
    # Every Frank dynamic card prints the terugleveringsvergoeding; a
    # miss must raise rather than silently zero the solar feed-in credit.
    text = _text().replace("rugleveringsvergoeding", "XXX")
    with pytest.raises(ExtractorError, match="injection formula"):
        parse_snapshot(text, "test://frank-apr", "frank_dynamic", "april 2026")


@pytest.mark.parametrize(
    ("statement", "what"),
    [("x 1,06 in EURct/kWh", "energy"), ("-1,150), in EURct/kWh", "injection")],
    ids=["energy", "injection"],
)
@pytest.mark.parametrize("unit", ["in EUR/MWh", ""], ids=["restated", "dropped"])
def test_a_formula_in_another_unit_is_refused(
    statement: str, what: str, unit: str
) -> None:
    """Both formulas say what they give in the words after them, "x 1,06 in
    EURct/kWh" and "-1,150), in EURct/kWh (vrijgesteld van btw)". The factor
    takes ten and the base a hundredth on that unit alone, so a card stating
    another, or none, is refused rather than billed ten or a hundred times
    out."""
    text = _text()
    assert text.count(statement) == 1
    snap = parse_snapshot(text, "test://frank-apr", "frank_dynamic", "april 2026")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(0.1068 * 1.06 * 10.0)
    assert snap.injection is not None
    assert snap.injection.base == pytest.approx(-0.0115)
    restated = text.replace(statement, statement.replace("in EURct/kWh", unit).rstrip())
    stated = unit.removeprefix("in ") or "no unit"
    with pytest.raises(
        ExtractorError, match=f"{what} formula stated in {stated}, expected EURct/kWh"
    ):
        parse_snapshot(restated, "test://frank-apr", "frank_dynamic", "april 2026")


def test_taxes_flanders_renewables_gsc_plus_wkk() -> None:
    """GSC 1,166 + WKK 0,371 = 1,537 EURct/kWh."""
    snap = _snap()
    assert snap.taxes.flanders_renewables == pytest.approx((1.166 + 0.371) / 100.0)


def test_taxes_energy_fund_residential_zero() -> None:
    snap = _snap()
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(0.0)


def test_taxes_vat_rate_zero() -> None:
    """All values on the card are already VAT-inclusive."""
    snap = _snap()
    assert snap.taxes.vat_rate == 0.0


def test_injection_factor() -> None:
    """(0,1 x BELPEX - 1,150) VAT-exempt => factor = 0.1 * 10 = 1.0."""
    snap = _snap()
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)


def test_injection_base() -> None:
    """base = -1.150 / 100 = -0.01150."""
    snap = _snap()
    assert snap.injection is not None
    assert snap.injection.base == pytest.approx(-1.150 / 100.0)


@pytest.mark.parametrize(
    ("contract_id", "fixture", "factor", "base", "fee", "inj_base"),
    [
        (
            "frank_dynamic_hv",
            "frank_dynamic_hv_jun.pdf",
            1.0812,
            0.0053,
            102.0,
            -0.0115,
        ),
        (
            "frank_dynamic_korting",
            "frank_dynamic_korting_jun.pdf",
            1.13208,
            0.0159,
            35.04,
            -0.0115,
        ),
        ("frank_dynamic_jn", "frank_dynamic_jn_jun.pdf", 1.113, 0.01272, 27.96, -0.02),
        (
            "frank_dynamic_slim",
            "frank_dynamic_slim_may.pdf",
            1.13208,
            0.0159,
            35.04,
            -0.0115,
        ),
        (
            "frank_dynamic_plus",
            "frank_dynamic_plus_oct.pdf",
            1.0706,
            0.005141,
            15.0,
            -0.0115,
        ),
    ],
)
def test_non_default_tiers_extract_energy_and_injection(
    contract_id: str,
    fixture: str,
    factor: float,
    base: float,
    fee: float,
    inj_base: float,
) -> None:
    # The Frank tiers share one PDF layout, but only the default tier had a
    # fixture. Pin the other tiers' energy + injection so a tier-specific
    # card regression is caught. The JN tier notably carries a different
    # injection base (-0,02 vs -0,0115 on the rest).
    snap = parse_snapshot(
        fixture_text(fixture, layout=True), "test://frank", contract_id, "test"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(factor)
    assert snap.energy.base == pytest.approx(base)
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)
    assert snap.injection.base == pytest.approx(inj_base)


def test_supplier_and_contract_metadata() -> None:
    snap = _snap()
    assert snap.supplier == "frank"
    assert snap.contract == "frank_dynamic"
    assert snap.publication_label == "april 2026"


def test_valid_until_is_end_of_april() -> None:
    snap = _snap()
    assert snap.valid_until is not None
    assert snap.valid_until.month == 4
    assert snap.valid_until.year == 2026


def test_the_title_dates_a_card_whose_validity_sentence_is_wrong() -> None:
    """The JN card for September 2026 says its formula is for contracts
    signed in August. Its title, its file name and its expected-price lines
    say September, as every other tier's card does. Read as August, the card
    kept tomorrow_prices_available off all month and was refused by a
    September month fetch."""
    text = fixture_text("frank_dynamic_jn_sep.pdf", layout=True)
    assert "getekend in augustus 2026" in " ".join(text.split())
    snap = parse_snapshot(text, "test://frank", "frank_dynamic_jn", "september 2026")
    assert snap.valid_until == date(2026, 9, 30)


def test_a_title_naming_no_month_falls_back_to_the_validity_sentence() -> None:
    """The title is read first, but the March 2026 cards lay it out cut short
    ("... maart 202"), so it names no month there. The validity sentence under
    it is then what dates the card, as it did before the title was read."""
    from custom_components.be_electricity_prices.providers.frank import _valid_until

    text = fixture_text("frank_dynamic_jn_sep.pdf", layout=True)
    title, _, rest = text.lstrip().partition("\n")
    assert title.endswith("september 2026")
    cut = title.removesuffix("2026") + "202"
    # The sentence on this card says August, which is how the test tells the
    # fallback from the title.
    assert _valid_until(f"{cut}\n{rest}") == date(2026, 8, 31)


# ---- registration ---------------------------------------------------------------


def test_frank_is_registered() -> None:
    assert "frank" in EXTRACTORS
    assert EXTRACTORS["frank"].label == "Frank Energie"
    contract_ids = {c.id for c in EXTRACTORS["frank"].contracts}
    assert contract_ids == {
        "frank_dynamic",
        "frank_dynamic_hv",
        "frank_dynamic_korting",
        "frank_dynamic_jn",
        "frank_dynamic_slim",
        "frank_dynamic_plus",
        "frank_variable",
        "frank_variable_hv",
        "frank_variable_vt",
        "frank_variable_jn",
        "frank_variable_slim",
        "frank_variable_plus",
    }


def test_the_vt_tier_is_withdrawn_in_november_2026() -> None:
    """Frank published no November 2026 card for VT while its five other
    tiers had theirs on 30 October, and its conditions page lists those five
    alone from 4 November: households on VT keep its last card and the
    picker marks it withdrawn. Its variable twin went the same way."""
    withdrawn = {c.id: c.withdrawn for c in EXTRACTORS["frank"].contracts}
    assert withdrawn["frank_dynamic_korting"] == date(2026, 11, 1)
    assert withdrawn["frank_variable_vt"] == date(2026, 11, 1)
    assert {cid for cid, day in withdrawn.items() if day is not None} == {
        "frank_dynamic_korting",
        "frank_variable_vt",
    }


def test_each_tier_is_its_product_s_kind_and_flanders_only() -> None:
    dynamic = {t[0] for t in frank._TIERS}
    for c in EXTRACTORS["frank"].contracts:
        assert c.kind == ("dynamic" if c.id in dynamic else "spot_monthly"), c.id
        assert c.regions == frozenset({"flanders"})


# ---- _matches_suffix -------------------------------------------------------------


def test_matches_suffix_standard_accepts_month_name() -> None:
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch Mei 2026.pdf", None
    )


def test_matches_suffix_standard_rejects_tier_suffix() -> None:
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch HV Mei 2026.pdf", None
    )


def test_matches_suffix_hv_accepts_hv() -> None:
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch HV Mei 2026.pdf", "HV"
    )


def test_matches_suffix_hv_rejects_standard() -> None:
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch Mei 2026.pdf", "HV"
    )


def test_matches_suffix_rejects_variable_filename() -> None:
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Variabel Mei 2026.pdf", None
    )


def test_matches_suffix_slim_accepts_both_sl_and_full_word() -> None:
    # Frank alternates the Slim tier token monthly: "Dynamisch SL Juli 2026"
    # vs "Dynamisch Slim Juni 2026". Both must match the SL tier or the tier
    # silently fails to fetch in the full-word months.
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch SL Juli 2026.pdf", "SL"
    )
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch Slim Juni 2026.pdf", "SL"
    )
    # The full word must not leak into an unrelated tier or the standard tier.
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch Slim Juni 2026.pdf", "HV"
    )
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch Slim Juni 2026.pdf", None
    )


def test_matches_suffix_rejects_another_product_sharing_the_token() -> None:
    # November 2026: "JN Pro", the business card, was uploaded after the
    # household JN card and carried a 0,00 subscription; read as JN, it
    # priced household entries on it.
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch JN Pro November 2026 (2).pdf",
        "JN",
    )
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch JN November 2026.pdf", "JN"
    )
    # "VT Slim" went up after the VT card in December 2024 and March 2025.
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch VT Slim Maart 2025.pdf", "VT"
    )


def test_matches_suffix_takes_a_month_run_into_what_follows() -> None:
    # The 2024 filenames ran the month into the extension or the year.
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch HV Juli.pdf", "HV"
    )
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch VT Oktober'24.pdf", "VT"
    )
    assert _matches_suffix(
        "Frank Energie Tariefkaart Elektriciteit Dynamisch VT Juli (2e).pdf", "VT"
    )


async def test_the_household_card_wins_over_a_newer_pro_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {
            "originalFilename": "Frank Energie Tariefkaart Elektriciteit Dynamisch JN Pro"
            " November 2026 (2).pdf",
            "url": "https://cdn.sanity.io/pro.pdf",
            "_createdAt": "2026-10-30T12:43:12Z",
        },
        {
            "originalFilename": "Frank Energie Tariefkaart Elektriciteit Dynamisch JN"
            " November 2026.pdf",
            "url": "https://cdn.sanity.io/jn.pdf",
            "_createdAt": "2026-10-30T12:38:23Z",
        },
    ]

    async def query(_session: object, _query: str) -> list[dict[str, str]]:
        return rows

    monkeypatch.setattr(frank, "_sanity_query", query)
    url, label = await frank._resolve_pdf_url(None, "frank_dynamic_jn")  # type: ignore[arg-type]
    assert (url, label) == ("https://cdn.sanity.io/jn.pdf", "november 2026")


# The uploads the card archive read on 30 November 2026, newest first, the file
# names and creation stamps verbatim: December's cards went up that day.
_UPLOADS_2026_11_30 = [
    ("2026-11-30T14:03:37Z", "Elektriciteit Dynamisch JN December 2026"),
    ("2026-11-30T12:47:18Z", "Elektriciteit Dynamisch HV December 2026"),
    ("2026-11-30T12:40:35Z", "Elektriciteit Dynamisch December 2026"),
    ("2026-11-30T10:52:39Z", "Dynamisch Plus December 2026"),
    ("2026-10-30T14:00:09Z", "Elektriciteit Dynamisch HV November 2026"),
    ("2026-10-30T13:59:06Z", "Elektriciteit Dynamisch JN November 2026"),
    ("2026-10-30T12:40:11Z", "Elektriciteit Dynamisch November 2026"),
]


def _uploads(rows: list[tuple[str, str]]) -> Callable[..., Any]:
    async def query(_session: object, _query: str) -> list[dict[str, str]]:
        return [
            {
                "_createdAt": stamp,
                "originalFilename": f"Frank Energie Tariefkaart {name}.pdf",
                "url": f"https://cdn.sanity.io/files/{name.replace(' ', '_')}.pdf",
            }
            for stamp, name in rows
        ]

    return query


@pytest.mark.parametrize(
    ("now", "month"),
    [
        pytest.param("2026-11-30 18:27:00+01:00", "november 2026", id="30-november"),
        # 23:30 UTC is past midnight in Brussels: December has begun there.
        pytest.param("2026-11-30 23:30:00+00:00", "december 2026", id="1-december"),
    ],
)
async def test_next_month_s_card_waits_for_its_month_in_belgium(
    monkeypatch: pytest.MonkeyPatch, freezer: Any, now: str, month: str
) -> None:
    """Frank uploads a month's cards 7 to 35 hours before it begins, and the
    newest upload was served at once: on 30 September 2026 HV's October card
    priced its last hours at 1,57 c€/kWh more. The probe keys on the card
    served, so it moves when December begins and not when it is uploaded."""
    # Home Assistant kept on UTC (the conftest restores its zone): the month
    # turns at midnight in Brussels.
    dt_util.set_default_time_zone(UTC)
    freezer.move_to(now)
    monkeypatch.setattr(frank, "_sanity_query", _uploads(_UPLOADS_2026_11_30))
    for tier, name in (
        ("frank_dynamic", "Elektriciteit_Dynamisch"),
        ("frank_dynamic_hv", "Elektriciteit_Dynamisch_HV"),
        ("frank_dynamic_jn", "Elektriciteit_Dynamisch_JN"),
    ):
        url, label = await frank._resolve_pdf_url(None, tier)  # type: ignore[arg-type]
        assert label == month
        assert (
            url
            == f"https://cdn.sanity.io/files/{name}_{month.title().replace(' ', '_')}.pdf"
        )
        assert await frank.probe(None, tier, REGION_FLANDERS) == url  # type: ignore[arg-type]


async def test_a_tier_with_only_next_month_s_card_is_served_it(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A tier whose first card is next month's has nothing else to serve."""
    freezer.move_to("2026-11-30 18:27:00+01:00")
    monkeypatch.setattr(frank, "_sanity_query", _uploads(_UPLOADS_2026_11_30))
    _url, label = await frank._resolve_pdf_url(None, "frank_dynamic_plus")  # type: ignore[arg-type]
    assert label == "december 2026"


# ---- the September 2026 filename rename ------------------------------------------


def test_card_selector_does_not_key_on_the_elektriciteit_token() -> None:
    """Frank dropped "Elektriciteit" from the September 2026 filenames:

        Frank Energie Tariefkaart Elektriciteit Dynamisch HV  Augustus 2026.pdf
        Frank Energie Tariefkaart Dynamisch HV September 2026.pdf

    Every lookup filtered the CMS on "*Elektriciteit Dynamisch*", so from
    September the query matched nothing newer than August and all five tiers
    silently served the previous month's card - a live mis-price, and one the
    probe could not see either, because its own key came from the same query.
    """
    for product in ("Dynamisch", "Variabel"):
        assert "Elektriciteit" not in _card_select(product)
        assert f'match "*{product}*"' in _card_select(product)


def test_card_selector_excludes_gas() -> None:
    """The same release renamed "Gas ZTP" to "Gas", so the gas cards are no
    longer separated from the electricity ones by their own token. Matching
    "Dynamisch" alone would adopt a future "Gas Dynamisch" card as an
    electricity tier, so gas is excluded explicitly. The variable cards need
    it already: the gas cards of 2023 were named "Gas Variabel"."""
    for product in ("Dynamisch", "Variabel"):
        assert '!(originalFilename match "*Gas*")' in _card_select(product)


def test_matches_suffix_handles_the_september_naming() -> None:
    """The rename only moved the filter; the tier mapping reads the word after
    "Dynamisch" and must land on the same tiers under the new names."""
    assert _matches_suffix(
        "Frank Energie Tariefkaart Dynamisch September 2026.pdf", None
    )
    assert _matches_suffix(
        "Frank Energie Tariefkaart Dynamisch HV September 2026.pdf", "HV"
    )
    assert _matches_suffix(
        "Frank Energie Tariefkaart Dynamisch SL September 2026.pdf", "SL"
    )
    # The standard tier still must not swallow a suffixed card.
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Dynamisch HV September 2026.pdf", None
    )
    # ... nor a suffixed tier the bare card.
    assert not _matches_suffix(
        "Frank Energie Tariefkaart Dynamisch September 2026.pdf", "HV"
    )


def test_the_plus_tier_maps_to_its_own_card() -> None:
    """Plus first appeared on 9 October 2026. Its card says it is valid for
    contracts signed in September, as the VT card did that month, but its
    title and file name say October."""
    name = "Frank Energie Tariefkaart Elektriciteit Dynamisch Plus Oktober 2026.pdf"
    assert _matches_suffix(name, "Plus")
    assert not _matches_suffix(name, None)
    text = fixture_text("frank_dynamic_plus_oct.pdf", layout=True)
    assert "getekend in september 2026" in " ".join(text.split())
    snap = parse_snapshot(text, "test://frank", "frank_dynamic_plus", "oktober 2026")
    assert snap.valid_until == date(2026, 10, 31)


# ---- the uur- / kwartierprijzen choice -------------------------------------------


def test_every_dynamic_tier_offers_the_quarter_hourly_choice() -> None:
    """The footnote is on every dynamic tier's card, so every dynamic tier
    carries the flag, and no variable tier, priced on the month's index.

    Set per contract rather than per supplier: the flow reads it off the
    contract the user picked, and a tier that lost the footnote would have to
    lose the box with it.
    """
    dynamic = {t[0] for t in frank._TIERS}
    for c in EXTRACTORS["frank"].contracts:
        assert c.quarter_hourly_option == (c.id in dynamic), c.id
        assert offers_quarter_hourly("frank", c.id) == (c.id in dynamic), c.id


def test_exactly_two_suppliers_offer_the_quarter_hourly_choice() -> None:
    """Nobody is left with the parameter unexposed, and nobody gains a box
    they should not have.

    Frank's dynamic tiers and Bolt's four variable cards in both
    segments. Everything else that bills per quarter says so on the card and
    the parser sets ``quarter_hourly`` itself (Cociter, EBEM, Ecofix,
    Ecopower, energie.be, Engie, EnergyVision, OCTA+), sells the two grids as
    two products (Energy Knights Agilior on Belpex_15 against Agilis on
    Belpex_h), or prices per clock hour with no choice offered (Luminus, Mega,
    TotalEnergies, Eneco). The expert custom supplier asks for the grid on its
    own formula step instead.
    """
    flagged = {
        (sid, c.id)
        for sid, ex in EXTRACTORS.items()
        for c in ex.contracts
        if c.quarter_hourly_option
    }
    assert flagged == {("frank", t[0]) for t in frank._TIERS} | {
        ("bolt", cid)
        for cid in (
            "bolt_variable",
            "bolt_plenty",
            "bolt_online",
            "bolt_plenty_online",
            "bolt_pro_variable",
            "bolt_pro_plenty",
            "bolt_pro_online",
            "bolt_pro_plenty_online",
        )
    }


def test_the_flag_always_resolves_to_a_dynamic_kind() -> None:
    """The box only ever means one thing downstream: this household settles
    per quarter-hour, so the contract is billed as a dynamic one.

    Frank's tiers are already dynamic and only the grid moves; Bolt's are
    variable and the kind moves with the leg. Either way the effective kind
    has to come out dynamic, because that is what makes the flow ask for an
    ENTSO-E key and narrow the meter list to SMR3.
    """
    for sid, ex in EXTRACTORS.items():
        for c in ex.contracts:
            if not c.quarter_hourly_option:
                continue
            assert c.kind in ("dynamic", "variable"), c.id
            assert effective_kind(sid, c.id, quarter_hourly=False) == c.kind, c.id
            assert effective_kind(sid, c.id, quarter_hourly=True) == "dynamic", c.id


def test_the_card_still_parses_to_the_hourly_default() -> None:
    """The toggle only makes sense while the card prints the hourly index.

    If Frank ever moves the printed formula to Quarter Hourly BELPEX the
    parser has to set ``quarter_hourly`` itself and the flag has to go, or
    an untouched box would keep the entry on the wrong grid.
    """
    snap = parse_snapshot(
        fixture_text("frank_dynamic_aug.pdf", layout=True),
        "https://example.invalid/card.pdf",
        "frank_dynamic",
        "augustus 2026",
    )
    assert isinstance(snap.energy, DynamicRates)
    assert not snap.energy.quarter_hourly


def _entry(**data: object) -> SimpleNamespace:
    """A stand-in config entry. Only ``.data`` is ever read through
    ``_resolve_snapshot``, which is what lets the compare flow pass a proxy
    too; the call sites carry the ignore, so the production signature keeps
    asking for a real ConfigEntry."""
    base: dict[str, object] = {"supplier": "frank", "contract": "frank_dynamic"}
    base.update(data)
    return SimpleNamespace(data=base)


def _frank_snapshot() -> SupplierSnapshot:
    return parse_snapshot(
        fixture_text("frank_dynamic_aug.pdf", layout=True),
        "https://example.invalid/card.pdf",
        "frank_dynamic",
        "augustus 2026",
    )


def _dynamic(snap: SupplierSnapshot) -> DynamicRates:
    """The snapshot's energy leg, narrowed. Every Frank card parses to this,
    and a card that stopped would fail here rather than further down."""
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    return energy


def test_resolve_settlement_grid_moves_only_what_it_is_asked_to() -> None:
    snap = _frank_snapshot()
    assert resolve_settlement_grid(snap, quarter_hourly=False) is snap

    moved = resolve_settlement_grid(snap, quarter_hourly=True)
    assert _dynamic(moved).quarter_hourly
    # Nothing but the grid: same formula, same fee, same card.
    assert _dynamic(moved).factor == _dynamic(snap).factor
    assert _dynamic(moved).base == _dynamic(snap).base
    assert _dynamic(moved).yearly_fixed_fee == _dynamic(snap).yearly_fixed_fee
    assert moved.injection == snap.injection
    assert moved.taxes == snap.taxes


def test_resolve_settlement_grid_leaves_other_legs_alone() -> None:
    """A card that already bills per quarter, and one with no sub-hour shape
    at all, both come back untouched rather than raising."""
    snap = _frank_snapshot()
    already = replace(snap, energy=replace(_dynamic(snap), quarter_hourly=True))
    assert resolve_settlement_grid(already, quarter_hourly=True) is already

    static = replace(snap, energy=VariableRates(current=0.30))
    assert resolve_settlement_grid(static, quarter_hourly=True) is static


def test_entry_toggle_flips_the_grid_through_resolve_snapshot() -> None:
    snap = _frank_snapshot()
    off = snapshot_resolve._resolve_snapshot(_entry(), snap)  # type: ignore[arg-type]
    on = snapshot_resolve._resolve_snapshot(
        _entry(quarter_hourly=True),  # type: ignore[arg-type]
        snap,
    )
    assert not _dynamic(off).quarter_hourly
    assert _dynamic(on).quarter_hourly


def test_a_stored_answer_is_inert_on_a_card_that_fixes_its_own_grid() -> None:
    """The compare page resolves an alternative supplier's card through a
    proxy carrying the USER's supplier and contract, so the registry half of
    the gate has to be asked about the card in hand. Read off the entry it
    would settle a Mega card per quarter-hour, which Mega does not sell."""
    snap = _frank_snapshot()
    other = replace(snap, supplier="mega", contract="mega_dynamic")
    resolved = snapshot_resolve._resolve_snapshot(
        _entry(quarter_hourly=True),  # type: ignore[arg-type]
        other,
    )
    assert not _dynamic(resolved).quarter_hourly

    # A Frank-to-Frank comparison does carry the household's own answer over.
    sibling = replace(snap, contract="frank_dynamic_hv")
    carried = snapshot_resolve._resolve_snapshot(
        _entry(quarter_hourly=True),  # type: ignore[arg-type]
        sibling,
    )
    assert _dynamic(carried).quarter_hourly


def test_cashback_is_read_from_the_tiers_that_grant_one() -> None:
    """Three of the five tiers print a cashback and they disagree on the
    amount, so this cannot be a per-supplier constant. The Korting tier exists
    only for its 120 EUR: its formula and its subscription are both worse than
    JN's, and without the credit the ranking calls it the cheaper tier's loser
    while in year one it is about 93 EUR better."""
    for fixture, contract, amount in (
        ("frank_dynamic_korting_jun.pdf", "frank_dynamic_korting", 120.0),
        ("frank_dynamic_hv_jun.pdf", "frank_dynamic_hv", 115.0),
        ("frank_dynamic_jn_jun.pdf", "frank_dynamic_jn", 35.0),
    ):
        snap = parse_snapshot(
            fixture_text(fixture, layout=True), "test://frank", contract, "juni 2026"
        )
        assert snap.welcome_credit_eur == pytest.approx(amount), fixture
        # A lump after a full year, not an accrual across it.
        assert snap.welcome_credit_kind == "anniversary", fixture

    # The tiers that grant nothing must come back None rather than raising:
    # a missing row is the ordinary case on this supplier.
    for fixture in (
        "frank_dynamic_apr.pdf",
        "frank_dynamic_slim_may.pdf",
        "frank_dynamic_plus_oct.pdf",
    ):
        snap = parse_snapshot(
            fixture_text(fixture, layout=True), "test://frank", "frank_dynamic", ""
        )
        assert snap.welcome_credit_eur is None, fixture


def test_the_cashback_anchor_survives_the_word_korting_elsewhere() -> None:
    """ "Korting" is also the Korting tier's own TITLE line, and the two
    sentences under the amount open with it as well, so the pattern is anchored
    on the "(incl. btw)" that follows the figure rather than on the word."""
    text = fixture_text("frank_dynamic_korting_jun.pdf", layout=True)
    # Four occurrences, only one of which is the figure.
    assert text.lower().count("korting") == 4
    snap = parse_snapshot(text, "test://frank", "frank_dynamic_korting", "juni 2026")
    assert snap.welcome_credit_eur == pytest.approx(120.0)


_NOV_JN = "test://frank-jn-nov"
_OCT_JN = "test://frank-jn-oct"


def _jn_nov_text() -> str:
    return fixture_text("frank_dynamic_jn_nov.pdf", layout=True)


def _served_jn(monkeypatch: pytest.MonkeyPatch, nov: str) -> AsyncMock:
    """The November JN card as the current one, and the October card it
    names, which prints the subscription the waiver ends on."""

    async def resolve(
        _session: Any, _contract: str, target_month: date | None = None
    ) -> tuple[str, str]:
        if target_month is None:
            return _NOV_JN, "november 2026"
        assert target_month == date(2026, 10, 1)
        return _OCT_JN, "oktober 2026"

    async def text(_session: Any, url: str) -> str:
        return nov if url == _NOV_JN else "Abonnementskost (EUR/maand) 2,33"

    tracked = AsyncMock(side_effect=resolve)
    monkeypatch.setattr(frank, "_resolve_pdf_url", tracked)
    monkeypatch.setattr(frank, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    return tracked


async def test_a_waived_subscription_is_billed_and_credited_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The November 2026 JN card prints "Abonnementskost (EUR/maand) 0,00*",
    waived for a contract's first twelve months, after which the October
    card's 2,33 applies. An entry is billed 27,96 a year, and a contract
    signed on the card is credited the same amount over its first year."""
    from custom_components.be_electricity_prices.const import WELCOME_CREDIT_PRO_RATA

    printed = parse_snapshot(
        _jn_nov_text(), _NOV_JN, "frank_dynamic_jn", "november 2026"
    )
    assert printed.energy.yearly_fixed_fee == 0.0
    assert printed.welcome_credit_eur is None
    resolve = _served_jn(monkeypatch, _jn_nov_text())
    for _ in range(2):
        snap = await frank.fetch(None, "frank_dynamic_jn", REGION_FLANDERS)  # type: ignore[arg-type]
        assert snap.energy.yearly_fixed_fee == pytest.approx(27.96)
        assert snap.welcome_credit_eur == pytest.approx(27.96)
        assert snap.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA
    # The named card is read once: its subscription does not change.
    assert [call.kwargs.get("target_month") for call in resolve.call_args_list] == [
        None,
        date(2026, 10, 1),
        None,
    ]


async def test_a_waiver_for_another_term_than_a_year_fails_loud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = _jn_nov_text().replace("eerste 12 maanden", "eerste 6 maanden")
    assert text != _jn_nov_text(), "the fixture stopped printing the waiver"
    _served_jn(monkeypatch, text)
    with pytest.raises(ExtractorError, match="waives its subscription"):
        await frank.fetch(None, "frank_dynamic_jn", REGION_FLANDERS)  # type: ignore[arg-type]


_JN_FEE_ROW = "Abonnementskost (EUR/maand) 0,00*"
_JN_LOWERED = ", waardoor deze worden verlaagd naar € 0,00 per maand"


@pytest.mark.parametrize(
    ("row", "lowered"),
    [
        ("1,00*", ", waardoor deze worden verlaagd naar € 1,00 per maand"),
        ("0,00*", ", waardoor deze worden verlaagd naar € 1,00 per maand"),
        ("1,00*", _JN_LOWERED),
        ("0,00*", ""),
    ],
    ids=["both", "footnote", "row", "unsaid"],
)
async def test_a_subscription_lowered_to_another_amount_than_0_fails_loud(
    monkeypatch: pytest.MonkeyPatch, row: str, lowered: str
) -> None:
    """Only a subscription lowered to nothing is one waived. Read short of
    the amount, one lowered to 1,00 a month was credited back whole and its
    first year billed none of it."""
    assert _JN_FEE_ROW in _jn_nov_text() and _JN_LOWERED in _jn_nov_text()
    text = (
        _jn_nov_text()
        .replace(_JN_FEE_ROW, f"Abonnementskost (EUR/maand) {row}")
        .replace(_JN_LOWERED, lowered)
    )
    _served_jn(monkeypatch, text)
    with pytest.raises(ExtractorError, match="waives its subscription"):
        await frank.fetch(None, "frank_dynamic_jn", REGION_FLANDERS)  # type: ignore[arg-type]


@pytest.mark.parametrize("row", ["0,00*", "0,00", "2,33*"])
async def test_a_subscription_under_a_footnote_not_read_fails_loud(
    monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """The subscription billed after the waiver and the waiver itself hang
    on one sentence. Reworded, the card read as a subscription of 0 with no
    waiver, and every JN household, those past their first year too, was
    billed none."""
    text = (
        _jn_nov_text()
        .replace(
            "eerste 12 maanden van het contract ontvang je",
            "eerste 12 maanden krijg je",
        )
        .replace(_JN_FEE_ROW, f"Abonnementskost (EUR/maand) {row}")
    )
    assert "ontvang je een" not in text
    _served_jn(monkeypatch, text)
    with pytest.raises(ExtractorError, match="footnote not read"):
        await frank.fetch(None, "frank_dynamic_jn", REGION_FLANDERS)  # type: ignore[arg-type]


async def test_a_card_without_a_waiver_keeps_its_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = fixture_text("frank_dynamic_jn_sep.pdf", layout=True)
    snap = parse_snapshot(
        text, "test://frank-jn-sep", "frank_dynamic_jn", "september 2026"
    )
    monkeypatch.setattr(frank, "_resolve_pdf_url", AsyncMock())
    kept = await frank._with_waived_fee(None, "frank_dynamic_jn", text, snap)  # type: ignore[arg-type]
    assert kept is snap
    frank._resolve_pdf_url.assert_not_called()  # type: ignore[attr-defined]


def _read(fn: Callable[..., object], *args: object) -> None:
    with contextlib.suppress(ExtractorError):
        fn(*args)


# Card text a host could serve instead, about 100,000 characters each, on
# which a pattern split a run of blanks between two of its own runs in every
# way before what follows failed: the variable formula's factor, the excise
# and fund rows' labels, and a network row's figures followed by blank lines.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(
            lambda: _read(
                variable_energy, "Formule Stroomprijs: (1" + " " * 100_000, 0.0
            ),
            id="variable formula",
        ),
        pytest.param(
            lambda: frank._EXCISE_RE.findall(
                "Bijzondere accijns op Energie (EURct/kWh)" + " " * 100_000
            ),
            id="excise",
        ),
        pytest.param(
            lambda: frank._FUND_RE.search(
                "Bijdrage Energiefonds Residentieel (EUR/maand)" + " " * 100_000
            ),
            id="fund",
        ),
        pytest.param(
            lambda: _read(
                frank._extract_dsos,
                "Digitale meter\nFluvius (Imewo)\n1" + "\n" * 100_000,
            ),
            id="network rows",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[], object],
) -> None:
    started = time.perf_counter()
    read()
    assert time.perf_counter() - started < 2.0


async def test_a_withdrawn_tier_past_the_newest_uploads_is_a_card_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VT's October 2026 card leaves the thirty newest uploads early in 2027:
    the entry stays on it as intended, and was told the layout had changed. A
    tier still sold with no card listed is still reported."""
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    listed = [r for r in _UPLOADS_2026_11_30 if "HV" in r[1]]
    for rows, tier, gone in (
        (listed, "frank_dynamic_korting", True),
        (listed, "frank_dynamic_jn", False),
        ([], "frank_dynamic_korting", False),
    ):
        monkeypatch.setattr(frank, "_sanity_query", _uploads(rows))
        with pytest.raises(ExtractorError) as caught:
            await frank.fetch(None, tier, REGION_FLANDERS)  # type: ignore[arg-type]
        assert is_missing_card_error(str(caught.value)) is gone, tier
