"""The green cost of a contract signed before or after it moved into the price.

From January 2027 the supply card holds the green certificates and the
cogeneration in its price and prints the amount, which is taken out of the rate
and billed beside it. A contract of 2026 has them outside its price and pays
what the running card prints, one of 2027 pays the figure of its own.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from custom_components.be_electricity_prices.cohort_green import green_cost_beside
from custom_components.be_electricity_prices.const import REGION_FLANDERS
from custom_components.be_electricity_prices.providers import (
    EXTRACTORS,
    ebem,
    energyknights,
    frank,
    octaplus,
)
from custom_components.be_electricity_prices.providers.base import SupplierSnapshot
from tests import fixture_text, make_entry

pytestmark = pytest.mark.timeout(180)


def _text(name: str) -> str:
    return fixture_text(name, layout=True)


@pytest.mark.parametrize("signed", ["2026-08-01", "2027-01-01"])
@pytest.mark.parametrize(
    ("contract", "before", "after"),
    [
        (
            "frank_dynamic",
            lambda: frank.parse_snapshot(
                _text("frank_dynamic_aug.pdf"), "test://", "frank_dynamic"
            ),
            lambda: frank.parse_snapshot(
                _text("frank_dynamic_2027-01.pdf"),
                "test://",
                "frank_dynamic",
                "januari 2027",
            ),
        ),
        (
            "ebem_variable",
            lambda: ebem.parse_snapshot(
                "ebem_variable",
                _text("ebem_variable_2026-05.pdf"),
                "test://",
                "2026-05",
            ),
            lambda: ebem.parse_snapshot(
                "ebem_variable",
                _text("ebem_groen_variabel_2027-01.pdf"),
                "test://",
                "2027-01",
                _text("ebem_injectie_2027-01.pdf"),
            ),
        ),
        (
            "energyknights_essentia",
            lambda: energyknights.parse_snapshot(
                "energyknights_essentia",
                _text("energyknights_essentia_aug.pdf"),
                "test://",
            ),
            lambda: energyknights.parse_snapshot(
                "energyknights_essentia",
                _text("energyknights_essentia_2027-01.pdf"),
                "test://",
                None,
                _text("energyknights_essentia_injection_2027-01.pdf"),
            ),
        ),
        (
            "octaplus_dynamic",
            lambda: octaplus.parse_snapshot(
                "octaplus_dynamic",
                fixture_text("octaplus_dynamic_v_nov_reissue.pdf", aligned=True),
                REGION_FLANDERS,
            ),
            lambda: octaplus.parse_snapshot(
                "octaplus_dynamic",
                fixture_text("octaplus_dynamic_v_2027-01.pdf"),
                REGION_FLANDERS,
            ),
        ),
    ],
    ids=["frank", "ebem", "energyknights", "octaplus"],
)
async def test_a_signed_contract_pays_the_green_costs_once(
    hass: Any,
    contract: str,
    before: Callable[[], SupplierSnapshot],
    after: Callable[[], SupplierSnapshot],
    signed: str,
) -> None:
    """Billed in April on a card printing 0,5 c€/kWh more."""
    january = after()
    green = january.taxes.flanders_renewables
    assert green > 0 and january.taxes.renewables_signed
    later = replace(
        january, taxes=replace(january.taxes, flanders_renewables=green + 0.005)
    )
    start = date.fromisoformat(signed)
    signing = january if start.year == 2027 else before()
    supplier = contract.partition("_")[0]
    taxes, unread = await green_cost_beside(
        hass,
        None,  # type: ignore[arg-type]
        EXTRACTORS[supplier],
        contract,
        REGION_FLANDERS,
        make_entry(supplier=supplier, contract=contract),
        later,
        date(2027, 4, 1),
        start,
        signing,
    )
    assert unread is None
    if start.year == 2027:
        assert taxes is not None
        assert taxes.flanders_renewables == pytest.approx(green)
    else:
        assert taxes is None
