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

"""How much a household draws and feeds in over a year.

A yearly volume decides rates as well as bills: the excise band, the network
ceiling, a card's volume tranche and a first-year credit. Every path reads it
here, so one card is never priced against two different households. Split out of
``snapshot_resolve.py``, which resolves a card against it.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_SOLAR_REGIME,
    DEFAULT_ANNUAL_CONSUMPTION_KWH,
    SOLAR_REGIME_COMPENSATION,
    SOLAR_REGIME_INJECTION,
)

# Where a compare-page proxy (``compare_inputs._quote_entry``) freezes the
# household's measured yearly export. The proxy carries no coordinator, and no
# key the user can type holds the figure, so it gets one of its own.
QUOTED_ANNUAL_INJECTION_KWH = "quoted_annual_injection_kwh"
# And the export its meter nets off the draw, on the compensation regime.
QUOTED_ANNUAL_NETTED_KWH = "quoted_annual_netted_kwh"


def entry_annual_kwh(entry: ConfigEntry, coordinator: Any = None) -> float:
    """How much this household uses in a year, in kWh. One answer for every leg.

    Three legs resolve against a yearly volume: the degressive excise band,
    the Flemish network ceiling and EnergyVision's volume tranche, and they
    have to agree, or one card is priced against two different households.

    Four answers in order, and the order is the point:

    1. a FULL YEAR of meter, which beats anything stated;
    2. the volume typed on the entry, which only a professional card asks for;
    3. a shorter measurement scaled up to a year (90 days at least);
    4. the 3.500 kWh household default.

    The metered figure comes first because the typed one barely exists: the
    config flow asks for a yearly volume on a PROFESSIONAL card only, and drops
    the key again on a residential one, so every residential entry fell through
    to the default whatever it really used. On a plain card that is harmless
    (the excise has been flat since August 2026 and the ceiling only binds on a
    very low-volume connection), but a volume-tiered card splits its tranche
    against it: measured on the September GS1800V card at August's index, a
    6.000 kWh household was billed 88 EUR/year under its own card and a 2.000
    kWh one 53 EUR over it.

    A typed volume sits ABOVE the scaled band rather than below it, which is
    the one place a business notices. Its card bands the excise, and a
    seasonally uncorrected extrapolation of a winter quarter can cross a band:
    a 30.000 kWh entry whose 90 days scale to 52.000 crosses the 50.000 one and
    pays about 19 EUR a year less excise than the figure it actually stated. A
    full year of meter still wins, because that is a measurement of the year
    the excise is billed on rather than an estimate of it.

    The coordinator measures it once a day through ``_annual_volume``, the same
    read the compare page quotes its rows from, so the price here and the
    ranking beside it are built on one volume. Read off the entry the way the
    RLP and SPP profiles are (``_coordinator_rlp_weights``), which is what
    keeps the compare page's read-only entry proxy working: it carries no
    coordinator, so a what-if falls back to the typed figure and then to the
    default exactly as before.

    ``coordinator`` is for the coordinator resolving its OWN card, and dates
    from when setup assigned ``entry.runtime_data`` only after the first
    refresh had returned: during that refresh the entry could not lead here,
    so the first tick resolved a volume-tiered card against the household
    default while believing it had used the measurement, and nothing
    re-resolved it until the trailing-year figure next moved. Setup now
    assigns the attribute before the first refresh, which is what lets the
    month rows, the cohort card and the network ceiling, all of which arrive
    here through the entry alone, see the measurement on that tick too.
    """
    if coordinator is None:
        coordinator = getattr(entry, "runtime_data", None)
    measured = getattr(coordinator, "_annual_kwh", None)
    if measured and getattr(coordinator, "_annual_kwh_full_year", False):
        return float(measured)
    typed = entry.data.get(CONF_ANNUAL_CONSUMPTION_KWH)
    if typed:
        try:
            return float(typed)
        except (TypeError, ValueError):
            pass
    if measured:
        return float(measured)
    return float(DEFAULT_ANNUAL_CONSUMPTION_KWH)


def measured_export_kwh(entry: ConfigEntry, coordinator: Any = None) -> float | None:
    """The full trailing year the coordinator read off the feed-in meter, sold
    or netted alike; None short of a year of it, or without a coordinator."""
    if coordinator is None:
        coordinator = getattr(entry, "runtime_data", None)
    measured: float | None = getattr(coordinator, "_annual_injection_kwh", None)
    return measured


def entry_annual_injection_kwh(entry: ConfigEntry, coordinator: Any = None) -> float:
    """How much this household SELLS back in a year, in kWh, or 0.0.

    What a first-year feed-in bonus multiplies (Mega's "bonus ... pour votre
    injection sur le reseau de distribution pour votre premiere annee de
    souscription"). Only the injection regime sells its export; under
    compensation it nets against the draw and there is no feed-in price for a
    bonus to add to, and without solar there is nothing to sell.

    A FULL trailing year of meter or nothing, the rule the projection already
    holds its feed-in to: PV is too seasonal for a shorter window scaled by a
    day count, and no typed figure or default exists for the export, so an
    entry without a year of it is credited no bonus rather than a guess.
    Measured once a day by the coordinator, beside the consumption volume.
    A compare-page proxy has no coordinator and reads the figure its real
    entry answered, frozen under :data:`QUOTED_ANNUAL_INJECTION_KWH`.
    """
    if entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_INJECTION:
        return 0.0
    measured = measured_export_kwh(entry, coordinator)
    if measured is None:
        measured = entry.data.get(QUOTED_ANNUAL_INJECTION_KWH)
    return float(measured) if measured else 0.0


def entry_annual_netted_kwh(entry: ConfigEntry, coordinator: Any = None) -> float:
    """How much of a year's draw the household is not billed, in kWh, or 0.0.

    Under compensation the export nets against the draw and only the rest is
    invoiced, so that rest is what a card's volume tranche is filled with:
    EnergyVision counts "1 800 kWh factures a ce tarif fixe". Shared out over
    the gross draw, the block of a home drawing 3.500 and feeding in 2.000 kWh
    covered half of the 1.500 it is billed instead of all of them, 31 to 69 EUR
    a year too much. The same full year of meter or nothing as the export sold.
    """
    if entry.data.get(CONF_SOLAR_REGIME) != SOLAR_REGIME_COMPENSATION:
        return 0.0
    measured = measured_export_kwh(entry, coordinator)
    if measured is None:
        measured = entry.data.get(QUOTED_ANNUAL_NETTED_KWH)
    return float(measured) if measured else 0.0
