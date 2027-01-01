"""What the live check compares one supplier's archived cards with another's on."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.be_electricity_prices.providers._parse import (
    parse_vreg_network_ceiling,
)
from tests import FLUVIUS_CEILINGS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import archive_cards  # type: ignore[import-not-found]
import live_check as lc  # type: ignore[import-not-found]

_CONTRACTS = {
    "belvus": "belvus_flex_online",
    "bolt": "bolt_fix",
    "elegant": "elegant_flex",
    "frank": "frank_dynamic",
    "luminus": "luminus_comfy",
}
# Fluvius Antwerpen on the cards of January 2026: Elegant's, Frank's and
# Luminus's, and Belvus's, which print the table of 2025.
_ANTWERPEN = {
    "distribution_single": 0.0535,
    "distribution_exclusive_night": 0.0481,
    "capacity_eur_per_kw_year": 52.37,
    "data_management_per_year": 18.92,
}
_ANTWERPEN_2025 = {
    "distribution_single": 0.0599,
    "distribution_exclusive_night": 0.0498,
    "capacity_eur_per_kw_year": 53.26,
    "data_management_per_year": 18.56,
}


@pytest.fixture(autouse=True)
def _script(monkeypatch: pytest.MonkeyPatch) -> None:
    """The script as it runs, its providers bound and no row recorded yet."""
    monkeypatch.setattr(lc, "CHECKS", [])
    monkeypatch.setattr(lc, "_VAT_RATES", None)
    monkeypatch.setattr(lc, "_parse_vreg_ceiling", parse_vreg_network_ceiling)
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {c: SimpleNamespace(professional=False) for c in _CONTRACTS.values()},
    )


def _row(archive: Path, supplier: str, month: str, card: dict[str, Any]) -> None:
    """File ``card`` as the supplier's Flemish row of ``month``."""
    path = archive / "cards" / supplier / _CONTRACTS[supplier] / "flanders"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{month}.json").write_text(json.dumps(card), encoding="utf-8")


def test_the_ceiling_is_read_off_a_text_with_half_a_surrogate_pair(
    tmp_path: Path,
) -> None:
    """The archive stores a text as pypdf read it, half a surrogate pair
    included, and one such card ended the check for every other."""
    french = "Un tarif maximal de {} €/kWh (hors gestion des données) s’applique"
    printed = {
        "bolt": f"\ud83d {french.format('0,2035480')}",
        "frank": "* Voor digitale meters geldt een maximumtarief van 0,3472738 EUR/kWh",
        "luminus": french.format("0,3472738"),
    }
    for supplier, text in printed.items():
        stored = archive_cards._write_text(tmp_path, "2026-12", text)
        _row(tmp_path, supplier, "2026-12", {"_sources": [{"text": stored}]})
    lc._check_vreg_ceiling_consensus(tmp_path, FLUVIUS_CEILINGS, date(2026, 12, 28))
    assert [c.label for c in lc.CHECKS] == ["bolt/VREG ceiling disagrees for 2026-12"]


def _january(archive: Path, belvus_year: int | None, **figures: float) -> list[str]:
    """What the check reports on 28 January 2026 with Belvus's card naming
    ``belvus_year`` as its network's and Luminus's printing ``figures``."""

    def card(printed: dict[str, float], year: int | None = None) -> dict[str, Any]:
        return {
            "taxes": {"vat_rate": 0.0},
            "dsos": {"fluvius_antwerpen": printed},
            "network_year": year,
        }

    for supplier in ("elegant", "frank"):
        _row(archive, supplier, "2026-01", card(_ANTWERPEN))
    _row(archive, "luminus", "2026-01", card(_ANTWERPEN | figures))
    _row(archive, "belvus", "2026-01", card(_ANTWERPEN_2025, belvus_year))
    lc._check_network_consensus(archive, date(2026, 1, 28))
    return [c.label for c in lc.CHECKS]


def test_a_card_naming_another_year_s_network_does_not_fail(tmp_path: Path) -> None:
    """Belvus's cards of January to April are billed their network off
    Fluvius's sheet of the year, and every figure of the table they print
    failed the check."""
    assert _january(tmp_path, 2025) == []


def test_a_card_naming_another_year_s_network_does_not_vote(tmp_path: Path) -> None:
    """Another supplier's card with a rate of that table is billed it as
    printed. Belvus's vote made it a tie, which the check does not report."""
    assert _january(tmp_path, 2025, distribution_single=0.0599) == [
        "luminus/fluvius_antwerpen distribution_single 0.0599 disagrees for 2026-01"
    ]


@pytest.mark.parametrize("named", [None, 2026])
def test_a_card_on_its_own_year_s_network_is_held_to_the_fleet(
    tmp_path: Path, named: int | None
) -> None:
    assert _january(tmp_path, named) == [
        f"belvus/fluvius_antwerpen {field} {printed} disagrees for 2026-01"
        for field, printed in sorted(_ANTWERPEN_2025.items())
    ]


@pytest.mark.parametrize(
    ("supplier", "excise"),
    [("ebem", 0.044732), ("energyvision", 0.04473), ("octaplus", 0.044732)],
)
def test_the_excise_of_2026_is_allowed_on_january_s_cards_alone(
    supplier: str, excise: float
) -> None:
    """EBEM's, EnergyVision's and OCTA+'s cards of January 2027 still print it. On
    February's it is news again."""
    assert lc._tax_block_allowance(supplier, excise, 0.0, "2027-01") is not None
    assert lc._tax_block_allowance(supplier, excise, 0.0, "2027-02") is None


def test_only_the_energyvision_products_that_state_their_vat_are_held_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its cards of January 2027 say "incl. btw" and no rate, but for two."""
    stating = "energyvision_laadpunt", "energyvision_goedkope_groene_stroom"
    silent = "energyvision_dynamic", "energyvision_tiered_1800"
    monkeypatch.setattr(
        lc,
        "_CONTRACTS_BY_ID",
        {c: SimpleNamespace(professional=False) for c in (*stating, *silent)},
    )
    card = SimpleNamespace(
        publication_label="2027-01", taxes=SimpleNamespace(card_vat_rate=None)
    )
    for contract in (*stating, *silent):
        lc._expect_vat_stated(
            f"energyvision/{contract}/flanders", contract, "flanders", card
        )
    assert [(c.label.split("/")[1], c.ok) for c in lc.CHECKS] == [
        (contract, False) for contract in stating
    ]


def test_every_entry_that_states_its_vat_names_something() -> None:
    """A name nothing is filed under would hold no card to it."""
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    contracts = {c.id for e in EXTRACTORS.values() for c in e.contracts}
    assert set(EXTRACTORS) | contracts >= lc._STATES_VAT


@pytest.mark.parametrize(
    ("printed", "agrees"),
    [("0,3599", True), ("0,3598700", True), ("0,3598", False), ("0,36", False)],
)
def test_a_ceiling_rounded_to_four_decimals_agrees_with_the_sheet(
    tmp_path: Path, printed: str, agrees: bool
) -> None:
    """Frank's cards of January 2027 print 0,3599 where the sheet gives 0,35987
    with VAT and Luminus prints 0,3598700."""
    sentence = "Voor digitale meters geldt een maximumtarief van {} EUR/kWh"
    for supplier, figure in (("frank", printed), ("luminus", "0,3598700")):
        stored = archive_cards._write_text(tmp_path, "2027-01", sentence.format(figure))
        _row(tmp_path, supplier, "2027-01", {"_sources": [{"text": stored}]})
    lc._check_vreg_ceiling_consensus(
        tmp_path, {2027: 0.35987 / 1.06}, date(2027, 1, 28)
    )
    assert [c.label for c in lc.CHECKS] == (
        [] if agrees else ["frank/VREG ceiling disagrees for 2027-01"]
    )
