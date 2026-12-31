"""Bolt's cards of January 2027, printed on sheets.

The French cards. The Flemish Online ones, household and professional, were
the first out, on 21 December 2026, and the others came on the 31st, one for
each region.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.be_electricity_prices import snapshot_months
from custom_components.be_electricity_prices.cohort import _cohort_legs
from custom_components.be_electricity_prices.cohort_legs import (
    _cohort_energy_from_archived,
    _on_settled_quarter,
)
from custom_components.be_electricity_prices.compare_household import _HouseholdMixin
from custom_components.be_electricity_prices.const import (
    CONF_KEYLESS_SPOTS,
    DOMAIN,
)
from custom_components.be_electricity_prices.month_registers import (
    on_indices_of,
    registers_from,
    resolve_month_registers,
)
from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
)
from custom_components.be_electricity_prices.providers import (
    bolt as bolt_mod,
)
from custom_components.be_electricity_prices.providers._bolt_sheets import card_sheets
from custom_components.be_electricity_prices.providers._pdf import (
    is_missing_card_error,
    is_transient_fetch_error,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settlement_grid import (
    resolve_settlement_grid,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    MinimumFee,
    OtherRegionCardError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from custom_components.be_electricity_prices.snapshot_store import (
    card_valid_until,
    fetch_shared,
)
from tests import FIXTURES, fixture_text
from tests.harness import MockConfigEntry
from tests.test_month_registers import _source, data

__all__ = ["data"]

# Laying a card out takes minutes on a slow machine with no text cached.
pytestmark = pytest.mark.timeout(600)

_ENERGY_REGISTERS = ("current", "peak", "offpeak", "exclusive_night")


def _household() -> str:
    return fixture_text("bolt_online_jan_2027.pdf", layout=True)


def _professional() -> str:
    return fixture_text("bolt_pro_online_jan_2027.pdf", layout=True)


def _regional(region: str) -> str:
    """The household Online card of ``region``."""
    if region == "flanders":
        return _household()
    return fixture_text(f"bolt_online_{region}_2027-01.pdf", layout=True)


def _plenty() -> str:
    return fixture_text("bolt_plenty_online_2027-01.pdf", layout=True)


def _january(region: str = "flanders") -> SupplierSnapshot:
    return parse_snapshot("bolt_online", _regional(region), region)


def _october(region: str = "flanders") -> SupplierSnapshot:
    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    return parse_snapshot("bolt_online", text, region)


def _entry(**settings: Any) -> Any:
    return SimpleNamespace(
        data={"supplier": "bolt", "region": "flanders", **settings}, runtime_data=None
    )


def test_the_january_card_is_read_as_it_prints() -> None:
    """24,74 c/kWh for every meter with 1,179 x Belpex + 3,457 behind it,
    excluding VAT, 5,99 EUR a month, 7,02 c/kWh for the feed-in on the
    formula Bolt has had, and an excise of 4,155, which the French card
    prints one row low, against the energy fund of a connection that is not
    residential. The card says its price holds the green and cogeneration
    certificates and prints no row for them, so they are billed once."""
    snap = _january()
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    for field in _ENERGY_REGISTERS:
        assert getattr(energy, field) == pytest.approx(0.2474), field
    assert energy.formula_factor == pytest.approx(1.179 * 1.06)
    assert energy.formula_base == pytest.approx(0.03457 * 1.06)
    assert energy.quarter_indexed and energy.rlp_indexed
    assert energy.yearly_fixed_fee == pytest.approx(5.99 * 12)
    inj = snap.injection
    assert inj is not None
    assert (inj.current, inj.peak, inj.offpeak) == (pytest.approx(0.0702), None, None)
    assert (inj.factor, inj.base) == (0.94, pytest.approx(-0.01133))
    assert inj.slot_indexed and inj.spp_redistributed
    taxes = snap.taxes
    assert taxes.federal_excise == pytest.approx(0.04155)
    # The footnote still prints the schedule of before August 2026.
    assert taxes.federal_excise_bands is None
    assert taxes.renewables_in_energy
    assert (taxes.flanders_renewables, taxes.energy_fund_eur_per_month) == (0.0, 0.0)
    assert (taxes.vat_rate, taxes.assumed_vat_rate) == (0.0, 0.06)
    antwerp = snap.dsos["fluvius_antwerpen"]
    assert antwerp.data_management_per_year == pytest.approx(19.59)
    assert antwerp.capacity_eur_per_kw_year == pytest.approx(57.10)
    assert antwerp.distribution_single == pytest.approx(0.0568)
    assert antwerp.distribution_exclusive_night == pytest.approx(0.0540)
    assert antwerp.prosumer_eur_per_kva_year == pytest.approx(56.44)
    assert len(snap.dsos) == 8
    assert snap.publication_label == "Janvier 2027"
    ends = card_valid_until(snap.valid_until, snap.publication_label)
    assert ends == date(2027, 1, 31)


def test_the_professional_january_card_is_read_as_it_prints() -> None:
    """Excluding VAT throughout: 21,51 c/kWh with 1,169 x Belpex + 1,790, the
    certificates on rows of their own, 1,10 and 0,36, the excise with its
    four bands, and the energy fund's 10,07 EUR a month, under a label the
    cards before spelt "Fond", which read as nothing owed."""
    snap = parse_snapshot("bolt_pro_online", _professional(), "flanders")
    energy, taxes = snap.energy, snap.taxes
    assert isinstance(energy, VariableRates)
    for field in _ENERGY_REGISTERS:
        assert getattr(energy, field) == pytest.approx(0.2151), field
    assert energy.formula_factor == pytest.approx(1.169)
    assert energy.formula_base == pytest.approx(0.0179)
    assert energy.yearly_fixed_fee == pytest.approx(7.99 * 12)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0702)
    assert taxes.energy_fund_eur_per_month == pytest.approx(10.07)
    assert taxes.flanders_renewables == pytest.approx(0.0146)
    assert not taxes.renewables_in_energy
    assert taxes.federal_excise == pytest.approx(0.0111)
    assert taxes.federal_excise_bands == (
        (20_000.0, pytest.approx(0.0111)),
        (50_000.0, pytest.approx(0.009)),
        (1_000_000.0, pytest.approx(0.0083)),
        (25_000_000.0, pytest.approx(0.0076)),
    )
    assert taxes.vat_rate == 0.21
    assert snap.dsos["fluvius_antwerpen"].distribution_single == pytest.approx(0.0536)


def test_the_walloon_january_card_is_read_as_it_prints() -> None:
    """28,01 c/kWh with 1,189 x Belpex + 4,620 behind it, excluding VAT, at
    18,341. The card says that price holds the green certificates and prints
    their 3,03 on a row beside, so the two together are what is billed."""
    snap = _january("wallonia")
    energy, taxes = snap.energy, snap.taxes
    assert isinstance(energy, VariableRates)
    assert taxes.wallonia_renewables == pytest.approx(0.0303)
    assert taxes.renewables_signed and not taxes.renewables_in_energy
    for field in _ENERGY_REGISTERS:
        assert getattr(energy, field) == pytest.approx(0.2801 - 0.0303), field
    assert energy.formula_factor == pytest.approx(1.189 * 1.06)
    assert energy.formula_base == pytest.approx(0.0462 * 1.06 - 0.0303)
    assert energy.yearly_fixed_fee == pytest.approx(7.99 * 12)
    inj = snap.injection
    assert inj is not None
    assert (inj.current, inj.factor) == (pytest.approx(0.1611), 0.94)
    assert inj.base == pytest.approx(-0.01133)
    assert taxes.federal_excise == pytest.approx(0.04155)
    assert taxes.region_connection_fee == pytest.approx(0.00075)
    assert taxes.energy_fund_eur_per_month == 0.0
    # Simple, day, night, exclusive night, Pic, Medium, Eco, transport, the
    # metering and the prosumer tariff. The card names REW's row "TECTEO RESA"
    # and RESA's "WAVRE", as the cards before.
    printed = {
        "aieg": (10.87, 12.05, 6.66, 6.66, 15.08, 9.82, 4.56, 2.74, 19.49, 81.03),
        "aiesh": (13.64, 15.17, 8.21, 8.21, 19.07, 12.28, 5.50, 2.74, 17.92, 99.29),
        "ores": (13.41, 14.89, 8.15, 8.15, 18.67, 12.10, 5.53, 3.30, 14.35, 98.78),
        "rew": (12.48, 13.78, 7.84, 7.84, 17.11, 11.32, 5.52, 2.74, 26.44, 93.00),
        "resa": (11.06, 12.20, 7.01, 7.01, 15.11, 10.05, 4.99, 2.74, 26.50, 84.22),
    }
    assert set(snap.dsos) == set(printed)
    for key, (*per_kwh, metering, prosumer) in printed.items():
        area = snap.dsos[key]
        read = (
            area.distribution_single,
            area.distribution_peak,
            area.distribution_offpeak,
            area.distribution_exclusive_night,
            area.distribution_pic,
            area.distribution_medium,
            area.distribution_eco,
            area.transport,
        )
        assert read == pytest.approx([rate / 100 for rate in per_kwh]), key
        assert area.data_management_per_year == pytest.approx(metering), key
        assert area.prosumer_eur_per_kva_year == pytest.approx(prosumer), key


# The yearly fee of the public service obligations, 0 up to 1,44 kVA.
_OSP = [0.0, 13.86, 22.13, 27.60, 41.47, 55.20, 110.41, 179.48]


def test_the_brussels_january_cards_are_read_as_they_print() -> None:
    """The variable card at 28,38 with + 4,970, and the fixed one at 23,54
    with no formula, whose feed-in is still Bolt Variable's. Both hold the
    2,69 of the certificates in their price and print it on a row."""
    variable = _january("brussels")
    text = fixture_text("bolt_fix_brussels_2027-01.pdf", layout=True)
    fixed = parse_snapshot("bolt_fix", text, "brussels")
    assert isinstance(variable.energy, VariableRates)
    assert variable.energy.current == pytest.approx(0.2838 - 0.0269)
    assert variable.energy.formula_base == pytest.approx(0.0497 * 1.06 - 0.0269)
    assert variable.energy.yearly_fixed_fee == pytest.approx(7.99 * 12)
    assert isinstance(fixed.energy, FixedRates)
    for price in (
        fixed.energy.single,
        fixed.energy.peak,
        fixed.energy.offpeak,
        fixed.energy.exclusive_night,
    ):
        assert price == pytest.approx(0.2354 - 0.0269)
    assert fixed.energy.yearly_fixed_fee == pytest.approx(8.99 * 12)
    for snap in (variable, fixed):
        assert snap.injection is not None
        assert snap.injection.current == pytest.approx(0.1611)
        assert snap.injection.slot_indexed
        assert snap.taxes.brussels_renewables == pytest.approx(0.0269)
        assert snap.taxes.renewables_signed
        assert snap.taxes.federal_excise == pytest.approx(0.04155)
        assert snap.taxes.region_connection_fee == 0.0
        area = snap.dsos["sibelga"]
        assert area.distribution_single == area.distribution_peak
        assert area.distribution_peak == pytest.approx(0.0996)
        assert area.distribution_offpeak == pytest.approx(0.0753)
        assert area.distribution_exclusive_night == pytest.approx(0.0753)
        assert area.transport == pytest.approx(0.0227)
        assert area.data_management_per_year == pytest.approx(14.73)
        assert area.brussels_osp_by_tier is not None
        assert list(area.brussels_osp_by_tier.values()) == pytest.approx(_OSP)


def test_the_professional_fixed_card_is_read_as_it_prints() -> None:
    """19,23 c/kWh excluding VAT in every region, the certificates' 2,33
    beside it: the card says nothing of a price that holds them. Who leaves in
    the first year owes twelve months of the fee. The excise footnote is the
    household's, so the 1,110 of the table stands alone."""
    text = fixture_text("bolt_pro_fix_wallonia_2027-01.pdf", layout=True)
    snap = parse_snapshot("bolt_pro_fix", text, "wallonia")
    energy, taxes = snap.energy, snap.taxes
    assert isinstance(energy, FixedRates)
    assert (energy.single, energy.peak) == pytest.approx((0.1923, 0.1923))
    assert energy.yearly_fixed_fee == pytest.approx(11.99 * 12)
    assert taxes.wallonia_renewables == pytest.approx(0.0233)
    assert not (taxes.renewables_signed or taxes.renewables_in_energy)
    assert taxes.federal_excise == pytest.approx(0.0111)
    assert taxes.federal_excise_bands is None
    assert taxes.region_connection_fee == pytest.approx(0.00075)
    assert taxes.vat_rate == 0.21
    assert snap.minimum_fee == MinimumFee(months=12, new_customer=True)
    assert snap.dsos["ores"].distribution_single == pytest.approx(0.1266)


def test_plenty_online_is_read_on_its_own_index_with_its_offer() -> None:
    """26,58 at 18,341 for a card whose Online card, ten days older, prints
    24,74 at 16,865: its own formula, + 3,452 and not + 3,457, is billed and
    held to its own index. It was held to the Online card's and refused.
    The offer's 8,0 c/kWh is on the consumption sheet and the 1,0 on the
    feed-in on the other."""
    snap = parse_snapshot(
        "bolt_plenty_online", _plenty(), "flanders", index_text=_household()
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.current == pytest.approx(0.2658)
    assert energy.formula_base == pytest.approx(0.03452 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(0.99 * 12)
    assert snap.taxes.renewables_in_energy
    assert snap.taxes.federal_excise == pytest.approx(0.04155)
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.08)
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)
    assert snap.welcome_credit_signing_month == date(2027, 1, 1)
    with pytest.raises(ExtractorError, match=r"24.74 .* prints 26.58"):
        parse_snapshot(
            "bolt_plenty_online",
            _plenty().replace("18,341", "16,865"),
            "flanders",
            index_text=_household(),
        )


@pytest.mark.parametrize("region", ["flanders", "wallonia", "brussels"])
@pytest.mark.parametrize("printed", ["flanders", "wallonia", "brussels"])
def test_a_january_card_is_refused_for_another_region(
    printed: str, region: str
) -> None:
    """Every card up to December 2026 printed the three regions. One of
    January names its own alone, and another region read off it was billed no
    green certificates or the wrong ones. It is told the supplier has no card
    for it, not that a layout does not read."""
    text = _regional(printed)
    if printed == region:
        assert parse_snapshot("bolt_online", text, region).dsos
        return
    said = f"Janvier 2027 card is for {printed.capitalize()} .* none for {region}"
    with pytest.raises(OtherRegionCardError, match=said) as e:
        parse_snapshot("bolt_online", text, region)
    assert is_missing_card_error(str(e.value))


def _walloon_without(figure: str) -> tuple[str, str, str]:
    text = _regional("wallonia").replace("\u2028", "\n")
    assert f"{figure}\n" in text, figure
    return "bolt_online", text.replace(f"{figure}\n", "\n"), "wallonia"


def test_a_regional_card_that_does_not_add_up_is_refused() -> None:
    """A figure the card prints a row for is not billed as nothing owed."""
    walloon = _regional("wallonia")
    fixed = fixture_text("bolt_fix_brussels_2027-01.pdf", layout=True)
    formula = (
        "\n18,341 c€/kWh 1,189 × Belpex + 4,970 c€/kWh\nCarte tarifaire d’injection"
    )
    for contract, text, region, said in (
        (*_walloon_without("3,03"), "certificate"),
        (*_walloon_without("0,075"), "raccordement"),
        (*_walloon_without("4,155"), "accise"),
        (
            "bolt_online",
            walloon.replace("Wallonie Électricité", "Luxembourg Électricité"),
            "wallonia",
            "for Luxembourg is not read",
        ),
        (
            "bolt_online",
            walloon.replace("Wallonie Électricité", "Flandres Électricité", 1),
            "wallonia",
            "for Flandres and Wallonie is not read",
        ),
        (
            "bolt_online",
            walloon.replace("28,01", "28,10"),
            "wallonia",
            "28.01 .* prints 28.10",
        ),
        (
            "bolt_fix",
            fixed.replace("\nCarte tarifaire d’injection", formula),
            "brussels",
            "fixed card prints a formula",
        ),
        ("bolt_online", fixed, "brussels", "not one formula"),
        ("bolt_fix", _regional("brussels"), "brussels", "fixed card prints a formula"),
    ):
        with pytest.raises(ExtractorError, match=said) as caught:
            parse_snapshot(contract, text, region)
        assert not is_transient_fetch_error(str(caught.value))
        assert not is_missing_card_error(str(caught.value))


_PRICE = "24,74 c€/kWh1"
_SHARING = "Partage d’énergie Fluvius (€/MWh)"


def _without_line(text: str, start: str) -> str:
    lines = text.split("\n")
    kept = [line for line in lines if not line.startswith(start)]
    assert len(kept) < len(lines), start
    return "\n".join(kept)


@pytest.mark.parametrize(
    ("contract", "change", "said"),
    [
        (
            "bolt_online",
            lambda t: t.replace("Flandres Électricité", "Électricité"),
            "for no region is not read",
        ),
        (
            "bolt_online",
            lambda t: t.replace("Carte tarifaire d’injection", "Carte tarifaire"),
            "sheets are consommation, not",
        ),
        ("bolt_online", lambda t: t.replace("24,74", "25,74"), "24.74 .* prints 25.74"),
        ("bolt_online", lambda t: t.replace("7,02", "9,02"), "7.02 .* prints 9.02"),
        ("bolt_online", lambda t: t.replace("\nTTC\nFrais", "\nHTVA\nFrais"), "TTC"),
        ("bolt_online", lambda t: t.replace("4,155", ""), "accise"),
        (
            "bolt_online",
            lambda t: t.replace("les coûts des certi", "et des certi"),
            "certificate",
        ),
        ("bolt_pro_online", lambda t: t.replace("10,07", ""), "Fonds"),
        ("bolt_pro_online", lambda t: _without_line(t, "WKK"), "certificate"),
        ("bolt_pro_online", lambda t: t.replace("1,169 ×", "1,179 ×"), "prints 21.51"),
        (
            "bolt_online",
            lambda t: t.replace(
                _PRICE, f"{_PRICE}\njour 26,31 c€/kWh nuit 22,10 c€/kWh"
            ),
            "prints 22,10 and 26,31 beside",
        ),
        (
            "bolt_online",
            lambda t: t.replace(_PRICE, f"{_PRICE} 26,31 22,10"),
            "prints 22,10 and 26,31 beside",
        ),
        (
            "bolt_pro_online",
            lambda t: t.replace(
                "\nHTVA\nFrais", "\nJour 23,00 Nuit 19,00\nHTVA\nFrais"
            ),
            "prints 19,00 and 23,00 beside",
        ),
        (
            "bolt_online",
            lambda t: t.replace("7,02 c€/kWh", "7,02 c€/kWh\njour 7,50 c€/kWh"),
            "prints 7,50 beside",
        ),
        (
            "bolt_online",
            lambda t: t.replace(
                "1,179 ×", "1,250 × Belpex + 3,9\n16,865 c€/kWh 1,179 ×"
            ),
            "not one formula",
        ),
        ("bolt_online", lambda t: t.replace("5 4,155", "5 10,07"), "accise"),
        ("bolt_online", lambda t: t.replace("5 4,155", "5 0,00"), "accise"),
        ("bolt_online", lambda t: re.sub(r"kWh : \d,\d+", "kWh :", t), "accise"),
        ("bolt_pro_online", lambda t: t.replace("4 1,110", "4 1,110 1,343"), "accise"),
        (
            "bolt_online",
            lambda t: t.replace(_SHARING, f"Cotisation X (c€/kWh) 0,20\n{_SHARING}"),
            r"levy 'Cotisation X \(c€/kWh\)' is not read",
        ),
    ],
    ids=[
        "region",
        "no-feed-in",
        "price",
        "feed-in-price",
        "basis",
        "no-excise",
        "certificates-unsaid",
        "no-fund",
        "no-cogeneration",
        "other-formula",
        "day-night-under",
        "day-night-beside",
        "day-night-above",
        "day-feed-in",
        "second-formula",
        "fund-of-its-own",
        "fund-at-zero",
        "no-excise-rate",
        "excise-twice",
        "levy-unknown",
    ],
)
def test_a_january_card_that_does_not_add_up_is_refused(
    contract: str, change: Callable[[str], str], said: str
) -> None:
    """Nothing the card does not say is billed as nothing owed, and a price
    its own formula does not give is refused, as on the cards before, so the
    card held keeps serving."""
    text = _professional() if "_pro_" in contract else _household()
    with pytest.raises(ExtractorError, match=said) as caught:
        parse_snapshot(contract, change(text), "flanders")
    assert not is_transient_fetch_error(str(caught.value))
    assert not is_missing_card_error(str(caught.value))


@pytest.mark.parametrize("at", range(8))
def test_a_network_row_of_nine_figures_is_not_read(at: int) -> None:
    """A figure more in an area's row put each one after it a column off, so
    the capacity was billed as the rate per kWh. The area is left out, which
    `fetch` refuses a card for (`require_every_area`)."""
    row = "Fluvius Zenne-Dijle 19,59 62,39 6,20 5,90 155,98 9,60 9,30 64,88"
    text = _household()
    assert row in text
    figures = row.split()[2:]
    figures.insert(at, figures[at])
    wider = text.replace(row, " ".join(["Fluvius Zenne-Dijle", *figures]))
    snap = parse_snapshot("bolt_online", wider, "flanders")
    assert set(_january().dsos) - set(snap.dsos) == {"fluvius_zenne_dijle"}
    kept = {key: area for key, area in _january().dsos.items() if key in snap.dsos}
    assert snap.dsos == kept
    stacked = parse_snapshot(
        "bolt_online",
        text.replace(row, "\n".join(["Fluvius Zenne-Dijle", *figures])),
        "flanders",
    )
    assert stacked.dsos == kept


@pytest.mark.parametrize("below", ["2", "2/6", "1 Hors TVA", ". "])
def test_a_line_below_the_last_network_row_is_no_ninth_figure(below: str) -> None:
    """A page number or a footnote under the table took the last area off the
    card, which `fetch` then refused."""
    end = "9,30 64,88\n"
    text = _household().replace("\u2028", "\n")
    assert text.count(end) == 1
    snap = parse_snapshot(
        "bolt_online", text.replace(end, f"{end}{below}\n"), "flanders"
    )
    assert snap.dsos == _january().dsos


def test_an_excise_printed_on_its_own_row_reads_the_same() -> None:
    """As the Dutch edition prints it, and with the fund's own figure back
    beside its label, which a household does not owe."""
    shifted = "4\nCotisation Fonds de l'énergie, non-résidentiel (€/mois) 5 4,155"
    text = _household().replace("\u2028", "\n")
    assert shifted in text
    put_right = text.replace(
        shifted,
        "4 4,155\nCotisation Fonds de l'énergie, non-résidentiel (€/mois) 5 10,07",
    )
    assert parse_snapshot("bolt_online", put_right, "flanders") == _january()


def test_a_january_contract_bills_one_price_in_every_register(
    data: dict[str, Any],
) -> None:
    """With a day-ahead source the month is billed on its own index, and the
    card names one for every meter: the day and the night register bill the
    same price, not one on the day's hours and one on the night's."""
    with registers_from(_source(data, date(2026, 12, 21))):
        month = resolve_month_registers(
            _january(), _entry(api_key="k"), date(2026, 9, 1)
        )
    leg = _cohort_energy_from_archived(month)
    assert isinstance(leg, SpotMonthlyRates) and not leg.quarter_indexed
    day, night = datetime(2026, 9, 9, 12), datetime(2026, 9, 9, 23)
    prices = {
        (meter, when): energy_eur_per_kwh(leg, when, 0.15, meter=meter)  # type: ignore[arg-type]
        for meter in ("mono", "bi", "exclusive_night")
        for when in (day, night)
    }
    one = pytest.approx((1.179 * 0.15 + 0.03457) * 1.06)
    assert prices == dict.fromkeys(prices, one)
    inj = month.injection
    assert inj is not None and inj.spp_settled and inj.peak is None


async def test_a_candidate_on_a_january_card_pays_one_price_in_every_register(
    data: dict[str, Any],
) -> None:
    """The comparison bills a candidate's rebuilt rates as they stand, and the
    day and the night register of a January card stood on indices of their own,
    where the entry on it pays one price. An older card, with one formula for
    all, keeps a price per register."""
    page: Any = SimpleNamespace(config_entry=SimpleNamespace(runtime_data=None))
    hh = SimpleNamespace(today_local=date(2026, 9, 30))
    entry = _entry(api_key="k")
    for card, one_price in ((_january(), True), (_october(), False)):
        with registers_from(_source(data, date(2026, 12, 21))):
            month = resolve_month_registers(card, entry, date(2026, 9, 1))
        quoted = (await _HouseholdMixin._on_running_month(page, hh, month)).energy
        assert isinstance(month.energy, VariableRates)
        assert isinstance(quoted, VariableRates)
        for field in _ENERGY_REGISTERS:
            read = "current" if one_price else field
            assert getattr(quoted, field) == pytest.approx(getattr(month.energy, read))
        assert (quoted.peak == pytest.approx(quoted.offpeak)) is one_price


@pytest.mark.parametrize("region", ["flanders", "wallonia", "brussels"])
def test_an_older_contract_reads_its_register_indices_off_a_january_card(
    data: dict[str, Any], region: str
) -> None:
    """A contract signed in October 2026 bills each register on its own index
    of the month, and takes those off the card of the month billed. Off a
    January card they are the ones its own card gives, for every register,
    the certificates taken out of the card's price or not."""
    entry = _entry(api_key="k", region=region)
    with registers_from(_source(data, date(2026, 12, 21))):
        own = resolve_month_registers(_october(region), entry, date(2026, 9, 1))
        month = resolve_month_registers(_january(region), entry, date(2026, 9, 1))
    billed = _on_settled_quarter(_october(region), month).energy
    expected = own.energy
    assert isinstance(billed, VariableRates) and isinstance(expected, VariableRates)
    assert billed.register_months and not billed.quarter_indexed
    for field in (*_ENERGY_REGISTERS, "impact_pic", "impact_medium", "impact_eco"):
        assert getattr(billed, field) == pytest.approx(getattr(expected, field)), field
    assert billed.peak != pytest.approx(billed.offpeak)


@pytest.mark.parametrize(
    ("region", "price"), [("flanders", 22.67), ("wallonia", 24.50), ("brussels", 24.50)]
)
def test_without_a_day_ahead_the_printed_price_is_billed(
    region: str, price: float
) -> None:
    """24,74 in Flanders for a contract signed in January, and for one signed
    in October its own formula at the index the card names, 168,65 EUR/MWh:
    22,67, which the December cards print as their yearly estimate. The other
    regions' cards name 183,41."""
    january = _january(region)
    entry = _entry(region=region)
    assert (
        resolve_month_registers(january, entry, date(2027, 1, 1)).energy
        == january.energy
    )
    older = on_indices_of(_october(region), january).energy
    assert isinstance(older, VariableRates)
    for field in _ENERGY_REGISTERS:
        assert getattr(older, field) * 100 == pytest.approx(price, abs=0.01), field


async def _legs_signed(
    hass: Any,
    monkeypatch: pytest.MonkeyPatch,
    signed_on: date,
    signed: SupplierSnapshot,
    today: SupplierSnapshot,
    *,
    region: str,
    spots: bool,
) -> SupplierSnapshot:
    """``today``'s card billed on a contract signed on ``signed``'s."""

    async def archived(*asked: Any) -> ArchivedCard | None:
        if asked[-1] != signed_on.replace(day=1):
            return None
        return ArchivedCard(snapshot=signed, read_by_ocr=False)

    monkeypatch.setattr(snapshot_months, "_archived_card_from_github", archived)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_online",
            "region": region,
            "dso": "ores" if region == "wallonia" else "fluvius_antwerpen",
            "meter": "mono",
            "contract_start_date": signed_on.isoformat(),
            CONF_KEYLESS_SPOTS: spots,
        },
    )
    legs = await _cohort_legs(
        hass, MagicMock(), EXTRACTORS["bolt"], "bolt_online", region, entry, today
    )
    return legs.splice(today)


@pytest.mark.parametrize(
    ("region", "certificates"), [("flanders", 0.0156), ("wallonia", 0.0303)]
)
@pytest.mark.parametrize("spots", [False, True])
async def test_an_older_contract_pays_the_certificates_once(
    hass: Any,
    freezer: Any,
    monkeypatch: pytest.MonkeyPatch,
    spots: bool,
    region: str,
    certificates: float,
) -> None:
    """An October 2026 contract billed October's formula, which leaves the
    green and cogeneration certificates out, still pays in January the 1,56
    c/kWh its card prints beside its price, or the 3,03 the Walloon cards of
    both months print. Without a day-ahead source it is billed January's
    printed price, which holds them, and none on top of it."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    october, january = _october(region), _january(region)
    green = f"{region}_renewables"
    assert getattr(october.taxes, green) == pytest.approx(certificates)
    live = await _legs_signed(
        hass,
        monkeypatch,
        date(2026, 10, 15),
        october,
        january,
        region=region,
        spots=spots,
    )
    assert isinstance(october.energy, VariableRates)
    if not spots:
        # At the standing charge signed for, 5,99 in Wallonia where January's
        # card asks 7,99.
        fee = october.energy.yearly_fixed_fee
        assert live.energy == replace(january.energy, yearly_fixed_fee=fee)
        assert live.taxes == january.taxes
        return
    assert isinstance(live.energy, SpotMonthlyRates)
    assert live.energy.factor == october.energy.formula_factor
    assert live.energy.base == october.energy.formula_base
    assert getattr(live.taxes, green) == pytest.approx(certificates)
    assert not live.taxes.renewables_in_energy


async def test_a_january_contract_keeps_the_certificates_its_price_holds(
    hass: Any, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its formula and the 3,03 taken out of it give the 28,01 the card
    prints, whatever a later card prints for the certificates."""
    freezer.move_to("2027-02-15 12:00:00+01:00")
    january = _january("wallonia")
    later = replace(
        january,
        taxes=replace(january.taxes, wallonia_renewables=0.0247),
        publication_label="Février 2027",
    )
    live = await _legs_signed(
        hass,
        monkeypatch,
        date(2027, 1, 15),
        january,
        later,
        region="wallonia",
        spots=True,
    )
    leg = live.energy
    assert isinstance(leg, SpotMonthlyRates)
    billed = leg.factor * 0.18341 + leg.base + live.taxes.wallonia_renewables
    assert billed == pytest.approx(0.2801, abs=5e-5)
    assert live.taxes.wallonia_renewables == pytest.approx(0.0303)


def test_the_quarter_hour_settlement_takes_the_january_formula() -> None:
    """The formula is the same for either settlement, the certificates in its
    base, and the feed-in is credited slot by slot."""
    out = resolve_settlement_grid(_january(), quarter_hourly=True)
    energy = out.energy
    assert isinstance(energy, DynamicRates) and energy.quarter_hourly
    assert energy.factor == pytest.approx(1.179 * 1.06)
    assert energy.base == pytest.approx(0.03457 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(5.99 * 12)
    assert out.injection is not None and out.injection.slot_indexed


_CDN = f"{bolt_mod._CDN_URL}/2026"


def _listing_of_january(*codes: str) -> str:
    """The listing of 18 December 2026 with the household Online card moved
    to January 2027, linked for the regions of ``codes`` too, and every other
    product still on December's."""
    december = (FIXTURES / "discover" / "bolt.html").read_text(encoding="utf-8")
    old = "2026/online_res_el_fr_vlg_20261201"
    assert old in december
    january = "2027/online_res_el_fr_{}_20270101"
    added = (f'<a href="{bolt_mod._CDN_URL}/{january}.pdf">'.format(c) for c in codes)
    return december.replace(old, january.format("vlg")) + "".join(added)


@pytest.mark.parametrize("codes", [(), ("wal", "bru")], ids=["flanders", "each"])
@pytest.mark.parametrize("region", ["flanders", "wallonia", "brussels"])
async def test_plenty_online_is_read_beside_the_online_card_of_its_own_day(
    freezer: Any, region: str, codes: tuple[str, ...]
) -> None:
    """The Online card moved to January 2027 on its own. Plenty Online, still
    on December's card and billed on the Online card's formula, was paired
    with January's and refused. It is read with the Online card of its own
    day, and the probe asks for the same one. December's Online card is filed
    under Flanders alone, for the three regions: once Bolt links January's
    for Wallonia, Plenty Online is not looked for beside a Walloon card of
    December's that never was."""
    freezer.move_to("2027-01-02 12:00:00+01:00")
    code = bolt_mod._REGION_CODES[region]
    plenty = fixture_text("bolt_plenty_online_oct_reissue.pdf", layout=True)
    online = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    pair = {
        f"{_CDN}/plenty_online_res_el_fr_{code}_20261201.pdf": plenty,
        f"{_CDN}/online_res_el_fr_vlg_20261201.pdf": online,
    }
    january = f"{bolt_mod._CDN_URL}/2027/online_res_el_fr_vlg_20270101.pdf"
    cards = {**pair, january: _household()}

    async def read(_session: object, url: str, **_kw: object) -> str:
        return cards[url]

    async def head(_session: object, url: str, **_kw: object) -> str:
        assert url in cards
        return "stamp"

    with (
        patch.object(
            bolt_mod,
            "fetch_text",
            new=AsyncMock(return_value=_listing_of_january(*codes)),
        ),
        patch.object(bolt_mod, "fetch_pdf_text_layout", new=read),
        patch.object(bolt_mod, "head_freshness_key", new=head),
    ):
        snap = await bolt_mod.fetch(None, "bolt_plenty_online", region)  # type: ignore[arg-type]
        key = await bolt_mod.probe(None, "bolt_plenty_online", region)  # type: ignore[arg-type]
        own = await bolt_mod.fetch(None, "bolt_online", "flanders")  # type: ignore[arg-type]
    assert snap == parse_snapshot(
        "bolt_plenty_online", plenty, region, snap.source_url, index_text=online
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.yearly_fixed_fee == pytest.approx(0.99 * 12)
    assert key == " ".join(f"{url} stamp" for url in pair)
    assert own.publication_label == "Janvier 2027"


@pytest.mark.parametrize("region", ["wallonia", "brussels"])
@pytest.mark.parametrize("segment", ["res", "pro"])
async def test_a_card_bolt_files_none_of_is_not_read_every_hour(
    hass: Any,
    freezer: Any,
    monkeypatch: pytest.MonkeyPatch,
    segment: str,
    region: str,
) -> None:
    """Plenty Online has a January 2027 card for Flanders alone, home and pro.
    The probe had no key for the other regions, so the refusal was not
    remembered: the cards it takes to say so were downloaded and parsed at
    every tick. Its key is the Flemish card's, until Bolt files one for the
    region. The home card is read beside the Online one, the pro on its own."""
    home = segment == "res"
    prefix = "bolt" if home else "bolt_pro"
    freezer.move_to("2027-01-04 12:00:00+01:00")
    code = bolt_mod._REGION_CODES[region]
    base = f"{bolt_mod._CDN_URL}/2027"
    flemish = f"{base}/plenty_online_{segment}_el_fr_vlg_20270101.pdf"
    own = f"{base}/plenty_online_{segment}_el_fr_{code}_20270101.pdf"
    online = f"{base}/online_{segment}_el_fr_{code}_20270101.pdf"
    listing = _listing_of_january()
    for product in ("online", "plenty_online"):
        name = f"{product}_{segment}_el_fr_vlg"
        listing = listing.replace(f"2026/{name}_20261201", f"2027/{name}_20270101")
        assert f"{base}/{name}_20270101.pdf" in listing
    cards = {
        # The professional Online card stands in for Plenty Online's: it is
        # read for the region it names, and no further.
        flemish: fixture_text(
            "bolt_plenty_online_2027-01.pdf"
            if home
            else "bolt_pro_online_jan_2027.pdf",
            layout=True,
        ),
        online: fixture_text(f"bolt_online_{region}_2027-01.pdf", layout=True),
    }
    filed = set(cards)
    read: list[str] = []

    async def text(_session: object, url: str, **_kw: object) -> str:
        read.append(url)
        if url not in filed:
            raise ExtractorError(f"HTTP 403 fetching {url}")
        return cards[url]

    async def head(_session: object, url: str, **_kw: object) -> str | None:
        return "stamp" if url in filed else None

    failure = "HTTP 403 fetching {}"

    async def head_raising(_session: object, url: str, **_kw: object) -> str | None:
        if url not in filed:
            raise ExtractorError(failure.format(url))
        return "stamp"

    monkeypatch.setattr(bolt_mod, "fetch_text", AsyncMock(return_value=listing))
    monkeypatch.setattr(bolt_mod, "fetch_pdf_text_layout", text)
    monkeypatch.setattr(bolt_mod, "head_freshness_key", head)
    monkeypatch.setattr(bolt_mod, "head_or_raise", head_raising)

    async def tick() -> Any:
        return await fetch_shared(
            hass,
            None,  # type: ignore[arg-type]
            EXTRACTORS["bolt"],
            f"{prefix}_plenty_online",
            region,
            supplier="bolt",
        )

    beside = f" {online} stamp" if home else ""
    for _hour in range(5):
        got = await tick()
        assert got.row is None
        assert "Bolt files none for" in got.error_message
        assert got.probe_key == f"{flemish} stamp{beside}"
        freezer.tick(3600)
    assert read == ([own, flemish, online] if home else [own, flemish])

    # A HEAD that fails otherwise says nothing of the card.
    failure = "network error fetching {}: TimeoutError"
    assert (await tick()).probe_key is None

    # Bolt files the region's card: a new key, read at the next tick.
    freezer.tick(3600)
    failure = "HTTP 403 fetching {}"
    filed.add(own)
    cards[own] = cards[flemish]
    read.clear()
    assert (await tick()).probe_key == f"{own} stamp{beside}"
    assert own in read

    # Every region has an Online card: turned away there, the key stays out
    # and the card held is kept, not swapped for the Flemish one's key.
    async def probe(product: str) -> str | None:
        return await bolt_mod.probe(None, f"{prefix}_{product}", region)  # type: ignore[arg-type]

    filed.add(f"{base}/online_{segment}_el_fr_vlg_20270101.pdf")
    assert await probe("online") == f"{online} stamp"
    filed.discard(online)
    assert await probe("online") is None
    assert (await probe("plenty_online") is None) == home


@pytest.mark.parametrize(
    ("listed", "beside", "taken"),
    [
        ("2027/{}_wal_20270201", "2027/plenty_{}_wal_20270101", "2027/{}_wal_20270101"),
        ("2027/{}_wal_20270101", "2026/plenty_{}_wal_20261201", "2026/{}_vlg_20261201"),
        ("2026/{}_vlg_20261201", "2027/plenty_{}_wal_20270101", "2026/{}_vlg_20261201"),
    ],
    ids=["regional", "before-regions", "listed-is-older"],
)
def test_the_card_beside_another_is_filed_as_it_was_on_that_day(
    listed: str, beside: str, taken: str
) -> None:
    urls = [
        f"{bolt_mod._CDN_URL}/{path.format('online_res_el_fr')}.pdf"
        for path in (listed, beside, taken)
    ]
    assert bolt_mod.beside_card(urls[0], urls[1]) == urls[2]


@pytest.mark.parametrize(
    ("links", "region", "taken"),
    [
        (["2027/{}_vlg_20270101"], "wallonia", "2027/{}_wal_20270101"),
        (["2027/{}_vlg_20270101"], "flanders", "2027/{}_vlg_20270101"),
        (
            ["2027/{}_vlg_20270101", "2027/{}_bru_20270101"],
            "brussels",
            "2027/{}_bru_20270101",
        ),
        (
            ["2027/{}_vlg_20270101", "2026/{}_wal_20261201"],
            "wallonia",
            "2027/{}_wal_20270101",
        ),
        (
            ["2026/{}_vlg_20261201", "2027/{}_wal_20270101"],
            "brussels",
            "2026/{}_vlg_20261201",
        ),
        (
            ["2027/{}_vlg_20270108", "2027/{}_wal_20270101"],
            "wallonia",
            "2027/{}_wal_20270101",
        ),
        (
            ["2026/{}_vlg_20261201", "2027/{}_vlg_20270201"],
            "wallonia",
            "2026/{}_vlg_20261201",
        ),
        (["2026/{}_vlg_20261215", "2026/{}_wal_20261201"], "wallonia", None),
    ],
    ids=[
        "flemish-only",
        "flanders",
        "per-region",
        "region-a-month-behind",
        "flanders-a-month-behind",
        "flemish-reissue",
        "february-ahead",
        "before-regions",
    ],
)
def test_the_card_in_force_is_the_region_s_own_from_january(
    freezer: Any, links: list[str], region: str, taken: str | None
) -> None:
    """Bolt files each region's January card beside the Flemish one it links,
    and moves its links one by one."""
    freezer.move_to("2027-01-10 12:00:00+01:00")
    contract = bolt_mod._CONTRACTS_BY_ID["bolt_variable"]
    urls = [f"{bolt_mod._CDN_URL}/{x.format('bolt_res_el_fr')}.pdf" for x in links]
    html = "".join(f'<a href="{url}">' for url in urls)
    expected = (
        urls[1]
        if taken is None
        else f"{bolt_mod._CDN_URL}/{taken.format('bolt_res_el_fr')}.pdf"
    )
    assert bolt_mod._in_force(html, contract, region) == expected


@pytest.mark.parametrize("status", [403, 404])
async def test_a_region_bolt_files_no_card_for_is_told_so(
    freezer: Any, status: int
) -> None:
    """Plenty Online has a January card for Flanders alone, and the CDN
    answers a file it does not hold with a 403, which reads as a server that
    may let the next read in. The Flemish card says whom it is for. A CDN
    that answers nothing, or turns the Flemish card away too, says nothing of
    the kind."""
    freezer.move_to("2027-01-02 12:00:00+01:00")
    january = f"{bolt_mod._CDN_URL}/2027/"
    links = ("online_res_el_fr_vlg_20270101", "plenty_online_res_el_fr_vlg_20270101")
    html = "".join(f'<a href="{january}{name}.pdf">' for name in links)
    cards = {
        f"{january}online_res_el_fr_vlg_20270101.pdf": _household(),
        f"{january}online_res_el_fr_wal_20270101.pdf": _regional("wallonia"),
        f"{january}plenty_online_res_el_fr_vlg_20270101.pdf": _plenty(),
    }
    failing: dict[str, str] = {}

    async def read(_session: object, url: str, **_kw: object) -> str:
        if url in failing:
            raise ExtractorError(f"{failing[url]} fetching {url}")
        if url not in cards:
            raise ExtractorError(f"HTTP {status} fetching {url}")
        return cards[url]

    with (
        patch.object(bolt_mod, "fetch_text", new=AsyncMock(return_value=html)),
        patch.object(bolt_mod, "fetch_pdf_text_layout", new=read),
    ):
        flemish = await bolt_mod.fetch(None, "bolt_plenty_online", "flanders")  # type: ignore[arg-type]
        assert flemish.energy.yearly_fixed_fee == pytest.approx(0.99 * 12)
        online = await bolt_mod.fetch(None, "bolt_online", "wallonia")  # type: ignore[arg-type]
        assert online.source_url.endswith("/online_res_el_fr_wal_20270101.pdf")
        with pytest.raises(OtherRegionCardError, match="files none for wallonia"):
            await bolt_mod.fetch(None, "bolt_plenty_online", "wallonia")  # type: ignore[arg-type]
        own = f"{january}plenty_online_res_el_fr_wal_20270101.pdf"
        for url, words in (
            (own, "HTTP 503"),
            (own, "network error"),
            (f"{january}plenty_online_res_el_fr_vlg_20270101.pdf", "HTTP 403"),
        ):
            failing.clear()
            failing[url] = words
            with pytest.raises(ExtractorError, match=words) as caught:
                await bolt_mod.fetch(None, "bolt_plenty_online", "wallonia")  # type: ignore[arg-type]
            assert is_transient_fetch_error(str(caught.value))


def test_plenty_online_keeps_its_formula_rule_on_the_sheets() -> None:
    """A Plenty Online card takes the Online card's formula while it prints
    that card's price, and keeps its own fee, as before."""
    online = _household()
    plenty = online.replace("€ 5,99/ mois", "€ 0,99/ mois").replace(
        "1,179 × Belpex + 3,457", "1,169 × Belpex + 1,790"
    )
    assert plenty != online
    snap = parse_snapshot("bolt_plenty_online", plenty, "flanders", index_text=online)
    energy, reference = snap.energy, _january().energy
    assert isinstance(energy, VariableRates) and isinstance(reference, VariableRates)
    assert energy.yearly_fixed_fee == pytest.approx(0.99 * 12)
    assert energy.formula_factor == reference.formula_factor
    assert energy.formula_factor_peak == reference.formula_factor_peak
    with pytest.raises(ExtractorError, match="not the same month"):
        parse_snapshot(
            "bolt_plenty_online",
            plenty,
            "flanders",
            index_text=fixture_text("bolt_online_oct_reissue.pdf", layout=True),
        )


async def test_a_month_of_the_quarter_before_stays_as_printed_beside_the_january_card(
    freezer: Any,
) -> None:
    """The January card prints no table of the quarter's indices, so nothing
    on it settles October 2026 for an entry without a day-ahead source: the
    month keeps its card's printed rates and is asked again."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    held = _october()
    with patch.object(
        bolt_mod, "_fetch_pdf_text", AsyncMock(return_value=("url", _household()))
    ):
        settled = await bolt_mod.settle_month(
            None,  # type: ignore[arg-type]
            "bolt_online",
            "flanders",
            date(2026, 10, 1),
            held,
        )
    assert settled.provisional
    assert (settled.energy, settled.injection) == (held.energy, held.injection)


# Text a host could serve in the card's place, 100,000 characters and more of
# it, each on what a pattern of the reader could be tried again from.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "run",
    [
        "1" * 100_000,
        "-" * 100_000,
        "1 " * 50_000,
        "1," * 50_000,
        "1 c€/kWh " * 11_000,
        "16,865 c€/kWh 1,179 × Belpex + " * 3_200,
        "\n" * 100_000,
        " " * 100_000,
        "TTC\n" * 25_000,
        "Prix d’injection\n" * 6_000,
        "Droit d’accise spécial (c€/kWh)" + " " * 100_000,
        "Droit d’accise spécial (c€/kWh)\n" * 3_200,
        "Flandres Électricité Résidentiel\n" * 3_200,
        "Mois de souscription : " * 4_300,
        "Certificats verts (c€/kWh)" + " 1" * 50_000,
        "Certificats verts (c€/kWh)" + " " * 50_000 + "1" + " " * 50_000,
        "nouveau contrat Plenty injection" + " " * 100_000,
        "nouveau contrat Plenty\n" * 4_300,
        "prématurément (= au cours de la premi" * 2_700,
    ],
)
@pytest.mark.parametrize("sheet", ["consommation", "injection"])
def test_a_crafted_sheet_is_read_in_time_linear_in_its_length(
    run: str, sheet: str
) -> None:
    text = _household().replace("\u2028", "\n")
    title = "de consommation" if sheet == "consommation" else "d’injection"
    head = f"Carte tarifaire {title}\n"
    assert head in text
    crafted = text.replace(head, f"{head}{run}\n")
    assert card_sheets(crafted) is not None
    started = time.perf_counter()
    with contextlib.suppress(ExtractorError):
        parse_snapshot("bolt_online", crafted, "flanders")
    assert time.perf_counter() - started < 2.0
