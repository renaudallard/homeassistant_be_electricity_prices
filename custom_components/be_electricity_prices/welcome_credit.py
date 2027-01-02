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

"""The one-off credit a new contract is granted: what it is worth, over which
days it falls due and what it may come off. And the loyalty discount a card
gives a customer it keeps, which starts where that credit ends.

A true leaf beside fees.py, for the same reason: the live tick, the
year-to-date walk, the backfill and the compare quote all read these, which is
why they must not be duplicated per caller."""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta

from .const import MAX_QUOTED_WELCOME_WAIT_MONTHS, WELCOME_CREDIT_ANNIVERSARY
from .pricing import renewables_eur_per_kwh, static_energy_eur_per_kwh
from .providers.base import LoyaltyDiscount, SupplierSnapshot, TaxOverlay

# The first subscription year, counted as a flat 365 days from the start date
# so the span and the daily rate agree: a full year then accrues exactly the
# amount the card printed, whatever leap day it happened to span.
#
# The span a PRO-RATA credit accrues over, a feed-in bonus granted for a
# longer term whole multiples of it. When an ANNIVERSARY card pays out is its
# own stated wait, which is not always a year: see welcome_credit_after_months.
_WELCOME_YEAR_DAYS = 365


def _months_after(start: date, months: int) -> date:
    """``start`` advanced by whole calendar months.

    The card counts in months ("apres quatorze mois ininterrompus"), so this
    does too rather than multiplying out an average one: fourteen months from
    1 December is 1 February, not 1 February give or take two days. A day that
    the target month does not have (the 31st of a 30-day month) lands on its
    last, which is the only reading that keeps the result inside the month
    the card names.
    """
    total = start.month - 1 + months
    year = start.year + total // 12
    month = total % 12 + 1
    day = min(start.day, monthrange(year, month)[1])
    return date(year, month, day)


@dataclass(frozen=True)
class FirstYearVolume:
    """What the first contract year metered once it has closed: the volume a
    per-kWh welcome credit multiplies, net where the meter nets it
    (:func:`first_year_net_kwh`), and the yearly export a feed-in bonus
    multiplies, zero where it is not sold. ``None`` for a side the recorder
    holds no full year of, which keeps that side on the estimate."""

    net_kwh: float | None
    sold_kwh: float | None


def first_year_net_kwh(
    annual_kwh: float,
    window_consumption_kwh: float,
    window_injection_kwh: float,
    *,
    compensation: bool,
) -> float:
    """The first contract year's NET consumption, in kWh.

    What a per-kWh welcome credit multiplies: Mega's ristourne is a reduction
    *"sur le prix de l'energie ... pour votre PREMIERE ANNEE de consommation
    nette d'electricite"*, so the quantity is a year's worth, and net because
    the card says *"nette"*.

    The three windowed callers were passing their own window's net volume
    instead. A year-to-date window is not the contract year and is usually
    shorter, so the per-kWh leg was billed on whatever share of a year had
    elapsed: at the March anniversary of a 3500 kWh Smart Flex entry the
    engine credited 114,03 EUR where the card grants 291,50, and a 20.000 kWh
    one took 326,78 against its own 848,00 ceiling. A pro-rata card was worse
    still, dividing the same partial volume by the days again. Mega's October
    2026 residential cards are that shape: their per-kWh half is computed on
    this yearly volume, as the card's "calculee sur la base de la
    consommation indiquee lors de la souscription" allows, and then accrues
    by the day like the flat half.

    ``annual_kwh`` is the entry's own yearly volume, resolved by
    :func:`entry_annual_kwh` from a measured full year, then the figure typed
    on the card, then the household default. That cascade already answers
    "how much does this household use in a year" for the excise band, the
    volume tier and the compare page, and annualising the window instead
    would multiply up whatever season it happened to cover. It is the
    estimate of a first year still running: once that year has closed, what
    it metered replaces it (:class:`FirstYearVolume`).

    "Nette" is about the volume the energy price was actually charged on,
    which is what a reduction "sur le prix de l'energie" can come off, and
    only the COMPENSATION regime bills a netted one: the Walloon reversing
    meter turns back, so the register that is billed already carries the
    export. On the injection regime the household is billed its gross draw
    and credited for what it put back on a separate line, and on no-solar
    there is nothing to net. Taking the export off on all three credited a
    3500 kWh site exporting 2500 on 1000 kWh of ristourne, 123,23 EUR less
    than the card grants it.

    Under compensation the export share is the window's own, because nothing
    else measures one: a site that put back a fifth of what it drew is
    credited on four fifths of its year. A window with no consumption in it
    has no share to take, so the gross year stands.
    """
    if not compensation or window_consumption_kwh <= 0.0:
        return max(annual_kwh, 0.0)
    net_share = (
        max(window_consumption_kwh - window_injection_kwh, 0.0) / window_consumption_kwh
    )
    return max(annual_kwh, 0.0) * net_share


def window_energy_rate(energy_component_eur: float, consumption_kwh: float) -> float:
    """The supplier's energy cost per kWh over a window, as it was billed.

    What a percentage credit is a percentage OF, and what a volume of free
    energy is worth. Derived from the window rather than read off the card on
    purpose: it is already blended across whatever registers, slots or spot
    hours the household actually drew on, so a bi-hourly card needs no
    register weights here and a variable or dynamic one needs no rate lookup.

    Zero when the window drew nothing, which leaves both credits at zero
    rather than dividing by it.
    """
    if consumption_kwh <= 0.0:
        return 0.0
    return max(energy_component_eur, 0.0) / consumption_kwh


def in_first_contract_year(start: date | None, day: date) -> bool:
    """Whether ``day`` falls in the first year from ``start``, the days a
    welcome credit is granted over.

    What a percentage credit's rate is measured on: the campaign is a share
    of what THIS contract charged for energy in its first year, so the
    window's months before the start, or after the year, carry a rate it
    was never a share of.
    """
    if start is None:
        return False
    return start <= day < start + timedelta(days=_WELCOME_YEAR_DAYS)


def last_credited_day(
    snapshot: SupplierSnapshot, start: date, *, bonus: bool = True
) -> date:
    """The last day a welcome credit signed on ``start`` reaches.

    The day the wait the card states completes for a card that pays a lump at
    the anniversary, which is the one day it is credited on, and the last day
    of the first year for one that accrues pro rata over it, or of a feed-in
    bonus's own term where it is longer (``welcome_credit_injection_years``),
    ``date.max`` for a term with no end. ``bonus`` False leaves the bonus out.
    """
    if snapshot.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY:
        return _months_after(start, snapshot.welcome_credit_after_months)
    years: int | None = 1
    if bonus and getattr(snapshot, "welcome_credit_injection_eur_per_kwh", None):
        years = getattr(snapshot, "welcome_credit_injection_years", 1)
    if years is None:
        return date.max
    return start + timedelta(days=_WELCOME_YEAR_DAYS * max(years, 1) - 1)


type LoyaltySteps = tuple[tuple[date, float], ...]


def loyalty_steps(
    discounts: tuple[LoyaltyDiscount, ...], since: date | None
) -> LoyaltySteps:
    """The days a card's loyalty ``discounts`` begin on for a customer of the
    contract ``since`` that day (``signing_month.loyal_since``), each with the
    share of the energy cost it takes off from then on, the latest first. A
    later one replaces the one before it: "Non cumulable avec la remise de
    10 %"."""
    if since is None:
        return ()
    return tuple(
        sorted(
            (
                (_months_after(since, discount.after_months), discount.pct_of_energy)
                for discount in discounts
            ),
            reverse=True,
        )
    )


def loyalty_share(steps: LoyaltySteps, day: date) -> float:
    """The share of ``day``'s energy cost the discount takes off."""
    return next((share for begins, share in steps if day >= begins), 0.0)


def loyalty_share_ahead(steps: LoyaltySteps, today: date) -> float:
    """The mean of that share over the year from ``today``, for a quote, which
    has a year's volume and no days."""
    if not steps:
        return 0.0
    return (
        sum(
            loyalty_share(steps, today + timedelta(days=ahead))
            for ahead in range(_WELCOME_YEAR_DAYS)
        )
        / _WELCOME_YEAR_DAYS
    )


class CreditTally:
    """What a walk billed for the supplier's energy on the days a credit of
    the card is a share of, kept beside the bill by each of the three walks:
    the per-day and per-hour ones of the year to date, and the backfill."""

    def __init__(self, start: date | None, since: date | None) -> None:
        """For a contract whose first year counts from ``start``
        (``signing_month.credited_from``) and whose customer the household is
        ``since`` (``signing_month.loyal_since``)."""
        self._start = start
        self._since = since
        self._steps: dict[tuple[LoyaltyDiscount, ...], LoyaltySteps] = {}
        # Over the contract's own first-year days alone: the rate a percentage
        # welcome credit is a share of.
        self.first_year_eur = 0.0
        self.first_year_kwh = 0.0
        # What the loyalty discount takes off the days walked, on the volumes
        # drawn. A reversing meter is billed each register's net, so there it
        # is ``_NetAllocation.loyalty``.
        self.loyalty_eur = 0.0

    def loyalty_share(self, day: date, card: SupplierSnapshot) -> float:
        """The share of ``day``'s energy cost the loyalty discount of ``card``,
        the one the day is billed on, takes off."""
        discounts = card.loyalty_discounts
        if discounts not in self._steps:
            self._steps[discounts] = loyalty_steps(discounts, self._since)
        return loyalty_share(self._steps[discounts], day)

    def add(self, day: date, energy_eur: float, kwh: float, share: float) -> None:
        """``kwh`` drawn on ``day``, which the supplier's energy component
        billed ``energy_eur``, gross of any feed-in credit, and the loyalty
        discount takes ``share`` of (:meth:`loyalty_share`)."""
        if in_first_contract_year(self._start, day):
            self.first_year_eur += energy_eur
            self.first_year_kwh += kwh
        self.loyalty_eur += energy_eur * share

    def record(self, stats: dict[str, float], loyalty_eur: float) -> None:
        """Into a year-to-date walk's ``stats``, with what the loyalty discount
        takes off the days it walked."""
        stats["credit_energy_component_eur"] = self.first_year_eur
        stats["credit_consumption_kwh"] = self.first_year_kwh
        if loyalty_eur:
            stats["loyalty_discount_eur"] = loyalty_eur


async def lump_held_to_first_year(
    snapshot: SupplierSnapshot,
    start: date | None,
    window_start: date,
    today: date,
    charged: Callable[[date, date], Awaitable[float | None]],
) -> SupplierSnapshot:
    """``snapshot`` with its lump held to what the first contract year
    charged, for a window ``[window_start, today]`` the lump lands in.

    EnergyVision's April to June 2026 cards pay the credit at the anniversary
    and cap it at what that year charged for the three components it may come
    off (``welcome_credit_lump_capped``). That year lies mostly before any
    window the anniversary falls in, so the window's own charges cannot stand
    in for it: stretched to a year they moved the lump with every later day,
    and in the anniversary's month put it above the cap. ``charged`` walks
    ``[first, last]`` and answers what those days charged for the three
    components, or None where it could not price them, and the figure becomes
    the card's ceiling (``welcome_credit_cap_eur``), the same in every window
    the lump lands in. The first year runs from the start date to the day
    before the anniversary.

    Identity for every other card and window, and where the walk failed,
    which leaves ``_welcome_credit_eur`` its stretched estimate.
    """
    if (
        start is None
        or snapshot.welcome_credit_kind != WELCOME_CREDIT_ANNIVERSARY
        or not getattr(snapshot, "welcome_credit_lump_capped", False)
    ):
        return snapshot
    lump_day = last_credited_day(snapshot, start)
    if not window_start <= lump_day <= today:
        return snapshot
    eligible = await charged(start, lump_day - timedelta(days=1))
    if eligible is None:
        return snapshot
    year = max(eligible, 0.0)
    ceiling = snapshot.welcome_credit_cap_eur
    return replace(
        snapshot,
        welcome_credit_cap_eur=year if ceiling is None else min(ceiling, year),
        welcome_credit_lump_capped=False,
    )


def billed_renewables_eur_per_kwh(taxes: TaxOverlay, region: str) -> float:
    """The green contribution as the bill charges it, EUR/kWh, with the VAT
    that ``pricing._finalize_breakdown`` adds on a card priced without it: the
    energy and the standing charge a credit's cap counts beside it carry it."""
    return renewables_eur_per_kwh(taxes, region) * (1.0 + taxes.vat_rate)


def grants_a_welcome_credit(snapshot: SupplierSnapshot) -> bool:
    """Whether the card grants a welcome credit at all, in ANY of its shapes.

    Lives beside :func:`_welcome_credit_eur` because it has to agree with it:
    the leaf prices four shapes and the callers that ask this first will skip
    it entirely on a False, so a shape the leaf can price and this cannot see
    is a credit the leaf is never asked for.

    That is exactly what happened twice. The flat half was tested alone until
    a card stating only a per-kWh reduction turned into no credit, and when
    0.27.2 added Luminus's percentage campaign and its kWh cashback the two
    gates still tested the two EUR halves, so every campaign card read as no
    credit on the live sensor, both comparison columns and the projection,
    while the backfill priced it because it asks nothing. A whole feature
    inert on every number a user reads, worth 234,12 EUR a year on a 3500 kWh
    Comfy.

    So this is the one place the question is answered, and a fifth shape field
    belongs in it on the same commit that teaches the leaf to price it. The
    backfill deliberately does not ask: the leaf returns 0.0 for a card that
    grants nothing, which makes the gate a short circuit rather than a rule.
    """
    return bool(
        getattr(snapshot, "welcome_credit_eur", None)
        or getattr(snapshot, "welcome_credit_eur_per_kwh", None)
        or getattr(snapshot, "welcome_credit_pct_of_energy", None)
        or getattr(snapshot, "welcome_credit_kwh", None)
        or getattr(snapshot, "welcome_credit_injection_eur_per_kwh", None)
    )


def _welcome_credit_eur(
    snapshot: SupplierSnapshot,
    start: date | None,
    window_start: date,
    today: date,
    eligible_eur: float,
    first_year_kwh: float = 0.0,
    energy_eur_per_kwh: float = 0.0,
    first_year_injection_kwh: float = 0.0,
    *,
    metered: FirstYearVolume | None = None,
    drawn_kwh: float | None = None,
    due_by: date | None = None,
) -> float:
    """The one-off welcome credit accrued over ``[window_start, today]``, in EUR.

    A welcome credit is an invoice line rather than a tariff, and the cards
    that grant one say exactly how: *"Dit geldt enkel tijdens je eerste
    inschrijvingsjaar voor deze productversie ... De korting wordt toegekend
    pro rata per dag over de facturatie periode"*. So it needs a contract start
    date, accrues by the day over the first year from it, and stops there on
    its own. ``start`` is that date: the one the household's contract is
    credited from (``signing_month.credited_from``), for a card compared with
    it over the same days too, or the day a prospective customer would sign
    for one quoted over the year ahead. ``None`` means there is no first year
    to place the credit in and this returns 0.0, which is what every entry
    that sets no date keeps doing.

    ``eligible_eur`` is what the WINDOW charged for the three components the
    credit may come off: *"De korting heeft uitsluitend betrekking op de
    energiekost, de vaste vergoeding, de bijdrage groene stroom en WKK ... De
    korting is niet van toepassing op nettarieven, taksen en heffingen"*. The
    energiekost is the supplier's energy component of the consumption alone,
    gross of any feed-in credit: the network and tax legs that make up the
    rest of the all-in rate are excluded by the same sentence, and the
    feed-in is a separate invoice line rather than a reduction of it. Only
    a card stating that ceiling has it (``welcome_credit_lump_capped``): Mega's
    accrues its ristourne by the day and states none. The
    cap is prorated onto the credited days, so a running figure can never
    credit more than the same days were charged. It binds only on a very small
    connection: against a 200 EUR credit and a 50 EUR standing charge it needs
    a year under roughly 1.100 kWh.

    A card that grants its credit at the ANNIVERSARY instead (Frank Energie's
    Dynamisch Korting: *"De korting wordt toegekend via de factuur na een jaar
    ononderbroken verbruik"*) is a lump rather than an accrual, so it lands
    whole in the window the wait completes in and nothing before it. Frank's
    card states no ceiling and none is applied; Mega's is the same kind and
    does state one ("plafonne a 848 EUR"), which ``welcome_credit_cap_eur``
    carries and which binds above. EnergyVision's cards up to June 2026 pay
    a lump too (*"De korting wordt pas toegekend na één ononderbroken jaar
    verbruik"*), and the ones from April hold it to the ELIGIBLE charges of
    the year (``welcome_credit_lump_capped``). The walks resolve that cap on
    the first contract year itself (:func:`lump_held_to_first_year`) before
    calling this; a window that could not walk it, a quote of the year ahead
    among them, stretches its own eligible charges to a year instead.

    A card may state the credit as a reduction on the ENERGY PRICE instead of
    a lump, or as both: Mega's ristourne is *"une reduction de 4.929 c EUR/kWh
    ... sur le prix de l'energie ... pour votre premiere annee de consommation
    nette d'electricite"* plus a flat cut off the standing charge, the whole
    thing *"plafonne a 848 EUR"*. ``first_year_kwh`` is that first year's NET
    consumption, which is what the per-kWh term multiplies and which
    :func:`first_year_net_kwh` resolves; it is a YEAR's volume, not this
    window's, and the accrual below is what places the result in the window.
    ``welcome_credit_cap_eur`` is the card's own ceiling on the total.

    That volume is an estimate while the first year runs, the trailing year's,
    and fixed once it has closed. ``metered`` is then what the year metered
    (:func:`first_year.first_year_volume`), and replaces each volume this is
    handed that it holds a full year of meter for. Priced on the trailing year
    still, a lump already paid moved with every later day: a Mega Online Flex
    contract signed on 5 October 2025, whose first year drew 2.442,6 kWh, was
    granted 107,01 EUR by its card and credited 117,04 by 31 December once an
    electric car added half again to its draw, and a card paying after
    fourteen months was off on the day it paid.

    A card may state the credit as a PERCENTAGE of the energy cost instead
    (Luminus Comfy: *"- 33,00 % De remise sur votre consommation annuel en
    heures pleines et creuses pendant 12 mois"*), or as a VOLUME of free
    energy (*"Cashback de 750 kWh apres 12 mois"*). Both need a rate, and
    ``energy_eur_per_kwh`` is the supplier's energy component per kWh over
    this window, as the caller billed it. A volume folds into the flat leg and
    inherits its accrual. A percentage comes off each kWh drawn (*"pour chaque
    kWh consomme d'une remise de 20 %"*): a caller that walked the window hands
    the kWh its first-year days drew as ``drawn_kwh``, and the credit is that
    share of what they were billed. A quote of the year ahead has drawn none
    and takes the percentage of ``first_year_kwh``, by the day like the rest.
    The ceiling is the card's and applies before ``eligible_eur`` prorates the
    running figure, because it caps the whole credit rather than this window's
    share of it.

    A card may add a bonus on the FEED-IN: Mega's *"bonus de 1,06 c EUR/kWh
    ... pour votre injection sur le reseau de distribution pour votre premiere
    annee de souscription"*. ``first_year_injection_kwh`` is a year's export,
    zero unless the household's feed-in is sold (the injection regime) and a
    year of it has been measured. It joins the amount after the ceiling, which
    the card states for the ristourne alone, and is paid when and how the rest
    is, pro rata over the whole contract where the card grants it for that.

    Returns a POSITIVE number; the caller subtracts it.
    """
    if metered is not None and metered.net_kwh is not None:
        first_year_kwh = metered.net_kwh
    if metered is not None and metered.sold_kwh is not None:
        first_year_injection_kwh = metered.sold_kwh
    amount = snapshot.welcome_credit_eur or 0.0
    per_kwh = snapshot.welcome_credit_eur_per_kwh or 0.0
    # A percentage of the energy cost is a per-kWh credit once it meets a
    # rate, so it joins the leg above rather than opening a second path. The
    # rate is the household's OWN realised one over the window, which is what
    # makes this work on every rate shape: it blends a bi-hourly card by the
    # hours actually drawn instead of needing register weights, and a variable
    # or spot-priced card by what it really billed.
    drawn = 0.0
    if snapshot.welcome_credit_pct_of_energy and energy_eur_per_kwh > 0.0:
        discount = snapshot.welcome_credit_pct_of_energy * energy_eur_per_kwh
        if (
            drawn_kwh is None
            or snapshot.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY
        ):
            per_kwh += discount
        else:
            drawn = discount * drawn_kwh
    if per_kwh and first_year_kwh > 0.0:
        amount += per_kwh * first_year_kwh
    # A volume of free energy, at the rate the card says to value it at. Not
    # scaled by the year: the card grants 750 kWh once, not 750 kWh a year.
    #
    # The four cards granting one name their own rate for it, and it is not
    # the household's blended one: "le prix unitaire en EUR/kWh TTC du cout de
    # l'energie, applicable aux compteurs MONO-HORAIRES tel qu'indique dans
    # les presentes conditions particulieres, par 750 kWh". So it is the
    # card's single rate, and the realised rate is the fallback for a card
    # that publishes none. Valuing it at the blended rate instead short-changed
    # a bi-hourly household by 0,89 to 4,50 EUR and an exclusive-night one by
    # 16,28 to 18,52, and on the two variable cards it also floated with the
    # year where the clause pins the signing card.
    #
    # The percentage leg above keeps the realised rate, because its own
    # sentence names both registers ("en heures pleines et creuses").
    #
    # A card may name another single rate: Luminus's October 2026 variable
    # cards value the volume at their "estimation annuelle", which the
    # parser carries as welcome_credit_kwh_rate.
    if snapshot.welcome_credit_kwh:
        # getattr for the reason grants_a_welcome_credit uses it: the compare
        # page hands this the card it read the amount off, typed Any, and a
        # caller holding one without rates still has to get the realised-rate
        # fallback rather than an AttributeError out of a fee helper.
        #
        # The card's single rate is the one figure here not yet on the entry's
        # basis: apply_vat grosses a stated rate but leaves the energy leg for
        # the engine, which adds taxes.vat_rate. So it is grossed the same way,
        # or an ex-VAT card would value the volume a VAT rate short.
        card_energy = getattr(snapshot, "energy", None)
        single = (
            static_energy_eur_per_kwh(card_energy, "single")
            if card_energy is not None
            else None
        )
        if single is not None:
            taxes = getattr(snapshot, "taxes", None)
            single *= 1.0 + getattr(taxes, "vat_rate", 0.0)
        volume_rate = getattr(snapshot, "welcome_credit_kwh_rate", None) or single
        if volume_rate is None or volume_rate <= 0.0:
            volume_rate = energy_eur_per_kwh
        if volume_rate > 0.0:
            amount += snapshot.welcome_credit_kwh * volume_rate
    ceiling = snapshot.welcome_credit_cap_eur
    if ceiling is not None:
        amount = min(amount, ceiling)
    bonus = 0.0
    injection_bonus = getattr(snapshot, "welcome_credit_injection_eur_per_kwh", None)
    if injection_bonus and first_year_injection_kwh > 0.0:
        bonus = injection_bonus * first_year_injection_kwh
    if amount + bonus + drawn <= 0.0 or start is None:
        return 0.0
    if snapshot.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY:
        amount += bonus
        # Credited in whichever window contains the anniversary and in no
        # other, which is what stops a figure that resets every 1 January from
        # granting the same lump a second time. A contract left the day after
        # the window has none that holds it (``signing_month.lump_due_by``).
        lump_day = last_credited_day(snapshot, start)
        if not window_start <= lump_day <= (due_by or today):
            return 0.0
        if getattr(snapshot, "welcome_credit_lump_capped", False):
            # Held to what the first year charged for the three components,
            # which a caller that walked that year has already resolved into
            # the ceiling above. One that could not (a quote of the coming
            # year, whose window is that year) stretches its own charges.
            window_days = (today - window_start).days + 1
            amount = min(
                amount, max(eligible_eur, 0.0) * _WELCOME_YEAR_DAYS / window_days
            )
        return amount
    # The rest over the first year and the bonus over its own term, each a
    # year's worth for every 365 of its days in the window. All the days that
    # year still had where the contract was left at the window's end
    # (``signing_month.lump_due_by``) and its card pays them on the closing bill.
    first = max(start, window_start)
    until = last_credited_day(snapshot, start, bonus=False)
    left = due_by is not None and due_by > today
    if not (left and getattr(snapshot, "welcome_credit_rest_on_leaving", False)):
        until = min(until, today)
    days = (until - first).days + 1
    bonus_days = (min(today, last_credited_day(snapshot, start)) - first).days + 1
    credited = max(days, bonus_days) if bonus else days
    if credited <= 0:
        return 0.0
    accrued = amount * max(days, 0) / _WELCOME_YEAR_DAYS + drawn
    if getattr(snapshot, "welcome_credit_lump_capped", False):
        window_days = (today - window_start).days + 1
        accrued = min(accrued, max(eligible_eur, 0.0) * max(days, 0) / window_days)
    return accrued + bonus * max(bonus_days, 0) / _WELCOME_YEAR_DAYS


def _year_ahead_welcome_credit(
    snapshot: SupplierSnapshot,
    start: date | None,
    today: date,
    eligible_eur: float,
    first_year_kwh: float = 0.0,
    energy_eur_per_kwh: float = 0.0,
    first_year_injection_kwh: float = 0.0,
    *,
    metered: FirstYearVolume | None = None,
) -> float:
    """The welcome credit the coming year takes off a bill quoted today, in EUR.

    The window is the 365 days from ``today`` plus the day after them, which
    is the day a card that grants its credit *"na een jaar ononderbroken
    verbruik"* pays it out to a customer who signs today: a strict 365-day
    window would drop that lump by one day and quote the tier as though its
    whole reason for existing were not there.

    And out to the card's OWN anniversary where it states a longer wait, for
    exactly that reason rather than a new one. Four Mega cards pay after
    fourteen months, whose anniversary is 426 days out, so Zen Fixed and its
    pro twin were quoted zero where all fifteen siblings got theirs: 320,65 and
    344,85 EUR withheld, silently, while the page ranked them against cards
    paying at twelve. The extra day was already an admission that the bill's
    window and the card's payout date are different things; a card that says
    fourteen months is owed the same reading as one that says twelve. A pro-rata card accrues its
    full year inside the same window, so a fresh signing is credited the
    printed amount and an existing customer whatever share of the first year
    is still ahead of them; ``eligible_eur`` caps it the way the first-year
    rule does (see :func:`_welcome_credit_eur`).

    ``start`` is ``today`` for a card the household has not signed, which is
    what a quote is, and the day its first year counts from
    (``signing_month.credited_from``) for the contract the household holds.
    ``first_year_kwh`` already IS a year here, because the bill being quoted
    is an annual one, which is why this one never needed
    :func:`first_year_net_kwh`. ``metered`` is the first year's own volume
    once it has closed, which a lump paid after fourteen months is still
    ahead of then (see :func:`_welcome_credit_eur`).
    """
    ends = today + timedelta(days=_WELCOME_YEAR_DAYS)
    wait = snapshot.welcome_credit_after_months
    if (
        snapshot.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY
        and wait
        and wait <= MAX_QUOTED_WELCOME_WAIT_MONTHS
        and start is not None
    ):
        ends = max(ends, _months_after(start, wait))
    return _welcome_credit_eur(
        snapshot,
        start,
        today,
        ends,
        eligible_eur,
        first_year_kwh,
        energy_eur_per_kwh,
        first_year_injection_kwh,
        metered=metered,
    )
