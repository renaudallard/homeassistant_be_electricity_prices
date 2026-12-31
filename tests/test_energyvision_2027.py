"""EnergyVision's cards of January 2027 (``providers/_energyvision_2027.py``):
the feed-in on a card of its own, the green cost inside the printed price and
one table page for the three regions. Every figure is read off the PDFs."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.be_electricity_prices.cohort_green import green_cost_beside
from custom_components.be_electricity_prices.cohort_legs import _manual_energy_leg
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers import (
    _energyvision_index as idx,
)
from custom_components.be_electricity_prices.providers import energyvision as ev
from custom_components.be_electricity_prices.providers._pdf import (
    is_missing_card_error,
)
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    SpotMonthlyRates,
)
from custom_components.be_electricity_prices.providers._resolve import (
    resolve_volume_tier,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from tests import fixture_text

DYNAMIC = "energyvision_dynamic"
FIXED = "energyvision_fixed_3y"
FIXED_5Y = "energyvision_fixed_5y"
TIERED = "energyvision_tiered_1800"
VASTE_INJECTIE = "energyvision_fixed_injection_3y"
LAADPUNT = "energyvision_laadpunt"

# Each card, by contract and region, with its feed-in card.
CARDS = {
    (DYNAMIC, "flanders"): ("dynamic", "feed_in_dynamic"),
    (FIXED, "flanders"): ("fixed_3y", "feed_in_variable"),
    (FIXED_5Y, "flanders"): ("fixed_5y", "feed_in_variable"),
    (TIERED, "flanders"): ("tiered_1800", "feed_in_variable"),
    (VASTE_INJECTIE, "flanders"): ("fixed_injection_3y", "feed_in_fixed"),
    (LAADPUNT, "flanders"): ("laadpunt", "feed_in_variable"),
    (FIXED, "wallonia"): ("fixed_3y_w", "feed_in_variable_w"),
    (TIERED, "wallonia"): ("tiered_1800_w", "feed_in_variable_w"),
}


def _text(name: str) -> str:
    return fixture_text(f"energyvision_{name}_2027-01.pdf")


def _parse(
    contract: str,
    region: str = "flanders",
    *,
    text: str | None = None,
    feed_in: str | None = None,
) -> SupplierSnapshot:
    card, beside = CARDS[contract, region]
    return ev.parse_snapshot(
        contract,
        _text(card) if text is None else text,
        "https://www.energyvision.be/card.pdf",
        region=region,
        feed_in=_text(beside) if feed_in is None else feed_in,
    )


def _swap(text: str, old: str, new: str, count: int = -1) -> str:
    assert old in text
    return text.replace(old, new, count)


# ---- the energy leg ----------------------------------------------------------


@pytest.mark.parametrize(
    ("contract", "region", "printed", "tranche", "coefficient", "adder", "fee"),
    [
        (TIERED, "flanders", 14.27, 1800.0, 1.12, 20.0, 50.0),
        (VASTE_INJECTIE, "flanders", 13.21, 1000.0, 1.15, 20.0, 50.0),
        (LAADPUNT, "flanders", 13.21, 1000.0, 1.12, 20.0, 410.0),
        (TIERED, "wallonia", 15.72, 1800.0, 1.12, 20.0, 70.0),
    ],
)
def test_a_tiered_card_reads(
    contract: str,
    region: str,
    printed: float,
    tranche: float,
    coefficient: float,
    adder: float,
    fee: float,
) -> None:
    """The tranche's price holds the green cost, the formula does not."""
    snap = _parse(contract, region)
    energy, taxes = snap.energy, snap.taxes
    assert isinstance(energy, SpotMonthlyRates)
    green = taxes.flanders_renewables + taxes.wallonia_renewables
    assert green == pytest.approx(0.03 if region == "wallonia" else 0.01554)
    assert energy.tier_rate is not None
    assert energy.tier_rate + green == pytest.approx(printed / 100.0)
    assert energy.tier_kwh == tranche
    assert energy.factor == pytest.approx(coefficient * 1.06)
    assert energy.base == pytest.approx(adder / 1000.0 * 1.06)
    assert energy.rlp_indexed and energy.rlp_blend == "flanders"
    assert energy.yearly_fixed_fee == fee


def test_the_variable_prices_are_one_index_with_the_green_cost_on_top() -> None:
    """What says the formulas are printed without the green cost: three cards
    with other coefficients or another cost come to the same index only so."""
    solved = []
    for contract, region, printed in (
        (TIERED, "flanders", 20.44),
        (VASTE_INJECTIE, "flanders", 20.89),
        (TIERED, "wallonia", 21.89),
    ):
        snap = _parse(contract, region)
        energy, taxes = snap.energy, snap.taxes
        assert isinstance(energy, SpotMonthlyRates)
        green = taxes.flanders_renewables + taxes.wallonia_renewables
        solved.append((printed / 100.0 - green - energy.base) / energy.factor * 1000)
    assert solved == pytest.approx([141.24] * 3, abs=0.05)


def test_the_dynamic_card_reads() -> None:
    """1,05 x EPEX Spot Belgium/Belpex 15 + 15 EUR/MWh, a quarter hour's."""
    snap = _parse(DYNAMIC)
    energy = snap.energy
    assert isinstance(energy, DynamicRates)
    assert energy.quarter_hourly
    assert energy.factor == pytest.approx(1.05 * 1.06)
    assert energy.base == pytest.approx(0.015 * 1.06)
    assert energy.yearly_fixed_fee == 50.0
    assert snap.injection is not None
    assert snap.injection.factor == 1.0
    assert snap.injection.base == pytest.approx(-0.015)
    # Its "minstens 1 €cent/kWh (per maand)" is the month's, not a quarter's.
    assert snap.injection.minimum is None


def test_the_walloon_fixed_card_reads() -> None:
    snap = _parse(FIXED, "wallonia")
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single is not None
    assert snap.energy.single + snap.taxes.wallonia_renewables == pytest.approx(0.2140)
    assert snap.energy.yearly_fixed_fee == 95.0
    assert snap.publication_label == "janvier 2027"


@pytest.mark.parametrize(
    ("contract", "december", "january"),
    [(FIXED, 0.1840, 0.1995), (FIXED_5Y, 0.1690, 0.1845)],
)
def test_the_dutch_fixed_cards_hold_the_green_cost_without_saying_it(
    contract: str, december: float, january: float
) -> None:
    """They lack "Dit tarief is incl. WKK en GSC", but the price is that of
    December's card, which prints the cost apart, with the cost added. Their
    "komt erbij" stands on the 1.800 kWh card too, which says it is included."""
    general = "en/ofwarmtekrachtkoppelingkomterbij"
    for card in (CARDS[contract, "flanders"][0], "tiered_1800"):
        assert general in "".join(_text(card).split())
    snap = _parse(contract)
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(december, abs=1e-4)
    assert snap.energy.single + snap.taxes.flanders_renewables == pytest.approx(january)
    assert snap.taxes.renewables_signed
    assert snap.injection is not None and snap.injection.spp_indexed


@pytest.mark.parametrize(
    ("contract", "region", "said"),
    [
        (TIERED, "flanders", "WKK en GSC"),
        (FIXED, "wallonia", "Ce tarif comprend"),
    ],
)
def test_a_card_that_stops_saying_the_green_cost_is_in_is_refused(
    contract: str, region: str, said: str
) -> None:
    text = _swap(_text(CARDS[contract, region][0]), said, "")
    with pytest.raises(ExtractorError, match="does not say that its price includes"):
        _parse(contract, region, text=text)


@pytest.mark.parametrize(
    "contract", [DYNAMIC, FIXED, FIXED_5Y, TIERED, VASTE_INJECTIE, LAADPUNT]
)
def test_a_card_is_january_s(contract: str) -> None:
    snap = _parse(contract)
    assert snap.publication_label == "januari 2027"
    assert snap.valid_until == date(2027, 1, 31)
    assert snap.taxes.renewables_signed
    assert not snap.taxes.renewables_in_energy
    assert snap.welcome_credit_eur is None


# ---- the feed-in card --------------------------------------------------------


@pytest.mark.parametrize(
    ("contract", "region"),
    [(TIERED, "flanders"), (LAADPUNT, "flanders"), (FIXED, "wallonia")],
)
def test_the_variable_feed_in_is_read_off_its_card(contract: str, region: str) -> None:
    """0,6 x Belpex-SPP-M - 15 euro/MWh, at least 1 €cent/kWh a month."""
    inj = _parse(contract, region).injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0328)
    assert inj.factor == pytest.approx(0.6)
    assert inj.base == pytest.approx(-0.015)
    assert inj.spp_indexed
    assert inj.minimum == pytest.approx(0.01)
    assert not inj.fixed_for_term


def test_the_fixed_feed_in_is_read_off_its_card() -> None:
    inj = _parse(VASTE_INJECTIE).injection
    assert inj is not None
    assert inj.current == pytest.approx(0.04)
    assert inj.factor is None
    assert inj.fixed_for_term


@pytest.mark.parametrize(
    ("feed_in", "old", "new", "reason"),
    [
        ("feed_in_fixed", "", "", "not the feed-in card"),
        ("feed_in_dynamic", "", "", "not the feed-in card"),
        ("feed_in_variable", "januari 2027", "februari 2027", "another month"),
        ("feed_in_variable", "0,6 ×", "0,06 ×", "gives its price at"),
        ("feed_in_variable", "0,6 ×", "6 ×", "gives its price at"),
    ],
)
def test_another_feed_in_card_is_refused(
    feed_in: str, old: str, new: str, reason: str
) -> None:
    text = _swap(_text(feed_in), old, new) if old else _text(feed_in)
    with pytest.raises(ExtractorError, match=reason):
        _parse(TIERED, feed_in=text)


def test_a_card_is_not_read_without_its_feed_in_card() -> None:
    with pytest.raises(ExtractorError, match="feed-in card"):
        ev.parse_snapshot(TIERED, _text("tiered_1800"), "u", region="flanders")


# ---- the table page ----------------------------------------------------------


def test_the_flemish_network_is_read_with_the_data_fee_first() -> None:
    """Antwerpen as Fluvius' sheet of 2027 gives it: 53,865018 a kW, 18,48 of
    data management and a ceiling of 0,3395, before 6% VAT."""
    dsos = _parse(TIERED).dsos
    assert len(dsos) == 8
    antwerpen = dsos["fluvius_antwerpen"]
    assert antwerpen.data_management_per_year == pytest.approx(18.48 * 1.06, abs=0.005)
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(53.865018 * 1.06)
    assert antwerpen.distribution_single == pytest.approx(0.0568046)
    assert antwerpen.distribution_exclusive_night == pytest.approx(0.0540070)
    assert antwerpen.network_ceiling_eur_per_kwh == pytest.approx(0.3395 * 1.06)
    halle = dsos["fluvius_halle_vilvoorde"]
    assert halle.capacity_eur_per_kw_year == pytest.approx(63.3566)
    assert dsos["fluvius_intergem"].distribution_single == pytest.approx(0.0601157)
    assert dsos["fluvius_zenne_dijle"].distribution_single == pytest.approx(0.0620375)


def test_the_walloon_network_is_read() -> None:
    """RESA as the CWaPE's sheet of 2027 gives it, 6% VAT added."""
    dsos = _parse(FIXED, "wallonia").dsos
    assert set(dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    resa = dsos["resa"]
    assert resa.distribution_single == pytest.approx(0.1270)
    assert resa.distribution_peak == pytest.approx(0.1390)
    assert resa.distribution_offpeak == pytest.approx(0.0843)
    assert resa.distribution_eco == pytest.approx(0.0630)
    assert resa.distribution_medium == pytest.approx(0.1163)
    assert resa.distribution_pic == pytest.approx(0.1696)
    assert resa.transport == pytest.approx(0.0330)
    assert resa.data_management_per_year == pytest.approx(26.50)
    assert resa.prosumer_eur_per_kva_year == pytest.approx(86.70)


def test_each_region_takes_its_own_levies() -> None:
    flanders, wallonia = _parse(TIERED).taxes, _parse(TIERED, "wallonia").taxes
    for taxes in (flanders, wallonia):
        assert taxes.federal_excise == pytest.approx(0.04473)
        assert taxes.energy_contribution == 0.0
        assert taxes.energy_fund_eur_per_month == 0.0
    assert flanders.flanders_renewables == pytest.approx(0.01554)
    assert flanders.wallonia_renewables == 0.0
    assert flanders.region_connection_fee == 0.0
    assert wallonia.wallonia_renewables == pytest.approx(0.03)
    assert wallonia.flanders_renewables == 0.0
    assert wallonia.region_connection_fee == pytest.approx(0.00075)
    assert not wallonia.region_connection_fee_unavailable


# ---- what does not read is refused -------------------------------------------


def test_a_split_figure_is_put_together_or_refused() -> None:
    """The PDF's text splits words and figures. A price split in two is held
    between the words around it and reads whole; a table row with one cell too
    many is not read, so its area is missing and the live card refused."""
    split = _parse(TIERED, text=_swap(_text("tiered_1800"), "14,27", "14 ,2 7"))
    assert split.energy == _parse(TIERED).energy
    row = _swap(_text("tiered_1800"), "57,0969", "57,09 69")
    assert "fluvius_antwerpen" not in _parse(TIERED, text=row).dsos
    levy = _swap(_text("tiered_1800"), "1,554", "1,5 54")
    with pytest.raises(ExtractorError, match="levy row"):
        _parse(TIERED, text=levy)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("1,12 ", "0,112 ", "gives its price at"),
        ("1,12 ", "11,2 ", "gives its price at"),
        ("Belpex H", "Belpex 15", "no formula on Belpex H"),
        ("Tarief databeheer", "Tarief beheer", "not found"),
        ("Waals Gewest  \n Brussel", "Brussel  \n Waals Gewest", "not found"),
        ("Een jaarlijkse vergoeding", "Welkomstkorting 35 € Een", "discount"),
        ("vast  \n \nJouw", "vast groep  \n \nJouw", "not the one of"),
    ],
)
def test_a_changed_card_is_refused(old: str, new: str, reason: str) -> None:
    with pytest.raises(ExtractorError, match=reason):
        _parse(TIERED, text=_swap(_text("tiered_1800"), old, new))


def test_a_card_of_another_product_or_region_is_refused() -> None:
    with pytest.raises(ExtractorError, match="not the one of"):
        _parse(LAADPUNT, text=_text("fixed_injection_3y"))
    with pytest.raises(ExtractorError, match="not the one of"):
        _parse(TIERED, "wallonia", text=_text("tiered_1800"))
    with pytest.raises(ExtractorError, match="no 2027 card"):
        ev.parse_snapshot(
            TIERED, _text("tiered_1800"), "u", region="brussels", feed_in=""
        )


# ---- the green cost is paid once ---------------------------------------------


async def test_the_green_cost_is_paid_once_on_either_side_of_january() -> None:
    """December's card prints it beside the price, January's inside. A contract
    signed in December pays January's figure beside its own price, and one
    signed in January keeps the figure its price holds."""
    december = ev.parse_snapshot(
        TIERED,
        fixture_text("energyvision_tiered_1800_dec.pdf", layout=True),
        "u",
        region="flanders",
    )
    january = _parse(TIERED)

    async def taxes(signed: SupplierSnapshot, start: date, billed: date) -> Any:
        found, unread = await green_cost_beside(
            MagicMock(),
            MagicMock(),
            EXTRACTORS["energyvision"],
            TIERED,
            "flanders",
            MagicMock(),
            january,
            billed,
            start,
            signed,
        )
        assert unread is None
        return january.taxes if found is None else found

    assert isinstance(december.energy, SpotMonthlyRates)
    assert isinstance(january.energy, SpotMonthlyRates)
    assert december.energy.tier_rate is not None and january.energy.tier_rate
    old = await taxes(december, date(2026, 12, 1), date(2027, 1, 1))
    assert december.energy.tier_rate + old.flanders_renewables == pytest.approx(
        0.1272 + 0.01554
    )
    own = await taxes(january, date(2027, 1, 1), date(2027, 2, 1))
    assert january.energy.tier_rate + own.flanders_renewables == pytest.approx(0.1427)


@pytest.mark.parametrize("contract", [TIERED, DYNAMIC])
def test_a_typed_formula_keeps_the_green_cost(contract: str) -> None:
    """The card prints its formula without the cost and the settings show it
    with: typed off either, the base is the card's own."""
    card = resolve_volume_tier(_parse(contract), 3500.0)
    printed = _parse(contract).energy
    assert isinstance(printed, (SpotMonthlyRates, DynamicRates))
    for typed in (printed.base, printed.base + 0.01554):
        entry: Any = SimpleNamespace(data={"manual_energy_base": typed})
        leg = _manual_energy_leg(entry, card.energy, 0.0, 0.01554)
        assert isinstance(leg, (SpotMonthlyRates, DynamicRates))
        assert isinstance(card.energy, (SpotMonthlyRates, DynamicRates))
        assert leg.base == pytest.approx(card.energy.base)


# ---- finding the cards -------------------------------------------------------

FILES = "https://www.energyvision.be/sites/default/files/"
JANUARY = {
    "2026-12/EV-0127-GSDYN-nl.pdf": "dynamic",
    "2026-12/EV-0127-GS1800V-nl.pdf": "tiered_1800",
    "2026-12/EV-0127-GSVI3-nl.pdf": "fixed_injection_3y",
    "2026-12/EV-0127-GS3JV-fr.pdf": "fixed_3y_w",
    "2026-12/EV-0127-GS1800V-fr.pdf": "tiered_1800_w",
    "2026-12/EV-0127-INJDYN-nl.pdf": "feed_in_dynamic",
    "2026-12/EV-0127-INJVAR-nl.pdf": "feed_in_variable",
    "2026-12/EV-0127-INJV-NL.pdf": "feed_in_fixed",
    "2026-12/EV-0127-INJVAR-fr.pdf": "feed_in_variable_w",
}


class _Site:
    """EnergyVision's files as they stood on 31 December 2026, with what was
    read: a card's text by the reader asked for, anything else a 404."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.read: list[str] = []

    async def head(self, _session: Any, url: str, **_kw: Any) -> str:
        name = url.removeprefix(FILES)
        if name not in self.files:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return "Thu, 31 Dec 2026 11:28:00 GMT"

    async def plain(self, session: Any, url: str) -> str:
        await self.head(session, url)
        name = url.removeprefix(FILES)
        self.read.append(name)
        return _text(self.files[name])

    async def layout(self, session: Any, url: str) -> str:
        await self.head(session, url)
        name = url.removeprefix(FILES)
        self.read.append(name)
        return fixture_text(f"energyvision_{self.files[name]}.pdf", layout=True)


def _served(monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> _Site:
    site = _Site(files)
    monkeypatch.setattr(ev, "head_or_raise", site.head)
    monkeypatch.setattr(ev, "fetch_pdf_text", site.plain)
    monkeypatch.setattr(ev, "fetch_pdf_text_layout", site.layout)
    return site


@pytest.mark.parametrize(
    ("contract", "region", "card", "beside"),
    [
        (DYNAMIC, "flanders", "GSDYN-nl", "INJDYN-nl"),
        (TIERED, "flanders", "GS1800V-nl", "INJVAR-nl"),
        # Its language is in capitals.
        (VASTE_INJECTIE, "flanders", "GSVI3-nl", "INJV-NL"),
        # No "WAL-" in either name.
        (FIXED, "wallonia", "GS3JV-fr", "INJVAR-fr"),
        (TIERED, "wallonia", "GS1800V-fr", "INJVAR-fr"),
    ],
)
async def test_a_january_card_is_found_with_its_feed_in_card(
    monkeypatch: pytest.MonkeyPatch,
    freezer: Any,
    contract: str,
    region: str,
    card: str,
    beside: str,
) -> None:
    site = _served(monkeypatch, JANUARY)
    both = [f"2026-12/EV-0127-{card}.pdf", f"2026-12/EV-0127-{beside}.pdf"]
    freezer.move_to("2027-01-04 12:00:00+01:00")
    live = await ev.fetch(None, contract, region)  # type: ignore[arg-type]
    assert site.read == both
    assert live.valid_until == date(2027, 1, 31)
    assert live.injection is not None
    # Asked again as a past month's.
    freezer.move_to("2027-02-10 12:00:00+01:00")
    site.read.clear()
    past = await ev.fetch_for_month(None, contract, region, date(2027, 1, 1))  # type: ignore[arg-type]
    assert site.read == both
    assert past == live


async def test_december_and_january_read_side_by_side(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """January's cards were up on 31 December, while December's was sold."""
    december = "2026-12/EV-1226-GS1800V-nl.pdf"
    site = _served(monkeypatch, {**JANUARY, december: "tiered_1800_dec"})
    freezer.move_to("2026-12-31 23:00:00+01:00")
    old = await ev.fetch(None, TIERED, "flanders")  # type: ignore[arg-type]
    assert site.read == [december]
    assert old.publication_label == "december 2026"
    assert not old.taxes.renewables_signed
    freezer.move_to("2027-01-01 00:30:00+01:00")
    new = await ev.fetch(None, TIERED, "flanders")  # type: ignore[arg-type]
    assert new.publication_label == "januari 2027"


async def test_a_missing_feed_in_card_reads_as_a_card_missing(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    freezer.move_to("2027-01-04 12:00:00+01:00")
    _served(monkeypatch, {k: v for k, v in JANUARY.items() if "INJVAR-nl" not in k})
    with pytest.raises(ExtractorError, match="no feed-in card INJVAR") as caught:
        await ev.fetch(None, TIERED, "flanders")  # type: ignore[arg-type]
    assert is_missing_card_error(str(caught.value))


async def test_a_card_filed_under_its_reissue_alone_is_read(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """The archive answers a row for the uploads it read and no other, so one
    read off "_0" was told its card was not there. The probe took that upload
    all along."""
    freezer.move_to("2027-01-04 12:00:00+01:00")
    names = ("2026-12/EV-0127-GS1800V-nl", "2026-12/EV-0127-INJVAR-nl")
    reissued = [f"{name}_0.pdf" for name in names]
    site = _served(
        monkeypatch,
        {new: JANUARY[f"{old}.pdf"] for old, new in zip(names, reissued, strict=True)},
    )
    live = await ev.fetch(None, TIERED, "flanders")  # type: ignore[arg-type]
    assert site.read == reissued
    key = await ev.probe(None, TIERED, "flanders")  # type: ignore[arg-type]
    assert key is not None
    assert all(f"{FILES}{name} " in key for name in reissued)
    freezer.move_to("2027-02-10 12:00:00+01:00")
    past = await ev.fetch_for_month(None, TIERED, "flanders", date(2027, 1, 1))  # type: ignore[arg-type]
    assert past == live


async def test_the_probe_follows_the_feed_in_card_too(
    monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    freezer.move_to("2027-01-04 12:00:00+01:00")
    site = _served(monkeypatch, dict(JANUARY))
    keys = [await ev.probe(None, TIERED, "flanders")]  # type: ignore[arg-type]
    site.files["2026-12/EV-0127-INJVAR-nl_0.pdf"] = "feed_in_variable"
    keys.append(await ev.probe(None, TIERED, "flanders"))  # type: ignore[arg-type]
    stamp = "Thu, 31 Dec 2026 11:28:00 GMT"
    card = f"{FILES}2026-12/EV-0127-GS1800V-nl.pdf {stamp}"
    assert keys == [
        f"{card} {FILES}2026-12/EV-0127-INJVAR-nl.pdf {stamp}",
        f"{card} {FILES}2026-12/EV-0127-INJVAR-nl_0.pdf {stamp}",
    ]


def test_a_later_version_of_a_walloon_card_is_found_under_its_new_name() -> None:
    """The listing's script knows the product as "GS1800V-WAL", which the
    names of January 2027 no longer hold."""
    paths = {
        1: "/sites/default/files/2026-12/EV-0127-GS1800V-fr.pdf",
        2: "/sites/default/files/2027-01/EV-0127-GS1800V-fr-2_1201.pdf",
        3: "/sites/default/files/2027-01/EV-0127-GS1800V-nl-2_1401.pdf",
    }
    contract = ev._CONTRACTS_BY_ID[TIERED]
    names = idx.indexed_as(contract, contract.cards["wallonia"])
    assert names is not None
    index, month = idx.build_index(paths), date(2027, 1, 1)
    assert idx.later_version(index, *names, month, date(2027, 1, 11)) is None
    later = idx.later_version(index, *names, month, date(2027, 1, 12))
    assert later is not None and later.path == paths[2]
