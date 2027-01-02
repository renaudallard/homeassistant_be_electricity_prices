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

"""Constants for the Belgian Electricity Prices integration.

No prices live here - all rates come from per-provider live extractors.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final
from zoneinfo import ZoneInfo

DOMAIN: Final = "be_electricity_prices"

PLATFORMS: Final = ("sensor", "binary_sensor", "button")

REGION_FLANDERS: Final = "flanders"
REGION_WALLONIA: Final = "wallonia"
REGION_BRUSSELS: Final = "brussels"

REGIONS: Final = (REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS)

# Canonical DSO sub-area keys. Stable forever: stored verbatim in
# every user's CONF_DSO and surfaced as keys in SupplierSnapshot.dsos,
# so renaming would silently break every existing entry. Per-provider
# extractors map their PDF labels onto these.
DSO_FLUVIUS_ANTWERPEN: Final = "fluvius_antwerpen"
DSO_FLUVIUS_HALLE_VILVOORDE: Final = "fluvius_halle_vilvoorde"
DSO_FLUVIUS_IMEWO: Final = "fluvius_imewo"
DSO_FLUVIUS_INTERGEM: Final = "fluvius_intergem"
DSO_FLUVIUS_IVEKA: Final = "fluvius_iveka"
DSO_FLUVIUS_LIMBURG: Final = "fluvius_limburg"
DSO_FLUVIUS_WEST: Final = "fluvius_west"
DSO_FLUVIUS_ZENNE_DIJLE: Final = "fluvius_zenne_dijle"

DSO_AIEG: Final = "aieg"
DSO_AIESH: Final = "aiesh"
DSO_ORES: Final = "ores"
DSO_RESA: Final = "resa"
DSO_REW: Final = "rew"

DSO_SIBELGA: Final = "sibelga"

# Suppliers' months and the day-ahead auction's days turn on Belgian time,
# whatever zone Home Assistant is set to.
BELGIAN_TIME: Final = ZoneInfo("Europe/Brussels")

FLUVIUS_KEYS: Final[frozenset[str]] = frozenset(
    {
        DSO_FLUVIUS_ANTWERPEN,
        DSO_FLUVIUS_HALLE_VILVOORDE,
        DSO_FLUVIUS_IMEWO,
        DSO_FLUVIUS_INTERGEM,
        DSO_FLUVIUS_IVEKA,
        DSO_FLUVIUS_LIMBURG,
        DSO_FLUVIUS_WEST,
        DSO_FLUVIUS_ZENNE_DIJLE,
    }
)
# The same eight Fluvius areas as FLUVIUS_CARD_LABELS, but as the bare
# UPPER-CASE area name some cards print (DATS 24, EnergyVision) rather
# than the Title-case "Fluvius <Area>" spelling. Written out rather than
# derived: upper-casing the other map yields "FLUVIUS ANTWERPEN", not
# "ANTWERPEN", so a derivation would silently produce keys that match
# nothing.
FLUVIUS_AREA_LABELS_UPPER: Final[dict[str, str]] = {
    "ANTWERPEN": DSO_FLUVIUS_ANTWERPEN,
    "HALLE-VILVOORDE": DSO_FLUVIUS_HALLE_VILVOORDE,
    "IMEWO": DSO_FLUVIUS_IMEWO,
    "KEMPEN": DSO_FLUVIUS_IVEKA,
    "LIMBURG": DSO_FLUVIUS_LIMBURG,
    "MIDDEN-VLAANDEREN": DSO_FLUVIUS_INTERGEM,
    "WEST": DSO_FLUVIUS_WEST,
    "ZENNE-DIJLE": DSO_FLUVIUS_ZENNE_DIJLE,
}

WALLONIA_DSO_KEYS: Final[frozenset[str]] = frozenset(
    {DSO_AIEG, DSO_AIESH, DSO_ORES, DSO_RESA, DSO_REW}
)
# Brussels has a single DSO. Named alongside its two siblings so callers that
# take a region's expected DSO set can say so uniformly; the live check
# spelled it as a bare frozenset({"sibelga"}) literal in four places because
# there was nothing here to import.
BRUSSELS_DSO_KEYS: Final[frozenset[str]] = frozenset({DSO_SIBELGA})
REGION_DSO_KEYS: Final[dict[str, frozenset[str]]] = {
    REGION_FLANDERS: FLUVIUS_KEYS,
    REGION_WALLONIA: WALLONIA_DSO_KEYS,
    REGION_BRUSSELS: BRUSSELS_DSO_KEYS,
}

# Fluvius sub-area names as most suppliers print them in their Flanders
# DSO table (Title case, hyphenated), mapped to the DSO key. Shared by the
# providers whose cards use this exact spelling; suppliers that abbreviate
# or upper-case (Bolt "Midden-Vl", Engie all-caps, EBEM unhyphenated) keep
# their own label map.
FLUVIUS_CARD_LABELS: Final[dict[str, str]] = {
    "Fluvius Antwerpen": DSO_FLUVIUS_ANTWERPEN,
    "Fluvius Halle-Vilvoorde": DSO_FLUVIUS_HALLE_VILVOORDE,
    "Fluvius Imewo": DSO_FLUVIUS_IMEWO,
    "Fluvius Kempen": DSO_FLUVIUS_IVEKA,
    "Fluvius Limburg": DSO_FLUVIUS_LIMBURG,
    "Fluvius Midden-Vlaanderen": DSO_FLUVIUS_INTERGEM,
    "Fluvius West": DSO_FLUVIUS_WEST,
    "Fluvius Zenne-Dijle": DSO_FLUVIUS_ZENNE_DIJLE,
}

# The same eight areas again, as the LEADING TOKEN of each label and in the
# order a card prints them. energie.be and Energy Knights both wrap two of
# these labels across the number row ("Fluvius (Halle-" then the figures then
# "Vilvoorde)"), so their readers anchor on the token and take the four
# digital-meter columns that follow, wherever they land. Shared because both
# had their own copy of it and a relabel would have had to be made twice.
#
# A tuple for immutability rather than for order: this said "the order is part
# of the reading", and it is not. Reparsing all 81 archived energie.be and
# Energy Knights cards with the entries shuffled gives identical snapshots,
# because each reader anchors on its own token wherever it appears.
FLUVIUS_CARD_TOKENS: Final[tuple[tuple[str, str], ...]] = (
    ("Antwerpen", DSO_FLUVIUS_ANTWERPEN),
    ("Halle", DSO_FLUVIUS_HALLE_VILVOORDE),
    ("Imewo", DSO_FLUVIUS_IMEWO),
    ("Kempen", DSO_FLUVIUS_IVEKA),
    ("Limburg", DSO_FLUVIUS_LIMBURG),
    ("Midden", DSO_FLUVIUS_INTERGEM),
    ("West", DSO_FLUVIUS_WEST),
    ("Zenne-Dijle", DSO_FLUVIUS_ZENNE_DIJLE),
)

# DSO selection per region. Flanders has eight Fluvius sub-areas with
# materially different distribution rates; Wallonia DSOs are uniform per
# operator; Brussels has one (Sibelga).
DSO_CHOICES: Final[dict[str, tuple[tuple[str, str], ...]]] = {
    REGION_FLANDERS: (
        (DSO_FLUVIUS_ANTWERPEN, "Fluvius Antwerpen"),
        (DSO_FLUVIUS_HALLE_VILVOORDE, "Fluvius Halle-Vilvoorde"),
        (DSO_FLUVIUS_IMEWO, "Fluvius Imewo"),
        (DSO_FLUVIUS_INTERGEM, "Fluvius Midden-Vlaanderen (Intergem)"),
        (DSO_FLUVIUS_IVEKA, "Fluvius Kempen (Iveka)"),
        (DSO_FLUVIUS_LIMBURG, "Fluvius Limburg"),
        (DSO_FLUVIUS_WEST, "Fluvius West"),
        (DSO_FLUVIUS_ZENNE_DIJLE, "Fluvius Zenne-Dijle"),
    ),
    REGION_WALLONIA: (
        (DSO_AIEG, "AIEG"),
        (DSO_AIESH, "AIESH"),
        (DSO_ORES, "ORES"),
        (DSO_RESA, "RESA"),
        (DSO_REW, "Régie de Wavre"),
    ),
    REGION_BRUSSELS: ((DSO_SIBELGA, "Sibelga"),),
}

CONF_REGION: Final = "region"
CONF_DSO: Final = "dso"
CONF_SUPPLIER: Final = "supplier"
CONF_CONTRACT: Final = "contract"
# Optional contract lifecycle dates, stored as ISO "YYYY-MM-DD" strings (the
# DateSelector return value). CONF_CONTRACT_START_DATE prices a fixed/dynamic
# contract at the rate locked in its signing month instead of the current card
# (see the coordinator cohort-energy path); CONF_CONTRACT_END_DATE surfaces a
# renewal-reminder timestamp sensor and bounds how far projected_year_cost may
# claim today's rate holds. It does not change any billed rate: an end date
# inside the projected year is disclosed in that sensor's contract_basis
# attribute, not priced, because the renewal rate does not exist yet.
CONF_CONTRACT_START_DATE: Final = "contract_start_date"
CONF_CONTRACT_END_DATE: Final = "contract_end_date"

# The month of the tariff card this contract is actually billed on, when that
# is not the month supply started. A fixed or dynamic contract is locked to the
# card in force when it was SIGNED, and a supplier switch takes about a month
# to go through, so the two are usually a month apart: the customer on issue
# #96 is on energie.be's "06/26" card with supply from 01.07.2026, and the
# supplier prints that month in the product name. A renewal is the other
# direction, re-signing a years-old supply onto this month's card, so no
# ordering between the two dates can be assumed.
#
# Optional, and blank means "the month supply started", which is what the
# cohort used to read unconditionally. The archive lookup reads this, and so
# does the first year of a contract that moved to its card later
# (``credited_from``); the year-to-date window and the fee proration keep
# reading CONF_CONTRACT_START_DATE, because those are about when the household
# began being supplied, not about which card priced it.
CONF_TARIFF_CARD_DATE: Final = "tariff_card_date"

# Whether CONF_TARIFF_CARD_DATE is the day the household signed rather than any
# day of its card's month. Off and absent on every entry that predates it, so
# the date's day stays meaningless for them, as the field has always said. It
# matters only for a supplier that issued more than one card within a month
# (``SupplierExtractor.fetch_on_day``), and the flow offers it only there and
# pops it with the date.
CONF_SIGNED_ON_CARD_DATE: Final = "signed_on_card_date"

# Whether current_year_cost accumulates from the contract start date instead
# of 1 January. Off by default and absent from every entry that predates it,
# because turning it on lowers the figure: a contract signed on 30 June bills
# six months, not twelve, and the months before it were somebody else's
# contract. Only meaningful beside CONF_CONTRACT_START_DATE, and the flow pops
# it when no start date is stored.
#
# The window is still clamped to 1 January of the current year (see
# ytd_window_start), so this only changes the contract's FIRST calendar year.
# Past that, "since the contract started" and "since 1 January" would diverge
# by whole years, and the sensor is a TOTAL the recorder buckets per calendar
# year: a window reaching back into last year does not survive that.
CONF_YTD_FROM_CONTRACT_START: Final = "ytd_from_contract_start"

# The contracts the household held earlier in the year, recorded from the
# options menu when it changes supplier: a copy of the entry's settings on
# each, and the day the next contract started (contract_periods.py). Priced on
# their own cards for their own days, so the year-to-date is the bill paid.
CONF_PREVIOUS_CONTRACTS: Final = "previous_contracts"
# The one question the options flow asks when recording a switch: the first
# day the new contract supplied. A form field, never stored under this name.
CONF_SWITCH_DATE: Final = "switch_date"
# Kept with an earlier contract: its start date is a renewal's, so the household
# had it, or its supplier, since a day the entry does not know.
CONF_RENEWED: Final = "renewed"
# The day the next contract started and its supplier, on the stand-in an
# earlier one is priced as (previous_periods). Never stored either.
CONF_LEFT_ON: Final = "left_on"
CONF_LEFT_FOR: Final = "left_for"

# Optional manual signing-rate override, offered on the config flow when a
# start date or a tariff card month is set. A fixed, dynamic or spot-monthly
# contract (``takes_signing_rate``) is asked for all of it, any other for the
# yearly fee and the welcome discount. Each box filled in replaces that field of
# the cohort energy leg, on the archived signing-month card where an archive
# holds it and on the current card otherwise: an archive only knows the
# published card, and only the user knows what they locked in
# (``cohort_legs._manual_energy_leg``). Fixed contracts fill single (+ optional
# peak / offpeak / exclusive night); dynamic and spot-monthly contracts fill
# factor / base. A dedicated night circuit bills its own rate, so it needs its
# own box or the card's night rate keeps billing whatever else was typed.
# Per-kWh values are entered in the supplier card's VAT basis (grossed at
# compute time); the yearly fee is entered VAT-inclusive, matching how cards
# store it.
CONF_MANUAL_ENERGY_SINGLE: Final = "manual_energy_single"
CONF_MANUAL_ENERGY_PEAK: Final = "manual_energy_peak"
CONF_MANUAL_ENERGY_OFFPEAK: Final = "manual_energy_offpeak"
CONF_MANUAL_ENERGY_EXCLUSIVE_NIGHT: Final = "manual_energy_exclusive_night"
CONF_MANUAL_ENERGY_FACTOR: Final = "manual_energy_factor"
CONF_MANUAL_ENERGY_BASE: Final = "manual_energy_base"
# The per-kWh boxes, every one but the yearly fee and the welcome discount. A
# contract asked for no rate holds none of its own, so a fee stored beside one
# is the fee of the contract the entry left.
MANUAL_PER_KWH_KEYS: Final = (
    CONF_MANUAL_ENERGY_SINGLE,
    CONF_MANUAL_ENERGY_PEAK,
    CONF_MANUAL_ENERGY_OFFPEAK,
    CONF_MANUAL_ENERGY_EXCLUSIVE_NIGHT,
    CONF_MANUAL_ENERGY_FACTOR,
    CONF_MANUAL_ENERGY_BASE,
)
CONF_MANUAL_YEARLY_FEE: Final = "manual_yearly_fee"
# The welcome discount the contract itself states, in percent of the energy
# price over its first year, for a household offered another one than the card
# prints (``signing_month.with_typed_discount``). 0 is a contract granting none.
CONF_MANUAL_WELCOME_DISCOUNT: Final = "manual_welcome_discount"

CONF_METER: Final = "meter"

# The weekday hours a Flemish two-register meter counts on its day register.
# Fluvius switches at 07:00 and 22:00 except in the municipalities on its own
# list, where the day register runs from 06:00 to 21:00. Where the list marks
# a municipality, the switch time was set per meter at installation, so only
# the household can say which one it has. Only read for a Flemish entry.
CONF_DAY_HOURS: Final = "day_hours"
DAY_HOURS_STANDARD: Final = "07_22"
DAY_HOURS_EARLY: Final = "06_21"
DAY_HOURS: Final = (DAY_HOURS_STANDARD, DAY_HOURS_EARLY)
# The hour each schedule's day register starts on a weekday.
DAY_START: Final = 7
DAY_START_EARLY: Final = 6

# Whether this household settles its dynamic contract on the 15-minute grid
# rather than the hourly one the card prints. Only meaningful on a contract
# whose supplier offers the choice (``Contract.quarter_hourly_option``);
# every other card fixes the grid itself and the setting cannot change it.
CONF_QUARTER_HOURLY: Final = "quarter_hourly"

# Whether this household pays its supplier by direct debit, where the card
# prices that differently. Only meaningful on a contract whose card states
# the reduction (``Contract.direct_debit_discount``) or takes a share of the
# energy cost off for such a customer it keeps (``Contract.loyalty_discount``);
# every other card charges the same however the invoice is settled, and the
# setting cannot change it.
#
# Defaults to False, which is the conservative reading and not a neutral one.
# It holds for the cards that state a supplement, where the figure the card
# leads with is the unconditional base. It does NOT hold for the ones that
# grant the whole ristourne to a direct-debit payer alone: there the
# figure the card leads with IS the conditional one, so the default bills
# nothing, and an entry created before this question existed has no stored
# answer to distinguish it from a household that answered no. Guessing either
# way would bill a figure the card does not support, so the default stands and
# ``_sync_direct_debit_unanswered_issue`` says so in a Repairs card instead of
# letting the credit disappear in silence.
CONF_DIRECT_DEBIT: Final = "direct_debit"
DEFAULT_DIRECT_DEBIT: Final = False

# Whether this household took the green electricity option its card prices
# per kWh on top of the energy price, where the card prints one
# (``Contract.green_option``). Every other card has nothing to add and the
# setting cannot change it. Defaults to False: the card's price as printed,
# without the option.
CONF_GREEN_OPTION: Final = "green_option"
DEFAULT_GREEN_OPTION: Final = False

# Whether someone is domiciled at this Flemish connection. Only then is the
# household a residential customer for the energy fund, which is what the
# residential cards print; a second home pays the non-residential rate
# (energy_fund.py). Defaults to True: the card as printed.
CONF_DOMICILED: Final = "domiciled"
DEFAULT_DOMICILED: Final = True

CONF_API_KEY: Final = "api_key"
# Price off the keyless day-ahead sources (energy-charts, then SMARD) without
# an ENTSO-E key. Opt-in: an entry that skipped the key and never ticked this
# keeps the card's printed figures where the formula needs the day-ahead, as
# it did before the setting existed. With a key it changes nothing, since
# the same sources already back ENTSO-E up.
CONF_KEYLESS_SPOTS: Final = "keyless_spots"

# Whether prices include VAT. Only meaningful on a contract whose card
# prints excluding VAT (the professional cards); residential cards print
# VAT-inclusive and the setting cannot change them. A business that
# deducts VAT bears the ex-VAT cost and sets this False; one that cannot
# deduct (or a private customer) leaves it True.
CONF_INCLUDE_VAT: Final = "include_vat"
DEFAULT_INCLUDE_VAT: Final = True

# Estimated yearly consumption in kWh, used to pick the federal excise band
# on a card that prints the special excise as a degressive schedule instead
# of one rate (the professional cards). Inert on a residential card. The
# default is the same 3500 kWh household figure the compare page assumes
# when no kWh sensor is wired.
CONF_ANNUAL_CONSUMPTION_KWH: Final = "annual_consumption_kwh"
DEFAULT_ANNUAL_CONSUMPTION_KWH: Final = 3500.0

# Recorder coverage thresholds for turning a metered window into a yearly
# volume. A window covering a full year is used as it stands. A shorter one is
# scaled up to a year, which is honest about magnitude but carries whatever
# season it happened to cover, so it is labelled as scaled and refused below
# MEASURED_MIN_DAYS: six weeks of winter multiplied by 8,7 is worse than the
# household default it would replace.
MEASURED_FULL_YEAR_DAYS: Final = 365
MEASURED_MIN_DAYS: Final = 90
# How many of those 365 days may be missing and the window still count as a
# full year. Demanding all 365 made the test binary on a quantity that is
# routinely one short: an HA restart, an inverter that goes unavailable
# overnight, or simply the hours before today's statistics compile. On the
# feed-in leg that flipped a netted compensation bill to a gross one, a
# measured 10x jump on one absent bucket. Fifteen days is under 5% of a year,
# so the 365/days correction applied across the gap stays inside the noise the
# figure already carries.
MEASURED_YEAR_GAP_DAYS: Final = 15

METER_MONO: Final = "mono"
METER_BI: Final = "bi"
METER_DYNAMIC: Final = "dynamic"
# Separate exclusive-night meter circuit (electric water heater,
# night-storage heater): the meter only registers consumption during
# DSO off-peak hours and bills at the supplier's published
# exclusive_night rate. Configure as a SECOND config entry pointing at
# the exclusive-night kWh sensor; the primary (day) meter stays on
# mono / bi / dynamic.
METER_EXCLUSIVE_NIGHT: Final = "exclusive_night"

# TariffKinds that can only be billed on an SMR3 (digital) meter: they price
# by quarter-hour or by hour-of-day, and a mono/bi meter would route
# distribution through the bi-horaire split while the supplier billed energy by
# slot: two billing modes that do not mix. Named here because both the
# install flow and the compare flow gate on it, and the copies had already
# drifted once: tou_impact was missing from the compare side, which offered an
# impossible mono/bi meter for Mega Off-peak Impact.
SMART_METER_CONTRACT_KINDS: Final[tuple[str, ...]] = ("dynamic", "tou", "tou_impact")

# Belgium's standard VAT rate. The professional cards are published
# excluding it, so the pro extractors gross their values back up by it;
# three of them declared their own copy with the same comment.
VAT_RATE_STANDARD: Final = 0.21
# The reduced rate Belgian residential electricity is sold at, and the basis
# every residential card in the registry prints on. Needed where a figure read
# from a source publishing "prix hors TVA" has to be put onto a card's own
# basis: Bolt's two Brussels cards state the same Sibelga metering term as
# 14,73 residential and 13,90 professional, whose ratio is this rate.
VAT_RATE_REDUCED: Final = 0.06

# Contract kinds whose energy leg cannot be priced without an ENTSO-E spot:
# dynamic resolves per slot, spot_monthly against the delivery month's mean.
# Both make the config flow collect an API key, and both make the compare
# flow fetch a spot before it can quote either side of a switch.
SPOT_PRICED_CONTRACT_KINDS: Final[tuple[str, ...]] = ("dynamic", "spot_monthly")

# How a card's one-off welcome credit is granted, which is the rule the card
# itself states. PRO_RATA accrues by the day over the first subscription year
# and is capped at what that period charged for the three components the credit
# may come off; ANNIVERSARY is a lump granted once a full year has been
# consumed, capped the same way only where the card says so. See
# SupplierSnapshot.welcome_credit_kind.
WELCOME_CREDIT_PRO_RATA: Final = "pro_rata"
WELCOME_CREDIT_ANNIVERSARY: Final = "anniversary"

# The longest wait a year-ahead welcome-credit quote reaches out to. The quote
# window is stretched to meet the anniversary a card states, and because the
# test that pays the lump is "is the anniversary inside the window", a window
# defined as reaching it can never fail: a card saying thirty months would have
# pulled year-three money into a figure named for one year. Fourteen is the
# longest any card states and the case the stretch was added for. Past it the
# credit is not quoted at all, so the live check fails such a card rather than
# let the figure drop unnoticed.
MAX_QUOTED_WELCOME_WAIT_MONTHS: Final = 14

# The third partition of TariffKind, after the two above: which kinds may be
# RANKED against one another. The ranking page sorts its rows on one annual
# figure, and that figure only means the same thing down a column of contracts
# shaped alike. A fixed rate is a contracted price; a spot row holds a day or
# two of day-ahead, or the month's mean, for a year; a slot row prices by hour of day
# and needs the meter to agree. Sorting the three together puts the least
# certain number on top and calls it the cheapest. The 1:1 compare page
# deliberately crosses these lines, because it explains one pair at a time and
# has room to say why; a ranked table has neither.
#
# Keep this TOTAL over TariffKind. The comment on SMART_METER_CONTRACT_KINDS
# above records what a partial copy of a kind set costs, and here a missing
# kind is worse than a wrong meter: it is a household whose own contract
# belongs to no group, whose page cannot be built at all.
KIND_GROUP_STATIC: Final = "static"
KIND_GROUP_SPOT: Final = "spot"
KIND_GROUP_SLOT: Final = "slot"
KIND_GROUP: Final[dict[str, str]] = {
    "fixed": KIND_GROUP_STATIC,
    "variable": KIND_GROUP_STATIC,
    "dynamic": KIND_GROUP_SPOT,
    "spot_monthly": KIND_GROUP_SPOT,
    "tou": KIND_GROUP_SLOT,
    "tou_impact": KIND_GROUP_SLOT,
}

# How long the ranking page spends fetching before it renders what it has.
# Not a timeout: a PDF parse runs in a worker thread and asyncio.wait_for
# cancels the await rather than the thread, so nothing can cut one short. The
# budget is checked BETWEEN candidates, which is the only place the sweep can
# honestly stop, and the first candidate always runs however much it costs so
# a slow supplier cannot produce an empty page.
#
# 120 s prices about 40 of the 51 Flanders static contracts on a Raspberry Pi
# 4; the rest are named as still pending and finish from cache on the next
# open. Longer would price more at the cost of a dialog that looks hung.
COMPARE_SWEEP_BUDGET_S: Final = 120.0

# Opt-in daily ranking. Off by default on purpose: it fetches tariff cards
# from suppliers the household has no relationship with, and that is a
# decision to take rather than one an update makes for everybody.
CONF_DAILY_COMPARE: Final = "daily_compare"
DEFAULT_DAILY_COMPARE: Final = False

# Whether this entry may read the repository's card archive (CARD_ARCHIVE_URL)
# for a past month its supplier no longer serves, and its VAT, law and network
# tables (VAT_TABLE_URL, LAW_TABLE_URL, NETWORK_TABLE_URL). On by default; off
# keeps the integration from contacting GitHub at all, at the price of pricing
# those months on the current card.
CONF_CARD_ARCHIVE: Final = "card_archive"
DEFAULT_CARD_ARCHIVE: Final = True

# Whether this entry publishes the flat-rate ceiling for reimbursing a company
# car charged at home (creg_ev.py). Off by default: only a household with a
# company car has a use for it, and ticking it is what lets the integration
# contact creg.be at all.
CONF_EV_HOME_CHARGING_RATE: Final = "ev_home_charging_rate"
DEFAULT_EV_HOME_CHARGING_RATE: Final = False

# The last bill sensor of the eneco_be integration whose unit prices this
# entry's own are held against (bill_check.py), offered on an Eneco entry.
# Unset, nothing is compared.
CONF_ENECO_BILL: Final = "eneco_bill"
ENECO_INTEGRATION: Final = "eneco_be"
SUPPLIER_ENECO: Final = "eneco"

# The scheduled sweep runs once a day at a minute derived from the entry id,
# so installs land all over the clock instead of stampeding every supplier at
# midnight. Derived rather than random: an install that runs at a different
# time every day cannot be reasoned about when it fails.
DAILY_COMPARE_WINDOW_MINUTES: Final = 24 * 60

METER_TYPES: Final = (METER_MONO, METER_BI, METER_DYNAMIC, METER_EXCLUSIVE_NIGHT)

# DSO-side billing mode, orthogonal to the supplier meter. Wallonia
# users with a smart meter can opt into "impact" (Tarif Impact, set by
# CWaPE; 3 distribution rates by hour-of-day band). Outside Wallonia
# only "simple" and "bi_horaire" are meaningful; the coordinator falls
# back automatically when the DSO doesn't publish Impact rates.
CONF_DSO_TARIFF_MODE: Final = "dso_tariff_mode"
DSO_MODE_SIMPLE: Final = "simple"
DSO_MODE_BI_HORAIRE: Final = "bi_horaire"
DSO_MODE_IMPACT: Final = "impact"
DSO_TARIFF_MODES: Final = (DSO_MODE_SIMPLE, DSO_MODE_BI_HORAIRE, DSO_MODE_IMPACT)

CONF_CAPACITY_MODE: Final = "capacity_mode"
CONF_CAPACITY_PEAK_SENSOR: Final = "capacity_peak_sensor"
CONF_CAPACITY_FIXED_KW: Final = "capacity_fixed_kw"
# The uploaded Mijn Fluvius file of the options flow, never stored.
CONF_PEAK_EXPORT: Final = "peak_export"
# A Flemish meter Fluvius still reads as analog: no peak, the capacity tariff on
# the minimum peak and a higher kWh rate (snapshot_resolve.analog_meter). Off
# unless ticked, so an entry saved before it was asked bills as it did.
CONF_ANALOG_METER: Final = "analog_meter"
# The day Fluvius put a digital meter in place of the analog one, asked of a
# Flemish entry not analog once where it holds no answer, and when Edit settings
# unticks the box: the days before it bill as analog
# (snapshot_resolve.analog_meter). None once left blank, so it is not asked
# again; ticking the box drops it.
CONF_ANALOG_REPLACED: Final = "analog_meter_replaced"

# Brussels contractual connection power (kVA), used only to pick the Brugel
# OSP (Obligations de Service Public) annual-fee tier off the Sibelga card.
# Eight tiers are offered, the four at or below 13 kVA most households sit
# on and the four above them; the key is matched against the parsed OSP table.
CONF_CONNECTION_KVA_TIER: Final = "connection_kva_tier"
CONNECTION_KVA_TIER_LE1_44: Final = "le1_44"
CONNECTION_KVA_TIER_LE6: Final = "le6"
CONNECTION_KVA_TIER_LE9_6: Final = "le9_6"
CONNECTION_KVA_TIER_LE13: Final = "le13"
CONNECTION_KVA_TIER_LE18: Final = "le18"
CONNECTION_KVA_TIER_LE36: Final = "le36"
CONNECTION_KVA_TIER_LE56: Final = "le56"
CONNECTION_KVA_TIER_GT56: Final = "gt56"
CONNECTION_KVA_TIERS: Final = (
    CONNECTION_KVA_TIER_LE1_44,
    CONNECTION_KVA_TIER_LE6,
    CONNECTION_KVA_TIER_LE9_6,
    CONNECTION_KVA_TIER_LE13,
    CONNECTION_KVA_TIER_LE18,
    CONNECTION_KVA_TIER_LE36,
    CONNECTION_KVA_TIER_LE56,
    CONNECTION_KVA_TIER_GT56,
)
# Tiers above the 13 kVA line. The Sibelga distribution row bands its power
# term there too, and a 3x400 V / 25 A residential connection is 17,3 kVA, so
# a household with a heat pump or a charger sits above it.
CONNECTION_KVA_TIERS_ABOVE_13: Final = (
    CONNECTION_KVA_TIER_LE18,
    CONNECTION_KVA_TIER_LE36,
    CONNECTION_KVA_TIER_LE56,
    CONNECTION_KVA_TIER_GT56,
)
DEFAULT_CONNECTION_KVA_TIER: Final = CONNECTION_KVA_TIER_LE6

# Cumulative kWh meter sensors (HA entity_ids) for the current_year_cost sensor.
# Two ways to feed the sensor:
#   1) Direct day/night registers off the meter (4 entity_ids below).
#      Preferred when available: the bill is computed exactly from the
#      printed meter reading.
#   2) Single cumulative totals (2 entity_ids below). The coordinator
#      reads daily kWh from HA's recorder long-term statistics and, for
#      bi-hourly / SMR3 meters, recovers the day/night split per past
#      day from the recorder's hourly statistics binned via
#      is_offpeak. Useful when the user only has clamp meters /
#      inverter readings without the per-band split. Each side
#      (consumption, injection) is resolved independently; partial
#      register-pair wiring on either side is rejected.
# When both are configured, the day/night registers win.
CONF_DAY_CONSUMPTION_KWH: Final = "day_consumption_kwh"
CONF_NIGHT_CONSUMPTION_KWH: Final = "night_consumption_kwh"
CONF_DAY_INJECTION_KWH: Final = "day_injection_kwh"
CONF_NIGHT_INJECTION_KWH: Final = "night_injection_kwh"
CONF_CONSUMPTION_KWH: Final = "consumption_kwh"
CONF_INJECTION_KWH: Final = "injection_kwh"

# The six kWh entity pickers, in the order the meters step renders them, and
# every key that changes what _resolve_daily_kwh reads. One tuple because a
# seventh added to one list and not the other gives either the form or the
# memo a stale key set. It lives here rather than in either module for the
# reason the two comments used to give for copying it: flow_schemas is not a
# leaf and energy_meters must not import it, while this module imports nothing
# from the package and both already take these six names from it.
METER_SENSOR_KEYS: Final[tuple[str, ...]] = (
    CONF_DAY_CONSUMPTION_KWH,
    CONF_NIGHT_CONSUMPTION_KWH,
    CONF_DAY_INJECTION_KWH,
    CONF_NIGHT_INJECTION_KWH,
    CONF_CONSUMPTION_KWH,
    CONF_INJECTION_KWH,
)

# Solar inverter capacity in kVA. 0 means no panels (no prosumer cost).
CONF_SOLAR_KVA: Final = "solar_kva"
CONF_SOLAR_REGIME: Final = "solar_regime"
# Whether a Walloon compensation meter counts draw and injection apart (a
# double-flow or communicating meter). CWaPE then bills distribution and
# transport on the gross draws, capped at the prosumer tariff plus those
# charges on the net draws (article 81 of the 2025-2029 tariff methodology).
# Asked rather than inferred: the meter type is a fact of the connection,
# and an injection sensor in Home Assistant can come from the inverter.
CONF_DOUBLE_FLOW_METER: Final = "double_flow_meter"

# Walloon compensation regime ("compteur qui tourne a l'envers") only applies
# to installations certified before 2024-01-01 and stays valid until
# 2030-12-31 (CWaPE / EU directive transition). Newer installations are
# under the injection tariff. Flemish digital meters are SMR3 from the start.
SOLAR_REGIME_NONE: Final = "none"
SOLAR_REGIME_COMPENSATION: Final = "compensation"
SOLAR_REGIME_INJECTION: Final = "injection"
SOLAR_REGIMES: Final = (
    SOLAR_REGIME_NONE,
    SOLAR_REGIME_COMPENSATION,
    SOLAR_REGIME_INJECTION,
)

# Compare-flow only, never persisted to entry.data: the yearly volumes a
# what-if needs when the entry's own meter cannot supply them. A meter on
# the compensation regime may net injection against consumption in a
# single register, and that reading is not what the injection tariff
# bills, so the user types the two gross figures instead.
CONF_WHATIF_CONSUMPTION_KWH: Final = "whatif_consumption_kwh"
CONF_WHATIF_INJECTION_KWH: Final = "whatif_injection_kwh"

CAPACITY_MODE_SENSOR: Final = "sensor"
CAPACITY_MODE_FIXED: Final = "fixed"

# Regulated minimum monthly peak that Fluvius bills against in Flanders -
# the user's actual peak is taken as max(measured, floor) before being
# multiplied by capacity_eur_per_kw_year. fluvius.capacity_floor_kw reads it
# off Fluvius's tariff sheet; this is what it answers before any sheet has
# been read, the figure every sheet from 2023 to 2026 gives.
VREG_CAPACITY_FLOOR_KW: Final = 2.5

ENTSOE_BASE_URL: Final = "https://web-api.tp.entsoe.eu/api"
ENTSOE_BE_DOMAIN: Final = "10YBE----------2"

# Keyless day-ahead fallback for the Belgian bidding zone, used for the days
# ENTSO-E does not answer. Fraunhofer ISE's energy-charts republishes
# the cleared SDAC result; for BE the series is CC BY 4.0 from
# Bundesnetzagentur | SMARD.de, and that attribution is a licence condition,
# not a courtesy (it is carried in the README and the sensor attribution).
# Verified against Nord Pool, the NEMO that ran the auction: identical on
# every one of the 96 daily slots across four days, negative prices included.
ENERGY_CHARTS_URL: Final = "https://api.energy-charts.info/price"
ENERGY_CHARTS_BE_ZONE: Final = "BE"
# The unit its /price answer names for the prices.
ENERGY_CHARTS_UNIT: Final = "EUR / MWh"
ENERGY_CHARTS_ATTRIBUTION: Final = (
    "Day-ahead fallback: energy-charts.info, CC BY 4.0 from "
    "Bundesnetzagentur | SMARD.de"
)

# The second keyless fallback: SMARD itself, the Bundesnetzagentur's portal
# energy-charts takes the BE series from. Filter 4996 is the Belgian day-ahead
# although the path names DE. The index lists one file per week, starting
# Monday at local midnight, of [ms, EUR/MWh] pairs with null for a slot not
# published yet. Measured identical to energy-charts on every quarter-hour of
# three days. Before the 15-minute MTU the quarter-hour file repeats the
# hour's price four times, so slots before SMARD_QUARTERS_FROM are hourly.
SMARD_BE_URL: Final = "https://www.smard.de/app/chart_data/4996/DE"
SMARD_QUARTERS_FROM: Final = datetime(2025, 9, 30, 22, 0, tzinfo=UTC)
SMARD_ATTRIBUTION: Final = (
    "Day-ahead fallback: CC BY 4.0 from Bundesnetzagentur | SMARD.de"
)

# The card archive. .github/workflows/archive_cards.yml stores what every
# extractor parsed, daily, in the be_price_cards repository beside the cards
# themselves, and the month cache reads it for any month a supplier's own
# archive cannot serve: one small JSON per (supplier, contract, region,
# month). Nothing card-derived lives in this repository.
CARD_ARCHIVE_URL: Final = (
    "https://raw.githubusercontent.com/renaudallard/be_price_cards/main/"
    "electricity/cards"
)
# A row is a few kB: the largest of the 4,894 the archive held on 5 November
# 2026 was 11,6 kB, an Elegant card. One past this is refused as it streams
# rather than parsed on the event loop.
CARD_ARCHIVE_MAX_ROW_BYTES: Final = 256 * 1024
# The VAT rate the archived cards of each month agree on (vat_rates.py), read
# under the same card-archive option as the cards.
VAT_TABLE_URL: Final = (
    "https://raw.githubusercontent.com/renaudallard/be_price_cards/main/"
    "electricity/vat.json"
)
# What the integration billed each month on from the excise law, as the
# card archive read it (law_archive.py), read under the same option.
LAW_TABLE_URL: Final = (
    "https://raw.githubusercontent.com/renaudallard/be_price_cards/main/"
    "electricity/law.json"
)
# The network each regulator's sheet gave a custom entry each month, as the
# card archive read it (network_archive.py), read under the same option by an
# entry that takes its network from a sheet.
NETWORK_TABLE_URL: Final = (
    "https://raw.githubusercontent.com/renaudallard/be_price_cards/main/"
    "electricity/network.json"
)
# The three tables are small: on 6 November 2026 network.json held 78 kB,
# vat.json 8 kB and law.json 2 kB. One past this is refused as it streams
# rather than parsed on the event loop.
ARCHIVE_TABLE_MAX_BYTES: Final = 1024 * 1024
# The cap on the listings slowest to read on the event loop, most of them for
# reading each link as an address, at some 50 µs: 8 MiB took 4 to 7 s on a
# Raspberry Pi, and more where the links are short. The other listings took
# under 2 s. Measured 2027-01-02, the largest of the slow ones is Eneco's at
# 223 kB.
LISTING_MAX_BYTES: Final = 1024 * 1024
# The earliest month the archive can hold for a supplier with no archive of
# its own. A backfill only mirrors a supplier's own archive, so for those
# suppliers the archive starts at its daily captures, which began in
# September 2026, and at the few cards filed by hand before them. The walk
# keeps the bytes of a card no reader could read and retries them whenever
# the reader improves, so a month captured before it could be parsed can
# become a row later: Ecofix's August 2026 cards were captured in August and
# filed in September. Its May 2026 cards, the copies the tests read, were
# filed by hand, and with the gate at August that month was billed on the
# October card (19,04 c/kWh on Flexy where May's printed 11,81). Below this
# month the cache does not ask, since the answer would be a 404 a day for
# nothing; a month after it with no row costs that 404 once a day.
CARD_ARCHIVE_FIRST_MONTH: Final = (2026, 5)

# The month the federal "bijdrage op de energie" stopped being levied as a
# line of its own: abolished on 2026-08-01 and folded into the special
# excise, which was flattened in the same measure. A (year, month) pair like
# the constant above, compared against the DELIVERY month: the levy is law,
# not a contract term, so a July bill still owes it whatever card prices it.
FEDERAL_CONTRIBUTION_ZEROED_FROM: Final = (2026, 8)

# The month a business stopped owing the federal energy contribution: the law
# of 25 October 2026 replaced article 419, i), from 1 November 2026, and
# professional consumption owes five excise tranches and no contribution. A
# (year, month) pair compared against the DELIVERY month, as the one above is
# for a household.
PROFESSIONAL_CONTRIBUTION_ZEROED_FROM: Final = (2026, 11)

# The special excise on electricity, as the law sets it: the consolidated text
# of article 419 of the programme law of 27 December 2004 on Justel, read by
# excise_law.py. French, because the parser anchors on the French wording, and
# served in ISO-8859-1, which the page declares.
EXCISE_LAW_URL: Final = (
    "https://www.ejustice.just.fgov.be/cgi_loi/change_lg.pl"
    "?language=fr&la=F&table_name=loi&cn=2004122730"
)

# The same law as it stood before the amendment of 30 May 2026: Justel's
# archived version 70, the one whose article 419 was in force until
# 1 August 2026, as its note says. Archives are numbered in the order they
# were made, so the number keeps naming this one, and excise_law.py reads
# the days it was in force off the page, so no other copy would be billed
# outside its own.
EXCISE_LAW_ARCHIVE_URL: Final = (
    "https://www.ejustice.just.fgov.be/cgi_loi/article.pl"
    "?language=fr&lg_txt=F&cn_search=2004122730&arch=070"
)

# The Flemish energy fund per calendar year, as the Flemish government
# publishes it, read by energy_fund.py for a connection nobody is domiciled at.
ENERGY_FUND_URL: Final = (
    "https://www.vlaanderen.be/belastingen-en-begroting/vlaamse-belastingen/"
    "energieheffingen/bijdrage-energiefonds-heffing-op-afnamepunten-van-elektriciteit/"
    "tarief-van-de-bijdrage-energiefonds"
)

# Spot-price grid resolution. ENTSO-E publishes the Belgian day-ahead
# curve at 15-minute granularity since the SDAC 15-min MTU go-live
# (2025-10-01). The integration aggregates to hourly by default and keeps
# the native quarter-hour slots only for the contracts that bill per
# quarter-hour, Engie Dynamic being the first of them. Values match the
# ENTSO-E resolution tokens so the spot client can reuse them.
RESOLUTION_HOURLY: Final = "PT60M"
RESOLUTION_QUARTER: Final = "PT15M"

# Coordinator refreshes every hour for both static and dynamic contracts;
# the dynamic branch piggybacks on this tick to refresh ENTSO-E spots.
UPDATE_INTERVAL_MINUTES: Final = 60

# From the 1st to the 5th of a month a card that is missing or does not
# parse raises no Repairs card while the entry still prices on a card.
# Suppliers are often late then and change their cards then, and the daily
# live check files such a failure on its next run, so a fix can be out
# before the 6th. An entry with no card at all says why at once, since its
# sensors are unavailable. The social tariff reads a supplier's card of the
# month before for as long (providers/social.py).
MONTH_START_HOLD_DAYS: Final = 5

STORAGE_VERSION: Final = 2
# The costs store apart from it (coordinator.py, _costs_store).
COSTS_STORAGE_VERSION: Final = 1

# --- Expert custom-formula supplier ------------------------------------------
# An escape hatch for suppliers that publish no public, machine-resolvable
# tariff card (e.g. Yuso, the Mega iChoosr / Samen Overstappen groepsaankoop),
# so the normal scrape-a-card path is impossible. The user types their own
# commodity formula and all regulated DSO + tax values; the coordinator builds
# the snapshot locally from the config entry instead of fetching it. Surfaced
# last in the supplier dropdown and labelled as an expert option.
SUPPLIER_CUSTOM: Final = "custom"

# The social tariff a protected customer pays whoever supplies it, set by the
# CREG each quarter (providers/social.py). Not a market product: nobody can
# switch to it, so the comparison pages leave it out. The project's archive
# keeps it like any card, and the live check's consensus checks skip its rows.
SUPPLIER_SOCIAL: Final = "social"

# One contract per energy mode (the contract step doubles as the mode picker).
CUSTOM_CONTRACT_DYNAMIC: Final = "custom_dynamic"  # factor * live spot + base
CUSTOM_CONTRACT_MONTHLY: Final = "custom_monthly"  # factor * monthly-mean spot + base
CUSTOM_CONTRACT_FIXED: Final = "custom_fixed"  # flat manual rate
CUSTOM_CONTRACTS: Final = (
    CUSTOM_CONTRACT_DYNAMIC,
    CUSTOM_CONTRACT_MONTHLY,
    CUSTOM_CONTRACT_FIXED,
)

# Energy formula inputs (interpretation depends on the chosen contract).
CONF_CUSTOM_ENERGY_FACTOR: Final = "custom_energy_factor"
CONF_CUSTOM_ENERGY_BASE: Final = "custom_energy_base"
CONF_CUSTOM_ENERGY_QUARTER_HOURLY: Final = "custom_energy_quarter_hourly"
CONF_CUSTOM_ENERGY_SINGLE: Final = "custom_energy_single"
CONF_CUSTOM_ENERGY_PEAK: Final = "custom_energy_peak"
CONF_CUSTOM_ENERGY_OFFPEAK: Final = "custom_energy_offpeak"
CONF_CUSTOM_ENERGY_EXCLUSIVE_NIGHT: Final = "custom_energy_exclusive_night"
# The monthly-average mode's formula per meter, for a card that prints one per
# meter column; a blank box takes the energy factor or base.
CONF_CUSTOM_ENERGY_FACTOR_PEAK: Final = "custom_energy_factor_peak"
CONF_CUSTOM_ENERGY_BASE_PEAK: Final = "custom_energy_base_peak"
CONF_CUSTOM_ENERGY_FACTOR_OFFPEAK: Final = "custom_energy_factor_offpeak"
CONF_CUSTOM_ENERGY_BASE_OFFPEAK: Final = "custom_energy_base_offpeak"
CONF_CUSTOM_ENERGY_FACTOR_EXCLUSIVE_NIGHT: Final = (
    "custom_energy_factor_exclusive_night"
)
CONF_CUSTOM_ENERGY_BASE_EXCLUSIVE_NIGHT: Final = "custom_energy_base_exclusive_night"
# Opt-in for the monthly-average mode: the index is the month's mean weighted
# by Synergrid's residential load profile (a Belpex RLP), not the plain mean.
CONF_CUSTOM_ENERGY_RLP_WEIGHTED: Final = "custom_energy_rlp_weighted"
CONF_CUSTOM_YEARLY_FIXED_FEE: Final = "custom_yearly_fixed_fee"
# Who the typed card is from, or absent where the household left it blank. Read
# only to tell whether a switch changed supplier (signing_month.real_supplier).
CONF_CUSTOM_SUPPLIER: Final = "custom_supplier"

# Injection formula inputs. "current" = a flat EUR/kWh value; "formula" =
# factor/base applied against the live spot (dynamic) or the monthly mean
# (monthly-average), floored at zero when the guarantee forbids negatives.
CONF_CUSTOM_INJECTION_MODE: Final = "custom_injection_mode"
CUSTOM_INJECTION_MODE_CURRENT: Final = "current"
CUSTOM_INJECTION_MODE_FORMULA: Final = "formula"
CUSTOM_INJECTION_MODES: Final = (
    CUSTOM_INJECTION_MODE_CURRENT,
    CUSTOM_INJECTION_MODE_FORMULA,
)
CONF_CUSTOM_INJECTION_CURRENT: Final = "custom_injection_current"
CONF_CUSTOM_INJECTION_FACTOR: Final = "custom_injection_factor"
CONF_CUSTOM_INJECTION_BASE: Final = "custom_injection_base"
CONF_CUSTOM_INJECTION_FLOOR: Final = "custom_injection_floor"
# Opt-in for the monthly-average mode: weight the injection month-mean by the
# Synergrid solar production profile (SPP) instead of a plain arithmetic mean,
# matching SPP-indexed contracts. Fetched live; falls back to the plain mean.
CONF_CUSTOM_INJECTION_SPP_WEIGHTED: Final = "custom_injection_spp_weighted"

# Regulated DSO network overlay, entered by hand (region/meter-relevant fields
# only; all but distribution_single default to 0.0). Maps onto DsoOverlay.
CONF_CUSTOM_DSO_DISTRIBUTION_SINGLE: Final = "custom_dso_distribution_single"
CONF_CUSTOM_DSO_DISTRIBUTION_PEAK: Final = "custom_dso_distribution_peak"
CONF_CUSTOM_DSO_DISTRIBUTION_OFFPEAK: Final = "custom_dso_distribution_offpeak"
CONF_CUSTOM_DSO_DISTRIBUTION_EXCLUSIVE_NIGHT: Final = (
    "custom_dso_distribution_exclusive_night"
)
CONF_CUSTOM_DSO_TRANSPORT: Final = "custom_dso_transport"
# Flanders only: take the network rates off Fluvius's sheet for the entry's
# area and each delivery year, the figures typed standing in until one is read.
CONF_CUSTOM_DSO_FROM_FLUVIUS: Final = "custom_dso_from_fluvius"
# Brussels only: the same off Brugel's yearly sheet for Sibelga.
CONF_CUSTOM_DSO_FROM_BRUGEL: Final = "custom_dso_from_brugel"
# Wallonia only: the same off the CWaPE's approved grid for the operator.
CONF_CUSTOM_DSO_FROM_CWAPE: Final = "custom_dso_from_cwape"
CONF_CUSTOM_DSO_DATA_MANAGEMENT_PER_YEAR: Final = "custom_dso_data_management_per_year"
CONF_CUSTOM_DSO_CAPACITY_EUR_PER_KW_YEAR: Final = "custom_dso_capacity_eur_per_kw_year"
CONF_CUSTOM_DSO_PROSUMER_EUR_PER_KVA_YEAR: Final = (
    "custom_dso_prosumer_eur_per_kva_year"
)
CONF_CUSTOM_DSO_DISTRIBUTION_PIC: Final = "custom_dso_distribution_pic"
CONF_CUSTOM_DSO_DISTRIBUTION_MEDIUM: Final = "custom_dso_distribution_medium"
CONF_CUSTOM_DSO_DISTRIBUTION_ECO: Final = "custom_dso_distribution_eco"
CONF_CUSTOM_DSO_BRUSSELS_OSP: Final = "custom_dso_brussels_osp"

# Regulated taxes/levies overlay, entered by hand. Maps onto TaxOverlay; the
# single regional-renewables field fills the region's slot at build time.
CONF_CUSTOM_TAX_FEDERAL_EXCISE: Final = "custom_tax_federal_excise"
CONF_CUSTOM_TAX_ENERGY_CONTRIBUTION: Final = "custom_tax_energy_contribution"
CONF_CUSTOM_TAX_REGIONAL_RENEWABLES: Final = "custom_tax_regional_renewables"
CONF_CUSTOM_TAX_REGION_CONNECTION_FEE: Final = "custom_tax_region_connection_fee"
CONF_CUSTOM_TAX_ENERGY_FUND_PER_MONTH: Final = "custom_tax_energy_fund_per_month"
# VAT rate the pricing engine grosses up per component (energy/network/taxes;
# injection stays exempt). Defaults to the month's residential rate
# (vat_rates.residential_vat) so users type the excl-VAT coefficients printed
# on their tariff sheet verbatim.
CONF_CUSTOM_VAT_RATE: Final = "custom_vat_rate"
# A business on the custom supplier: the federal excise and energy contribution
# it typed are the professional scheme's and are billed as typed, where a
# residential entry's are corrected to the law's residential figures.
CONF_CUSTOM_PROFESSIONAL: Final = "custom_professional"
