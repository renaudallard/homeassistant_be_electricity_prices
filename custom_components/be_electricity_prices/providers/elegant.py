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

"""Elegant tariff card extractor.

Elegant sells electricity in Flanders only. Each residential product has one
card at a stable address, overwritten in place when the prices move. Budget
Flex and Budget Fix replaced Flex, ComfortFlex and Zeker & Vast on 1 January
2027, on a file of two cards read in ``_elegant_2027.py``; what follows is the
layout of the three. Since 2 November 2026 the file names the product as the
listing spells it, spaces and all ("Zeker & Vast Electricity"):

    https://cdn.elegant.be/Pricing/TariffCharts/Current/<Product> Electricity_Residential.pdf

Before, the name ran together ("ZekerVastElectricity"), as the tariff
archive's offer keys still do.

Flex (open-ended) and ComfortFlex (one year) print the same figures: one
formula per meter register, "(1,0800 x EPEXDAMREK + 1,850) x 1,06" in
c€/kWh against the index in c€/kWh, with the VAT inside. EPEXDAMREK is the
plain arithmetic mean of the delivery month's Belgian day-ahead prices, so
the card prints its rates at the last value known, the month before's, and
names it ("namelijk de waarde van september 2026. Deze bedroeg 15,641
c€/kWh voor afname"). Zeker & Vast fixes the energy for a year.

All three index the feed-in credit on EPEXDAMSPP, the SPP-weighted mean of
the same prices, "0,8500 x EPEXDAMSPP - 1,500" in c€/kWh, VAT-exempt.

Elegant publishes both series behind elegant.be/indexatie, the page the card
refers to. Its EPEXDAMREK for August 2026, 129,3175 EUR/MWh, is the plain
mean Aspiravi prints for the same month (129,32), which the integration's
own monthly mean reproduces. Its EPEXDAMSPP is the series EBEM and Trevion
publish (79,11 for August 2026, 100,53 for September), which weights each
quarter-hour by its own solar share and sits about 0,9 EUR/MWh below the
hourly SPP mean the integration computes.

Past cards come from the archive the site's tarief-archief page queries: the
tRPC call ``tariefArchief.search`` returns the product offers in force on a
date, each with a ``tariffChartUrl`` that ``/api/tarief-archief/tariff-chart``
turns into the PDF. A month is read on the card in force on its first day,
which matters for Zeker & Vast alone: its price may be reissued within a
month (March 2026 has offers dated the 1st, the 6th and the 21st). Those
three were launched on 8 November 2025, so November's first day
carries none of them, and that month is read on the first day that carries
the product; before it the offers carry other products and a combined
electricity and gas card. A closed month is settled on the indices Elegant
publishes for it behind elegant.be/indexatie.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import date, datetime
from typing import Any
from urllib.parse import quote, unquote

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import DSO_FLUVIUS_INTERGEM, FLUVIUS_CARD_LABELS, REGION_FLANDERS
from ._elegant_2027 import (
    budget_feed_in,
    budget_rates,
    named_indices,
    one_credit,
    require_formula_unit,
    split_cards,
)
from ._elegant_contracts import _CONTRACTS, _ContractDef
from ._minimum_fee import minimum_fee
from ._parse import (
    BRACKETED_UNIT,
    SIGN_CHARS,
    finite_number,
    numeric_row,
    parse_sign,
    regional_tax_overlay,
    require_contract,
    require_every_area,
    running_month_short_of_an_area,
    stated_unit,
    to_float,
)
from ._pdf import (
    NL_MONTHS,
    NUM_NO_THOUSANDS,
    fetch_pdf_text_layout,
    fetch_text,
    head_freshness_key,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import (
    Contract,
    EnergyRates,
    FixedRates,
    InjectionRates,
    VariableRates,
)
from ._settle import (
    has_unsettled_index,
    held_settlement,
    settled_as,
    settled_energy,
    settled_injection,
)
from ._validity import archive_validity_check, end_of_month
from .base import (
    DsoOverlay,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    with_vat_basis,
)

_SUPPLIER = "elegant"
_SITE = "https://www.elegant.be"
_LISTING_URL = f"{_SITE}/tariefkaarten"
_ARCHIVE_SEARCH_URL = f"{_SITE}/api/trpc/tariefArchief.search"
_ARCHIVE_CHART_URL = f"{_SITE}/api/tarief-archief/tariff-chart"
_INDEX_LIST_URL = f"{_SITE}/api/trpc/energyExchanges.listIndexes"
_INDEX_RATES_URL = f"{_SITE}/api/trpc/energyExchanges.getRates"
_CURRENT_URL = "https://cdn.elegant.be/Pricing/TariffCharts/Current"
_FLANDERS_ONLY = frozenset({REGION_FLANDERS})


_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}

_MONTH_NUMBERS = {name: index for index, name in enumerate(NL_MONTHS, 1)}
_NUM = NUM_NO_THOUSANDS
# Horizontal whitespace only, so a row never binds to the next row's figures.
_H = r"[^\S\n]"

# The first three lines of every card:
#   Tariefkaart Elektriciteit
#   Flex
#   Variabel Onbepaalde duur Versie oktober 2026 Particulier Prijzen ...
# The archive's copy follows the product with its month, "Flex 09.26", or on
# the cards of 8 November 2025 with the day the offer started, "Flex
# 08/11/2025". Since January 2027 the first line says which of the file's two
# cards it is, "Tariefkaart Afname Elektriciteit" or "Tariefkaart Injectie
# Elektriciteit". The name ends on a character that is not blank: where it could
# end inside a run of blanks, the run's start reads the same, and from every
# place in a long run the rest of it was read again.
_HEADING_RE = re.compile(
    r"Tariefkaart\s+(?:(?:Afname|Injectie)\s+)?Elektriciteit\s*\n(?P<name>[^\n]+?)(?<!\s)"
    r"(?:\s+(?:\d{2}\.\d{2}|\d{2}/\d{2}/\d{4}))?\s*\n"
    r"[^\n]*?\bVersie\s+(?P<month>[A-Za-z]+)\s+(?P<year>\d{4})\s+(?P<segment>\w+)",
    re.IGNORECASE,
)
_VAT_RE = re.compile(r"Prijzen\s+inclusief\s+(\d+)\s*%\s*btw", re.IGNORECASE)
# A row's unit bracket runs to the next label with its bracket at most, which
# reads the same unit and figure, and the footnote with the blanks after it is
# one optional piece. Open to the next closing bracket, a run of labels
# without one was read to its end again from each; spelt as two runs of
# blanks either side of an optional footnote, a run of blanks was split
# between the two in every way.
_FEE_RE = re.compile(
    r"Vaste\s+vergoeding\s*\((?:(?!Vaste\s+vergoeding\s*\()[^)])*jaar\)"
    rf"\s*(?:\(\d\){_H}*)?{_NUM}",
    re.IGNORECASE,
)
# "Forfait zonnepanelen (€/kVA/maand)(4) 4,00", the mark ahead of the unit
# since January 2027: owed only on a compensation meter, which the integration
# bills in Wallonia alone.
_PV_FORFAIT_RE = re.compile(
    r"Forfait\s+zonnepanelen\s*(?:\(\d\)\s*)?\((?:(?!Forfait\s+zonnepanelen\s*\()[^)])*maand\)"
    rf"\s*(?:\(\d\){_H}*)?{_NUM}",
    re.IGNORECASE,
)
# The monthly prices, which the card prints above the yearly estimate it
# computes on the regulator's method. Only the first is read: the estimate
# is no price anybody is billed.
_MONTHLY_START = "Maandelijkse prijzen"
_MONTHLY_END = "Geschatte jaarprijs"
# The feed-in rate goes under zero in a month after a cheap sunny one, its base
# being negative, so each figure is read with its sign.
_SIGNED = rf"([{SIGN_CHARS}]?){_NUM}"
_INJECTION_PRINTED_RE = re.compile(
    rf"^Injectie(?:\(\d\))?{_H}+{_SIGNED}{_H}+{_SIGNED}{_H}+{_SIGNED}",
    re.IGNORECASE | re.MULTILINE,
)
_TIMES = r"[x×*]"
# One register's consumption formula, in c€/kWh on the index in c€/kWh:
# "Piek (1,0920 x EPEXDAMREK + 1,850) x 1,06". Anchored at the start of its
# line, where the layout reader puts the consumption column.
_ENERGY_ROWS: tuple[tuple[str, str], ...] = (
    ("single", "24[hu]"),
    ("peak", "Piek"),
    ("offpeak", "Dal"),
    ("exclusive_night", r"Excl\.\s*nacht"),
)
_ENERGY_FORMULA = (
    rf"{_H}+\(\s*{_NUM}\s*{_TIMES}\s*EPEXDAMREK\s*([{SIGN_CHARS}])\s*{_NUM}\s*\)"
    rf"\s*{_TIMES}\s*{_NUM}"
)
_ENERGY_RES = {
    slot: re.compile(rf"^{label}{_ENERGY_FORMULA}", re.IGNORECASE | re.MULTILINE)
    for slot, label in _ENERGY_ROWS
}
# The feed-in formula, printed once per register beside the consumption one:
# "24h (1,0800 x EPEXDAMREK + 1,850) x 1,06 24h 0,8500 x EPEXDAMSPP - 1,500".
_INJECTION_FORMULA_RES = tuple(
    re.compile(
        rf"\b{label}{_H}+{_NUM}\s*{_TIMES}\s*EPEXDAMSPP\s*([{SIGN_CHARS}])\s*{_NUM}",
        re.IGNORECASE,
    )
    for label in ("24h", "Piek", "Dal")
)
# Each formula column states its unit in the heading above the formulas,
# "Afname (c€/kWh) Injectie(2) (c€/kWh)", spelled so on every card from
# November 2025 to November 2026. A formula is held to its own column's
# heading rather than to the nearest unit: the feed-in heading ends 6
# characters ahead of the first consumption factor, the consumption one 27.
# A statement needs a "/", so the "(2)" mark of the "Injectie(2)" price rows
# is not taken for one, and neither pattern matches anything else on any
# card. The heading starts at most 271 characters ahead of a consumption
# factor (Excl. nacht) and 214 ahead of a feed-in one (Dal); each reach
# allows for about one row more.
_UNIT = "c€/kWh"
_ENERGY_UNIT_RE = re.compile(rf"\bAfname\s*{BRACKETED_UNIT}", re.IGNORECASE)
_INJECTION_UNIT_RE = re.compile(
    rf"\bInjectie(?:\(\d\))?\s*{BRACKETED_UNIT}", re.IGNORECASE
)
_ENERGY_UNIT_REACH = 350
_INJECTION_UNIT_REACH = 300

# The network table prints the eight Fluvius areas as the shared table spells
# them, Midden-Vlaanderen cut short.
_AREAS = {
    **{
        label: key
        for label, key in FLUVIUS_CARD_LABELS.items()
        if key != DSO_FLUVIUS_INTERGEM
    },
    "Fluvius Midden-Vl.": DSO_FLUVIUS_INTERGEM,
}
_NETWORK_START = "Nettarieven"
_NETWORK_END = "Tarief databeheer"
_DATA_MANAGEMENT_RE = re.compile(
    rf"Tarief\s+databeheer\s+{_NUM}\s*€\s*/\s*jaar", re.IGNORECASE
)

# The tax block. The excise opens a table by annual volume, which
# regional_tax_overlay reads into bands while its rates differ.
_EXCISE_RE = re.compile(
    rf"Federale\s+Accijns\s+Verbruik\s+0\s*[{SIGN_CHARS}]\s*[\d.]+\s*kWh\s+{_NUM}",
    re.IGNORECASE,
)
# Their unit brackets are read like the fee's.
_GSC_RE = re.compile(
    r"Bijdrage\s+groene\s+stroom\s*\(c"
    rf"(?:(?!Bijdrage\s+groene\s+stroom\s*\(c)[^)])*\)\s*{_NUM}",
    re.IGNORECASE,
)
_WKK_RE = re.compile(
    r"Bijdrage\s+warmtekrachtkoppeling\s*\(c"
    rf"(?:(?!Bijdrage\s+warmtekrachtkoppeling\s*\(c)[^)])*\)\s*{_NUM}",
    re.IGNORECASE,
)
_CONTRIBUTION_RE = re.compile(rf"Energiebijdrage\s+{_NUM}\s*c€", re.IGNORECASE)
# The residential row, not the 10,07 "Niet-residentiëel" one under it.
_FUND_RE = re.compile(
    rf"Bijdrage\s+energiefonds\s+Residenti\w*\s+{_NUM}\s*€", re.IGNORECASE
)

# A residential electricity card the listing links, as it spells the product:
# with spaces since 2 November 2026, run together before.
_LISTED_RE = re.compile(r"/Current/([^\"'<>/]+?Electricity)_Residential\.pdf")

# The indices the card's printed rates were computed on, "namelijk de waarde
# van september 2026. Deze bedroeg 15,641 c€/kWh voor afname en 10,053
# c€/kWh voor injectie", or on Zeker & Vast the feed-in one alone, "Deze
# bedroeg 10,053 c€/kWh.", since only its feed-in is indexed.
_MONTH = "(?:" + "|".join(NL_MONTHS) + ")"
_INDEX_LEAD = rf"namelijk\s+de\s+waarde\s+van\s+({_MONTH})\s+(20\d\d)\."
_INDEX_RE = re.compile(
    rf"{_INDEX_LEAD}\s*Deze\s+bedroeg\s+"
    rf"{_NUM}\s*c€/kWh(?:\s+voor\s+afname\s+en\s+{_NUM}\s*c€/kWh\s+voor\s+injectie)?",
    re.IGNORECASE,
)
# The same sentence states the scale of the indices the formulas multiply,
# c€/kWh on every card from November 2025 to November 2026: EPEXDAMREK is
# the figure "voor afname", EPEXDAMSPP the one "voor injectie" or Zeker &
# Vast's lone one. It sits some 1900 characters past the formulas, behind
# four other footnotes, so the units are looked for from the sentence's
# opening. They end at most 70 characters after it, and the reach stops
# short of the yearly estimates that follow, whose "en 9,378 c€/kWh voor
# injectie" starts 127 or more after it. A unit never starts on a figure's
# character, so a long figure is not shared out between the two again from
# each of its digits, and it is bounded like the headings'.
_INDEX_LEAD_RE = re.compile(_INDEX_LEAD, re.IGNORECASE)
_REK_UNIT_RE = re.compile(
    r"Deze\s+bedroeg\s+[\d.,]+\s*([^\s\d.,]\S{0,30})\s+voor\s+afname", re.IGNORECASE
)
_SPP_UNIT_RE = re.compile(
    r"(?:\ben|Deze\s+bedroeg)\s+[\d.,]+\s*([^\s\d.,]\S{0,30}?)(?:\s+voor\s+injectie|\.\s)",
    re.IGNORECASE,
)
_INDEX_UNIT_REACH = 110
# The series a closed month is settled on, as the index list names them.
_REK, _SPP = "EPEXDAMREK", "EPEXDAMSPP"
# The card names its indices in c€/kWh to three decimals, so a series in
# EUR/MWh holds the month the card names to within half a unit of the last,
# 0,000005 EUR/kWh. One unit is allowed, which still tells a series on
# another scale, or the other index, from the one the card names.
_CARD_INDEX_TOLERANCE = 1e-5


# ---- public entry points -----------------------------------------------------


def _contract(contract_id: str, region: str) -> _ContractDef:
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Elegant")
    if region != REGION_FLANDERS:
        raise ExtractorError(f"Elegant {contract_id}: not sold in region {region!r}")
    return contract


def _current_url(contract: _ContractDef) -> str:
    return f"{_CURRENT_URL}/{quote(contract.file)}_Residential.pdf"


async def fetch(
    session: aiohttp.ClientSession, contract_id: str, region: str
) -> SupplierSnapshot:
    """The card at the product's stable address."""
    return await _read_at(
        session, contract_id, region, _current_url(_contract(contract_id, region))
    )


async def _read_at(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    """The product's card at ``url``, read as ``fetch`` reads it."""
    _contract(contract_id, region)
    snap = parse_snapshot(contract_id, await fetch_pdf_text_layout(session, url), url)
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("Elegant", snap, _AREAS.values())
    return snap


async def probe(
    session: aiohttp.ClientSession, contract_id: str, region: str
) -> str | None:
    """The card's ``Last-Modified``, which moves when the card at its stable
    address is overwritten."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region != REGION_FLANDERS:
        return None
    return await head_freshness_key(session, _current_url(contract))


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card in force on the first day of ``year_month``, or on the first
    day of it that has an offer for the product, settled on the indices
    Elegant publishes for the month, or ``None``.

    A month the archive has no offer for, October 2025 and before, is None;
    so is a card that names another month. A transient failure raises so the
    month cache retries it instead of caching it as absent.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region != REGION_FLANDERS:
        return None
    month = year_month.replace(day=1)
    try:
        found = await _archived_card(session, contract, month)
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return None
    if found is None or running_month_short_of_an_area(
        found[0].dsos, _AREAS.values(), month
    ):
        return None
    return await _settle_on_published_indices(session, *found, month)


async def _archived_card(
    session: aiohttp.ClientSession, contract: _ContractDef, month: date
) -> tuple[SupplierSnapshot, str] | None:
    """The card of the product's first offer in ``month`` and its text, or
    ``None`` where the month has no offer for the product or the archive
    serves a card of another month."""
    path = await _first_offer_in(session, contract, month)
    if path is None:
        return None
    url = f"{_ARCHIVE_CHART_URL}?tariffChartPath={quote(path, safe='')}"
    text = await fetch_pdf_text_layout(session, url)
    snap = archive_validity_check(
        parse_snapshot(contract.contract_id, text, url), text, month
    )
    return None if snap is None else (snap, text)


async def _first_offer_in(
    session: aiohttp.ClientSession, contract: _ContractDef, month: date
) -> str | None:
    """The ``tariffChartUrl`` of the product's offer on the first day of
    ``month`` that has one, or ``None`` where no day of it has.

    The 1st answers for every month but the one a product is launched in:
    the current three start on 8 November 2025, when the 1st still offers
    the products sold before. Once out, a product stays on offer, so the
    month's last day tells whether it was launched within the month, and
    halving the days between finds the first that offers it in at most five
    more searches.
    """
    path = await _offer_on(session, contract, month)
    if path is not None:
        return path
    last = end_of_month(month.year, month.month)
    path = await _offer_on(session, contract, last)
    if path is None:
        return None
    # Day ``low`` has no offer, day ``high`` has ``path``.
    low, high = 1, last.day
    while high - low > 1:
        middle = (low + high) // 2
        found = await _offer_on(session, contract, month.replace(day=middle))
        if found is None:
            low = middle
        else:
            high, path = middle, found
    return path


async def _offer_on(
    session: aiohttp.ClientSession, contract: _ContractDef, day: date
) -> str | None:
    """The ``tariffChartUrl`` of the product's offer in force on ``day``, or
    ``None``."""
    query = {
        "date": f"{day:%Y-%m-%d}",
        "energyType": "Electricity",
        "customerType": "Residential",
    }
    body = await fetch_text(session, _ARCHIVE_SEARCH_URL, params=_trpc_params(query))
    return _archived_chart_path(body, contract)


def _trpc_params(query: dict[str, Any]) -> dict[str, str]:
    """The query string of one call to the site's tRPC API, batched as its
    pages send it."""
    return {"batch": "1", "input": json.dumps({"0": query})}


def _trpc_list(body: str, field: str, what: str) -> list[Any]:
    """The list ``field`` of a batched tRPC answer, ``what`` naming the call
    in the error raised when the answer has none."""
    try:
        found = json.loads(body)[0]["result"]["data"][field]
    except (ValueError, KeyError, IndexError, TypeError) as err:
        raise ExtractorError(f"Elegant: unexpected {what} answer") from err
    if not isinstance(found, list):
        raise ExtractorError(f"Elegant: {what} answer has no {field} list")
    return found


def _archived_chart_path(body: str, contract: _ContractDef) -> str | None:
    """The ``tariffChartUrl`` of ``contract`` in an archive search answer, or
    ``None`` where the date has no offer for it."""
    for offer in _trpc_list(body, "productOffers", "archive search"):
        if not isinstance(offer, dict):
            continue
        key = str(offer.get("productOfferKey", "")).split("_", 1)[0]
        path = offer.get("tariffChartUrl")
        if key == contract.key and isinstance(path, str):
            return path
    return None


async def _settle_on_published_indices(
    session: aiohttp.ClientSession,
    snap: SupplierSnapshot,
    text: str,
    month: date,
) -> SupplierSnapshot:
    """Bill a closed month at the indices Elegant publishes for it.

    The card prints its rates at an earlier month's EPEXDAMREK and its
    credit at that month's EPEXDAMSPP, and names that month and both values
    (``text``, the card's own text). Elegant publishes both series behind
    elegant.be/indexatie, one value per delivery month in EUR/MWh, so both
    legs are rebuilt on the month's own. Its EPEXDAMSPP weights each
    quarter-hour, which the hourly SPP mean the integration computes
    overstates by about 0,9 EUR/MWh.

    The series' answer states no unit, and its ids are the site's database
    keys, so a series is used only where it holds the figure the card names
    for the card's month: one on another scale, or the other index, settles
    nothing. The next card named the month until 1 November 2026, when the
    archive's copies began to name an index a month older than the live
    card's.

    The feed-in is on EPEXDAMREK as well on the cards of January 2027.

    Only indexed legs ask, and only for a closed month. While the series
    has no value for the month, or does not hold the card's figure, the
    month is flagged ``provisional``, so the month cache asks again rather
    than filing an estimate as a closed month's fact. A replay of the card
    archive puts back the indices the stored row settled at instead
    (``settling_as``), and the row keeps the sources it settled on, as rows
    filed before settled on the next card.
    """
    energy, injection = snap.energy, snap.injection
    settles_energy = isinstance(energy, VariableRates) and energy.month_indexed
    settles_injection = injection is not None and (
        injection.spp_indexed or injection.month_indexed
    )
    if not settles_energy and not settles_injection:
        return snap
    held = held_settlement()
    if held is not None:
        # The card archive's replay: the row keeps what it settled at.
        snap = settled_as(snap, held)
        return replace(snap, provisional=has_unsettled_index(snap))
    named = published_indices(text)
    today = dt_util.now().date()
    changed: dict[str, Any] = {}
    if named is not None and (month.year, month.month) < (today.year, today.month):
        named_month, consumption, feed_in = named
        try:
            ids = _index_ids(
                await fetch_text(
                    session,
                    _INDEX_LIST_URL,
                    params=_trpc_params({"energyType": "Electricity"}),
                )
            )
            if settles_energy and consumption is not None:
                index = await _published_index(
                    session, ids.get(_REK), named_month, consumption, month
                )
                if index is not None:
                    changed["energy"] = settled_energy(energy, index)
            if injection is not None and settles_injection:
                series = _SPP if injection.spp_indexed else _REK
                index = await _published_index(
                    session, ids.get(series), named_month, feed_in, month
                )
                if index is not None:
                    changed["injection"] = settled_injection(injection, index)
        except ExtractorError as err:
            # A timeout or a 5xx says nothing about the month, so let the month
            # cache retry it rather than freeze an estimate behind it.
            if is_transient_fetch_error(str(err)):
                raise
    if (settles_energy and "energy" not in changed) or (
        settles_injection and "injection" not in changed
    ):
        return replace(snap, provisional=True, **changed)
    return replace(snap, **changed)


async def _published_index(
    session: aiohttp.ClientSession,
    index_id: int | None,
    named_month: date,
    named: float,
    month: date,
) -> float | None:
    """The value series ``index_id`` publishes for ``month``, in EUR/kWh,
    once it is shown to hold ``named``, the figure the card names for
    ``named_month``; else ``None``."""
    if index_id is None:
        return None
    values = _monthly_values(
        await fetch_text(
            session, _INDEX_RATES_URL, params=_trpc_params({"exchangeId": index_id})
        )
    )
    held = values.get(named_month)
    if held is None or abs(held - named) > _CARD_INDEX_TOLERANCE:
        return None
    return values.get(month)


def _index_ids(body: str) -> dict[str, int]:
    """The ids the index list gives each index, by the name the card
    prints."""
    ids: dict[str, int] = {}
    for entry in _trpc_list(body, "indexes", "index list"):
        if not isinstance(entry, dict):
            continue
        name, index_id = entry.get("name"), entry.get("id")
        if isinstance(name, str) and type(index_id) is int:
            ids[name] = index_id
    return ids


def _monthly_values(body: str) -> dict[date, float]:
    """An index's published values by delivery month, in EUR/kWh.

    Only a row spanning one calendar month counts: asked for a month, the
    same call answers one row per day.
    """
    values: dict[date, float] = {}
    for rate in _trpc_list(body, "rates", "index rates"):
        try:
            start = datetime.fromisoformat(rate["startDate"]).date()
            end = datetime.fromisoformat(rate["endDate"]).date()
        except (KeyError, TypeError, ValueError):
            continue
        price = finite_number(rate.get("price"))
        following = date(start.year + start.month // 12, start.month % 12 + 1, 1)
        if price is not None and start.day == 1 and end == following:
            values[start] = price / 1000.0
    return values


def published_indices(text: str) -> tuple[date, float | None, float] | None:
    """The month a card's printed rates were computed on and the indices it
    names for that month, in EUR/kWh: the consumption's, then the feed-in's.

    Zeker & Vast and Budget Fix name the feed-in index alone, which comes
    back with no consumption index.
    """
    cards = split_cards(text)
    if cards is not None:
        return named_indices(*cards)
    match = _INDEX_RE.search(text)
    if match is None:
        return None
    name, year, first, feed_in = match.groups()
    number = _MONTH_NUMBERS.get(name.lower())
    if number is None:
        return None
    month = date(int(year), number, 1)
    if feed_in is None:
        return month, None, to_float(first) / 100.0
    return month, to_float(first) / 100.0, to_float(feed_in) / 100.0


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """The residential electricity products the listing links, by contract id
    where one is registered and by Elegant's own product key where none is."""
    try:
        html = await fetch_text(session, _LISTING_URL)
    except ExtractorError:
        return set()
    # The links sit in the page's JSON, where "&" is "\u0026", or in its
    # markup, where it is "&amp;"; spaces and "&" taken out, the product is
    # its archive key whichever way the listing spells it, percent-encoded
    # since January 2027.
    html = html.replace("\\u0026", "&").replace("&amp;", "&")
    known = {c.key: c.contract_id for c in _CONTRACTS}
    keys = {re.sub(r"[\s&]", "", unquote(name)) for name in _LISTED_RE.findall(html)}
    return {known.get(key, key) for key in keys}


# ---- snapshot parser ---------------------------------------------------------


def parse_snapshot(
    contract_id: str, text: str, source_url: str = _LISTING_URL
) -> SupplierSnapshot:
    """Parse one card's text as pdfplumber lays it out."""
    contract = _contract(contract_id, REGION_FLANDERS)
    month = _card_month(text, contract.name, "particulier")
    cards = split_cards(text)
    if cards is None:
        injection = _injection(text)
    else:
        text, feed_in = cards
        if _card_month(feed_in, f"{contract.name} Injectie", "vlaanderen") != month:
            raise ExtractorError("Elegant: the feed-in card is of another month")
        injection = budget_feed_in(feed_in)
    budget = cards is not None
    energy: EnergyRates = (
        _fixed_energy(text, budget=budget)
        if contract.kind == "fixed"
        else _variable_energy(text, budget=budget)
    )
    taxes = regional_tax_overlay(
        text,
        supplier="Elegant",
        region=REGION_FLANDERS,
        excise=(_EXCISE_RE,),
        renewables=(_GSC_RE, _WKK_RE),
        # The Budget prices include both levies, and the card prints neither.
        levy=0.0 if budget else None,
        contribution=_CONTRIBUTION_RE,
        fund=_FUND_RE,
    )
    forfait = _PV_FORFAIT_RE.search(text)
    return with_vat_basis(
        SupplierSnapshot(
            supplier=_SUPPLIER,
            contract=contract_id,
            energy=energy,
            injection=injection,
            dsos=_dsos(text),
            taxes=replace(taxes, renewables_in_energy=budget),
            source_url=source_url,
            publication_label=f"{NL_MONTHS[month.month - 1]} {month.year}",
            valid_until=end_of_month(month.year, month.month),
            supplier_prosumer_eur_per_kva_year=(
                to_float(forfait.group(1)) * 12.0 if forfait else None
            ),
            minimum_fee=minimum_fee(text),
        ),
        printed_vat_rate(text, _VAT_RE),
        # The consumption formula carries its own "x 1,06".
        grossed=False,
    )


def _card_month(text: str, product: str, segment: str) -> date:
    """The month the card is for, once it is shown to be the ``product``'s own,
    for the ``segment`` its heading names.

    Flex and ComfortFlex print the same figures, so nothing below the heading
    would tell one card from the other, and the non-residential edition of
    each prints the same layout.
    """
    match = _HEADING_RE.search(text)
    if match is None:
        raise ExtractorError("Elegant: card heading not found")
    name, sold_to = " ".join(match.group("name").split()), match.group("segment")
    if name != product or sold_to.casefold() != segment:
        raise ExtractorError(
            f"Elegant: card is for {name} {sold_to}, "
            f"not {product} {segment.capitalize()}"
        )
    month = _MONTH_NUMBERS.get(match.group("month").lower())
    if month is None:
        raise ExtractorError(f"Elegant: unknown month {match.group('month')!r}")
    return date(int(match.group("year")), month, 1)


def _fee(text: str) -> float:
    match = _FEE_RE.search(text)
    if match is None:
        raise ExtractorError("Elegant: yearly fixed fee not found")
    return to_float(match.group(1))


def _monthly_block(text: str) -> str:
    start = text.find(_MONTHLY_START)
    end = text.find(_MONTHLY_END, start)
    if start < 0 or end < 0:
        raise ExtractorError("Elegant: monthly price table not found")
    return text[start:end]


def _printed_rates(text: str) -> list[float]:
    """The single, peak, off-peak and exclusive night rates the card prints,
    in EUR/kWh."""
    row = numeric_row(_monthly_block(text), "Afname", 4)
    if row is None:
        raise ExtractorError("Elegant: printed consumption rates not found")
    return [to_float(value) / 100.0 for value in row]


def _fixed_energy(text: str, *, budget: bool) -> FixedRates:
    single, peak, offpeak, night = (budget_rates if budget else _printed_rates)(text)
    return FixedRates(
        single=single,
        peak=peak,
        offpeak=offpeak,
        exclusive_night=night,
        yearly_fixed_fee=_fee(text),
    )


def _require_unit(unit: str | None, what: str) -> None:
    """Refuse a card stating ``what`` in another unit than c€/kWh, the only
    one its cards have printed, or in none."""
    if unit != _UNIT:
        raise ExtractorError(
            f"Elegant: {what} stated in {unit or 'no unit'}, expected {_UNIT}"
        )


def _index_unit(text: str, pattern: re.Pattern[str]) -> str | None:
    """The unit footnote (5) states for the index ``pattern`` reads, or None
    where the card no longer prints the sentence."""
    lead = _INDEX_LEAD_RE.search(text)
    if lead is None:
        return None
    return stated_unit(text, pattern, lead.span(), after=_INDEX_UNIT_REACH)


def _variable_energy(text: str, *, budget: bool) -> VariableRates:
    """The four registers' formulas and the rates printed at last month's
    index.

    The formula is in c€/kWh against an index in c€/kWh, as its column
    heading and footnote (5) state, so against a mean in EUR/kWh the factor
    keeps its value and the base goes from cents to euros; both are grossed
    by the multiplier the formula prints. Every register carries its own
    pair, piek and dal apart, so each is read on its own row.
    """
    if budget:
        require_formula_unit(text)
    pairs: dict[str, tuple[float, float]] = {}
    formulas: list[str] = []
    for slot, pattern in _ENERGY_RES.items():
        match = pattern.search(text)
        if match is None:
            raise ExtractorError(f"Elegant: {slot} consumption formula not found")
        if not budget:
            _require_unit(
                stated_unit(
                    text, _ENERGY_UNIT_RE, match.span(1), before=_ENERGY_UNIT_REACH
                ),
                f"{slot} consumption formula",
            )
        factor, sign, base, vat = match.groups()
        multiplier = to_float(vat)
        pairs[slot] = (
            to_float(factor) * multiplier,
            parse_sign(sign) * to_float(base) / 100.0 * multiplier,
        )
        formulas.append(" ".join(match.group(0).split()))
    if not budget:
        _require_unit(_index_unit(text, _REK_UNIT_RE), "EPEXDAMREK")
    single, peak, offpeak, night = (budget_rates if budget else _printed_rates)(text)
    return VariableRates(
        current=single,
        peak=peak,
        offpeak=offpeak,
        exclusive_night=night,
        yearly_fixed_fee=_fee(text),
        formula=" · ".join(formulas) + " c€/kWh",
        formula_factor=pairs["single"][0],
        formula_base=pairs["single"][1],
        formula_factor_peak=pairs["peak"][0],
        formula_base_peak=pairs["peak"][1],
        formula_factor_offpeak=pairs["offpeak"][0],
        formula_base_offpeak=pairs["offpeak"][1],
        formula_factor_exclusive_night=pairs["exclusive_night"][0],
        formula_base_exclusive_night=pairs["exclusive_night"][1],
        # EPEXDAMREK is the plain mean, so the coefficients resolve on it and
        # not on a load-weighted one.
        month_indexed=True,
    )


def _injection(text: str) -> InjectionRates:
    """The feed-in formula on the delivery month's EPEXDAMSPP, with the rate
    printed at last month's as the fallback, both once per register."""
    formulas = []
    for pattern in _INJECTION_FORMULA_RES:
        match = pattern.search(text)
        if match is None:
            raise ExtractorError("Elegant: feed-in formula not found")
        _require_unit(
            stated_unit(
                text, _INJECTION_UNIT_RE, match.span(1), before=_INJECTION_UNIT_REACH
            ),
            "feed-in formula",
        )
        factor, sign, base = match.groups()
        formulas.append((to_float(factor), parse_sign(sign) * to_float(base)))
    _require_unit(_index_unit(text, _SPP_UNIT_RE), "EPEXDAMSPP")
    printed = _INJECTION_PRINTED_RE.search(_monthly_block(text))
    if printed is None:
        raise ExtractorError("Elegant: printed feed-in rate not found")
    current = one_credit(printed.groups(), formulas)
    factor, base = formulas[0]
    return InjectionRates(
        # Residential feed-in is VAT-exempt, as the card's footnote says, so
        # neither the rate nor the formula is grossed.
        current=current,
        factor=factor,
        base=base / 100.0,
        formula=f"{factor} x EPEXDAMSPP {base:+} c€/kWh",
        spp_indexed=True,
    )


def _dsos(text: str) -> dict[str, DsoOverlay]:
    """The digital meter's half of the network table, and the classic
    meter's prosumer rate.

    A row reads the digital meter's capacity, distribution and
    exclusive-night rates, then the classic meter's three and its prosumer
    rate. An area whose row does not read is left out, which ``fetch``
    refuses for the live card and ``fetch_for_month`` for the running
    month's, while a past month's card keeps its short table
    (``require_every_area``).
    """
    data = _DATA_MANAGEMENT_RE.search(text)
    if data is None:
        raise ExtractorError("Elegant: data management fee not found")
    out: dict[str, DsoOverlay] = {}
    for label, key in _AREAS.items():
        row = numeric_row(text, label, 7, after=_NETWORK_START, before=_NETWORK_END)
        if row is None:
            continue
        capacity, single, night, _, _, _, prosumer = (to_float(v) for v in row)
        out[key] = DsoOverlay(
            distribution_single=single / 100.0,
            distribution_exclusive_night=night / 100.0,
            # The table is headed "Transport- en distributiekosten": one rate
            # holding both, as on every Flemish card.
            transport=0.0,
            data_management_per_year=to_float(data.group(1)),
            capacity_eur_per_kw_year=capacity,
            prosumer_eur_per_kva_year=prosumer,
        )
    return out


EXTRACTOR = SupplierExtractor(
    id=_SUPPLIER,
    label="Elegant",
    sweep_cost_s=1.8,
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.name,
            kind=c.kind,
            regions=_FLANDERS_ONLY,
            spot_indexed_injection=True,
            month_indexed_energy=c.kind == "variable",
            withdrawn=c.withdrawn,
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
    settles_on_next_card=True,
)

__all__ = [
    "EXTRACTOR",
    "discover",
    "fetch",
    "fetch_for_month",
    "parse_snapshot",
    "probe",
    "published_indices",
]
