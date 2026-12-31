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

"""Bolt Belgium tariff card extractor.

Bolt's listing links each current card on its backend CDN, filed by
year, region and the day the card applies from:

    https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists/2026/online_res_el_fr_vlg_20261201.pdf

The card in force is read off the listing on every fetch, the region's
own where the listing links one, else the Flanders one, which it links
for every product, or from January 2027 the region's own filed beside it.
Every card up to December 2026 is also filed on the old file host, by
month for a fixed card and by version for a variable one, and a past
fixed month is read there:

    https://files.boltenergie.be/pricelists/fix/<slug>_res_el_fr_<YYYYMM>.pdf
    https://files.boltenergie.be/pricelists/var/<slug>_res_el_fr_<version>.pdf

A fixed card reissued within its month is filed there under the month
with a number after it: March 2026's second card, for the 14th to the
31st, is ``<YYYYMM>_2``, and a past month is the card in force on its
last day. Bolt leaves superseded cards served, so a card address held
from one month to the next reads a stale card that still answers 200
and still parses: a pinned ``_11`` kept billing June's formula for ten
weeks after ``_13`` shipped.
Each PDF up to December 2026 covers all three regions in one document -
same convention as Eneco, and the copies filed per region were the same
file on 18 December 2026. The cards of January 2027 are for one region
each, on another layout (``_bolt_sheets``).

Bolt's PDFs are visually rich (5 MB each) with rotated columns and a
column-major text layout that pypdf can't read. The extractor goes
through ``pdfplumber`` for layout-aware extraction.

Bolt's price model deviates from the rest in two ways: the fixed fee
is billed per MONTH (``Frais de plateforme 10,99 €/mois``) so the
extractor multiplies by 12 to fit the integration's annual fee
convention, and the Flanders renewables value is split across two
separate lines (``Certificats verts`` + ``WKK``).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import partial

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import (
    DSO_SIBELGA,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    VAT_RATE_STANDARD,
    WELCOME_CREDIT_ANNIVERSARY,
    WELCOME_CREDIT_PRO_RATA,
)
from ._bolt_cards import (
    _VAT_PHRASE_RE,
    _extract_energy,
    _extract_injection,
    _extract_promotion,
    _prints_promotion,
    _with_index_card_formula,
    check_quarter_table,
    quarter_indices,
    quarter_injection_indices,
    with_spp_registers,
    with_table_figures,
)
from ._bolt_days import (
    beside_card,
    card_days,
    card_in_force,
    card_on_day,
    card_on_last_day,
    fixed_suffix,
    flemish_card_instead,
    publication_month,
)
from ._bolt_overlays import (
    _FLANDERS_LABELS,
    _WALLONIA_LABELS,
    _extract_brussels_dsos,
    _extract_flanders_dsos,
    _extract_wallonia_dsos,
    card_taxes,
)
from ._bolt_sheets import (
    card_sheets,
    check_sheet_price,
    sheet_energy,
    sheet_injection,
    sheet_promotion,
    sheet_taxes,
)
from ._minimum_fee import minimum_fee
from ._parse import (
    require_contract,
    require_every_area,
    running_month_short_of_an_area,
)
from ._pdf import (
    FR_MONTHS,
    OUT_OF_STEP,
    fetch_pdf_text_layout,
    fetch_text,
    head_freshness_key,
    head_or_raise,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import Contract, EnergyRates, TariffKind, VariableRates
from ._settle import settled_registers, settled_spp_registers, settles_registers
from ._validity import (
    archive_validity_check,
    parse_valid_until,
)
from ._vat_basis import vat_basis
from .base import (
    ExtractorError,
    OtherRegionCardError,
    SupplierExtractor,
    SupplierSnapshot,
    no_card_listed,
)

_LOGGER = logging.getLogger(__name__)


# The old file host, where every card up to December 2026 is filed.
_BASE_URL = "https://files.boltenergie.be/pricelists"
# Where the listing links the current cards since 18 December 2026.
_CDN_URL = "https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists"

_LISTING_URL = "https://www.boltenergie.be/fr/listes-des-prix"
# Every card URL on the listing page, as (year, slug, segment, region, day).
# ``discover`` reads only the slug and segment, so it still diffs on slugs.
#
# The region and day are loose and the match is case-insensitive so that
# ``discover`` keeps seeing a card whose name changes shape there or whose
# extension is uppercased: a slug it cannot see is a new product the catalog
# diff reports as silence. ``card_in_force`` checks the day itself.
#
# The file name is one run of word characters ending at ".pdf", which is
# checked first: split at each "_res_el_fr_" in it, a long name with no
# ".pdf" after it was read to its end again from every one.
_CARD_URL_RE = re.compile(
    r"pricelists/([0-9]{4})/(?=\w*\.pdf)([a-z_]+)_(res|pro)_el_fr_([a-z]+)_(\w+)\.pdf",
    re.IGNORECASE,
)
# Every card URL on the listing up to 17 December 2026, as (folder, slug,
# segment, version), all on the old file host. The card archive replays its
# rows of those months on the listing they were read off.
_FILED_URL_RE = re.compile(
    r"pricelists/(fix|var)/(?=\w*\.pdf)([a-z_]+)_(res|pro)_el_fr_(\w+)\.pdf",
    re.IGNORECASE,
)
# The region a card is filed under on the listing.
_REGION_CODES = {REGION_FLANDERS: "vlg", REGION_WALLONIA: "wal", REGION_BRUSSELS: "bru"}
# Since December 2026 Bolt sells the quarter-hour settlement of its variable
# cards as products of their own, on the same card: on 18 December 2026
# "dynamic_online_res_el_fr_vlg_20261201.pdf" was the very file
# "online_res_el_fr_vlg_20261201.pdf" is. Every variable contract already
# asks which settlement it is on, so discovery counts each as its card.
_SAME_CARD = {
    "dynamic": "bolt",
    "dynamic_online": "online",
    "plenty_dynamic": "plenty",
    "plenty_dynamic_online": "plenty_online",
}
# Bolt's fix cards print "Carte Tarifaire Bolt Fixe <Month> <Year>" in
# the header but never expose a parseable valid_until, so the archive
# cross-check falls back to a textual month match on these names.
_FR_MONTH_NAMES = FR_MONTHS


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    folder: str  # 'fix' or 'var'
    slug: str  # filename prefix
    # 'res' or 'pro' in the filename. Bolt publishes a professional
    # edition of every product at the same path with the segment
    # swapped: same layout, priced excluding VAT.
    segment: str = "res"
    # True when the customer chooses whether this card settles per quarter-hour
    # or against the RLP-weighted quarter. Every variable card, no fixed one.
    settlement: bool = False
    # The slug of the card whose monthly prices this one prints, and whose
    # formula and Impact bands it is then billed on, for a card that prints
    # another product's beside them (see _with_index_card_formula).
    index_slug: str | None = None

    @property
    def professional(self) -> bool:
        return self.segment == "pro"


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef("bolt_fix", "Bolt Fixe (1 year)", "fixed", "fix", "fix"),
    _ContractDef(
        "bolt_plenty_fix", "Bolt Plenty Fixe (1 year)", "fixed", "fix", "plenty_fix"
    ),
    # Every variable card is sold on either settlement, and says so in the same
    # paragraph: "Dans le cadre d'une facturation dynamique, la consommation ou
    # l'injection enregistree est multipliee, pour chaque quart d'heure, par la
    # valeur Belpex correspondante pour ce meme quart d'heure. En optant pour
    # une facturation variable, nous redistribuerons la consommation ponderee
    # RLP." One printed formula, two ways of settling it, and the card cannot
    # say which one a given account is on, so the entry answers, and
    # ``quarter_hourly_option`` is what puts the question in the flow.
    _ContractDef(
        "bolt_variable", "Bolt Variable", "variable", "var", "bolt", settlement=True
    ),
    _ContractDef(
        "bolt_plenty",
        "Bolt Plenty Variable",
        "variable",
        "var",
        "plenty",
        settlement=True,
    ),
    _ContractDef(
        "bolt_online", "Bolt Online", "variable", "var", "online", settlement=True
    ),
    # The French Plenty Online card prints the Online card's monthly prices
    # beside the professional cards' formula, "Belpex * 1,145 + 16,45", and
    # their Impact bands. Its Dutch edition prints the Online card's formula
    # and bands beside the same prices, so those are what it is billed on.
    _ContractDef(
        "bolt_plenty_online",
        "Bolt Plenty Online",
        "variable",
        "var",
        "plenty_online",
        settlement=True,
        index_slug="online",
    ),
    # The professional editions: same paths with the segment swapped.
    _ContractDef(
        "bolt_pro_fix", "Bolt Fixe (pro, 1 year)", "fixed", "fix", "fix", segment="pro"
    ),
    _ContractDef(
        "bolt_pro_plenty_fix",
        "Bolt Plenty Fixe (pro, 1 year)",
        "fixed",
        "fix",
        "plenty_fix",
        segment="pro",
    ),
    _ContractDef(
        "bolt_pro_variable",
        "Bolt Variable (pro)",
        "variable",
        "var",
        "bolt",
        segment="pro",
        settlement=True,
    ),
    _ContractDef(
        "bolt_pro_plenty",
        "Bolt Plenty Variable (pro)",
        "variable",
        "var",
        "plenty",
        segment="pro",
        settlement=True,
    ),
    _ContractDef(
        "bolt_pro_online",
        "Bolt Online (pro)",
        "variable",
        "var",
        "online",
        segment="pro",
        settlement=True,
    ),
    _ContractDef(
        "bolt_pro_plenty_online",
        "Bolt Plenty Online (pro)",
        "variable",
        "var",
        "plenty_online",
        segment="pro",
        settlement=True,
    ),
)

_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}

# The product, home and pro, whose January 2027 card is filed for Flanders alone.
_FLEMISH_ONLY = "plenty_online"


def _document_url(contract: _ContractDef, suffix: str) -> str:
    """The address on the old file host of the card filed under ``suffix``:
    a fixed card's month, "202603", or its reissue, "202603_2"."""
    return (
        f"{_BASE_URL}/{contract.folder}/"
        f"{contract.slug}_{contract.segment}_el_fr_{suffix}.pdf"
    )


def _in_force(html: str, contract: _ContractDef, region: str) -> str:
    """The address of ``contract``'s card in force today in ``region``
    among those ``html``, the listing, links (``_bolt_days.card_in_force``).

    Today is Brussels local time, so the card turns over at the instant
    Bolt's does. A listing that links no card on the CDN but some on the
    old file host is read as it was then (``_filed_suffix``): an old link
    beside the CDN ones is not read, since that host keeps superseded cards.
    Raises where the listing links no such card, as the catalog change that
    is; a pro card never borrows the res one.
    """
    listed = _CARD_URL_RE.findall(html)
    filed = _FILED_URL_RE.findall(html)
    if filed and not listed:
        return _document_url(contract, _filed_suffix(filed, contract))
    card = card_in_force(
        listed,
        contract.slug,
        contract.segment,
        _REGION_CODES[region],
        dt_util.now().date(),
    )
    if card is None:
        raise _none_in_force(contract, listed)
    year, slug, segment, code, day = card
    return f"{_CDN_URL}/{year}/{slug}_{segment}_el_fr_{code}_{day}.pdf"


def _none_in_force(contract: _ContractDef, others: object) -> ExtractorError:
    return no_card_listed(
        _LISTING_URL,
        f"Bolt: the listing advertises no {contract.slug}/{contract.segment} "
        "card in force",
        others,
    )


def _filed_suffix(
    filed: list[tuple[str, str, str, str]], contract: _ContractDef
) -> str:
    """The suffix of ``contract``'s current card on the old host's listing:
    a fixed card's month or its reissue (``_bolt_days.fixed_suffix``), a
    variable card's newest version, compared as a number so "9" does not
    outrank "13", and per slug and segment, since nothing makes them move
    in lockstep."""
    month = dt_util.now().strftime("%Y%m")
    if contract.folder == "fix":
        return fixed_suffix(filed, contract.slug, contract.segment, month)
    versions = [
        version
        for folder, slug, segment, version in filed
        if folder.lower() == "var"
        and slug.lower() == contract.slug
        and segment.lower() == contract.segment
        and version.isdigit()
    ]
    if not versions:
        raise _none_in_force(contract, filed)
    return max(versions, key=int)


async def _card_url(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region: str,
    beside: str | None = None,
) -> str:
    """The address of ``contract``'s card in force today in ``region``, or
    the one of the day of the card at ``beside``, which is priced on it
    (``_bolt_days.beside_card``).

    Bolt leaves every superseded card served, so an address held from one
    month to the next keeps answering 200 with a stale card: there is no
    404, no expiry and no error to notice. The listing is the only thing
    that says which card is current, so it is read on every fetch, not
    cached: it is small next to the card that follows it.

    Raises when the listing cannot be read, in the fetch helper's words, so
    a timeout or a 5xx stays transient and the coordinator keeps the card
    it already holds. There is no address to fall back to: any fixed one is
    the stale card above, and September's ``_13`` billed October at last
    quarter's prices whenever the listing failed.
    """
    url = _in_force(await fetch_text(session, _LISTING_URL), contract, region)
    return url if beside is None else beside_card(url, beside)


async def probe(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> str | None:
    """Cheap freshness probe: each card read, under its own Last-Modified.

    The address carries the day a card applies from, so a new card moves
    the key. The card's own header catches what the address does not: Bolt
    overwrites a card in place. The October 2026 Online card was served from
    30 September and replaced on 2 October at the same address. Keyed on
    the listing's ETag, such a swap went unseen until the listing next
    changed. A card billed on another's formula keys on both.

    Where Bolt files no Plenty Online card for the region the key is the
    Flemish one's, which the fetch reads in its place: with none, the refusal
    it ends in was not remembered, and the cards were downloaded and parsed
    every hour. Every other product has a card per region, so a HEAD turned
    away there says nothing.

    None, so the TTL decides, when the listing cannot say which card is
    current or a card answers with no header.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None:
        return None
    reference = _index_card(contract)
    keys: list[str] = []
    url = None
    for card in (contract,) if reference is None else (contract, reference):
        try:
            url = await _card_url(session, card, region, url)
        except ExtractorError:
            return None
        read, key = url, await head_freshness_key(session, url)
        if key is None and card.slug == _FLEMISH_ONLY:
            flemish = await _flemish_instead(session, url)
            if flemish is not None:
                read, key = flemish, await head_freshness_key(session, flemish)
        if key is None:
            return None
        keys.append(f"{read} {key}")
    return " ".join(keys)


async def _flemish_instead(session: aiohttp.ClientSession, url: str) -> str | None:
    """The Flemish card the fetch reads where Bolt files none at ``url``
    (``_bolt_days.flemish_card_instead``), or None where it files one or the
    answer does not say."""
    try:
        await head_or_raise(session, url)
    except ExtractorError as err:
        return flemish_card_instead(url, err)
    return None


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """Return the slug of every residential electricity card, a product
    sold on another's card (``_SAME_CARD``) as that card's.

    Bolt's prices listing page links every PDF directly. Filter to
    residential electricity (``_res_el_fr_``) and extract the slug;
    live_check diffs against the registry's ``{c.slug for c in _CONTRACTS}``
    set.
    """
    try:
        html = await fetch_text(session, _LISTING_URL)
    except ExtractorError:
        return set()
    return {
        _SAME_CARD.get(slug.lower(), slug.lower())
        for _year, slug, segment, _region, _day in _CARD_URL_RE.findall(html)
        if segment.lower() == "res"
    }


# ---- top-level fetch + parser -------------------------------------------------


async def _fetch_pdf_text(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region: str,
    beside: str | None = None,
) -> tuple[str, str]:
    """Fetch the text of ``contract``'s card in force today in ``region``, or
    of the day of the card at ``beside``. Returns ``(url, text)``.

    No card stands in for one that does not read: the address is one the
    listing links, so a failure is Bolt's or the network's, and the
    coordinator keeps the card it holds. The Flemish card read where Bolt
    files none for the region (``_bolt_days.flemish_card_instead``) only says
    so: ``parse_snapshot`` refuses it. Up to December 2026 a fixed card
    was addressed by its month, and the month before's stood in for one
    answering 404 on the 1st. The listing now says which card is current,
    and the CDN answered a card it does not hold with a 403 on 18 December
    2026, which reads as transient.
    """
    # Bolt's tariff PDFs are several MB each and the CDN occasionally needs
    # well over the shared 30 s default to deliver one (issue #13: all six
    # fetches timed out for ~25 minutes on 2026-05-09 while the URLs
    # themselves were healthy). Use a 60 s budget so a 2-3x CDN slowdown
    # still yields a snapshot instead of UpdateFailed.
    url = await _card_url(session, contract, region, beside)
    try:
        return url, await fetch_pdf_text_layout(session, url, timeout=60)
    except ExtractorError as err:
        flemish = flemish_card_instead(url, err)
        if flemish is None:
            raise
    return flemish, await fetch_pdf_text_layout(session, flemish, timeout=60)


async def _dutch_edition(
    session: aiohttp.ClientSession, contract: _ContractDef, url: str, text: str
) -> str | None:
    """The Dutch edition of a professional card that prints an offer.

    Its French sentence is the residential one carried over: "reduction de
    10,0 c€/kWh (TVA comprise)" on a card priced HTVA throughout, where the
    Dutch card says "(excl. btw)". The Dutch card is the one whose basis is
    read (see ``_extract_promotion``). A timeout is raised like any other, so
    the tick retries rather than keep the French reading for the month; a
    Dutch card that is not there leaves the French reading.
    """
    if not contract.professional or not _prints_promotion(text):
        return None
    dutch = url.replace("_el_fr_", "_el_nl_")
    try:
        return await fetch_pdf_text_layout(session, dutch, timeout=60)
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        _LOGGER.debug(
            "Bolt %s: no Dutch edition at %s (%s); reading the offer's basis "
            "off the French card",
            contract.contract_id,
            dutch,
            err,
        )
        return None


def _index_card(contract: _ContractDef) -> _ContractDef | None:
    """The card whose formula ``contract`` is billed on while it prints that
    card's monthly prices."""
    if contract.index_slug is None:
        return None
    return next(
        c
        for c in _CONTRACTS
        if c.folder == contract.folder
        and c.slug == contract.index_slug
        and c.segment == contract.segment
    )


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> SupplierSnapshot:
    """Fetch ``contract_id``'s Bolt card in force today in ``region``."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Bolt")
    url, text = await _fetch_pdf_text(session, contract, region)
    reference = _index_card(contract)
    index_text = (
        None
        if reference is None
        else (await _fetch_pdf_text(session, reference, region, url))[1]
    )
    dutch_text = await _dutch_edition(session, contract, url, text)
    snap = parse_snapshot(
        contract_id, text, region, url, index_text=index_text, dutch_text=dutch_text
    )
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("Bolt", snap, _areas(region))
    return snap


def _areas(region: str) -> tuple[str, ...]:
    """The network areas a card prints a row for in ``region``."""
    if region == REGION_FLANDERS:
        return tuple(_FLANDERS_LABELS.values())
    if region == REGION_WALLONIA:
        return tuple(_WALLONIA_LABELS.values())
    return (DSO_SIBELGA,)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """Fetch a past month's Bolt fix-family card (returns ``None`` for
    products without a date-keyed archive).

    The old file host's fix folder is archived monthly under the ``YYYYMM``
    suffix from 2024-01 to 2026-12, and that is the whole folder: ``fix`` and
    ``plenty_fix``, residential and professional alike. Whether Bolt files
    later months there is not known yet. The variable folder uses a stable version-number suffix
    (``bolt_res_el_fr_13.pdf``), so older months can't be addressed there,
    those return ``None`` and the YTD path falls back to the current snapshot
    as a proxy. A variable month the card archive holds settles in place
    (:func:`settle_month`). A fixed month is the card in force on its last
    day, its reissue where Bolt reissued it (``_bolt_days.card_on_last_day``).
    """
    if contract_id not in _CONTRACTS_BY_ID:
        return None
    contract = _CONTRACTS_BY_ID[contract_id]
    if contract.folder != "fix":
        # The variable folder has no month-addressable card.
        return None
    found = await card_on_last_day(
        partial(fetch_pdf_text_layout, session, timeout=60),
        partial(_document_url, contract),
        year_month,
    )
    if found is None:
        return None
    return await _fixed_month_card(session, contract, region, year_month, found)


async def fetch_on_day(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    day: date,
) -> SupplierSnapshot | None:
    """The fixed card in force on ``day``, for a month Bolt reissued its card
    in, or None for a month with one card or a variable product
    (``_bolt_days.card_on_day``). Any failure raises, a card found that does
    not parse or is not that month's included: None is kept for good as a
    month with one card, a failure is asked again."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or contract.folder != "fix":
        return None
    found = await card_on_day(
        partial(fetch_pdf_text_layout, session, timeout=60),
        partial(_document_url, contract),
        day,
    )
    if found is None:
        return None
    snap = await _fixed_month_card(session, contract, region, day.replace(day=1), found)
    if snap is None:
        raise ExtractorError(f"Bolt: the card in force on {day} did not read")
    return snap


async def _fixed_month_card(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region: str,
    year_month: date,
    found: tuple[str, str],
) -> SupplierSnapshot | None:
    """The snapshot of a fixed card of ``year_month`` read at ``found``'s
    address, or None where it does not parse or is not that month's."""
    url, text = found
    dutch_text = await _dutch_edition(session, contract, url, text)
    try:
        snap = parse_snapshot(
            contract.contract_id, text, region, url, dutch_text=dutch_text
        )
    except ExtractorError:
        return None
    if running_month_short_of_an_area(snap.dsos, _areas(region), year_month):
        return None
    # The month is URL-keyed, but guard against the CDN ever serving a
    # current card under a historical URL: Bolt cards carry no parseable
    # valid_until, so cross-check the printed "<Month> <Year>" header
    # against the requested month and fall back to the proxy snapshot on
    # a mismatch rather than mis-billing a past month at current rates.
    checked = archive_validity_check(
        snap, text, year_month, month_names=_FR_MONTH_NAMES
    )
    days = card_days(text)
    if checked is None or checked.publication_label or days is None:
        return checked
    # A card naming its days prints no month header, so nothing told March
    # 2026's two cards apart where a card is named. ISO days, which no
    # reader of a label's month takes for one.
    return replace(checked, publication_label=f"{days[0]} to {days[1]}")


async def settle_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
    held: SupplierSnapshot,
) -> SupplierSnapshot:
    """``held``, a variable card's month, re-priced on the indices its
    quarter settled at: the nearest an entry with no day-ahead source has to
    the month's own, which one with a source bills instead
    (``month_registers``).

    The card prints its rates at the last closed quarter's indices and bills
    the delivery quarter's, so the month's own card runs a quarter behind:
    September 2026 printed 14,18 c/kWh on the second quarter's 100,09
    EUR/MWh, where the third quarter's 139,36 gives 19,05. The cards of the
    quarter after print that quarter's table, one index per meter register
    and CWaPE band (``quarter_indices``), and every rate is rebuilt on the
    month's own formula at its index (``settled_registers``). The feed-in
    figures the variable settlement credits are rebuilt the same way, on the
    SPP-weighted rows of that table (``quarter_injection_indices``), and a
    month whose feed-in rows do not read there stays ``provisional`` with its
    energy settled, rather than keep the quarter before's figures as settled.
    A Walloon month takes the figures per CWaPE band the Impact block prints,
    whether or not the row it settles carried them, and the single figure in
    every band where that block does not read (``settled_spp_registers``).

    In place, as at TotalEnergies: the variable folder addresses no card by
    month, so the next quarter's card is only ever the live one. Before the
    quarter has closed, or while the live card's table names another
    quarter, the month is ``provisional`` and asked again; once the live card
    is a later quarter's, the card archive's row settled while it ran holds
    the month, and ``held`` comes back as it is.
    """
    energy = held.energy
    if not isinstance(energy, VariableRates) or not energy.quarter_indexed:
        return held
    quarter = (year_month.month - 1) // 3
    following = date(year_month.year + (quarter == 3), (quarter + 1) % 4 * 3 + 1, 1)
    running = dt_util.now().date().replace(day=1)
    if running < following:
        return replace(held, provisional=True)
    if (running.year - following.year) * 12 + running.month - following.month >= 3:
        return held
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Bolt")
    try:
        _url, text = await _fetch_pdf_text(session, contract, region)
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return replace(held, provisional=True)
    text = text.replace("\u2028", "\n")
    table = quarter_indices(text)
    named = f"Q{quarter + 1} {year_month.year}"
    settled = None
    if table is not None and table[0] == named:
        settled = settled_registers(energy, table[1])
    if settled is None:
        return replace(held, provisional=True)
    # The feed-in rows of the same table, which the variable settlement
    # credits per register.
    injection = held.injection
    if injection is not None and settles_registers(injection):
        feed_in = quarter_injection_indices(text)
        if feed_in is not None and feed_in[0] == named:
            injection = settled_spp_registers(
                injection, feed_in[1], bands=region == REGION_WALLONIA
            )
        if not injection.spp_settled:
            return replace(held, energy=settled, provisional=True)
    return replace(held, energy=settled, injection=injection)


def stand_in_reference(
    contract_id: str, year_month: date, today: date
) -> tuple[str, date] | None:
    """The fixed card whose index table a variable month no archive holds
    settles its feed-in figures on, as (contract, month), or ``None``.

    Such a month is billed on the current card, whose figures are the last
    closed quarter's: the first half of 2026 was credited the third
    quarter's 6,21 c/kWh where the first quarter's table gives 5,31 and the
    second's 3,40. The fixed cards print the same SPP-weighted table
    for the quarter before theirs and are archived by month, so the
    quarter's own figures are on the fixed card of the quarter after: its
    latest closed month, since a quarter's first edition has printed the
    quarter before's (the first October 2026 cards). ``None`` while that
    quarter has no closed month, when the current card's table is the one
    to read.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or not contract.settlement:
        return None
    quarter = (year_month.month - 1) // 3
    following = date(year_month.year + (quarter == 3), (quarter + 1) % 4 * 3 + 1, 1)
    closed = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    latest = min(following.replace(month=following.month + 2), closed)
    if latest < following:
        return None
    return ("bolt_pro_fix" if contract.professional else "bolt_fix"), latest


def _energy(contract: _ContractDef, text: str) -> EnergyRates:
    """The energy leg ``text`` prints for ``contract``."""
    sheets = card_sheets(text)
    if sheets is not None:
        return sheet_energy(sheets, contract.kind, professional=contract.professional)
    return _extract_energy(text, contract.kind, professional=contract.professional)


def parse_snapshot(
    contract_id: str,
    text: str,
    region: str,
    source_url: str = _BASE_URL,
    *,
    index_text: str | None = None,
    dutch_text: str | None = None,
) -> SupplierSnapshot:
    """Pure parser exposed for unit tests.

    ``index_text`` is the card ``contract.index_slug`` names, required for a
    contract that has one: while this card prints that card's monthly prices,
    it is billed on that card's formula and Impact bands (see
    :func:`_with_index_card_formula`). ``dutch_text`` is the Dutch
    edition of a professional card, whose words decide the basis of its offer
    (see :func:`_dutch_edition`).
    """
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Bolt")
    # Bolt's PDFs sprinkle U+2028 LINE SEPARATOR characters where one
    # would expect a newline; normalize to '\n' so a single set of
    # regexes covers every block.
    text = text.replace(" ", "\n")

    professional = contract.professional
    publication_label = publication_month(text)
    sheets = card_sheets(text)
    if sheets is not None and region != sheets.region:
        said = (
            f"Bolt: the {publication_label} card is for "
            f"{sheets.region.capitalize()} alone, and Bolt files none for {region}"
        )
        raise OtherRegionCardError(str(no_card_listed(_LISTING_URL, said, True)))
    energy = _energy(contract, text)
    table_text = text
    if contract.index_slug is not None:
        if index_text is None:
            raise ExtractorError(
                f"Bolt: {contract_id} is billed on the formula the "
                f"{contract.index_slug} card prints, which was not read"
            )
        index_text = index_text.replace("\u2028", "\n")
        # The two cards are looked up on the listing one after the other, and
        # Bolt can list a new version between the two reads. That pairs this
        # month's card with last month's, whose prices differ, and the card
        # would keep the formula it prints. A refused pair costs one tick; a
        # mispriced one stands until either card's probe key moves, which is
        # usually the next month. A header that cannot be read is a layout
        # change rather than a pair out of step, so it is not reported as a
        # failure the next fetch heals.
        month = publication_label.casefold()
        index_month = publication_month(index_text).casefold()
        for label, card in ((month, contract_id), (index_month, contract.index_slug)):
            if not label:
                raise ExtractorError(
                    f"Bolt: no <Month> <Year> header on the {card} card"
                )
        if month != index_month:
            raise ExtractorError(
                f"{OUT_OF_STEP}: Bolt: {contract_id} and the "
                f"{contract.index_slug} card it is priced on are not the same "
                "month's"
            )
        own = energy
        energy = _with_index_card_formula(own, _energy(contract, index_text))
        # The table that matters is the one behind the formula billed, which is
        # the index card's for a card printing another product's prices.
        if energy is not own:
            table_text = index_text
    check_quarter_table(table_text, energy, publication_month(table_text))
    check_sheet_price(table_text, energy, professional=professional)
    injection = _extract_injection(text) if sheets is None else sheet_injection(sheets)
    if contract.settlement and injection is not None:
        injection = with_spp_registers(
            injection,
            text,
            registers=region != REGION_WALLONIA,
            bands=region == REGION_WALLONIA,
        )
    elif injection is not None:
        injection = with_table_figures(injection, text)
    if professional and injection is not None:
        injection = replace(injection, vat_applies=True)
    taxes = (
        card_taxes(text, region, professional=professional)
        if sheets is None
        else sheet_taxes(sheets, professional=professional)
    )

    if region == REGION_FLANDERS:
        dsos = _extract_flanders_dsos(text)
    elif region == REGION_WALLONIA:
        dsos = _extract_wallonia_dsos(text)
    else:
        dsos = _extract_brussels_dsos(text)

    # No Bolt card states its residential rate, so the settlement formula and
    # the Impact bands of a variable card were grossed on an assumed one. A
    # fixed card's rates are printed and nothing on it is grossed.
    card_vat, assumed_vat = vat_basis(
        printed_vat_rate(text, _VAT_PHRASE_RE), energy, professional=professional
    )
    promotion = (
        _extract_promotion(
            text, region, professional=professional, dutch_text=dutch_text
        )
        if sheets is None
        else sheet_promotion(sheets, professional=professional, dutch_text=dutch_text)
    )
    return SupplierSnapshot(
        supplier="bolt",
        contract=contract_id,
        energy=energy,
        dsos=dsos,
        taxes=replace(
            taxes,
            # The professional card prices excluding VAT throughout - its
            # distribution block is still headed TTC, but the numbers match
            # the other suppliers' ex-VAT tables to the cent, so the label
            # is stale, not the values. _resolve.apply_vat resolves it.
            vat_rate=VAT_RATE_STANDARD if professional else 0.0,
            card_vat_rate=card_vat,
            assumed_vat_rate=assumed_vat,
        ),
        source_url=source_url,
        publication_label=publication_label,
        valid_until=parse_valid_until(text),
        injection=injection,
        # Paid "via la facture de regularisation apres une annee de
        # consommation ininterrompue", later "lors de la facture de decompte
        # annuelle": a lump at the first year's settlement either way.
        welcome_credit_eur=promotion.flat_eur if promotion else None,
        welcome_credit_eur_per_kwh=promotion.per_kwh if promotion else None,
        welcome_credit_injection_eur_per_kwh=(
            promotion.injection_per_kwh if promotion else None
        ),
        welcome_credit_kind=(
            WELCOME_CREDIT_ANNIVERSARY if promotion else WELCOME_CREDIT_PRO_RATA
        ),
        welcome_credit_signing_month=promotion.month if promotion else None,
        minimum_fee=minimum_fee(text),
    )


EXTRACTOR = SupplierExtractor(
    sweep_cost_s=45.3,
    id="bolt",
    label="Bolt",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            professional=c.professional,
            # Every Bolt card bills injection per quarter-hour off the Belpex
            # index, so the credit needs spots the fixed energy leg never
            # fetches. Set on the variable cards too, where it is redundant
            # beside the flag below, which is the harmless direction.
            spot_indexed_injection=True,
            # The variable cards bill each month on its own index per register,
            # which an entry with a day-ahead source is re-priced on
            # (``month_registers``).
            month_indexed_energy=c.settlement,
            quarter_hourly_option=c.settlement,
            # "un nouveau contrat [...] (tant pour les clients Bolt existants
            # que pour les nouveaux clients)"
            renewal_credit_from=date.min,
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    fetch_on_day=fetch_on_day,
    probe=probe,
    settles_on_next_card=True,
    settle_month=settle_month,
    stand_in_reference=stand_in_reference,
    month_registers=True,
)
