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

"""What a contract left early still owes of its standing charge: the clause as
each supplier's card words it, and the bill of a contract left under it."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices import energy_meters, ytd_cost
from custom_components.be_electricity_prices.compare_inputs import _QuoteEntry
from custom_components.be_electricity_prices.contract_periods import (
    previous_periods,
)
from custom_components.be_electricity_prices.coordinator import BePricesCoordinator
from custom_components.be_electricity_prices.fees import minimum_fee_share
from custom_components.be_electricity_prices.flow_switch import (
    _asks_renewed,
    _record_switch,
    _remove_last_switch,
)
from custom_components.be_electricity_prices.providers import (
    belvus,
    bolt,
    dots,
    elegant,
    eneco,
    energiebe,
    energyknights,
    frank,
    luminus,
    mega,
    octaplus,
    totalenergies,
)
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.providers.base import (
    MinimumFee,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.signing_month import customer_since
from custom_components.be_electricity_prices.snapshot_codec import (
    _snapshot_from_dict,
    _snapshot_to_dict,
)
from custom_components.be_electricity_prices.snapshot_resolve import (
    _resolve_snapshot,
)
from custom_components.be_electricity_prices.snapshot_store import _monthly_snapshots
from tests import (
    FIXTURES,
    fixture_text,
    make_entry,
    make_snapshot,
    make_stub_extractor,
)
from tests.test_options_flow import _shown_values

# A contract's own six months, those of a new customer, and so on.
SIX_MONTHS = MinimumFee(months=6)
NEW_SIX_MONTHS = MinimumFee(months=6, new_customer=True)
OWN_YEAR = MinimumFee(months=12, on_change=True)
FIRST_YEAR = MinimumFee(months=12, new_customer=True)
EACH_YEAR = MinimumFee(months=12, each_year=True, on_change=True)

# Each supplier's own builder on one of its cards.
_READ: dict[str, Callable[[str, str, str], SupplierSnapshot]] = {
    "belvus": lambda contract, card, _: belvus.parse_snapshot(
        contract, fixture_text(card)
    ),
    "bolt": lambda contract, card, region: bolt.parse_snapshot(
        contract, fixture_text(card, layout=True), region
    ),
    "dots": lambda contract, card, _: dots.parse_snapshot(
        contract, fixture_text(card, aligned=True)
    ),
    "elegant": lambda contract, card, _: elegant.parse_snapshot(
        contract, fixture_text(card, layout=True)
    ),
    "eneco": lambda contract, card, region: eneco.parse_snapshot(
        fixture_text(card), contract, "t://", region
    ),
    "energiebe": lambda contract, card, _: energiebe.parse_snapshot(
        fixture_text(card, layout=True), "t://", contract, plain=fixture_text(card)
    ),
    "energyknights": lambda contract, card, _: energyknights.parse_snapshot(
        contract, fixture_text(card, layout=True), "t://"
    ),
    "frank": lambda contract, card, _: frank.parse_snapshot(
        fixture_text(card, layout=True), "t://", contract
    ),
    "luminus": lambda contract, card, region: luminus.parse_snapshot(
        contract, fixture_text(card), region
    ),
    "mega": lambda contract, card, region: mega.parse_snapshot(
        contract, fixture_text(card), region
    ),
    "octaplus": lambda contract, card, region: octaplus.parse_snapshot(
        contract, fixture_text(card, aligned=True), region
    ),
    "totalenergies": lambda contract, card, region: totalenergies.parse_snapshot(
        contract, fixture_text(card, layout=True), region
    ),
}


@pytest.mark.parametrize(
    ("contract", "card", "region", "owed"),
    [
        (
            "belvus_flex_online",
            "belvus_flex_online_2026-08",
            "flanders",
            NEW_SIX_MONTHS,
        ),
        ("belvus_flex_online", "belvus_flex_online_2026-11", "flanders", SIX_MONTHS),
        ("bolt_fix", "bolt_fix", "wallonia", FIRST_YEAR),
        ("bolt_plenty_fix", "bolt_plenty_fix_oct", "flanders", FIRST_YEAR),
        ("bolt_pro_fix", "bolt_pro_fix", "wallonia", FIRST_YEAR),
        ("bolt_variable", "bolt_variable", "wallonia", None),
        ("dots_dynamic", "dots_dynamic_2026-11", "flanders", SIX_MONTHS),
        ("elegant_flex", "elegant_flex_2026-10", "flanders", SIX_MONTHS),
        ("elegant_zeker_vast", "elegant_zeker_vast_2026-10", "flanders", OWN_YEAR),
        # Eneco's own sentence, "integraal verschuldigd vanaf levering", is the
        # same on every product.
        ("power_fix", "eneco_fix", "flanders", FIRST_YEAR),
        ("power_flex", "eneco_flex", "wallonia", NEW_SIX_MONTHS),
        ("power_dynamic", "eneco_dyn", "wallonia", NEW_SIX_MONTHS),
        ("energiebe_dynamic", "energiebe_dynamic_jul", "flanders", NEW_SIX_MONTHS),
        # One file with the professional card, whose clause is for a year.
        ("energiebe_dynamic", "energiebe_dynamic_oct", "flanders", NEW_SIX_MONTHS),
        ("energiebe_variable", "energiebe_variable_dec", "flanders", NEW_SIX_MONTHS),
        ("energiebe_fixed", "energiebe_fixed_nov", "flanders", FIRST_YEAR),
        (
            "energyknights_agilior",
            "energyknights_agilior_aug",
            "flanders",
            SIX_MONTHS,
        ),
        ("frank_dynamic_hv", "frank_dynamic_hv_jun", "flanders", NEW_SIX_MONTHS),
        ("frank_variable_plus", "frank_variable_plus_nov", "flanders", NEW_SIX_MONTHS),
        ("frank_dynamic", "frank_dynamic_aug", "flanders", None),
        ("luminus_comfy", "luminus_comfy_w", "wallonia", FIRST_YEAR),
        ("luminus_comfyflex", "luminus_comfyflex_v", "flanders", NEW_SIX_MONTHS),
        ("luminus_dynamic", "luminus_dynamic_w", "wallonia", NEW_SIX_MONTHS),
        ("mega_cosy_fixed", "mega_cosy_fixed_w_2025-11", "wallonia", EACH_YEAR),
        ("mega_pro_dynamic", "mega_pro_dynamic_w", "wallonia", EACH_YEAR),
        ("mega_cosy_flex", "mega_cosy_flex_v_2026-10", "flanders", SIX_MONTHS),
        # Up to March 2025 "a compter du debut de la fourniture" alone.
        ("mega_smart_flex", "mega_smart_flex_b_2024-01", "brussels", NEW_SIX_MONTHS),
        ("octaplus_fixed", "octaplus_fixed_w", "wallonia", EACH_YEAR),
        ("octaplus_dynamic", "octaplus_dynamic_w", "wallonia", SIX_MONTHS),
        (
            "totalenergies_mycomfort_fixed",
            "totalenergies_mycomfort_fixed_w",
            "wallonia",
            FIRST_YEAR,
        ),
        (
            "totalenergies_mycomfort",
            "totalenergies_mycomfort_v_2026-12",
            "flanders",
            NEW_SIX_MONTHS,
        ),
        # The Dutch card says "door de Klant 6 maanden na de aanvang".
        (
            "totalenergies_mycomfort",
            "totalenergies_mycomfort_w_2026-10_nl",
            "wallonia",
            NEW_SIX_MONTHS,
        ),
        # "Indien de Klant zijn leveringscontract van elektriciteit opzegt
        # binnen de eerste 6 maanden na de aanvang van de levering"
        (
            "totalenergies_mydynamic",
            "totalenergies_mydynamic_b_2026-12_nl",
            "brussels",
            NEW_SIX_MONTHS,
        ),
        # "door de Klant zes maanden na de start", the variable cards' clause on
        # a fixed one: its French edition says the first year.
        (
            "totalenergies_mycomfort_smart_fixed",
            "totalenergies_mycomfort_smart_fixed_b_2026-12_nl",
            "brussels",
            NEW_SIX_MONTHS,
        ),
        (
            "totalenergies_mycomfort_smart_fixed",
            "totalenergies_mycomfort_smart_fixed_v_2026-12_nl",
            "flanders",
            FIRST_YEAR,
        ),
        # Its clause breaks over two lines.
        (
            "totalenergies_pro_procomfort",
            "totalenergies_pro_procomfort_v_2026-11",
            "flanders",
            NEW_SIX_MONTHS,
        ),
        (
            "totalenergies_pro_procomfort_fixed",
            "totalenergies_pro_procomfort_fixed_w_2026-06_nl",
            "wallonia",
            FIRST_YEAR,
        ),
    ],
)
def test_a_card_says_what_who_leaves_early_owes(
    contract: str, card: str, region: str, owed: MinimumFee | None
) -> None:
    snap = _READ[card.split("_")[0]](contract, f"{card}.pdf", region)
    assert snap.minimum_fee == owed


def test_a_stored_card_keeps_its_clause() -> None:
    now = datetime(2026, 12, 25, tzinfo=UTC)
    for owed in (EACH_YEAR, FIRST_YEAR, OWN_YEAR, SIX_MONTHS, None):
        card = make_snapshot(minimum_fee=owed)
        row = json.loads(json.dumps(_snapshot_to_dict(card, now)))
        assert _snapshot_from_dict(row).minimum_fee == owed
    # A row written before the clause was read states none.
    del row["minimum_fee"]
    assert _snapshot_from_dict(row).minimum_fee is None


def _held(
    supplier: str = "luminus", contract: str = "luminus_comfy", **facts: Any
) -> dict[str, Any]:
    return dict(make_entry(supplier=supplier, contract=contract, **facts).data)


def _left(
    held: dict[str, Any],
    on: str,
    to: str = "eneco",
    today: date | None = None,
    contract: str = "other",
) -> tuple[ConfigEntry, date]:
    """The contract ``held`` as an entry that left it for ``to`` prices it, and
    the last day it is billed."""
    until = date.fromisoformat(on)
    data = {**_record_switch(held, until), "supplier": to, "contract": contract}
    *_, period = previous_periods(
        data, date(until.year, 1, 1), today or until + timedelta(days=30)
    )
    return cast(ConfigEntry, _QuoteEntry(data=period.data)), period.end


def _card(
    owed: MinimumFee | None,
    supplier: str = "luminus",
    contract: str = "luminus_comfy",
    **card: Any,
) -> SupplierSnapshot:
    return make_snapshot(
        supplier=supplier,
        contract=contract,
        energy=FixedRates(single=0.25, yearly_fixed_fee=73.0),
        minimum_fee=owed,
        **card,
    )


@pytest.mark.parametrize(
    ("owed", "start", "left", "share"),
    [
        # 61 days of six months, of the first year and of a contract year.
        (SIX_MONTHS, "2026-03-01", "2026-05-01", 6 / 12 - 61 / 365),
        (FIRST_YEAR, "2026-03-01", "2026-05-01", 1 - 61 / 365),
        (EACH_YEAR, "2026-03-01", "2026-05-01", 1 - 61 / 365),
        # The term's last day, and the day before it. March to August are 184
        # days, more than half a year.
        (SIX_MONTHS, "2026-03-01", "2026-09-01", 0.0),
        (SIX_MONTHS, "2026-03-01", "2026-08-31", 0.0),
        (SIX_MONTHS, "2025-11-15", "2026-05-15", 0.0),
        (SIX_MONTHS, "2025-11-15", "2026-05-14", 6 / 12 - 180 / 365),
        (FIRST_YEAR, "2025-03-01", "2026-03-01", 0.0),
        (FIRST_YEAR, "2025-03-01", "2026-02-28", 1 / 365),
        # Past it, unless every contract year begun is owed.
        (FIRST_YEAR, "2025-03-01", "2026-05-01", 0.0),
        (EACH_YEAR, "2025-03-01", "2026-05-01", 1 - 61 / 365),
        (EACH_YEAR, "2025-03-01", "2026-03-01", 0.0),
        (EACH_YEAR, "2021-07-01", "2026-06-01", 30 / 365),
        # With no start date to count from, or one after it was left.
        (SIX_MONTHS, None, "2026-05-01", 0.0),
        (EACH_YEAR, None, "2026-05-01", 0.0),
        (SIX_MONTHS, "2026-06-01", "2026-05-01", 0.0),
        (EACH_YEAR, "2026-06-01", "2026-05-01", 0.0),
        # Contract years from 29 February count from 1 March in the others.
        (EACH_YEAR, "2024-02-29", "2026-02-28", 1 / 365),
        (EACH_YEAR, "2024-02-29", "2026-03-01", 0.0),
        (EACH_YEAR, "2024-02-29", "2026-03-02", 1 - 1 / 365),
    ],
)
def test_a_contract_left_early_owes_the_rest_of_its_term(
    owed: MinimumFee, start: str | None, left: str, share: float
) -> None:
    entry, end = _left(_held(contract_start_date=start), left)
    got = minimum_fee_share(entry, end, _card(owed))
    assert got == pytest.approx(share, abs=1e-12)
    # Nothing on a card that bills its charge by the day.
    assert minimum_fee_share(entry, end, _card(None)) == 0.0


def test_the_days_of_a_leap_year_count_as_they_are_billed() -> None:
    """Billed a 366th of its fee a day in 2028, a professional contract left on
    1 March owes what its days left of the contract year begun in September."""
    held = _held("mega", "mega_pro_smart_fixed", contract_start_date="2026-09-01")
    entry, end = _left(held, "2028-03-01")
    ran = 122 / 365 + 60 / 366
    share = minimum_fee_share(
        entry, end, _card(EACH_YEAR, "mega", "mega_pro_smart_fixed")
    )
    assert share == pytest.approx(1 - ran, abs=1e-12)


def test_a_contract_still_held_owes_nothing_yet() -> None:
    """A switch recorded ahead of its day ends no contract before it comes."""
    held = _held(contract_start_date="2026-03-01")
    entry, end = _left(held, "2026-05-01", today=date(2026, 4, 20))
    assert end == date(2026, 4, 20)
    assert minimum_fee_share(entry, end, _card(SIX_MONTHS)) == 0.0
    # And the entry's own contract was left by nobody.
    own = cast(ConfigEntry, _QuoteEntry(data=held))
    assert minimum_fee_share(own, end, _card(SIX_MONTHS)) == 0.0


@pytest.mark.parametrize(
    ("owed", "to", "share"),
    [
        # Another product of the supplier, where the card does not name it.
        (SIX_MONTHS, "luminus", 0.0),
        (FIRST_YEAR, "luminus", 0.0),
        # Elegant's Zeker & Vast: "eveneens verschuldigd indien de Klant een
        # nieuwe overeenkomst aangaat bij Elegant".
        (OWN_YEAR, "luminus", 1 - 61 / 365),
        # OCTA+'s fixed cards: "Si vous changez de tarif ou
        # si votre contrat est resilie en cours d'annee, vous serez redevable de
        # l'integralite de la redevance fixe pour l'annee entamee".
        (EACH_YEAR, "luminus", 1 - 61 / 365),
        # The social tariff ends no contract with the supplier that supplies it.
        (SIX_MONTHS, "social_luminus", 0.0),
        (EACH_YEAR, "social_luminus", 0.0),
        # The network operator's or another supplier's is one left.
        (SIX_MONTHS, "social_other", 6 / 12 - 61 / 365),
        (EACH_YEAR, "social_engie", 1 - 61 / 365),
    ],
)
def test_what_is_owed_depends_on_whom_it_was_left_for(
    owed: MinimumFee, to: str, share: float
) -> None:
    supplier = to.split("_")[0]
    held = _held(contract_start_date="2026-03-01")
    entry, end = _left(held, "2026-05-01", supplier, contract=to)
    got = minimum_fee_share(entry, end, _resolve_snapshot(entry, _card(owed)))
    assert got == pytest.approx(share, abs=1e-12)


@pytest.mark.parametrize("closed", [False, True])
def test_a_customer_counts_from_its_first_contract_with_the_supplier(
    closed: bool,
) -> None:
    """Moved from Comfy, held since 2024, to Comfy+ and to ComfyFlex within the
    last months, then to another supplier: a customer for two years owes none
    of a first year. Its own contract year is another matter. ``closed`` has
    the last switch fall in a later year than the others, which the entry then
    keeps only for what they decide."""
    held = _held(contract_start_date="2024-02-01")
    first, second, left = (
        ("2026-10-01", "2026-12-01", "2027-02-01")
        if closed
        else ("2026-02-01", "2026-04-01", "2026-06-01")
    )
    for on, contract in ((first, "luminus_comfy_plus"), (second, "luminus_comfyflex")):
        held = _record_switch(held, date.fromisoformat(on))
        held["contract"] = contract
    entry, end = _left(held, left)
    assert entry.data["contract"] == "luminus_comfyflex"
    assert customer_since(entry) == date(2024, 2, 1)
    flex = "luminus_comfyflex"
    assert minimum_fee_share(entry, end, _card(FIRST_YEAR, contract=flex)) == 0.0
    ran = (end - date.fromisoformat(second)).days + 1
    for own in (EACH_YEAR, OWN_YEAR):
        owed = minimum_fee_share(entry, end, _card(own, contract=flex))
        assert owed == pytest.approx(1 - ran / 365, abs=1e-12)
    # A break in between makes the household a new customer again.
    held["contract_start_date"] = (
        date.fromisoformat(second) + timedelta(days=5)
    ).isoformat()
    entry, end = _left(held, left)
    share = minimum_fee_share(entry, end, _card(FIRST_YEAR, contract=flex))
    assert share == pytest.approx(1 - (ran - 5) / 365, abs=1e-12)


@pytest.mark.parametrize(
    ("supplied_by", "over_new_year", "since"),
    [
        ("luminus", False, "2023-06-01"),
        ("luminus", True, "2023-06-01"),
        # Another supplier's, after which Luminus has a new customer.
        ("engie", False, "2026-06-01"),
        ("other", False, "2026-06-01"),
    ],
)
def test_a_spell_on_the_social_tariff_makes_no_new_customer(
    supplied_by: str, over_new_year: bool, since: str
) -> None:
    """Supplied by Luminus since 2023, on the social tariff it supplies for a
    while and back on Comfy: no first year is owed. The product was taken anew,
    so its own term is."""
    held = _held(contract="luminus_basicflex", contract_start_date="2023-06-01")
    # Two contracts before the spell, both behind the last one.
    held = {**_record_switch(held, date(2026, 2, 1)), "contract": "luminus_comfy"}
    social, back, left = (
        ("2026-10-01", "2027-02-01", "2027-04-01")
        if over_new_year
        else ("2026-03-01", "2026-06-01", "2026-08-01")
    )
    spell = {**_record_switch(held, date.fromisoformat(social))}
    spell |= {"supplier": "social", "contract": f"social_{supplied_by}"}
    held = {**_record_switch(spell, date.fromisoformat(back))}
    held |= {"supplier": "luminus", "contract": "luminus_comfy"}
    # The law bills a contract signed from 2027 by the day: not this one.
    held["tariff_card_date"] = "2026-06-01"
    entry, end = _left(held, left)
    assert customer_since(entry) == date.fromisoformat(since)
    ran = (end - date.fromisoformat(back)).days + 1
    owed = 0.0 if since == "2023-06-01" else 1 - ran / 365
    share = minimum_fee_share(entry, end, _card(FIRST_YEAR))
    assert share == pytest.approx(owed, abs=1e-12)
    share = minimum_fee_share(entry, end, _card(OWN_YEAR))
    assert share == pytest.approx(1 - ran / 365, abs=1e-12)


@pytest.mark.parametrize(("supplied_by", "owes"), [("luminus", False), ("engie", True)])
def test_who_comes_from_its_supplier_s_social_tariff_is_no_new_customer(
    supplied_by: str, owes: bool
) -> None:
    """Protected until June, and on Comfy from then."""
    held = _held("social", f"social_{supplied_by}", contract_start_date="2020-06-01")
    held = _record_switch(held, date(2026, 6, 1))
    held |= {"supplier": "luminus", "contract": "luminus_comfy"}
    entry, end = _left(held, "2026-09-01")
    share = minimum_fee_share(entry, end, _card(FIRST_YEAR))
    assert share == pytest.approx(1 - 92 / 365 if owes else 0.0, abs=1e-12)


@pytest.mark.parametrize(
    ("signed", "left", "since"),
    [
        # Within its twelve months: "ongeacht enige vaste vergoeding die
        # verschuldigd is op grond van deze nieuwe overeenkomst".
        (("2026-01-01", "2026-05-01"), "2026-08-01", "2026-05-01"),
        (("2025-05-02", "2026-05-01"), "2026-08-01", "2026-05-01"),
        (("2025-11-01", "2026-02-01", "2026-06-01"), "2026-08-01", "2026-06-01"),
        # On an anniversary it is a renewal of the same.
        (("2025-05-01", "2026-05-01"), "2026-08-01", None),
        (("2025-05-01", "2026-06-01"), "2026-08-01", None),
        # One across the new year from its anniversary.
        (("2024-12-20", "2026-01-05"), "2026-08-01", None),
        (("2025-01-10", "2026-12-20"), "2027-03-01", None),
        (("2023-05-20", "2026-05-01"), "2026-08-01", None),
        (("2024-02-29", "2026-03-01"), "2026-08-01", None),
        # Its end date is each anniversary: signed at another time it is new.
        (("2025-01-01", "2026-01-01", "2026-05-01"), "2026-08-01", "2026-05-01"),
        (("2025-05-01", "2026-06-02"), "2026-08-01", "2026-06-02"),
        (("2024-11-01", "2026-02-01", "2026-06-01"), "2026-08-01", "2026-06-01"),
        # The one after it has anniversaries of its own.
        (("2024-01-01", "2025-05-01", "2026-05-01"), "2026-08-01", None),
        (("2024-01-01", "2025-05-01", "2026-01-01"), "2026-08-01", "2026-01-01"),
    ],
)
def test_the_same_product_signed_again_early_begins_its_own_term(
    signed: tuple[str, ...], left: str, since: str | None
) -> None:
    """Elegant's Zeker & Vast counts its twelve months from each contract."""
    held = _held(contract_start_date=signed[0])
    for day in signed[1:]:
        held = _record_switch(held, date.fromisoformat(day))
    entry, end = _left(held, left)

    def rest(day: str) -> float:
        ran = (end - date.fromisoformat(day)).days + 1
        return max(1 - ran / 365, 0.0)

    got = minimum_fee_share(entry, end, _card(OWN_YEAR))
    assert got == pytest.approx(rest(since) if since else 0.0, abs=1e-12)
    # A card that asks nothing of who stays with the supplier begins no term.
    got = minimum_fee_share(entry, end, _card(MinimumFee(months=12)))
    assert got == pytest.approx(rest(signed[0]), abs=1e-12)


@pytest.mark.parametrize(
    ("owed", "share"),
    [
        (SIX_MONTHS, 0.0),
        (NEW_SIX_MONTHS, 0.0),
        (OWN_YEAR, 0.0),
        (FIRST_YEAR, 0.0),
        # Every contract year begun, a renewal's too.
        (EACH_YEAR, 1 - 61 / 365),
    ],
)
def test_a_renewal_s_start_date_begins_no_term(owed: MinimumFee, share: float) -> None:
    """A household that filled in the day it last renewed as the start date was
    billed a new customer's term when it left."""
    held = _held(contract_start_date="2026-03-01", renewed=True)
    entry, end = _left(held, "2026-05-01")
    got = minimum_fee_share(entry, end, _card(owed))
    assert got == pytest.approx(share, abs=1e-12)


@pytest.mark.parametrize(
    ("again", "since"), [("2026-05-01", "2026-05-01"), ("2026-01-20", None)]
)
def test_a_renewal_signed_again_later_begins_its_own_term(
    again: str, since: str | None
) -> None:
    """The renewal's day is the contract's anniversary."""
    held = _held(contract_start_date="2026-01-01", renewed=True)
    held = _record_switch(held, date.fromisoformat(again))
    entry, end = _left(held, "2026-08-01")
    share = 1 - ((end - date.fromisoformat(since)).days + 1) / 365 if since else 0.0
    got = minimum_fee_share(entry, end, _card(OWN_YEAR))
    assert got == pytest.approx(share, abs=1e-12)


@pytest.mark.parametrize("behind", [False, True])
@pytest.mark.parametrize(
    ("again", "renews"),
    [
        ("2026-03-10", False),
        ("2026-07-31", False),
        ("2026-08-01", True),
        ("2026-09-01", True),
        # Signed on the card of the month before.
        ("2026-10-15", True),
        ("2026-12-03", True),
        ("2026-12-04", False),
    ],
)
def test_a_later_card_moves_the_renewal_of_a_contract_signed_again(
    again: str, renews: bool, behind: bool
) -> None:
    """Supplied since March 2020 on the card of September 2025: that is when
    its years count from, in the middle of a chain too."""
    held = _held(contract_start_date="2020-03-10")
    if behind:
        held = _record_switch(held, date(2024, 3, 10))
    held = _record_switch(
        {**held, "tariff_card_date": "2025-09-01"}, date.fromisoformat(again)
    )
    entry, end = _left(held, "2026-12-31", today=date(2026, 12, 31))
    ran = (end - date.fromisoformat(again)).days + 1
    got = minimum_fee_share(entry, end, _card(OWN_YEAR))
    assert got == pytest.approx(0.0 if renews else 1 - ran / 365, abs=1e-12)


def test_a_contract_signed_again_after_one_of_unknown_start_has_its_own_term() -> None:
    held = _held()
    held.pop("contract_start_date", None)
    held = _record_switch(held, date(2026, 1, 1))
    entry, end = _left(held, "2026-08-01")
    assert minimum_fee_share(entry, end, _card(OWN_YEAR)) == 0.0
    entry, end = _left(_record_switch(held, date(2026, 5, 1)), "2026-08-01")
    got = minimum_fee_share(entry, end, _card(OWN_YEAR))
    assert got == pytest.approx(1 - 92 / 365, abs=1e-12)


def test_a_renewal_makes_no_new_customer_of_the_next_contract() -> None:
    held = _held(contract_start_date="2026-03-01", renewed=True)
    held = {**_record_switch(held, date(2026, 5, 1)), "contract": "luminus_comfyflex"}
    assert "renewed" not in held
    entry, end = _left(held, "2026-08-01")
    card = _card(FIRST_YEAR, contract="luminus_comfyflex")
    assert customer_since(entry) is None
    assert minimum_fee_share(entry, end, card) == 0.0
    # The product was new to it, and a term of its own counts from there.
    card = _card(SIX_MONTHS, contract="luminus_comfyflex")
    share = minimum_fee_share(entry, end, card)
    assert share == pytest.approx(6 / 12 - 92 / 365, abs=1e-12)
    # Taken back, the first is asked about again when it is left.
    back = _remove_last_switch(held)
    assert back["contract"] == "luminus_comfy"
    assert "renewed" not in back


@pytest.mark.parametrize(
    ("owed", "start", "asked"),
    [
        (FIRST_YEAR, "2026-03-01", True),
        (OWN_YEAR, "2026-03-01", True),
        # A term that still ran on 1 January, and one over by then.
        (FIRST_YEAR, "2025-01-03", True),
        (FIRST_YEAR, "2025-01-01", False),
        (SIX_MONTHS, "2025-08-01", True),
        (SIX_MONTHS, "2025-07-01", False),
        # Nothing depends on the answer.
        (EACH_YEAR, "2026-03-01", False),
        (None, "2026-03-01", False),
        (FIRST_YEAR, None, False),
    ],
)
@pytest.mark.parametrize("read", ["signed on", "today's", "neither"])
async def test_a_switch_asks_whether_the_contract_left_was_a_renewal(
    hass: HomeAssistant,
    freezer: Any,
    owed: MinimumFee | None,
    start: str | None,
    asked: bool,
    read: str,
) -> None:
    """Where the card it was signed on makes the answer count, else today's.
    With neither read it is asked of whoever may be in a first year."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(
        supplier="luminus", contract="luminus_comfy", contract_start_date=start
    )
    if read != "neither":
        coordinator = MagicMock(spec=BePricesCoordinator)
        other = None if read == "today's" else EACH_YEAR
        coordinator._snapshot_raw = _card(owed if read == "today's" else other)
        entry.runtime_data = coordinator
        if read == "signed on" and start is not None:
            region = entry.data["region"]
            key = ("luminus", "luminus_comfy", region, start[:7])
            _monthly_snapshots(hass)[key] = _card(owed)
    elif start is not None:
        asked = start > "2025-01-01"
    assert _asks_renewed(hass, entry, date(2026, 9, 24)) is asked


@pytest.mark.parametrize("owed", [FIRST_YEAR, OWN_YEAR])
@pytest.mark.parametrize(
    "before",
    [
        ("luminus", "luminus_comfy"),
        ("luminus", "luminus_comfyflex"),
        ("eneco", "power_fix"),
        ("custom", "custom_fixed"),
    ],
)
@pytest.mark.parametrize(
    ("start", "asked"), [("2026-03-01", False), ("2026-06-01", True)]
)
async def test_a_start_date_a_recorded_switch_gives_is_not_asked_about(
    hass: HomeAssistant,
    freezer: Any,
    owed: MinimumFee,
    before: tuple[str, str],
    start: str,
    asked: bool,
) -> None:
    """What came before is on record, unless its card was typed, which names no
    supplier. One filled in later may be a renewal's."""
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held(*before, contract_start_date="2024-01-01")
    held = _record_switch(held, date(2026, 3, 1))
    held.update(supplier="luminus", contract="luminus_comfy")
    held["contract_start_date"] = start
    entry = make_entry(**held)
    coordinator = MagicMock(spec=BePricesCoordinator)
    coordinator._snapshot_raw = _card(owed)
    entry.runtime_data = coordinator
    asked = asked or before[0] == "custom"
    assert _asks_renewed(hass, entry, date(2026, 9, 24)) is asked


@pytest.mark.parametrize(
    ("named", "owed", "asked"),
    [
        ("eneco", FIRST_YEAR, False),
        ("eneco", OWN_YEAR, False),
        # The customer of its first contract, but maybe of another product.
        ("luminus", FIRST_YEAR, False),
        ("luminus", OWN_YEAR, True),
    ],
)
async def test_a_typed_card_that_names_its_supplier_is_known_to_the_switch(
    hass: HomeAssistant, freezer: Any, named: str, owed: MinimumFee, asked: bool
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    held = _held("custom", "custom_fixed", custom_supplier=named)
    held = _record_switch(
        {**held, "contract_start_date": "2024-01-01"}, date(2026, 3, 1)
    )
    held.update(supplier="luminus", contract="luminus_comfy")
    entry = make_entry(**held)
    coordinator = MagicMock(spec=BePricesCoordinator)
    coordinator._snapshot_raw = _card(owed)
    entry.runtime_data = coordinator
    assert _asks_renewed(hass, entry, date(2026, 9, 24)) is asked


@pytest.mark.parametrize(
    ("named", "owed", "share"),
    [
        ("luminus", FIRST_YEAR, 0.0),
        # Asked of who takes another product of the same supplier too.
        ("luminus", OWN_YEAR, 1 - 92 / 365),
        ("eneco", FIRST_YEAR, 1 - 92 / 365),
        (None, FIRST_YEAR, 1 - 92 / 365),
    ],
)
def test_a_contract_left_for_a_typed_card_of_its_own_supplier_owes_nothing(
    named: str | None, owed: MinimumFee, share: float
) -> None:
    held = _held(contract_start_date="2026-03-01")
    data = {
        **_record_switch(held, date(2026, 6, 1)),
        "supplier": "custom",
        "contract": "custom_fixed",
        "custom_supplier": named,
    }
    (period,) = previous_periods(data, date(2026, 1, 1), date(2026, 6, 30))
    entry = cast(ConfigEntry, _QuoteEntry(data=period.data))
    got = minimum_fee_share(entry, period.end, _card(owed))
    assert got == pytest.approx(share, abs=1e-12)


@pytest.mark.parametrize("social", [True, False])
@pytest.mark.parametrize(
    ("named", "since"),
    [("luminus", "2020-01-01"), ("eneco", None), (None, None)],
)
def test_a_customer_is_one_since_the_typed_card_of_its_supplier(
    named: str | None, since: str | None, social: bool
) -> None:
    """Through a spell on the social tariff of that supplier too."""
    held = _held("custom", "custom_fixed", contract_start_date="2020-01-01")
    held = _record_switch({**held, "custom_supplier": named}, date(2026, 2, 1))
    # The next contract is not its supplier's until the household says so.
    assert "custom_supplier" not in held
    assert _remove_last_switch(held)["custom_supplier"] == named
    began = "2026-02-01"
    if social:
        held.update(supplier="social", contract="social_luminus")
        held = _record_switch(held, date(2026, 3, 1))
    held.update(supplier="luminus", contract="luminus_comfy")
    entry, end = _left(held, "2026-06-01")
    assert customer_since(entry) == date.fromisoformat(since or began)
    owed = minimum_fee_share(entry, end, _card(FIRST_YEAR))
    assert owed == pytest.approx(0.0 if since else 1 - 120 / 365, abs=1e-12)


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_the_answer_is_kept_with_the_contract_left(
    hass: HomeAssistant, freezer: Any, answer: bool
) -> None:
    freezer.move_to("2026-09-24 12:00:00+02:00")
    entry = make_entry(contract_start_date="2026-03-01")
    entry.add_to_hass(hass)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "switch"})
    typed = {"switch_date": "2026-10-01", "renewed": answer}
    result = await flow.async_configure(result["flow_id"], typed)
    # Refused, the form comes back as it was filled in.
    assert _shown_values(result) == typed
    typed["switch_date"] = "2026-06-15"
    result = await flow.async_configure(result["flow_id"], typed)
    answers: dict[str, dict[str, Any]] = {
        "edit": {"supplier": "cociter", "region": "wallonia"},
        "contract": {"contract": "cociter_variable"},
        "dso": {"dso": "ores"},
        "meter": {"meter": "mono"},
    }
    for _ in range(12):
        if result["type"] != data_entry_flow.FlowResultType.FORM:
            break
        result = await flow.async_configure(
            result["flow_id"], answers.get(result["step_id"], {})
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    (record,) = entry.data["previous_contracts"]
    assert record["data"]["renewed"] is answer
    assert "renewed" not in entry.data


def test_a_renewal_recorded_as_a_switch_takes_no_new_product() -> None:
    """The same product again from 1 March 2026: its first year ended long ago,
    where its contract year began that day."""
    held = _record_switch(_held(contract_start_date="2024-02-01"), date(2026, 3, 1))
    entry, end = _left(held, "2026-05-01")
    assert minimum_fee_share(entry, end, _card(OWN_YEAR)) == 0.0
    share = minimum_fee_share(entry, end, _card(EACH_YEAR))
    assert share == pytest.approx(1 - 61 / 365, abs=1e-12)


@pytest.mark.parametrize(
    ("card_month", "left", "ran"),
    [
        # OCTA+: "L'annee est entamee lors de l'entree en application de cette
        # carte tarifaire".
        ("2026-03-01", "2026-05-05", 65),
        ("2026-03-01", "2026-05-20", 80),
        # Signed before the supply began, the contract year is the supply's.
        ("2023-04-01", "2026-05-20", 10),
        (None, "2026-05-20", 10),
        # Renewed on the anniversary, on that month's card or the one before.
        ("2025-05-01", "2026-05-10", 365),
        ("2025-04-01", "2026-05-10", 365),
        ("2025-04-01", "2026-05-05", 360),
        ("2025-03-01", "2026-02-28", 364),
    ],
)
def test_a_contract_year_counts_from_the_card_that_renewed_the_supply(
    card_month: str | None, left: str, ran: int
) -> None:
    held = _held(
        "octaplus",
        "octaplus_ecofixed",
        contract_start_date="2023-05-10",
        tariff_card_date=card_month,
    )
    entry, end = _left(held, left)
    card = _card(EACH_YEAR, "octaplus", "octaplus_ecofixed")
    share = minimum_fee_share(entry, end, card)
    assert share == pytest.approx(1 - ran / 365, abs=1e-12)
    # A new customer's term is not begun again by it.
    first = replace(card, minimum_fee=FIRST_YEAR)
    assert minimum_fee_share(entry, end, first) == 0.0


@pytest.mark.parametrize(
    ("supplier", "contract", "signed", "start", "owes"),
    [
        ("mega", "mega_cosy_fixed", "2026-12-20", "2027-01-05", True),
        ("mega", "mega_cosy_fixed", None, "2027-01-05", False),
        ("mega", "mega_cosy_fixed", "2027-01-02", "2027-02-01", False),
        ("mega", "mega_pro_cosy_fixed", "2027-01-02", "2027-02-01", True),
    ],
)
def test_a_household_signed_from_2027_is_billed_by_the_day(
    supplier: str, contract: str, signed: str | None, start: str, owes: bool
) -> None:
    """Article 20bis of the electricity law, as the law of 12 July 2026 has it
    from 1 January 2027: a household's standing charge by the day until its
    contract ends, whatever the card says. A professional's is not covered."""
    held = _held(supplier, contract, contract_start_date=start, tariff_card_date=signed)
    entry, end = _left(held, "2027-04-01")
    share = minimum_fee_share(entry, end, _card(EACH_YEAR, supplier, contract))
    assert (share > 0.0) is owes


@pytest.mark.parametrize(
    ("supplier", "contract"),
    [("mega", "mega_cosy_fixed"), ("luminus", "luminus_comfyflex")],
)
def test_another_contract_s_card_standing_in_says_nothing(
    supplier: str, contract: str
) -> None:
    entry, end = _left(_held(contract_start_date="2026-03-01"), "2026-05-01")
    assert minimum_fee_share(entry, end, _card(EACH_YEAR, supplier, contract)) == 0.0


@pytest.mark.parametrize(
    ("contract", "card_month", "ran"),
    [
        # First sold in February 2026, so taken on the card typed.
        ("mega_offpeak_flex", "2026-10-01", 61),
        ("mega_offpeak_flex", "2026-09-01", 91),
        ("mega_offpeak_flex", None, None),
        # Sold since 2023 at least: a later card is a renewal's.
        ("mega_smart_flex", "2026-10-01", None),
    ],
)
def test_a_product_younger_than_the_supply_was_taken_on_its_card(
    contract: str, card_month: str | None, ran: int | None
) -> None:
    held = _held(
        "mega",
        contract,
        contract_start_date="2023-05-10",
        tariff_card_date=card_month,
    )
    entry, end = _left(held, "2026-12-01")
    share = minimum_fee_share(entry, end, _card(SIX_MONTHS, "mega", contract))
    owed = 0.0 if ran is None else 6 / 12 - ran / 365
    assert share == pytest.approx(owed, abs=1e-12)


@pytest.mark.parametrize(
    ("card_month", "left", "ran"),
    [
        # Taken on August's card, and on the anniversary with October's.
        ("2026-08-01", "2026-12-01", 122),
        ("2026-10-01", "2026-12-01", 21),
        ("2026-10-01", "2027-11-10", 365),
        ("2026-11-01", "2027-11-10", 365),
    ],
)
def test_a_product_younger_than_the_supply_counts_its_years_alike(
    card_month: str, left: str, ran: int
) -> None:
    """A supply from 10 November that took Zen Fixed, first sold in February
    2026."""
    held = _held(
        "mega",
        "mega_zen_fixed",
        contract_start_date="2023-11-10",
        tariff_card_date=card_month,
    )
    entry, end = _left(held, left)
    share = minimum_fee_share(entry, end, _card(EACH_YEAR, "mega", "mega_zen_fixed"))
    assert share == pytest.approx(1 - ran / 365, abs=1e-12)


async def test_the_last_bill_holds_the_charge_owed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A fee of 73 a year, 20 cents a day, on a contract that ran 61 days of
    the six months it owes: 24,30 beside its 12,20, on the year and on the
    month it was left in, and once."""
    freezer.move_to("2026-05-20 12:00:00+02:00")
    held = _held(contract_start_date="2026-03-01", consumption_kwh="sensor.cons")
    entry, end = _left(held, "2026-05-01")
    assert end == date(2026, 4, 30)

    async def fake_daily(
        _h: Any, _entity: str, start: date, last: date
    ) -> dict[date, float]:
        days = (last - start).days + 1
        return {start + timedelta(days=n): 8.0 for n in range(days)}

    async def price(owed: MinimumFee | None, first: date) -> float:
        got = await ytd_cost._compute_current_year_cost(
            hass,
            None,  # type: ignore[arg-type]
            make_stub_extractor(),
            _card(owed),
            entry,
            window_start_override=first,
            window_end=end,
        )
        assert got is not None
        return got

    with patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily):
        for first in (date(2026, 3, 1), date(2026, 4, 1)):
            by_the_day = await price(None, first)
            owing = await price(SIX_MONTHS, first)
            assert owing - by_the_day == pytest.approx(73.0 / 2 - 12.2, abs=1e-9)


@pytest.mark.parametrize(
    ("to", "kept"),
    [
        ("eneco", 1.0),
        # Another of Mega's products ends the contract as well.
        ("mega", 1.0),
        # The social tariff does not: 182 of its 365 days, on both.
        ("social", 182 / 365),
    ],
)
async def test_mega_s_charge_and_discount_meet_on_the_last_bill(
    hass: HomeAssistant, freezer: Any, to: str, kept: float
) -> None:
    """December's Cosy Fixed is charged 145 EUR "par annee de contrat entamee"
    and grants 175 "integralement et une seule fois par contrat". Signed on 10
    December and left on 10 June, the contract comes to 30 EUR in the
    household's favour over its two calendar years, and to less by the days it
    ran where nothing closes it."""
    freezer.move_to("2027-06-20 12:00:00+02:00")
    text = FIXTURES / "mega_cosy_fixed_w_2026-12.pypdf72.txt"
    printed = mega.parse_snapshot(
        "mega_cosy_fixed", text.read_text(encoding="utf-8"), "wallonia"
    )
    assert isinstance(printed.energy, FixedRates)
    bare = replace(
        printed,
        energy=replace(printed.energy, yearly_fixed_fee=0.0),
        welcome_credit_eur=None,
    )
    held = _held(
        "mega",
        "mega_cosy_fixed",
        contract_start_date="2026-12-10",
        consumption_kwh="sensor.cons",
    )
    own = cast(ConfigEntry, _QuoteEntry(data=held))
    left, end = _left(held, "2027-06-10", to, contract="social_other")

    async def fake_daily(
        _h: Any, _entity: str, start: date, last: date
    ) -> dict[date, float]:
        days = (last - start).days + 1
        return {start + timedelta(days=n): 8.0 for n in range(days)}

    async def price(card: SupplierSnapshot) -> float:
        total = 0.0
        for entry, first, last in (
            (own, date(2026, 12, 10), date(2026, 12, 31)),
            (left, date(2027, 1, 1), end),
        ):
            got = await ytd_cost._compute_current_year_cost(
                hass,
                None,  # type: ignore[arg-type]
                make_stub_extractor(),
                _resolve_snapshot(entry, card),
                entry,
                window_start_override=first,
                window_end=last,
            )
            assert got is not None
            total += got
        return total

    with patch.object(energy_meters, "_recorder_daily_kwh", new=fake_daily):
        gap = await price(printed) - await price(bare)
    assert gap == pytest.approx((145.0 - 175.0) * kept, abs=1e-9)
