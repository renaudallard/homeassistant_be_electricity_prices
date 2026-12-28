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
    "bolt": "bolt_fix",
    "frank": "frank_dynamic",
    "luminus": "luminus_comfy",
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
