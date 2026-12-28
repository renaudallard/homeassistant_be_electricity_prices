"""Bolt's cards of January 2027, printed on sheets.

The French Online cards as served on 28 December 2026, household and
professional, the only January cards out that day.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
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
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._settlement_grid import (
    resolve_settlement_grid,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    OtherRegionCardError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.bolt import parse_snapshot
from custom_components.be_electricity_prices.snapshot_months import ArchivedCard
from custom_components.be_electricity_prices.snapshot_store import card_valid_until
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


def _january() -> SupplierSnapshot:
    return parse_snapshot("bolt_online", _household(), "flanders")


def _october() -> SupplierSnapshot:
    text = fixture_text("bolt_online_oct_reissue.pdf", layout=True)
    return parse_snapshot("bolt_online", text, "flanders")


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


@pytest.mark.parametrize("region", ["wallonia", "brussels"])
@pytest.mark.parametrize("contract", ["bolt_online", "bolt_pro_online"])
def test_the_flemish_card_is_refused_for_another_region(
    contract: str, region: str
) -> None:
    """Every card up to December 2026 printed the three regions. This one
    names Flanders alone, and a Walloon or Brussels entry read off it was
    billed no green certificates and no connection fee. It is told the
    supplier has no card for it, not that a layout does not read."""
    text = _professional() if "_pro_" in contract else _household()
    said = f"Janvier 2027.* none for {region}"
    with pytest.raises(OtherRegionCardError, match=said) as e:
        parse_snapshot(contract, text, region)
    assert is_missing_card_error(str(e.value))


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
            lambda t: t.replace("Flandres Électricité", "Wallonie Électricité"),
            "for Wallonie is not read",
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


def test_an_older_contract_reads_its_register_indices_off_a_january_card(
    data: dict[str, Any],
) -> None:
    """A contract signed in October 2026 bills each register on its own index
    of the month, and takes those off the card of the month billed. Off a
    January card they are the ones its own card gives, for every register."""
    entry = _entry(api_key="k")
    with registers_from(_source(data, date(2026, 12, 21))):
        own = resolve_month_registers(_october(), entry, date(2026, 9, 1))
        month = resolve_month_registers(_january(), entry, date(2026, 9, 1))
    billed = _on_settled_quarter(_october(), month).energy
    expected = own.energy
    assert isinstance(billed, VariableRates) and isinstance(expected, VariableRates)
    assert billed.register_months and not billed.quarter_indexed
    for field in (*_ENERGY_REGISTERS, "impact_pic", "impact_medium", "impact_eco"):
        assert getattr(billed, field) == pytest.approx(getattr(expected, field)), field
    assert billed.peak != pytest.approx(billed.offpeak)


def test_without_a_day_ahead_the_printed_price_is_billed() -> None:
    """24,74 for a contract signed in January, and for one signed in October
    its own formula at the index the card names, 168,65 EUR/MWh: 22,67, which
    the December cards print as their yearly estimate."""
    january = _january()
    assert (
        resolve_month_registers(january, _entry(), date(2027, 1, 1)).energy
        == january.energy
    )
    older = on_indices_of(_october(), january).energy
    assert isinstance(older, VariableRates)
    for field in _ENERGY_REGISTERS:
        assert getattr(older, field) * 100 == pytest.approx(22.67, abs=0.01), field


@pytest.mark.parametrize("spots", [False, True])
async def test_an_older_contract_pays_the_certificates_once(
    hass: Any, freezer: Any, monkeypatch: pytest.MonkeyPatch, spots: bool
) -> None:
    """An October 2026 contract billed October's formula, which leaves the
    green and cogeneration certificates out, still pays in January the 1,56
    c/kWh its card prints beside its price. Without a day-ahead source it is
    billed January's printed price, which holds them, and none beside it."""
    freezer.move_to("2027-01-15 12:00:00+01:00")
    october, january = _october(), _january()
    assert october.taxes.flanders_renewables == pytest.approx(0.0156)

    async def archived(*asked: Any) -> ArchivedCard | None:
        if asked[-1] != date(2026, 10, 1):
            return None
        return ArchivedCard(snapshot=october, read_by_ocr=False)

    monkeypatch.setattr(snapshot_months, "_archived_card_from_github", archived)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "supplier": "bolt",
            "contract": "bolt_online",
            "region": "flanders",
            "dso": "fluvius_antwerpen",
            "meter": "mono",
            "contract_start_date": "2026-10-15",
            CONF_KEYLESS_SPOTS: spots,
        },
    )
    legs = await _cohort_legs(
        hass,
        MagicMock(),
        EXTRACTORS["bolt"],
        "bolt_online",
        "flanders",
        entry,
        january,
    )
    live = legs.splice(january)
    if not spots:
        assert (live.energy, live.taxes) == (january.energy, january.taxes)
        return
    assert isinstance(october.energy, VariableRates)
    assert isinstance(live.energy, SpotMonthlyRates)
    assert live.energy.factor == october.energy.formula_factor
    assert live.energy.base == october.energy.formula_base
    assert live.taxes.flanders_renewables == pytest.approx(0.0156)
    assert not live.taxes.renewables_in_energy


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


def test_plenty_online_keeps_its_formula_rule_on_the_sheets() -> None:
    """A January Plenty Online card would keep its own fee, and take the
    Online card's formula while it prints that card's price, as today."""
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
