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

"""OCTA+ Belgium tariff card extractor.

OCTA+ publishes residential electricity tariff cards at stable URLs:

    https://files.octaplus.be/tariffs/E_OCTA_<PRODUCT>_RE_<WL|VL>_FR.pdf

OCTA+ only sells residential electricity in Wallonia and Flanders today
(the Brussels offers visible on their site are professional-only).

The PDFs visually present a clean energy + DSO + tax table, but pdfplumber's
default text extractor returns the DSO block in column-major order. The
extractor uses :func:`fetch_pdf_text_aligned` which reassembles each
visual row from word coordinates, giving e.g. ``AIEG 10,87 12,05 ...``
on a single line.

The cards since January 2027 are read from pypdf's text instead
(:func:`fetch_pdf_text`). It keeps their rows whole, and the aligned text mixes
the two columns their formulas are printed in.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from urllib.parse import urlencode

import aiohttp

from ..const import (
    REGION_FLANDERS,
    REGION_WALLONIA,
    VAT_RATE_REDUCED,
    WELCOME_CREDIT_ANNIVERSARY,
    WELCOME_CREDIT_PRO_RATA,
)
from ._included import without_included
from ._minimum_fee import minimum_fee
from ._octaplus_formulas import (
    _SPP_FORMULA_RE,
    RLP_MONTH,
    _belpex_month_feed_in_rows,
    _dynamic_consumption_formula,
    _formula_coefficients,
    _injection_formula,
    mean_month_formulas,
    states_no_feed_in,
)
from ._octaplus_overlays import (
    _areas,
    _extract_flanders_dsos,
    _extract_flanders_renewables,
    _extract_supplier_prosumer,
    _extract_taxes,
    _extract_wallonia_2025_dsos,
    _extract_wallonia_dsos,
    _extract_wallonia_renewables,
    card_days,
    includes_green_cost,
    network_year,
)
from ._parse import (
    fold_accents,
    require_contract,
    require_every_area,
    running_month_short_of_an_area,
    to_float,
)
from ._pdf import (
    FR_MONTHS,
    download_each_card_once,
    fetch_pdf_text,
    fetch_pdf_text_aligned,
    fetch_text,
    head_freshness_key,
    is_transient_fetch_error,
    printed_vat_rate,
    render_pdf,
    vat_multiplier,
)
from ._pdf_payload import _is_pdf_payload, _strip_pdf_prefix
from ._pdf_render import (
    extract_pdf_text,
    extract_pdf_text_aligned,
)
from ._rates import (
    Contract,
    DynamicRates,
    FixedRates,
    ImpactRates,
    InjectionRates,
    TariffKind,
    VariableRates,
    fixed_or_variable_rates,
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
    TaxOverlay,
)

_BASE_URL = "https://files.octaplus.be/tariffs"
# The month of the first cards read from pypdf's text (see the module docstring).
_PLAIN_TEXT_FROM = date(2027, 1, 1)

_REGION_TO_CODE: dict[str, str] = {
    REGION_FLANDERS: "VL",
    REGION_WALLONIA: "WL",
}


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    slug: str  # OCTA+'s product slug in the URL
    # None means "every region OCTA+ serves"; the Impact comptage variant
    # is Wallonia-only (CWaPE Impact bands), so it overrides this.
    regions: frozenset[str] | None = None
    # The first day OCTA+ no longer sold it; see ``Contract.withdrawn``.
    withdrawn: date | None = None
    # The month of its first card (``Contract.first_cards``), for a product
    # younger than the others whose last card grants a credit note.
    first_card: date | None = None


# Fixed, Eco Fixed, Flux and Eco Flux left the range with the October 2026
# cards: the tarifs page and the October archive listing name none of them,
# and their files still answer with the cards of 31 August, which would
# otherwise be served as current with nothing said.
_RANGE_REPLACED = date(2026, 10, 1)

_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "octaplus_fixed", "OCTA+ Fixed", "fixed", "FIXED", withdrawn=_RANGE_REPLACED
    ),
    # Impact comptage (SMR3) reuses the Fixed card but prices the three
    # CWaPE bands; Wallonia-only, the Flanders Fixed card omits the block.
    _ContractDef(
        "octaplus_fixed_impact",
        "OCTA+ Fixed Impact",
        "tou_impact",
        "FIXED",
        regions=frozenset({REGION_WALLONIA}),
        withdrawn=_RANGE_REPLACED,
        first_card=date(2026, 1, 1),
    ),
    _ContractDef(
        "octaplus_ecofixed",
        "OCTA+ Eco Fixed",
        "fixed",
        "ECOFIXED",
        withdrawn=_RANGE_REPLACED,
    ),
    _ContractDef(
        "octaplus_smartvariable",
        "OCTA+ Smart Variable",
        "variable",
        "SMARTVARIABLE",
    ),
    _ContractDef(
        "octaplus_flux",
        "OCTA+ Flux",
        "variable",
        "FLUX",
        withdrawn=_RANGE_REPLACED,
        first_card=date(2025, 7, 1),
    ),
    _ContractDef(
        "octaplus_ecoflux",
        "OCTA+ Eco Flux",
        "variable",
        "ECOFLUX",
        withdrawn=_RANGE_REPLACED,
    ),
    _ContractDef("octaplus_dynamic", "OCTA+ Dynamic", "dynamic", "DYNAMIC"),
    _ContractDef("octaplus_ecodynamic", "OCTA+ Eco Dynamic", "dynamic", "ECODYNAMIC"),
    # The range OCTA+ launched with the October 2026 cards. Same template as
    # the products they replaced, so the same parsers read them; both fixed
    # cards print the Impact block in Wallonia, Eco Boost Fix included.
    _ContractDef("octaplus_boostfix", "OCTA+ Boost Fix", "fixed", "BOOSTFIX"),
    _ContractDef(
        "octaplus_boostfix_impact",
        "OCTA+ Boost Fix Impact",
        "tou_impact",
        "BOOSTFIX",
        regions=frozenset({REGION_WALLONIA}),
    ),
    _ContractDef("octaplus_ecoboostfix", "OCTA+ Eco Boost Fix", "fixed", "ECOBOOSTFIX"),
    _ContractDef(
        "octaplus_ecoboostfix_impact",
        "OCTA+ Eco Boost Fix Impact",
        "tou_impact",
        "ECOBOOSTFIX",
        regions=frozenset({REGION_WALLONIA}),
    ),
    _ContractDef("octaplus_boostflex", "OCTA+ Boost Flex", "variable", "BOOSTFLEX"),
    _ContractDef(
        "octaplus_ecoboostflex", "OCTA+ Eco Boost Flex", "variable", "ECOBOOSTFLEX"
    ),
    _ContractDef(
        "octaplus_basiconline", "OCTA+ Basic Online", "variable", "BASICONLINE"
    ),
)

_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


_LISTING_URL = "https://www.octaplus.be/fr/electricite-gaz-naturel/tarifs"

# The month archive behind the site's "archive fiches tarifaires" page, which
# is a Next.js page calling these two endpoints: the first names the cards a
# month had for a region and customer segment, the second serves one of them
# as a base64 data URL inside JSON rather than as a file. Residential only
# here (TypeContrat=RE), electricity only (Nrj=E).
_ARCHIVE_LISTING_URL = "https://srv.octaplus.be/websiterest/getTarifArchive"
_ARCHIVE_SHEET_URL = "https://srv.octaplus.be/websiterest/getTariffSheet"


def _document_url(contract: _ContractDef, region: str) -> str:
    return f"{_BASE_URL}/E_OCTA_{contract.slug}_RE_{_REGION_TO_CODE[region]}_FR.pdf"


async def probe(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> str | None:
    """Cheap freshness probe: HEAD the per-(contract, region) PDF.

    OCTA+ overwrites its tariff cards in place under stable filenames,
    so the file's Last-Modified header is the right freshness signal.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in _REGION_TO_CODE:
        return None
    return await head_freshness_key(session, _document_url(contract, region))


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """Return every residential electricity slug from OCTA+'s tarifs page.

    The listing links each card directly with the URL pattern
    ``E_OCTA_<SLUG>_RE_(VL|WL)_FR.pdf``. live_check diffs against the slugs
    still sold: a withdrawn product is left out, so its slug coming back reads
    as new.
    """
    try:
        html = await fetch_text(session, _LISTING_URL)
    except ExtractorError:
        return set()
    return set(re.findall(r"E_OCTA_([A-Z]+)_RE_(?:VL|WL)_FR\.pdf", html))


# ---- top-level fetch + parser -------------------------------------------------


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
) -> SupplierSnapshot:
    """Fetch the configured region's PDF for ``contract_id``."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "OCTA+")
    if region not in _REGION_TO_CODE:
        raise ExtractorError(f"OCTA+ {contract_id}: not available in region {region!r}")
    url = _document_url(contract, region)
    with download_each_card_once():
        text = await fetch_pdf_text(session, url)
        if not includes_green_cost(text):
            # A card of before 2027, which the file of a product OCTA+ no
            # longer sells keeps. 1.0pt threshold collapses OCTA+'s heavy
            # character spacing in the tax block ("5 ,0 3 2 9 0 ,2 0 4 2" ->
            # "5,0329 0,2042") while still keeping real word spacing intact.
            text = await fetch_pdf_text_aligned(session, url, x_join_threshold=1.0)
    snap = parse_snapshot(contract_id, text, region, url)
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("OCTA+", snap, _areas(region))
    return snap


def _archive_name_key(name: str) -> str:
    """Fold an archive file name for comparison: the listing prints
    ``2026-06 E OCTA+DYNAMIC RE VL FR.pdf`` where the live URL spells the same
    card ``E_OCTA_DYNAMIC_RE_VL_FR.pdf``, so spacing, underscores, the plus
    sign and case are noise."""
    return re.sub(r"[\s_+]", "", name).upper()


def _archive_json(body: str, what: str) -> Any:
    """The ``Response`` member of an archive endpoint's JSON, or raise.

    Every shape the endpoints can answer with is funnelled into
    ExtractorError, for the reason the sibling resolvers give: a payload that
    is JSON but not the expected shape must read as a failed fetch, never
    escape as a TypeError.
    """
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as err:
        raise ExtractorError(f"OCTA+ archive {what}: parse error: {err}") from err
    if not isinstance(payload, dict) or "Response" not in payload:
        raise ExtractorError(f"OCTA+ archive {what}: no 'Response' in the reply")
    return payload["Response"]


async def _resolve_archive_name(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    region: str,
    month_first: date,
) -> str | None:
    """The archive's file name for ``contract`` in ``region`` for one month,
    or ``None`` when that month lists no such card."""
    query = urlencode(
        {
            "Lang": "FR",
            "Region": _REGION_TO_CODE[region],
            "AnneeMois": f"{month_first.year:04d}{month_first.month:02d}",
            "Nrj": "E",
            "Canal": "website",
            "TypeContrat": "RE",
        }
    )
    rows = _archive_json(
        await fetch_text(session, f"{_ARCHIVE_LISTING_URL}?{query}", timeout=15),
        "listing",
    )
    if not isinstance(rows, list):
        raise ExtractorError("OCTA+ archive listing: 'Response' is not a list")
    wanted = _archive_name_key(
        f"{month_first.year:04d}-{month_first.month:02d} E OCTA+{contract.slug}"
        f" RE {_REGION_TO_CODE[region]} FR.pdf"
    )
    names: list[str] = [
        row["NomPdf"]
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("NomPdf"), str)
    ]
    for name in names:
        if _archive_name_key(name) == wanted:
            return name
    # The March 2026 listing names its fixed cards FIXEDD and ECOFIXEDD. A name
    # that differs only by a doubled letter is taken when it is the only one:
    # no two products in the range fold onto each other that way, and a month
    # that lists two such names is left unread rather than guessed.
    loose = _archive_name_loose(wanted)
    near = [
        name for name in names if _archive_name_loose(_archive_name_key(name)) == loose
    ]
    return near[0] if len(near) == 1 else None


def _archive_name_loose(key: str) -> str:
    """A folded archive name with runs of one character collapsed, which is
    the only typo the listing has been seen to make."""
    return re.sub(r"(.)\1+", r"\1", key)


async def _fetch_archive_pdf(session: aiohttp.ClientSession, name: str) -> bytes:
    """The archived card ``name`` as PDF bytes, unwrapped from the JSON data
    URL the sheet endpoint serves it in."""
    query = urlencode({"Canal": "website", "RequestedPDF": name})
    reply = _archive_json(
        await fetch_text(session, f"{_ARCHIVE_SHEET_URL}?{query}", timeout=60),
        "sheet",
    )
    sheet = reply.get("TariffSheet") if isinstance(reply, dict) else None
    if not isinstance(sheet, str) or "base64," not in sheet:
        raise ExtractorError(f"OCTA+ archive sheet: no PDF data for {name!r}")
    try:
        payload = base64.b64decode(sheet.split("base64,", 1)[1], validate=False)
    except (ValueError, TypeError) as err:
        raise ExtractorError(f"OCTA+ archive sheet: bad base64 for {name!r}") from err
    if not _is_pdf_payload(payload):
        raise ExtractorError(f"OCTA+ archive sheet: {name!r} is not a PDF")
    return _strip_pdf_prefix(payload)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card OCTA+ published for one past month, or ``None``.

    The live cards overwrite in place, but the site's archive page is backed
    by two endpoints: one lists the month's cards for a region, the other
    hands one of them back as a base64 data URL in JSON. The text is
    extracted with the same word-coordinate alignment ``fetch`` uses, in a
    worker thread like the shared helper does, since a tariff card is a lot
    of pure-Python parsing to run on the event loop. The dynamic cards print
    a validity date, the authoritative cross-check; the fixed ones print the
    month as ``MM/YYYY`` in their title, which the fallback tier reads.

    Until this existed a contract start date did nothing on an OCTA+ entry:
    the signing-cohort splice had no card to read, and every past month of
    the year-to-date billed on the current card as a proxy. Every failure but
    a transient one, which the month cache asks again, comes back as ``None``,
    its answer for a month with no card.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in _REGION_TO_CODE:
        return None
    if contract.regions is not None and region not in contract.regions:
        return None
    first = date(year_month.year, year_month.month, 1)
    try:
        name = await _resolve_archive_name(session, contract, region, first)
        if name is None:
            return None
        payload = await _fetch_archive_pdf(session, name)
        url = f"{_ARCHIVE_SHEET_URL}?RequestedPDF={name}"
        # Through the readers' render seam, not a bare thread: the card
        # archiver keeps what passes there, and this card arrived base64
        # inside JSON rather than through a reader.
        text = (
            await render_pdf("plain", url, payload, extract_pdf_text)
            if first >= _PLAIN_TEXT_FROM
            else ""
        )
        if not includes_green_cost(text):
            text = await render_pdf(
                "aligned",
                url,
                payload,
                lambda bytes_: extract_pdf_text_aligned(bytes_, 3, 1.0),
            )
        snap = parse_snapshot(contract_id, text, region, url)
        if region == REGION_WALLONIA and not snap.dsos:
            # The aligned text of most Walloon cards up to December 2025
            # smears their seven-column table, which pypdf's render prints
            # whole. A second render, so only for a card that read no row,
            # and one pypdf cannot read keeps what the aligned text gave.
            with contextlib.suppress(ExtractorError):
                plain = await render_pdf("plain", url, payload, extract_pdf_text)
                snap = replace(snap, dsos=_extract_wallonia_2025_dsos(plain))
    except ExtractorError as err:
        # A timeout, a reset or a 5xx says nothing about the month: raise,
        # so the month cache retries it instead of caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return None
    if running_month_short_of_an_area(snap.dsos, _areas(region), first):
        return None
    return archive_validity_check(snap, text, first, month_names=FR_MONTHS)


def parse_snapshot(
    contract_id: str, text: str, region: str, source_url: str = _BASE_URL
) -> SupplierSnapshot:
    """Pure parser exposed for unit tests."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "OCTA+")

    included = includes_green_cost(text)
    energy = _extract_energy(text, contract.kind)
    # The cards since January 2027 state no feed-in price. An earlier one that
    # reads none is refused.
    injection = (
        None
        if included and states_no_feed_in(text)
        else _extract_injection(text, contract.kind)
    )
    valid_until: date | None
    if included:
        first_day, valid_until = card_days(text)
        publication_label = f"{first_day:%m/%Y}"
    else:
        publication_label = _extract_publication_month(text)
        valid_until = parse_valid_until(text)
    federal_excise, energy_contribution, region_connection_fee, excise_bands = (
        _extract_taxes(text, region)
    )
    flanders_renewables = 0.0
    wallonia_renewables = 0.0
    if region == REGION_FLANDERS:
        flanders_renewables = _extract_flanders_renewables(text)
        dsos = _extract_flanders_dsos(text)
    else:
        wallonia_renewables = _extract_wallonia_renewables(text)
        dsos = _extract_wallonia_dsos(text)
    if included:
        # Taken out of the rates and kept beside them, so that the two add up
        # to the price printed (``TaxOverlay.renewables_signed``).
        green = flanders_renewables + wallonia_renewables
        energy = without_included(energy, green, green)

    # Only a formula is grossed by the card's rate; the printed rates of a
    # fixed or Impact card are already VAT-inclusive whatever the header says.
    card_vat, assumed_vat = vat_basis(printed_vat_rate(text, _VAT_RE), energy)
    credit_note = _extract_credit_note(text)
    return SupplierSnapshot(
        supplier="octaplus",
        contract=contract_id,
        energy=energy,
        dsos=dsos,
        taxes=TaxOverlay(
            federal_excise=federal_excise,
            federal_excise_bands=excise_bands,
            energy_contribution=energy_contribution,
            flanders_renewables=flanders_renewables,
            wallonia_renewables=wallonia_renewables,
            renewables_signed=included,
            region_connection_fee=region_connection_fee,
            energy_fund_eur_per_month=0.0,
            vat_rate=0.0,
            card_vat_rate=card_vat,
            assumed_vat_rate=assumed_vat,
        ),
        source_url=source_url,
        publication_label=publication_label,
        valid_until=valid_until,
        injection=injection,
        supplier_prosumer_eur_per_kva_year=_extract_supplier_prosumer(
            text, contract.kind
        ),
        welcome_credit_eur=credit_note,
        # A card granting no note keeps the field's default. Marking it
        # anniversary as well billed nothing differently and rewrote 175
        # archive rows that grant nothing.
        welcome_credit_kind=(
            WELCOME_CREDIT_ANNIVERSARY
            if credit_note is not None
            else WELCOME_CREDIT_PRO_RATA
        ),
        minimum_fee=minimum_fee(text),
        network_year=network_year(publication_label),
    )


# The credit note the June to September 2026 cards print: "Tous nos clients,
# existants et nouveaux, reçoivent une note de crédit de 180 € après une
# année de consommation sur base de ce tarif (promotion unique, non cumulable
# avec d'autres avantages)". 180 on Fixed and Fixed Impact (150 in June), 110
# on Flux, 95 on Dynamic (65 in June), none on the Eco cards or Smart Variable,
# and none on the October cards. A lump on the invoice after a year, on the
# card's TVAC basis; Flux spells that out after the amount.
#
# The cards of July 2025 to May 2026 grant every new contract "une réduction
# (*) de 60 € TVA incluse", its footnote saying "accordée après douze mois
# ininterrompus de consommation" on a credit note as well: 30 on Fixed in 2025
# and 60 in 2026 (Fixed Impact too), 84,80 on Flux and 110 from October, 65 on
# Dynamic from February. March's Fixed cards keep it to a contract signed on
# the first six days ("Proposition valable du 01/03/2026 au 06/03/2026"), which
# a signing month cannot tell apart, so theirs is not read.
_CREDIT_NOTE_RE = re.compile(
    r"(?:note\s+de\s+cr[ée]dit|r[ée]duction(?:\s+\(\*\))?)"
    r"\s+de\s+(\d+(?:[.,]\d+)?)\s*€",
    re.IGNORECASE,
)
_SIGNING_DAYS_RE = re.compile(r"Proposition\s+valable\s+du", re.IGNORECASE)


def _extract_credit_note(text: str) -> float | None:
    """The year-one credit note in EUR, or None on a card that grants none."""
    match = _CREDIT_NOTE_RE.search(text)
    if match is None or _SIGNING_DAYS_RE.search(text):
        return None
    return to_float(match.group(1))


# ---- energy block -------------------------------------------------------------


def _extract_yearly_fee(text: str) -> float:
    """Capture the 'Redevance fixe' / yearly subscription line.

    Every OCTA+ residential card the integration covers prints this
    line (~65 EUR/year). A regex miss is a layout drift that would
    silently drop the fee from the user's annual estimate; raise
    rather than default to 0 so the coordinator surfaces the failure
    and serves the cached snapshot until the layout is fixed.
    """
    # Some 2024 and 2025 Smart Variable cards leave the unit out.
    match = re.search(r"Redevance fixe(?: \(€/an\))?\s+([\d.,]+)", text)
    if match is None:
        raise ExtractorError("OCTA+: yearly fee (Redevance fixe) not found")
    return to_float(match.group(1))


# The card header ("Tarifs 6% TVAC"), printed through May 2026 and not since.
_VAT_RE = re.compile(r"Tarifs\s+(\d+(?:[.,]\d+)?)\s*%\s*TVAC")
# What the formulas are grossed by when the header is missing, recorded on the
# snapshot as assumed (assumed_vat_rate) for _resolve_snapshot to rescale.
_RESIDENTIAL_VAT = 1.0 + VAT_RATE_REDUCED


def _vat_multiplier(text: str) -> float:
    """Read the VAT % from the card header ('Tarifs 6% TVAC')."""
    return vat_multiplier(text, _VAT_RE, default=_RESIDENTIAL_VAT)


def _extract_energy(
    text: str, kind: TariffKind
) -> DynamicRates | FixedRates | ImpactRates | VariableRates:
    yearly_fee = _extract_yearly_fee(text)
    if kind == "dynamic":
        # Dynamic cards bury the consumption formula in prose, e.g.:
        #   "La formule tarifaire HTVA (en €/MWh) est la suivante:
        #    Epex 15' * 1,083 + 4,17"
        # The injection formula has the same shape but lives in the
        # "Le prix de votre injection" section; pick the first formula
        # that is not that one.
        formula = _dynamic_consumption_formula(text)
        if not formula:
            raise ExtractorError("could not parse OCTA+ dynamic formula")
        coefficients = _formula_coefficients(text, formula, feed_in=False)
        if coefficients is None:
            raise ExtractorError("OCTA+ dynamic formula in a unit no card has used")
        factor, base = coefficients
        # Formula is HTVA; the rest of the snapshot is TVAC, so apply
        # the parsed VAT multiplier.
        vat = _vat_multiplier(text)
        return DynamicRates(
            factor=factor * vat,
            base=base * vat,
            yearly_fixed_fee=yearly_fee,
            # OCTA+ indexes on the 15-minute Epex spot ("Epex 15'"), so
            # the contract bills per quarter-hour like Engie / Cociter /
            # EBEM / Ecofix. Without this the live price table aggregates
            # to hourly and the current / next-slot sensors and the
            # cheapest-window service lose the native 15-minute grid. A card
            # from before 2026 names "Belpex Hourly", which a contract signed
            # on it settles on by the clock hour.
            quarter_hourly="Hourly" not in formula.group(0),
        )

    if kind == "tou_impact":
        # OCTA+ Impact comptage (SMR3) prints three CWaPE-band supplier rates
        # on the Fixed card (Impact Eco / Medium / Pic, c€/kWh); they follow
        # the same PIC/MEDIUM/ECO windows as the DSO's Impact distribution.
        pic = _meter_value(text, r"Impact Pic")
        medium = _meter_value(text, r"Impact Medium")
        eco = _meter_value(text, r"Impact Eco")
        if pic is None or medium is None or eco is None:
            raise ExtractorError("could not parse OCTA+ Impact energy block")
        return ImpactRates(pic=pic, medium=medium, eco=eco, yearly_fixed_fee=yearly_fee)

    # Static / variable: the energy table prints values column-major
    # so the aligned helper gives clean rows like:
    #   "Compteur monohoraire 15,86 4,72"
    #   "Compteur Heures pleines 18,67 4,72"  (or "Heures pleines 18,67 4,72")
    #   "Heures creuses 13,77 4,72"
    #   "Compteur exclusif nuit 14,85 -"
    mono = _meter_value(text, r"Compteur monohoraire")
    # The same cards print each figure between the two words of its label.
    peak = _meter_value(text, r"Heures pleines") or _meter_value(
        text, r"Heures", rest=r"(?:Compteur )?pleines"
    )
    offpeak = _meter_value(text, r"Heures creuses") or _meter_value(
        text, r"Heures", rest="creuses"
    )
    excl = _meter_value(text, r"Compteur exclusif nuit")
    if mono is None:
        raise ExtractorError(f"could not parse OCTA+ {kind} energy block")
    # OCTA+ cards always print the bi-hourly table, so a missing Heures
    # pleines / Heures creuses row is a layout drift, not a mono-only
    # card. Without this a drift would silently bill a bi-hourly user the
    # single rate. (Compteur exclusif nuit is a separate optional circuit,
    # so it stays nullable.)
    if peak is None or offpeak is None:
        raise ExtractorError(f"could not parse OCTA+ {kind} bi-hourly rates")
    rates = fixed_or_variable_rates(
        kind,
        single=mono,
        peak=peak,
        offpeak=offpeak,
        exclusive_night=excl,
        yearly_fixed_fee=yearly_fee,
    )
    if not isinstance(rates, VariableRates):
        return _with_impact_bands(text, rates)
    # A variable card indexes consumption on the MONTHLY Epex RLP and says the
    # figures above are not the rate: "Les prix de l'electricite consommee
    # mentionnes en page 1 sont purement indicatifs et sont bases sur la valeur
    # actuelle du parametre 'V-test' ... les prix moyens attendus pour les 12
    # mois a venir". A forward estimate of a year is not a lagged index: over
    # Jan-Aug 2026 the printed figure ran +9,4% to +19,8% against the contract
    # with single months as far out as +50%, while resolving the formula
    # against the month never swings.
    #
    # Epex RLP M weights the day-ahead by "une moyenne arithmetique des profils
    # de consommation RLP de tous les gestionnaires de reseau de distribution",
    # in the words of octaplus.be/prixelec, which publishes each month's value:
    # the mean over every column of Synergrid's workbook, on which June,
    # August and November 2026 come out at the 121,06, 135,11 and 237,80
    # EUR/MWh it lists.
    #
    # The cards since January 2027 settle on the plain mean instead.
    vat = _vat_multiplier(text)
    on_mean = includes_green_cost(text)
    formulas = mean_month_formulas(text) if on_mean else RLP_MONTH
    coefs = _month_coefficients(text, formulas.meters, vat)
    if "single" not in coefs:
        # Every variable card states the formula. A miss is a layout drift,
        # and silently billing the V-test estimate is what this exists to
        # stop, so leave the printed rates and let the live check say so.
        return rates
    bands = _month_coefficients(text, formulas.bands, vat)
    banded = _with_impact_bands(text, rates)
    if (
        banded.impact_pic is not None
        and "peak" in coefs
        and "offpeak" in coefs
        and len(bands) == len(formulas.bands)
    ):
        rates = replace(
            banded,
            formula_factor_pic=bands["pic"][0],
            formula_base_pic=bands["pic"][1],
            formula_factor_medium=bands["medium"][0],
            formula_base_medium=bands["medium"][1],
            formula_factor_eco=bands["eco"][0],
            formula_base_eco=bands["eco"][1],
        )
    return replace(
        rates,
        month_indexed=True,
        rlp_indexed=not on_mean,
        rlp_blend="distinct" if on_mean else "columns",
        formula_factor=coefs["single"][0],
        formula_base=coefs["single"][1],
        formula_factor_peak=coefs.get("peak", (None, None))[0],
        formula_base_peak=coefs.get("peak", (None, None))[1],
        formula_factor_offpeak=coefs.get("offpeak", (None, None))[0],
        formula_base_offpeak=coefs.get("offpeak", (None, None))[1],
        formula_factor_exclusive_night=coefs.get("exclusive_night", (None, None))[0],
        formula_base_exclusive_night=coefs.get("exclusive_night", (None, None))[1],
    )


def _month_coefficients(
    text: str, patterns: dict[str, re.Pattern[str]], vat: float
) -> dict[str, tuple[float, float]]:
    """Each pattern's formula as a TVAC factor and base on a EUR/kWh index,
    keyed as ``patterns`` is. A formula that does not read, or one stated in a
    unit no card has used, is left out."""
    pairs: dict[str, tuple[float, float]] = {}
    for key, pattern in patterns.items():
        match = pattern.search(text)
        if match is None:
            continue
        coefficients = _formula_coefficients(text, match, feed_in=False)
        if coefficients is not None:
            pairs[key] = (coefficients[0] * vat, coefficients[1] * vat)
    return pairs


def _with_impact_bands[Rates: (FixedRates, VariableRates)](
    text: str, rates: Rates
) -> Rates:
    """``rates`` with the CWaPE bands a Walloon card prints beside its
    meters: "Impact Pic 22,57", "Impact Medium 18,99", "Impact Eco 14,00".

    The card prices the product two ways and the customer picks one, so an
    entry on the Impact configuration bills these rather than the mono or
    day/night rate: routed onto those, the October 2026 Boost Flex billed
    about 30 EUR a year too much at 3500 kWh, Eco Boost Flex about 52, and
    December's Boost Fix about 36. Smart Variable prints "-" in each row and
    the Flemish cards print no rows, which leaves the bands unset. All three
    or none, and on a variable card the caller keeps them only beside the
    bands' own formulas: June 2026's cards print the rows with none, and
    bands no index can re-price are bands a signing cohort cannot carry, so
    such a card keeps billing its meter rates.
    """
    pic = _meter_value(text, r"Impact Pic")
    medium = _meter_value(text, r"Impact Medium")
    eco = _meter_value(text, r"Impact Eco")
    if pic is None or medium is None or eco is None:
        return rates
    return replace(rates, impact_pic=pic, impact_medium=medium, impact_eco=eco)


def _meter_value(text: str, label_pattern: str, rest: str = "") -> float | None:
    """The first figure of the row ``label_pattern`` names, whose label goes on
    with ``rest`` on the line after the figures, where one is given."""
    wrapped = rf"[^\n]{{0,60}}+\n{rest}\b" if rest else ""
    match = re.search(rf"{label_pattern}\s++([\d.,]++){wrapped}", text)
    if not match:
        return None
    return to_float(match.group(1)) / 100.0


# Banner month -> zero-padded number. Keys are accent-folded (matching
# the fold_accents() applied to the parsed banner) so "février" / "août"
# / "décembre" resolve.
_FRENCH_MONTHS: dict[str, str] = {
    fold_accents(name): f"{i:02d}" for i, name in enumerate(FR_MONTHS, 1)
}


def _extract_publication_month(text: str) -> str:
    """Pull MM/YYYY off the OCTA+ card.

    Cards through mid-2026 printed ``Clients résidentiels en <region> -
    MM/YYYY - Tarifs N% TVAC`` near the top; anchor on that prose so a
    footer reference matching ``-MM/YYYY-`` can't shadow the title date.
    The 2026 redesign dropped that line and moved the date to a
    ``FICHE TARIFAIRE <MOIS> <YYYY>`` banner with the French month spelled
    out (accented), so fall back to that. The cards since January 2027 print
    neither (``card_days``).
    """
    match = re.search(
        r"Clients\s+r[ée]sidentiels[^\n]{0,80}?-\s*(\d{1,2})/(\d{4})\s*-",
        text,
    )
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    banner = re.search(r"FICHE\s+TARIFAIRE\s+([^\s\d]+)\s+(\d{4})", text)
    if banner:
        month = _FRENCH_MONTHS.get(fold_accents(banner.group(1)))
        if month:
            return f"{month}/{banner.group(2)}"
    return ""


def _extract_injection(text: str, kind: TariffKind) -> InjectionRates:
    # The 'Compteur monohoraire' line prints the consumption columns, then
    # the injection ones: "17,47 5,37" on the 2026 cards. Up to 2025 a
    # variable card prints its consumption twice, "Prix mensuels" and "Prix
    # estimés", and a fixed card its one price, followed up to April 2025 by
    # the injection twice too. The figure is the first injection column, the
    # one a fixed card of the same month prints: "12,09 16,23 5,92 8,73" on
    # Smart Variable's November 2023 card, 5,92 as on Fixed's. Read as the
    # second figure, the variable cards credited the price their consumption
    # was estimated at. A figure can be negative, "14,99 -0,49 1,73" in May
    # 2025.
    match = re.search(r"Compteur monohoraire((?:[ \t]+-?[\d.,]+)+)", text)
    figures = match.group(1).split() if match else []
    consumption = 2 if kind == "variable" and len(figures) >= 3 else 1
    current = (
        to_float(figures[consumption]) / 100.0 if len(figures) > consumption else None
    )

    factor: float | None = None
    base: float | None = None
    formula: str | None = None
    spp_indexed = False
    month_indexed = False
    if kind == "dynamic":
        # Injection formula appears after the prose
        # "Le prix de votre injection est indexé ..."
        # so we anchor on that lead-in to skip the consumption formula.
        inj = _injection_formula(text)
        coefficients = (
            None if inj is None else _formula_coefficients(text, inj, feed_in=True)
        )
        if inj is not None and coefficients is not None:
            # Injection is VAT-exempt.
            factor, base = coefficients
            formula = inj.group(0)
    else:
        # Every other card settles the credit on a MONTHLY index: "Le prix de
        # votre injection est indexé mensuellement sur base du paramètre
        # d'indexation de la Epex SPP ... La valeur de la Epex du mois en cours
        # ne sera connue qu'en fin de mois". The c/kWh figure read off the
        # meter line above sits in the card's "Prix estimés" column and is an
        # estimate, not the rate, so it is kept only as the fallback.
        #
        # The card states one formula per meter configuration. They are
        # identical today and InjectionRates carries a single pair, so the
        # coefficients are surfaced only while all of them agree: a card that
        # splits them keeps the estimate rather than billing two meter types
        # on a third one's formula. A row in a unit no card has used is one
        # that does not agree.
        #
        # The cards up to March 2025 index it on the plain monthly Belpex
        # instead. Left unread, a contract signed on one kept only the card's
        # estimate, and from April 2025 was credited the later cards' SPP
        # formulas, on an index and terms its own card does not name.
        rows = list(_SPP_FORMULA_RE.finditer(text))
        on_spp = bool(rows)
        if not on_spp:
            rows = _belpex_month_feed_in_rows(text)
        distinct = {_formula_coefficients(text, row, feed_in=True) for row in rows}
        pair = distinct.pop() if len(distinct) == 1 else None
        if pair is not None:
            factor, base = pair
            formula = rows[0].group(0)
            # Epex SPP is the solar-weighted mean, the Belpex the plain one.
            # The flag routes the coefficients to the delivery month's own
            # mean and keeps them off the hourly spot, which they are not
            # coefficients for.
            spp_indexed = on_spp
            month_indexed = not on_spp

    if current is None and factor is None:
        raise ExtractorError("OCTA+: feed-in price not found")
    return InjectionRates(
        current=current,
        factor=factor,
        base=base,
        formula=formula,
        spp_indexed=spp_indexed,
        month_indexed=month_indexed,
    )


# ---- taxes --------------------------------------------------------------------


# ---- DSO row parsers ----------------------------------------------------------


_OCTAPLUS_REGIONS = frozenset({REGION_FLANDERS, REGION_WALLONIA})

# Contracts whose feed-in credit indexes on a MONTHLY mean. The credit
# resolves against ENTSO-E spots the energy leg never fetches, so the config
# flow has to offer the optional key or the formula can never resolve and every
# path falls back to the card's printed figure. See
# ``Contract.spot_indexed_injection``.
# Every non-dynamic OCTA+ product indexes injection on the monthly Epex SPP;
# the dynamic pair indexes per quarter-hour through its energy formula.

# The variable cards print one formula per meter, on "Epex RLP M" or since 2027
# on "Epex M", and settle on the delivery month; the fixed cards and their Impact twins print the rate they
# bill.
_MONTHLY_ENERGY_CONTRACTS: frozenset[str] = frozenset(
    {
        "octaplus_smartvariable",
        "octaplus_flux",
        "octaplus_ecoflux",
        "octaplus_boostflex",
        "octaplus_ecoboostflex",
        "octaplus_basiconline",
    }
)

EXTRACTOR = SupplierExtractor(
    sweep_cost_s=2.2,
    id="octaplus",
    label="OCTA+",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            regions=c.regions or _OCTAPLUS_REGIONS,
            spot_indexed_injection=c.kind != "dynamic",
            month_indexed_energy=c.contract_id in _MONTHLY_ENERGY_CONTRACTS,
            # The range sold in 2027, whose cards print the tariffs of 2026.
            earlier_network_cards=(
                c.regions or _OCTAPLUS_REGIONS if c.withdrawn is None else frozenset()
            ),
            withdrawn=c.withdrawn,
            first_cards=tuple(
                (region, c.first_card)
                for region in sorted(c.regions or _OCTAPLUS_REGIONS)
                if c.first_card is not None
            ),
            # "que vous soyez un nouveau client ou un client existant
            # choisissant ce nouveau contrat", "tous nos clients, existants et
            # nouveaux" on the cards of June to September 2026.
            renewal_credit_from=date.min,
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
)
