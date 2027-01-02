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

"""Cociter (Wallonian citizen cooperative) tariff extractor.

Cociter publishes monthly tariff cards under predictable filenames at
https://www.cociter.be/electricite/cartes-tarifaires/:

    RCVar_YMR_Coop-YYMM-fr.pdf   - variable contract (BELIX-indexed)
    RCVaI_SM3_Coop-YYMM-fr.pdf   - variable trihoraire, BELIX-indexed on the
                                   three CWaPE Impact bands (first card: 09/2026,
                                   named RCVaI_YMR_Coop until 10 December 2026)
    RCDyn_SM3_Coop-YYMM-fr.pdf   - dynamic contract (quarter-hourly BELPEX)

YYMM is e.g. ``2604`` for April 2026. Each card includes the energy
formula plus the full DSO + tax overlay for every Wallonian DSO Cociter
serves (AIEG, AIESH, ORES, RESA, REW). All values are VAT-inclusive.

Cociter only sells in Wallonia.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date

import aiohttp

from ..const import (
    DSO_AIEG,
    DSO_AIESH,
    DSO_ORES,
    DSO_RESA,
    DSO_REW,
    LISTING_MAX_BYTES,
    REGION_WALLONIA,
    WALLONIA_DSO_KEYS,
)
from ._cociter_rows import (
    _BELIX_ROW_TAIL,
    _CENTS,
    _VARIABLE_CEILING_ROWS,
    _belix_band_coefficients,
    _coefficients,
    _formula_unit,
    _indicative,
    _optional_indicative,
    _price_ceilings,
    _row,
)
from ._cociter_settle import published_belix
from ._links import on_page_site
from ._parse import (
    SIGN_CHARS,
    numeric_row,
    parse_sign,
    require_every_area,
    running_month_short_of_an_area,
    stated_unit,
    to_float,
)
from ._pdf import (
    FR_MONTHS,
    fetch_pdf_text,
    fetch_text,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import (
    Contract,
    DynamicRates,
    EnergyRates,
    ImpactRates,
    InjectionRates,
    VariableRates,
)
from ._settle import settled_energy
from ._validity import (
    archive_validity_check,
    parse_valid_until,
)
from .base import (
    DsoOverlay,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
    with_vat_basis,
)

_INDEX_URL = "https://www.cociter.be/electricite/cartes-tarifaires/"

# French month names Cociter prints in the validity header. Used by
# fetch_for_month to confirm a CDN-served PDF actually mentions the
# requested month when parse_valid_until missed.
_FR_MONTHS = FR_MONTHS


# Cociter's current monthly publication patterns. The 4-digit group is YYMM.
#
# The optional ``-<n>`` before ``.pdf`` is WordPress's dedup suffix: it appends
# ``-1``, ``-2``, ... when a file is re-uploaded under a name that already
# exists, and Cociter's site does exactly that (July 2026's dynamic card is
# published as ``RCDyn_SM3_Coop-2607-fr-1.pdf``). Requiring ``-fr.pdf`` to
# follow the month immediately dropped that month from the archive silently:
# the year-to-date walk fell back to the current card for July instead.
_VAR_RE = re.compile(
    r'href="(https?://[^"]*RCVar_YMR_Coop-(\d{4})-fr(?:-\d+)?\.pdf)"', re.IGNORECASE
)
_DYN_RE = re.compile(
    r'href="(https?://[^"]*RCDyn_SM3_Coop-(\d{4})-fr(?:-\d+)?\.pdf)"', re.IGNORECASE
)
# The trihoraire family differs from the variable one by a single letter
# (RCVaI against RCVar), which no amount of case folding can confuse: the
# patterns are IGNORECASE and "i" is still not "r". On 10 December 2026
# Cociter renamed every card of the family from RCVaI_YMR to RCVaI_SM3 and
# took the old files down. The old name stays matched: the archive replays
# its September to November rows against listings that link only it.
_VAI_RE = re.compile(
    r'href="(https?://[^"]*RCVaI_(?:YMR|SM3)_Coop-(\d{4})-fr(?:-\d+)?\.pdf)"',
    re.IGNORECASE,
)

# Cociter prints one row per Wallonian DSO it serves; the labels are the
# uppercase strings that anchor each row in the PDF (case-sensitive). The
# registry key on the right is what the rest of the integration uses. The
# set of keys must equal WALLONIA_DSO_KEYS: if Cociter starts (or stops)
# serving a Wallonian DSO, update both this map and const.WALLONIA_DSO_KEYS
# in lockstep so the snapshot's overlays cover every selectable DSO.
_DSO_KEY: dict[str, str] = {
    "AIEG": DSO_AIEG,
    "AIESH": DSO_AIESH,
    "ORES": DSO_ORES,
    "RESA": DSO_RESA,
    "REW": DSO_REW,
}
_DSO_LABELS = tuple(_DSO_KEY)
assert set(_DSO_KEY.values()) == set(WALLONIA_DSO_KEYS), (
    "Cociter DSO map drifted from const.WALLONIA_DSO_KEYS"
)

_CONTRACT_PATTERNS: dict[str, re.Pattern[str]] = {
    "cociter_variable": _VAR_RE,
    "cociter_variable_impact": _VAI_RE,
    "cociter_dynamic": _DYN_RE,
}


async def fetch(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,  # Cociter only sells in Wallonia.
) -> SupplierSnapshot:
    """Fetch + parse Cociter's latest published card for ``contract_id``."""
    pattern = _CONTRACT_PATTERNS.get(contract_id)
    if pattern is None:
        raise ExtractorError(f"unknown Cociter contract {contract_id!r}")

    pdf_url, label = await _find_latest(session, pattern)
    text = await fetch_pdf_text(session, pdf_url)
    snap = parse_snapshot(text, contract_id, pdf_url, label)
    # Here and not in the reader: a past month's card keeps a short table.
    require_every_area("Cociter", snap, _DSO_KEY.values())
    return snap


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,  # Cociter only sells in Wallonia.
    year_month: date,
) -> SupplierSnapshot | None:
    """Fetch the Cociter card for a specific (year, month).

    Cociter's listing keeps every monthly card linked under the same
    page. We fetch it once, find the URL whose YYMM suffix matches the
    requested year_month, and parse. Returns None when the listing
    doesn't list the month, the URL 404s, or the PDF doesn't parse -
    the coordinator falls back to the current snapshot as a proxy.

    A month-indexed card is then settled on the BELIX the next card prints
    for it (:func:`_settle_on_next_card`), from the same listing.
    """
    pattern = _CONTRACT_PATTERNS.get(contract_id)
    if pattern is None:
        return None
    try:
        html = await fetch_text(session, _INDEX_URL, limit=LISTING_MAX_BYTES)
    except ExtractorError as err:
        # A timeout, a reset or a 5xx says nothing about the month: raise,
        # so the month cache retries it instead of caching it as absent.
        if is_transient_fetch_error(str(err)):
            raise
        return None
    found = await _card_for_month(session, html, pattern, contract_id, year_month)
    if found is None or running_month_short_of_an_area(
        found[0].dsos, _DSO_KEY.values(), year_month
    ):
        return None
    return await _settle_on_next_card(
        session, html, pattern, contract_id, year_month, found[0]
    )


async def _card_for_month(
    session: aiohttp.ClientSession,
    html: str,
    pattern: re.Pattern[str],
    contract_id: str,
    year_month: date,
) -> tuple[SupplierSnapshot, str] | None:
    """The validated card the listing holds for ``year_month``, and its text."""
    target_yymm = f"{year_month.year % 100:02d}{year_month.month:02d}"
    # A month can appear twice when Cociter re-uploads its card: WordPress
    # keeps the original and adds "-1" to the newcomer, so the suffixed URL is
    # the NEWER file. Take the highest suffix rather than the first match, or
    # a re-upload correcting the original would be ignored.
    candidates = [url for url, yymm in _listed(html, pattern) if yymm == target_yymm]
    if not candidates:
        return None
    # Newest first, but fall through to an older edition when it does not
    # parse. A re-upload is not always an improvement: July 2026's dynamic
    # card was republished with the index renamed from "QUARTER HOURLY BELPEX"
    # to "15 MIN BELPEX", the meter labels dropped and the injection prose
    # moved BELOW its own formula. Taking only the newest lost that month from
    # the archive walk outright, and the walk then billed July at the current
    # card's overlays, while the original, which parses and agrees with the
    # August card, was still served at its unsuffixed URL.
    # Last resort, after every LISTED edition has failed to parse: the
    # original the re-upload displaced. WordPress keeps it at the unsuffixed
    # URL and Cociter keeps serving it, but drops the link, so no ordering
    # over the listing can reach it. Derived from the same "-N" convention
    # _dedup_rank reads, and only ever fetched once the listed ones are out.
    ordered = sorted(candidates, key=_dedup_rank, reverse=True)
    ordered += [
        stripped
        for url in ordered
        if (stripped := re.sub(r"-\d+(\.pdf)$", r"\1", url)) != url
        and stripped not in candidates
    ]
    for pdf_url in ordered:
        try:
            text = await fetch_pdf_text(session, pdf_url)
            snap = parse_snapshot(
                text, contract_id, pdf_url, _yymm_to_label(target_yymm)
            )
        except ExtractorError as err:
            # A timeout, a reset or a 5xx says nothing about the edition:
            # raise, so the month cache retries the month instead of
            # caching it as absent once every edition has been tried.
            if is_transient_fetch_error(str(err)):
                raise
            continue
        checked = archive_validity_check(snap, text, year_month, month_names=_FR_MONTHS)
        return None if checked is None else (checked, text)
    return None


async def _settle_on_next_card(
    session: aiohttp.ClientSession,
    html: str,
    pattern: re.Pattern[str],
    contract_id: str,
    year_month: date,
    snap: SupplierSnapshot,
) -> SupplierSnapshot:
    """Settle a month-indexed month on the BELIX the next card prints for it.

    Note (7) bills the delivery month on its own BELIX, while the card prints
    its rates on the month before's, so a closed month billed on its own card
    runs one index behind: over January to September 2026, between 1,86 c/kWh
    over and 2,15 c/kWh under on the mono row. The next card names the month
    and its BELIX, and that is what the month is billed at.

    While that card is not out the printed rates stand and the month is
    provisional, so the monthly cache asks again. A next card naming another
    month settles nothing. The dynamic card bills the quarter-hour spot and
    is returned as it is.
    """
    energy = snap.energy
    if not isinstance(energy, (VariableRates, ImpactRates)) or not energy.month_indexed:
        return snap
    following = date(
        year_month.year + (year_month.month == 12), year_month.month % 12 + 1, 1
    )
    found = await _card_for_month(session, html, pattern, contract_id, following)
    if found is None:
        return replace(snap, provisional=True)
    published = published_belix(found[1])
    if published is None or published[0] != year_month:
        return snap
    return replace(snap, energy=settled_energy(energy, published[1]))


async def probe(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,  # Cociter only sells in Wallonia.
) -> str | None:
    """Cheap freshness probe: latest URL for ``contract_id`` from the index.

    Cociter's listing returns no Last-Modified or ETag, so we GET it and
    return the latest matching PDF URL. The URL embeds YYMM so any
    monthly rotation flips the probe key.
    """
    pattern = _CONTRACT_PATTERNS.get(contract_id)
    if pattern is None:
        return None
    try:
        pdf_url, _ = await _find_latest(session, pattern)
    except ExtractorError:
        return None
    return pdf_url


# Family prefix on Cociter's listing -> our registry contract id.
_DISCOVER_FAMILIES = {
    "RCVar_YMR": "cociter_variable",
    "RCVaI_YMR": "cociter_variable_impact",
    "RCVaI_SM3": "cociter_variable_impact",
    "RCDyn_SM3": "cociter_dynamic",
}


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """Return contract ids visible in Cociter's monthly card index.

    Cociter's listing publishes one PDF per (family, month). Map the
    family prefix (RCVar_YMR / RCVaI_SM3 / RCDyn_SM3) back to our contract id and
    surface anything else verbatim: that's the new-product signal.
    """
    try:
        html = await fetch_text(session, _INDEX_URL)
    except ExtractorError:
        return set()
    out: set[str] = set()
    for family in re.findall(
        r"(?<![A-Za-z])(RC[A-Za-z]+_[A-Za-z0-9]+)_Coop-\d+-(?:fr|nl)(?:-\d+)?\.pdf",
        html,
    ):
        out.add(_DISCOVER_FAMILIES.get(family, family))
    return out


# "(0,1 x BELIX + 5) + 6% TVA": the rate every formula row adds, and the one
# the formulas are grossed by.
_VAT_RE = re.compile(r"\)\s*\+\s*(\d+)\s*%\s*TVA")


def parse_snapshot(
    text: str, contract_id: str, source_url: str, publication_label: str
) -> SupplierSnapshot:
    """Pure parser exposed for unit tests."""
    energy = _extract_energy(text, contract_id)
    return with_vat_basis(
        SupplierSnapshot(
            supplier="cociter",
            contract=contract_id,
            energy=energy,
            dsos=_extract_dsos(text),
            taxes=_extract_taxes(text),
            source_url=source_url,
            publication_label=publication_label,
            valid_until=parse_valid_until(text),
            injection=_extract_injection(text),
            supplier_prosumer_eur_per_kva_year=_extract_supplier_prosumer(
                text, contract_id
            ),
        ),
        printed_vat_rate(text, _VAT_RE),
    )


def _extract_supplier_prosumer(text: str, contract_id: str) -> float | None:
    """Cociter's supplier-side compensation-regime PV forfait.

    The variable card bills, on top of the DSO "Tarif prosumer" column, a
    supplier forfait "Forfait panneaux photovoltaiques (en regime de
    compensation)" defined in footnote (6) as "37,10 EUR/kVA/an TVAC". The
    dynamic SMR3 card dispenses with the compensation regime, so it carries
    no such forfait.

    The value is already TVAC and must NOT be VAT-scaled. Anchor on the
    "EUR/kVA/an TVAC" footnote wording, which is unique to this forfait (the
    DSO prosumer column header is the bare "(EUR/kVA/an)"). Every Cociter
    variable card prints it, so a miss is a layout drift; raise rather than
    silently drop it, the same way the injection and tax parsers fail loud.

    The trihoraire card prints the same forfait, so it is read there too, but
    a miss is NOT fatal on that one. It is a September 2026 product with a
    single card published so far, and its DSO table already drops the prosumer
    column the forfait sits beside, so a later edition dropping the forfait
    with it is a plausible editorial change rather than a layout drift. The
    live check asserts it is present, which is where that belongs: CI notices
    while an entry keeps pricing.
    """
    if contract_id not in ("cociter_variable", "cociter_variable_impact"):
        return None
    match = re.search(r"(?<![\d,])([\d,]+)\s*€/kVA/an\s*TVAC", text)
    if not match:
        if contract_id == "cociter_variable_impact":
            return None
        raise ExtractorError("could not parse Cociter compensation-regime PV forfait")
    return to_float(match.group(1))


# The lead-in of the dynamic card's feed-in block, and the formula after it.
# The meter-type label in front of the formula is prose Cociter rewords:
# "Tout compteur", "Compteur SMR3", and from the August 2026 card "Compteur
# pouvant effectuer des mesures par quart d'heure". Any Compteur label is
# matched up to the formula's opening bracket rather than enumerating them,
# so the next rewording doesn't take the injection block offline again. The
# label stays REQUIRED though: made optional, the pattern matches the
# CONSUMPTION formula on a card that prints its injection prose after its
# injection formula, and billed a 1,03 x +3 feed-in.
#
# The label's run to the bracket stops at the next "compteur", and the gap
# after the lead-in at the next lead-in, each of which reaches the same
# formula: run on past them, a line of labels or a card of lead-ins with no
# formula after them was read to its end again from each.
_INJECTION_LEAD = r"Le\s+prix\s+de\s+l['‘’ʼ]\s*injection"
_INJECTION_FORMULA = (
    r"(?:Tout\s+)?[Cc]ompteur(?:(?![Cc]ompteur)[^\n(])*"
    r"\(([\d,]+)\s*x\s*(?:QUARTER\s*HOURL\s*Y\s*|15\s*MIN\s*)?BELPEX\s*"
    rf"([{SIGN_CHARS}])\s*([\d,]+)\)"
)


# The unit of the Belpex the dynamic and feed-in formulas multiply, from the
# notes near the end of the card: "Les cotations journalières BEL PEX sont
# exprimées en €/MWh." on every variable and trihoraire card (BELPEX in one
# word on the November 2026 variable one), "Les cotations quart-horaire
# QUARTER HOURL Y BELPEX sont exprimées en €/MWh." on every dynamic one,
# always in €/MWh.
# It is the only such sentence on a card (note (7)'s is the BELIX's), and it
# ends 5639 to 8919 characters past the feed-in formula and 11441 to 12069
# past the dynamic one.
_BELPEX_UNIT_RE = re.compile(r"BEL\s*PEX\s+sont\s+exprimées\s+en\s+([^.\n]{1,20})\.")
_BELPEX_UNIT_REACH = 15000
_BELPEX_UNIT = "€/MWh"


def _require_belpex_unit(text: str, formula: re.Match[str], reader: str) -> None:
    """Refuse the Belpex formula ``formula`` holds from group 1 on where the
    notes no longer state its Belpex in €/MWh, the scale it is read on."""
    unit = stated_unit(
        text,
        _BELPEX_UNIT_RE,
        (formula.start(1), formula.end()),
        after=_BELPEX_UNIT_REACH,
    )
    if unit != _BELPEX_UNIT:
        raise ExtractorError(
            f"Cociter {reader} formula on a BELPEX in {unit or 'no stated unit'}, "
            f"expected {_BELPEX_UNIT}"
        )


def _extract_injection(text: str) -> InjectionRates:
    """Parse Cociter's injection formula.

    Every card leads it in with "Le prix de l'injection varie chaque quart
    d'heure", which the variable cards worded "chaque heure" until May 2026,
    and prints it hTVA after a meter label. The variable cards print
    ``Tout compteur à relevé annuel (0,097 x BELPEX – 2,1)`` until July 2026
    and ``Compteur pouvant effectuer des mesures par quart d'heure (0,097 x
    QUARTER HOURLY BELPEX – 2,1)`` since, the dynamic card ``Compteur SMR3
    (0,097 x QUARTER HOURLY BELPEX – 2,1)``. Injection is VAT-exempt for
    residential.

    Every Cociter card publishes an injection formula, so a miss
    is a layout drift, not a fee-free contract; raise rather than return
    None (which the coordinator would treat as a zero credit), the same
    way the taxes parser fails loud. This keeps last-good data and
    surfaces the breakage in the logs and live-check.

    The dynamic card carries two Compteur SMR3 formulas (consumption
    first, injection later); anchor the regex on the ``Le prix de
    l'injection`` lead-in so the second formula is the one that
    matches even when both sides use the same sign character.

    Accept any of ``+ - ‒ – — U+2212`` between the BELPEX factor and
    the base: Cociter prints en-dash today, but a sign flip (or a
    swap to Unicode minus) shouldn't silently drop the rate. The
    sign is captured and applied to the base instead of being
    hardcoded.
    """
    formula = re.search(
        rf"{_INJECTION_LEAD}(?:(?!{_INJECTION_LEAD}).)*?{_INJECTION_FORMULA}",
        text,
        re.S,
    )
    if formula is None:
        # Every card the archive holds prints the lead-in, the variable ones
        # since September 2024. One that drops it is read off the first
        # formula on a Compteur line, the feed-in one on the variable cards
        # only: on the dynamic card that is the consumption formula.
        formula = re.search(_INJECTION_FORMULA, text)
    if not formula:
        raise ExtractorError("could not parse Cociter injection formula")
    _require_belpex_unit(text, formula, "injection")
    factor_pdf = to_float(formula.group(1))
    base_pdf_cents = parse_sign(formula.group(2)) * to_float(formula.group(3))
    return InjectionRates(
        current=None,
        factor=factor_pdf * 10.0,
        base=base_pdf_cents / 100.0,
        formula=formula.group(0),
    )


# The trihoraire card announces itself in its own title, "Carte tarifaire (1)
# septembre 2026 a prix variable trihoraire". Discriminating on that rather
# than on the absence of a header the other two cards carry: an old edition
# wording "Bihoraire" differently must not be read as this layout, whose DSO
# row has one column FEWER and would silently map PIC onto the mono rate.
_TRIHORAIRE_CARD_RE = re.compile(r"prix\s+variable\s+trihoraire", re.IGNORECASE)

# The three CWaPE Impact bands, as the trihoraire card labels them. It also
# prints a "Compteur exclusif nuit" row carrying the ECO formula, which is
# deliberately not parsed: ImpactRates has no exclusive-night slot, and a
# tou_impact contract only offers the dynamic (SMR3) meter in the config flow,
# so a dedicated night circuit cannot be configured on one.
_IMPACT_BANDS: tuple[tuple[str, str], ...] = (
    ("pic", r"Heures PIC"),
    ("medium", r"Heures MEDIUM"),
    ("eco", r"Heures ECO"),
)


def _impact_energy(text: str, yearly_fee: float) -> ImpactRates:
    """The trihoraire card: one BELIX formula per CWaPE Impact band.

    Each row is the variable card's mono row three times over: "Heures PIC
    (0,1 x BELIX + 5) + 6% TVA 129,32 19,0079 c€/kWh", so the conversion is
    the same (``_coefficients``): the coefficients print c€/kWh against a
    BELIX in EUR/MWh, giving the factor a x10 and the base a /100, with the
    VAT printed outside the parens landing on both.

    Every band is mandatory. Defaulting one to another's rate would bill a
    third of the day wrong, and a card selling a three-band product with a
    band missing is a layout drift, so this fails loud like the injection,
    tax and transport parsers.

    The indicative rates are a fallback, not the contract: like the variable
    card, this one computes them on the PREVIOUS month's BELIX and bills the
    delivery month on its own. ``month_indexed`` carries that to
    ``_month_indexed_leg``, which resolves the three coefficient pairs against
    the running month mean when the entry holds an ENTSO-E key.
    """
    rates: dict[str, float] = {}
    coefficients: dict[str, float | None] = {}
    formulas: list[str] = []
    for band, label in _IMPACT_BANDS:
        rates[band] = _indicative(text, label, f"trihoraire {band}")
        row = re.search(_row(label, _BELIX_ROW_TAIL), text)
        pair = None if row is None else _coefficients(text, row)
        if row is None or pair is None:
            coefficients[f"{band}_factor"] = None
            coefficients[f"{band}_base"] = None
            continue
        coefficients[f"{band}_factor"], coefficients[f"{band}_base"] = pair
        formulas.append(
            f"{band}: ({row.group(1)} x BELIX {row.group(2)} {row.group(3)}) "
            f"c€/kWh + {row.group(4)}% VAT"
        )
    ceilings = _price_ceilings(text, _IMPACT_BANDS)
    return ImpactRates(
        pic=rates["pic"],
        medium=rates["medium"],
        eco=rates["eco"],
        yearly_fixed_fee=yearly_fee,
        formula="; ".join(formulas) or None,
        ceiling_pic=ceilings["pic"],
        ceiling_medium=ceilings["medium"],
        ceiling_eco=ceilings["eco"],
        # Note (7) is the variable card's: "indexe mensuellement ... moyenne
        # arithmetique des cotations journalieres Day Ahead EPEX SPOT Belgium
        # durant le mois de fourniture", and the printed rates are computed on
        # last month's BELIX. Flag it only when all three pairs parsed, so a
        # half-read card bills its printed bands rather than one band on a
        # formula and two on nothing.
        month_indexed=all(value is not None for value in coefficients.values()),
        pic_factor=coefficients["pic_factor"],
        pic_base=coefficients["pic_base"],
        medium_factor=coefficients["medium_factor"],
        medium_base=coefficients["medium_base"],
        eco_factor=coefficients["eco_factor"],
        eco_base=coefficients["eco_base"],
    )


def _extract_energy(text: str, contract_id: str) -> EnergyRates:
    yearly_fee_match = re.search(r"(?<!\d)(\d+,\d+)\s*€/an\s*TVAC", text)
    if yearly_fee_match is None:
        # The abonnement (53,00 EUR/an TVAC) is on every Cociter card; a
        # miss silently drops the standing charge, so fail loud like the
        # injection / tax / forfait parsers rather than default to 0.
        raise ExtractorError("Cociter: yearly fixed fee (abonnement) row not found")
    yearly_fee = to_float(yearly_fee_match.group(1))

    if contract_id == "cociter_variable_impact":
        return _impact_energy(text, yearly_fee)

    if contract_id == "cociter_variable":
        current = _indicative(text, "Compteur monohoraire", "variable monohoraire")
        # Accept any sign between BELIX and the base, mirroring the
        # dynamic path, so a card flipping to a Unicode minus or a
        # negative base still renders the diagnostic formula string.
        formula = re.search(
            rf"Compteur monohoraire\s*\(([\d,]+)\s*x\s*BELIX\s*"
            rf"([{SIGN_CHARS}])\s*([\d,]+)\)\s*\+\s*(\d+)\s*%\s*TVA",
            text,
        )
        # Surface the numeric BELIX coefficients so a signing cohort can be
        # re-priced against the current month's mean spot. Same conversion as
        # the dynamic path: BELIX is the monthly mean of Belpex in EUR/MWh, so
        # factor_pdf * BELIX gives c€/kWh -> factor * spot(EUR/kWh) needs
        # * VAT * 10, and the c€ base needs * VAT / 100. BELIX equals the plain
        # arithmetic monthly mean the coordinator already computes, so this is
        # exact.
        formula_factor: float | None = None
        formula_base: float | None = None
        coefficients = None if formula is None else _coefficients(text, formula)
        if coefficients is not None:
            formula_factor, formula_base = coefficients
        # The card prints FOUR formulas, one per meter, and only the mono row
        # was read. A bi-hourly or exclusive-night cohort was therefore
        # re-priced on the mono pair: at April's BELIX that is 6,7% low at
        # peak and 7,8% high off-peak, and the night circuit, which draws the
        # volume, is 7,8% high all day.
        bands = _belix_band_coefficients(text)
        ceilings = _price_ceilings(text, _VARIABLE_CEILING_ROWS)
        return VariableRates(
            current=current,
            peak=_optional_indicative(text, "Heures pleines"),
            offpeak=_optional_indicative(text, "Heures creuses"),
            exclusive_night=_optional_indicative(text, "Compteur exclusif nuit"),
            yearly_fixed_fee=yearly_fee,
            formula=(
                f"({formula.group(1)} x BELIX {formula.group(2)} "
                f"{formula.group(3)}) c€/kWh + {formula.group(4)}% VAT"
                if formula is not None and coefficients is not None
                else None
            ),
            # Note (7) indexes the contract on the delivery month's own BELIX
            # and settles it retroactively; the printed rate is computed from
            # the previous month's and labelled indicative on the card itself.
            month_indexed=formula_factor is not None,
            formula_factor=formula_factor,
            formula_base=formula_base,
            formula_factor_peak=bands.get("peak", (None, None))[0],
            formula_base_peak=bands.get("peak", (None, None))[1],
            formula_factor_offpeak=bands.get("offpeak", (None, None))[0],
            formula_base_offpeak=bands.get("offpeak", (None, None))[1],
            # A dedicated night circuit is its own contractual formula, not
            # the off-peak one. They coincide on this card generation, which
            # is exactly why it is parsed separately rather than aliased.
            formula_factor_exclusive_night=bands.get("exclusive_night", (None, None))[
                0
            ],
            formula_base_exclusive_night=bands.get("exclusive_night", (None, None))[1],
            ceiling_single=ceilings["single"],
            ceiling_peak=ceilings["peak"],
            ceiling_offpeak=ceilings["offpeak"],
            ceiling_exclusive_night=ceilings["exclusive_night"],
        )

    # cociter_dynamic
    # Cociter's formula always ends with "+ N% TVA" right after the parens;
    # capture N so the conversion follows whatever VAT the PDF actually applies.
    # Accept the full SIGN_CHARS set between factor and base so a future card
    # with a Unicode minus or a negative base doesn't dead-end the parser.
    # The index name and the "Compteur SMR3" prefix are both variable. The
    # July 2026 re-upload prints "(0,103 x 15 MIN BELPEX + 3) + 6% TVA" with
    # no prefix, where every other card says "Compteur SMR3 (0,103 x QUARTER
    # HOURL Y BELPEX + 3)". Same index, same coefficients, renamed: pinning
    # the old spelling lost that month from the archive walk entirely, and the
    # walk then billed July at the CURRENT card's overlays.
    formula = re.search(
        rf"(?:Compteur SMR3\s*)?\(([\d,]+)\s*x\s*"
        rf"(?:QUARTER\s*HOURL\s*Y|15\s*MIN)\s*BELPEX\s*"
        rf"([{SIGN_CHARS}])\s*([\d,]+)\)\s*\+\s*(\d+)\s*%\s*TVA",
        text,
    )
    if not formula:
        raise ExtractorError("could not parse Cociter dynamic formula")
    # The card prints no price for its formula, so the box above it is the
    # only statement of the unit it gives, and the notes the only one of its
    # BELPEX's. Either in any other unit, or gone, is refused as an
    # unreadable formula is.
    unit = _formula_unit(text, formula)
    if unit != _CENTS:
        raise ExtractorError(
            f"Cociter dynamic formula in {unit or 'no stated unit'}, expected {_CENTS}"
        )
    _require_belpex_unit(text, formula, "dynamic")
    factor_pdf = to_float(formula.group(1))
    base_pre_vat_cents = parse_sign(formula.group(2)) * to_float(formula.group(3))
    vat_multiplier = 1.0 + to_float(formula.group(4)) / 100.0
    # PDF formula yields c€/kWh from BELPEX in €/MWh; convert to EUR/kWh
    # against spot already in EUR/kWh: factor *= vat_mult * 10, base = base_c * vat_mult / 100.
    # Cociter Dynamique bills on the quarter-hourly BELPEX spot (the
    # card's "QUARTER HOURLY BELPEX" formula), so keep the native
    # 15-minute slots like Engie rather than the hourly mean.
    return DynamicRates(
        factor=factor_pdf * vat_multiplier * 10.0,
        base=base_pre_vat_cents * vat_multiplier / 100.0,
        yearly_fixed_fee=yearly_fee,
        quarter_hourly=True,
    )


def _extract_dsos(text: str) -> dict[str, DsoOverlay]:
    """Parse the per-DSO row of the Cociter tariff card.

    The variable card has 6 numbers per row:
        yearly | mono | dag | nacht | uitsl_nacht | tarif_prosumer
    The dynamic (SMR3) card has 8, with the prosumer column replaced by
    three Tarif Impact columns (PIC / MEDIUM / ECO) since SMR3 dispenses
    with the compensation regime.
    The trihoraire card has 5, and is the one layout that is not an
    extension of the others: it drops the mono/bi columns outright for
        yearly | pic | medium | eco | uitsl_nacht
    since an Impact customer is billed on the Impact network tariff and on
    nothing else. It is picked out by the card's own title, which is the
    clearer signal; the column counts below back that up, since a row is
    read on one line and has to be exactly as wide as the layout asks.

    The first 6 columns are positionally identical between the variable and
    dynamic cards, but column 6 means different things. We discriminate by
    looking for the literal table header "Tarif prosumer" in the document -
    this is robust against future column additions and avoids the previous
    end-of-line anchor that would silently lose the prosumer value if a
    7th column were ever added to the variable card.
    """
    transport = _extract_transport(text)
    if _TRIHORAIRE_CARD_RE.search(text):
        return _extract_impact_dsos(text, transport)
    has_prosumer_column = "Tarif prosumer" in text
    out: dict[str, DsoOverlay] = {}
    for label in _DSO_LABELS:
        # Variable card: 6 numbers (last column = prosumer).
        # Dynamic card: 8 numbers (last 3 columns = PIC | MEDIUM | ECO).
        # Ask for the dynamic width first: the variable count would also
        # match the dynamic row's opening six columns.
        row = numeric_row(text, label, 8) or numeric_row(text, label, 6)
        if not row:
            continue
        prosumer_rate = to_float(row[5]) if has_prosumer_column else None
        pic = medium = eco = None
        if not has_prosumer_column and len(row) == 8:
            pic = to_float(row[5]) / 100.0
            medium = to_float(row[6]) / 100.0
            eco = to_float(row[7]) / 100.0
        out[_DSO_KEY[label]] = DsoOverlay(
            distribution_single=to_float(row[1]) / 100.0,
            distribution_peak=to_float(row[2]) / 100.0,
            distribution_offpeak=to_float(row[3]) / 100.0,
            distribution_exclusive_night=to_float(row[4]) / 100.0,
            distribution_pic=pic,
            distribution_medium=medium,
            distribution_eco=eco,
            transport=transport,
            data_management_per_year=to_float(row[0]),
            prosumer_eur_per_kva_year=prosumer_rate,
        )
    return out


def _extract_impact_dsos(text: str, transport: float) -> dict[str, DsoOverlay]:
    """The trihoraire card's five-column distribution table.

    A row of exactly five figures is what tells this table apart from the six
    the variable card prints, so the width is asked for rather than assumed:
    a loose tail would read the first number of whatever follows as a sixth
    column.

    ``distribution_single`` has no source on this card and is filled with the
    PIC rate. Nothing reads it: the contract is registered ``tou_impact``, the
    config flow forces the Impact network mode on those in Wallonia (the only
    region Cociter sells in), and the compare page does the same, so the band
    triplet decides every hour. It is the highest of the three so that a path
    that somehow reached it would over-bill visibly rather than under-bill
    quietly.
    """
    out: dict[str, DsoOverlay] = {}
    for label in _DSO_LABELS:
        row = numeric_row(text, label, 5)
        if not row:
            continue
        pic = to_float(row[1]) / 100.0
        out[_DSO_KEY[label]] = DsoOverlay(
            distribution_single=pic,
            distribution_exclusive_night=to_float(row[4]) / 100.0,
            distribution_pic=pic,
            distribution_medium=to_float(row[2]) / 100.0,
            distribution_eco=to_float(row[3]) / 100.0,
            transport=transport,
            data_management_per_year=to_float(row[0]),
        )
    if not out:
        # An empty overlay is not a soft failure: it bills the whole network
        # leg at zero, which is a bigger error than the card being offline.
        raise ExtractorError("Cociter: trihoraire distribution table not found")
    return out


def _extract_transport(text: str) -> float:
    # The ELIA transport row (~2.7-3.2 c€/kWh, ~20% of the all-in) is on
    # every Cociter card and feeds straight into network cost; a regex
    # miss silently dropping it would under-bill every kWh. Fail loud,
    # matching the renewables / tax parsers.
    match = re.search(_row("Tarifs de transport TVAC", r"([\d,]+)"), text)
    if match is None:
        raise ExtractorError("Cociter: ELIA transport tariff row not found")
    return to_float(match.group(1)) / 100.0


def _extract_taxes(text: str) -> TaxOverlay:
    # The energy block labels the renewable contribution with quoted text:
    #   "énergies renouvelables" ... TVAC <X> c€/kWh
    # PDFs use straight "..." or curly “…” depending on the export; accept any
    # adjacent quote glyph and require the literal heading near the number to
    # avoid silently grabbing some other 'TVAC ... c€/kWh' value.
    renewables = re.search(
        r"(?:[\"'“”«»]\s*)?énergies renouvelables"
        r"[\"'“”«»]?.{0,200}?TVAC\s*([\d,]+)\s*c€/kWh",
        text,
        re.S,
    )

    # The "Taxes et redevances" block lists three values on one line:
    #   Cotisation énergie | Droit d'accises spécial | Redevance de raccordement
    # Anchor on the literal label trio so a future footnote/inserted
    # number above the values can't be mistaken for the row.
    taxes_block = re.search(
        r"Cotisation énergie(?:(?!Cotisation énergie).)*?"
        r"Droit d'accises spécial(?:(?!Droit d'accises spécial).)*?"
        r"Redevance de raccordement(?:(?!Redevance de raccordement).)*?"
        r"(?<![\d,])([\d,]+)\s+([\d,]+)\s+([\d,]+)",
        text,
        re.S,
    )
    if not taxes_block:
        raise ExtractorError("could not parse Cociter taxes block")
    if not renewables:
        # The Walloon green-energy contribution is ~3 c€/kWh and is
        # mandatory on every Cociter card; a regex miss is a layout
        # drift that would silently zero it.
        raise ExtractorError(
            "could not parse Cociter Walloon renewables (énergies renouvelables)"
        )

    energy_contrib = to_float(taxes_block.group(1)) / 100.0
    federal_excise = to_float(taxes_block.group(2)) / 100.0
    connection_fee = to_float(taxes_block.group(3)) / 100.0

    # Cociter only operates in Wallonia; Flanders renewables stay at 0.
    return TaxOverlay(
        federal_excise=federal_excise,
        energy_contribution=energy_contrib,
        wallonia_renewables=to_float(renewables.group(1)) / 100.0,
        region_connection_fee=connection_fee,
        vat_rate=0.0,
    )


def _dedup_rank(url: str) -> int:
    """WordPress's re-upload counter, or 0 for the original.

    Cociter's site keeps the original when a card is re-uploaded and adds
    "-1", "-2", ... to the newcomer, so the highest suffix is the current
    file. Every path that resolves a card has to rank on this, not on
    listing order: the index is not ordered by it.
    """
    m = re.search(r"-(\d+)\.pdf$", url)
    return int(m.group(1)) if m else 0


def _listed(html: str, pattern: re.Pattern[str]) -> list[tuple[str, str]]:
    """``(url, YYMM)`` for every card of ``pattern`` the index links on
    Cociter's own site (:func:`on_page_site`)."""
    return [
        (url, yymm)
        for href, yymm in pattern.findall(html)
        if (url := on_page_site(_INDEX_URL, href)) is not None
    ]


async def _find_latest(
    session: aiohttp.ClientSession, pattern: re.Pattern[str]
) -> tuple[str, str]:
    html = await fetch_text(session, _INDEX_URL, limit=LISTING_MAX_BYTES)
    matches = _listed(html, pattern)
    if not matches:
        raise no_card_listed(
            _INDEX_URL,
            f"no matching tariff card linked at {_INDEX_URL}",
            any(_listed(html, other) for other in (_VAR_RE, _DYN_RE, _VAI_RE)),
        )
    # Rank on (month, re-upload counter). Sorting on the month alone left
    # ties in listing order, so a month carrying both the original and a
    # correction resolved to whichever came last in the HTML. fetch_for_month
    # already ranked on the counter, so the live card and the archived one
    # for the SAME month could be different files, and when the index lists
    # the newest first, the live path served the superseded one.
    matches.sort(key=lambda m: (m[1], _dedup_rank(m[0])))
    url, yymm = matches[-1]
    label = _yymm_to_label(yymm)
    return url, label


def _yymm_to_label(yymm: str) -> str:
    """Convert ``2604`` -> ``2026-04``."""
    if len(yymm) == 4 and yymm.isdigit():
        return f"20{yymm[:2]}-{yymm[2:]}"
    return yymm


_COCITER_REGIONS = frozenset({REGION_WALLONIA})

EXTRACTOR = SupplierExtractor(
    sweep_cost_s=1.6,
    settles_on_next_card=True,
    id="cociter",
    label="Cociter",
    contracts=(
        Contract(
            id="cociter_variable",
            label="Cociter Tarif Variable",
            kind="variable",
            regions=_COCITER_REGIONS,
            # Variable energy, but the injection is a BELPEX formula with no
            # fixed indicative, credited per hour -> needs an ENTSO-E spot.
            spot_indexed_injection=True,
            # And the energy itself is indexed on the delivery month's BELIX
            # (note 7), so the key is offered on every solar regime.
            month_indexed_energy=True,
        ),
        Contract(
            id="cociter_variable_impact",
            label="Cociter Tarif Variable Trihoraire",
            kind="tou_impact",
            regions=_COCITER_REGIONS,
            # Same card family as the variable one, same injection block:
            # a BELPEX formula with no printed indicative, so the
            # feed-in credit needs an ENTSO-E spot the three-band energy
            # leg never fetches.
            spot_indexed_injection=True,
            month_indexed_energy=True,
        ),
        Contract(
            id="cociter_dynamic",
            label="Cociter Tarif Dynamique",
            kind="dynamic",
            regions=_COCITER_REGIONS,
        ),
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
)
