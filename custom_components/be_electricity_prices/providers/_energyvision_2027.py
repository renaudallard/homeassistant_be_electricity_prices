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

"""EnergyVision: the cards from January 2027.

The feed-in left the product card for one of its own, the price per kWh says
it holds the green certificate and CHP cost ("Dit tarief is incl. WKK en
GSC", "Ce tarif comprend les coûts certificats verts"), and every card ends
in one table page for the three regions, in Dutch or in French.

The cards are read in plain text: laid out, their two columns of prose run
into each other. Blanks still fall inside words and figures, so prose is
matched with the blanks taken out, each figure held between the words before
it and the unit after it. A table row has to give its exact number of cells: a
figure split in two makes one more, and the row is refused rather than read a
column off.

The formulas are printed without the green cost: "Ook de bijdrage voor groene
energie en/of warmtekrachtkoppeling komt erbij". The 1.800 kWh, vaste
injectieprijs and Walloon cards of January 2027, with other coefficients or
another cost, give one index, 141,2 EUR/MWh, only with the cost added to the
formula. So it is taken back out of the printed prices alone.
"""

from __future__ import annotations

import re
from datetime import date
from typing import NamedTuple

from ..const import REGION_FLANDERS, REGION_WALLONIA
from ._energyvision_cards import _VAT_RE
from ._energyvision_contracts import _ContractDef
from ._energyvision_overlays import _DSO_ROWS, fluvius_overlay
from ._energyvision_wallonia import _DSO_ROWS_FR, impact_overlay
from ._parse import fold_accents, parse_sign, tier_bound_kwh, to_float
from ._pdf import (
    _MONTH_NAMES,
    FR_MONTHS,
    NL_MONTHS,
    NUM_NO_THOUSANDS,
    printed_vat_rate,
    vat_multiplier,
)
from ._rates import (
    DynamicRates,
    EnergyRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
)
from ._validity import label_month_end
from .base import (
    DsoOverlay,
    ExtractorError,
    SupplierSnapshot,
    TaxOverlay,
    with_vat_basis,
)

_NUM = NUM_NO_THOUSANDS
_CENT = r"(?:c€|€cent)/kwh"
_MWH = r"(?:eur|euro|€)/mwh"
# The dashes, signs and apostrophes the cards vary between, as one of each.
_PLAIN = str.maketrans({**dict.fromkeys("‐‑‒–—−", "-"), "×": "x", "’": "'"})
_MONTH = "|".join(
    sorted({fold_accents(name) for name in _MONTH_NAMES}, key=len, reverse=True)
)


class _Words(NamedTuple):
    """What a region's card says, folded and without its blanks."""

    months: tuple[str, ...]
    # The product's name in the title, by its code.
    names: dict[str, str]
    # The feed-in card's product, by its code.
    feed_in: dict[str, str]
    included: str
    rlp: str
    # The region's network table from its heading to the units of its columns,
    # which hold their order, and the levies' from its heading to its regions.
    network: str
    levies: str
    column: int
    excise: str
    contribution: str
    connection: str
    fund: str
    green: str
    # The products whose card does not say that the price holds the green cost.
    unsaid: frozenset[str] = frozenset()


_WORDS: dict[str, _Words] = {
    REGION_FLANDERS: _Words(
        months=NL_MONTHS,
        names={
            "GSDYN": "goedkopestroomdynamisch",
            "GS3JV": "goedkopestroom3jaarvast",
            "GS5JV": "goedkopestroom5jaarvast",
            "GS1800V": "goedkopestroom1.800kwhvast",
            "GSVI3": "goedkopestroommetvasteinjectieprijs3jaar",
            "GSLP": "goedkopestroom+laadpunt",
            "GGS": "goedkopegroenestroom",
        },
        feed_in={
            "INJVAR": "injectie-variabel",
            "INJDYN": "injectie-dynamisch",
            "INJV": "injectie-vast",
        },
        included="isincl.wkkengsc",
        rlp="gewogenmeteenrlp",
        network=(
            "vlaamsgewest-nettarievenincl.btw"
            "digitalemeteranalogemeter"
            "tariefdatabeheercapaciteitstariefgemiddeldemaandpiek"
            "totaalkwh-tarieftotaalkwh-tariefexcl.nachtmaximumtarief"
            "capaciteitstariefvastbedrag"
            "totaalkwh-tarieftotaalkwh-tariefexcl.nachtprosumententarief"
            "€/jaar€/kw/jaar€cent/kwh€cent/kwh€cent/kwh"
            "€/jaar€cent/kwh€cent/kwh€/kw/jaar"
        ),
        levies=("taksen,heffingenenanderekostenincl.btwvlaamsgewestwaalsgewestbrussel"),
        column=0,
        excise="bijzonderaccijns(€cent/kwh)",
        contribution="bijdrageopdeenergie(€cent/kwh)",
        connection="aansluitingsvergoeding(€cent/kwh)",
        fund="bijdrageenergiefonds,residentieel(€/maand)",
        green="kostengroenecertificatenenwkk(€cent/kwh)",
        unsaid=frozenset({"GS3JV", "GS5JV"}),
    ),
    REGION_WALLONIA: _Words(
        months=FR_MONTHS,
        names={
            "GS3JV": "electricitebonmarche3ansfixe",
            "GS5JV": "electricitebonmarche5ansfixe",
            "GS1800V": "electricitebonmarche1800kwhfixe",
        },
        feed_in={"INJVAR": "injection-variable"},
        included="tarifcomprendlescoutscertificatsverts",
        rlp="selonunrlp",
        network=(
            "regionwallonne-tarifsdereseautvac"
            "compteurbihoraireimpact"
            "tarifdegestiondesdonnees/activitedemesureetdecomptage/tariffixe/gred"
            "compteursimpleheurespleinesheurescreusesecomediumpic"
            "exclusifnuitcoutsdetransporttarifprosumer"
            "€cent/kwh€cent/kwh€cent/kwh€cent/kwh"
            "€cent/kwh€cent/kwh€cent/kwh€cent/kwh€/an€/kw/an"
        ),
        levies=(
            "taxes,prelevementsetautresfraistvacregionflamanderegionwallonnebruxelles"
        ),
        column=1,
        excise="accisespeciale(€cent/kwh)",
        contribution="contributionenergie(€cent/kwh)",
        connection="redevancederaccordement(€cent/kwh)",
        fund="contributionaufondsenergieresidentiel(€/mois)",
        green="coutdescertificatsvertsetdelacogeneration(€cent/kwh)",
    ),
}

# The table page's first heading, in either language.
_HEADINGS = ("vlaamsgewest-nettarieven", "regionflamande-tarifsdereseau")
_TITLE_RE = re.compile(rf"(?:tariefkaart|baremetarifaire)-?({_MONTH})(20\d\d)")
# "Goedkope stroom 1.800 kWh vast V04/12/2026" is a later version's title, and
# what follows it keeps "Goedkope groene stroom" from "... 1.800 kWh vast".
_NAME = (
    r"(?:-particuliers?)?{name}(?:v\d\d/\d\d/\d{{4}})?"
    r"(?=jouwenergieprijs|votreprixdel'energie|dezetariefkaart)"
)
_VAT_INCLUDED_RE = re.compile(r"\(incl\.btw\)|\(tvacomprise\)|inclusief\d{1,2}%btw")
_FEE_RE = re.compile(rf"(?<!\d){_NUM}€/(?:jaar|an)")
_PRICE_RE = re.compile(rf"(?:jouwenergieprijs|votreprixdel'energie){_NUM}{_CENT}")
_TIER_RE = re.compile(
    rf"<([\d.]{{1,9}})kwh-(?:vast|fixe)(?:tarief\))?{_NUM}{_CENT}",
)
_REST_RE = re.compile(
    rf">([\d.]{{1,9}})kwh-(?:variabel|variable)(?:tarief\))?{_NUM}{_CENT}",
)
# "(exclusief btw): 1,12 x EPEX Spot Belgium/Belpex H + 20 EUR/MWh", without
# the "x" on the Dutch 1.800 kWh card. "Belpex H" is the hourly price and
# "Belpex 15" the quarter-hourly one.
_FORMULA_RE = re.compile(
    rf"(?:exclusiefbtw|horstva)[^:]{{0,20}}:{_NUM}x?epexspotbelgium/belpex(h|15)"
    rf"([+-]){_NUM}{_MWH}"
)
_FEED_IN_RE = re.compile(
    rf"({_MONTH})(20\d\d)-particulier(inject(?:ie|ion)-[a-z]{{4,9}}?)"
    rf"(?:jouwinjectieprijs|votreprixd'injection)([+-]){_NUM}{_CENT}"
)
_FEED_IN_FORMULA_RE = re.compile(
    rf":{_NUM}xbelpex(-spp-m|perkwartier)([+-]){_NUM}{_MWH}"
)
_FEED_IN_FLOOR_RE = re.compile(rf"(?:minstens|aumoins){_NUM}{_CENT}")
_FEED_IN_TERM_RE = re.compile(r"injectieprijsligtvastvoor\d{1,2}jaar")
_CELL_RE = re.compile(r"-|\d+(?:[.,]\d+)?")


def _squash(text: str) -> str:
    return "".join(text.split())


def _fold(text: str) -> str:
    """``text`` without its case, accents and variants of a sign."""
    return fold_accents(text).translate(_PLAIN)


def is_2027_card(text: str) -> bool:
    """Whether ``text`` is a card with the table page of January 2027."""
    squashed = _squash(_fold(text))
    return any(heading in squashed for heading in _HEADINGS)


def parse_2027(
    contract: _ContractDef,
    text: str,
    feed_in: str | None,
    source_url: str,
    publication_label: str,
    *,
    region: str,
) -> SupplierSnapshot:
    """One card of January 2027 on, from the plain text of the product card
    and of the feed-in card beside it."""
    words = _WORDS.get(region)
    if words is None or contract.code not in words.names:
        raise ExtractorError(
            f"EnergyVision: no 2027 card of {contract.code} is known in {region!r}"
        )
    if feed_in is None:
        raise ExtractorError("EnergyVision: the card is read with its feed-in card")
    folded = _fold(text)
    squashed = _squash(folded)
    page, until = _first_page(squashed, words.names[contract.code])
    taxes = _taxes(folded, words, region)
    green = taxes.flanders_renewables + taxes.wallonia_renewables
    return with_vat_basis(
        SupplierSnapshot(
            supplier="energyvision",
            contract=contract.contract_id,
            energy=_energy(contract, squashed, page, words, green),
            dsos=_dsos(folded, words, region),
            taxes=taxes,
            source_url=source_url,
            publication_label=(
                publication_label or f"{words.months[until.month - 1]} {until.year}"
            ),
            valid_until=until,
            injection=_injection(contract, feed_in, words, until),
        ),
        printed_vat_rate(squashed, _VAT_RE),
    )


def _first_page(squashed: str, name: str) -> tuple[str, date]:
    """The prices page of the card, from its title to the next page's, and
    the last day of the month both name."""
    titles = list(_TITLE_RE.finditer(squashed))
    until = label_month_end(" ".join(titles[0].groups())) if titles else None
    if len(titles) < 2 or until is None or len({t.groups() for t in titles}) != 1:
        raise ExtractorError("EnergyVision: the card's month is not on both pages")
    page = squashed[titles[0].end() : titles[1].start()]
    if re.match(_NAME.format(name=re.escape(name)), page) is None:
        raise ExtractorError(f"EnergyVision: the card is not the one of {name}")
    if _VAT_INCLUDED_RE.search(page) is None:
        raise ExtractorError("EnergyVision: the card's prices state no VAT")
    if "korting" in page or "reduction" in page:
        # No card of January 2027 prints one: "Als deze tariefkaart een
        # eenmalige welkomstkorting vermeldt, vind je het bedrag op de eerste
        # pagina".
        raise ExtractorError("EnergyVision: the card prints a discount not read")
    return page, until


def _energy(
    contract: _ContractDef, squashed: str, page: str, words: _Words, green: float
) -> EnergyRates:
    """The energy leg, its printed prices without the ``green`` cost in EUR/kWh
    the card says they include.

    The Dutch 3 and 5 year cards of January 2027 do not say it (``unsaid``),
    but their 19,95 and 18,45 are December's 18,40 and 16,90 with its 1,554
    added, and the French cards of both products do say it. Their "Ook de
    bijdrage voor groene energie en/of warmtekrachtkoppeling komt erbij"
    stands on the cards that include it as well."""
    if words.included not in page and contract.code not in words.unsaid:
        raise ExtractorError(
            "EnergyVision: the card does not say that its price includes the green cost"
        )
    fees = _FEE_RE.findall(page)
    if len(fees) != 1:
        raise ExtractorError(f"EnergyVision: {len(fees)} yearly fees, one expected")
    fee = to_float(fees[0])
    if contract.kind != "spot_monthly":
        price = _PRICE_RE.search(page)
        if price is None:
            raise ExtractorError("EnergyVision: energy price not found")
        printed = to_float(price[1]) / 100.0 - green
        if contract.kind == "fixed":
            return FixedRates(single=printed, yearly_fixed_fee=fee)
        factor, base = _formula(squashed, "15", printed)
        return DynamicRates(
            factor=factor, base=base, yearly_fixed_fee=fee, quarter_hourly=True
        )
    tier, rest = _TIER_RE.search(page), _REST_RE.search(page)
    if tier is None or rest is None or tier[1] != rest[1]:
        raise ExtractorError("EnergyVision: the two price rows were not found")
    if words.rlp not in squashed:
        raise ExtractorError("EnergyVision: the formula's index is not weighted by RLP")
    factor, base = _formula(squashed, "h", to_float(rest[2]) / 100.0 - green)
    return SpotMonthlyRates(
        factor=factor,
        base=base,
        tier_kwh=tier_bound_kwh(tier[1]),
        tier_rate=to_float(tier[2]) / 100.0 - green,
        rlp_indexed=True,
        rlp_blend="flanders",
        yearly_fixed_fee=fee,
    )


def _formula(squashed: str, index: str, printed: float) -> tuple[float, float]:
    """The factor and the base in EUR/kWh of the card's one formula, printed
    without VAT, held to ``index`` and to the price it is ``printed`` to give."""
    found = _FORMULA_RE.findall(squashed)
    if len(found) != 1 or found[0][1] != index:
        raise ExtractorError(f"EnergyVision: no formula on Belpex {index.upper()}")
    factor_s, _, sign, base_s = found[0]
    vat = vat_multiplier(squashed, _VAT_RE)
    factor = to_float(factor_s) * vat
    base = parse_sign(sign) * to_float(base_s) / 1000.0 * vat
    _require_index(printed, factor, base)
    return factor, base


def _require_index(printed: float, factor: float, base: float) -> None:
    """Refuse a formula that gives the price ``printed`` beside it, in
    EUR/kWh, at no index a year has averaged. The cards print no index; those
    of January 2027 need 141,2 EUR/MWh, 136,4 on quarter hours and 79,7 for the
    feed-in, so a unit ten times off falls out on either side."""
    index = (printed - base) / factor * 1000.0 if factor else 0.0
    if not 20.0 <= index <= 600.0:
        raise ExtractorError(
            f"EnergyVision: the formula gives its price at {index:.1f} EUR/MWh"
        )


def _injection(
    contract: _ContractDef, text: str, words: _Words, until: date
) -> InjectionRates:
    """The feed-in leg, off the feed-in card of the product card's month. It
    carries no VAT: at the same index, 79,7 EUR/MWh, the variable card's
    formula and the dynamic one's give their printed prices without any."""
    squashed = _squash(_fold(text))
    title = _FEED_IN_RE.search(squashed)
    if title is None or title[3] != words.feed_in.get(contract.feed_in):
        raise ExtractorError(f"EnergyVision: not the feed-in card {contract.feed_in}")
    if label_month_end(f"{title[1]} {title[2]}") != until:
        raise ExtractorError("EnergyVision: the feed-in card is of another month")
    price = parse_sign(title[4]) * to_float(title[5]) / 100.0
    guarantee = _FEED_IN_FLOOR_RE.search(squashed)
    floor = to_float(guarantee[1]) / 100.0 if guarantee else None
    if contract.feed_in == "INJV":
        if _FEED_IN_TERM_RE.search(squashed) is None:
            raise ExtractorError("EnergyVision: the feed-in price is not fixed")
        return InjectionRates(current=price, minimum=floor, fixed_for_term=True)
    found = _FEED_IN_FORMULA_RE.findall(squashed)
    quarter_hourly = contract.feed_in == "INJDYN"
    if len(found) != 1 or (found[0][1] == "perkwartier") != quarter_hourly:
        raise ExtractorError("EnergyVision: could not parse the feed-in formula")
    factor_s, _, sign, base_s = found[0]
    factor = to_float(factor_s)
    base = parse_sign(sign) * to_float(base_s) / 1000.0
    _require_index(price, factor, base)
    if quarter_hourly:
        # "Je krijgt minstens 1 €cent/kWh (per maand)" is held to the month's
        # mean. Set as the minimum here it would lift every quarter hour under
        # it, so it is left out.
        return InjectionRates(
            factor=factor,
            base=base,
            formula=f"{factor_s} x Belpex {sign} {base_s} EUR/MWh",
        )
    return InjectionRates(
        current=price,
        factor=factor,
        base=base,
        formula=f"{factor_s} x Belpex-SPP-M {sign} {base_s} EUR/MWh",
        spp_indexed=True,
        minimum=floor,
    )


def _spaced(words: str) -> str:
    """A pattern for ``words`` whatever blanks stand between its letters."""
    return r"\s*".join(map(re.escape, words))


def _after(text: str, words: str) -> str:
    """What follows ``words`` in ``text``."""
    found = re.search(_spaced(words), text)
    if found is None:
        raise ExtractorError(f"EnergyVision: table {words[:40]!r} not found")
    return text[found.end() :]


def _row(table: str, label: str, columns: int) -> list[float] | None:
    """The figures of the row ``label``, a dash as 0, or None where it does
    not hold ``columns`` of them."""
    found = re.search(_spaced(label), table)
    if found is None:
        return None
    cells: list[float] = []
    for cell in table[found.end() :].split(maxsplit=columns + 1)[: columns + 1]:
        if _CELL_RE.fullmatch(cell) is None:
            break
        cells.append(0.0 if cell == "-" else to_float(cell))
    return cells if len(cells) == columns else None


def _dsos(folded: str, words: _Words, region: str) -> dict[str, DsoOverlay]:
    """The region's network table. An area whose row does not read is left
    out, as on the older cards (``_energyvision_overlays._extract_dsos``)."""
    table = _after(folded, words.network)
    out: dict[str, DsoOverlay] = {}
    if region == REGION_WALLONIA:
        for area, key in _DSO_ROWS_FR:
            row = _row(table, _squash(_fold(area)), 10)
            if row is not None:
                out[key] = impact_overlay(row)
    else:
        for area, key in _DSO_ROWS:
            # "Fluvius Midden-Vl." for Midden-Vlaanderen.
            label = _fold(area).replace("vlaanderen", "vl.")
            row = _row(table, f"fluvius{label}", 9)
            if row is not None:
                # The four columns after these are the analogue meter's.
                data, capacity, kwh, excl_night, ceiling = row[:5]
                out[key] = fluvius_overlay(
                    capacity=capacity,
                    kwh=kwh,
                    excl_night=excl_night,
                    data=data,
                    ceiling=ceiling,
                )
    if not out:
        raise ExtractorError("EnergyVision: no DSO row read")
    return out


def _taxes(folded: str, words: _Words, region: str) -> TaxOverlay:
    """The region's column of the levies, VAT included. A dash is a levy the
    region does not have, which neither the excise nor the green cost is."""
    table = _after(folded, words.levies)

    def levy(label: str, *, owed: bool = False) -> float:
        row = _row(table, label, 3)
        if row is None or (owed and not row[words.column]):
            raise ExtractorError(f"EnergyVision: levy row {label!r} not read")
        return row[words.column]

    green = levy(words.green, owed=True) / 100.0
    return TaxOverlay(
        federal_excise=levy(words.excise, owed=True) / 100.0,
        energy_contribution=levy(words.contribution) / 100.0,
        flanders_renewables=green if region == REGION_FLANDERS else 0.0,
        wallonia_renewables=green if region == REGION_WALLONIA else 0.0,
        renewables_signed=True,
        region_connection_fee=levy(words.connection) / 100.0,
        energy_fund_eur_per_month=levy(words.fund),
        vat_rate=0.0,
    )
