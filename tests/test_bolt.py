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

"""Bolt PDF extractor tests against April 2026 fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from functools import partial
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_electricity_prices.pricing import compute_breakdown
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    _bolt_cards,
    _bolt_overlays,
    effective_kind,
)
from custom_components.be_electricity_prices.providers import bolt as bolt_mod
from custom_components.be_electricity_prices.providers._bolt_days import (
    card_on_last_day,
)
from custom_components.be_electricity_prices.providers._pdf import (
    is_transient_fetch_error,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settlement_grid import (
    resolve_settlement_grid,
)
from custom_components.be_electricity_prices.providers._validity import label_month_end
from custom_components.be_electricity_prices.providers.base import (
    CardNotReadableError,
    ExtractorError,
    ShortNetworkTableError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
from tests import FIXTURES, fixture_text

# pdfplumber takes about a minute to lay out one Bolt card on a Raspberry Pi
# 4, most of it loading the vector art, and a test reading several cards
# with none cached took 254 s on a loaded one.
pytestmark = pytest.mark.timeout(600)


# Every card link the listing carried on 18 December 2026, the anchors and the
# page's own table, which alone links the Plenty cards of Brussels and
# Wallonia.
_DECEMBER_LISTING = (FIXTURES / "discover" / "bolt.html").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _listing_of_december_2026(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every fetch reads the listing for the card in force; unless a test
    says otherwise, it is the one of 18 December 2026."""
    monkeypatch.setattr(
        bolt_mod, "fetch_text", AsyncMock(return_value=_DECEMBER_LISTING)
    )


def test_bolt_is_registered() -> None:
    assert "bolt" in EXTRACTORS
    assert EXTRACTORS["bolt"].label == "Bolt"
    contract_ids = {c.id for c in EXTRACTORS["bolt"].contracts}
    assert "bolt_fix" in contract_ids
    assert "bolt_variable" in contract_ids
    # Six residential products, plus the six professional editions. The
    # quarter-hourly settlement is NOT a product of its own: it is the same
    # card read the other way, which the settlement box on the entry selects.
    assert len(contract_ids) == 12
    assert "bolt_dynamic" not in contract_ids


def test_fix_yearly_fee_is_monthly_x_12() -> None:
    # Bolt prints the platform fee per month (€10,99/mois). The
    # integration's yearly_fixed_fee carries the EUR/year amount, so the
    # parser multiplies by 12.
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(10.99 * 12.0)


def test_fix_extracts_consumption_rates() -> None:
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    assert isinstance(snap.energy, FixedRates)
    # Bolt Fix prints all four meter rates as 16,71 c€/kWh.
    assert snap.energy.single == pytest.approx(0.1671)
    assert snap.energy.peak == pytest.approx(0.1671)
    assert snap.energy.offpeak == pytest.approx(0.1671)
    assert snap.energy.exclusive_night == pytest.approx(0.1671)


_PRICE_HEADING = "Prix de l'électricité verte (c€/kWh)"


@pytest.mark.parametrize(
    ("contract", "fixture"),
    [("bolt_fix", "bolt_fix.pdf"), ("bolt_plenty_fix", "bolt_plenty_fix_oct.pdf")],
)
@pytest.mark.parametrize("restated", ["(€/kWh)", ""], ids=["euro", "dropped"])
def test_a_fixed_price_headed_in_another_unit_is_refused(
    contract: str, fixture: str, restated: str
) -> None:
    """A fixed price has no formula to be checked against, and the heading
    of the chart it is shown in is the only statement of its unit, behind
    the price on Bolt Fixe and ahead of it on Plenty Fixe: read without it,
    a price restated in €/kWh was a hundredth of itself."""
    text = fixture_text(fixture, layout=True)
    assert text.count(_PRICE_HEADING) == 1
    assert isinstance(parse_snapshot(contract, text, "flanders").energy, FixedRates)
    restated_text = text.replace(
        _PRICE_HEADING, f"Prix de l'électricité verte {restated}"
    )
    with pytest.raises(ExtractorError, match="fixed price unit"):
        parse_snapshot(contract, restated_text, "flanders")


def test_injection_carries_the_quarter_hourly_formula() -> None:
    """The printed figure is an illustration, not the rate. The card says so:
    "Le tableau ci-dessus indique le prix de vente base sur la valeur Belpex
    la plus recente. Dans la facturation, l'injection par quart d'heure est
    multipliee par la valeur Belpex pour ce quart d'heure." The fixed card
    goes further: "Contrairement au prix fixe de consommation ..., le prix
    pour l'injection est quant a lui variable selon l'indice Belpex."

    The figure survives as the fallback for an entry with no ENTSO-E key.
    """
    for cid, fixture in (
        ("bolt_fix", "bolt_fix.pdf"),
        ("bolt_variable", "bolt_variable.pdf"),
    ):
        snap = parse_snapshot(cid, fixture_text(fixture, layout=True), "wallonia")
        inj = snap.injection
        assert inj is not None, cid
        assert inj.current == pytest.approx(0.0531, abs=5e-5), cid
        assert inj.factor == pytest.approx(0.94), cid
        assert inj.base == pytest.approx(-11.33 / 1000.0), cid
        assert inj.slot_indexed is True, cid
        assert inj.spp_redistributed is (cid == "bolt_variable"), cid


def test_the_variable_settlement_credits_the_spp_figures_per_register() -> None:
    """The variable card bills the feed-in per quarter-hour on its dynamic
    settlement only: "En optant pour une facturation variable, nous
    redistribuerons la consommation ponderee RLP ... Pour l'injection, nous
    redistribuerons l'injection ponderee SPP". Its index table prints each
    register's SPP-weighted index, 78,09 / 96,66 / 31,37 EUR/MWh for the third
    quarter of 2026, and the figures it prints are the formula at each,
    6,21 / 7,95 / 1,82 c/kWh. Credited per quarter-hour instead, a modelled
    household exporting 3.246 kWh from January to September 2026, most of it
    at midday when the price is lowest, was paid 20,87 EUR less."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
        _injection_price_for_slot,
    )

    snap = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "flanders",
    )
    inj = snap.injection
    assert inj is not None and inj.spp_redistributed and not inj.bi_hourly
    printed = {"current": 6.21, "peak": 7.95, "offpeak": 1.82}
    for field, cents in printed.items():
        assert getattr(inj, field) == pytest.approx(cents / 100.0, abs=5e-5)

    variable = resolve_settlement_grid(snap, quarter_hourly=False).injection
    assert variable is not None
    assert variable.factor is None and variable.base is None
    assert not variable.slot_indexed and variable.bi_hourly
    noon = datetime(2026, 8, 12, 13, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    night = datetime(2026, 8, 12, 3, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    for meter, when, field in (
        ("mono", noon, "current"),
        ("bi", noon, "peak"),
        ("bi", night, "offpeak"),
        ("dynamic", noon, "peak"),
    ):
        expected = getattr(inj, field)
        # Whatever the hour's spot, none reaches the leg.
        assert _historical_injection_rate(
            variable,
            -0.2,
            energy=snap.energy,
            when=when,
            meter=meter,  # type: ignore[arg-type]
            region="flanders",
        ) == pytest.approx(expected)
        assert _injection_price_for_slot(
            variable,
            snap.energy,
            -0.2,
            when,
            meter=meter,  # type: ignore[arg-type]
            region="flanders",
        ) == pytest.approx(expected)

    dynamic = resolve_settlement_grid(snap, quarter_hourly=True)
    assert dynamic.injection == inj
    assert _injection_price_for_slot(
        inj, dynamic.energy, 0.05, noon, meter="bi", region="flanders"
    ) == pytest.approx(0.94 * 0.05 - 0.01133)


def test_a_walloon_meter_is_credited_the_single_spp_figure() -> None:
    """The card's day and night SPP indices are means over the Flemish and
    Brussels registers' hours. Wallonia's night register runs 11:00-17:00 as
    well since 2026 and holds most of the export, so its two registers are
    credited the single figure rather than the card's night one, 1,82
    c/kWh."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )

    snap = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "wallonia",
    )
    inj = snap.injection
    assert inj is not None and inj.spp_redistributed
    assert inj.peak is None and inj.offpeak is None
    assert inj.current == pytest.approx(0.0621, abs=5e-5)
    variable = resolve_settlement_grid(snap, quarter_hourly=False).injection
    assert variable is not None and not variable.bi_hourly
    noon = datetime(2026, 8, 12, 13, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    assert _historical_injection_rate(
        variable, -0.2, energy=snap.energy, when=noon, meter="bi", region="wallonia"
    ) == pytest.approx(inj.current)


def test_a_fixed_card_keeps_its_quarter_hourly_feed_in() -> None:
    """The fixed card bills the feed-in per quarter-hour whatever settles the
    consumption, so neither reading moves it."""
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    assert resolve_settlement_grid(snap, quarter_hourly=False) is snap


def test_a_slot_indexed_credit_beats_its_printed_figure() -> None:
    """slot_indexed exists to stop the engine preferring a printed ``current``
    on a card whose ENERGY is static. Without it a Bolt fixed entry credits
    5,31 c/kWh every quarter of the year, and can never show the negative
    rates the contract really pays: 15% of Apr-Aug 2026 quarters are below
    zero, which a flat positive figure cannot express.
    """
    from custom_components.be_electricity_prices.injection import (
        _injection_is_spot_formula,
    )

    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    inj = snap.injection
    assert inj is not None
    assert _injection_is_spot_formula(inj, snap.energy) is True
    assert inj.factor is not None and inj.base is not None
    # A quarter at 5 EUR/MWh is a NEGATIVE credit; the flat figure is +0,0531.
    assert inj.factor * 0.005 + inj.base < 0.0


def test_injection_accepts_negative_second_column() -> None:
    # The July 2026 fix cards print a NEGATIVE "Exclusif nuit" second
    # injection column ("Prix mensuel 3,40 -0,43"). Only the first column
    # is billed, but the second is a required anchor token, so the parser
    # must tolerate its minus sign instead of returning None.
    text = "Injection\nPrix mensuel 3,40 -0,43 Compteur\n"
    inj = bolt_mod._extract_injection(text)
    assert inj is not None
    assert inj.current == pytest.approx(0.034)
    # This stub carries no formula table, so the figure is all there is and
    # crediting it flat beats crediting nothing.
    assert inj.factor is None
    assert inj.base is None
    assert inj.slot_indexed is False


def test_variable_missing_bihourly_rates_fails_loud() -> None:
    # Variable cards always publish distinct Jour/Nuit rates; if the
    # bi-horaire block drifts, raise rather than silently bill at mono.
    text = fixture_text("bolt_variable.pdf", layout=True).replace("Jour", "XXX")
    with pytest.raises(ExtractorError, match="bi-hourly"):
        parse_snapshot("bolt_variable", text, "wallonia")


def test_variable_uses_current_monthly_not_annual_estimate() -> None:
    # The bihoraire block lists the annual estimate first
    # (15,20 / 15,20) then the current monthly (14,56 / 12,09). Anchor
    # on the trailing 'Jour Nuit' header to skip the annual values.
    snap = parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1325)
    assert snap.energy.peak == pytest.approx(0.1456)
    assert snap.energy.offpeak == pytest.approx(0.1209)
    assert snap.energy.exclusive_night == pytest.approx(0.1209)


def test_taxes_split_correctly_per_region() -> None:
    fl = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders"
    )
    wa = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    bx = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "brussels"
    )
    # Federal excise + energy contribution are nationwide.
    assert fl.taxes.federal_excise == pytest.approx(0.050329)
    assert fl.taxes.energy_contribution == pytest.approx(0.002042)
    # Flanders renewables: certificats verts + WKK. Bolt's WKK row prints
    # a single-digit footnote ref before the value ('WKK (c€/kWh) 8 0,39')
    # which the parser must skip.
    assert fl.taxes.flanders_renewables == pytest.approx((1.17 + 0.39) / 100.0)
    assert fl.taxes.region_connection_fee == 0.0
    # Wallonia: green-energy + connection fee.
    assert wa.taxes.wallonia_renewables == pytest.approx(0.0303)
    assert wa.taxes.region_connection_fee == pytest.approx(0.00075)
    # Brussels: green-energy only.
    assert bx.taxes.brussels_renewables == pytest.approx(0.0269)
    assert bx.taxes.region_connection_fee == 0.0


def test_wallonia_dso_handles_vertical_layout() -> None:
    # pdfplumber renders Bolt's Wallonia rows with each value on its
    # own line: "AIEG\n 10,58\n 11,77\n 6,38\n ...". The regex uses
    # `\s+` (which matches newlines) between values to handle this.
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1058)
    assert aieg.distribution_peak == pytest.approx(0.1177)
    assert aieg.distribution_offpeak == pytest.approx(0.0638)
    assert aieg.transport == pytest.approx(0.0274)
    assert aieg.data_management_per_year == pytest.approx(19.49)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.03)


def test_a_2025_walloon_card_reads_its_seven_column_table() -> None:
    """The cards up to December 2025 print seven Walloon columns, the 2026
    ten without the Impact bands, and none of their rows read: every Walloon
    month from October to December 2025 was left out of the bill. Each
    column is the other suppliers' figure of that month: ORES 10,79 11,46
    6,63 5,41 on Cociter's and Eneco's October 2025 cards, 13,84 EUR/yr and
    86,96 EUR/kW/yr, their transport 3,1993 and 2,98 beside Bolt's 3,20.
    The 2026 layout's label swap does not apply: TECTEO RESA's row is RESA's
    on those cards too."""
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix_oct_2025.pdf", layout=True), "wallonia"
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    ores = snap.dsos["ores"]
    assert ores.distribution_single == pytest.approx(0.1079)
    assert ores.distribution_peak == pytest.approx(0.1146)
    assert ores.distribution_offpeak == pytest.approx(0.0663)
    assert ores.distribution_exclusive_night == pytest.approx(0.0541)
    assert ores.transport == pytest.approx(0.0320)
    assert ores.data_management_per_year == pytest.approx(13.84)
    assert ores.prosumer_eur_per_kva_year == pytest.approx(86.96)
    assert ores.distribution_pic is None
    assert snap.dsos["resa"].distribution_single == pytest.approx(0.1062)
    assert snap.dsos["resa"].data_management_per_year == pytest.approx(26.50)
    assert snap.dsos["rew"].distribution_single == pytest.approx(0.1148)
    assert snap.dsos["aieg"].distribution_single == pytest.approx(0.0946)


def test_a_2026_walloon_row_never_reads_as_seven_columns() -> None:
    """The seven-column reader stops on a row that goes on, so a 2026 row
    whose ten columns did not read is not taken for its first seven."""
    from custom_components.be_electricity_prices.providers._bolt_overlays import (
        _extract_wallonia_2025_dsos,
    )

    assert _extract_wallonia_2025_dsos(fixture_text("bolt_fix.pdf", layout=True)) == {}


def test_resa_is_cheaper_than_rew_after_label_swap() -> None:
    # Bolt's PDF renders the Liege (RESA / TECTEO) and Wavre (REW /
    # Régie de Wavre) rows under swapped labels in pdfplumber's text
    # extraction; bolt.py compensates with an inverted dict. Across
    # every other supplier in the registry, RESA's distribution_single
    # is consistently lower than REW's. If a future Bolt PDF or
    # pdfplumber release fixes the upstream layout silently, the swap
    # would invert correct pricing, and this assertion catches that.
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "wallonia"
    )
    assert snap.dsos["resa"].distribution_single < snap.dsos["rew"].distribution_single


def test_flanders_dso_includes_transport_in_distribution() -> None:
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders"
    )
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.transport == 0.0
    assert antwerpen.distribution_single == pytest.approx(0.0535)
    # Dedicated exclusive-night circuit rate (group 4), lower than the
    # normal digital distribution so a night meter isn't billed the day rate.
    excl = antwerpen.distribution_exclusive_night
    assert excl == pytest.approx(0.0481)
    assert excl is not None and excl < antwerpen.distribution_single
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.37)


def test_brussels_extracts_sibelga() -> None:
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "brussels"
    )
    sibelga = snap.dsos["sibelga"]
    assert sibelga.distribution_single == pytest.approx(0.0996)
    assert sibelga.distribution_offpeak == pytest.approx(0.0753)
    # The exclusive-night column is now wired (was dropped, falling back
    # to off-peak); 7,53 c€/kWh on this card.
    assert sibelga.distribution_exclusive_night == pytest.approx(0.0753)
    assert sibelga.transport == pytest.approx(0.0227)


def test_unknown_contract_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown Bolt contract"):
            await EXTRACTORS["bolt"].fetch(None, "bogus", "wallonia")  # type: ignore[arg-type]

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("region", "old", "new", "area"),
    [
        # The row the label swap files under RESA.
        ("wallonia", "\nWAVRE ", "\nR.E.W. ", "resa"),
        ("flanders", "Fluvius West", "Fluvius W.", "fluvius_west"),
        ("brussels", "Sibelga", "Bruxelles-Capitale", "sibelga"),
    ],
)
async def test_a_live_card_short_of_an_area_is_refused(
    monkeypatch: pytest.MonkeyPatch, region: str, old: str, new: str, area: str
) -> None:
    """A row that does not read leaves its area out of the card, which was
    adopted as it stood: an entry on that area then failed every tick with
    no network figures to price from. The live card is refused for it, so
    the card held before keeps serving, while the card archive keeps the
    card for its month."""
    text = fixture_text("bolt_fix.pdf", layout=True)
    assert old in text
    short = text.replace(old, new)
    assert area not in parse_snapshot("bolt_fix", short, region).dsos
    monkeypatch.setattr(
        bolt_mod, "_fetch_pdf_text", AsyncMock(return_value=("test://", short))
    )
    with pytest.raises(ShortNetworkTableError, match=rf"\['{area}'\]") as err:
        await bolt_mod.fetch(None, "bolt_fix", region)  # type: ignore[arg-type]
    assert area not in err.value.card.dsos


async def test_a_past_fix_month_keeps_a_short_network_table(freezer: Any) -> None:
    """A past month's card is what the month and a contract signed then are
    billed on, so one short of an area is kept, and the month cache bills
    the missing area on the nearest card of its year that prints it. The
    running month's card is the live one again and is refused as ``fetch``
    refuses it, so the card held stands in."""
    short = fixture_text("bolt_fix.pdf", layout=True).replace("\nWAVRE ", "\nR.E.W. ")
    freezer.move_to("2026-10-15 10:00:00+02:00")
    with patch.object(
        bolt_mod, "fetch_pdf_text_layout", new=AsyncMock(return_value=short)
    ):
        past = await bolt_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "bolt_fix",
            "wallonia",
            date(2026, 4, 1),
        )
        assert past is not None and "resa" not in past.dsos and "rew" in past.dsos
        freezer.move_to("2026-04-15 10:00:00+02:00")
        assert (
            await bolt_mod.fetch_for_month(
                None,  # type: ignore[arg-type]
                "bolt_fix",
                "wallonia",
                date(2026, 4, 1),
            )
            is None
        )


def test_fetch_for_month_rejects_mismatched_month() -> None:
    # The fix card is URL-keyed by month but carries no parseable
    # valid_until, so fetch_for_month cross-checks the printed
    # "<Month> <Year>" header against the requested month. The April
    # fixture is accepted for April and rejected for January, so a CDN
    # serving the wrong month can't mis-bill a past month at its rates.
    from custom_components.be_electricity_prices.providers import bolt

    april_text = fixture_text("bolt_fix.pdf", layout=True)

    async def _run() -> None:
        with patch.object(
            bolt, "fetch_pdf_text_layout", new=AsyncMock(return_value=april_text)
        ):
            accepted = await bolt.fetch_for_month(
                None,  # type: ignore[arg-type]
                "bolt_fix",
                "wallonia",
                date(2026, 4, 1),
            )
            assert accepted is not None
            rejected = await bolt.fetch_for_month(
                None,  # type: ignore[arg-type]
                "bolt_fix",
                "wallonia",
                date(2026, 1, 1),
            )
            assert rejected is None

    asyncio.run(_run())


def test_fetch_for_month_covers_the_whole_fix_folder() -> None:
    """The month archive is keyed on the FOLDER, not on the slug.

    Bolt's fix folder addresses every card in it by month, residential and
    professional, ``fix`` and ``plenty_fix`` alike; only the variable folder
    uses a stable version-number suffix. Requiring the slug to be ``fix`` too
    locked the two plenty_fix contracts out of an archive that exists, so a
    one-year fixed contract signed in January was priced all year at the
    current card, which is the whole point of a fixed product."""
    from custom_components.be_electricity_prices.providers import bolt

    april_text = fixture_text("bolt_fix.pdf", layout=True)

    async def _run() -> None:
        with patch.object(
            bolt, "fetch_pdf_text_layout", new=AsyncMock(return_value=april_text)
        ):
            for contract_id in (
                "bolt_fix",
                "bolt_plenty_fix",
                "bolt_pro_fix",
                "bolt_pro_plenty_fix",
            ):
                got = await bolt.fetch_for_month(
                    None,  # type: ignore[arg-type]
                    contract_id,
                    "wallonia",
                    date(2026, 4, 1),
                )
                assert got is not None, contract_id
            # The variable folder still has no month-addressable card.
            for contract_id in ("bolt_variable", "bolt_plenty", "bolt_online"):
                assert (
                    await bolt.fetch_for_month(
                        None,  # type: ignore[arg-type]
                        contract_id,
                        "wallonia",
                        date(2026, 4, 1),
                    )
                    is None
                ), contract_id

    asyncio.run(_run())


def test_variable_card_carries_both_settlements() -> None:
    """One card, two readings, and the parser has to produce both halves.

    The printed Prix mensuel is what a household settling against the
    RLP-weighted quarter is billed; the coefficients beside it are the same
    formula read per quarter-hour, which is the other settlement Bolt sells on
    the same contract. The card prints EUR/MWh HTVA ("Belpex * 1,1192 +
    13,94"), converted here to the EUR/kWh basis applied against the EUR/kWh
    spot and VAT-baked, since the snapshot's vat_rate is 0.
    """
    snap = parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.1325)
    factor, base = snap.energy.formula_factor, snap.energy.formula_base
    assert factor is not None and base is not None
    assert factor == pytest.approx(1.1192 * 1.06)
    assert base == pytest.approx(13.94 / 1000.0 * 1.06)
    # Cross-check the two readings against each other: at the card's implied
    # Belpex (~0.0992 EUR/kWh) the formula reproduces the printed rate.
    assert factor * 0.0992 + base == pytest.approx(0.1325, abs=1e-3)


def test_ticking_the_settlement_box_yields_the_dynamic_leg() -> None:
    """What the retired bolt_dynamic contract used to be, now reached through
    the entry.

    Same coefficients, same standing charge, same card: only the index the
    formula reads changes, which is exactly what Bolt's own clause says.
    """
    snap = parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    )
    moved = resolve_settlement_grid(snap, quarter_hourly=True)
    assert isinstance(moved.energy, DynamicRates)
    assert moved.energy.quarter_hourly is True
    assert moved.energy.factor == pytest.approx(1.1192 * 1.06)
    assert moved.energy.base == pytest.approx(13.94 / 1000.0 * 1.06)
    assert moved.energy.yearly_fixed_fee == snap.energy.yearly_fixed_fee
    # The feed-in leg is parsed as the dynamic settlement credits it, per
    # quarter-hour, so ticking the box leaves it as it was.
    assert moved.injection == snap.injection
    assert moved.injection is not None
    assert moved.injection.factor == pytest.approx(0.94)


def test_the_injection_formula_is_the_row_below_one() -> None:
    """The injection row is the Belpex formula whose factor is < 1 (Bolt
    redistributes a fraction of the spot). Even when the card prints
    per-meter-type consumption rows with DIFFERING factors, the parser must
    pick the injection row, not the first consumption row that differs from
    the first."""
    text = (
        "Injection\n"
        "Prix mensuel 3,40 -0,43 Compteur\n"
        # The heading every card states its formulas' unit in.
        "Type de compteur Formule tarifaire (€/MWh, HTVA)\n"
        "Simple Belpex * 1,10 + 13,94\n"
        "Jour Belpex * 1,12 + 13,94\n"
        "Nuit Belpex * 1,11 + 13,94\n"
        "Injection nuit Belpex * 0,94 - 11,33\n"
    )
    inj = bolt_mod._extract_injection(text)
    assert inj is not None
    assert inj.factor == pytest.approx(0.94)
    assert inj.base == pytest.approx(-11.33 / 1000.0)
    assert inj.slot_indexed is True


def test_publication_month_tolerates_a_misspelled_accent() -> None:
    """Bolt's August 2026 fixed card prints "Aôut 2026" - the circumflex on
    the wrong vowel - and an exact accent class blanked the label on that
    typo. The header is a display label that never feeds pricing, so a
    misspelling must still produce a label rather than an empty string."""
    from custom_components.be_electricity_prices.providers.bolt import (
        _extract_publication_month,
    )

    assert _extract_publication_month("Aôut 2026 /Résidentiel\n") == "Aôut 2026"
    # The correctly spelled months keep working.
    for header in ("Août 2026", "Juin 2026", "Février 2026", "Décembre 2025"):
        assert _extract_publication_month(f"{header} /Résidentiel\n") == header
    # A line that is not a month header still yields no label.
    assert _extract_publication_month("Carte Tarifaire\nBolt Fixe\n") == ""


# ---- professional cards ------------------------------------------------------


def test_pro_contracts_are_registered_and_flagged() -> None:
    contracts = {c.id: c for c in EXTRACTORS["bolt"].contracts}
    assert contracts["bolt_pro_variable"].professional is True
    assert contracts["bolt_variable"].professional is False
    assert contracts["bolt_pro_variable"].quarter_hourly_option is True
    assert contracts["bolt_pro_fix"].quarter_hourly_option is False


def test_pro_document_url_swaps_the_segment() -> None:
    from custom_components.be_electricity_prices.providers.bolt import (
        _CONTRACTS_BY_ID,
        _document_url,
    )

    # Pin the segment, not the version: the variable version is resolved
    # from the listing at fetch time, so asserting a number here is what
    # let a stale pin sit unnoticed for ten weeks.
    assert _document_url(_CONTRACTS_BY_ID["bolt_variable"], suffix="13").endswith(
        "/var/bolt_res_el_fr_13.pdf"
    )
    assert _document_url(_CONTRACTS_BY_ID["bolt_pro_variable"], suffix="13").endswith(
        "/var/bolt_pro_el_fr_13.pdf"
    )


_CDN = "https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists"


def _linked(*paths: str) -> str:
    """A listing linking the cards at ``paths`` on Bolt's CDN."""
    return "".join(f'<a href="{_CDN}/{path}">card</a>' for path in paths)


def _contract(contract_id: str) -> bolt_mod._ContractDef:
    return bolt_mod._CONTRACTS_BY_ID[contract_id]


@pytest.mark.parametrize(
    ("contract_id", "region", "path"),
    [
        ("bolt_online", "flanders", "2026/online_res_el_fr_vlg_20261201.pdf"),
        ("bolt_online", "wallonia", "2026/online_res_el_fr_vlg_20261201.pdf"),
        ("bolt_pro_fix", "brussels", "2026/fix_pro_el_fr_vlg_20261201.pdf"),
        ("bolt_plenty", "wallonia", "2026/plenty_res_el_fr_wal_20261201.pdf"),
        ("bolt_plenty_fix", "brussels", "2026/plenty_fix_res_el_fr_bru_20261201.pdf"),
        (
            "bolt_pro_plenty_online",
            "flanders",
            "2026/plenty_online_pro_el_fr_vlg_20261201.pdf",
        ),
    ],
)
async def test_the_card_in_force_is_read_off_the_listing(
    freezer: Any, contract_id: str, region: str, path: str
) -> None:
    """Bolt's listing stopped linking files.boltenergie.be between 17 and 18
    December 2026 (issue #210): each card is on its CDN under the region
    and the day it applies from, and every fetch failed on "the listing
    advertises no online/res variable card". The region's own card is read
    where the listing links one, which it does for Plenty, else the
    Flanders one, which it links for every product."""
    freezer.move_to("2026-12-18 12:00:00+01:00")
    url = await bolt_mod._card_url(None, _contract(contract_id), region)  # type: ignore[arg-type]
    assert url == f"{_CDN}/{path}"


@pytest.mark.parametrize(
    ("now", "day"),
    [
        ("2026-11-30 23:30:00+01:00", "20261101"),
        ("2026-12-18 12:00:00+01:00", "20261201"),
        ("2027-01-01 00:30:00+01:00", "20270101"),
    ],
    ids=["before", "running", "next-linked-early"],
)
async def test_the_latest_card_in_force_is_read(
    freezer: Any, now: str, day: str
) -> None:
    """Bolt leaves superseded cards served, so the newest card in force is
    the one billed; one linked before its first day does not bill yet. The
    day turns over at midnight in Brussels."""
    freezer.move_to(now)
    page = _linked(
        "2026/online_res_el_fr_vlg_20261101.pdf",
        "2026/online_res_el_fr_vlg_20261201.pdf",
        "2027/online_res_el_fr_vlg_20270101.pdf",
    )
    with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=page)):
        url = await bolt_mod._card_url(None, _contract("bolt_online"), "flanders")  # type: ignore[arg-type]
    assert url.endswith(f"_vlg_{day}.pdf")


@pytest.mark.parametrize(
    ("now", "day"),
    [
        ("2026-03-13 23:00:00+01:00", "20260301"),
        ("2026-03-14 00:30:00+01:00", "20260314"),
    ],
    ids=["first-card", "reissue"],
)
async def test_a_fixed_card_reissued_within_its_month_is_read_from_its_day(
    freezer: Any, now: str, day: str
) -> None:
    """March 2026's fixed cards were for the 1st to the 13th and the 14th to
    the 31st. Under their day on the CDN, the reissue bills from its own."""
    freezer.move_to(now)
    page = _linked(
        "2026/fix_res_el_fr_vlg_20260301.pdf", "2026/fix_res_el_fr_vlg_20260314.pdf"
    )
    with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=page)):
        url = await bolt_mod._card_url(None, _contract("bolt_fix"), "flanders")  # type: ignore[arg-type]
    assert url == f"{_CDN}/2026/fix_res_el_fr_vlg_{day}.pdf"


@pytest.mark.parametrize(
    ("contract_id", "day"),
    [("bolt_variable", "20261201"), ("bolt_online", "20261101")],
)
async def test_the_card_is_read_per_slug(
    freezer: Any, contract_id: str, day: str
) -> None:
    """Nothing makes the products move together: a slug whose card lags is
    read at its own card, not at a day it has no card for."""
    freezer.move_to("2026-12-18 12:00:00+01:00")
    page = _linked(
        "2026/bolt_res_el_fr_vlg_20261201.pdf", "2026/online_res_el_fr_vlg_20261101.pdf"
    )
    with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=page)):
        url = await bolt_mod._card_url(None, _contract(contract_id), "flanders")  # type: ignore[arg-type]
    assert url.endswith(f"_vlg_{day}.pdf")


@pytest.mark.parametrize(
    "page",
    [
        _linked("2026/bolt_res_el_fr_vlg_20261201.pdf"),
        _linked("2026/bolt_pro_el_fr_vlg_2026-12-01.pdf"),
        _linked("2026/bolt_pro_el_fr_vlg_20261301.pdf"),
        _linked("2026/bolt_pro_el_fr_vlg_20270101.pdf"),
        _linked("2026/bolt_pro_ng_fr_vlg_20261201.pdf"),
    ],
    ids=["other-segment", "reshaped-day", "no-such-day", "future", "gas"],
)
async def test_no_card_in_force_raises(freezer: Any, page: str) -> None:
    """A pro card missing from the listing fails, not silently take the res
    one, and so does a day that no calendar has, or one still to come."""
    freezer.move_to("2026-12-18 12:00:00+01:00")
    with (
        patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=page)),
        pytest.raises(ExtractorError, match="no bolt/pro card in force"),
    ):
        await bolt_mod._card_url(None, _contract("bolt_pro_variable"), "flanders")  # type: ignore[arg-type]


@pytest.mark.parametrize("contract_id", ["bolt_variable", "bolt_fix"])
@pytest.mark.parametrize(
    ("listing", "transient"),
    [
        pytest.param(
            ExtractorError(
                "network error fetching https://www.boltenergie.be/fr/listes-des-prix:"
                " TimeoutError"
            ),
            True,
            id="unreadable",
        ),
        pytest.param(
            _linked("2026/plenty_res_el_fr_vlg_20261201.pdf"), False, id="no-card"
        ),
    ],
)
def test_the_fetch_raises_when_the_listing_gives_nothing(
    listing: str | ExtractorError, transient: bool, contract_id: str
) -> None:
    """A listing outage used to fall back to a fixed version, "13", which on
    1 October 2026 was September's card: Bolt leaves superseded cards served,
    so the fetch succeeded and billed last quarter's prices, 14,18 c/kWh
    where October's card prints 19,05. The outage now fails the fetch the way
    a supplier outage does, so the coordinator keeps the card it holds, and
    a fixed card too: its address is the listing's since December 2026."""
    mock = (
        AsyncMock(side_effect=listing)
        if isinstance(listing, ExtractorError)
        else AsyncMock(return_value=listing)
    )
    seen: list[str] = []

    async def _capture(_session: object, url: str, **_kw: object) -> str:
        seen.append(url)
        return fixture_text("bolt_variable.pdf", layout=True)

    async def _run() -> None:
        with (
            patch.object(bolt_mod, "fetch_text", new=mock),
            patch.object(bolt_mod, "fetch_pdf_text_layout", new=_capture),
        ):
            await bolt_mod.fetch(None, contract_id, "flanders")  # type: ignore[arg-type]

    with pytest.raises(ExtractorError) as caught:
        asyncio.run(_run())
    assert is_transient_fetch_error(str(caught.value)) is transient
    assert seen == []


def test_the_fetch_reads_the_card_the_listing_links(freezer: Any) -> None:
    """Regression: a hardcoded _VARIABLE_SUFFIX billed June's formula for
    ten weeks after Bolt shipped _13, with no error to notice."""
    freezer.move_to("2026-12-18 12:00:00+01:00")
    text = fixture_text("bolt_variable.pdf", layout=True)
    seen: list[str] = []

    async def _capture(_session: object, url: str, **_kw: object) -> str:
        seen.append(url)
        return text

    async def _run() -> None:
        with patch.object(bolt_mod, "fetch_pdf_text_layout", new=_capture):
            await bolt_mod.fetch(None, "bolt_variable", "flanders")  # type: ignore[arg-type]

    asyncio.run(_run())
    assert seen == [f"{_CDN}/2026/bolt_res_el_fr_vlg_20261201.pdf"]


# The old file host's listing, as the card archive holds it for the rows it
# read up to 17 December 2026. A version ahead of any card the tests read, so
# only a working resolver satisfies them.
_LISTING_HTML = """
<a href="https://files.boltenergie.be/pricelists/fix/fix_res_el_fr_202608.pdf">fix</a>
<a href="https://files.boltenergie.be/pricelists/var/bolt_res_el_fr_9.pdf">old</a>
<a href="https://files.boltenergie.be/pricelists/var/bolt_res_el_fr_14.pdf">current</a>
<a href="https://files.boltenergie.be/pricelists/var/bolt_pro_el_fr_14.pdf">pro</a>
<a href="https://files.boltenergie.be/pricelists/var/online_res_el_fr_14.pdf">online</a>
"""

# The four variable slugs moved in lockstep, but nothing made them.
_LISTING_HTML_LAGGING = """
<a href="https://files.boltenergie.be/pricelists/var/bolt_res_el_fr_13.pdf">bolt</a>
<a href="https://files.boltenergie.be/pricelists/var/online_res_el_fr_12.pdf">online</a>
<a href="https://files.boltenergie.be/pricelists/var/plenty_res_el_fr_11.pdf">plenty</a>
"""

_REISSUED = (
    '<a href="https://files.boltenergie.be/pricelists/fix/fix_res_el_fr_202603.pdf">fix</a>'
    '<a href="https://files.boltenergie.be/pricelists/fix/fix_res_el_fr_202603_2.pdf">fix</a>'
    '<a href="https://files.boltenergie.be/pricelists/fix/fix_pro_el_fr_202603.pdf">pro</a>'
)


@pytest.mark.parametrize(
    ("listing", "contract_id", "suffix"),
    [
        pytest.param(
            _LISTING_HTML, "bolt_variable", "var/bolt_res_el_fr_14", id="9-13"
        ),
        pytest.param(
            _LISTING_HTML, "bolt_pro_variable", "var/bolt_pro_el_fr_14", id="pro"
        ),
        pytest.param(
            _LISTING_HTML_LAGGING,
            "bolt_online",
            "var/online_res_el_fr_12",
            id="lagging",
        ),
        pytest.param(
            _LISTING_HTML_LAGGING,
            "bolt_plenty",
            "var/plenty_res_el_fr_11",
            id="furthest",
        ),
        pytest.param(_REISSUED, "bolt_fix", "fix/fix_res_el_fr_202603_2", id="reissue"),
        pytest.param(
            _REISSUED.replace("fix_res_el_fr_202603.pdf", "x.pdf"),
            "bolt_fix",
            "fix/fix_res_el_fr_202603_2",
            id="reissue-only",
        ),
        pytest.param(
            _REISSUED.replace("202603_2", "202602_2"),
            "bolt_fix",
            "fix/fix_res_el_fr_202603",
            id="other-month",
        ),
        pytest.param(
            _LISTING_HTML, "bolt_fix", "fix/fix_res_el_fr_202603", id="by-month"
        ),
    ],
)
async def test_the_old_hosts_listing_is_read_as_it_was(
    freezer: Any, listing: str, contract_id: str, suffix: str
) -> None:
    """The card archive replays every row it read up to 17 December 2026 on
    the listing it read then, which linked files.boltenergie.be: a variable
    card at its newest version, compared as a number and per slug, a fixed
    one at its month or the highest reissue of it the listing links. Read
    the new way only, the 144 live rows of September to December 2026 no
    longer replayed, and a row that does not replay is not settled in
    place."""
    freezer.move_to("2026-03-20 12:00:00+01:00")
    with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=listing)):
        url = await bolt_mod._card_url(None, _contract(contract_id), "wallonia")  # type: ignore[arg-type]
    assert url == f"{bolt_mod._BASE_URL}/{suffix}.pdf"


async def test_the_old_hosts_listing_without_the_card_raises() -> None:
    """A version that is no number, or a pro card the listing does not link,
    is the catalog change it is, as it was then."""
    for listing, contract_id in (
        (
            '<a href="/pricelists/var/bolt_res_el_fr_11b.pdf">reshaped</a>',
            "bolt_variable",
        ),
        (
            '<a href="/pricelists/var/bolt_res_el_fr_13.pdf">res</a>',
            "bolt_pro_variable",
        ),
    ):
        with (
            patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=listing)),
            pytest.raises(ExtractorError, match="card in force"),
        ):
            await bolt_mod._card_url(None, _contract(contract_id), "flanders")  # type: ignore[arg-type]


async def test_an_old_link_beside_the_cdn_ones_is_not_read(freezer: Any) -> None:
    """The old host keeps every superseded card served, so a stray link to
    it on a listing that links the CDN must not take the card's place."""
    freezer.move_to("2026-12-18 12:00:00+01:00")
    page = _DECEMBER_LISTING + _LISTING_HTML
    with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=page)):
        url = await bolt_mod._card_url(None, _contract("bolt_variable"), "flanders")  # type: ignore[arg-type]
    assert url == f"{_CDN}/2026/bolt_res_el_fr_vlg_20261201.pdf"


@pytest.mark.parametrize(
    ("first", "reissue", "read"),
    [
        (
            "Bolt Fixe\n01/03/2026-13/03/2026 - résidentiel",
            "14/03/2026 - 31/03/2026 - résidentiel",
            "202603_2",
        ),
        ("Bolt Fixe\nMars 2026 - résidentiel", None, "202603"),
        ("Bolt Fixe\n01/03/2026-13/03/2026 - résidentiel", None, None),
        ("Bolt Fixe\n01/03/2026-31/03/2026 - professionnel HTVA", None, "202603"),
    ],
    ids=["reissued", "whole-month", "no-reissue", "every-day"],
)
async def test_a_past_fixed_month_is_the_card_in_force_on_its_last_day(
    first: str, reissue: str | None, read: str | None
) -> None:
    """March 2026's first card was for the 1st to the 13th and said so, and
    the month was billed on it: the card in force at its end is the "_2"
    reissue, the one the fetch read as March ended."""
    plain = f"{bolt_mod._BASE_URL}/fix/fix_res_el_fr_202603.pdf"
    texts = {plain: first}
    if reissue is not None:
        texts[plain.replace(".pdf", "_2.pdf")] = reissue

    async def text(_session: object, url: str, **_kw: object) -> str:
        if url not in texts:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return texts[url]

    found = await card_on_last_day(
        partial(text, None),
        partial(bolt_mod._document_url, bolt_mod._CONTRACTS_BY_ID["bolt_fix"]),
        date(2026, 3, 1),
    )
    if read is None:
        assert found is None
    else:
        assert found is not None
        assert found[0] == f"{bolt_mod._BASE_URL}/fix/fix_res_el_fr_{read}.pdf"


# March 2026's two fixed cards, as Bolt still serves them: the first for the
# 1st to the 13th, its reissue from the 14th.
_MARCH_CARDS = {
    "fix_res_el_fr_202603.pdf": "bolt_fix_2026-03.pdf",
    "fix_res_el_fr_202603_2.pdf": "bolt_fix_2026-03_2.pdf",
}


def _serve_march(monkeypatch: pytest.MonkeyPatch, cards: dict[str, str]) -> list[str]:
    """Bolt's fix folder serving ``cards`` by file name, answering 404 for
    any other. Returns the addresses read."""
    read: list[str] = []

    async def text(_session: object, url: str, **_kw: object) -> str:
        read.append(url)
        name = url.rsplit("/", 1)[-1]
        if name not in cards:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return fixture_text(cards[name], layout=True)

    monkeypatch.setattr(bolt_mod, "fetch_pdf_text_layout", text)
    return read


@pytest.mark.parametrize(
    ("day", "single", "label"),
    [
        (date(2026, 3, 1), 0.1298, "2026-03-01 to 2026-03-13"),
        (date(2026, 3, 13), 0.1298, "2026-03-01 to 2026-03-13"),
        (date(2026, 3, 14), 0.1561, "2026-03-14 to 2026-03-31"),
        (date(2026, 3, 31), 0.1561, "2026-03-14 to 2026-03-31"),
    ],
)
async def test_a_fixed_card_reissued_in_its_month_is_read_by_the_day(
    monkeypatch: pytest.MonkeyPatch, day: date, single: float, label: str
) -> None:
    """Bolt's fixed card of March 2026 is 12,98 c/kWh up to the 13th and its
    reissue 15,61 from the 14th, each naming its days in its title: the card
    in force on the day signed is the one whose days hold it, labelled with
    those days, since neither prints a month header."""
    _serve_march(monkeypatch, _MARCH_CARDS)
    snap = await bolt_mod.fetch_on_day(
        None,  # type: ignore[arg-type]
        "bolt_fix",
        "flanders",
        day,
    )
    assert snap is not None
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(single)
    assert snap.publication_label == label
    assert label_month_end(snap.publication_label) is None
    assert EXTRACTORS["bolt"].fetch_on_day is bolt_mod.fetch_on_day


async def test_a_month_with_one_fixed_card_has_no_day_to_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No reissue filed for the month: its card is the month's own, which the
    month's lookup reads, so the day's answers None after one request. A
    variable product is never read by the day."""
    read = _serve_march(monkeypatch, {"fix_res_el_fr_202604.pdf": "bolt_fix.pdf"})
    got = await bolt_mod.fetch_on_day(
        None,  # type: ignore[arg-type]
        "bolt_fix",
        "flanders",
        date(2026, 4, 20),
    )
    assert got is None
    assert [url.rsplit("/", 1)[-1] for url in read] == ["fix_res_el_fr_202604_2.pdf"]
    read.clear()
    got = await bolt_mod.fetch_on_day(
        None,  # type: ignore[arg-type]
        "bolt_variable",
        "flanders",
        date(2026, 6, 25),
    )
    assert got is None
    assert read == []


async def test_a_day_read_that_fails_in_transit_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout is no answer: it raises, so the day is asked again rather
    than taken for a month with one card."""

    async def text(_session: object, url: str, **_kw: object) -> str:
        raise ExtractorError(f"network error fetching {url}: timeout")

    monkeypatch.setattr(bolt_mod, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError, match="network error"):
        await bolt_mod.fetch_on_day(
            None,  # type: ignore[arg-type]
            "bolt_fix",
            "flanders",
            date(2026, 3, 20),
        )


@pytest.mark.parametrize(
    "failing",
    ["fix_res_el_fr_202603_2.pdf", "fix_res_el_fr_202603.pdf"],
    ids=["reissue", "first card"],
)
@pytest.mark.parametrize(
    "error",
    ["expected a PDF, got a web page at {url}", "Bolt: the card at {url} is empty"],
    ids=["web page", "unreadable"],
)
async def test_a_day_card_read_wrong_raises_rather_than_reads_one_card(
    monkeypatch: pytest.MonkeyPatch, failing: str, error: str
) -> None:
    """Only Bolt's 404 says the month had one card, an answer kept for
    good: a web page served in either card's place, or a card that would not
    read, raises, so the day is asked again."""
    _serve_march(monkeypatch, _MARCH_CARDS)
    served = bolt_mod.fetch_pdf_text_layout

    async def text(session: Any, url: str, **kw: Any) -> str:
        if url.endswith("/" + failing):
            raise ExtractorError(error.format(url=url))
        return await served(session, url, **kw)

    monkeypatch.setattr(bolt_mod, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError):
        await bolt_mod.fetch_on_day(
            None,  # type: ignore[arg-type]
            "bolt_fix",
            "flanders",
            date(2026, 3, 20),
        )


async def test_a_reissue_bolt_says_is_gone_reads_one_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 410 is Bolt saying it files no such card, as its 404 is."""

    async def text(_session: object, url: str, **_kw: object) -> str:
        raise ExtractorError(f"HTTP 410 fetching {url}")

    monkeypatch.setattr(bolt_mod, "fetch_pdf_text_layout", text)
    got = await bolt_mod.fetch_on_day(
        None,  # type: ignore[arg-type]
        "bolt_fix",
        "flanders",
        date(2026, 3, 20),
    )
    assert got is None


async def test_a_day_card_that_does_not_parse_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reissue on file whose card does not parse is no month with one
    card either: the day is asked again."""
    _serve_march(monkeypatch, {"fix_res_el_fr_202603.pdf": "bolt_fix_2026-03.pdf"})
    served = bolt_mod.fetch_pdf_text_layout

    async def text(session: Any, url: str, **kw: Any) -> str:
        if url.endswith("_2.pdf"):
            return "Bolt Fixe\n14/03/2026 - 31/03/2026 - résidentiel"
        return await served(session, url, **kw)

    monkeypatch.setattr(bolt_mod, "fetch_pdf_text_layout", text)
    with pytest.raises(ExtractorError, match="did not read"):
        await bolt_mod.fetch_on_day(
            None,  # type: ignore[arg-type]
            "bolt_fix",
            "flanders",
            date(2026, 3, 20),
        )


@pytest.mark.parametrize(
    ("signed", "day", "single", "card"),
    [
        (False, "2026-03-20", 0.1298, "2026-03"),
        (True, "2026-03-05", 0.1298, "2026-03-01 to 2026-03-13"),
        (True, "2026-03-20", 0.1561, "2026-03-14 to 2026-03-31"),
    ],
    ids=["no day", "signed on the 5th", "signed on the 20th"],
)
async def test_a_march_2026_signer_is_billed_the_card_of_their_day(
    hass: Any,
    freezer: Any,
    monkeypatch: pytest.MonkeyPatch,
    signed: bool,
    day: str,
    single: float,
    card: str,
) -> None:
    """With the card archive on, March 2026 is the first card, 12,98 c/kWh,
    whatever day of March a contract was signed: so it stays without the
    signing day. A household that says its tariff card date is the day it
    signed is billed the card of that day, 15,61 from the 14th, and the
    signing card it is shown names that card's days."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.const import (
        CONF_SIGNED_ON_CARD_DATE,
        DOMAIN,
    )
    from tests.harness import MockConfigEntry

    freezer.move_to("2026-12-10 12:00:00+01:00")
    _serve_march(monkeypatch, _MARCH_CARDS)
    first = parse_snapshot(
        "bolt_fix",
        fixture_text("bolt_fix_2026-03.pdf", layout=True),
        "flanders",
        "archive",
    )
    today = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders", "now"
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_fix",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "tariff_card_date": day,
            **({CONF_SIGNED_ON_CARD_DATE: True} if signed else {}),
        },
    )
    with patch.object(cohort, "month_card", AsyncMock(return_value=first)):
        legs = await cohort._cohort_legs(
            hass, MagicMock(), EXTRACTORS["bolt"], "bolt_fix", "flanders", entry, today
        )
    assert isinstance(legs.energy, FixedRates)
    assert legs.energy.single == pytest.approx(single)
    assert legs.card == card


def test_probe_keys_on_the_card_and_its_own_freshness(freezer: Any) -> None:
    """Bolt overwrites a card in place: the October 2026 Online card was
    served from 30 September and replaced on 2 October at the same version.
    The probe keyed on the listing's ETag, which did not move, so the first
    edition was held until the listing next changed. The key is now the card
    the fetch reads and its own Last-Modified, the Online card's too for
    Plenty Online, which is billed on its formula, each the region's own."""
    freezer.move_to("2026-12-18 12:00:00+01:00")
    listing = _DECEMBER_LISTING
    online = f"{_CDN}/2026/online_res_el_fr_vlg_20261201.pdf"
    plenty = f"{_CDN}/2026/plenty_online_res_el_fr_vlg_20261201.pdf"
    stamps = {
        bolt_mod._LISTING_URL: '"listing"',
        online: "Wed, 30 Sep 2026 12:37:55 GMT",
        plenty: "Wed, 30 Sep 2026 12:40:02 GMT",
    }

    async def head(_session: object, url: str, **_kw: object) -> str | None:
        return stamps.get(url)

    async def key(contract_id: str, page: str = listing) -> str | None:
        with (
            patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=page)),
            patch.object(bolt_mod, "head_freshness_key", new=head),
        ):
            return await bolt_mod.probe(None, contract_id, "flanders")  # type: ignore[arg-type]

    first = asyncio.run(key("bolt_online"))
    assert first == f"{online} Wed, 30 Sep 2026 12:37:55 GMT"
    first_plenty = asyncio.run(key("bolt_plenty_online"))
    assert (
        first_plenty is not None and online in first_plenty and plenty in first_plenty
    )
    stamps[online] = "Fri, 02 Oct 2026 08:40:44 GMT"
    assert asyncio.run(key("bolt_online")) != first
    assert asyncio.run(key("bolt_plenty_online")) != first_plenty
    fixed = f"{_CDN}/2026/fix_res_el_fr_vlg_20261201.pdf"
    stamps[fixed] = "Tue, 15 Dec 2026 15:28:06 GMT"
    assert asyncio.run(key("bolt_fix")) == f"{fixed} Tue, 15 Dec 2026 15:28:06 GMT"
    # No signal, so the TTL decides: no card on the listing, a card that
    # answers with no header, an unknown contract.
    assert asyncio.run(key("bolt_online", "")) is None
    assert asyncio.run(key("bolt_fix", "")) is None
    assert asyncio.run(key("bolt_variable")) is None
    assert asyncio.run(key("unknown")) is None


def test_pro_card_is_parsed_ex_vat() -> None:
    snap = parse_snapshot(
        "bolt_pro_variable",
        fixture_text("bolt_pro_variable.pdf", layout=True),
        "flanders",
    )
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    assert snap.injection is not None
    assert snap.injection.vat_applies is True


def test_pro_inline_bihourly_row_is_not_read_as_exclusive_night() -> None:
    """Some Bolt renders inline all four columns on the Prix mensuel row
    (mono, Jour, Nuit, Exclusif nuit) instead of two. Reading that with
    the two-number rule takes Jour for the exclusive-night rate and bills
    a night circuit at the day price."""
    snap = parse_snapshot(
        "bolt_pro_variable",
        fixture_text("bolt_pro_variable.pdf", layout=True),
        "flanders",
    )
    assert isinstance(snap.energy, VariableRates)
    # Card row: Prix mensuel 12,62  13,85  11,53  11,53
    assert snap.energy.current == pytest.approx(0.1262)
    assert snap.energy.peak == pytest.approx(0.1385)
    assert snap.energy.offpeak == pytest.approx(0.1153)
    assert snap.energy.exclusive_night == pytest.approx(0.1153)


def test_pro_formula_is_not_vat_scaled() -> None:
    """The professional card drops the "N% TVA" phrase the multiplier
    reads. Falling back to the residential 6% default would scale the
    formula on a card that is already ex-VAT, and vat_rate would then
    scale it again."""
    snap = parse_snapshot(
        "bolt_pro_variable",
        fixture_text("bolt_pro_variable.pdf", layout=True),
        "flanders",
    )
    assert isinstance(snap.energy, VariableRates)
    # Card formula: 1,1192 x Belpex + 15,10 EUR/MWh HTVA.
    assert snap.energy.formula_factor == pytest.approx(1.1192)
    assert snap.energy.formula_base == pytest.approx(0.01510)
    # And it survives the move onto the quarter-hourly grid unscaled.
    moved = resolve_settlement_grid(snap, quarter_hourly=True)
    assert isinstance(moved.energy, DynamicRates)
    assert moved.energy.factor == pytest.approx(1.1192)


def test_pro_card_without_htva_is_refused() -> None:
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        _consumption_formula,
    )

    text = fixture_text("bolt_pro_variable.pdf", layout=True)
    with pytest.raises(ExtractorError, match="HTVA"):
        _consumption_formula(text.replace("HTVA", "TTC"), professional=True)


def test_pro_fixed_card_still_parses() -> None:
    snap = parse_snapshot(
        "bolt_pro_fix", fixture_text("bolt_pro_fix.pdf", layout=True), "flanders"
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.taxes.vat_rate == pytest.approx(0.21)


def test_pro_flanders_bills_the_non_residential_energy_fund() -> None:
    """A business connection pays the 'non-résidentiel' row (10,07 EUR/month
    on this card), not the 'résidentiel' one that is '-' for a domiciled
    household. Reading the residential row dropped 120,84 EUR/yr."""
    snap = parse_snapshot(
        "bolt_pro_fix", fixture_text("bolt_pro_fix.pdf", layout=True), "flanders"
    )
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(10.07)


def test_residential_flanders_energy_fund_stays_zero() -> None:
    """The residential row is '-' for a domiciled household, and the card's
    non-residential row must not leak into a residential contract."""
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders"
    )
    assert snap.taxes.energy_fund_eur_per_month == 0.0


def test_pro_energy_fund_is_flanders_only() -> None:
    """The Flemish fund is not levied in Wallonia or Brussels."""
    text = fixture_text("bolt_pro_fix.pdf", layout=True)
    for region in ("wallonia", "brussels"):
        snap = parse_snapshot("bolt_pro_fix", text, region)
        assert snap.taxes.energy_fund_eur_per_month == 0.0


def test_pre_redesign_archive_card_still_parses() -> None:
    """Bolt redesigned its cards between March and April 2026, and the earlier
    archive PDFs are still served.

    They carry no `Prix mensuel` row: the rates sit under `Coût de l'énergie`
    with one labelled line per meter type, and the three regional tax columns
    are inline on the label line rather than below it. parse_snapshot raised,
    fetch_for_month swallowed it, and every Q1 month of a year-to-date walk
    silently billed at the CURRENT card's rate instead -- 16,71 c€/kWh where
    January was 13,27.
    """
    snap = parse_snapshot(
        "bolt_fix",
        fixture_text("bolt_fix_jan_legacy.pdf", layout=True),
        "flanders",
        "test://bolt-202601",
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1327)
    assert snap.energy.yearly_fixed_fee == pytest.approx(131.88)
    # The federal levies of that month, read off the inline three-column row.
    assert snap.taxes.federal_excise == pytest.approx(0.050329)
    assert snap.taxes.energy_contribution == pytest.approx(0.0020417)


def test_pre_redesign_archive_card_carries_its_overlays_too() -> None:
    """Making the old layout's ENERGY block parse left its overlays behind.

    The card prints all three, just differently, and each miss was silent:
    ``SIBELGA`` in caps (the DSO regex only matched ``Sibelga``, so the dso
    map came back EMPTY and a Brussels year-to-date skipped every archived
    month outright -- static_breakdown raises KeyError on a missing DSO and
    the walk reads that as "no rate to apply", billing Q1 at zero); the
    connection fee behind parenthesised footnote markers ``(*)(***)`` rather
    than bare digits, so Wallonia billed it at zero; and the feed-in
    indicative as a three-column FL/WAL/BX row instead of ``Prix mensuel``,
    so the credit vanished for those months.
    """
    text = fixture_text("bolt_fix_jan_legacy.pdf", layout=True)

    # "Injection (c€/kWh) 5,87 6,69 3,78" under "Tarif d'injection (HTVA)".
    # Those columns are METER REGISTERS (their header is "(*) TVA non
    # applicable. Simple Jour Nuit" and the Belpex row above shares them),
    # not regions. The VL/WAL/BX headers on that page govern the tax rows.
    # Reading them as regions credited Wallonia the Jour rate (6,69) and
    # Brussels the Nuit one (3,78); every region carries the Simple column,
    # the same way the current card's "Prix mensuel" branch does, and the
    # Jour and Nuit ones as the register figures of the table above them,
    # which no fixed entry is credited (the leg is not ``bi_hourly``).
    for region in ("flanders", "wallonia", "brussels"):
        snap = parse_snapshot("bolt_fix", text, region, "test://bolt-202601")
        assert snap.injection is not None, region
        assert snap.injection.current == pytest.approx(0.0587, abs=5e-5), region
        assert snap.injection.peak == pytest.approx(0.0669, abs=5e-5), region
        assert snap.injection.offpeak == pytest.approx(0.0378, abs=5e-5), region
        assert not snap.injection.bi_hourly, region

    # "Redevance de raccordement (c€/kWh) (*)(***) - 0,075 -": Wallonia only.
    assert parse_snapshot(
        "bolt_fix", text, "wallonia", "test://"
    ).taxes.region_connection_fee == pytest.approx(0.00075)
    assert parse_snapshot(
        "bolt_fix", text, "flanders", "test://"
    ).taxes.region_connection_fee == pytest.approx(0.0)

    # "Cogénération (c€/kWh)* 0,39 -" is the archive card's name for the row
    # the current one labels "WKK": French throughout, and Flanders-only. The
    # certificats row still parsed, so missing it just dropped 0,39 c€/kWh.
    flanders = parse_snapshot("bolt_fix", text, "flanders", "test://")
    assert flanders.taxes.flanders_renewables == pytest.approx(0.0156)

    # "Cotisation Fond énergie (€/mois) (*)" then a separate
    # "Non-résidentiel 10,07 - -" row, where the current card puts both on one
    # labelled line. The professional editions walk this archive too.
    assert bolt_mod._extract_energy_fund(text, professional=True) == pytest.approx(
        10.07
    )
    # The residential row on the same card is "-", so residential stays 0.
    assert bolt_mod._extract_energy_fund(text) == pytest.approx(0.0)

    # "SIBELGA 9,96 9,96 7,53 7,53 2,27 14,73 -": the month must be priceable.
    brussels = parse_snapshot("bolt_fix", text, "brussels", "test://")
    assert "sibelga" in brussels.dsos
    assert (
        compute_breakdown(
            brussels,
            "sibelga",
            "brussels",
            datetime(2026, 1, 15, 12, 0, tzinfo=UTC),
        )
        is not None
    )


def test_a_tax_row_is_bounded_and_may_hold_whole_numbers() -> None:
    """Telling a value from a footnote marker by requiring a decimal was the
    wrong discriminator twice over.

    A levy printed as a whole number was rejected outright, and _extract_taxes
    raises on a miss, so EVERY Bolt contract in all three regions would stop
    refreshing -- Belgium zeroed the federal levy in August 2026, so that is
    not hypothetical. And the skip was unbounded, so a row whose own values
    were missing from the render captured the NEXT row's silently: the excise
    came out as the energy contribution, 0,2042 instead of 5,0329 c€/kWh.
    """
    text = fixture_text("bolt_fix.pdf", layout=True)

    # A whole-number levy parses instead of taking the snapshot down.
    i = text.find("Contribution sur l'énergie")
    assert i > 0
    zeroed = text[:i] + re.sub(r"0,204\d+", "0", text[i : i + 90]) + text[i + 90 :]
    assert bolt_mod.parse_snapshot(
        "bolt_fix", zeroed, "wallonia"
    ).taxes.energy_contribution == pytest.approx(0.0)

    # A row that really is missing its values raises rather than borrowing the
    # next row's, so the coordinator falls back to its cached snapshot.
    dropped = re.sub(
        r"(Droit d’accise spécial[^\n]*)\n\s*5,0329\n\s*5,0329\n\s*5,0329",
        r"\1",
        text,
        count=1,
    )
    assert dropped != text
    with pytest.raises(ExtractorError, match="accise"):
        bolt_mod.parse_snapshot("bolt_fix", dropped, "flanders")


def test_footnote_marker_is_not_read_as_the_flanders_tax_value() -> None:
    """The current layout prints a bare footnote digit between the label and
    the values (`... (c€/kWh) 5` then 5,0329 on the next lines). Matching the
    first number after the label captured that 5 and billed the excise at
    5 c€/kWh; only a decimal separator distinguishes a value from a marker."""
    snap = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders", "test://"
    )
    assert snap.taxes.federal_excise == pytest.approx(0.050329)


def _textless_pdf() -> bytes:
    """A one-page PDF with no text layer, the Ecofix-rasterized shape."""
    import io

    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


async def test_a_textless_card_is_not_treated_as_an_unpublished_one() -> None:
    """A card that downloaded fine and carries no text layer fails, and no
    other card is read in its place.

    Up to December 2026 a fixed card that was not up yet on the 1st was
    stood in for by last month's, and letting a textless card through that
    was a real regression: CardNotReadableError subclasses ExtractorError, so
    the `except ExtractorError` there swallowed it and served last month's
    card with no Repairs card and no staleness signal (the successful fetch
    resets the snapshot age, and live-check only asserts a non-empty
    publication label).
    """
    from unittest.mock import patch

    from custom_components.be_electricity_prices.providers import _pdf

    textless = _textless_pdf()
    served: list[str] = []

    async def _serve(session: object, url: str, **_kw: object) -> bytes:
        served.append(url)
        return textless

    with (
        patch.object(_pdf, "_fetch_validated_pdf_bytes", _serve),
        pytest.raises(CardNotReadableError),
    ):
        await bolt_mod._fetch_pdf_text(
            None,  # type: ignore[arg-type]
            bolt_mod._CONTRACTS_BY_ID["bolt_fix"],
            "flanders",
        )
    # One fetch only: it must not even try the previous month.
    assert len(served) == 1


async def test_a_listed_card_that_is_not_there_is_not_stood_in_for() -> None:
    """The listing says which card is current, so a card it links that
    answers 404 is Bolt's fault, not one put up late: last month's card no
    longer stands in for it, and the coordinator keeps the card it holds."""
    from unittest.mock import patch

    from custom_components.be_electricity_prices.providers import _pdf

    served: list[str] = []

    async def _serve(session: object, url: str, **_kw: object) -> bytes:
        served.append(url)
        raise ExtractorError(f"HTTP 404 fetching {url}")

    with (
        patch.object(_pdf, "_fetch_validated_pdf_bytes", _serve),
        pytest.raises(ExtractorError, match="HTTP 404"),
    ):
        await bolt_mod._fetch_pdf_text(
            None,  # type: ignore[arg-type]
            bolt_mod._CONTRACTS_BY_ID["bolt_fix"],
            "flanders",
        )
    assert len(served) == 1


@pytest.mark.parametrize(
    "message",
    [
        "network error fetching https://x/fix_res_el_fr_202608.pdf: TimeoutError",
        "HTTP 500 fetching https://x/fix_res_el_fr_202608.pdf",
        "HTTP 403 fetching https://x/fix_res_el_fr_202608.pdf",
    ],
)
async def test_a_transient_failure_is_not_treated_as_an_unpublished_card(
    message: str,
) -> None:
    """Same rule as the textless card, for the other thing that is not an
    unpublished card: a fetch that failed transiently.

    This month's card is probably fine and simply did not arrive, so the
    fallback to last month's card served last month's prices with no
    Repairs card and no staleness signal - the successful fallback fetch
    reset the snapshot age. Failing instead lets the coordinator keep the
    snapshot it already has, which IS this month's.

    Measured on live-check run 32223861276: a runner-wide network slowdown
    timed out three fixed contracts, each quietly fell back a month, and the
    card-period gate then reported nine stale-card failures against a
    supplier that was publishing normally.
    """
    from unittest.mock import patch

    from custom_components.be_electricity_prices.providers import _pdf

    served: list[str] = []

    async def _serve(session: object, url: str, **_kw: object) -> bytes:
        served.append(url)
        raise ExtractorError(message)

    with (
        patch.object(_pdf, "_fetch_validated_pdf_bytes", _serve),
        pytest.raises(ExtractorError),
    ):
        await bolt_mod._fetch_pdf_text(
            None,  # type: ignore[arg-type]
            bolt_mod._CONTRACTS_BY_ID["bolt_fix"],
            "flanders",
        )
    # One fetch only: it must not even try the previous month.
    assert len(served) == 1


def test_discover_still_sees_a_reshaped_or_uppercased_card_url() -> None:
    # _CARD_URL_RE is shared with the card resolver. Pinning its day group
    # to a date for the resolver's benefit would silently narrow discovery,
    # and a slug discover() cannot see is a new product the catalog diff
    # reports as silence rather than as a finding.
    listing = _linked(
        "2026/bolt_res_el_fr_vlg_20261201.pdf",
        "2026/newprod_res_el_fr_vlg_2026_12.pdf",
        "2026/fix_res_el_fr_bxl_20261201.PDF",
        "2026/otherprod_pro_el_fr_vlg_20261201.pdf",
    )

    async def _run() -> None:
        with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=listing)):
            found = await bolt_mod.discover(None)  # type: ignore[arg-type]
        assert found == {"bolt", "newprod", "fix"}

    asyncio.run(_run())


def test_discover_counts_a_dynamic_product_as_its_card() -> None:
    """Bolt sells the quarter-hour settlement of its four variable cards as
    "Dynamique" products since December 2026, on the very same files: on 18
    December 2026 every dynamic card had the ETag of the card it is named
    after, in every region and both segments. Each variable contract already
    asks which settlement it is on, so none is a new product."""

    async def _run(listing: str) -> set[str]:
        with patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=listing)):
            return await bolt_mod.discover(None)  # type: ignore[arg-type]

    assert asyncio.run(
        _run(
            _linked(
                "2026/dynamic_res_el_fr_vlg_20261201.pdf",
                "2026/dynamic_online_res_el_fr_vlg_20261201.pdf",
                "2026/plenty_dynamic_res_el_fr_wal_20261201.pdf",
                "2026/plenty_dynamic_online_res_el_fr_bru_20261201.pdf",
            )
        )
    ) == {"bolt", "online", "plenty", "plenty_online"}
    assert asyncio.run(_run(_DECEMBER_LISTING)) == {c.slug for c in bolt_mod._CONTRACTS}


def test_wallonia_impact_energy_bands_are_derived_from_the_formula() -> None:
    """The Walloon variable card prices this product two ways: standard rates
    and a "Tarif Impact (Wallonie)" block with one row per CWaPE band. The
    network leg already moved with the band; the supplier energy stayed on the
    mono / bi-hourly rate, so the two halves billed on different schedules.

    The bands are derived from each row's formula and its own index, not from
    the printed column, because the card's own arithmetic disagrees with one
    of them. At the Q2 2026 indices Eco resolves to 9,912 against a printed
    9,91 and Pic to 19,232 against 19,23 - but Medium resolves to 15,636
    against a printed 14,64. One digit, and reading the column would bake that
    typo into every Medium hour.
    """
    snap = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.impact_eco == pytest.approx((1.168 * 65.59 + 16.90) / 1000 * 1.06)
    assert energy.impact_pic == pytest.approx((1.168 * 140.87 + 16.90) / 1000 * 1.06)
    # The formula, not the printed 14,64.
    assert energy.impact_medium == pytest.approx((1.168 * 111.82 + 16.90) / 1000 * 1.06)
    assert energy.impact_medium == pytest.approx(0.15636, abs=1e-4)
    assert energy.impact_medium != pytest.approx(0.1464, abs=1e-4)


def test_impact_bands_bill_only_on_the_incitative_mode() -> None:
    """Same contract, two configurations. An entry on the standard mode keeps
    the bi-hourly rates; one on the incitative mode bills the bands."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.pricing import (
        DsoTariffMode,
        energy_eur_per_kwh,
    )

    energy = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    ).energy

    def at(hour: int, mode: DsoTariffMode) -> float:
        when = datetime(2026, 4, 15, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return energy_eur_per_kwh(
            energy, when, None, meter="bi", region="wallonia", dso_tariff_mode=mode
        )

    # Three distinct band rates under the incitative mode...
    assert at(19, "impact") > at(9, "impact") > at(13, "impact")
    # ...and the unchanged two-band split under the standard one.
    assert at(19, "bi_horaire") == at(9, "bi_horaire")


def test_a_card_without_the_impact_block_gains_no_bands() -> None:
    """The block is Walloon and residential; a card that does not print it
    must not acquire an energy shape it has no rates for."""
    energy = parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    ).energy
    assert isinstance(energy, VariableRates)
    assert energy.impact_pic is None
    assert energy.impact_medium is None
    assert energy.impact_eco is None


# ---- the federal energy contribution, abolished August 2026 ----------------------

_DASHED_CONTRIBUTION = (
    "Droit d’accise spécial (c€/kwh) (c€/kWh) 5\n 4,876\n 4,876\n 4,876\n\n"
    "Contribution sur l’énergie (c€/kWh)\n -\n -\n -\n\n"
    "Redevance de raccordement (c€/kWh) 6 7 - 0,075 -\n"
)


def test_dashed_contribution_row_reads_as_zero() -> None:
    """Belgium abolished the federal energy contribution in August 2026. Bolt
    kept the row and replaced its rates with "-", one per region, while the
    excise beside it absorbed the levy. Reading three dashes as "no values"
    raised, and every Bolt contract in all three regions stopped pricing
    (issue #78)."""
    excise, contribution, _connection = bolt_mod._extract_taxes(
        _DASHED_CONTRIBUTION, "wallonia"
    )
    assert contribution == 0.0
    assert excise == pytest.approx(0.04876)


def test_a_contribution_row_that_vanished_still_raises() -> None:
    """Narrowness guard. A dash is the card saying zero; an absent row is
    layout drift, and pricing that as zero is how a card that changed shape
    bills several c€/kWh short behind a passing extractor."""
    without = _DASHED_CONTRIBUTION.replace(
        "Contribution sur l’énergie (c€/kWh)\n -\n -\n -\n\n", ""
    )
    with pytest.raises(ExtractorError, match="Contribution sur l'énergie"):
        bolt_mod._extract_taxes(without, "wallonia")


def test_a_dashed_excise_row_still_raises() -> None:
    """The tolerance is scoped to the contribution on purpose: that is the
    levy that was actually abolished. The excise is never zero, so the same
    leniency there would turn a real layout change into a silent under-bill."""
    dashed_excise = (
        "Droit d’accise spécial (c€/kwh)\n -\n -\n -\n\n"
        "Contribution sur l’énergie (c€/kWh)\n 0,20\n 0,20\n 0,20\n\n"
        "Redevance de raccordement (c€/kWh) 6 7 - 0,075 -\n"
    )
    with pytest.raises(ExtractorError, match="Droit d'accise"):
        bolt_mod._extract_taxes(dashed_excise, "wallonia")


# The professional cards of October to December 2025, verbatim: the text layer
# breaks the Flemish contribution and the Walloon connection fee in two.
_SPLIT_DECIMALS = (
    "Droit d’accise spécial (c€/mois) (**) 1,4210\n 1,4210\n 1,4210\n"
    " Certificats verts (c€/kWh)*\n\n"
    "Contribution sur l'énergie (c€/kWh)\n 0,19 26\n 0,1926\n 0,1926\n\n"
    "Redevance de raccordement (c€/kWh) (**) - 0,0 75 - Le coût de l’énergie\n"
)


@pytest.mark.parametrize(
    ("region", "contribution", "connection"),
    [
        ("flanders", 0.001926, 0.0),
        ("wallonia", 0.001926, 0.00075),
        ("brussels", 0.001926, 0.0),
    ],
)
def test_a_decimal_the_text_layer_split_is_read_whole(
    region: str, contribution: float, connection: float
) -> None:
    """Taking the last three numbers of "0,19 26 0,1926 0,1926" made the tail
    the Flemish column, a 0,26 EUR/kWh contribution, and "- 0,0 75 -" billed
    Wallonia no connection fee and Brussels one of 0,75 EUR/kWh."""
    excise, got_contribution, got_connection = bolt_mod._extract_taxes(
        _SPLIT_DECIMALS, region
    )
    assert excise == pytest.approx(0.01421)
    assert got_contribution == pytest.approx(contribution)
    assert got_connection == pytest.approx(connection)


def test_federal_columns_printed_to_other_precisions_agree() -> None:
    """Bolt prints the Flemish column to four decimals and the others to five
    ("0,1926" beside "0,19261"): one rate, so it is read."""
    text = _SPLIT_DECIMALS.replace(
        "0,19 26\n 0,1926\n 0,1926", "0,1926\n 0,19261\n 0,19261"
    )
    assert bolt_mod._extract_taxes(text, "flanders")[1] == pytest.approx(0.001926)


@pytest.mark.parametrize(
    ("printed", "misread"),
    [
        ("0,19 26\n 0,1926\n 0,1926", "0,1926\n 0,2042\n 0,1926"),
        ("0,19 26\n 0,1926\n 0,1926", "0,1926\n 0,1926\n 0"),
        ("- 0,0 75 -", "0,075 - -"),
    ],
)
def test_a_tax_row_whose_columns_cannot_be_right_raises(
    printed: str, misread: str
) -> None:
    """A federal levy is one rate in all three regions and the connection fee
    is Walloon only, so a row read otherwise was misread and is refused rather
    than billed."""
    text = _SPLIT_DECIMALS.replace(printed, misread)
    assert text != _SPLIT_DECIMALS
    with pytest.raises(ExtractorError, match=r"not print one rate|outside Wallonia"):
        bolt_mod._extract_taxes(text, "wallonia")


def test_every_variable_card_offers_the_settlement_choice() -> None:
    """All four variable cards print the same facturation dynamique clause, so
    all four are sold on either settlement, in both segments.

    The fixed cards are not: a fixed price has no formula to settle. Pinned
    because the box is what makes the quarter-hourly reading reachable at all,
    and a card that lost the flag would silently stop offering it.
    """
    for c in bolt_mod._CONTRACTS:
        assert c.settlement is (c.folder == "var"), c.contract_id
        assert c.kind == ("variable" if c.folder == "var" else "fixed"), c.contract_id


def test_a_card_with_no_formula_table_still_prices() -> None:
    """The printed monthly rate is a complete variable card on its own.

    Only the quarter-hourly settlement needs the coefficients, so a card
    generation that stops printing the Belpex row leaves the box inert rather
    than taking the whole snapshot down. Raising instead would kill every Bolt
    variable entry on a card that still prices perfectly, and the injection
    side already handles the same absence this way (``_with_slot_formula``:
    "no formula on this card generation: the printed figure is all there is").
    The live check reports the loss so it does not go unnoticed.
    """
    text = (
        "Bolt Variable\n"
        "Avril 2026 /Residentiel\n"
        "6 % TVA\n"
        "Prix mensuel 13,25 11,53 11,53 11,53\n"
        "Prix de l'electricite verte\n Jour  Nuit\n 13,25 11,53\n Jour  Nuit\n"
        "Injection\nPrix mensuel 5,31 4,03 Compteur\n"
        "\u20ac 8,99 / mois\n"
    )
    energy = bolt_mod._extract_energy(text, "variable")
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.1325)
    assert energy.yearly_fixed_fee == pytest.approx(107.88)
    # The pair, and the string built from it, are absent rather than wrong.
    assert energy.formula_factor is None
    assert energy.formula_base is None
    assert energy.formula is None


def test_the_settlement_box_goes_inert_without_the_coefficients() -> None:
    """A ticked entry on such a card keeps billing the printed rate rather
    than silently losing its energy leg."""
    snap = parse_snapshot(
        "bolt_variable", fixture_text("bolt_variable.pdf", layout=True), "wallonia"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    stripped = replace(
        snap,
        energy=replace(energy, formula_factor=None, formula_base=None, formula=None),
    )
    assert resolve_settlement_grid(stripped, quarter_hourly=True) is stripped


def test_the_settlement_answer_moves_the_contract_kind() -> None:
    """Bolt's two settlements are not one rate on two grids: variable resolves
    the printed formula against the RLP-weighted quarter and dynamic against the
    quarter's own Belpex, which are different rate kinds.

    That is why the kind has to follow the entry rather than sit in the
    registry, and why the settlement step runs before everything that reads
    it (the meter list, the mandatory ENTSO-E key, the signing-rate boxes and
    the ranking cell).
    """
    assert effective_kind("bolt", "bolt_plenty") == "variable"
    assert effective_kind("bolt", "bolt_plenty", quarter_hourly=True) == "dynamic"
    # A fixed card offers no choice, so a stray answer cannot move it.
    assert effective_kind("bolt", "bolt_fix", quarter_hourly=True) == "fixed"


def test_each_card_keeps_its_own_coefficients_and_standing_charge() -> None:
    """The four cards are not interchangeable, which is what made the missing
    settlement a mis-price rather than a missing label: Plenty Online is
    ``Belpex * 1,145 + 16,45`` at 0,99 EUR/month against the base card's
    ``1,168 + 16,90`` at 8,99, about 106 EUR/yr apart at 3500 kWh.

    Pinned on the document each contract resolves to, since sharing one card
    across the four slugs is the way that mistake would come back.
    """
    urls = {
        cid: bolt_mod._document_url(bolt_mod._CONTRACTS_BY_ID[cid], suffix="13")
        for cid in (
            "bolt_variable",
            "bolt_plenty",
            "bolt_online",
            "bolt_plenty_online",
        )
    }
    assert len(set(urls.values())) == 4, urls
    for cid, url in urls.items():
        slug = bolt_mod._CONTRACTS_BY_ID[cid].slug
        assert url.endswith(f"/var/{slug}_res_el_fr_13.pdf"), cid


def test_residential_cards_print_no_vat_phrase_so_the_fallback_is_the_rate() -> None:
    """The settlement coefficients and the Impact bands are grossed by the
    multiplier, and no residential card prints a "N% TVA" phrase for it to
    read: "TVAC" and "HTVA" are all they say. The residential rate is named
    in the module for that reason, rather than being the helper's default
    by accident."""
    from custom_components.be_electricity_prices.providers import _bolt_cards
    from custom_components.be_electricity_prices.providers._pdf import vat_multiplier

    for name in ("bolt_fix.pdf", "bolt_variable.pdf"):
        text = fixture_text(name, layout=True)
        assert _bolt_cards._VAT_PHRASE_RE.search(text) is None, name
        assert (
            vat_multiplier(
                text, _bolt_cards._VAT_PHRASE_RE, default=_bolt_cards._RESIDENTIAL_VAT
            )
            == 1.06
        )


def test_the_october_plenty_offer_is_a_cut_per_kwh_in_flanders_only() -> None:
    """ "Si vous souscrivez a un nouveau contrat Plenty Fixe en Flandre au cours
    du mois d'octobre 2026, vous beneficiez d'une reduction de 9,0 c€/kWh (TVA
    comprise), ainsi que d'une compensation d'injection supplementaire de 1,0
    c€/kWh (hors TVA)". About 315 EUR a year at 3500 kWh that no Bolt row
    carried, granted at the yearly settlement and to that month's signings
    alone."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    text = fixture_text("bolt_plenty_fix_oct.pdf", layout=True)
    snap = parse_snapshot("bolt_plenty_fix", text, "flanders")
    assert snap.welcome_credit_eur is None
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.09)
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)
    assert snap.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY
    assert snap.welcome_credit_signing_month == date(2026, 10, 1)
    for region in ("wallonia", "brussels"):
        other = parse_snapshot("bolt_plenty_fix", text, region)
        assert other.welcome_credit_eur_per_kwh is None, region
        assert other.welcome_credit_injection_eur_per_kwh is None, region


def test_an_offer_figure_split_at_its_comma_is_read_whole() -> None:
    """The November 2026 Plenty Online card prints "reduction de 6 ,0 c€/
    kWh". The "6" never reached its unit, so the "0" after the comma was read
    alone and the offer came out as nothing. The paragraph is the card's own
    layout text, the payment terms column running through it."""
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        _extract_promotion,
    )

    text = (
        "Si vous souscrivez à un nouveau contrat Plenty Variable Online au "
        "cours\nLa signature de ce contrat ne peut se faire qu'en ligne. Le mode "
        "de du mois de Novembre 2026, vous bénéficiez d’une "
        "réduction de 6 ,0 c€/\npaiement (prélèvement "
        "automatique ou virement bancaire) ainsi que le kWh (TVA comprise), "
        "ainsi que d’une compensation d’injection\ncanal de "
        "communication (courrier ou e-mail) est choisi par le client. En "
        "supplémentaire de 1,0 c€/kWh (hors TVA) pendant toute la "
        "durée du\n"
    )
    promotion = _extract_promotion(text, "flanders")
    assert promotion is not None
    assert promotion.month == date(2026, 11, 1)
    assert promotion.per_kwh == pytest.approx(0.06)
    assert promotion.injection_per_kwh == pytest.approx(0.01)
    # The feed-in bonus is read the same way.
    split = _extract_promotion(text.replace("de 1,0", "de 1 ,0"), "flanders")
    assert split is not None
    assert split.injection_per_kwh == pytest.approx(0.01)


def test_the_september_plenty_offer_is_a_lump_and_a_feed_in_bonus() -> None:
    """The shape before October: "une reduction de €300 (TVA incluse), ainsi
    que d'une indemnite d'injection supplementaire de 1,0 c€/kWh (hors TVA),
    valable durant votre premiere annee de contrat". The column beside it
    lands between "reduction de" and "€300", which is why a figure only counts
    with its currency."""
    text = fixture_text("bolt_plenty_fix_sep.pdf", layout=True)
    snap = parse_snapshot("bolt_plenty_fix", text, "flanders")
    assert snap.welcome_credit_eur == pytest.approx(300.0)
    assert snap.welcome_credit_eur_per_kwh is None
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)
    assert snap.welcome_credit_signing_month == date(2026, 9, 1)


def test_cards_without_an_offer_grant_nothing() -> None:
    for name, cid in (
        ("bolt_fix.pdf", "bolt_fix"),
        ("bolt_variable.pdf", "bolt_variable"),
    ):
        snap = parse_snapshot(cid, fixture_text(name, layout=True), "flanders")
        assert snap.welcome_credit_eur is None, name
        assert snap.welcome_credit_eur_per_kwh is None, name
        assert snap.welcome_credit_injection_eur_per_kwh is None, name
        assert snap.welcome_credit_signing_month is None, name


def test_an_offer_is_carried_on_the_cards_own_basis() -> None:
    """A professional card prices excluding VAT, and the French professional
    Plenty Fixe card states its cut "TVA comprise", so it comes off the
    figure before apply_vat puts it back for a business that pays VAT. A
    residential card stating a figure "hors TVA" goes the other way."""
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        _extract_promotion,
        _promotion_basis,
    )

    text = fixture_text("bolt_plenty_fix_oct.pdf", layout=True)
    pro = _extract_promotion(text, "flanders", professional=True)
    assert pro is not None and pro.per_kwh == pytest.approx(0.09 / 1.21)
    # The feed-in bonus is "hors TVA" on every card and stays as printed.
    assert pro.injection_per_kwh == pytest.approx(0.01)
    # The professional Plenty Online card: "10,0 c€/kWh (hors TVA)".
    assert _promotion_basis(" (hors\nTVA), ainsi que", professional=True) == 1.0
    assert _promotion_basis(" (hors TVA), ainsi", professional=False) == pytest.approx(
        1.06
    )


def test_a_professional_offer_is_read_on_its_dutch_cards_basis() -> None:
    """The French professional Plenty Fixe card copies the residential
    sentence, "reduction de 10,0 c€/kWh (TVA comprise)", on a card priced HTVA
    throughout, and its Dutch edition says "10,0 c€/kWh (excl. btw) korting".
    Read on the French words the cut was 8,26 c€ before VAT, 1,74 c€ short.
    August is the check that the Dutch label is read rather than assumed:
    both editions say VAT included there, so the 470 EUR lump keeps its
    388,43 before VAT."""
    october = fixture_text("bolt_pro_plenty_fix_oct.pdf", layout=True)
    dutch = fixture_text("bolt_pro_plenty_fix_oct_nl.pdf", layout=True)
    read = parse_snapshot("bolt_pro_plenty_fix", october, "flanders", dutch_text=dutch)
    assert read.welcome_credit_eur_per_kwh == pytest.approx(0.10)
    assert read.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)
    alone = parse_snapshot("bolt_pro_plenty_fix", october, "flanders")
    assert alone.welcome_credit_eur_per_kwh == pytest.approx(0.10 / 1.21)
    august = fixture_text("bolt_pro_plenty_fix_aug.pdf", layout=True)
    august_nl = fixture_text("bolt_pro_plenty_fix_aug_nl.pdf", layout=True)
    for dutch_text in (august_nl, None):
        snap = parse_snapshot(
            "bolt_pro_plenty_fix", august, "flanders", dutch_text=dutch_text
        )
        assert snap.welcome_credit_eur == pytest.approx(470.0 / 1.21)
    # A residential card is never read off the Dutch one.
    residential = fixture_text("bolt_plenty_fix_oct.pdf", layout=True)
    snap = parse_snapshot("bolt_plenty_fix", residential, "flanders", dutch_text=dutch)
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.09)


def test_a_dutch_card_naming_another_figure_says_nothing() -> None:
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        _dutch_basis,
        _promotion_basis,
    )

    dutch = fixture_text("bolt_pro_plenty_fix_oct_nl.pdf", layout=True)
    assert _dutch_basis(dutch, 10.0) == "(excl. btw)"
    assert _dutch_basis(dutch, 9.0) is None
    assert _promotion_basis("(excl. btw)", professional=True) == 1.0
    assert _promotion_basis("(incl. btw)", professional=True) == pytest.approx(1 / 1.21)


def _energy_of(body: str) -> None:
    """``_extract_energy`` on a card of ``body`` after the two rows it reads
    before the block it looks for, whatever it then makes of it."""
    with contextlib.suppress(ExtractorError):
        bolt_mod._extract_energy(
            f"€ 10,99 / mois\nPrix mensuel 1,0 2,0\n{body}", "variable"
        )


def _renewables_of(text: str) -> None:
    with contextlib.suppress(ExtractorError):
        _bolt_overlays._extract_renewables(text)


# Card text a host could serve instead, about 100,000 characters each, on
# which a pattern was tried again from every place it could start: digits
# before the Dutch offer's basis and the VAT rate, a legacy label with no
# value after it on its line and a line of labels, block headings with no
# second subhead (300,000, since each costs less), and feed-in headings with
# no row. Then the quarter table's heading with no row after it (200,000),
# the energy fund's label over and over on one line (1,000,000, since each
# costs little) and a run of blank lines before the archive's row, and blank
# lines between the green certificates' figures, and a listing whose card
# name runs on with no ".pdf". The module's long timeout is for laying cards
# out; these read text.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(lambda: _bolt_cards._dutch_basis("0" * 100_000, 10.0), id="offer"),
        pytest.param(
            lambda: _bolt_cards._VAT_PHRASE_RE.search("0" * 100_000), id="vat"
        ),
        pytest.param(
            lambda: _bolt_cards._extract_legacy_energy(
                "Coût de l'énergie Simple" + "a" * 100_000, "fixed", 0.0
            ),
            id="legacy value",
        ),
        pytest.param(
            lambda: _bolt_cards._extract_legacy_energy(
                "Coût de l'énergie Simple " * 4_000, "fixed", 0.0
            ),
            id="legacy labels",
        ),
        pytest.param(
            lambda: _energy_of("Prix de l'électricité verte " * 10_700),
            id="green block",
        ),
        pytest.param(
            lambda: bolt_mod._extract_injection("Injection " * 10_000), id="injection"
        ),
        pytest.param(
            lambda: _bolt_cards.quarter_indices("Belpex Q3 2026 " * 13_400),
            id="quarter headings",
        ),
        pytest.param(
            lambda: _bolt_overlays._extract_energy_fund(
                "Cotisation Fond énergie, résidentiel " * 27_000
            ),
            id="fund labels",
        ),
        pytest.param(
            lambda: _bolt_overlays._extract_energy_fund(
                "\n" * 100_000, professional=True
            ),
            id="fund blank lines",
        ),
        pytest.param(
            lambda: _renewables_of("Certificats verts (c€/kWh)\n1\n" + "\n" * 100_000),
            id="certificates",
        ),
        pytest.param(
            lambda: bolt_mod._CARD_URL_RE.findall(
                "pricelists/2026/bolt" + "_res_el_fr_" * 9_000 + ".pdf"
            ),
            id="listing",
        ),
        pytest.param(
            lambda: bolt_mod._FILED_URL_RE.findall(
                "pricelists/fix/bolt" + "_res_el_fr_" * 9_000 + ".pdf"
            ),
            id="old listing",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[], object],
) -> None:
    started = time.perf_counter()
    read()
    assert time.perf_counter() - started < 2.0


# A connection fee row whose footnote is one long run of digits, printed above
# a real card: split between up to four footnotes in every way before the row
# failed, and the card's own row is still the one read.
@pytest.mark.timeout(60)
def test_a_crafted_connection_row_is_read_in_time_and_the_card_s_own_kept() -> None:
    real = fixture_text("bolt_fix.pdf", layout=True)
    crafted = "Redevance de raccordement (c€/kWh) " + "1" * 100_000 + " x\n"
    started = time.perf_counter()
    taxes = _bolt_overlays._extract_taxes(crafted + real, "wallonia")
    assert time.perf_counter() - started < 2.0
    assert taxes == _bolt_overlays._extract_taxes(real, "wallonia")


def test_the_professional_fetch_reads_the_dutch_edition_beside_it() -> None:
    """fetch() reads the Dutch card at the French URL with _el_nl_; one that
    is not there leaves the French reading, and a timeout is raised so the
    tick retries rather than keep the French reading for the month."""
    october = fixture_text("bolt_pro_plenty_fix_oct.pdf", layout=True)
    dutch = fixture_text("bolt_pro_plenty_fix_oct_nl.pdf", layout=True)

    def serve(missing: str | None) -> AsyncMock:
        async def _fetch(_session: object, url: str, **_kw: object) -> str:
            if "_el_nl_" in url:
                if missing is not None:
                    raise ExtractorError(missing)
                return dutch
            return october

        return AsyncMock(side_effect=_fetch)

    async def run(missing: str | None) -> float | None:
        with patch.object(bolt_mod, "fetch_pdf_text_layout", new=serve(missing)):
            snap = await bolt_mod.fetch(
                None,  # type: ignore[arg-type]
                "bolt_pro_plenty_fix",
                "flanders",
            )
        return snap.welcome_credit_eur_per_kwh

    assert asyncio.run(run(None)) == pytest.approx(0.10)
    assert asyncio.run(run("HTTP 404 fetching the card")) == pytest.approx(0.10 / 1.21)
    with pytest.raises(ExtractorError, match="network error"):
        asyncio.run(run("network error fetching the card: TimeoutError"))
    # A card that prints no offer costs no second download.
    plain = AsyncMock(return_value=fixture_text("bolt_pro_fix.pdf", layout=True))
    with patch.object(bolt_mod, "fetch_pdf_text_layout", new=plain):
        asyncio.run(bolt_mod.fetch(None, "bolt_pro_fix", "flanders"))  # type: ignore[arg-type]
    assert plain.await_count == 1


def test_plenty_online_is_billed_on_the_online_formula_its_prices_stand_for() -> None:
    """The French October 2026 Plenty Online card prints the Online card's
    monthly prices, 19,05 / 20,09 / 18,15 c/kWh, beside the professional
    formula "Belpex * 1,145 + 16,45" and the professional Impact bands. Its
    Dutch edition prints the same prices beside the Online formula, "Belpex *
    1,168 + 16,90", and the Online bands, so those are billed. The prices and
    the 0,99 EUR/month standing charge stay its own."""
    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    online = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    assert "1,145 + 16,45" in plenty
    for region in ("flanders", "wallonia"):
        energy = parse_snapshot(
            "bolt_plenty_online", plenty, region, index_text=online
        ).energy
        reference = parse_snapshot("bolt_online", online, region).energy
        assert isinstance(energy, VariableRates)
        assert isinstance(reference, VariableRates)
        assert energy.current == pytest.approx(0.1905)
        assert energy.peak == pytest.approx(0.2009)
        assert energy.formula_factor == pytest.approx(1.168 * 1.06)
        assert energy.formula_base == pytest.approx(0.0169 * 1.06)
        assert energy.impact_pic == reference.impact_pic
        assert energy.impact_medium == reference.impact_medium
        assert energy.impact_eco == reference.impact_eco
        assert energy.yearly_fixed_fee == pytest.approx(0.99 * 12)


def test_plenty_online_will_not_bill_without_its_index_card() -> None:
    """Parsed alone it would fall back to the printed price, which is the
    other formula's, so a caller that forgets the Online card is told."""
    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    with pytest.raises(ExtractorError, match="online card"):
        parse_snapshot("bolt_plenty_online", plenty, "flanders")


def test_plenty_online_will_not_bill_on_another_months_index() -> None:
    """Each card's version comes off its own listing read, and a read that
    fails falls back to a fixed version. One timeout between the two pairs
    October's card with September's Online card, whose index prices it 4,77
    c/kWh low, so a pair whose months differ is refused."""
    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    online = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    assert "Octobre 2026" in online
    september = online.replace("Octobre 2026", "Septembre 2026")
    with pytest.raises(ExtractorError, match="not the same month"):
        parse_snapshot("bolt_plenty_online", plenty, "flanders", index_text=september)


def test_a_pair_out_of_step_is_transient_and_a_blank_header_is_not() -> None:
    """A pair from two months heals on the next fetch, so it is reported as
    one. A header that no longer reads is a layout change: reported as out of
    step, it read as "could not reach the supplier" for as long as it lasted."""
    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    online = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    september = online.replace("Octobre 2026", "Septembre 2026")
    with pytest.raises(ExtractorError) as caught:
        parse_snapshot("bolt_plenty_online", plenty, "flanders", index_text=september)
    assert is_transient_fetch_error(str(caught.value))

    def blank(text: str) -> str:
        return re.sub(r"^Octobre 2026\s*/", "Octobre 2026 -", text, flags=re.M)

    for own, index, card in (
        (blank(plenty), online, "bolt_plenty_online"),
        (plenty, blank(online), "online"),
    ):
        with pytest.raises(
            ExtractorError, match=f"header on the {card} card"
        ) as caught:
            parse_snapshot("bolt_plenty_online", own, "flanders", index_text=index)
        assert not is_transient_fetch_error(str(caught.value))


def test_only_a_card_printing_the_online_prices_takes_its_formula() -> None:
    """Only Plenty Online is read with another card, and only while it prints
    that card's monthly prices: a card with a price of its own keeps the
    formula it prints, so the rule does not outlive the copy it works around."""
    from dataclasses import replace as dc_replace

    from custom_components.be_electricity_prices.providers._bolt_cards import (
        _with_index_card_formula,
    )

    assert [c.contract_id for c in bolt_mod._CONTRACTS if c.index_slug] == [
        "bolt_plenty_online"
    ]
    online = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "flanders",
    ).energy
    assert isinstance(online, VariableRates)
    own = dc_replace(online, current=0.1866, formula_factor=1.2137)
    assert _with_index_card_formula(own, online) == own
    printing = dc_replace(online, formula_factor=1.2137, impact_pic=0.1777)
    assert _with_index_card_formula(printing, online) == online


def test_a_fixed_card_bills_its_one_price_in_every_impact_band() -> None:
    """The fixed cards print a Walloon Impact block that is the variable
    card's, digit for digit, with "Fixe" where the formula goes. It is a
    template left over, not a banded fixed price, so it is not read."""
    text = fixture_text("bolt_plenty_fix_oct.pdf", layout=True)
    assert re.search(r"Eco consommation\s+[\d,]+\s+[\d,]+\s+Fixe", text)
    snap = parse_snapshot("bolt_plenty_fix", text, "wallonia")
    assert isinstance(snap.energy, FixedRates)
    assert not hasattr(snap.energy, "impact_eco")


def test_a_signing_cohort_keeps_the_card_s_impact_bands() -> None:
    """A Bolt variable entry with a contract start date and an ENTSO-E key
    re-priced its archived card through a one-formula monthly leg, which
    billed the mono formula in every CWaPE band and on both bi-hourly
    registers: Eco hours 4,3 c/kWh high and Pic hours 5,1 low on the
    September 2026 card. The bands come from one formula on separate
    per-band indices. A card printing its quarterly index table re-prices
    with each band's spread kept; one without it keeps the current card, as
    an entry without a start date does."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    snap = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor is not None
    assert energy.impact_pic is not None
    leg = _cohort_energy_from_archived(snap)
    assert isinstance(leg, SpotMonthlyRates)
    index = (energy.current - (energy.formula_base or 0.0)) / energy.formula_factor
    for band, rate in (
        ("pic", energy.impact_pic),
        ("medium", energy.impact_medium),
        ("eco", energy.impact_eco),
    ):
        resolved = getattr(leg, f"factor_{band}") * index + getattr(leg, f"base_{band}")
        assert resolved == pytest.approx(rate)
    bare = replace(snap, energy=replace(energy, quarter_indexed=False))
    assert _cohort_energy_from_archived(bare) is None


def test_a_variable_card_is_re_priced_on_its_quarter_index() -> None:
    """Bolt's variable cards print the formula at the last closed quarter's
    index ("Belpex Q3 2026" 139,36 mono, 147,78 day, 132,12 night, 102,42 /
    153,31 / 180,89 Eco / Medium / Pic) and bill "l'indice applicable pendant
    la periode pour laquelle vous etes facture". With a key the leg resolves
    on the delivery quarter's mono index, each register keeping the card's
    spread: at the index its table prints it gives back every printed rate,
    the Impact bands only on the Impact configuration. Without a key the
    printed rates stand. The edition first published for October printed
    the second quarter's table, which no printed rate was computed on, so
    the reissue is read and the index is taken off its own table."""
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import (
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    snap = parse_snapshot("bolt_online", text, "wallonia")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.quarter_indexed and energy.rlp_indexed
    assert energy.rlp_blend == "wallonia"
    assert _month_indexed_leg(snap, SimpleNamespace(data={})) is None  # type: ignore[arg-type]
    leg = _month_indexed_leg(snap, SimpleNamespace(data={"api_key": "k"}))  # type: ignore[arg-type]
    assert isinstance(leg, SpotMonthlyRates) and leg.quarter_indexed
    tz = dt_util.DEFAULT_TIME_ZONE
    wednesday = datetime(2026, 10, 14, tzinfo=tz)
    table = re.search(r"Belpex Q3 2026.*?Simple\s+([\d,]+) €/MWh", text, re.S)
    assert table is not None and table.group(1) == "139,36"
    index = 139.36 / 1000.0

    def rate(hour: int, meter: str, mode: str, region: str = "wallonia") -> float:
        return energy_eur_per_kwh(
            leg,  # type: ignore[arg-type]
            wednesday.replace(hour=hour),
            index,
            meter=meter,  # type: ignore[arg-type]
            region=region,
            dso_tariff_mode=mode,  # type: ignore[arg-type]
        )

    assert rate(15, "mono", "simple") == pytest.approx(energy.current, abs=5e-5)
    assert rate(15, "bi", "bi_horaire", "flanders") == pytest.approx(
        energy.peak, abs=5e-5
    )
    assert rate(3, "bi", "bi_horaire", "flanders") == pytest.approx(
        energy.offpeak, abs=5e-5
    )
    assert rate(15, "exclusive_night", "impact") == pytest.approx(
        energy.exclusive_night, abs=5e-5
    )
    assert rate(13, "dynamic", "impact") == pytest.approx(energy.impact_eco, abs=5e-5)
    assert rate(9, "dynamic", "impact") == pytest.approx(energy.impact_medium, abs=5e-5)
    assert rate(19, "dynamic", "impact") == pytest.approx(energy.impact_pic, abs=5e-5)
    # The bands are an option of the Walloon card: the bi-hourly configuration
    # bills the day and night registers.
    assert rate(19, "bi", "bi_horaire", "flanders") == pytest.approx(
        energy.peak, abs=5e-5
    )


async def _settle_august(
    today: date, live: str
) -> tuple[SupplierSnapshot, SupplierSnapshot, AsyncMock]:
    """August 2026's card as held, settled with ``live`` the card served on
    ``today``, and the fetch that served it."""
    from homeassistant.util import dt as dt_util

    held = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    fetched = AsyncMock(return_value=("url", fixture_text(live, layout=True)))
    now = datetime(today.year, today.month, today.day, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    with (
        patch.object(bolt_mod, "_fetch_pdf_text", fetched),
        patch.object(bolt_mod.dt_util, "now", return_value=now),
    ):
        settled = await bolt_mod.settle_month(
            None,  # type: ignore[arg-type]
            "bolt_variable",
            "wallonia",
            date(2026, 8, 1),
            held,
        )
    return held, settled, fetched


async def test_a_closed_quarter_s_month_settles_on_the_next_quarter_s_table() -> None:
    """August 2026's card prints 14,18 c/kWh at the second quarter's index
    and bills the third quarter's, which October's card prints: 139,36 mono,
    147,78 day, 132,12 night, 102,42 / 153,31 / 180,89 Eco / Medium / Pic.
    Each rate is rebuilt on August's formula at its own index, which is the
    rate October prints on the same formula, and a keyed entry's monthly leg
    resolves on the mono index the row records to the same rates."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.providers._settle import is_settled

    held, settled, fetched = await _settle_august(
        date(2026, 10, 15), "bolt_online_oct_reissue.pdf"
    )
    october = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "wallonia",
    ).energy
    energy = settled.energy
    assert isinstance(energy, VariableRates) and isinstance(october, VariableRates)
    assert fetched.await_count == 1
    assert not settled.provisional and is_settled(settled) and not is_settled(held)
    assert isinstance(held.energy, VariableRates)
    assert held.energy.current == pytest.approx(0.1418)
    assert energy.index_realised == pytest.approx(0.13936)
    rates = ("current", "peak", "offpeak", "exclusive_night")
    bands = ("impact_eco", "impact_medium", "impact_pic")
    for field in rates:
        assert getattr(energy, field) == pytest.approx(
            getattr(october, field), abs=5e-5
        )
    for field in bands:
        assert getattr(energy, field) == pytest.approx(getattr(october, field))
    assert settled.dsos == held.dsos and settled.taxes == held.taxes
    # The feed-in figure settles off the same table, on its SPP-weighted
    # single-register row: August's card stands at the second quarter's,
    # 3,40 c/kWh, October's at the third's, 6,21. A Walloon leg carries no
    # register pair, and settling gives it none.
    assert held.injection is not None and settled.injection is not None
    assert held.injection.current == pytest.approx(0.0340, abs=5e-5)
    assert settled.injection.current == pytest.approx(0.0621, abs=5e-5)
    assert settled.injection.peak is None and settled.injection.offpeak is None
    assert settled.injection.index_realised is None

    leg = _cohort_energy_from_archived(settled)
    assert isinstance(leg, SpotMonthlyRates)
    leg = replace(leg, index_realised=energy.index_realised)
    for hour, meter, mode, field in (
        (15, "mono", "simple", "current"),
        (3, "bi", "bi_horaire", "offpeak"),
        (15, "exclusive_night", "impact", "exclusive_night"),
        (13, "dynamic", "impact", "impact_eco"),
        (9, "dynamic", "impact", "impact_medium"),
        (19, "dynamic", "impact", "impact_pic"),
    ):
        when = datetime(2026, 8, 12, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        assert energy_eur_per_kwh(
            leg,
            when,
            None,
            meter=meter,  # type: ignore[arg-type]
            region="wallonia",
            dso_tariff_mode=mode,  # type: ignore[arg-type]
        ) == pytest.approx(getattr(energy, field))


async def test_a_replayed_month_keeps_the_feed_in_it_settled_at() -> None:
    """The card archive re-reads a settled month's own card after a parser
    change and puts back what it settled at, read off the stored row: the
    feed-in figures too, which settle off the same table as the energy."""
    from custom_components.be_electricity_prices.providers._settle import settled_as

    held, settled, _fetched = await _settle_august(
        date(2026, 10, 15), "bolt_online_oct_reissue.pdf"
    )
    replayed = settled_as(held, settled)
    assert replayed.injection is not None and settled.injection is not None
    assert held.injection is not None
    assert replayed.injection.current == pytest.approx(settled.injection.current)
    assert replayed.injection.current != pytest.approx(held.injection.current)
    assert replayed.injection.factor == pytest.approx(0.94)


def _settled_on_energy_alone() -> tuple[SupplierSnapshot, str]:
    """August 2026's Flemish card as the card archive held the 24 September
    2026 variable rows: the energy settled on October's third quarter table,
    the feed-in figures still the second quarter's the card prints (3,40 /
    4,95 / -0,43 c/kWh). Returned with October's text."""
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        quarter_indices,
    )
    from custom_components.be_electricity_prices.providers._settle import (
        settled_registers,
    )

    held = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "flanders",
    )
    october = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    table = quarter_indices(october.replace(" ", "\n"))
    assert table is not None and table[0] == "Q3 2026"
    assert isinstance(held.energy, VariableRates)
    energy = settled_registers(held.energy, table[1])
    assert energy is not None
    return replace(held, energy=energy), october


async def _settle_september(held: SupplierSnapshot, live: str) -> SupplierSnapshot:
    """``held`` settled as September 2026 on 15 October with ``live`` served."""
    from homeassistant.util import dt as dt_util

    now = datetime(2026, 10, 15, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    with (
        patch.object(
            bolt_mod, "_fetch_pdf_text", AsyncMock(return_value=("url", live))
        ),
        patch.object(bolt_mod.dt_util, "now", return_value=now),
    ):
        return await bolt_mod.settle_month(
            None,  # type: ignore[arg-type]
            "bolt_variable",
            "flanders",
            date(2026, 9, 1),
            held,
        )


async def test_a_month_settled_on_its_energy_alone_is_settled_again() -> None:
    """The card archive settled the September 2026 rows on their energy before
    the feed-in figures were read, and its replay then put the second
    quarter's figures back on them. Counted settled on the energy alone, the
    month was asked again by neither the month cache nor the archive, and a
    September export was credited 3,40 c/kWh where the third quarter's table
    gives 6,21. The figures settle off the same table, and only then is the
    month settled."""
    from custom_components.be_electricity_prices.providers._settle import is_settled

    held, october = _settled_on_energy_alone()
    assert held.injection is not None
    assert held.injection.current == pytest.approx(0.0340, abs=5e-5)
    assert not held.injection.spp_settled
    assert not is_settled(held)

    settled = await _settle_september(held, october)
    inj = settled.injection
    assert inj is not None and inj.spp_settled
    for field, figure in (("current", 0.0621), ("peak", 0.0795), ("offpeak", 0.0182)):
        assert getattr(inj, field) == pytest.approx(figure, abs=5e-5), field
    assert inj.index_realised is None and inj.factor == pytest.approx(0.94)
    assert settled.energy == held.energy
    assert is_settled(settled) and not settled.provisional


async def test_a_month_whose_feed_in_rows_do_not_read_stays_provisional() -> None:
    """A next card whose energy table reads and whose feed-in rows do not
    settles the energy and leaves the month provisional, so it is asked
    again rather than kept with the quarter before's figures as settled."""
    from custom_components.be_electricity_prices.providers._settle import is_settled

    held, october = _settled_on_energy_alone()
    unread = october.replace("Injection jour", "Injection du jour")
    settled = await _settle_september(held, unread)
    assert settled.provisional
    assert settled.injection == held.injection
    assert settled.energy == held.energy
    assert not is_settled(settled)


async def test_a_replay_keeps_only_feed_in_figures_that_settled() -> None:
    """The archive's replay puts back what a month settled at. Feed-in figures
    a row holds unsettled are the quarter before's, so the re-read card keeps
    its own, unmarked, and the month is asked again."""
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
        settled_as,
    )

    held, october = _settled_on_energy_alone()
    printed = replace(
        held,
        energy=parse_snapshot(
            "bolt_variable",
            fixture_text("bolt_variable_impact_w.pdf", layout=True),
            "flanders",
        ).energy,
    )
    replayed = settled_as(printed, held)
    assert isinstance(replayed.energy, VariableRates)
    assert isinstance(held.energy, VariableRates)
    assert replayed.energy.current == pytest.approx(held.energy.current)
    assert replayed.energy.index_realised == pytest.approx(held.energy.index_realised)
    assert replayed.injection == printed.injection
    assert not is_settled(replayed)
    settled = await _settle_september(held, october)
    replayed = settled_as(printed, settled)
    assert replayed.injection == settled.injection
    assert is_settled(replayed)


@pytest.mark.parametrize(
    ("today", "live", "provisional", "asked"),
    [
        # The quarter is still running: nothing to ask yet.
        (date(2026, 9, 30), "bolt_online_oct_reissue.pdf", True, False),
        # The October edition printing the second quarter's table.
        (date(2026, 10, 1), "bolt_online_oct.pdf", True, True),
        # Past the fourth quarter the live card prints its table, and the
        # card archive's row settled while October's was served holds August.
        (date(2027, 1, 4), "bolt_online_oct_reissue.pdf", False, False),
    ],
)
async def test_a_quarter_s_month_settles_only_on_the_quarter_after(
    today: date, live: str, provisional: bool, asked: bool
) -> None:
    held, settled, fetched = await _settle_august(today, live)
    assert settled == replace(held, provisional=provisional)
    assert fetched.await_count == asked


async def test_the_month_cache_bills_a_closed_quarter_on_its_settled_indices(
    hass: Any, freezer: Any
) -> None:
    """The card archive holds August 2026 as the walk caught it, at the second
    quarter's index. Asked for it in October, the month cache settles it on
    the live card's third quarter table and keeps the settled row, so a keyless
    entry no longer bills a closed quarter on the one before it."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.snapshot_months import (
        ArchivedCard,
        _snapshot_for_month,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )

    freezer.move_to("2026-10-15 10:00:00+02:00")
    caught = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    october = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "wallonia",
    )
    github = AsyncMock(
        return_value=ArchivedCard(
            snapshot=caught, read_by_ocr=False, captured_live=True
        )
    )
    fetched = AsyncMock(
        return_value=("url", fixture_text("bolt_online_oct_reissue.pdf", layout=True))
    )
    _monthly_snapshots(hass).clear()

    async def august() -> SupplierSnapshot:
        return await _snapshot_for_month(
            hass,
            MagicMock(),
            EXTRACTORS["bolt"],
            "bolt_variable",
            "wallonia",
            date(2026, 8, 1),
            october,
        )

    with (
        patch.object(snapshot_months, "_archived_card_from_github", github),
        patch.object(bolt_mod, "_fetch_pdf_text", fetched),
    ):
        first = await august()
        again = await august()
    energy = first.energy
    assert isinstance(energy, VariableRates)
    assert not first.provisional
    assert energy.index_realised == pytest.approx(0.13936)
    assert isinstance(october.energy, VariableRates)
    assert energy.current == pytest.approx(october.energy.current, abs=5e-5)
    assert again is first and fetched.await_count == 1


async def test_a_quarter_s_month_is_not_downloaded_for_while_the_live_card_is_older(
    hass: Any, freezer: Any
) -> None:
    """On 1 October 2026 the live card held is still September's, whose table
    is the second quarter's, so no month of the third can settle on it. The
    cache knew that for September alone and downloaded the live card for July
    and August on every re-ask, a day apart, setup's cohort lookup included.
    Once October's card is held, August is settled on it."""
    from unittest.mock import MagicMock

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.snapshot_months import (
        ArchivedCard,
        month_card,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
        _shared_snapshots,
        _SharedSnapshot,
    )

    freezer.move_to("2026-10-01 10:00:00+02:00")
    caught = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    september = replace(caught, publication_label="Septembre 2026")
    october = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "wallonia",
    )
    github = AsyncMock(
        return_value=ArchivedCard(
            snapshot=caught, read_by_ocr=False, captured_live=True
        )
    )
    # What the live address serves while September's card is held: a card on
    # the second quarter's table.
    fetched = AsyncMock(
        return_value=("url", fixture_text("bolt_online_oct.pdf", layout=True))
    )
    shared = _shared_snapshots(hass)
    key = ("bolt", "bolt_variable", "wallonia")

    async def august() -> SupplierSnapshot | None:
        _monthly_snapshots(hass).clear()
        return await month_card(
            hass,
            MagicMock(),
            EXTRACTORS["bolt"],
            "bolt_variable",
            "wallonia",
            date(2026, 8, 1),
        )

    with (
        patch.object(snapshot_months, "_archived_card_from_github", github),
        patch.object(bolt_mod, "_fetch_pdf_text", fetched),
    ):
        shared[key] = _SharedSnapshot(snapshot=september, fetched_at=dt_util.utcnow())
        waiting = await august()
        assert waiting is not None and waiting.provisional
        assert waiting.energy == caught.energy
        assert fetched.await_count == 0
        shared[key] = _SharedSnapshot(snapshot=october, fetched_at=dt_util.utcnow())
        fetched.return_value = (
            "url",
            fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        )
        out = await august()
    shared.clear()
    assert out is not None and not out.provisional
    assert isinstance(out.energy, VariableRates)
    assert out.energy.index_realised == pytest.approx(0.13936)
    assert fetched.await_count == 1


async def test_a_cohort_bills_a_settled_quarter_on_that_quarter_s_spreads(
    freezer: Any,
) -> None:
    """A contract signed on a card printing the second quarter's table bills
    a settled month of the third on the third quarter's index for every
    register and band, not on the third quarter's mono index plus the spreads
    its signing card printed, with an ENTSO-E key or without one. The signing
    card is August's with its base a cent higher, so every rate has to come out
    a cent above the settled one."""
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.const import (
        CONF_API_KEY,
        CONF_CONTRACT,
        CONF_SUPPLIER,
        CONF_TARIFF_CARD_DATE,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh

    held, settled, _fetched = await _settle_august(
        date(2026, 10, 15), "bolt_online_oct_reissue.pdf"
    )
    freezer.move_to("2026-10-15 10:00:00+02:00")

    printed = held.energy
    assert isinstance(printed, VariableRates) and printed.formula_base is not None
    rates = ("current", "peak", "offpeak", "exclusive_night")
    bands = ("impact_eco", "impact_medium", "impact_pic")
    signing = replace(
        held,
        energy=replace(
            printed,
            formula_base=printed.formula_base + 0.01,
            **{field: getattr(printed, field) + 0.01 for field in rates + bands},
        ),
    )

    async def _month(*args: Any, **_k: object) -> SupplierSnapshot:
        return signing if args[5] == date(2026, 7, 1) else settled

    signed = {
        CONF_SUPPLIER: "bolt",
        CONF_CONTRACT: "bolt_variable",
        CONF_TARIFF_CARD_DATE: "2026-07-01",
    }
    energy = settled.energy
    assert isinstance(energy, VariableRates)
    for data in (signed | {CONF_API_KEY: "k"}, signed):
        with (
            patch.object(cohort, "_snapshot_for_month", new=_month),
            patch.object(cohort, "month_card", new=_month),
        ):
            billed = await cohort._effective_snapshot_for_month(
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                EXTRACTORS["bolt"],
                "bolt_variable",
                "wallonia",
                date(2026, 8, 1),
                settled,
                SimpleNamespace(data=data),  # type: ignore[arg-type]
            )
        for hour, meter, mode, region, field in (
            (15, "mono", "simple", "wallonia", "current"),
            (15, "bi", "bi_horaire", "flanders", "peak"),
            (3, "bi", "bi_horaire", "flanders", "offpeak"),
            (15, "exclusive_night", "impact", "wallonia", "exclusive_night"),
            (13, "dynamic", "impact", "wallonia", "impact_eco"),
            (9, "dynamic", "impact", "wallonia", "impact_medium"),
            (19, "dynamic", "impact", "wallonia", "impact_pic"),
        ):
            when = datetime(2026, 8, 12, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
            assert energy_eur_per_kwh(
                billed.energy,
                when,
                None,
                meter=meter,  # type: ignore[arg-type]
                region=region,
                dso_tariff_mode=mode,  # type: ignore[arg-type]
            ) == pytest.approx(getattr(energy, field) + 0.01)


def test_a_card_whose_index_table_is_another_quarter_is_refused() -> None:
    """The Online card first published for October 2026 printed 19,05 c/kWh,
    the formula at the third quarter's index, beside the second quarter's
    table (100,09 EUR/MWh mono), which prices it at 14,18. Its Impact bands
    are the table's, 5 c/kWh below the rest of the card. Bolt replaced it in
    place two days later. Such a card is refused, so the one held before
    keeps billing, and Plenty Online, billed on the Online card's formula, is
    refused with it."""
    online = fixture_text("bolt_online_oct.pdf", layout=True)
    assert "Belpex Q2 2026" in online and "19,05" in online
    with pytest.raises(ExtractorError, match=r"\(Q2 2026\).* 14\.18 .* 19\.05"):
        parse_snapshot("bolt_online", online, "wallonia")
    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    with pytest.raises(ExtractorError, match="index table"):
        parse_snapshot("bolt_plenty_online", plenty, "flanders", index_text=online)


def test_a_price_off_its_table_is_refused_only_beside_another_quarter() -> None:
    """The August 2026 card names the Q2 table, the quarter before its own. A
    price that misses that table, as a change of VAT makes it do (the
    formula grossed at the assumed 6%, the price at 7%), is still read; the
    same miss beside a table that is not the quarter before the card's month
    (the October edition named Q2, R2's case the first quarter on a later
    card) is refused, however small."""
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        check_quarter_table,
    )

    text = fixture_text("bolt_variable_impact_w.pdf", layout=True)
    energy = parse_snapshot("bolt_variable", text, "wallonia").energy
    assert isinstance(energy, VariableRates)
    assert "Belpex Q2 2026" in text
    seven = replace(energy, current=energy.current * 1.07 / 1.06)
    check_quarter_table(text, seven, "Aôut 2026")
    check_quarter_table(text, seven, "Septembre 2026")
    off_quarter = replace(energy, current=energy.current * 1.0072)
    for label in ("Octobre 2026", "Avril 2026", "Janvier 2027", ""):
        with pytest.raises(ExtractorError, match="index table"):
            check_quarter_table(text, off_quarter, label)
    # A price on its own table is read whatever the month says.
    check_quarter_table(text, energy, "Octobre 2026")


def test_the_quarter_before_a_card_s_month() -> None:
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        _quarter_before,
    )

    assert _quarter_before("Octobre 2026") == "Q3 2026"
    assert _quarter_before("Avril 2026") == "Q1 2026"
    assert _quarter_before("Juin 2026") == "Q1 2026"
    assert _quarter_before("Aôut 2026") == "Q2 2026"
    assert _quarter_before("Januari 2027") == "Q4 2026"
    assert _quarter_before("") is None
    assert _quarter_before("Brumaire 2026") is None


@pytest.mark.parametrize(
    ("contract", "fixture", "quarter", "mono"),
    [
        ("bolt_variable", "bolt_variable.pdf", "Q1 2026", 0.13251),
        ("bolt_variable", "bolt_variable_impact_w.pdf", "Q2 2026", 0.14183),
        ("bolt_online", "bolt_online_oct_reissue.pdf", "Q3 2026", 0.19045),
        ("bolt_pro_variable", "bolt_pro_variable.pdf", "Q1 2026", 0.12617),
    ],
)
def test_a_card_priced_on_its_own_table_is_read(
    contract: str, fixture: str, quarter: str, mono: float
) -> None:
    """Each card's formula at its table's mono index gives back its printed
    monthly price to the rounding of the price's last digit, 0,01 c/kWh."""
    text = fixture_text(fixture, layout=True)
    assert f"Belpex {quarter}" in text
    energy = parse_snapshot(contract, text, "wallonia").energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor is not None
    table = re.search(r"Simple\s+([\d,]+)\s*€/MWh", text)
    assert table is not None
    index = float(table.group(1).replace(",", ".")) / 1000.0
    priced = energy.formula_factor * index + (energy.formula_base or 0.0)
    assert priced == pytest.approx(mono, abs=1e-5)
    assert abs(priced - energy.current) < 1e-4


@pytest.mark.parametrize(
    ("contract", "fixture"),
    [
        ("bolt_variable", "bolt_variable.pdf"),
        ("bolt_variable", "bolt_variable_impact_w.pdf"),
        ("bolt_online", "bolt_online_oct_reissue.pdf"),
        ("bolt_pro_variable", "bolt_pro_variable.pdf"),
    ],
)
def test_a_variable_card_is_quarter_indexed_and_not_month_indexed(
    contract: str, fixture: str
) -> None:
    """A version that predates the quarter flag drops it from a stored card
    and reads month_indexed alone. Had the card set that too, such a version
    re-priced it on one month's plain mean with no per-register spread and the
    Impact bands in every configuration, 1 to 5 c/kWh off the printed rates.
    So the card stores quarter_indexed only, and every reader that re-prices,
    loads the RLP profile or warns about a stale index takes that flag as it
    takes month_indexed."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import (
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.compare_table import _card_caveats
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from custom_components.be_electricity_prices.snapshot_codec import (
        _energy_to_dict,
    )
    from custom_components.be_electricity_prices.spot_stats import (
        _energy_is_rlp_indexed,
    )

    region = "wallonia" if "impact" in fixture else "flanders"
    snap = parse_snapshot(contract, fixture_text(fixture, layout=True), region)
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.quarter_indexed and not energy.month_indexed
    assert not _energy_to_dict(energy).get("month_indexed")
    assert _energy_is_rlp_indexed(energy)
    leg = _month_indexed_leg(snap, SimpleNamespace(data={"api_key": "k"}))  # type: ignore[arg-type]
    assert isinstance(leg, SpotMonthlyRates) and leg.quarter_indexed
    assert _card_caveats(snap, "Bolt") == [
        "Bolt's rate is the one printed on its card, computed on last quarter's index"
    ]
    assert _card_caveats(replace(snap, energy=leg), "Bolt") == []


def test_the_live_tick_bills_the_running_quarter_to_date() -> None:
    """The live price, the projections and the compare page's own row take
    the tick's energy mean, which for a quarter-indexed leg is the quarter's
    RLP-weighted mean to date, resolved by the walk's own resolver."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.coordinator_prices import (
        _PricesMixin,
    )
    from custom_components.be_electricity_prices.coordinator_spots import (
        _SpotsMixin,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )

    def hours(month: int, price: float) -> dict[datetime, float]:
        return {
            datetime(2026, month, day, 10, tzinfo=UTC): price for day in range(1, 29)
        }

    spots = {**hours(4, 0.08), **hours(5, 0.10), **hours(6, 0.12)}
    weights = {
        (m, d, 12): (2.0 if m == 6 else 1.0) for m in (4, 5, 6) for d in range(1, 29)
    }
    leg = SpotMonthlyRates(
        factor=1.0,
        base=0.0,
        quarter_indexed=True,
        rlp_indexed=True,
        rlp_blend="wallonia",
    )
    coord = SimpleNamespace(
        entry=SimpleNamespace(data={"api_key": "k"}),
        _billable_spots=lambda extra: spots,
        rlp_weights_for_blend=lambda blend: weights if blend == "wallonia" else None,
    )
    quarter = _SpotsMixin._quarter_index(coord, leg, 2026, 5, {})  # type: ignore[arg-type]
    assert quarter == pytest.approx((28 * 0.08 + 28 * 0.10 + 56 * 0.12) / 112)

    coord._monthly_spot_mean = lambda year, month, extra: 0.10
    coord._quarter_index = lambda energy, year, month, extra: quarter
    coord._rlp_weighted_month_mean = lambda year, month, extra: 0.11
    priced = SimpleNamespace(energy=leg, injection=None)
    plain, energy_mean = _PricesMixin._tick_month_means(coord, priced, {}, True)  # type: ignore[arg-type]
    assert (plain, energy_mean) == (0.10, pytest.approx(quarter))


def test_a_fixed_card_carries_its_table_s_feed_in_figures() -> None:
    """A fixed card prints the variable cards' SPP-weighted table for the
    quarter before its own, the single row of three indices on the cards
    before April 2026. Its leg carries the figures that table stands for per
    register, which nothing credits to the fixed card itself: the April 2026
    card's first quarter, 5,31 / 5,84 / 4,03 c/kWh at 68,58 / 74,14 / 54,96,
    and January's fourth quarter of 2025, 5,87 / 6,69 / 3,78 at 74,54 /
    83,26 / 52,27."""
    for fixture, printed in (
        ("bolt_fix.pdf", (68.58, 74.14, 54.96)),
        ("bolt_fix_jan_legacy.pdf", (74.54, 83.26, 52.27)),
    ):
        snap = parse_snapshot(
            "bolt_fix", fixture_text(fixture, layout=True), "flanders"
        )
        inj = snap.injection
        assert inj is not None and inj.slot_indexed and not inj.bi_hourly, fixture
        assert not inj.spp_redistributed, fixture
        for field, index in zip(("current", "peak", "offpeak"), printed, strict=True):
            assert getattr(inj, field) == pytest.approx(
                0.94 * index / 1000.0 - 0.01133
            ), (fixture, field)
        assert resolve_settlement_grid(snap, quarter_hourly=False) is snap


@pytest.mark.parametrize(
    ("contract", "month", "today", "reference"),
    [
        (
            "bolt_online",
            date(2026, 2, 1),
            date(2026, 10, 23),
            ("bolt_fix", date(2026, 6, 1)),
        ),
        (
            "bolt_variable",
            date(2026, 5, 1),
            date(2026, 10, 23),
            ("bolt_fix", date(2026, 9, 1)),
        ),
        (
            "bolt_pro_plenty",
            date(2026, 5, 1),
            date(2026, 10, 23),
            ("bolt_pro_fix", date(2026, 9, 1)),
        ),
        # The quarter after has no closed month: the current card's table is it.
        ("bolt_variable", date(2026, 8, 1), date(2026, 10, 23), None),
        (
            "bolt_variable",
            date(2026, 8, 1),
            date(2026, 11, 2),
            ("bolt_fix", date(2026, 10, 1)),
        ),
        (
            "bolt_variable",
            date(2025, 11, 1),
            date(2026, 10, 23),
            ("bolt_fix", date(2026, 3, 1)),
        ),
        ("bolt_fix", date(2026, 5, 1), date(2026, 10, 23), None),
    ],
)
def test_a_variable_month_no_archive_holds_names_the_card_it_settles_on(
    contract: str, month: date, today: date, reference: tuple[str, date] | None
) -> None:
    assert bolt_mod.stand_in_reference(contract, month, today) == reference


async def _stand_in(
    hass: Any,
    month: date,
    rows: dict[str, str],
    meter: str = "bi",
    region: str = "flanders",
    dso: str = "fluvius_antwerpen",
    mode: str = "bi_horaire",
    keyed: bool = True,
) -> SupplierSnapshot:
    """``month`` as a Bolt Online entry on the variable settlement is billed
    on 23 October 2026, the October card standing in for it, with the card
    archive serving the fixed cards ``rows`` names by month. ``keyed`` gives
    the entry an ENTSO-E key."""
    from unittest.mock import MagicMock

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.snapshot_months import (
        ArchivedCard,
        _snapshot_for_month,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_entry

    async def github(
        _session: Any, _supplier: str, contract: str, region: str, year_month: date
    ) -> ArchivedCard | None:
        fixture = rows.get(f"{contract} {year_month:%Y-%m}")
        if fixture is None:
            return None
        card = parse_snapshot("bolt_fix", fixture_text(fixture, layout=True), region)
        return ArchivedCard(snapshot=card, read_by_ocr=False)

    raw = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        region,
    )
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region=region,
        dso=dso,
        meter=meter,
        solar_regime="injection",
        dso_tariff_mode=mode,
        api_key="k" if keyed else None,
    )
    now = datetime(2026, 10, 23, 10, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    with (
        patch.object(snapshot_months, "_archived_card_from_github", github),
        patch.object(snapshot_months.dt_util, "now", return_value=now),
        patch.object(bolt_mod.dt_util, "now", return_value=now),
        patch.object(
            bolt_mod,
            "fetch_pdf_text_layout",
            AsyncMock(side_effect=ExtractorError("network error fetching x: timeout")),
        ),
    ):
        return await _snapshot_for_month(
            hass,
            MagicMock(),
            EXTRACTORS["bolt"],
            "bolt_online",
            region,
            month,
            _resolve_snapshot(entry, raw),
            entry,
            current_raw=raw,
        )


async def test_a_month_no_archive_holds_is_credited_its_own_quarter_s_feed_in(
    hass: Any,
) -> None:
    """Bolt's variable cards are archived from September 2026, so the months
    before stand in on the current card, whose feed-in figures are the third
    quarter's: 6,21 / 7,95 / 1,82 c/kWh credited from January, where the
    first quarter's table gives 5,31 / 5,84 / 4,03 and the second's 3,40 /
    4,95 / -0,43. Each month is credited its own quarter's, off the fixed
    card of the quarter after."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )

    rows = {
        "bolt_fix 2026-06": "bolt_fix.pdf",
        "bolt_fix 2026-09": "bolt_plenty_fix_sep.pdf",
    }
    for month, indices in (
        (date(2026, 2, 1), (68.58, 74.14, 54.96)),
        (date(2026, 5, 1), (48.20, 64.73, 7.52)),
        (date(2026, 8, 1), (78.09, 96.66, 31.37)),
    ):
        _monthly_snapshots(hass).clear()
        snap = await _stand_in(hass, month, rows)
        inj = snap.injection
        assert inj is not None and not inj.slot_indexed and inj.bi_hourly, month
        for field, index in zip(("current", "peak", "offpeak"), indices, strict=True):
            assert getattr(inj, field) == pytest.approx(
                0.94 * index / 1000.0 - 0.01133
            ), (month, field)
        noon = datetime(
            month.year, month.month, 11, 13, tzinfo=dt_util.DEFAULT_TIME_ZONE
        )
        assert _historical_injection_rate(
            inj, 0.05, energy=snap.energy, when=noon, meter="bi", region="flanders"
        ) == pytest.approx(inj.peak)


def test_a_fixed_card_printing_no_index_table_settles_no_stand_in() -> None:
    """The fixed cards before April 2025 print no SPP index table, only the
    RLP-weighted Belpex of the latest month, 9,02 c/kWh on the March 2025
    card. Read back as the quarter's index it credited the months of 2024 a
    figure no quarter settled at, so such a card is no reference: the month
    is credited as one whose reference cannot be had."""
    from custom_components.be_electricity_prices.providers._settle import (
        settled_stand_in,
    )

    variable = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "flanders",
    ).injection
    fixed = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders"
    ).injection
    assert variable is not None and fixed is not None
    assert settled_stand_in(variable, fixed) is not None
    tableless = replace(fixed, current=0.0902, peak=None, offpeak=None)
    assert settled_stand_in(variable, tableless) is None


async def test_a_month_whose_quarter_cannot_be_read_is_credited_per_slot(
    hass: Any,
) -> None:
    """Where the fixed card of the quarter after cannot be had, an entry with
    a day-ahead source is not credited the current card's figures, another
    quarter's: it is credited per quarter-hour on the card's formula, nothing
    for an hour without a spot, and the backfill waits for the card as for
    the month's own."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )
    from tests import make_entry

    _monthly_snapshots(hass).clear()
    snap = await _stand_in(hass, date(2026, 2, 1), {})
    inj = snap.injection
    assert inj is not None and inj.slot_indexed and not inj.spp_redistributed
    noon = datetime(2026, 2, 11, 13, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    assert _historical_injection_rate(
        inj, 0.05, energy=snap.energy, when=noon, meter="bi", region="flanders"
    ) == pytest.approx(0.94 * 0.05 - 0.01133)
    assert (
        _historical_injection_rate(
            inj, None, energy=snap.energy, when=noon, meter="bi", region="flanders"
        )
        is None
    )
    now = datetime(2026, 10, 23, 10, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    solar = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        solar_regime="injection",
    )
    with patch.object(snapshot_months.dt_util, "now", return_value=now):
        assert snapshot_months.month_card_failed(
            hass, "bolt", "bolt_online", "flanders", date(2026, 2, 1), solar
        )
        assert not snapshot_months.month_card_failed(
            hass, "bolt", "bolt_online", "flanders", date(2026, 8, 1), solar
        )
        # Nor does an entry whose stand-in never reads the fixed card: one
        # exporting nothing, and one credited per quarter-hour.
        others = (
            make_entry(
                supplier="bolt",
                contract="bolt_online",
                region="flanders",
                solar_regime="none",
            ),
            make_entry(
                supplier="bolt",
                contract="bolt_online",
                region="flanders",
                solar_regime="injection",
                quarter_hourly=True,
            ),
        )
        for other in others:
            assert not snapshot_months.month_card_failed(
                hass, "bolt", "bolt_online", "flanders", date(2026, 2, 1), other
            )


_OCTOBER_BANDS = {"impact_eco": 0.0441, "impact_medium": 0.0917, "impact_pic": 0.1093}


def test_a_walloon_card_carries_its_impact_feed_in_bands() -> None:
    """The variable card's Tarif Impact block prints the feed-in per CWaPE
    band, "Eco injection 4,41 58,97 Belpex * 0,94 - 11,33", Medium 9,17,
    Pic 10,93 c/kWh in October 2026, each the formula at its band's
    SPP-weighted index. A Walloon leg carries them; a Flemish one, whose
    meters know no such band, does not."""
    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    inj = parse_snapshot("bolt_online", text, "wallonia").injection
    assert inj is not None
    for field, figure in _OCTOBER_BANDS.items():
        assert getattr(inj, field) == pytest.approx(figure, abs=5e-5), field
    flemish = parse_snapshot("bolt_online", text, "flanders").injection
    assert flemish is not None
    assert (flemish.impact_eco, flemish.impact_medium, flemish.impact_pic) == (
        None,
        None,
        None,
    )


def test_an_impact_entry_is_credited_the_feed_in_band_the_hour_falls_in() -> None:
    """Credited the single 6,21 c/kWh in every band, a Walloon entry on the
    Impact tariff was paid 1,80 c/kWh too much in the ECO band that holds most
    of its export and too little in the others. It is credited the band's
    figure, a night circuit and an entry off the tariff the single one."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
        _injection_price_for_slot,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_entry

    snap = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "wallonia",
    )
    assert snap.injection is not None
    single = snap.injection.current
    hours = ((13, "impact_eco"), (9, "impact_medium"), (19, "impact_pic"))

    def credited(
        mode: str, meter: str, hour: int, quarter: bool = False, year: int = 2026
    ) -> Any:
        entry = make_entry(
            supplier="bolt",
            contract="bolt_online",
            meter=meter,
            dso_tariff_mode=mode,
            quarter_hourly=quarter,
        )
        leg = _resolve_snapshot(entry, snap)
        assert leg.injection is not None
        when = datetime(year, 10, 14, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        historical = _historical_injection_rate(
            leg.injection,
            0.05,
            energy=leg.energy,
            when=when,
            meter=meter,  # type: ignore[arg-type]
            region="wallonia",
        )
        live = _injection_price_for_slot(
            leg.injection,
            leg.energy,
            0.05,
            when,
            meter=meter,  # type: ignore[arg-type]
            region="wallonia",
        )
        assert historical == pytest.approx(live)
        return historical

    for meter in ("mono", "bi", "dynamic"):
        for hour, field in hours:
            assert credited("impact", meter, hour) == pytest.approx(
                _OCTOBER_BANDS[field], abs=5e-5
            ), (meter, hour)
            assert credited("bi_horaire", meter, hour) == pytest.approx(single)
            # Before 2026 the Impact tariff did not exist: a backfilled 2025
            # hour is credited as on the bi-hourly configuration.
            assert credited("impact", meter, hour, year=2025) == pytest.approx(single)
    for hour, _field in hours:
        assert credited("impact", "exclusive_night", hour) == pytest.approx(single)
        # The quarter-hourly settlement credits the slot's spot in any band.
        assert credited("impact", "dynamic", hour, quarter=True) == pytest.approx(
            0.94 * 0.05 - 0.01133
        )


async def test_an_impact_month_settles_its_feed_in_bands_on_the_quarter_after() -> None:
    """August 2026's card prints the second quarter's bands, 1,35 / 6,22 /
    8,77 c/kWh; the month settles on the third quarter's October prints."""
    held, settled, _fetched = await _settle_august(
        date(2026, 10, 15), "bolt_online_oct_reissue.pdf"
    )
    assert held.injection is not None and settled.injection is not None
    for field, figure in (
        ("impact_eco", 0.0135),
        ("impact_medium", 0.0622),
        ("impact_pic", 0.0877),
    ):
        assert getattr(held.injection, field) == pytest.approx(figure, abs=5e-5)
    for field, figure in _OCTOBER_BANDS.items():
        assert getattr(settled.injection, field) == pytest.approx(figure, abs=5e-5)
    assert settled.injection.spp_settled and not settled.provisional


def test_a_professional_card_s_feed_in_bands_carry_its_vat() -> None:
    """A professional card's feed-in is taxed and grossed by apply_vat, the
    figures per band with the rest."""
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
    )
    from custom_components.be_electricity_prices.providers._resolve import apply_vat
    from custom_components.be_electricity_prices.providers.base import TaxOverlay
    from tests import make_snapshot

    snap = make_snapshot(
        taxes=TaxOverlay(
            federal_excise=0.01421, energy_contribution=0.0019261, vat_rate=0.21
        ),
        injection=InjectionRates(
            current=0.0621,
            impact_eco=0.0441,
            impact_medium=0.0917,
            impact_pic=0.1093,
            vat_applies=True,
        ),
    )
    inj = apply_vat(snap, include_vat=True).injection
    assert inj is not None
    for field, figure in _OCTOBER_BANDS.items():
        assert getattr(inj, field) == pytest.approx(figure * 1.21)


def test_the_comparison_credits_an_impact_entry_per_band() -> None:
    """The annual estimate averages the band figures by the household's own
    export shape over the CWaPE bands, as it averages a register pair."""
    from custom_components.be_electricity_prices.compare_weighting import (
        _compare_injection_credit,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from tests import make_entry

    snap = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "wallonia",
    )
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        meter="dynamic",
        dso_tariff_mode="impact",
        solar_regime="injection",
    )
    leg = _resolve_snapshot(entry, snap)
    assert leg.injection is not None
    # All of the export at midday: the ECO band's figure alone.
    noon = {13: 1.0}
    assert _compare_injection_credit(leg, entry, {}, None, None, noon) == pytest.approx(
        leg.injection.impact_eco
    )
    # Half at midday, half in the evening peak.
    split = {13: 1.0, 19: 1.0}
    assert _compare_injection_credit(leg, entry, {}, None, None, split) == (
        pytest.approx(
            (leg.injection.impact_eco + leg.injection.impact_pic) / 2  # type: ignore[operator]
        )
    )


async def test_an_impact_month_no_archive_holds_takes_its_own_quarter_s_bands(
    hass: Any,
) -> None:
    """A Walloon Impact entry's month standing in on the current card takes
    its quarter's figures off the fixed card of the quarter after. The fixed
    cards of the first half of 2026 print no band, so such a month is
    credited its quarter's single figure in every band rather than the third
    quarter's bands; one of the third quarter keeps the current card's."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )

    rows = {"bolt_fix 2026-06": "bolt_fix.pdf"}
    for month, hour, figure in (
        (date(2026, 2, 1), 13, 0.94 * 0.06858 - 0.01133),
        (date(2026, 2, 1), 19, 0.94 * 0.06858 - 0.01133),
        (date(2026, 8, 1), 13, _OCTOBER_BANDS["impact_eco"]),
        (date(2026, 8, 1), 19, _OCTOBER_BANDS["impact_pic"]),
    ):
        _monthly_snapshots(hass).clear()
        snap = await _stand_in(
            hass,
            month,
            rows,
            meter="dynamic",
            region="wallonia",
            dso="ores",
            mode="impact",
        )
        assert snap.injection is not None
        when = datetime(
            month.year, month.month, 11, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE
        )
        assert _historical_injection_rate(
            snap.injection,
            0.05,
            energy=snap.energy,
            when=when,
            meter="dynamic",
            region="wallonia",
        ) == pytest.approx(figure, abs=5e-5), (month, hour)


async def _settle_walloon(held: SupplierSnapshot, live: str) -> SupplierSnapshot:
    """``held`` settled as August 2026 in Wallonia on 15 October with the
    card text ``live`` served."""
    from homeassistant.util import dt as dt_util

    now = datetime(2026, 10, 15, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    with (
        patch.object(
            bolt_mod, "_fetch_pdf_text", AsyncMock(return_value=("url", live))
        ),
        patch.object(bolt_mod.dt_util, "now", return_value=now),
    ):
        return await bolt_mod.settle_month(
            None,  # type: ignore[arg-type]
            "bolt_variable",
            "wallonia",
            date(2026, 8, 1),
            held,
        )


def _walloon_august() -> tuple[SupplierSnapshot, str]:
    """August 2026's Walloon card, at the second quarter's bands, and
    October's text, which prints the third quarter's."""
    held = parse_snapshot(
        "bolt_variable",
        fixture_text("bolt_variable_impact_w.pdf", layout=True),
        "wallonia",
    )
    return held, fixture_text("bolt_online_oct_reissue.pdf", layout=True)


async def test_a_walloon_month_whose_band_rows_do_not_read_settles_its_single_figure() -> (
    None
):
    """A next card whose Impact feed-in rows do not read kept the whole
    feed-in leg on the quarter before, the single figure included, and the
    month provisional until the card moved on, then for good. The single
    figure settles on the rows that read, and the bands give way to it."""
    from custom_components.be_electricity_prices.providers._settle import is_settled

    held, october = _walloon_august()
    settled = await _settle_walloon(
        held, october.replace("Eco injection", "Eco réinjection")
    )
    inj = settled.injection
    assert inj is not None and inj.spp_settled
    assert inj.current == pytest.approx(0.0621, abs=5e-5)
    assert (inj.impact_eco, inj.impact_medium, inj.impact_pic) == (None, None, None)
    assert is_settled(settled) and not settled.provisional


async def test_a_walloon_month_older_than_its_bands_settles_them() -> None:
    """The card archive's Walloon rows before schema 84 carry no band
    figures. Settled on a next card that prints them, the month takes the
    quarter's bands, which a replay of its own card then keeps."""
    from custom_components.be_electricity_prices.providers._settle import settled_as

    held, october = _walloon_august()
    assert held.injection is not None
    older = replace(
        held,
        injection=replace(
            held.injection, impact_eco=None, impact_medium=None, impact_pic=None
        ),
    )
    settled = await _settle_walloon(older, october)
    assert settled.injection is not None
    for field, figure in _OCTOBER_BANDS.items():
        assert getattr(settled.injection, field) == pytest.approx(figure, abs=5e-5)
    replayed = settled_as(held, settled)
    assert replayed.injection is not None
    for field, figure in _OCTOBER_BANDS.items():
        assert getattr(replayed.injection, field) == pytest.approx(figure, abs=5e-5)


async def test_a_replay_drops_bands_its_settled_row_does_not_hold() -> None:
    """A replay re-reads a card that prints the quarter before's bands over a
    row settled without them: the bands go with the registers' settlement
    rather than holding the month on the quarter before."""
    from custom_components.be_electricity_prices.providers._settle import (
        is_settled,
        settled_as,
    )

    held, october = _walloon_august()
    settled = await _settle_walloon(
        held, october.replace("Eco injection", "Eco réinjection")
    )
    replayed = settled_as(held, settled)
    inj = replayed.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0621, abs=5e-5)
    assert (inj.impact_eco, inj.impact_medium, inj.impact_pic) == (None, None, None)
    assert is_settled(replayed)


async def test_a_month_whose_quarter_cannot_be_read_keeps_the_printed_figures_without_a_source(
    hass: Any,
) -> None:
    """An entry with no key and no keyless setting bills the figures its
    card prints wherever one does. Credited per quarter-hour on the formula,
    with no spot to price it on, its stand-in months went uncredited while the
    fixed card of the quarter after could not be read: 57,59 EUR on a
    household's year to date in October 2026. It keeps the current card's
    figures, as 0.42.1 credited them."""
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_snapshots,
    )

    _monthly_snapshots(hass).clear()
    snap = await _stand_in(hass, date(2026, 2, 1), {}, keyed=False)
    inj = snap.injection
    assert inj is not None and not inj.slot_indexed and inj.bi_hourly
    noon = datetime(2026, 2, 11, 13, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    for spot in (None, 0.05):
        assert _historical_injection_rate(
            inj, spot, energy=snap.energy, when=noon, meter="bi", region="flanders"
        ) == pytest.approx(0.94 * 0.09666 - 0.01133)


async def test_the_reference_cards_a_stand_in_reads_survive_a_restart(
    hass: Any, freezer: Any
) -> None:
    """The fixed cards Bolt's stand-in months settle their feed-in on are
    another contract's rows, which the entry's blob did not keep: every
    restart read them again, two 5 MB cards in 2026 with the card archive box
    off. The entry keeps the ones its stand-in months read."""
    from custom_components.be_electricity_prices.coordinator import (
        BePricesCoordinator,
    )
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_fetched_at,
        _monthly_snapshots,
    )
    from tests import make_entry

    freezer.move_to("2026-10-23 10:00:00+02:00")
    entry = make_entry(
        supplier="bolt",
        contract="bolt_online",
        region="flanders",
        dso="fluvius_antwerpen",
        meter="bi",
        solar_regime="injection",
    )
    entry.add_to_hass(hass)
    coord = BePricesCoordinator(hass, entry)
    entry.runtime_data = coord
    raw = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "flanders",
    )
    coord._snapshot = _resolve_snapshot(entry, raw)
    key = ("bolt", "bolt_fix", "flanders", "2026-06")
    _monthly_snapshots(hass).clear()
    _monthly_fetched_at(hass).clear()
    _monthly_snapshots(hass)[key] = parse_snapshot(
        "bolt_fix", fixture_text("bolt_fix.pdf", layout=True), "flanders"
    )
    # Read by no stand-in month of the year: the second quarter's reference
    # is September's card, not August's.
    _monthly_snapshots(hass)[("bolt", "bolt_fix", "flanders", "2026-08")] = (
        _monthly_snapshots(hass)[key]
    )

    saved: dict[str, Any] = {}

    async def _fake_save(payload: dict[str, Any]) -> None:
        saved.update(payload)

    with patch.object(coord._store, "async_save", new=_fake_save):
        await coord._save_persistent()
    assert set(saved["reference_cards"]) == {"bolt_fix"}
    assert set(saved["reference_cards"]["bolt_fix"]) == {"2026-06"}

    _monthly_snapshots(hass).clear()
    fresh = BePricesCoordinator(hass, entry)
    with patch.object(fresh._store, "async_load", AsyncMock(return_value=saved)):
        await fresh.async_load_persistent()
    restored = _monthly_snapshots(hass)[key]
    assert restored is not None and restored.injection is not None
    assert restored.injection.peak == pytest.approx(0.94 * 0.07414 - 0.01133)


async def test_the_backfill_waits_for_a_stand_in_s_reference_where_it_reads_it(
    hass: Any, freezer: Any
) -> None:
    """A backfill leaves out a month whose card could not be read just now, and
    a Bolt stand-in month whose fixed card of the quarter after could not be
    read with it, for an entry its stand-in reads that card for. One exporting
    nothing was held back too while another entry's read had failed."""
    from unittest.mock import MagicMock

    from custom_components.be_electricity_prices import backfill_window, snapshot_months
    from custom_components.be_electricity_prices.snapshot_resolve import (
        _resolve_snapshot,
    )
    from custom_components.be_electricity_prices.snapshot_store import (
        _monthly_failed_fetches,
        _monthly_snapshots,
    )
    from tests import make_entry

    freezer.move_to("2026-10-23 10:00:00+02:00")
    raw = parse_snapshot(
        "bolt_online",
        fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        "flanders",
    )
    _monthly_snapshots(hass).clear()
    _monthly_failed_fetches(hass).clear()
    spans: dict[str, list[tuple[date, date, bool]]] = {}
    for regime in ("injection", "none"):
        entry = make_entry(
            supplier="bolt",
            contract="bolt_online",
            region="flanders",
            dso="fluvius_antwerpen",
            meter="bi",
            solar_regime=regime,
            api_key="k",
        )
        with (
            patch.object(
                snapshot_months,
                "_archived_card_from_github",
                AsyncMock(return_value=None),
            ),
            patch.object(
                bolt_mod,
                "fetch_pdf_text_layout",
                AsyncMock(
                    side_effect=ExtractorError("network error fetching x: timeout")
                ),
            ),
        ):
            found = await backfill_window._months_not_read(
                hass,
                MagicMock(),
                entry,
                _resolve_snapshot(entry, raw),
                date(2026, 2, 1),
                date(2026, 2, 28),
            )
        spans[regime] = [(first, last, failed) for first, last, _why, failed in found]
    assert spans["injection"] == [(date(2026, 2, 1), date(2026, 2, 28), True)]
    assert spans["none"] == []


def _restated(text: str, statement: str, restated: str, *, nth: int = 0) -> str:
    """``text`` with the ``nth`` statement of ``statement`` it prints, counted
    from 0, printed as ``restated`` instead. The card must print it there."""
    at = -1
    for _ in range(nth + 1):
        at = text.index(statement, at + 1)
    return text[:at] + restated + text[at + len(statement) :]


def test_a_consumption_formula_under_another_unit_is_not_read() -> None:
    """Bolt states the unit of its formulas once, in the heading of the formula
    column, "Formule tarifaire (€/MWh, HTVA)", and prints each row's index
    between the two ("139,36 €/MWh"). A formula restated in c€/kWh, as OCTA+
    restated its own in November 2026, keeps its factor and prints a base a
    tenth the size, which check_quarter_table and the live check's bounds let
    through. Such a card reads as one printing no formula: the printed rates
    bill and the quarter-hourly settlement goes inert. The feed-in formula
    prints under the same heading and goes with it, while the Impact bands,
    priced on the block's own formula column, are still read."""
    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    card = parse_snapshot("bolt_online", text, "wallonia")
    assert isinstance(card.energy, VariableRates)
    assert card.energy.formula_factor == pytest.approx(1.168 * 1.06)
    assert card.energy.formula_base == pytest.approx(16.90 / 1000.0 * 1.06)
    assert card.energy.quarter_indexed is True
    heading = "Formule tarifaire (€/MWh, HTVA)"
    restated = parse_snapshot(
        "bolt_online",
        _restated(text, heading, heading.replace("€/MWh", "c€/kWh")),
        "wallonia",
    )
    energy = restated.energy
    assert isinstance(energy, VariableRates)
    assert (energy.formula, energy.formula_factor, energy.formula_base) == (
        None,
        None,
        None,
    )
    assert energy.quarter_indexed is False
    for field in ("current", "peak", "offpeak", "exclusive_night"):
        assert getattr(energy, field) == getattr(card.energy, field), field
    for field in ("impact_eco", "impact_medium", "impact_pic"):
        assert getattr(energy, field) == getattr(card.energy, field), field
        assert getattr(energy, field) is not None, field
    assert card.energy.current == pytest.approx(0.1905)
    assert restated.injection is not None and card.injection is not None
    assert restated.injection.factor is None
    assert restated.injection.current == pytest.approx(0.0621)


@pytest.mark.parametrize(
    ("fixture", "heading", "printed"),
    [
        pytest.param("bolt_fix.pdf", "(€/MWh, HTVA)", 0.0531, id="april 2026"),
        pytest.param(
            "bolt_fix_jan_legacy.pdf", "(€/MWh - HTVA)", 0.0587, id="january 2026"
        ),
    ],
)
def test_a_feed_in_formula_under_another_unit_is_not_read(
    fixture: str, heading: str, printed: float
) -> None:
    """The feed-in formula sits under the same heading, spelt "(€/MWh, HTVA)"
    since April 2026 and "(€/MWh - HTVA)" before. Under another unit it is not
    read and the leg credits the figure the card prints. The figures its index
    table stands for are worked out from the formula, and from one restated in
    c€/kWh, its base a tenth, they came out 1,02 c/kWh high."""
    text = fixture_text(fixture, layout=True)
    card = parse_snapshot("bolt_fix", text, "flanders").injection
    assert card is not None
    assert card.factor == pytest.approx(0.94)
    assert card.base == pytest.approx(-11.33 / 1000.0)
    assert card.slot_indexed is True
    restated = parse_snapshot(
        "bolt_fix",
        _restated(text, heading, heading.replace("€/MWh", "c€/kWh")),
        "flanders",
    ).injection
    assert restated is not None
    assert (restated.factor, restated.base, restated.formula) == (None, None, None)
    assert restated.slot_indexed is False
    assert restated.current == pytest.approx(printed)
    assert card.current != pytest.approx(printed)


def test_impact_formulas_under_another_unit_give_no_energy_bands() -> None:
    """The Tarif Impact block heads its formula column "(€/MWh, HTVA)" as well,
    beside its index column's "(€/MWh)" and its price column's "(c€/kWh)".
    With that formula heading restated in another unit the energy bands are
    not read, as on a card printing no block. Nothing else is priced on that
    column: the feed-in bands are the leg's formula, under the table's heading,
    at the block's indices, so they and the indices a quarter's months settle
    at are still read, and so is the formula in the table above."""
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        quarter_indices,
        quarter_injection_indices,
    )

    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    card = parse_snapshot("bolt_online", text, "wallonia")
    assert isinstance(card.energy, VariableRates)
    for band, index in (("eco", 102.42), ("medium", 153.31), ("pic", 180.89)):
        assert getattr(card.energy, f"impact_{band}") == pytest.approx(
            (1.168 * index + 16.90) / 1000.0 * 1.06
        ), band
    # The table's heading first, then the block's.
    assert text.count("(€/MWh, HTVA)") == 2
    restated_text = _restated(text, "(€/MWh, HTVA)", "(c€/kWh, HTVA)", nth=1)
    restated = parse_snapshot("bolt_online", restated_text, "wallonia")
    energy = restated.energy
    assert isinstance(energy, VariableRates)
    assert (energy.impact_eco, energy.impact_medium, energy.impact_pic) == (
        None,
        None,
        None,
    )
    assert energy.formula_factor == card.energy.formula_factor
    assert restated.injection == card.injection
    assert restated.injection is not None
    assert restated.injection.impact_eco == pytest.approx(0.0441, abs=5e-5)
    lines = restated_text.replace("\u2028", "\n")
    assert quarter_indices(lines) == quarter_indices(text.replace("\u2028", "\n"))
    for table in (quarter_indices(lines), quarter_injection_indices(lines)):
        assert table is not None
        assert {"impact_eco", "impact_medium", "impact_pic"} <= set(table[1])


def test_impact_indices_under_another_unit_are_not_read() -> None:
    """Each Impact row prints its band's own quarter index under the column
    heading "(€/MWh)", and the band is worked out at it. Read on that scale
    after a restatement in c€/kWh, the band would be priced at a tenth of its
    index, so no band is read off the block: not the energy bands, not the
    feed-in figures per band, and not the indices a quarter's months settle
    at, while the meter rows of the table above still are."""
    from custom_components.be_electricity_prices.providers._bolt_cards import (
        quarter_indices,
        quarter_injection_indices,
    )

    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    # The tax block's "Partage d'énergie Fluvius (€/MWh)" first, then the
    # block's index column.
    assert text.count("(€/MWh)") == 2
    restated = _restated(text, "(€/MWh)", "(c€/kWh)", nth=1)
    bands = ("impact_eco", "impact_medium", "impact_pic")
    for card, read in ((text, True), (restated, False)):
        snap = parse_snapshot("bolt_online", card, "wallonia")
        assert isinstance(snap.energy, VariableRates)
        assert snap.injection is not None
        lines = card.replace("\u2028", "\n")
        energy_table = quarter_indices(lines)
        feed_in_table = quarter_injection_indices(lines)
        assert energy_table is not None and feed_in_table is not None
        for field in bands:
            assert (getattr(snap.energy, field) is not None) is read, field
            assert (getattr(snap.injection, field) is not None) is read, field
            assert (field in energy_table[1]) is read, field
            assert (field in feed_in_table[1]) is read, field
        assert energy_table[1]["current"] == pytest.approx(0.13936)
        assert feed_in_table[1]["current"] == pytest.approx(0.07809)
        assert snap.energy.formula_factor == pytest.approx(1.168 * 1.06)
