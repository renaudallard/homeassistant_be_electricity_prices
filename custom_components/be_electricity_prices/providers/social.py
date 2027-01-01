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

"""The social tariff, for protected customers.

A household granted protected status pays the social tariff whoever supplies
it: one price per meter register for the whole country, set each quarter by
the CREG under the ministerial decree of 30 March 2007. The CREG publishes it
as one PDF per quarter (E-TSS-FR-<year>-Q<n>.pdf), with the energy and the
network components before and after VAT. The network component replaces the
distribution operator's tariffs altogether, so there is no standing charge,
no capacity term, no data management fee and no prosumer tariff (the CWaPE
says so for the last). On top of it the household pays only the special
excise at the protected rate, which the law sets (``excise_law``), and in
Wallonia the connection fee; it is exempt from the energy contribution and
the Flemish energy fund.

What it is paid for feed-in is not regulated: each supplier sets its own and
most publish nothing. Engie and Luminus print it on their social card, and
Fluvius, as the social supplier in Flanders, pays none. So the contract is
the household's supplier, and only the first two carry a feed-in credit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import NamedTuple

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import (
    MONTH_START_HOLD_DAYS,
    REGION_BRUSSELS,
    REGION_DSO_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_SOCIAL,
)
from ..excise_law import protected_excise
from ._engie_cards import _IMPACT_PAIR_RE, _result_holds, _result_unit
from ._luminus_cards import (
    _DYNAMIC_INJECTION_BLOCK_RE,
    _ENERGY_BANDS,
    _band_formula_re,
    _formula_pairs,
    published_indices,
)
from ._luminus_formulas import _bands_give_printed
from ._luminus_sheets import card_sheets
from ._parse import UNIT_WORD, stated_unit, to_float
from ._pdf import FR_MONTHS, fetch_pdf_text, fetch_text, is_transient_fetch_error
from ._rates import Contract, InjectionRates, VariableRates
from ._settle import printed_injection_index, settled_injection
from ._validity import end_of_month, text_mentions_month
from .base import (
    DsoOverlay,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    with_vat_basis,
)

CONTRACT_ENGIE = "social_engie"
CONTRACT_LUMINUS = "social_luminus"
CONTRACT_OTHER = "social_other"

_CREG_URL = (
    "https://www.creg.be/sites/default/files/assets/Tarifs/Social/"
    "E-TSS-FR-{year}-Q{quarter}.pdf"
)
# The first quarter the CREG still publishes, which is as far back as a month
# can be billed on its own card.
FIRST_QUARTER = date(2022, 10, 1)

# ---- the CREG card -----------------------------------------------------------

_NUM = r"(\d+,\d+)"
# Every row of a register's table, ex-VAT then VAT-inclusive, in c/kWh. The
# unit is spelled "c€/kWh" on the Q4 2022 card and "€cent/kWh" since, a
# footnote mark of one or two asterisks may follow it, and the network is one
# "réseau" row since 2026 and a distribution plus a transport row before.
_ROW_RE = re.compile(
    r"(Composante (?:énergie|réseau|distribution|transport)|Total)"
    rf"\s*\((?:c€|€cent)\s*/kWh\)\**\s+{_NUM}\s+{_NUM}"
)
_VAT_RE = re.compile(r"TVA\s+(\d+)\s*%\s+comprise")
_QUARTER_RE = re.compile(r"(\d)(?:er|e|ème)\s+trimestre\s+(\d{4})")
# The rounding the card states its figures at, in c/kWh, twice: a component
# sum and a VAT gross-up may each be a unit off in the last place.
_TOLERANCE = 0.0021


@dataclass(frozen=True)
class _Register:
    total: float  # c/kWh including VAT
    network: float  # c/kWh including VAT


@dataclass(frozen=True)
class CregCard:
    """One quarter's social prices, VAT-inclusive, in c/kWh."""

    quarter: date
    vat: float
    mono: _Register
    day: _Register
    night: _Register
    excl_night: _Register


def _registers(text: str, vat: float) -> list[_Register]:
    """The four registers' tables in the order the card prints them: single,
    day, night, exclusive night. Each opens on its energy row and closes on
    its total, and its rows have to add up to that total on both sides of
    VAT, and each VAT-inclusive figure to its ex-VAT one at the card's rate,
    or the card is not read."""
    out: list[_Register] = []
    rows: list[tuple[str, float, float]] = []
    for label, ex, inc in _ROW_RE.findall(text):
        if label == "Composante énergie":
            rows = []
        rows.append((label, to_float(ex), to_float(inc)))
        if label != "Total":
            continue
        *parts, (_, total_ex, total_inc) = rows
        if not parts or parts[0][0] != "Composante énergie":
            raise ExtractorError("CREG social tariff: a total with no energy row")
        if abs(sum(p[1] for p in parts) - total_ex) > _TOLERANCE * len(parts):
            raise ExtractorError("CREG social tariff: components do not add up")
        if abs(sum(p[2] for p in parts) - total_inc) > _TOLERANCE * len(parts):
            raise ExtractorError("CREG social tariff: components do not add up")
        for _, ex_, inc_ in rows:
            if abs(ex_ * (1.0 + vat) - inc_) > _TOLERANCE:
                raise ExtractorError("CREG social tariff: VAT does not add up")
        energy_inc = parts[0][2]
        out.append(_Register(total=total_inc, network=total_inc - energy_inc))
        rows = []
    return out


def parse_creg(text: str) -> CregCard:
    """Read one quarter's CREG card. Raises on anything else."""
    vat_match = _VAT_RE.search(text)
    quarter = _QUARTER_RE.search(text)
    if vat_match is None or quarter is None:
        raise ExtractorError("CREG social tariff: not a quarter's card")
    number, year = int(quarter.group(1)), int(quarter.group(2))
    if not 1 <= number <= 4:
        raise ExtractorError(f"CREG social tariff: quarter {number}")
    vat = int(vat_match.group(1)) / 100.0
    registers = _registers(text, vat)
    if len(registers) != 4:
        raise ExtractorError(
            f"CREG social tariff: {len(registers)} registers where 4 are printed"
        )
    mono, day, night, excl_night = registers
    return CregCard(
        quarter=date(year, 3 * number - 2, 1),
        vat=vat,
        mono=mono,
        day=day,
        night=night,
        excl_night=excl_night,
    )


def _quarter_of(month: date) -> date:
    return date(month.year, 3 * ((month.month - 1) // 3) + 1, 1)


def _creg_url(quarter: date) -> str:
    return _CREG_URL.format(year=quarter.year, quarter=(quarter.month + 2) // 3)


async def _creg_card(session: aiohttp.ClientSession, month: date) -> CregCard:
    quarter = _quarter_of(month)
    card = parse_creg(await fetch_pdf_text(session, _creg_url(quarter)))
    if card.quarter != quarter:
        raise ExtractorError(
            f"CREG social tariff: the card for {quarter} prices {card.quarter}"
        )
    return card


# ---- the suppliers' social cards ---------------------------------------------

# Engie's document service serves the social card like any product card, one
# per region, and the month offset counts back from the current one.
_ENGIE_URL = (
    "https://www.engie.be/api/engie/be/ms/pricing/v1/public/pricesAndConditionsPDF"
    "?document=E_SOCIAL_R_GREY_C_F_00_{code}_F&monthOffset={offset}"
    "&segment=R&language=F"
)
_ENGIE_REGION = {REGION_FLANDERS: "V", REGION_WALLONIA: "W", REGION_BRUSSELS: "B"}
# The footnote mark follows the label, or the line under it on the 2023 cards.
_ENGIE_CONSUMPTION_RE = re.compile(
    rf"Consommation\s*\(\d+\)\s+{_NUM}\s+{_NUM}\s+{_NUM}\s+{_NUM}"
)
_ENGIE_INJECTION_RE = re.compile(rf"Injection\s*\(\d+\)\s+{_NUM}\s+{_NUM}\s+{_NUM}")
# "0,0500 + (0,0632 x EPEXDAM)" since March 2024, "0,0500 + 0,0632 x EPEX DAM"
# on the cards before it, without the parentheses and with a space.
_ENGIE_FORMULA = r"=\s*(\d+,\d+)\s*\+\s*\(?(\d+,\d+)\s*x\s*EPEX\s?DAM\)?"
_ENGIE_FORMULAS = (
    re.compile(rf"Normal\s*{_ENGIE_FORMULA}"),
    re.compile(rf"heures pleines\s*{_ENGIE_FORMULA}"),
    re.compile(rf"heures creuses\s*{_ENGIE_FORMULA}"),
)
_ENGIE_FEE_RE = re.compile(rf"Redevance raccordement\s*\(\d+\)\s+{_NUM}")
# The card says what the feed-in formulas are worked on, "Les cotations
# journalières EPEXDAM sont exprimées en €/MWh" ("EPEX DAM" up to January
# 2024), its only sentence of the kind, starting 357 to 376 characters ahead
# of the first of them on the September 2023 card and on every one archived
# since November 2023. What they give it says from October 2025 on, in the
# sentence under the last, as Engie's own cards do (``_result_holds``): a
# card from that month on without it is credited its printed rates, and the
# cards before it print none, and read as they always did.
_ENGIE_INDEX_UNIT_RE = re.compile(rf"EPEX\s?DAM\s+sont\s+exprimées\s+en\s+{UNIT_WORD}")
_ENGIE_INDEX_UNIT = "€/MWh"
_ENGIE_INDEX_REACH = 500

# Luminus serves its social card through the price-list archive, the current
# month included, by product id for a month and a region.
_LUMINUS_PRODUCTS_URL = (
    "https://www.luminus.be/api/pricelist/products?language=FR"
    "&customerSegment=Residential&energyType=Electricity&region={tab}"
    "&signing={month}"
)
_LUMINUS_PDF_URL = (
    "https://www.luminus.be/api/pricelist/pdf?language=FR&productId={product}"
    "&date={month}&region={tab}&inline=true"
)
_LUMINUS_TAB = {
    REGION_FLANDERS: "Flanders",
    REGION_WALLONIA: "Wallonia",
    REGION_BRUSSELS: "Brussels",
}
_LUMINUS_PRODUCT_RE = re.compile(r"tarif social", re.IGNORECASE)
# "Énergie (c€/kWh)" until December 2026, and since "Prix de l’énergie (c€/kWh)"
# over a row named for what it carries, as on Luminus's own cards: "Énergie
# fournie + énergie verte", "Énergie fournie, énergie verte + cogénération".
_LUMINUS_CONSUMPTION_RE = re.compile(
    r"(?:Énergie \(c€/kWh\)|Prix de l['\u2019]énergie \(c€/kWh\)\d?"
    r"\s+Énergie fournie(?: \+|,) énergie verte(?: \+ cogénération)?)"
    rf"\s+{_NUM}\s+{_NUM}\s+{_NUM}\s+{_NUM}"
)
# "Tarif de l'énergie injectée" since 2026, "Compensation pour l'énergie
# injectée" before, and never the "Estimation annuelle du tarif de l'énergie
# injectée" the January 2027 card prints under it. The card a change of rate
# falls in prints two rows, the first "jusqu'au" the end of its own month (June
# 2025), which is the one. The footnote and the date each take the blanks
# before them: spelt as runs of blanks of their own between optional pieces, a
# run of blanks was split between them in every way before the figures failed.
_LUMINUS_INJECTION_RE = re.compile(
    r"(?:Tarif\s+de|Compensation\s+pour)\s+l['\u2019]énergie\s+injectée \(c€/\s*kWh\)"
    r"(?:\s*\d)?(?:\s*-\s*jusqu'au [\d/]+)?"
    rf"\s+{_NUM}\s+{_NUM}\s+{_NUM}"
)
# Any Walloon operator's row: connection fee, energy fund (none), excise
# (none before April 2023).
_LUMINUS_FEE_RE = re.compile(rf"AIEG\s+{_NUM}\s+-\s+(?:-|\d+,\d+)")


def _matches_creg(printed: tuple[float, ...], card: CregCard, places: int) -> bool:
    """Whether a supplier's social card prints this quarter's CREG prices,
    rounded to ``places`` decimals, which is what dates it."""
    creg = (card.mono.total, card.day.total, card.night.total, card.excl_night.total)
    step = 10.0**-places
    return all(abs(a - b) <= step for a, b in zip(printed, creg, strict=True))


def parse_engie(text: str, card: CregCard) -> tuple[InjectionRates, float | None]:
    """Engie's social feed-in and the Walloon connection fee it prints."""
    consumption = _ENGIE_CONSUMPTION_RE.search(text)
    if consumption is None or not _matches_creg(
        tuple(to_float(v) for v in consumption.groups()), card, 3
    ):
        raise ExtractorError("Engie social card: not this quarter's CREG prices")
    fee = _ENGIE_FEE_RE.search(text)
    return (
        _engie_feed_in(text),
        None if fee is None else to_float(fee.group(1)) / 100.0,
    )


def _engie_feed_in(text: str) -> InjectionRates:
    """The feed-in Engie's social card prints.

    It is printed for a single register, the day and the night one, last
    month's EPEXDAM put through a formula on the delivery month's. The index
    itself is left out of this card, so the formulas are bound by
    arithmetic: all three printed rates have to imply one index. A card with
    no formula at all is credited as printed, and so is one stating its
    formulas in other units than its cards have (``_engie_units_hold``).
    """
    injection = _ENGIE_INJECTION_RE.search(text)
    if injection is None:
        raise ExtractorError("Engie social card: no feed-in row")
    printed = [to_float(v) for v in injection.groups()]
    rates = InjectionRates(
        current=printed[0] / 100.0,
        peak=printed[1] / 100.0,
        offpeak=printed[2] / 100.0,
        bi_hourly=True,
    )
    matches = [pattern.search(text) for pattern in _ENGIE_FORMULAS]
    found = [match for match in matches if match is not None]
    if found:
        if len(found) != len(matches):
            raise ExtractorError("Engie social card: a feed-in formula is missing")
        formulas = [(to_float(m.group(1)), to_float(m.group(2))) for m in found]
        implied = [(p - b) / f for p, (b, f) in zip(printed, formulas, strict=True)]
        if max(implied) - min(implied) > 0.5:
            raise ExtractorError("Engie social card: the formulas do not fit the rates")
        if not _engie_units_hold(text, found):
            return rates
        # c/kWh per EUR/MWh onto a EUR/kWh spot: x10 the factor, /100 the
        # base. Injection is exempt from VAT. One pair per register, so a
        # two-register meter is credited on the delivery month's mean too.
        (base, factor), (base_day, factor_day), (base_night, factor_night) = formulas
        rates = replace(
            rates,
            factor=factor * 10.0,
            base=base / 100.0,
            factor_peak=factor_day * 10.0,
            base_peak=base_day / 100.0,
            factor_offpeak=factor_night * 10.0,
            base_offpeak=base_night / 100.0,
            formula=f"{base:.4f} + ({factor:.4f} x EPEXDAM) c€/kWh",
            month_indexed=True,
        )
    return rates


def _engie_units_hold(text: str, formulas: list[re.Match[str]]) -> bool:
    """Whether Engie's social card states its feed-in ``formulas`` in the
    units they are read in: c€/kWh, where it says, on EPEXDAM in €/MWh.

    The arithmetic above binds the formulas to the printed rates, but factors
    moved onto an index in c€/kWh still fit them, and would credit ten times
    out.
    """
    start = min(match.start() for match in formulas)
    end = max(match.end() for match in formulas)
    index = stated_unit(
        text, _ENGIE_INDEX_UNIT_RE, (start, end), before=_ENGIE_INDEX_REACH
    )
    return index == _ENGIE_INDEX_UNIT and _result_holds(text, _result_unit(text, end))


def parse_luminus(text: str, card: CregCard) -> tuple[InjectionRates, float | None]:
    """Luminus's social feed-in and the Walloon connection fee it prints.

    The feed-in is indexed on the delivery quarter's Belpex and printed on
    the previous quarter's, which is the one figure the card states for a
    quarter whose own index is not known until it ends (:func:`settle_month`).
    """
    _, sheet, feed_in = card_sheets(text)
    consumption = _LUMINUS_CONSUMPTION_RE.search(sheet)
    if consumption is None or not _matches_creg(
        tuple(to_float(v) for v in consumption.groups()), card, 2
    ):
        raise ExtractorError("Luminus social card: not this quarter's CREG prices")
    injection = _LUMINUS_INJECTION_RE.search(feed_in)
    if injection is None:
        raise ExtractorError("Luminus social card: no feed-in row")
    mono, day, night = (to_float(v) / 100.0 for v in injection.groups())
    fee = _LUMINUS_FEE_RE.search(sheet)
    rates = InjectionRates(current=mono, peak=day, offpeak=night, bi_hourly=True)
    return (
        _luminus_indexed(rates, feed_in),
        None if fee is None else to_float(fee.group(1)) / 100.0,
    )


def _luminus_indexed(rates: InjectionRates, text: str) -> InjectionRates:
    """``rates`` with the formula behind each, "0,0644 x Belpex - 1,5900".

    They are read as ComfyFlex's are, which prints the same block on the same
    quarter: ``month_indexed`` is the one period flag a feed-in leg has. The
    card a change of rate falls in prints a block for each (June 2025), its
    own quarter's first, as it does its rows. Formulas that do not give the
    printed rates back at the index the card names leave them as printed.
    """
    block = _DYNAMIC_INJECTION_BLOCK_RE.search(text)
    named = published_indices(text, quarterly=True).get("Belpex")
    if block is None or named is None:
        return rates
    pairs = _formula_pairs(block.group(0), _ENERGY_BANDS, _band_formula_re, 1.0)
    printed = {"single": rates.current, "peak": rates.peak, "offpeak": rates.offpeak}
    if pairs.keys() != printed.keys() or not _bands_give_printed(
        pairs, printed, named[1]
    ):
        return rates
    factor, base = pairs["single"]
    return replace(
        rates,
        factor=factor,
        base=base,
        factor_peak=pairs["peak"][0],
        base_peak=pairs["peak"][1],
        factor_offpeak=pairs["offpeak"][0],
        base_offpeak=pairs["offpeak"][1],
        formula=f"({factor / 10.0:.4f} x Belpex) {base * 100.0:+.4f} c€/kWh",
        month_indexed=True,
    )


def _engie_offset(month: date) -> int:
    today = dt_util.now().date()
    return (today.year - month.year) * 12 + (today.month - month.month)


async def _engie_card(
    session: aiohttp.ClientSession, region: str, month: date, *, archived: bool
) -> tuple[str, str]:
    """Engie's social card for ``month``.

    The offset counts back from the newest card Engie serves, which on the
    1st, before the new month's card is out, is still last month's. So an
    archived month is checked against the one the card names ("contrats
    conclus en Octobre 2026"), and a card naming another is refused rather
    than billed as this month's.
    """
    offset = _engie_offset(month)
    if offset < 0:
        raise ExtractorError("Engie social card: a month not published yet")
    url = _ENGIE_URL.format(code=_ENGIE_REGION[region], offset=offset)
    text = await fetch_pdf_text(session, url)
    if archived and not text_mentions_month(text, month, FR_MONTHS):
        raise ExtractorError(f"Engie social card: not the card for {month:%Y-%m}")
    return text, url


async def _luminus_card(
    session: aiohttp.ClientSession, region: str, month: date
) -> tuple[str, str]:
    label = f"{month.year:04d}-{month.month:02d}"
    tab = _LUMINUS_TAB[region]
    body = await fetch_text(
        session, _LUMINUS_PRODUCTS_URL.format(tab=tab, month=label), timeout=15
    )
    try:
        products = json.loads(body)
    except json.JSONDecodeError as err:
        raise ExtractorError(f"Luminus social card: {err}") from err
    if not isinstance(products, list):
        raise ExtractorError("Luminus social card: expected a product list")
    product = next(
        (
            row.get("ProductId")
            for row in products
            if isinstance(row, dict)
            and _LUMINUS_PRODUCT_RE.search(str(row.get("Product", "")))
        ),
        None,
    )
    if not isinstance(product, str) or not product:
        raise ExtractorError(f"Luminus social card: none listed for {label}")
    url = _LUMINUS_PDF_URL.format(product=product, month=label, tab=tab)
    return await fetch_pdf_text(session, url), url


# ---- the snapshot -------------------------------------------------------------


def build_snapshot(
    contract_id: str,
    region: str,
    card: CregCard,
    month: date,
    *,
    injection: InjectionRates | None,
    connection_fee: float | None,
    source_url: str,
    day_night_under_impact: bool = False,
) -> SupplierSnapshot:
    """The snapshot a protected household in ``region`` is billed on for
    ``month``, from the quarter's CREG card.

    A month the law has not been read for yet carries no excise and says so
    (``protected_excise_unread``): billing it without the excise would
    under-bill every kWh, and billing the old rate would over-bill, so the
    resolver fills it once the law is held and the coordinator publishes
    nothing until then.

    ``day_night_under_impact`` is the supplier's card saying an Impact
    connection pays the day price in PIC and MEDIUM and the night price in
    ECO whatever its meter (see ``FixedRates.day_night_under_impact``).
    """
    excise = protected_excise(month)
    vat = card.vat

    def _eur(c_per_kwh: float) -> float:
        return c_per_kwh / 100.0

    network = _eur(card.mono.network)
    day_net, night_net = _eur(card.day.network), _eur(card.night.network)
    split = abs(day_net - network) > 1e-9 or abs(night_net - network) > 1e-9
    overlay = DsoOverlay(
        distribution_single=network,
        distribution_peak=day_net if split else None,
        distribution_offpeak=night_net if split else None,
        distribution_exclusive_night=_eur(card.excl_night.network),
        transport=0.0,
        # The network component is the same in every Impact band, and the
        # CWaPE exempts a protected customer from the prosumer tariff, so both
        # are stated rather than left missing.
        distribution_pic=network,
        distribution_medium=network,
        distribution_eco=network,
        prosumer_eur_per_kva_year=0.0 if region == REGION_WALLONIA else None,
    )
    walloon = region == REGION_WALLONIA
    taxes = TaxOverlay(
        # The law's rate excludes VAT; this card's prices include it.
        federal_excise=0.0 if excise is None else excise * (1.0 + vat),
        protected_excise_unread=excise is None,
        energy_contribution=0.0,
        region_connection_fee=(connection_fee or 0.0) if walloon else 0.0,
        region_connection_fee_unavailable=walloon and connection_fee is None,
    )
    number = (card.quarter.month + 2) // 3
    return with_vat_basis(
        SupplierSnapshot(
            supplier=SUPPLIER_SOCIAL,
            contract=contract_id,
            energy=VariableRates(
                current=_eur(card.mono.total) - network,
                peak=_eur(card.day.total) - day_net,
                offpeak=_eur(card.night.total) - night_net,
                exclusive_night=_eur(card.excl_night.total)
                - _eur(card.excl_night.network),
                day_night_under_impact=day_night_under_impact,
            ),
            dsos=dict.fromkeys(REGION_DSO_KEYS[region], overlay),
            taxes=taxes,
            injection=injection,
            source_url=source_url,
            publication_label=f"Q{number} {card.quarter.year}",
            # The quarter's card, but billed per month: the excise and the
            # supplier's card both change at a month boundary.
            valid_until=end_of_month(month.year, month.month),
        ),
        vat,
    )


class _SupplierTerms(NamedTuple):
    """What a supplier's social card adds to the CREG's."""

    injection: InjectionRates | None = None
    fee: float | None = None
    pair: bool = False
    """Whether it says an Impact connection pays the day/night pair by band."""


async def _supplier_terms(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    month: date,
    card: CregCard,
    *,
    archived: bool,
) -> _SupplierTerms:
    """The terms of the supplier's social card, held to ``card``, the CREG's
    for ``month``: ``month``'s card, but for Engie the one it serves today
    unless ``archived``."""
    if contract_id == CONTRACT_ENGIE:
        served = month if archived else dt_util.now().date()
        text, _ = await _engie_card(session, region, served, archived=archived)
        injection, fee = parse_engie(text, card)
        # The Walloon card heads its day and night prices the way Engie's own
        # Walloon cards do, "Bihoraire / IMPACT (19) Heures pleines /
        # PIC-MEDIUM | Heures creuses / ECO", since April 2026, and its feed-in
        # row sits under the same head as a pair of its own. The CREG card
        # and Luminus's social card say nothing about Impact.
        pair = _IMPACT_PAIR_RE.search(text) is not None
        if pair:
            injection = replace(injection, day_night_under_impact=True)
        return _SupplierTerms(injection, fee, pair)
    if contract_id == CONTRACT_LUMINUS or region == REGION_WALLONIA:
        # Luminus prints the Walloon connection fee too, which is the same for
        # every supplier, so a household on another supplier reads it there.
        text, _ = await _luminus_card(session, region, month)
        luminus, fee = parse_luminus(text, card)
        return _SupplierTerms(luminus if contract_id == CONTRACT_LUMINUS else None, fee)
    return _SupplierTerms()


async def _terms_before(
    session: aiohttp.ClientSession, contract_id: str, region: str, month: date
) -> _SupplierTerms | None:
    """The supplier's terms of the month before ``month``, whose own card it
    has not put up in the month's first days, or ``None`` where that one does
    not read either.

    The CREG's card for a quarter is out weeks before it, the suppliers' on
    the day or after. Refused with it, the regulated price of the quarter
    before stayed: 26,851 for 29,536 c/kWh on 1 January 2027.
    """
    last = month.replace(day=1) - timedelta(days=1)
    try:
        return await _supplier_terms(
            session,
            contract_id,
            region,
            last,
            await _creg_card(session, last),
            archived=False,
        )
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return None


async def _for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    month: date,
    *,
    archived: bool,
) -> SupplierSnapshot:
    if contract_id not in _CONTRACT_IDS:
        raise ExtractorError(f"unknown social tariff contract {contract_id!r}")
    if region not in REGION_DSO_KEYS:
        raise ExtractorError(f"social tariff: unknown region {region!r}")
    card = await _creg_card(session, month)
    terms = _SupplierTerms()
    try:
        terms = await _supplier_terms(
            session, contract_id, region, month, card, archived=archived
        )
    except ExtractorError as err:
        # A network failure says nothing about the card: raised, so the month
        # is asked again rather than filed without what the card prints.
        if is_transient_fetch_error(str(err)):
            raise
        late = (
            None
            if archived or month.day > MONTH_START_HOLD_DAYS
            else await _terms_before(session, contract_id, region, month)
        )
        if late is not None:
            terms = late
        elif contract_id != CONTRACT_OTHER:
            raise
        # A household on another supplier loses the fee alone, which is
        # disclosed as missing.
    return build_snapshot(
        contract_id,
        region,
        card,
        month,
        injection=terms.injection,
        connection_fee=terms.fee,
        source_url=_creg_url(card.quarter),
        day_night_under_impact=terms.pair,
    )


async def fetch(
    session: aiohttp.ClientSession, contract_id: str, region: str
) -> SupplierSnapshot:
    """This month's social tariff."""
    return await _for_month(
        session, contract_id, region, dt_util.now().date(), archived=False
    )


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """A past month's social tariff, from its own quarter's CREG card, or
    ``None`` before the first quarter the CREG still publishes."""
    first = year_month.replace(day=1)
    if first < FIRST_QUARTER or first > dt_util.now().date():
        return None
    try:
        return await _for_month(session, contract_id, region, first, archived=True)
    except ExtractorError as err:
        # A timeout, a reset or a 5xx says nothing about the month: raise, so
        # the month cache retries it instead of caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return None


async def settle_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
    held: SupplierSnapshot,
) -> SupplierSnapshot:
    """``held``, the card of a closed month, its feed-in re-priced on the
    index the month closed at. The regulated price has nothing to settle.

    Both suppliers print the credit at the index of the period before and
    name the period's own on the first card after it: Engie of the month,
    left out of its social card but told by the rates it prints, and the same
    to the cent as the one its other cards name on every month archived;
    Luminus of the quarter, in so many words. Kept as printed, July to
    September 2026 credited 4,48 c/kWh at Luminus where its own index gives
    6,87.

    In place, so nothing else of the row moves. A period still running, or
    whose next card is not out yet or names another, leaves the month
    ``provisional``, so it is asked again.
    """
    injection = held.injection
    if injection is None or not injection.month_indexed:
        return held
    start = last = year_month.replace(day=1)
    if contract_id == CONTRACT_LUMINUS:
        start = _quarter_of(start)
        last = start.replace(month=start.month + 2)
    following = end_of_month(last.year, last.month) + timedelta(days=1)
    running = dt_util.now().date().replace(day=1)
    if following > running:
        return replace(held, provisional=True)
    index: float | None = None
    try:
        if contract_id == CONTRACT_LUMINUS:
            text, _ = await _luminus_card(session, region, following)
            named = published_indices(card_sheets(text).injection, quarterly=True)
            period, value = named.get("Belpex", (None, None))
            index = value if period == start else None
        else:
            text, _ = await _engie_card(session, region, following, archived=True)
            index = printed_injection_index(_engie_feed_in(text))
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
    if index is None:
        return replace(held, provisional=True) if following == running else held
    return replace(held, injection=settled_injection(injection, index))


_CONTRACT_IDS = frozenset({CONTRACT_ENGIE, CONTRACT_LUMINUS, CONTRACT_OTHER})

EXTRACTOR = SupplierExtractor(
    id=SUPPLIER_SOCIAL,
    label="Social tariff (CREG, protected customers only)",
    one_card_for_all=True,
    may_pay_no_feed_in=True,
    # The CREG card and Engie's social card, the slower of the two supplier
    # cards, measured on a Raspberry Pi 4.
    sweep_cost_s=0.7,
    contracts=(
        Contract(
            id=CONTRACT_ENGIE,
            label="Supplied by Engie",
            kind="variable",
            spot_indexed_injection=True,
        ),
        Contract(
            id=CONTRACT_LUMINUS,
            label="Supplied by Luminus",
            kind="variable",
            spot_indexed_injection=True,
        ),
        Contract(
            id=CONTRACT_OTHER,
            label="Supplied by another supplier or the network operator",
            kind="variable",
        ),
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    settles_on_next_card=True,
    settle_month=settle_month,
)
