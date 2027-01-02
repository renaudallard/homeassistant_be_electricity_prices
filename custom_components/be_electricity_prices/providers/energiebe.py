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

"""energie.be dynamic and variable tariff extractors.

energie.be publishes its tariff cards as PDFs. The dynamic residential card
(Elektriciteit dynamisch tarief particulier) is served at one stable document
API URL whose content is replaced monthly; a GET 302-redirects to the versioned
Azure blob and aiohttp follows it, so that fetch is the single-URL DATS 24
shape with no archive and no cheap probe.

The variable card (Elektriciteit particulier online) has no such document key.
Its URL is resolved from the site's own contracts endpoint, which names the
current PDF per product. The sibling document key that looks like it should
serve it, ``?key=Tariffs``, is a DEAD LEGACY LINK: it still answers 200 with a
card from April 2024 carrying the pre-merger 10-area Fluvius naming and two
years of superseded network tariffs, and only the site footer still points at
it. It must never be used as a fallback. Today it would fail rather than
mis-bill - its older layout prints the formulas unparenthesised and in EUR/MWh,
so four mandatory rows raise and only 4 of its 10 DSO rows read - but that is
the layout's doing, not a safeguard, and the DSO rows it DOES parse are the
2024 ones.

The dynamic card bundles a residential and a professional block in one PDF;
only the residential ("particulier") section is parsed. The variable card
publishes the professional block as a separate PDF, so its residential cut is
a no-op. Unlike Frank Energie and Bolt, energie.be prints its energy and
injection formulas against Belpex in c€/kWh (not EUR/MWh), so the spot
coefficient is NOT scaled by 10.

Region: Flanders only (all 8 Fluvius sub-areas).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from datetime import date

import aiohttp

from ..const import (
    FLUVIUS_KEYS,
    LISTING_MAX_BYTES,
    REGION_FLANDERS,
    VAT_RATE_REDUCED,
)
from ._energiebe_overlays import _extract_dsos, _extract_taxes
from ._energiebe_row import PriceRow, price_row, price_row_by_position
from ._links import on_hosts
from ._minimum_fee import minimum_fee
from ._parse import (
    SIGN_CHARS,
    parse_sign,
    require_every_area,
    running_month_short_of_an_area,
    stated_unit,
    to_float,
)
from ._pdf import (
    NL_MONTHS,
    NUM_NO_THOUSANDS,
    _pdf_text,
    download_each_card_once,
    fetch_pdf_text,
    fetch_pdf_text_layout,
    fetch_text,
    is_transient_fetch_error,
)
from ._pdf_render import extract_pdf_text_words
from ._rates import (
    Contract,
    DynamicRates,
    EnergyRates,
    FixedRates,
    InjectionRates,
    SpotMonthlyRates,
)
from ._validity import (
    archive_validity_check,
    parse_valid_until,
)
from ._vat_basis import vat_basis
from .base import (
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    no_card_listed,
)

_LOGGER = logging.getLogger(__name__)

# The document API 302-redirects this key to the current month's blob PDF;
# the content is replaced in place, so the URL is stable across months.
_CARD_URL = (
    "https://energie-production-api.azurewebsites.net"
    "/api/v1/data/document?key=DynamicTariffs"
)

# The site's Angular front end reads its own origin for the API, and the
# azurewebsites host behind it answers 401 on this path, so the www host is
# the address, not a convenience mirror. The JSON names the CURRENT PDF for
# every product; the blob it points at is replaced in place each month.
_CONTRACTS_URL = "https://www.energie.be/api/v1/data/contracts"
# Each contract's residential entry named its card as tariffDocument until
# 17 December 2026. It now names one per energy and leg: electricityDocument,
# injectionDocument (variable and dynamic only), gasDocument (variable and
# fixed only) and the
# electricity card with the feed-in page after it, the one read here.
_CARD_DOCUMENT = "elecAndInjectionCombinedDocument"
# The key it was named by before, which the card archive's rows of September
# to mid-December 2026 hold, read where the entry names no card by the new one.
_FORMER_CARD_DOCUMENT = "tariffDocument"
# Where the contracts and archive APIs' documents sit: every card they
# named in the archive and on 2026-11-06 was a blob on this host.
_CARD_HOSTS = frozenset({"energie.blob.core.windows.net"})

_CONTRACT_ID = "energiebe_dynamic"
_CONTRACT_LABEL = "energie.be Dynamisch"
_VARIABLE_ID = "energiebe_variable"
_VARIABLE_LABEL = "energie.be Variabel"
_FIXED_ID = "energiebe_fixed"
_FIXED_LABEL = "energie.be Vast"
_ENERGIEBE_REGIONS = frozenset({REGION_FLANDERS})
_VALID_IDS = frozenset({_CONTRACT_ID, _VARIABLE_ID, _FIXED_ID})
# The contracts API's own tariffType per contract id; the residential
# electricity document of that entry is the card.
_TARIFF_TYPE = {_VARIABLE_ID: "Variable", _FIXED_ID: "Fixed"}

# The month-scoped archive, one PDF per month per product, 34 months back to
# November 2023 and published in arrears: the "augustus 2026" card appeared on
# this listing in the first days of September. The running month was
# therefore not on it, and a miss for that month means "not yet" rather than
# "never" (_snapshot_for_month keeps a None row provisional and asks again). Unlike the contracts API above, this one names every product by the
# same tariffType word, the dynamic one included. Since 17 December 2026 it
# ignores that word and lists every product, each row naming its own in
# tariffTypeEnumValue, and the running month is on it too.
_ARCHIVE_URL = (
    "https://www.energie.be/api/v1/data/tariff-cards"
    "?isProfessional=false&tariffType={tariff_type}"
)
_ARCHIVE_TARIFF_TYPE = {
    _CONTRACT_ID: "Dynamic",
    _VARIABLE_ID: "Variable",
    _FIXED_ID: "Fixed",
}

# Belgian residential electricity VAT. energie.be quotes its energy and
# injection formulas "(excl. BTW)" while stating every other value on the
# card is VAT-inclusive, so only the energy leg is scaled to the same
# VAT-inclusive basis (vat_rate stays 0.0, matching Frank). Verified against
# the card's own printed price: 11,93 c€/kWh (incl. VAT) equals
# (1,04 x 10,34 + 0,50) x 1,06. The card's only printed percentage (21% on
# energiedelen) is unrelated, so the formula is grossed by the residential
# rate as an assumption, recorded on the snapshot (assumed_vat_rate) for
# _resolve_snapshot to rescale to the delivery month's rate.
_VAT_MULT = 1.0 + VAT_RATE_REDUCED

# Only the residential block is priced; the card appends a professional block
# whose GSC/WKK, taxes and DSO rows differ. Cut at the professional section
# header so no professional row leaks into a residential snapshot. The header
# is "Elektriciteit dynamisch tarief professioneel online - september 2026"
# until September 2026 and drops "tarief" from October. It is matched with
# its month: the residential page's list of current products also names
# "Elektriciteit dynamisch professioneel online", and cutting there would
# lose nothing today but would hang on a list nobody keeps in order. From
# November 2026 the block opens "Tariefkaart november 2026 - Professioneel".
_PROF_HEADER_RE = re.compile(
    r"Elektriciteit\s+dynamisch\s+(?:tarief\s+)?professioneel(?:\s+online)?"
    r"\s*[–\-]\s*[A-Za-z]+\s*20\d{2}"
    r"|Tariefkaart\s+[A-Za-z]+\s+20\d{2}\s*[–\-]\s*Professioneel",
    re.IGNORECASE,
)

# Accept both decimal separators: a dot-decimal re-render must not truncate a
# mandatory value to its integer part (matches the sibling extractors).
_NUM = NUM_NO_THOUSANDS

# The dynamic card indexes on the bare "Belpex", the variable one on the
# monthly "Belpex_RLP"; the formula is otherwise printed identically, so one
# pattern reads both and the caller decides what shape to build from it.
#
# The parameter name is CAPTURED, not just tolerated, because it is the only
# thing in the text that says which product this card is for. Accepting either
# spelling for either contract means a card served at the wrong URL parses
# silently into the other product's coefficients - a dynamic entry billing the
# variable formula against the per-slot spot. This supplier already serves one
# stale card at a legacy key, so a mixed-up URL is not hypothetical, and the
# failure is a wrong price rather than a missing one.
#
# The colon and the blanks after it are one optional piece: as runs of blanks
# either side of an optional colon, a run of blanks was split between the two
# in every way before the bracket failed.
_ENERGY_RE = re.compile(
    rf"formule\s*\(excl\.?\s*BTW\)\s*(?::\s*)?"
    rf"\(\s*{_NUM}\s*x\s*Belpex(?P<rlp>_RLP)?\s*([{SIGN_CHARS}])\s*{_NUM}\)",
    re.IGNORECASE,
)
# The unit label "(c€/kWh)" is interleaved between "de formule:" and the
# parenthesised injection formula, so anchor on the section header both cards
# share and skip to the first "(factor x Belpex +/- base)" that follows. The
# body wording differs ("injectievergoeding" on the dynamic card,
# "terugleververgoeding" on the variable one) and the header does not. The
# formula is looked for up to the next header: a card of headers with no
# formula after them was read to its end again from each, and a header
# stopped short leaves the formula to the next, which reads the same.
_INJECTION_RE = re.compile(
    r"Terugleveringsvergoeding(?:(?!Terugleveringsvergoeding).)*?"
    rf"(\(\s*{_NUM}\s*x\s*Belpex(?P<spp>_SPP)?\s*([{SIGN_CHARS}])\s*{_NUM}\))",
    re.IGNORECASE | re.DOTALL,
)
# From November 2026 the card prints its prices in one row, the values on
# the line under their column heads, and its formulas in three columns of
# running text. pdfplumber's layout reading runs those columns together line
# by line and breaks the formulas apart, so on that card they are read off
# the plain reading, where each sentence is whole, and so is the price row
# (``_energiebe_row.py``): ``fetch`` reads it when the layout reading shows
# the row's heading line.
_ROW_HEADS_RE = re.compile(
    r"^Energieprijs[ \t]+Vaste[ \t]+vergoeding[ \t]+Terugleveringsvergoeding"
    r"[ \t]+GSC[ \t]+WKK[ \t]*$",
    re.MULTILINE,
)
# The cards put up on 16 December 2026 drop the feed-in from that line and
# print it on a page of its own: their row is read off the word positions
# (``_energiebe_row.price_row_by_position``), their sentences and the feed-in
# off the plain reading.
_WORD_ROW_HEADS_RE = re.compile(
    r"^Energieprijs[ \t]+Vaste[ \t]+vergoeding[ \t]+GSC[ \t]+WKK[ \t]*$",
    re.MULTILINE,
)
# That card's feed-in formula, by its own sentence: "injectievergoeding op
# kwartierbasis volgens de formule: (1,01 x Belpex – 0,98)" on the dynamic
# card, "terugleververgoeding volgens de formule: (0,60 x Belpex_SPP –
# 0,80)" on the variable one. The heading _INJECTION_RE starts from now
# heads the price row, above the energy formula. Same groups. The sentence is
# read up to the next word that could start one: a run of those words with no
# formula after them was read to the next parenthesis again from each, and a
# word stopped short leaves its formula to the next, which reads the same.
# The December 2026 variable card drops the closing parenthesis, "(0,60 x
# Belpex_SPP – 0,80 c€/kWh.", so the base may end the formula where its unit
# follows on the same line.
_INJECTION_WORD = (
    r"(?:injectievergoeding|terugleververgoeding|terugleveringsvergoeding)"
)
_INJECTION_SENTENCE_RE = re.compile(
    rf"{_INJECTION_WORD}(?:(?!{_INJECTION_WORD})[^()])*?"
    r"volgens\s+de\s+formule\s*:\s*"
    rf"(\(\s*{_NUM}\s*x\s*Belpex(?P<spp>_SPP)?\s*([{SIGN_CHARS}])\s*{_NUM}"
    r"(?:\)|(?=[ \t]+c€/kWh)))",
    re.IGNORECASE,
)
# The unit a formula is in, printed right after its closing parenthesis:
# "(1,12 x Belpex_RLP + 0,80) c€/kWh.". Every card from December 2025 to
# November 2026, all three products and both templates, prints "c€/kWh"
# there; the plain reading of the November 2026 dynamic card breaks it
# after the slash, so whitespace inside it does not count. Restated in
# EUR/MWh the formulas would parse clean with every base ten times too
# large, so one stated in anything else, or in nothing, is refused. The
# unit must follow the parenthesis itself, or the base where the parenthesis
# is missing (_INJECTION_SENTENCE_RE): on the layout reading the price
# column's own "(c€/kWh)" heading is on the next line.
_FORMULA_UNIT_RE = re.compile(r"(?<=[)\d])\s*+([^\s/()]++\s*+/\s*+[kM]Wh)")
# The unit of the index the factor multiplies, given with the index value the
# printed price is worked out at: "Weergegeven prijs gebaseerd op de VNR
# methodologie: 15,09 c€/kWh." on the dynamic card, "op basis van de
# ingeschatte index (VNR methodologie): 15,09 c€/kWh." on the other two. On
# the same cards each formula's own statement ends 72 to 151 characters after
# it, spelled "c€/kWh" or, with the c against the figure, "11,56c €/kWh",
# and the other formula's is never nearer than 384. Each run is taken whole,
# so a statement is read once and a figure is never cut to start the unit.
_INDEX_UNIT_RE = re.compile(
    r"methodologie\)?\s*:\s*(?>\d+(?:[.,]\d+)?)\s*+"
    r"([^\s\d/]++(?:\s++[^\s\d/]++)?\s*+/\s*+[kM]Wh)"
)
# That index value itself, which an indexed card of the November 2026
# template prints its price at: "(1,02 x Belpex + 0,34) c€/kWh. Weergegeven
# prijs gebaseerd op de VNR methodologie: 16,86 c€/kWh." over 18,59 in the
# price row of the December 2026 dynamic card, (1,02 x 16,86 + 0,34) x 1,06.
# The index and the price are each rounded to the cent, so the November and
# December dynamic and variable cards print it 0,001 to 0,008 c€/kWh off,
# within _PRICE_TOLERANCE.
_INDEX_VALUE_RE = re.compile(r"methodologie\)?\s*:\s*(\d+(?:[.,]\d+)?)")
_INDEX_REACH = 200
_PRICE_TOLERANCE = 0.02
# The fixed card prints a rate where the other two print a formula. The column
# label is identical on all three, so the rate alone cannot say which card this
# is; _extract_fixed_energy pairs it with the wording below and with the
# ABSENCE of an indexation formula.
_FIXED_ENERGY_RE = re.compile(rf"Energieprijs\s+{_NUM}", re.IGNORECASE)
_VASTE_PRIJS_RE = re.compile(r"energieprijs\s+is\s+een\s+vaste\s+prijs", re.IGNORECASE)
# A figure that opens its line has its unit in the bracket on the line under
# it: "20,05 looptijd van het contract ." over "(c€/kWh)" under the fixed
# card's "Energieprijs", and "3,97 een variabele terugleververgoeding ..."
# over "(c€/kWh)" under every card's "Zonnestroom", up to October 2026. It is
# the only statement of either's unit, and a price restated in €/kWh would
# read a hundredth of itself, so only "c€/kWh" is taken.
_UNIT_BELOW_RE = re.compile(r"[^\n]*\n[ \t]*\(([^()\n]{0,30})\)")


def _require_unit_below(text: str, figure: re.Match[str], what: str) -> None:
    """Refuse ``figure`` unless the line under its own states "(c€/kWh)"."""
    below = _UNIT_BELOW_RE.match(text, figure.end())
    unit = None if below is None else below.group(1)
    if unit != "c€/kWh":
        raise ExtractorError(
            f"energie.be: the {what} is in {unit!r}, expected 'c€/kWh'"
        )


# The printed monthly indicative, left of the formula in its own column. The
# sign is captured: this formula (0,60 x Belpex_SPP - 0,80) prints NEGATIVE
# whenever Belpex_SPP falls below 1,33 c€/kWh, and the lowest value in
# energie.be's own published table is 1,65. A sign-blind pattern would not
# mis-price such a card, it would fail to read it at all and take the whole
# contract offline - the opposite of what InjectionRates and _validate_injection
# both say a monthly indicative is allowed to do. The blanks before the sign
# are taken whole, as on the price row.
_INJECTION_CURRENT_RE = re.compile(
    rf"Zonnestroom\s++([{SIGN_CHARS}]?)\s*{_NUM}", re.IGNORECASE
)
# The fee's number is followed by its "(EUR/jaar)" unit, which the dynamic card
# puts on the next line and the variable card puts on the next line too - but
# with a wrapped sentence of body text in between, on the number's own line. So
# allow the rest of that line and AT MOST one newline before the unit.
# The unit itself stays `\([^)]*jaar`, matching the tax regexes below: the same
# cards render the sibling energy-fund unit as "(€/maand )" with a stray space,
# and pinning the € glyph exactly would take both contracts offline over a
# renderer quirk, since a missing fee is fatal.
#
# The number is read whole, the rest of its line up to the next label at most,
# the line break and the blanks after it as one optional piece, and the unit
# as the bracket holding "jaar" with no other bracket in it. Shared with the
# rest of the line, a long number was read again from every digit; with the
# rest of the line and the blanks after it both free to take them, a run of
# blanks was split between the two in every way; with the bracket open to the
# next closing one, a line of opening brackets was read to its end again from
# each; and run to the end of the line, a line of labels was read again from
# every one.
_FEE_RE = re.compile(
    rf"Vaste\s+vergoeding\s+(?>{_NUM})(?:(?!Vaste\s+vergoeding\s+\d)[^\n])*"
    r"(?:\n\s*)?\([^()]*jaar",
    re.IGNORECASE,
)
# The residential title, "Elektriciteit [dynamisch tarief|vast] particulier
# online - juni 2026" until September 2026. The October dynamic card dropped
# "tarief particulier" ("Elektriciteit dynamisch online - oktober 2026"), and
# its list of current products names the other two "Elektriciteit online" and
# "Elektriciteit vast online", so every word but "online" is optional. The
# professional title says "professioneel", which none of them allows.
_LABEL_RE = re.compile(
    r"Elektriciteit\s+(?:dynamisch\s+)?(?:tarief\s+)?(?:vast\s+)?"
    r"(?:particulier\s+)?online\s*[–\-]\s*([A-Za-z]+)\s*(20\d{2})",
    re.IGNORECASE,
)
# From November 2026 the month has a title line of its own,
# "Tariefkaart november 2026 - Particulier".
_TITLE_RE = re.compile(
    r"Tariefkaart\s+([A-Za-z]+)\s+(20\d{2})\s*[–\-]\s*Particulier", re.IGNORECASE
)


# ---- public entry points -----------------------------------------------------


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> SupplierSnapshot:
    if contract_id not in _VALID_IDS:
        raise ExtractorError(f"unknown energie.be contract {contract_id!r}")
    if region != REGION_FLANDERS:
        raise ExtractorError("energie.be only operates in Flanders")
    url = _CARD_URL
    if contract_id in _TARIFF_TYPE:
        url = await _resolve_card_url(session, _TARIFF_TYPE[contract_id])
    # One download for the two readings a card of the November 2026 template
    # needs.
    with download_each_card_once():
        text = await fetch_pdf_text_layout(session, url)
        snap = parse_snapshot(
            text,
            url,
            contract_id,
            plain=await _plain(session, url, text),
            words=await _words(session, url, text),
        )
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("energie.be", snap, FLUVIUS_KEYS)
    return snap


async def _resolve_card_url(session: aiohttp.ClientSession, tariff_type: str) -> str:
    """URL of the current residential card for ``tariff_type``, from the
    contracts API ("Variable" or "Fixed"; the dynamic product has its own
    document key and does not come through here).

    Raises rather than falling back to any other card. The obvious fallback,
    the ``?key=Tariffs`` document key, still serves an April 2024 card whose
    DSO table lists sub-areas that no longer exist. It does not currently
    parse - four mandatory rows fail on its older layout - but that is an
    accident of the layout, not a safeguard: the day it re-templates, a
    fallback would start billing two-year-old network tariffs in silence.
    Being offline for a tick is the better failure.

    Every shape the endpoint can answer with is funnelled into ExtractorError.
    Callers catch that and nothing else, so a stray TypeError from a payload
    that is well-formed JSON but the wrong shape would escape the extractor
    contract and surface as an unhandled error instead of a failed fetch.
    """
    body = await fetch_text(
        session, _CONTRACTS_URL, timeout=15, limit=LISTING_MAX_BYTES
    )
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as err:
        raise ExtractorError(f"energie.be contracts API parse error: {err}") from err
    contracts = payload.get("contracts") if isinstance(payload, dict) else None
    if not isinstance(contracts, list):
        raise ExtractorError(
            "energie.be contracts API parse error: no 'contracts' list in the response"
        )
    listed: dict[str, str] = {}
    for contract in contracts:
        if not isinstance(contract, dict):
            continue
        residential = contract.get("contractTypeElRes")
        url = (
            residential.get(_CARD_DOCUMENT) or residential.get(_FORMER_CARD_DOCUMENT)
            if isinstance(residential, dict)
            else None
        )
        # A non-string here would be str()-ed into a nonsense URL and fetched,
        # and a document off _CARD_HOSTS is no card of energie.be's; treat
        # either as a missing card instead.
        if isinstance(url, str) and on_hosts(url, _CARD_HOSTS) is not None:
            listed.setdefault(str(contract.get("tariffType")), url)
    if tariff_type not in listed:
        raise no_card_listed(
            _CONTRACTS_URL,
            f"energie.be: no residential {tariff_type} card in contracts API",
            listed,
        )
    return listed[tariff_type]


async def _resolve_archive_url(
    session: aiohttp.ClientSession, tariff_type: str, month_first: date
) -> str | None:
    """URL of the archived residential card for ``month_first``, or ``None``
    when the listing has no row for that month.

    Same defensive shape checks as :func:`_resolve_card_url`, and for the
    same reason: a payload that is JSON but not the expected shape must read
    as a failed fetch, never escape as a TypeError. A month the listing lacks
    is not a failure, it is the archive's answer.
    """
    body = await fetch_text(
        session,
        _ARCHIVE_URL.format(tariff_type=tariff_type),
        timeout=15,
        limit=LISTING_MAX_BYTES,
    )
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as err:
        raise ExtractorError(f"energie.be archive API parse error: {err}") from err
    cards = payload.get("tariffCards") if isinstance(payload, dict) else None
    if not isinstance(cards, list):
        raise ExtractorError(
            "energie.be archive API parse error: no 'tariffCards' list in the response"
        )
    wanted = f"{month_first.year:04d}/{month_first.month:02d}"
    for card in cards:
        if not isinstance(card, dict) or card.get("date") != wanted:
            continue
        # A row naming no product is the one tariffType asked for, as every
        # row was before the listing answered them all.
        if card.get("tariffTypeEnumValue", tariff_type) != tariff_type:
            continue
        # The month's electricity card held the feed-in until the cards of
        # 16 December 2026, which keep it in the combined one.
        url = card.get(_CARD_DOCUMENT, card.get("electricityDocument"))
        if isinstance(url, str) and on_hosts(url, _CARD_HOSTS) is not None:
            return url
    return None


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card energie.be published for one past month, or ``None``.

    This is what lets a contract start date do its work on this supplier: a
    customer who signed in June 2026 is on the June card's formula for a year
    (the card says the agreement runs one year), and without an archive the
    start date left the entry on whichever card is current, so a July signing
    was billed September's 1,02 x Belpex + 0,49 instead of June's 1,04 x
    Belpex + 0,50. The signing-month card also carries the feed-in
    coefficients the cohort locked in, and the year-to-date walk bills each
    past month on its own card rather than on today's as a proxy.

    The card prints no validity date, so the cross-check is the month name
    the card prints in its title ("particulier online - juni 2026", from
    October 2026 "dynamisch online - oktober 2026").
    Every failure but a transient one, which the month cache asks again, is
    swallowed: this runs inside the year-to-date walk, and one month that is
    missing, unreadable (the mid-2025 cards are page images) or misfiled must
    not take the whole year down.
    """
    if contract_id not in _VALID_IDS or region != REGION_FLANDERS:
        return None
    first = date(year_month.year, year_month.month, 1)
    try:
        url = await _resolve_archive_url(
            session, _ARCHIVE_TARIFF_TYPE[contract_id], first
        )
        if url is None:
            return None
        with download_each_card_once():
            text = await fetch_pdf_text_layout(session, url)
            snap = parse_snapshot(
                text,
                url,
                contract_id,
                plain=await _plain(session, url, text),
                words=await _words(session, url, text),
            )
    except ExtractorError as err:
        # A timeout, a reset or a 5xx says nothing about the month: raise,
        # so the month cache retries it instead of caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return None
    if running_month_short_of_an_area(snap.dsos, FLUVIUS_KEYS, first):
        return None
    return archive_validity_check(snap, text, first, month_names=NL_MONTHS)


# ---- snapshot parser ---------------------------------------------------------


async def _plain(session: aiohttp.ClientSession, url: str, text: str) -> str | None:
    """The plain reading of the card at ``url`` when ``text``, its layout
    reading, is of the November 2026 template or a later one, else None."""
    section = _residential(text)
    if _ROW_HEADS_RE.search(section) is None and (
        _WORD_ROW_HEADS_RE.search(section) is None
    ):
        return None
    return await fetch_pdf_text(session, url)


async def _words(session: aiohttp.ClientSession, url: str, text: str) -> str | None:
    """The word-position reading of the card at ``url`` when ``text``, its
    layout reading, is of a card put up from 16 December 2026, else None:
    off the download and memo the other readings share, as their own
    variant."""
    if _WORD_ROW_HEADS_RE.search(_residential(text)) is None:
        return None
    return await _pdf_text(
        session, url, variant="words", timeout=30, render=extract_pdf_text_words
    )


def parse_snapshot(
    text: str,
    source_url: str,
    contract_id: str = _CONTRACT_ID,
    publication_label: str = "",
    plain: str | None = None,
    words: str | None = None,
) -> SupplierSnapshot:
    """Parse a card from ``text``, its layout reading. A card of the November
    2026 template also needs ``plain``, its plain reading, where its price
    row, sentences and formulas come out whole (see ``_energiebe_row.py``),
    and one put up from 16 December 2026 ``words`` as well, its word-position
    reading, where its price row is read."""
    section = _residential(text)
    variable = contract_id == _VARIABLE_ID
    fixed = contract_id == _FIXED_ID
    row: PriceRow | None = None
    formulas = section
    if _ROW_HEADS_RE.search(section) is not None:
        if plain is None:
            raise ExtractorError("energie.be: card read without its plain text")
        formulas = _residential(plain)
        row = price_row(formulas)
    elif _WORD_ROW_HEADS_RE.search(section) is not None:
        if plain is None or words is None:
            raise ExtractorError(
                "energie.be: card read without its plain text and word positions"
            )
        formulas = _residential(plain)
        row = price_row_by_position(words, formulas)
    if fixed:
        energy: EnergyRates = _extract_fixed_energy(formulas, row)
    else:
        fee = _yearly_fee(section) if row is None else row.fee
        indexed: DynamicRates | SpotMonthlyRates
        if variable:
            indexed = _extract_variable_energy(formulas, fee)
        else:
            indexed = _extract_energy(formulas, fee)
        if row is not None:
            _require_printed_price(formulas, indexed, row.energy)
        energy = indexed
    if row is None:
        injection = (
            _extract_monthly_injection(section)
            if (variable or fixed)
            else _extract_injection(section)
        )
    elif variable or fixed:
        injection = _extract_monthly_injection(
            formulas, _INJECTION_SENTENCE_RE, row.feed_in
        )
    else:
        injection = _extract_sentence_injection(formulas)
    # Summed as the shared reader sums the levies it reads itself.
    levy = None if row is None else row.gsc / 100.0 + row.wkk / 100.0
    # The card states no residential rate, so the dynamic and variable
    # formulas were grossed on an assumed one; the fixed rate is printed.
    card_vat, assumed_vat = vat_basis(None, energy)
    return SupplierSnapshot(
        supplier="energiebe",
        contract=contract_id,
        energy=energy,
        dsos=_extract_dsos(section),
        taxes=replace(
            _extract_taxes(section, levy),
            card_vat_rate=card_vat,
            assumed_vat_rate=assumed_vat,
        ),
        source_url=source_url,
        publication_label=publication_label or _publication_label(section),
        valid_until=parse_valid_until(section),
        injection=injection,
        minimum_fee=minimum_fee(formulas),
    )


def _residential(text: str) -> str:
    """Return the residential slice, dropping the professional block."""
    m = _PROF_HEADER_RE.search(text)
    return text[: m.start()] if m and m.start() > 0 else text


def _publication_label(text: str) -> str:
    m = _LABEL_RE.search(text) or _TITLE_RE.search(text)
    return f"{m.group(1).lower()} {m.group(2)}" if m else ""


def _require_cents_per_kwh(text: str, formula: tuple[int, int], leg: str) -> None:
    """Refuse the ``leg`` formula at ``formula``, its offsets in ``text``,
    unless the card states it and its index in c€/kWh, the scale both are
    read on. The formula's unit ends 7 or 8 characters after the
    parenthesis on every card."""
    for what, pattern, after in (
        ("unit", _FORMULA_UNIT_RE, 16),
        ("index unit", _INDEX_UNIT_RE, 200),
    ):
        unit = stated_unit(text, pattern, formula, after=after)
        if unit is None or "".join(unit.split()) != "c€/kWh":
            raise ExtractorError(
                f"energie.be: the {leg} formula's {what} is {unit!r}, expected 'c€/kWh'"
            )


def _require_printed_price(
    text: str, energy: DynamicRates | SpotMonthlyRates, printed: float
) -> None:
    """Refuse an indexed card whose price row is not its formula, as read,
    at the index it names after the formula, in c€/kWh with VAT: a formula
    or a row misread shows there."""
    formula = _ENERGY_RE.search(text)
    index = (
        None
        if formula is None
        else _INDEX_VALUE_RE.search(text, formula.end(), formula.end() + _INDEX_REACH)
    )
    if index is None:
        raise ExtractorError(
            "energie.be: the index the energy price is shown at not found"
        )
    worked = energy.factor * to_float(index.group(1)) + energy.base * 100.0
    if abs(worked - printed) > _PRICE_TOLERANCE:
        raise ExtractorError(
            f"energie.be: the printed energy price {printed} is not the formula's "
            f"{worked:.2f} at the index it names"
        )


def _extract_energy(text: str, fee: float) -> DynamicRates:
    m = _ENERGY_RE.search(text)
    if not m:
        raise ExtractorError("could not parse energie.be energy formula")
    if m.group("rlp"):
        # This is the variable card. Its coefficients are a MONTHLY index;
        # applied to the per-slot spot they would mis-price every hour.
        raise ExtractorError(
            "energie.be: dynamic contract served a Belpex_RLP (variable) card"
        )
    _require_cents_per_kwh(text, (m.start(1), m.end()), "energy")
    factor_pdf = to_float(m.group(1))
    base_cents = parse_sign(m.group(3)) * to_float(m.group(4))
    # energie.be prints Belpex in c€/kWh (not EUR/MWh like Frank / Bolt) and
    # quotes the formula excl. BTW. ENTSO-E spot is EUR/kWh, and
    # Belpex_c€/kWh = spot_EUR/kWh * 100, so:
    #   price_c€/kWh (excl VAT)  = factor_pdf * (spot * 100) + base_cents
    #   price_EUR/kWh (incl VAT) = (factor_pdf * spot + base_cents / 100) * VAT
    # => factor = factor_pdf * VAT ; base = base_cents / 100 * VAT  (no * 10).
    factor = factor_pdf * _VAT_MULT
    base = base_cents / 100.0 * _VAT_MULT
    return DynamicRates(
        factor=factor,
        base=base,
        yearly_fixed_fee=fee,
        quarter_hourly=True,
    )


def _extract_variable_energy(text: str, fee: float) -> SpotMonthlyRates:
    """The variable card's monthly-indexed energy leg.

    The card prices a delivery month at ``factor x Belpex_RLP + base``, where
    Belpex_RLP is that month's RLP-weighted mean day-ahead price - a
    SpotMonthlyRates leg. The card defines the weighting as the mean "van de
    verschillende distributienetbeheerders"; energie.be publishes the column
    reading of that (every DSO sub-area weighted equally), which the "columns"
    blend reproduces to about 0,01 c-EUR/kWh where the plain mean ran a few
    percent out. Eneco reads the same phrase as the mean of the distinct
    curves; each supplier's own published table settles which.

    The resolved price the card prints alongside the formula is deliberately
    NOT read. Unlike the realized "maandprijs" other variable cards publish,
    energie.be prints the VNR twelve-month FORECAST of the index: the July
    2026 card showed 13,13 c€/kWh where the month settled at 14,41 on a
    realized Belpex_RLP of 11,42. Billing it would ship a knowingly wrong
    rate that no later tick corrects.
    """
    m = _ENERGY_RE.search(text)
    if not m:
        raise ExtractorError("could not parse energie.be variable energy formula")
    if not m.group("rlp"):
        # The bare "Belpex" is the dynamic card's per-slot index. Resolving it
        # against a monthly mean would bill this contract on the wrong axis.
        raise ExtractorError(
            "energie.be: variable contract served a card without Belpex_RLP"
        )
    _require_cents_per_kwh(text, (m.start(1), m.end()), "energy")
    factor_pdf = to_float(m.group(1))
    base_cents = parse_sign(m.group(3)) * to_float(m.group(4))
    # Same c€/kWh basis and VAT treatment as the dynamic leg (see
    # _extract_energy): no * 10 rescale, energy grossed to VAT-inclusive.
    return SpotMonthlyRates(
        factor=factor_pdf * _VAT_MULT,
        base=base_cents / 100.0 * _VAT_MULT,
        yearly_fixed_fee=fee,
        rlp_indexed=True,
        rlp_blend="columns",
    )


def _extract_fixed_energy(text: str, row: PriceRow | None) -> FixedRates:
    """The fixed card's flat rate.

    One rate for every meter type: the card prints no peak / offpeak or
    exclusive-night column, so a bi-hourly customer bills the same number and
    the pricing engine's fallback to ``single`` is correct rather than a
    silent approximation.

    NO VAT multiplier here, unlike the other two products. Their formulas are
    labelled "(excl. btw)" and have to be grossed; this column is not, and the
    card's header says every price on it is VAT-inclusive unless marked. The
    same 18,26 read through _VAT_MULT would bill 19,36.

    On the November 2026 template ``row`` is the price row, which carries
    the rate and the standing charge, and ``text`` the plain reading: the
    layout one breaks an indexed card's formula apart, and the formula
    check would find none on it.
    """
    if _ENERGY_RE.search(text):
        # An indexation formula means this is the variable or dynamic card.
        raise ExtractorError(
            "energie.be: fixed contract served an indexed (variable/dynamic) card"
        )
    if not _VASTE_PRIJS_RE.search(text):
        raise ExtractorError(
            "energie.be: fixed contract card does not print a 'vaste prijs'"
        )
    if row is not None:
        return FixedRates(single=row.energy / 100.0, yearly_fixed_fee=row.fee)
    m = _FIXED_ENERGY_RE.search(text)
    if not m:
        raise ExtractorError("could not parse energie.be fixed energy price")
    _require_unit_below(text, m, "fixed energy price")
    return FixedRates(
        single=to_float(m.group(1)) / 100.0,
        yearly_fixed_fee=_yearly_fee(text),
    )


def _extract_monthly_injection(
    text: str,
    formula_re: re.Pattern[str] = _INJECTION_RE,
    indicative: float | None = None,
) -> InjectionRates:
    """The variable and fixed cards' injection row. Both print the same
    formula and both settle on it.

    A FIXED energy leg does not make the feed-in credit fixed: the card says
    the compensation "wordt geindexeerd op basis van de Belpex_SPP parameter",
    and that the invoiced amount follows the index of the month being billed,
    so the credit is monthly-indexed on both contracts. The fixed contract
    therefore declares ``spot_indexed_injection`` and offers the same
    optional, skippable ENTSO-E key that Cociter Variable does; without a key
    the printed indicative below is credited instead.

    The formula indexes on Belpex_SPP, the SOLAR-weighted monthly mean, while
    the energy leg indexes on Belpex_RLP. ``spp_indexed`` says so, which makes
    the coordinator resolve this formula against the SPP-weighted mean and
    refuse to resolve it against any other: July 2026 settled at 6,34 c€/kWh
    SPP against 11,42 RLP, so the energy leg's mean would pay 6,05 where the
    contract owes 3,00.

    ``current`` is the card's printed Zonnestroom column. It is itself derived
    from the VNR forecast rather than the realized month (2,77 printed against
    3,00 realized for July 2026), so it is the fallback, not the answer - used
    only for the cold start and whenever the Synergrid profile is unavailable,
    where it beats both no credit at all and a wrong-index one. The November
    2026 template prints it in its price row, which the caller passes as
    ``indicative`` in c€/kWh.
    """
    formula = formula_re.search(text)
    if indicative is None:
        current = _INJECTION_CURRENT_RE.search(text)
        if current is not None:
            _require_unit_below(text, current, "feed-in indicative")
            indicative = parse_sign(current.group(1)) * to_float(current.group(2))
    if formula and not formula.group("spp"):
        raise ExtractorError(
            "energie.be: variable injection is not indexed on Belpex_SPP"
        )
    if not formula or indicative is None:
        # Every card prints a terugleveringsvergoeding; a miss is a layout
        # drift, not a fee-free contract. Raise rather than silently credit
        # a solar user 0 EUR/kWh.
        raise ExtractorError("energie.be: injection indicative row not found")
    _require_cents_per_kwh(text, formula.span(1), "injection")
    # Injection is VAT-exempt residential, so the printed c€/kWh converts
    # straight to EUR/kWh, and Belpex is in c€/kWh here too (no * 10). The
    # sign is honoured on the indicative: at a low enough Belpex_SPP this
    # formula settles negative and the producer pays to inject.
    factor_pdf = to_float(formula.group(2))
    base_cents = parse_sign(formula.group(4)) * to_float(formula.group(5))
    rates: dict[str, object] = {
        "current": indicative / 100.0,
        "formula": _closed(formula.group(1)),
    }
    rates["factor"] = factor_pdf
    rates["base"] = base_cents / 100.0
    rates["spp_indexed"] = True
    return InjectionRates(**rates)  # type: ignore[arg-type]


def _closed(formula: str) -> str:
    """``formula`` with the closing parenthesis a card left out put back."""
    return formula if formula.endswith(")") else formula + ")"


def _yearly_fee(text: str) -> float:
    fee = _FEE_RE.search(text)
    if fee is None:
        # The vaste vergoeding standing charge is mandatory; fail loud rather
        # than silently bill a zero yearly fee on a layout drift.
        raise ExtractorError("energie.be: vaste vergoeding row not found")
    return to_float(fee.group(1))


def _extract_injection(text: str) -> InjectionRates:
    m = _INJECTION_RE.search(text)
    if not m:
        # Every dynamic card prints a terugleveringsvergoeding formula; a miss
        # is a layout drift, not a fee-free contract. Raise rather than
        # silently credit a solar user 0 EUR/kWh.
        raise ExtractorError("energie.be: injection formula row not found")
    # On this card BOTH formulas print the bare "Belpex", so the only thing
    # separating them is that the injection section sits below the energy one.
    # That has held on every card seen, but nothing enforced it, and binding
    # the energy row here would credit a solar user the CONSUMPTION rate.
    energy_m = _ENERGY_RE.search(text)
    if energy_m is not None and m.start(1) < energy_m.end():
        raise ExtractorError("energie.be: injection formula matched the energy row")
    _require_cents_per_kwh(text, m.span(1), "injection")
    factor_pdf = to_float(m.group(2))
    base_cents = parse_sign(m.group(4)) * to_float(m.group(5))
    # Injection is VAT-exempt. Belpex is in c€/kWh here too, so
    # factor = factor_pdf and base = base_cents / 100 (no * 10, no VAT).
    return InjectionRates(
        factor=factor_pdf,
        base=base_cents / 100.0,
        formula=m.group(1),
    )


def _extract_sentence_injection(text: str) -> InjectionRates:
    """The dynamic card's feed-in formula on the November 2026 template, off
    its plain reading, where the feed-in sentence comes before the energy
    one, so _extract_injection's order guard would refuse it. Nor is it
    needed: the formula is taken right after "volgens de formule:", and the
    energy one follows "formule (excl. BTW):", which that cannot match."""
    m = _INJECTION_SENTENCE_RE.search(text)
    if not m:
        raise ExtractorError("energie.be: injection formula row not found")
    _require_cents_per_kwh(text, m.span(1), "injection")
    return InjectionRates(
        factor=to_float(m.group(2)),
        base=parse_sign(m.group(4)) * to_float(m.group(5)) / 100.0,
        formula=_closed(m.group(1)),
    )


# ---- EXTRACTOR ---------------------------------------------------------------


EXTRACTOR = SupplierExtractor(
    sweep_cost_s=18.6,
    id="energiebe",
    label="energie.be",
    contracts=(
        Contract(
            id=_CONTRACT_ID,
            label=_CONTRACT_LABEL,
            kind="dynamic",
            regions=_ENERGIEBE_REGIONS,
        ),
        # "spot_monthly", not "variable": the card resolves the month's price
        # from a monthly index it names, and prints only a forecast of that
        # index. The kind is what makes the config flow collect an ENTSO-E
        # key, which this contract needs to price at all.
        Contract(
            id=_VARIABLE_ID,
            label=_VARIABLE_LABEL,
            kind="spot_monthly",
            regions=_ENERGIEBE_REGIONS,
        ),
        # The only one of the three whose card prints a rate rather than a
        # formula for ENERGY, so it needs no key to price consumption. Its
        # INJECTION is the same monthly Belpex_SPP formula the variable card
        # carries, hence the optional key: skip it and the credit falls back
        # to the card's printed indicative.
        Contract(
            id=_FIXED_ID,
            label=_FIXED_LABEL,
            kind="fixed",
            regions=_ENERGIEBE_REGIONS,
            spot_indexed_injection=True,
        ),
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
)


__all__ = ["EXTRACTOR", "fetch", "fetch_for_month", "parse_snapshot"]
