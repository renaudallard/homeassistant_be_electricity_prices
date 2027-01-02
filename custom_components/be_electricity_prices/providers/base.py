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

"""Per-supplier extractor protocol and shared dataclasses.

Each supplier exposes a module under ``providers/`` that:

  - declares the contracts it sells (id, label, kind),
  - fetches the *current* tariff card from the supplier's own publication,
  - parses out the energy formula plus the network / tax / capacity
    overlay for every relevant DSO sub-area.

The coordinator picks the configured contract + DSO and feeds the result
into ``pricing.compute_breakdown``.

No SUPPLIER EUR values live in Python source: every price, fee and coefficient
in :class:`SupplierSnapshot` comes from that supplier's own live card, and a
figure copied out of one into this package is refused however plausible it
looks. That rule is why Sibelga's power term is fetched from Brugel's
published sheet instead of being typed in.

REGULATED figures no card reliably carries are read from their publisher
instead: the federal excise from the law itself (``excise_law.py``) and the
VREG network ceiling from Fluvius's yearly tariff sheet (``fluvius.py``).
Each reaches a snapshot through a resolver in ``providers/_resolve.py``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date

import aiohttp

from ..const import CONNECTION_KVA_TIERS, WELCOME_CREDIT_PRO_RATA
from ._rates import Contract, EnergyRates, InjectionRates
from ._vat_basis import vat_basis


@dataclass(frozen=True, kw_only=True)
class DsoOverlay:
    """Network + capacity costs for one DSO sub-area, in EUR/kWh and EUR/kW/yr."""

    distribution_single: float
    distribution_peak: float | None = None
    distribution_offpeak: float | None = None
    # Distribution rate billed on a separate exclusive-night meter
    # circuit (electric water heater, night-storage heater). Belgian
    # DSOs publish this on every tariff card; populated by extractors
    # that parse the dedicated column. None falls back to
    # distribution_offpeak in pricing.network_eur_per_kwh.
    distribution_exclusive_night: float | None = None
    transport: float
    data_management_per_year: float = 0.0
    capacity_eur_per_kw_year: float | None = None
    # Brussels Brugel OSP (Obligations de Service Public) annual fee keyed by
    # connection-power tier, every band the card prints (le1_44 through gt56).
    # Only the Sibelga overlay carries it; the user's configured tier selects
    # the billed value. None outside Brussels or when the card omits the table.
    brussels_osp_by_tier: dict[str, float] | None = None
    # VREG ceiling on the periodic network cost, in EUR/kWh, printed as
    # "maximumtarief" on the Flemish cards. Ecopower states the rule on its
    # card: "zou u met het capaciteitstarief en het nettarief per kWh meer
    # nettarieven betalen dan met het maximumtarief? Dan betaalt u het
    # maximumtarief". So the capacity term plus the per-kWh network term may
    # not exceed this times the volume. None outside Flanders or on a card
    # that omits the column.
    network_ceiling_eur_per_kwh: float | None = None
    # Sibelga's power term for a connection ABOVE 13 kVA, in EUR/year. The
    # card prints two columns and ``data_management_per_year`` holds the one
    # at or below 13 kVA; a 3x400 V / 25 A house is 17,3 kVA and belongs in
    # this one. None outside Brussels or when the card prints a single column.
    brussels_power_term_above_13kva: float | None = None
    # Prosumer (compensation-regime) tariff in EUR per kVA of solar inverter
    # capacity per year, valid in Wallonia until 2030 per CWaPE. Wallonia DSOs
    # publish it on every card. Some Flanders supplier cards also carry a
    # prosumer column for compensation-regime installs, which the extractors
    # parse, so it is not always None in Flanders; it stays None only when a
    # card omits the column.
    prosumer_eur_per_kva_year: float | None = None
    # Tarif Impact (Wallonia-only, opt-in for SMR3 customers). Three
    # distribution rates indexed by CWaPE-defined hour-of-day bands:
    #   pic    : 17:00-22:00            (highest, every day)
    #   medium : 07:00-11:00 + 22:00-01:00
    #   eco    : 01:00-07:00 + 11:00-17:00 (lowest, every day)
    # Wallonia DSOs publish all three on every supplier tariff card;
    # Brussels (Sibelga) and Flanders (Fluvius) do not, so they stay
    # None there.
    distribution_pic: float | None = None
    distribution_medium: float | None = None
    distribution_eco: float | None = None


def walloon_dso_overlay(
    *,
    mono: float,
    peak: float,
    offpeak: float,
    excl_night: float,
    transport: float,
    terme_fixe: float,
    prosumer: float | None,
    pic: float | None = None,
    medium: float | None = None,
    eco: float | None = None,
) -> DsoOverlay:
    """Build a Walloon :class:`DsoOverlay` from a card's c/kWh row.

    CWaPE tariff cards print the distribution and transport rates in
    c€/kWh; every field here is scaled to EUR/kWh (``/ 100``).
    ``terme_fixe`` (databeheer, EUR/year) and ``prosumer`` (EUR/kVA/year)
    are annual amounts passed through unscaled.

    Every keyword is named rather than positional precisely so a card's own
    column order does not matter: DATS 24 prints the Impact bands
    PIC | MEDIUM | ECO and EnergyVision prints them ECO | MEDIUM | PIC, and
    both map onto the same call.

    The Impact ``pic`` / ``medium`` / ``eco`` triplet is left out of a card
    from before the Impact tariff, which every supplier's card was up to
    December 2025. Luminus, Eneco and Cociter build :class:`DsoOverlay`
    directly, Cociter because its trihoraire table prints no mono or
    bi-hourly rate at all. (An earlier version of this note also exempted providers that "index
    the row positionally (Engie, DATS24)" and ones whose cards "print values
    already in EUR/kWh (Eneco)". Neither held: Engie and DATS24 call this
    helper now, and Eneco divides by 100 like everyone else.)
    """
    return DsoOverlay(
        distribution_single=mono / 100.0,
        distribution_peak=peak / 100.0,
        distribution_offpeak=offpeak / 100.0,
        distribution_exclusive_night=excl_night / 100.0,
        distribution_pic=None if pic is None else pic / 100.0,
        distribution_medium=None if medium is None else medium / 100.0,
        distribution_eco=None if eco is None else eco / 100.0,
        transport=transport / 100.0,
        data_management_per_year=terme_fixe,
        prosumer_eur_per_kva_year=prosumer,
    )


def brussels_sibelga_overlay(
    *,
    mono: float,
    peak: float,
    offpeak: float,
    excl_night: float,
    transport: float,
    data_management_per_year: float,
    osp_by_tier: dict[str, float] | None,
    power_term_above_13kva: float | None = None,
) -> DsoOverlay:
    """Build the Brussels (Sibelga) :class:`DsoOverlay` from a card's row.

    The distribution and transport rates print in c€/kWh and scale to
    EUR/kWh (``/ 100``). ``data_management_per_year`` (databeheer / terme
    fixe) and ``osp_by_tier`` (the Brugel OSP table from
    :func:`_parse.parse_brussels_osp`) are supplier-specific: some cards
    print a single databeheer line, others sum a measurement and a
    fixed-term charge, so the caller computes them and passes them in.

    Every Brussels card prints the levy of all eight connection tiers, so a
    card one of them was not read off is refused: it would bill the homes on
    that tier no levy at all, without a word.
    """
    unread = [tier for tier in CONNECTION_KVA_TIERS if tier not in (osp_by_tier or ())]
    if unread:
        raise ExtractorError(f"Sibelga: no public service levy read for {unread}")
    return DsoOverlay(
        distribution_single=mono / 100.0,
        distribution_peak=peak / 100.0,
        distribution_offpeak=offpeak / 100.0,
        distribution_exclusive_night=excl_night / 100.0,
        transport=transport / 100.0,
        data_management_per_year=data_management_per_year,
        brussels_osp_by_tier=osp_by_tier,
        brussels_power_term_above_13kva=power_term_above_13kva,
    )


@dataclass(frozen=True, kw_only=True)
class TaxOverlay:
    """Federal + regional levies, all in EUR/kWh except the energy fund.

    Regional renewables differ across the three regions: Flanders
    (cogen + green-energy surcharge, ~1.5 c/kWh), Wallonia (green energy
    contribution, ~3.1 c/kWh) and Brussels (green energy, ~2.7 c/kWh).
    The pricing engine picks the right one per region; an extractor that
    only operates in one or two of them leaves the others at 0.
    """

    federal_excise: float
    energy_contribution: float
    # Degressive excise bands as ((upper_kwh, eur_per_kwh), ...) ascending,
    # for a card that prints the special excise as a tariff schedule by
    # annual consumption instead of one rate. Professional cards do, and so
    # did the residential cards of both Engie and Mega until the scheme
    # flattened in August 2026: four tranches, the same bounds and the same
    # rates on either supplier. A card printing one row is a rate rather than
    # a schedule and leaves this None. The
    # schedule is billed PER TRANCHE, so :func:`resolve_excise_band` blends
    # it over the entry's annual volume into ``federal_excise`` and the
    # pricing engine keeps reading one rate, knowing nothing about bands.
    federal_excise_bands: tuple[tuple[float, float], ...] | None = None
    flanders_renewables: float = 0.0
    wallonia_renewables: float = 0.0
    brussels_renewables: float = 0.0
    # True when the card's energy row carries the region's green energy cost,
    # so the renewables figure above is zero by the card's word rather than
    # unread: Luminus's cards from November 2026. A zero adds nothing and the
    # energy row bills the cost, except for a contract signed on a card that
    # billed it beside its energy row: that leg leaves it out, so the figure of
    # the newest card printing it is put back (``cohort_green.green_cost_beside``).
    renewables_in_energy: bool = False
    # True when the card's prices include the renewables figure above, which
    # the parser took back out of them: TotalEnergies' cards from October 2026.
    # A contract signed on it holds the price it printed, so this figure with
    # the rate (``cohort_green``), not each later card's.
    renewables_signed: bool = False
    region_connection_fee: float = 0.0
    # True when the card is Walloon but prints no connection-fee row, so the
    # fee above is a stand-in rather than a reading. Wallonia still levies it
    # and the supplier still passes it through, so a snapshot carrying this
    # under-bills by the regulated rate; the coordinator raises a repair issue
    # telling the user what their cost excludes. Every card that prints the
    # row leaves this False, as does any non-Walloon card, where 0.0 is the
    # honest value rather than a gap.
    region_connection_fee_unavailable: bool = False
    # True on a social tariff card built before the law was read for its
    # month, so ``federal_excise`` is a placeholder. The law decides the
    # protected customer's excise, and the project's archive builds its rows
    # where the law cannot be read, so the card carries the gap instead of
    # failing. ``resolve_federal_excise`` fills the rate and clears this once
    # the law is held, and the coordinator refuses to publish a price that
    # still carries it.
    protected_excise_unread: bool = False
    # True on a residential card that prints neither federal levy, or prints
    # the excise and heads the energy contribution without its figure, so
    # what it leaves out is a placeholder of 0. Both are set by law and owed
    # by every household whatever the card says, so the resolver bills what is
    # missing from the law and clears this: the rate of the text in force from
    # ``resolve_federal_excise``, the archived wording's schedule and
    # contribution before it (``_stand_in_levies``). The coordinator publishes
    # nothing while it is still set on a running card without its excise.
    federal_levies_unread: bool = False
    energy_fund_eur_per_month: float = 0.0
    # 0.0 means the snapshot's prices are already VAT-incl (the convention
    # for both Eneco and Cociter today). An extractor that starts shipping
    # ex-VAT numbers must set this to the parsed rate explicitly.
    vat_rate: float = 0.0
    # The rate the CARD was published at, preserved across ``apply_vat``.
    # ``vat_rate`` above is the rate the pricing engine should still apply, so
    # it is zeroed for an entry that deducts VAT, which loses the only
    # record of what basis the card used. Anything that has to put a
    # hand-entered figure onto the entry's basis needs that, and it must
    # travel WITH the snapshot: threading it through the eight functions that
    # reach the cohort path is how it came to be applied on the live tick
    # only. Extractors leave it 0.0; read it as
    # ``published_vat_rate or vat_rate`` so a raw (unresolved) card, and a
    # cache written before this field existed, both answer correctly.
    published_vat_rate: float = 0.0
    # The VAT rate the card states for its own customers, as a fraction: 0.06
    # on a residential card printing "6% TVA", 0.21 on a professional one.
    # None where the card states none. What the archive's consensus is built
    # from (vat_rates.py), and the basis a figure the card does not print is
    # put onto when the card states its own rate.
    card_vat_rate: float | None = None
    # The rate a parser grossed this card's energy formula by because the card
    # states none (Bolt, energie.be, OCTA+ in some months): the Belgian
    # residential rate as a fallback, which _resolve_snapshot rescales to the
    # delivery month's rate. On a card priced excluding VAT (Ecopower) it is
    # the rate ``vat_rate`` was set to for want of one stated. None where
    # nothing was put on a guess.
    assumed_vat_rate: float | None = None


@dataclass(frozen=True, kw_only=True)
class LoyaltyDiscount:
    """A share of the energy cost a card takes off for a customer it keeps, who
    pays by direct debit: Luminus's "24 mois apres la date de debut, une
    reduction annuelle recurrente de 10 % sur les couts energetiques de votre
    consommation annuelle"."""

    # Whole months after the contract's start, from which it applies until the
    # card's next one does.
    after_months: int
    # Of the price of the energy alone, "prix unitaire de l'energie, hors
    # redevance fixe", as a fraction and so on no VAT basis.
    pct_of_energy: float
    # "non-valable sur un compteur exclusif nuit", which the cards up to
    # September 2026 say.
    excludes_night_meter: bool = False


@dataclass(frozen=True, kw_only=True)
class MinimumFee:
    """The standing charge a card has a customer who leaves early pay, whatever
    the days supplied: OCTA+'s "sauf si le contrat prend fin endeans les 6
    premiers mois qui suivent son commencement, auquel cas la redevance est
    facturee pour une periode de 6 mois"."""

    # The months of it that are owed once supply began.
    months: int
    # From every anniversary again: Mega's "payee par annee de contrat
    # entamee".
    each_year: bool = False
    # Counted from the household's first contract with the supplier, "dat men
    # klant is" at energie.be, and not from the start of this one.
    new_customer: bool = False
    # Owed for another product of the supplier too: Elegant's "eveneens
    # verschuldigd indien de Klant een nieuwe overeenkomst aangaat bij Elegant".
    on_change: bool = False


@dataclass(frozen=True, kw_only=True)
class SupplierSnapshot:
    """Everything extracted from one supplier's tariff card.

    A snapshot is per (supplier, contract). The coordinator combines it
    with the user's selected DSO sub-area to produce the all-in price.
    """

    supplier: str
    contract: str
    energy: EnergyRates
    dsos: dict[str, DsoOverlay]
    taxes: TaxOverlay
    source_url: str
    publication_label: str = ""
    injection: InjectionRates | None = None
    # Supplier-side compensation-regime prosumer forfait in EUR per kVA of
    # inverter capacity per year, billed ON TOP OF the DSO prosumer tariff
    # (DsoOverlay.prosumer_eur_per_kva_year). Cociter Variable publishes one
    # ("Forfait panneaux photovoltaiques ... en regime de compensation");
    # most cards don't, so it stays None. Carried on the basis its card
    # prints it: TVAC on a residential card, excl-VAT on a professional one,
    # where apply_vat bakes it like every other annual fee.
    supplier_prosumer_eur_per_kva_year: float | None = None
    # Last calendar day the published rates apply to (typically the last
    # day of the supplier's pricing month). ``None`` when the extractor
    # couldn't parse a validity period from the card. Consumers that
    # need to know whether tomorrow's rates are *actually* the right
    # ones (the tomorrow_prices_available binary sensor, in particular)
    # check ``date.today() < valid_until``; ``None`` means we don't
    # know, so callers should fall back to "treat as available".
    valid_until: date | None = None
    # True when the extractor knows this ARCHIVED month's figures can still
    # change. Eneco settles a month on the index it publishes on the next
    # card, so a month whose next card is not out yet bills the printed
    # estimate for now; the monthly snapshot cache re-fetches such a row after
    # its TTL instead of keeping it as a closed month's historical fact. Never
    # set on a live card.
    provisional: bool = False
    # One-off welcome credit the card prints, in EUR, or None where it prints
    # none. Granted only during the customer's FIRST subscription year and
    # accrued pro rata per day, so it needs a contract start date to mean
    # anything and expires on its own a year later. It is capped at what the
    # same period charged for energy, the standing charge and the green
    # electricity / CHP contribution, and never comes off network tariffs,
    # taxes or levies. Carried on the basis its card prints it, TVAC on a
    # residential card, the way the prosumer forfait above is.
    #
    # It belongs to the product VERSION signed rather than to the current
    # card: EnergyVision moved this figure four times between March and
    # September 2026 (300, 200, 250, 200), so a cohort with an archive reads it
    # from its signing month.
    welcome_credit_eur: float | None = None
    # WHEN that credit lands, which is the rule its own card states:
    #
    #   "pro_rata"    accrued by the day across the first subscription year
    #                 as EnergyVision's footnote says from July 2026.
    #   "anniversary" a lump granted on the invoice once a full year has been
    #                 consumed without interruption. Frank Energie's
    #                 Dynamisch Korting: "De korting wordt toegekend via de
    #                 factuur na een jaar ononderbroken verbruik", and
    #                 EnergyVision's footnote on its cards up to June 2026.
    #
    # Either carries a cap only where the card states it, which
    # ``welcome_credit_lump_capped`` says.
    welcome_credit_kind: str = WELCOME_CREDIT_PRO_RATA
    # True when the card holds the credit to what the first year charged for
    # the components it may come off: energy, the standing charge and the green
    # contribution. EnergyVision's April to September 2026 cards state it: "Indien de som van deze componenten lager is dan de
    # vermelde welkomstkorting, wordt de korting beperkt tot maximaal het
    # bedrag van deze som". Its cards before April pay the same lump without
    # that sentence, and Frank's and Mega's state none. A lump's is resolved
    # into ``welcome_credit_cap_eur`` on that year's own charges by a walk that
    # can price it (``welcome_credit.lump_held_to_first_year``); a credit paid
    # by the day is held to the days it covers.
    welcome_credit_lump_capped: bool = False
    # True when a contract left within the credit's year is granted the rest of
    # it on its closing bill. Mega's Cosy Fixed since November 2026: "accordee
    # integralement et une seule fois par contrat ... le solde eventuel etant
    # accorde lors de la premiere facture de regularisation periodique ou, si
    # celle-ci intervient plus tot, lors de la facture de cloture". A contract
    # that runs on is granted it all within the year either way, and the day of
    # its first settlement bill is not known, so there it accrues by the day.
    welcome_credit_rest_on_leaving: bool = False
    # What the supplier takes off the YEARLY STANDING CHARGE when the customer
    # pays by direct debit, in EUR/year, or None where the card offers no such
    # reduction, which is every card but Brusol's Groene stroom's of January
    # to September 2026. Read off the card like every other euro: "De vaste
    # vergoeding bedraagt 250 EUR. Indien je kiest voor domiciliering dan
    # krijg je een extra korting van 20 EUR, zodat je totale vaste vergoeding
    # 230 EUR bedraagt."
    #
    # Held as the REDUCTION rather than the reduced fee, so it cannot silently
    # disagree with ``yearly_fixed_fee`` beside it, and so the extractor can
    # check its own reading against the total the card also prints.
    #
    # Whether this household pays that way is not on the card: it is a
    # per-entry answer the config flow collects, and ``resolve_direct_debit``
    # applies it, clearing this field as it goes so no later reader can apply
    # it twice.
    direct_debit_discount_eur: float | None = None
    # The green electricity option the card prices per kWh on top of the
    # energy price, in EUR/kWh on the card's own basis, or None where it
    # offers none: Engie Dynamic's and pro Direct Online's "Option énergie
    # verte" and Dots' "Optie Dynamic Green". Whether this household took it
    # is a per-entry answer (``CONF_GREEN_OPTION``); ``resolve_green_option``
    # adds it where it did and clears this field either way.
    green_option_eur_per_kwh: float | None = None
    # A welcome credit that is a reduction on the ENERGY PRICE rather than a
    # lump: Mega's ristourne is "une reduction de 4.929 c EUR/kWh (TVA de 6%
    # incluse) sur le prix de l'energie ... pour votre premiere annee de
    # consommation nette d'electricite", beside a flat cut off the standing
    # charge. So the amount depends on how much the household uses, and
    # ``welcome_credit_eur`` alone cannot express it.
    #
    # In EUR/kWh, on NET consumption: the card says "consommation nette", and
    # a household that exports is credited on what it drew less what it put
    # back.
    welcome_credit_eur_per_kwh: float | None = None
    # What the whole credit may not exceed: "Le montant total de la ristourne
    # est plafonne a 848 EUR (TVA de 6% incluse)". None where the card states
    # no ceiling, which is every other card granting one.
    welcome_credit_cap_eur: float | None = None
    # The part of the credit a household only gets by paying by direct debit:
    # "soit une reduction de base de 37.1 EUR + 5.3 EUR supplementaires en cas
    # de paiement par domiciliation bancaire". Held as the SUPPLEMENT beside
    # the base, for the reason ``direct_debit_discount_eur`` above is, and
    # applied and cleared by the same ``resolve_direct_debit``.
    welcome_credit_direct_debit_eur: float | None = None
    # True when the card grants the WHOLE credit only to a direct-debit
    # payer, rather than a larger one: "Si vous souscrivez a un nouveau
    # contrat Smart Fixed ET OPTEZ POUR LA DOMICILIATION, vous beneficiez
    # d'une ristourne composee d'une reduction de 9.434 c EUR/kWh ... et
    # d'une reduction de 153.7 EUR". There is no reduced version to fall back
    # to: a household paying another way gets nothing, so the base, the
    # per-kWh leg and the cap all go, not just a supplement.
    #
    # A fact about the card, so it is parsed rather than listed: Mega's
    # pro Cosy Flex printed the supplement wording in some months and this
    # one in others, and a static list would bill one of the two wrongly
    # every time the card changed. ``resolve_direct_debit`` settles it and
    # clears the flag, like every other per-entry answer here.
    welcome_credit_requires_direct_debit: bool = False
    # A credit stated as a PERCENTAGE of the supplier's energy cost rather
    # than in euro or per kWh, as a fraction: Luminus's September 2026
    # campaign is "- 33,00 % De remise sur votre consommation annuel en heures
    # pleines et creuses pendant 12 mois" on Comfy and 29% on ComfyFlex.
    #
    # Kept as a ratio and resolved against the household's OWN realised energy
    # rate where the credit is computed, not baked into a per-kWh figure here.
    # A baked figure would be right only for a fixed card: ComfyFlex is
    # variable and the rate moves every month, and a cohort re-prices it
    # again. The ratio is also why this is not VAT-scaled; it is dimensionless
    # and lands on a rate that already carries the entry's basis.
    welcome_credit_pct_of_energy: float | None = None
    # A credit stated as a VOLUME of free energy, credited at that same rate:
    # "3 mois d'electricite gratuite, Cashback de 750 kWh apres 12 mois" on
    # MaxxFix and MaxxFlex. In kWh, so not VAT-scaled either.
    welcome_credit_kwh: float | None = None
    # The rate that volume is valued at, in EUR/kWh, when the card names one
    # other than its printed single rate. Luminus's October 2026 MaxxFlex and
    # ComfyFlex+ cards say "le prix unitaire en EUR/kWh TVAC de l'estimation
    # annuelle de l'energie fournie applicable aux compteurs mono-horaires",
    # the card's own yearly estimate, which sat 1,83 to 5,85 c/kWh above the
    # printed rate on those cards. None means the printed single rate.
    welcome_credit_kwh_rate: float | None = None
    # True when the card excludes an exclusive-night-only connection from the
    # credit: "non-valable sur un compteur exclusif nuit", which Luminus's
    # own conditions repeat ("ne s'applique pas si vous consommez uniquement
    # via un compteur exclusif nuit"). Which meter this entry has is a
    # per-entry answer, so ``resolve_welcome_credit_meter`` settles it and
    # clears the flag, like every other one here.
    welcome_credit_excludes_night_meter: bool = False
    # How many uninterrupted months an ANNIVERSARY credit is granted after:
    # "La ristourne vous est uniquement accordee apres DOUZE mois
    # ininterrompus de consommation ... et octroyee sur la premiere facture de
    # regularisation apres cette periode". Twelve unless the card says
    # otherwise, as Mega's Zen Fixed and Smart Flex did for months: fourteen.
    #
    # Only WHEN it is paid. The amount stays measured over the first year,
    # which is a different sentence on the same card, so this moves the lump
    # into a later window without changing it. Inert on a pro-rata card,
    # which accrues by the day and never waits.
    welcome_credit_after_months: int = 12
    # A first-year bonus on the FEED-IN rather than on consumption: "Si vous
    # injectez de l'energie, en regime de commercialisation contrainte, vous
    # pouvez egalement beneficier d'un bonus de 1,06 c EUR/kWh (TVA de 6%
    # incluse) ... pour votre injection sur le reseau de distribution pour
    # votre premiere annee de souscription", on most Mega cards. In EUR/kWh of
    # the first year's export, on the card's basis.
    #
    # Only a household whose feed-in is SOLD earns it, which is the injection
    # regime: under compensation the meter nets the export and no feed-in
    # price exists to add a bonus to. Paid with the ristourne and on the same
    # wait ("apres douze mois ininterrompus d'injection"), and outside its
    # ceiling, which the card states for the ristourne alone.
    welcome_credit_injection_eur_per_kwh: float | None = None
    # How many contract years a pro-rata bonus above is credited over: one,
    # unless the card grants it for the whole contract. Mega's residential
    # Online Fixed cards say so from October 2026 and its Zen Fixed cards from
    # November, "Le bonus est accorde, pendant toute la duree contractuelle,
    # des la premiere facture d'acompte", where Zen Fixed's October card said
    # "durant la premiere annee du contrat",
    # and the term is the one the card opens on, "a duree determinee de 3
    # ans". None for "a duree indeterminee", a contract with no end, which is
    # how most Walloon cards open. Inert on the anniversary kind, which pays
    # the bonus with its lump.
    welcome_credit_injection_years: int | None = 1
    # The month a contract has to be SIGNED in to earn the credit, where the
    # card names one: Bolt's Plenty offer is for "un nouveau contrat Plenty
    # Fixe ... au cours du mois d'octobre 2026" and no other. None where the
    # card ties it to no month.
    #
    # A card standing in for a signing month nothing can retrieve (a variable
    # folder with no month archive, a signing before the repository's first
    # month) would otherwise hand its own month's campaign to that contract;
    # ``signing_month_snapshot`` withholds such a credit from any contract
    # whose card month is not this one.
    welcome_credit_signing_month: date | None = None
    # True when the card grants the credit to new customers alone: Luminus's
    # "En tant que nouveau client, vous beneficiez d'une remise de 675 kWh",
    # which its own site sets apart from "si vous etes deja client et que vous
    # passez a un autre tarif". Other suppliers name the customers they have
    # too, or ask only for a new contract. ``snapshot_resolve`` settles it for
    # the entry and clears the flag, like the meter's above.
    welcome_credit_new_customers: bool = False
    # What the card takes off the energy cost of a customer it keeps, by the
    # months since the contract started: Luminus's Comfy, Comfy+, ComfyFlex and
    # ComfyFlex+. Empty on every other card. Who it is owed to is a fact about
    # the entry, which ``entry_answers.resolve_loyalty`` settles.
    loyalty_discounts: tuple[LoyaltyDiscount, ...] = ()
    # What a customer who leaves early owes of the standing charge
    # (``fees.minimum_fee_share``), None where the card bills it by the day.
    minimum_fee: MinimumFee | None = None
    # The year of the network tariffs the card prints, where its reader knows
    # it is an earlier one than the card's own: Belvus's cards of January to
    # April 2026 print Fluvius's 2025 table. Named too where the
    # table is one the regulator replaced, as on Eneco's Walloon cards of
    # January 2027. A month of a later year is billed
    # its network off the regulator's sheet of its own year
    # (``snapshot_resolve.past_last_card``), on a contract flagged
    # ``Contract.earlier_network_cards``. None for the card's own year.
    network_year: int | None = None


SnapshotFetcher = Callable[
    [aiohttp.ClientSession, str, str], Awaitable[SupplierSnapshot]
]

# Cheap-probe contract: same return value across calls means the snapshot
# is still valid; a different value means refetch. ``None`` signals the
# supplier has no probe path the coordinator can rely on (Engie/Luminus
# API endpoints) and the time-based TTL takes over.
SnapshotProbe = Callable[[aiohttp.ClientSession, str, str], Awaitable[str | None]]

# Historical-fetch contract: fetch the published card for a specific
# (year, month). Used by the time-correct yearly-cost flow to bill each
# past month at its own rate. Returns ``None`` when the supplier keeps no
# card it can address for that month (a card named by version rather than
# by month like Bolt's variable folder, or a month before the supplier's
# archive horizon); a supplier that keeps no archive at all, Ecofix or Dots
# Energy, registers none. The month cache asks the repository's own card
# archive before the supplier's, and proxies the current card where neither
# holds the month.
ArchivedSnapshotFetcher = Callable[
    [aiohttp.ClientSession, str, str, "date"], Awaitable["SupplierSnapshot | None"]
]

# In-place settlement: a month's card as held, re-priced on the index the
# next card names, everything else on it kept. Provisional while that card
# is not out.
MonthSettler = Callable[
    [aiohttp.ClientSession, str, str, "date", "SupplierSnapshot"],
    Awaitable["SupplierSnapshot"],
]

# Published quarter indices: every month a supplier lists apart from its
# cards, with the index of its quarter and its own month's, in EUR/kWh.
# Raises ExtractorError when the list cannot be read.
QuarterIndexFetcher = Callable[
    [aiohttp.ClientSession], Awaitable[dict[date, tuple[float, float]]]
]

# Stand-in reference: given a contract, a closed month no archive holds a card
# of and today, the contract and month whose card prints the indices that
# month settled at, or None while no such card can be out yet.
StandInReference = Callable[[str, date, date], tuple[str, date] | None]


def with_vat_basis(
    snapshot: SupplierSnapshot,
    printed: float | None,
    *,
    professional: bool = False,
    grossed: bool | None = None,
) -> SupplierSnapshot:
    """``snapshot`` with its card's VAT basis recorded (:func:`vat_basis`):
    the rate the card states as ``printed``, or None where it states none."""
    card, assumed = vat_basis(
        printed, snapshot.energy, professional=professional, grossed=grossed
    )
    return replace(
        snapshot,
        taxes=replace(snapshot.taxes, card_vat_rate=card, assumed_vat_rate=assumed),
    )


@dataclass(frozen=True, kw_only=True)
class SupplierExtractor:
    """Registry entry for one supplier."""

    id: str
    label: str
    contracts: tuple[Contract, ...]
    fetch: SnapshotFetcher
    # Optional cheap probe (HEAD or listing GET) that returns a freshness
    # key. The coordinator calls it hourly and only re-runs ``fetch`` when
    # the key changes. ``None`` means no probe is available.
    probe: SnapshotProbe | None = None
    # Optional historical fetch: returns the published snapshot for a
    # given (year, month) so past consumption can be billed at the
    # correct historical rate. ``None`` (or a callable returning ``None``)
    # means "no archive for this month" - the coordinator then asks the
    # repository's card archive and falls back to the current snapshot as
    # a proxy.
    fetch_for_month: ArchivedSnapshotFetcher | None = None
    # The (contract, region, month) ``fetch_for_month`` can answer for, where
    # the supplier's archive does not cover every one: TotalEnergies keeps the
    # cards of each product from its own first month. None covers them all.
    # The month cache, the signing cohort, the comparison and the card
    # archive's walk ask the archive for nothing it does not cover.
    archive_covers: Callable[[str, str, date], bool] | None = None
    # The card in force on one day, for a supplier that issued more than one
    # card within a month: the signing card of a household that names the day
    # it signed (``signing_card.py``). None for a month with one card, which
    # the month's own card then answers for good, so any failure raises. None
    # here for a supplier read by the month alone, which Elegant is by choice
    # though it issued three cards in March 2026 (docs/providers/elegant.md).
    fetch_on_day: ArchivedSnapshotFetcher | None = None
    # Whether ``fetch_for_month`` settles a month-indexed month on the card
    # that follows it, and flags it provisional until that card is out
    # (Aspiravi, Belvus, Cociter, Eneco, EBEM, Elegant, Trevion, Mega and
    # Engie), or on the month's own card where the live capture is not settled
    # (Ecopower).
    # Luminus, TotalEnergies, Bolt, Elegant and the social tariff set it too,
    # beside ``settle_month``, which settles the month in place instead. Only for such
    # a supplier is a closed month the card archive caught while it ran worth
    # asking it about again: every other one answers with the same card.
    settles_on_next_card: bool = False
    # Set where a month is settled IN PLACE instead (Luminus, TotalEnergies,
    # Bolt, Elegant, the social tariff's feed-in): the card held for it, live
    # capture or archive answer, keeps every field and only its month-indexed
    # rates move to the index the next card names, at TotalEnergies to the one
    # the next card's rates solve to, and at Elegant to the one it publishes.
    # Luminus's archive serves a month without its campaign and kept serving
    # a first edition after the live card was corrected, so its answer must
    # never replace a captured card. Bolt's variable folder has no archive
    # and its months settle a quarter at a time.
    settle_month: MonthSettler | None = None
    # Set where a month no archive holds, billed on the current card standing
    # in for it, can still be credited its own period's feed-in figures off
    # another card of the supplier (Bolt: the fixed card of the quarter after
    # prints the variable cards' SPP table). See ``snapshot_feed_in``.
    stand_in_reference: StandInReference | None = None
    # Set where a quarter-indexed card's index is published apart from the
    # cards (Eneco: the Flex cards up to March 2023, billed on the quarter's
    # Belpex-RLP, which only its indexation document lists). A contract signed
    # on one is billed each month on it (``quarter_indices.py``).
    quarter_indices: QuarterIndexFetcher | None = None
    # Set where a quarter-indexed card is billed each month on that month's
    # own index per meter register (Bolt's variable cards, "calcule sur la
    # base du prix du marche de l'electricite de ce mois-ci"), which an entry
    # with a day-ahead source computes (``month_registers.py``).
    month_registers: bool = False
    # Set where every customer on a product is billed the card of the month,
    # whenever they signed: the social tariff, one card for every protected
    # customer, and Wase Wind, whose cards apply to what is drawn and fed in
    # over the year they name. No signing card then holds a price
    # (``providers.holds_signing_card``).
    one_card_for_all: bool = False
    # Set where a card that prints no feed-in price can be one that pays none,
    # and not one whose price is stated elsewhere: the social tariff, no law
    # setting its feed-in, and DATS 24, which paid one in Flanders only. Its
    # household is told of no credit missing (``providers.feed_in_unstated``).
    may_pay_no_feed_in: bool = False
    # Set when the supplier has announced it is leaving the residential
    # market: the date its contracts stop being supplied, and the registry
    # id of the supplier taking them over. Two effects, both deliberate:
    # the config flow stops OFFERING the supplier to new users, and every
    # existing entry raises a Repairs card telling the user where their
    # contract is going. Existing entries keep pricing normally until the
    # supplier stops publishing - a withdrawal announcement is not a reason
    # to stop billing someone correctly for the months they are still
    # supplied. Once the date has passed, the coordinator stops asking the
    # supplier for a card and raises the supply-ended variant of the Repairs
    # card (coordinator_issues._supply_ended), and the card archive drops the
    # supplier from its walk (scripts/archive_cards.py).
    deprecated_until: date | None = None
    deprecated_successor: str | None = None
    # Roughly what one card of this supplier costs to fetch and parse, in
    # seconds, on the slowest hardware this runs on. The ranking sweep orders
    # by it so a wall-clock budget spends itself on many cheap rows before a
    # few expensive ones. On the 51-contract Flanders static cell these values
    # fill 15 rows in the first ten seconds and 35 in the first sixty, against
    # 458 s to finish; ordered by supplier name the first ten seconds would
    # buy one Bolt card.
    #
    # The worst fixture card of each supplier plus 10%, not the mean: a budget
    # exists to be honoured, and a mean under-reserves for exactly the card
    # that blows it. Deliberately coarse - it schedules work, it does not
    # price anything - so it needs re-measuring only when a supplier changes
    # how it publishes, which scripts/live_check.py watches for.
    #
    # The default is a middling value rather than zero, so a provider added
    # without one is scheduled somewhere sane instead of first.
    sweep_cost_s: float = 5.0

    def month_fetcher(
        self, contract: str, region: str, month: date
    ) -> ArchivedSnapshotFetcher | None:
        """``fetch_for_month`` where the supplier's archive covers the
        contract in the region for ``month`` (``archive_covers``), else None."""
        if self.archive_covers is not None and not self.archive_covers(
            contract, region, month
        ):
            return None
        return self.fetch_for_month

    def regions(self) -> frozenset[str]:
        """Union of regions across this supplier's contracts."""
        out: set[str] = set()
        for c in self.contracts:
            out |= c.regions
        return frozenset(out)


class ExtractorError(Exception):
    """Raised when a supplier's source cannot be fetched or parsed."""


def no_card_listed(url: str, message: str, others: object) -> ExtractorError:
    """The error for a product ``url``, its supplier's listing, links no card
    of: a card missing while the listing links ``others`` of the supplier's,
    said as the 404 it amounts to (``_pdf.is_missing_card_error``), and a
    listing this version no longer reads where it links none."""
    return ExtractorError(f"HTTP 404 fetching {url}: {message}" if others else message)


class OtherRegionCardError(ExtractorError):
    """The card the listing leaves a region with is for another one alone.

    Raised once the card is read, since only the card says it, with what
    :func:`no_card_listed` says of a product with no card: this region has
    none. The card is not an unreadable one of the region's, which the card
    archive would name under it (``scripts/archive_cards.py``).
    """


class CardNotReadableError(ExtractorError):
    """The card downloaded fine but carries no text layer to read.

    A supplier that publishes its tariff card as page images cannot be
    parsed by any amount of regex work, so the user needs different advice
    from "the layout changed, please report it": there is nothing in the
    document to report. Ecofix started doing this in August 2026.

    Deliberately DERIVED per fetch rather than declared per supplier. The
    first version of this was a ``cards_unreadable`` flag in the registry,
    which encoded one month's observation as a permanent property: had the
    supplier gone back to publishing text, the flag would have kept claiming
    otherwise until someone shipped a release to clear it. Raising on what
    the current download actually contains self-heals the moment readable
    cards return, and covers any supplier that starts doing this.

    ``min_chars`` is the floor the reader held the text to, which the card
    archive holds an OCR reading of the same card to.
    """

    def __init__(self, message: str, *, min_chars: int | None = None) -> None:
        super().__init__(message)
        self.min_chars = min_chars


class ShortNetworkTableError(ExtractorError):
    """A live card whose network table lacks one of its region's areas
    (``require_every_area``), carrying the card as read.

    ``fetch`` refuses it, since an entry on the missing area would be priced
    with no network figures. The card is still what the supplier published
    for its month, and the card archive keeps it (``scripts/archive_cards.py``).
    """

    def __init__(self, message: str, card: SupplierSnapshot) -> None:
        super().__init__(message)
        self.card = card
