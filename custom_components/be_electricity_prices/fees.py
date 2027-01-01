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

"""Standing charges: the capacity tariff, the Brussels OSP fee, the prosumer
forfait and the annual fixed fees.

Split out of coordinator.py. The live sensor, the year-to-date walk, the
backfill and the compare quote all read these, which is why they must not be
duplicated per caller."""

from __future__ import annotations

from calendar import isleap
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry

from .annual_volume import entry_annual_kwh
from .const import (
    CONF_CONNECTION_KVA_TIER,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_DOUBLE_FLOW_METER,
    CONF_DSO,
    CONF_DSO_TARIFF_MODE,
    CONF_LEFT_FOR,
    CONF_METER,
    CONF_REGION,
    CONF_SOLAR_KVA,
    CONF_SOLAR_REGIME,
    CONF_SUPPLIER,
    CONNECTION_KVA_TIERS_ABOVE_13,
    DEFAULT_CONNECTION_KVA_TIER,
    DSO_MODE_IMPACT,
    METER_EXCLUSIVE_NIGHT,
    METER_MONO,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SOLAR_REGIME_COMPENSATION,
)
from .day_night import impact_in_force
from .fluvius import capacity_floor_kw
from .pricing import (
    MeterType,
    yearly_fixed_fee_for_meter,
)
from .providers import is_professional
from .providers.base import (
    DsoOverlay,
    MinimumFee,
    SupplierSnapshot,
)
from .signing_month import (
    _later_card,
    _parse_iso_date,
    contract_since,
    customer_since,
    lump_due_by,
    signing_month_of,
)
from .snapshot_resolve import analog_meter
from .welcome_credit import _months_after

# A household's contract signed from this day on may only be billed its
# standing charge by the day until it ends, whatever its card says: article
# 20bis of the law of 29 April 1999, as the law of 12 July 2026 replaced it.
_FEE_BY_THE_DAY_FROM = date(2027, 1, 1)


def bills_capacity(data: Mapping[str, Any]) -> bool:
    """Whether the connection this entry describes is billed a capacity charge
    of its own.

    Every Flemish meter is, except an exclusive-night one. Fluvius bills a
    household with an exclusive-night meter ONE monthly peak: "Jouw maandpiek
    is niet de som van deze twee getallen. Voor het berekenen van jouw
    maandpiek tellen we je gelijktijdige kwartierpiek (van je exclusief
    nachtmeter en je standaard meter) samen. De hoogste som van die twee
    kwartierpieken, dat is de maandpiek die wij je zullen aanrekenen." The
    night circuit is set up as a second entry beside the main one, so the main
    entry carries the household's charge and this one none: billing both
    charged the household twice, a full charge on the night entry with the
    peak sensor the capacity step offered it, and the 2,5 kW minimum without.
    An analog night meter is no exception: Fluvius leaves such a household its
    analog meters until 2028, and the regulator bills it ONE flat amount, "Heb
    je nog een klassieke meter? Dan betaal je het capaciteitstarief als een
    vast bedrag. Dat bedrag komt overeen met de minimumbijdrage", which the
    main entry, analog too, carries.

    Asked of the entry's own data, never of a comparison proxy's: the charge
    belongs to the connection, so a what-if meter does not move it. The quote
    paths take it through the billed peak instead, which ``_billed_peak_kw``
    sets to 0.0 wherever this is False.
    """
    if data.get(CONF_REGION) != REGION_FLANDERS:
        return False
    return data.get(CONF_METER) != METER_EXCLUSIVE_NIGHT


def billed_peak_for(data: Mapping[str, Any], peak_kw: float) -> float:
    """The kW a contract on the connection ``data`` describes is charged the
    capacity tariff on, ``peak_kw`` being the household's own, measured or
    stated.

    None where the contract bills no charge of its own (:func:`bills_capacity`),
    the minimum peak on an analog meter, which Fluvius cannot measure, and
    ``peak_kw`` on any other. Asked of each contract's own settings, which is
    what a contract kept at a recorded switch needs: one held on an analog
    meter was billed the flat charge, whatever the digital meter that replaced
    it has measured since.
    """
    if not bills_capacity(data):
        return 0.0
    if analog_meter(data):
        return capacity_floor_kw()
    return peak_kw


def billed_peak_on(data: Mapping[str, Any], peak_kw: float, day: date) -> float:
    """``peak_kw``, what :func:`billed_peak_for` bills the meter the entry has
    now on, as ``day`` was billed: the minimum of ``day``'s year on a day the
    meter was analog (``analog_meter``), which covers a day before a recorded
    replacement, when the digital one that measures ``peak_kw`` was not yet
    in place, and every day of a meter still analog, whose ``peak_kw`` is the
    running year's minimum. Unchanged on every other day and every other
    entry, and on a connection billed none."""
    if peak_kw and analog_meter(data, day):
        return capacity_floor_kw(day.year)
    return peak_kw


def days_in_year(year: int) -> int:
    """The days a yearly fee is spread over in ``year``, one share each."""
    return 366 if isleap(year) else 365


def _capacity_year_eur(overlay: DsoOverlay | None, peak_kw: float) -> float:
    """A year of the Flemish capacity charge, or 0.0 when it isn't billed:
    no overlay for this DSO, or a card that prints no capacity row.

    The raw rate, before the VREG ceiling. Every path that bills the charge
    goes through ``_capped_capacity_year_eur``, so the live tick, the
    year-to-date walk and the backfill agree. Region-agnostic: each caller
    keeps its own Flanders gate and passes a 0.0 peak on a connection
    :func:`bills_capacity` bills nothing.
    """
    if overlay is None or overlay.capacity_eur_per_kw_year is None:
        return 0.0
    return peak_kw * overlay.capacity_eur_per_kw_year


def _annual_consumption_kwh(entry: ConfigEntry) -> float:
    """The household's yearly volume, in kWh.

    The VREG network ceiling is a rule about a YEAR: it caps the capacity
    charge plus the per-kWh network term against the volume the year carries,
    so it cannot be measured against a window.

    Delegates rather than reading ``entry.data`` itself, which is what it used
    to do. The comment here already claimed one answer to "how much does this
    household use", and there were two: this one saw only the estimate typed
    on a professional card, while the compare page beside it measured the
    meter. Now both go through :func:`entry_annual_kwh`.
    """
    return entry_annual_kwh(entry)


def _capped_capacity_year_eur(
    overlay: DsoOverlay | None,
    entry: ConfigEntry,
    peak_kw: float,
    meter: MeterType | None = None,
    vat_rate: float = 0.0,
    year: int | None = None,
) -> float:
    """A year of the Flemish capacity charge after the VREG ceiling.

    The cap belongs on every path that BILLS the charge, not only on the ones
    that quote it. It used to sit on the compare page and the projection
    alone, so a card printing a maximumtarief had its ceiling honoured in the
    what-if and ignored by the sensor the what-if is meant to match, and a
    low-volume connection was over-billed by the whole gap between them.

    A yearly figure, the shape of both the rate and the rule. The caller
    bills each day ``1 / days_in_year`` of it, as the bill does (#203: Wase
    Wind charges November 30/365 of the year) and as Fluvius weights the
    billed peak by days.

    ``meter`` overrides the entry's own, for the comparison page quoting a
    meter the household need not have: the headroom is measured against the
    per-kWh network term, and that term follows the meter the rest of the
    quote is priced on.

    ``year`` is the billed day's, whose minimum peak floors the cap; the
    running year's by default.
    """
    annual = _capacity_year_eur(overlay, peak_kw)
    if not annual:
        return 0.0
    return _capped_capacity_annual(
        overlay,
        annual,
        _annual_consumption_kwh(entry),
        meter or entry.data.get(CONF_METER, METER_MONO),
        vat_rate,
        year,
    )


def _compute_capacity(
    snapshot: SupplierSnapshot,
    entry: ConfigEntry,
    peak_kw: float,
    meter: MeterType | None = None,
) -> float:
    """A year of the capacity charge on ``snapshot``, capped, in EUR. CONF_DSO
    is read defensively: a corrupt entry that lost the key would otherwise
    KeyError here and tear the tick down, as _compute_prosumer guards too."""
    dso = entry.data.get(CONF_DSO)
    if dso is None:
        return 0.0
    return _capped_capacity_year_eur(
        snapshot.dsos.get(dso), entry, peak_kw, meter, snapshot.taxes.vat_rate
    )


def _capacity_rate(snapshot: SupplierSnapshot, entry: ConfigEntry) -> float | None:
    """The EUR per kW a year ``_compute_capacity`` charges the billed peak at,
    before the ceiling. ``None`` where the snapshot has none for the entry's
    DSO, which bills nothing."""
    overlay = snapshot.dsos.get(entry.data.get(CONF_DSO, ""))
    return None if overlay is None else overlay.capacity_eur_per_kw_year


def _capped_capacity_annual(
    overlay: DsoOverlay | None,
    capacity_annual: float,
    annual_kwh: float,
    meter: MeterType,
    vat_rate: float = 0.0,
    year: int | None = None,
) -> float:
    """The Flemish capacity charge after the VREG ceiling, in EUR/year.

    Ecopower's card states the rule: "zou u met het capaciteitstarief en het
    nettarief per kWh meer nettarieven betalen dan met het maximumtarief? Dan
    betaalt u het maximumtarief. U betaalt dus nooit meer dan dat." So the
    capacity term plus the per-kWh network term may not exceed the ceiling
    times the volume, and the excess comes off the capacity term, which is the
    leg that produced it.

    The card states it as a SANDWICH, not a ceiling, and the second half
    matters as much as the first: "U betaalt dus nooit meer dan dat. U betaalt
    wel minstens de minimumbijdrage van 2,5 kW." So the capped figure may not
    fall below 2,5 kW of the capacity rate.

    That floor is not decoration, and it decides where the cap can bind at
    all. AT the floor it cannot: the minimum the sandwich guarantees is the
    same 2,5 kW of capacity the charge already is, so the ceiling has nothing
    to take off and the figure comes back unchanged at every volume. Above it
    the two diverge, and on Fluvius Zenne-Dijle at the 2026 rates the cap
    reduces the charge below roughly 600, 800, 1.225, 1.850 and 2.450 kWh a
    year at 3, 4, 6, 9 and 12 kW. Measured by driving this function, not from
    the inequality: the earlier note here put the region at the floor, where
    the floor itself rules it out.

    Without the floor the cap would reduce the charge below the regulated
    minimum and UNDER-bill, which is why it lands before the overlays that
    populate the ceiling rather than after them.

    Returns ``capacity_annual`` unchanged when the card prints no ceiling,
    when the volume is unknown, or when the total is already under it.

    ``vat_rate`` is the rate the engine still has to apply to a per-kWh rate,
    which is the card's on an entry billing VAT-inclusive and zero everywhere
    else. Both per-kWh terms here are as the card printed them, and the
    capacity charge they are measured against has already been grossed by
    ``apply_vat``, so the difference is put on that basis before the two are
    compared. On a residential card the factor is 1 and nothing moves.

    The minimum is ``year``'s (the running year's by default), the year the
    charge is billed for.
    """
    if overlay is None or overlay.network_ceiling_eur_per_kwh is None:
        return capacity_annual
    if annual_kwh <= 0.0:
        return capacity_annual
    per_kwh = overlay.distribution_single + overlay.transport
    if meter == "exclusive_night" and overlay.distribution_exclusive_night is not None:
        per_kwh = overlay.distribution_exclusive_night + overlay.transport
    headroom = (
        (overlay.network_ceiling_eur_per_kwh - per_kwh) * (1.0 + vat_rate) * annual_kwh
    )
    capped = min(capacity_annual, max(headroom, 0.0))
    # ``_billed_peak_kw`` already floors the PEAK at the regulated minimum, so
    # the charge arrives at or above it; the cap is the only thing that can
    # push it under, and the card forbids that.
    minimum = capacity_floor_kw(year) * (overlay.capacity_eur_per_kw_year or 0.0)
    return max(capped, min(capacity_annual, minimum))


def _brussels_osp_fee(overlay: DsoOverlay | None, entry: ConfigEntry) -> float:
    """Brussels Brugel OSP annual fee (EUR/year) for the configured tier.

    The fee is a flat Sibelga charge scaled by contractual connection power;
    the user picks the tier in the config flow (default 1.44-6.00 kVA).
    Returns 0 outside Brussels or when the card omits the OSP table."""
    if overlay is None or overlay.brussels_osp_by_tier is None:
        return 0.0
    tier = entry.data.get(CONF_CONNECTION_KVA_TIER, DEFAULT_CONNECTION_KVA_TIER)
    return overlay.brussels_osp_by_tier.get(tier, 0.0)


def _brussels_power_term(
    overlay: DsoOverlay | None, entry: ConfigEntry
) -> float | None:
    """Sibelga's power term for this entry's connection, in EUR/year.

    The card prints two columns, at or below 13 kVA and above it, and only the
    first was ever billed. A 3x400 V / 25 A residential connection is 17,3 kVA
    and belongs in the second, so a household with a heat pump or a charger was
    billed the smaller term.

    ``None`` when the card prints a single column or the entry is not above the
    line, and the caller keeps using ``data_management_per_year``.
    """
    if overlay is None or overlay.brussels_power_term_above_13kva is None:
        return None
    tier = entry.data.get(CONF_CONNECTION_KVA_TIER, DEFAULT_CONNECTION_KVA_TIER)
    if tier not in CONNECTION_KVA_TIERS_ABOVE_13:
        return None
    return overlay.brussels_power_term_above_13kva


def _walloon_fixed_term_applies(entry: ConfigEntry, day: date) -> bool:
    """Whether this entry pays the Walloon DSO's ``terme fixe``.

    The CWaPE tariff sheets print two configurations per DSO. The standard
    one carries a fixed term (row C, ``terme fixe``, in EUR/year); the
    incitative one, which the cards sell as the ``IMPACT`` tariff, carries a
    dash there and charges a capacity term instead. The suppliers say so on
    the cards: "le terme fixe n'est pas d'application pour le tarif IMPACT".

    Nothing offsets the difference, because CWaPE set that capacity term to
    0 EUR/kW for 2026 through 2029 on all five Walloon DSOs, so an entry on
    the incitative configuration simply has no fixed term to pay.

    Region-gated, because ``data_management_per_year`` is one field carrying
    three different charges: the Walloon terme fixe, the Flemish databeheer
    and the Brussels mesure plus fixed-term pair. Only the first one is tied
    to the tariff configuration.
    """
    if entry.data.get(CONF_REGION) != REGION_WALLONIA:
        return True
    # The incitative configuration exists from 2026 on (impact_in_force): a
    # day before it bills the standard one's fixed term.
    return entry.data.get(CONF_DSO_TARIFF_MODE) != DSO_MODE_IMPACT or (
        not impact_in_force(day)
    )


def _annual_static_fees(
    snapshot: SupplierSnapshot, meter: MeterType, entry: ConfigEntry, *, day: date
) -> float:
    """Fixed EUR/year fees that do not depend on consumption: the supplier
    yearly fixed fee (for ``meter``), twelve times the monthly energy-fund
    levy, the digital-meter data-management charge and the Brussels Brugel
    OSP fee.

    Shared by the live YTD sensor, the backfill accrual and the config-flow
    annual estimate so a new static-fee component is added in one place
    instead of drifting between the three paths. That is also why the
    Walloon IMPACT exemption belongs here: the per-kWh legs already read the
    tariff mode, and this was the one leg that did not, so the fixed term was
    billed on all four paths at once. ``day`` is the day billed, which decides
    whether that configuration was in force yet.
    """
    overlay = snapshot.dsos.get(entry.data.get(CONF_DSO, ""))
    fixed_term = (
        overlay.data_management_per_year
        if overlay is not None and _walloon_fixed_term_applies(entry, day)
        else 0.0
    )
    above_13 = _brussels_power_term(overlay, entry)
    if above_13 is not None:
        fixed_term = above_13
    return (
        float(yearly_fixed_fee_for_meter(snapshot.energy, meter) or 0.0)
        + 12.0 * float(snapshot.taxes.energy_fund_eur_per_month or 0.0)
        + fixed_term
        + _brussels_osp_fee(overlay, entry)
    )


def _anniversary(since: date, years: int) -> date:
    """The day a contract year begins ``years`` after ``since``: 1 March for one
    from 29 February, whose year is complete on the evening of the 28th."""
    day = _months_after(since, 12 * years)
    return day if day.day == since.day else day + timedelta(days=1)


# How far from the anniversary a renewal's first day, as the household types it,
# may fall: a contract signed again further from one is a new contract.
_RENEWAL_DAYS = 31


def _renews(settings: Mapping[str, Any], again: date) -> bool:
    """Whether a contract signed ``again`` renews the one in ``settings``: it
    starts on an anniversary of that one, give or take ``_RENEWAL_DAYS``. Yes
    where that one says no day to count from.

    A renewal kept as a later card says its month alone, and that card is often
    the one of the month before the supply it prices: it began by the end of the
    next."""
    from .compare_inputs import _QuoteEntry

    card = _later_card(cast(ConfigEntry, _QuoteEntry(data=settings)))
    began = card or _parse_iso_date(settings.get(CONF_CONTRACT_START_DATE))
    if began is None:
        return True
    late = _RENEWAL_DAYS + (2 * 31 if card else 0)
    years = again.year - began.year
    return any(
        -_RENEWAL_DAYS <= (again - _anniversary(began, n)).days <= late
        for n in (years - 1, years, years + 1)
    )


def _signed_again_since(entry: ConfigEntry, months: int) -> date | None:
    """The day the term of ``months`` counts from where a new contract owes its
    own: the day the household took its product, or last signed it anew.

    Elegant's Zeker & Vast is owed for twelve months "na de aanvang van de
    levering onder de Overeenkomst", and one signed before they were over owes
    its own, "ongeacht enige vaste vergoeding die verschuldigd is op grond van
    deze nieuwe overeenkomst". One signed on an anniversary is the renewal of
    the same: its general terms extend a contract at its end date. At any other
    time it is a new one."""
    from .contract_periods import recorded_contracts, renewed_contracts

    data = entry.data
    since = customer_since(entry, CONF_CONTRACT)
    for until, settings in renewed_contracts(data, recorded_contracts(data)):
        early = since is not None and until < _months_after(since, months)
        if early or not _renews(settings, until):
            since = until
    return since


def minimum_fee_share(
    entry: ConfigEntry, end: date, signing: SupplierSnapshot
) -> float:
    """The share of a year's standing charge that a contract left at the end of
    ``end`` owes beside the days it ran, by its ``signing`` card
    (``MinimumFee``). 0.0 for one still held, or held past that term.

    The term counts from the day the household took the product, or came to the
    supplier where the card counts from that. Leaving for another product of the
    supplier owes it where the card says so, and so does signing the same one
    again, where the term then begins anew (:func:`_signed_again_since`). A
    contract year counts from a renewal too: OCTA+'s begins "lors de l'entree en
    application de cette carte tarifaire".
    """
    data = entry.data
    own = data.get(CONF_SUPPLIER), data.get(CONF_CONTRACT)
    # Another contract's card, standing in for one no archive holds.
    if (signing.supplier, signing.contract) != own:
        return 0.0
    return owed_share(entry, end, signing.minimum_fee)


def owed_share(entry: ConfigEntry, end: date, owed: MinimumFee | None) -> float:
    """:func:`minimum_fee_share` of a contract whose card has it owe ``owed``."""
    data = entry.data
    supplier, left_for = data.get(CONF_SUPPLIER), data.get(CONF_LEFT_FOR)
    if (
        owed is None
        or lump_due_by(entry, end) == end
        or (left_for == supplier and not owed.on_change)
    ):
        return 0.0
    signed = signing_month_of(data)
    if owed.each_year:
        since = contract_since(entry)
    elif owed.new_customer:
        since = customer_since(entry)
    elif owed.on_change:
        since = _signed_again_since(entry, owed.months)
    else:
        since = customer_since(entry, CONF_CONTRACT)
    if signed is None or since is None or since > end:
        return 0.0
    if signed >= _FEE_BY_THE_DAY_FROM and not is_professional(
        supplier, data.get(CONF_CONTRACT)
    ):
        return 0.0
    if owed.each_year:
        years = end.year - since.year
        since = max(
            began
            for began in (_anniversary(since, n) for n in (years - 1, years))
            if began <= end
        )
    if _months_after(since, owed.months) <= end + timedelta(days=1):
        return 0.0
    ran = (since + timedelta(days=n) for n in range((end - since).days + 1))
    return max(owed.months / 12 - sum(1 / days_in_year(d.year) for d in ran), 0.0)


def _dso_prosumer_monthly_fee(overlay: DsoOverlay | None, kva: float) -> float:
    """The network half of the monthly prosumer fee: the DSO's per-kVA/year
    tariff for ``kva`` of inverter, the only half article 81 caps (see
    :func:`gross_network_rebate`). A missing rate contributes zero."""
    if overlay is None or overlay.prosumer_eur_per_kva_year is None:
        return 0.0
    return kva * overlay.prosumer_eur_per_kva_year / 12.0


def _prosumer_monthly_fee(
    overlay: DsoOverlay | None, snapshot: SupplierSnapshot, kva: float
) -> float:
    """Monthly prosumer (compensation-regime) fee for ``kva`` of inverter.

    Sums the DSO per-kVA/year tariff and the supplier-side compensation
    forfait (Cociter Variable), the latter already TVAC so it is summed
    raw, then divides to a monthly amount. Callers gate this to Walloon
    compensation installs; a missing rate contributes zero.
    """
    supplier_rate = snapshot.supplier_prosumer_eur_per_kva_year or 0.0
    return _dso_prosumer_monthly_fee(overlay, kva) + kva * supplier_rate / 12.0


def _compensation_kva(entry: ConfigEntry) -> float:
    """Inverter kVA this entry bills the prosumer fee on, else 0.0.

    The whole eligibility gate in one place: the compensation regime, Wallonia,
    and a kVA that parses above zero. It was written out three times: the
    live tick, the year-to-date walk and the backfill, the last one with the
    kVA half in its own helper and the region half 580 lines away from it.

    Compensation is Walloon-only: a Flanders PV owner is either on net metering
    (not modelled here) or on a digital meter paying the capaciteitstarief, and
    billing the prosumer fee there too would double-count grid recovery.
    """
    kva = _walloon_compensation_kva(entry.data)
    return kva if kva is not None and kva > 0.0 else 0.0


def bills_gross_network(data: Mapping[str, Any]) -> bool:
    """Whether CWaPE bills this entry's network on its gross draws.

    A Walloon compensation install whose meter counts draw and injection
    apart pays distribution and transport on the GROSS draws instead of the
    prosumer tariff, and article 81 of the 2025-2029 tariff methodology caps
    that at what the prosumer tariff plus those charges on the net draws
    would cost (CWaPE, Note explicative tarif prosumer, 23 June 2025,
    sections 4 and 4.3). The DSO applies the cap itself, by a rebate on the
    bill, so nothing is to be asked for. Needs a kVA above zero, like the fee
    it is capped by.
    """
    kva = _walloon_compensation_kva(data)
    return bool(kva) and bool(data.get(CONF_DOUBLE_FLOW_METER))


def gross_network_rebate(
    prosumer_eur: float, net_network_eur: float, gross_network_eur: float
) -> float:
    """What article 81 takes off a double-flow compensation bill.

    The bills below already carry the default: the prosumer tariff
    (``prosumer_eur``, its DSO half alone) plus distribution and transport on
    the net draws (``net_network_eur``, the share of the netted bill they
    make up). The network bills the gross draws instead
    (``gross_network_eur``) unless that costs more, so the bill is the lower
    of the two and this returns the difference to subtract, never negative.
    Energy and the levies stay on the net draws either way: compensation
    still nets them.

    No gross draws at all is a window the meter reported nothing for, not a
    household that drew nothing, so it is given no rebate: taking the whole
    tariff off a bill on that evidence is the missing-as-zero mistake.
    """
    if gross_network_eur <= 0.0:
        return 0.0
    return max(0.0, prosumer_eur + net_network_eur - gross_network_eur)


def compensation_lacks_kva(data: Mapping[str, Any]) -> bool:
    """A Walloon compensation install with no inverter capacity entered.

    The flat prosumer fee is worked out from the capacity, so 0 bills none of
    it, about 429 EUR a year at 5 kVA on ORES. A household with a double-flow
    or communicating meter is billed CWaPE's proportional option instead:
    distribution and transport on its gross draws, capped by article 81 at
    what the flat fee plus the network charges on its net draws would cost
    (:func:`gross_network_rebate`), and the capacity is needed for that cap
    as much as for the fee. The solar step refuses it, and the coordinator
    raises a Repairs card for an entry saved before it did.
    """
    kva = _walloon_compensation_kva(data)
    return kva is not None and not kva > 0.0


def _walloon_compensation_kva(data: Mapping[str, Any]) -> float | None:
    """The entered kVA of a Walloon compensation install, 0.0 when it does not
    parse, None for any other regime or region."""
    if data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_COMPENSATION:
        return None
    if data.get(CONF_REGION) != REGION_WALLONIA:
        return None
    try:
        return float(data.get(CONF_SOLAR_KVA, 0.0))
    except (TypeError, ValueError):
        return 0.0


def _compute_prosumer(snapshot: SupplierSnapshot, entry: ConfigEntry) -> float:
    """Monthly prosumer (compensation regime) cost in EUR.

    Only Walloon installations certified before 2024-01-01 are under the
    compensation regime, and only until 2030-12-31. Post-2024 installations
    are on the injection tariff (no per-kVA fee). Returns 0 when:
      - the user has no solar (kVA <= 0),
      - the regime is not 'compensation',
      - the configured DSO has no prosumer rate in the snapshot
        (Flemish digital meters, Cociter SMR3 dynamic).
    """
    kva = _compensation_kva(entry)
    if not kva:
        return 0.0
    overlay = snapshot.dsos.get(entry.data.get(CONF_DSO, ""))
    return _prosumer_monthly_fee(overlay, snapshot, kva)
