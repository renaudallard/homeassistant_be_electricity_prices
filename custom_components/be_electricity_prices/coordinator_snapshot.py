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

"""The snapshot state machine: fetch, freshness, and the shared cache.

Split out of coordinator.py. Owns when a snapshot is refetched, when a
sibling entry's fetch can be adopted instead, and what counts as fresh,
a probe key match where the supplier offers one, a TTL otherwise."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .annual_volume import entry_annual_kwh, entry_annual_netted_kwh
from .brugel import cached_power_term
from .const import (
    CONF_CONTRACT,
    CONF_DSO,
    CONF_REGION,
    CONF_SUPPLIER,
    MONTH_START_HOLD_DAYS,
)
from .energy_fund import non_residential_fund
from .excise_law import protected_excise, standard_excise
from .fluvius import cached_network_ceiling
from .month_registers import RegisterSource, register_stamp
from .providers import get as get_extractor
from .providers._pdf import is_missing_card_error, is_transient_fetch_error
from .providers._rates import Contract
from .providers._validity import card_valid_until
from .providers.base import CardNotReadableError, ExtractorError, SupplierSnapshot
from .providers.custom import build_snapshot as build_custom_snapshot
from .snapshot_codec import (
    _DEGRADED_MIN_SCHEMA_VERSION,
    _SNAPSHOT_SCHEMA_VERSION,
    _snapshot_from_dict,
)
from .snapshot_month_rows import file_held_card
from .snapshot_months import ArchivedCard, _archive_allowed
from .snapshot_resolve import _resolve_snapshot, entry_analog_surcharge, sheet_network
from .snapshot_stand_ins import (
    card_for_unreadable_month,
    card_of_last_month_sold,
    month_after,
    month_before,
    newest_archived_card,
)
from .snapshot_store import (
    SNAPSHOT_REFRESH_HOURS,
    _shared_failed_fetches,
    _SharedSnapshot,
    failure_since,
    fetch_shared,
    iso_month,
)
from .vat_rates import residential_vat, standard_vat

# A single failed fetch is almost always a transient CDN timeout that the
# next hourly tick recovers. Raising the user-facing "extractor failed"
# repair issue on the very first failure produced false alarms that wrongly
# told the user the supplier had changed its tariff layout. Only raise the
# issue once a failure has survived this many consecutive fetch attempts.
# The shared negative-fetch row carries the running count and it resets the
# moment a fetch succeeds; the 7-day snapshot_stale issue stays the backstop
# for a breakage that outlives every threshold.
_EXTRACTOR_ISSUE_THRESHOLD = 2

# How long the supplier must have left the card held unconfirmed before the
# archive is asked for a better copy of it, in hours. A supplier may put a
# month's card up again, and the archive, which reads each once a day, has
# that one by then.
_ARCHIVE_CAUGHT_UP_HOURS = 48


_LOGGER = logging.getLogger(__name__)


def _vat_now() -> tuple[float, float]:
    """The residential and standard rates the running month resolves at: the
    VAT table is refreshed on the tick and a month can change rate, so the
    card resolved before either is resolved again."""
    today = dt_util.now().date()
    return residential_vat(today), standard_vat(today)


def _excise_now() -> tuple[float | None, float | None]:
    """The household and the protected customer's excise the law sets for
    the running month, ``None`` before the law has been read: the table is
    refreshed on the tick, after a card restored from the store was resolved
    without it."""
    today = dt_util.now().date()
    return standard_excise(today), protected_excise(today)


def _month_now() -> tuple[int, int]:
    """The running (year, month), which the resolver dates the VREG ceiling
    and the federal contribution by."""
    today = dt_util.now().date()
    return today.year, today.month


def _ends(
    card: SupplierSnapshot, other: SupplierSnapshot
) -> tuple[date | None, date | None]:
    """The day each of two cards ends, by the date it states or else the
    month its title names (``card_valid_until``). Ecopower's say neither and
    go by their titles, "2026-11" (``iso_month``), and ``None`` is a card that
    cannot be dated beside the other."""
    one, two = (
        card_valid_until(c.valid_until, c.publication_label) for c in (card, other)
    )
    if one is None and two is None:
        one, two = (iso_month(c.publication_label) for c in (card, other))
    return one, two


def _newer_card(
    archived: ArchivedCard, held: SupplierSnapshot, schema: int, read_on: str
) -> bool:
    """Whether the archive's card takes the place of ``held``, which the
    parser of ``schema`` read and the supplier last confirmed on the day
    ``read_on`` (``_SnapshotMixin._card_read_on``). It does when it ends
    later. One that ends the same day does when a newer parser read it, or
    when it is another edition the archive filed on a later day: Bolt's Plenty
    of November 2026 came out on the 2nd with a yearly fee of 11,88 EUR and
    again on the 3rd with 47,88. A card that cannot be dated is not taken over
    one held, nor another over it."""
    mine, theirs = _ends(archived.snapshot, held)
    if mine is None or theirs is None:
        return False
    again = archived.seen_on > read_on and archived.snapshot != held
    return (mine, archived.schema_version, again) > (theirs, schema, False)


class _SnapshotMixin:
    """Mixed into BePricesCoordinator."""

    # Entry-owned state, declared as BARE annotations with no value. A valued
    # class attribute would change hasattr() and instance-dict behaviour;
    # __init__ in the concrete class is what actually creates these.
    entry: ConfigEntry
    _session: aiohttp.ClientSession
    _force_refresh: bool
    _store: Any
    _unloaded: bool
    _snapshot: SupplierSnapshot | None
    _snapshot_raw: SupplierSnapshot | None
    _annual_kwh: float | None
    _annual_kwh_full_year: bool
    _annual_kwh_day: date | None
    _annual_injection_kwh: float | None
    _meter_results_inputs: str | None
    _register_pair_fault: str
    _register_pair_covered: bool
    _snapshot_annual_kwh: float | None
    _snapshot_netted_kwh: float | None
    _snapshot_power_term: tuple[float, float] | None
    _snapshot_ceiling: float | None
    _snapshot_analog: float | None
    _snapshot_network: dict[str, float | None]
    _snapshot_vat: tuple[float, float]
    _snapshot_excise: tuple[float | None, float | None]
    _snapshot_energy_fund: float | None
    _snapshot_month: tuple[int, int] | None
    _snapshot_registers: RegisterSource | None
    _snapshot_fetched_at: datetime | None
    _snapshot_read_on: str | None
    _filed_card: tuple[str, SupplierSnapshot] | None
    _snapshot_probe_key: str | None
    _snapshot_schema_version: int
    _stale_snapshot: dict[str, Any] | None
    _card_unreadable: bool
    _archive_asked: bool
    _card_fetched: bool
    _card_read_by_ocr: bool
    _last_error: str | None
    _supplier_tuple: tuple[str, str, str]

    if TYPE_CHECKING:
        # Provided by DataUpdateCoordinator and the sibling mixins. Declared
        # for the type checker rather than inherited, so each mixin is checked
        # on its own and BePricesCoordinator's bases say how they compose. The
        # one mixin composed anywhere else is the profiles mixin, which the
        # spots mixin extends.
        hass: HomeAssistant

        def _supply_ended(self) -> bool: ...
        def _snapshot_overdue(
            self, unread_hours: int = ..., ended_days: int = ...
        ) -> bool: ...
        def _entry_contract(self) -> Contract | None: ...
        def _sync_issue(self, key: str, active: bool, **more: Any) -> None: ...
        def _sync_extractor_issue(
            self,
            message: str | None,
            *,
            transient: bool = False,
            unreadable: bool = False,
            missing: bool = False,
        ) -> None: ...
        def _sync_deprecated_supplier_issue(self) -> None: ...
        def _sync_card_read_by_ocr_issue(self, active: bool) -> None: ...

    def _refresh_custom_snapshot(self) -> None:
        """Build the snapshot locally for the expert custom supplier.

        There is no card to fetch: the user typed the formula and all
        regulated values, so we assemble the snapshot from the config entry
        every tick. Always fresh (no probe / TTL), so it never goes stale.
        """
        self._set_snapshot(
            build_custom_snapshot(
                self.entry.data,
                self.entry.data.get(CONF_REGION, ""),
                self.entry.data.get(CONF_DSO, ""),
            )
        )
        self._snapshot_fetched_at = dt_util.utcnow()
        self._last_error = ""
        # The user's own figures, never a reading of a picture of a card: an
        # entry moved here from a supplier whose card was one keeps the
        # notice through the reload otherwise.
        self._card_read_by_ocr = False
        self._sync_card_read_by_ocr_issue(False)

    def _shared_key(self) -> tuple[str, str, str]:
        return (
            self.entry.data[CONF_SUPPLIER],
            self.entry.data[CONF_CONTRACT],
            self.entry.data[CONF_REGION],
        )

    def _reresolve_snapshot(self) -> None:
        """Re-apply the site facts to the card already in hand, if they moved.

        ``_set_snapshot`` resolves against the yearly volume known when it
        ran, and a card restored from the store is resolved before the first
        measurement exists. Nothing calls ``_set_snapshot`` again until the
        supplier publishes, so without this an entry kept the split it booted
        with for up to a month.

        Compared against what the resolver would use NOW, and stamped with
        what it actually used, both through the same ``entry_annual_kwh``
        call. The stamp used to be the raw measurement while the resolver read
        the figure through ``entry.runtime_data``, which setup assigned only
        after the first refresh at the time, so the card was split against the
        household default under a stamp saying the measurement had been
        applied, and this method saw nothing to redo until the trailing-year
        figure next moved. Identity while the resolved figures have not
        moved, which is every tick but the first of a day one of them changed
        on.

        More than one input. Brugel's Brussels power term is fetched on the
        tick and cached in a module global, so it is absent after every
        restart: ``async_load_persistent`` resolves the stored card before the
        first refresh can fill it, correctly leaving the term out, and no later
        tick puts it back, because the arm that keeps a card it already has
        resolves nothing and this method asked only about the volume. A
        Brussels entry therefore billed 50,07 EUR a year less until the yearly
        volume next moved, and one with no meter configured never healed at
        all. The excise the law sets is the same case on the first start
        after an upgrade, when no store holds the law yet: the stored card is
        resolved on its own printed excise, and only this puts the law's
        back once the tick has read it, and so is the VREG ceiling, read off
        Fluvius's sheet on the tick like Brugel's term, and an analog meter's
        kWh rate off its area's sheet, and a network sheet a withdrawn product
        bills past its card's year: a Walloon one is held by no store, so it
        is read after every restart. The month is the last input: the
        resolver reads the ceiling of the year it runs in, so a December card
        held into January kept the ceiling of a year that had ended. Every
        input is stamped, and any of them moving re-resolves. So is the
        day-ahead a Bolt variable card is rebuilt on for the running month
        (``month_registers.register_stamp``), which grows every day.
        """
        if self._snapshot_raw is None:
            return
        annual_kwh = entry_annual_kwh(self.entry, self)
        netted_kwh = entry_annual_netted_kwh(self.entry, self)
        power_term = cached_power_term(dt_util.now().year)
        ceiling = cached_network_ceiling(dt_util.now().year)
        analog = entry_analog_surcharge(self.entry, dt_util.now().year)
        network = sheet_network(
            self.entry.data, dt_util.now().date(), self._snapshot_raw
        )
        vat = _vat_now()
        excise = _excise_now()
        fund = non_residential_fund(dt_util.now().year)
        month = _month_now()
        registers = register_stamp(self)
        if (
            self._snapshot_annual_kwh == annual_kwh
            and self._snapshot_netted_kwh == netted_kwh
            and self._snapshot_power_term == power_term
            and self._snapshot_ceiling == ceiling
            and self._snapshot_analog == analog
            and self._snapshot_network == network
            and self._snapshot_vat == vat
            and self._snapshot_excise == excise
            and self._snapshot_energy_fund == fund
            and self._snapshot_month == month
            and self._snapshot_registers == registers
        ):
            return
        self._snapshot = _resolve_snapshot(
            self.entry,
            self._snapshot_raw,
            annual_kwh=annual_kwh,
            netted_kwh=netted_kwh,
        )
        self._snapshot_annual_kwh = annual_kwh
        self._snapshot_netted_kwh = netted_kwh
        self._snapshot_power_term = power_term
        self._snapshot_ceiling = ceiling
        self._snapshot_analog = analog
        self._snapshot_network = network
        self._snapshot_vat = vat
        self._snapshot_excise = excise
        self._snapshot_energy_fund = fund
        self._snapshot_month = month
        self._snapshot_registers = registers

    def _set_snapshot(self, snap: SupplierSnapshot | None) -> None:
        """Keep the card as parsed and resolve this entry's VAT preference.

        Every path that produces a snapshot - a fetch, a sibling's shared
        copy, the persisted cache, the custom-formula build - lands here,
        so the VAT choice is applied exactly once and never leaks into
        what other entries on the same tuple see.
        """
        self._snapshot_raw = snap
        # The volume is resolved HERE and handed down, not read back through
        # entry.runtime_data inside _resolve_snapshot. Home Assistant assigned
        # runtime_data only after the first refresh returned at the time, so on
        # that tick the resolver could not see the measurement, resolved the
        # tranche against the household default, and the stamp below then
        # claimed the measured figure had been used, which is exactly what
        # stopped _reresolve_snapshot from ever correcting it.
        #
        # Past tense, like the docstring above says it: that is the defect this
        # shape was written for, not a rule about what the current core does.
        # Resolving here and handing the figure down is right whatever the core
        # does with runtime_data, because it is the only way the stamp can
        # record what the resolver actually used.
        annual_kwh = entry_annual_kwh(self.entry, self)
        netted_kwh = entry_annual_netted_kwh(self.entry, self)
        self._snapshot = (
            None
            if snap is None
            else _resolve_snapshot(
                self.entry, snap, annual_kwh=annual_kwh, netted_kwh=netted_kwh
            )
        )
        self._snapshot_annual_kwh = annual_kwh
        self._snapshot_netted_kwh = netted_kwh
        self._snapshot_power_term = cached_power_term(dt_util.now().year)
        self._snapshot_ceiling = cached_network_ceiling(dt_util.now().year)
        self._snapshot_analog = entry_analog_surcharge(self.entry, dt_util.now().year)
        self._snapshot_network = sheet_network(
            self.entry.data, dt_util.now().date(), snap
        )
        self._snapshot_vat = _vat_now()
        self._snapshot_excise = _excise_now()
        self._snapshot_energy_fund = non_residential_fund(dt_util.now().year)
        self._snapshot_month = _month_now()
        self._snapshot_registers = register_stamp(self)
        # What _save_persistent stamps: the running schema, for every card the
        # running extractor parsed. The replayed blob and an archive row an
        # older parser read are stamped their own afterwards; without the reset
        # an entry that had replayed once would keep writing v16 even after its
        # supplier went back to publishing text, and its cache would be
        # rejected on every boot from then on.
        self._snapshot_schema_version = _SNAPSHOT_SCHEMA_VERSION
        # Confirmed by its supplier when it was fetched, unless a caller says
        # otherwise (_card_read_on).
        self._snapshot_read_on = None
        # A snapshot in hand supersedes the blob the schema gate rejected, so a
        # healthy entry that upgraded across a bump does not carry it for the
        # life of the coordinator. async_load_persistent assigns
        # _stale_snapshot after its own _set_snapshot(None), so the load path
        # still keeps what it rejected.
        self._stale_snapshot = None

    def _restore_origin(self, blob: dict[str, Any]) -> None:
        """Take back from a stored blob what says where its card came from:
        the OCR marker, with its notice, and the day its supplier last
        confirmed it, where that is not the day it is dated.

        Shared by the load path and the degraded replay, so a blob served
        either way says where its figures came from, is written back with
        the marker still on it, and is not offered as the entry's own row.
        The replay restored the timestamp, the probe key and the schema
        version and left the marker behind, so an Ecofix entry restarted on a
        bumped schema served the picture's figures as a text card for a tick
        and saved the blob without the marker.
        """
        read_on = blob.get("_read_on")
        self._snapshot_read_on = read_on if isinstance(read_on, str) else None
        self._card_read_by_ocr = blob.get("_read_by_ocr") is True
        if self._card_read_by_ocr:
            self._sync_card_read_by_ocr_issue(True)

    def _replay_stale_snapshot(self, reason: str, *, refetch: bool = False) -> None:
        """Serve the blob the schema gate rejected, because nothing replaced it.

        Reached when no fetch is left to heal with: the card downloaded fine
        and carries no text layer, which no amount of parser work can read,
        or the supplier has left the market and its final card is the last
        it will ever publish. Either way the choice is this months-old card
        or no prices at all. The gate is right in every other case and
        stays: it is how a parser fix reaches a cached user. ``reason`` is
        the clause the log line hangs on the supplier's name.

        Also reached, with ``refetch``, when a fetch fails for an entry left
        with no card. An upgrade across a schema bump drops the stored card
        and counts on the next fetch, and a card the parser cannot read that
        day made that every entity unavailable: TotalEnergies served its
        Dutch myComfort card at the French address in October 2026. The
        replayed card then leaves its probe key behind, and a card with no
        probe key is not offered back as the entry's own row
        (``_maybe_refresh_snapshot``), so the next refresh past the failure
        backoff asks the supplier again, with a probe or without, and a
        readable card still replaces it.

        Refused below ``_DEGRADED_MIN_SCHEMA_VERSION``, where the stored fields
        do not mean what they say any more. Above it the replayed card is
        stale, not misread: it keeps the timestamp it was fetched at, so
        snapshot_age reads honestly and the 7-day stale card fires on its own,
        and it is written back under its own schema version so a later parser
        fix can still invalidate it.
        """
        blob = self._stale_snapshot
        if blob is None:
            return
        try:
            snap = _snapshot_from_dict(
                blob, min_schema_version=_DEGRADED_MIN_SCHEMA_VERSION
            )
            fetched_at = datetime.fromisoformat(blob["_cached_at"])
        except (KeyError, ValueError, TypeError) as err:
            _LOGGER.warning(
                "cannot replay the cached snapshot for %s: %s",
                self.entry.entry_id,
                err,
            )
            self._stale_snapshot = None
            return
        self._set_snapshot(snap)
        self._snapshot_fetched_at = fetched_at
        cached_probe = blob.get("_probe_key")
        self._snapshot_probe_key = (
            cached_probe if isinstance(cached_probe, str) and not refetch else None
        )
        self._snapshot_schema_version = int(blob.get("_schema_version", 1))
        self._restore_origin(blob)
        _LOGGER.warning(
            "%s %s; serving the cached card of %s (schema v%d) rather than "
            "no prices at all",
            self.entry.data.get(CONF_SUPPLIER),
            reason,
            fetched_at.date().isoformat(),
            self._snapshot_schema_version,
        )

    async def _maybe_refresh_snapshot(self) -> None:
        """Refresh the card from the supplier, then from the card archive if
        what is held has ended or the supplier has left it unconfirmed.

        A supplier that keeps serving last month's card, or cannot be read
        for two days, leaves a card in hand that may be out of date, and the
        archive walks every supplier daily: its newest row stands in when it
        is a better one than the card held (``_newer_card``), whether or not
        the fetch failed.

        The card in hand is filed under its month once that is over, before
        the next one takes its place, and so is one the supplier corrects late.
        """
        self._archive_asked = False
        self._card_fetched = False
        held = self._snapshot_raw, self._card_read_on()
        self._file_ended_card(*held)
        await self._refresh_from_supplier()
        # Midnight may have passed since.
        self._file_ended_card(*held)
        self._file_ended_card(self._snapshot_raw, self._card_read_on())
        if (
            not self._archive_asked
            and self._snapshot is not None
            and self._snapshot_overdue(_ARCHIVE_CAUGHT_UP_HOURS, 0)
        ):
            await self._serve_archived_card(
                self._last_error or "it still serves a card that has ended"
            )

    def _file_ended_card(self, card: SupplierSnapshot | None, read_on: str) -> None:
        """File ``card`` as its month's own once that month is over.

        A supplier with no past cards serves it no more once the next is up,
        and with the archive switched off a contract signed on it moved to the
        next month's formula. With it on, the archive has the card.

        The month is the one the card ends in, or for a card that names none
        the last it was in force in. Ecopower's name the month their index
        settled instead, and its site keeps them. Only a card the supplier gave
        this entry, never the archive's stand-in or its reading of an image.
        """
        if (
            card is None
            or not read_on
            or _archive_allowed(self.entry)
            or self._shared_key() != self._supplier_tuple
        ):
            return
        ends = card_valid_until(card.valid_until, card.publication_label)
        if ends is None and iso_month(card.publication_label) is not None:
            return
        month = read_on[:7] if ends is None else f"{ends:%Y-%m}"
        filed = self._filed_card
        if month >= f"{dt_util.now():%Y-%m}" or filed == (month, card):
            return
        file_held_card(
            self.hass,
            (*self._supplier_tuple, month),
            card,
            read_on,
            corrected=filed is not None and filed[0] == month,
        )
        self._filed_card = (month, card)

    async def _refresh_from_supplier(self) -> None:
        """Run a cheap probe; only refetch the full PDF when it says so.

        Two paths depending on what the supplier exposes:

          * **Probe available**: call ``extractor.probe`` (HEAD or small
            listing GET). If the returned key matches what we last saved,
            the snapshot is still valid; just stamp ``_snapshot_fetched_at``
            and return. If the key changed, fall through to a real fetch.

          * **No probe**: fall back to the time-based TTL, refetching
            when the snapshot is older than ``SNAPSHOT_REFRESH_HOURS`` (24h)
            or the card's validity, or the month its title names, has
            passed. energie.be, Engie, Luminus, Dots Energy and the social
            tariff take this path, and so do Mega's professional cards and
            EnergyVision's Brussels cards, whose probe has no key to give.
            DATS 24 never gets here: its withdrawn product's probe gives a
            key that never changes.

        The shared (supplier, contract, region) cache short-circuits the
        same way: a probe-key match against a sibling coordinator's
        snapshot adopts it without doing any work.
        """
        # A card replayed from the blob the schema gate refused was read by
        # an older parser. It stands only on its probe key, never on age: on
        # age a supplier with no probe kept it for the rest of the day from
        # its original fetch although the supplier answered again.
        replayed = self._snapshot_schema_version < _SNAPSHOT_SCHEMA_VERSION
        # Cleared per attempt, not per supplier, for the same reason
        # CardNotReadableError is raised per download: a supplier that goes
        # back to publishing text has to stop being unreadable on its own.
        self._card_unreadable = False
        if self._supply_ended():
            # The supplier has left the market: its final card stays up and
            # stays stale for good, and asking for it every hour only logged
            # two warnings per tick against a card that is gone. Keep serving
            # what is held; the year-to-date still reads the archive through
            # fetch_for_month, which is not this path.
            #
            # Held, or refused by the schema gate on load. With no fetch left
            # to heal with, the refused blob is replayed the way an unreadable
            # card's is: after a bump the final card is this or nothing, and
            # without it a DATS 24 entry lost every entity on the first
            # restart after v60, asked nobody and sat in SETUP_RETRY for good.
            if self._snapshot is None:
                self._replay_stale_snapshot("has left the market")
            return
        result = await fetch_shared(
            self.hass,
            self._session,
            get_extractor(self.entry.data[CONF_SUPPLIER]),
            self.entry.data[CONF_CONTRACT],
            self.entry.data[CONF_REGION],
            supplier=self.entry.data[CONF_SUPPLIER],
            # Our own row is offered as a cache entry of equal standing, so the
            # freshness rule lives in one place instead of here as well. Built
            # from _snapshot_raw, never _snapshot: the resolved copy carries
            # this entry's VAT preference, and seeding the shared cache from it
            # would mis-price every sibling on the tuple.
            local=(
                _SharedSnapshot(
                    snapshot=self._snapshot_raw,
                    fetched_at=self._snapshot_fetched_at,
                    probe_key=self._snapshot_probe_key,
                )
                if self._snapshot_raw is not None
                and self._snapshot_fetched_at is not None
                # An OCR reading is served, never offered: it is the
                # archive's fallback rather than a card this entry fetched,
                # so the tick asks the supplier again in case readable cards
                # came back, and no sibling adopts a picture's figures as a
                # text card. Offered, a probe-less supplier kept it for the
                # whole TTL and its siblings took it with the notice cleared.
                and not self._card_read_by_ocr
                and not (replayed and self._snapshot_probe_key is None)
                # Settings saved since this coordinator started name another
                # contract, until the reload they cause: its card is not one.
                and self._shared_key() == self._supplier_tuple
                else None
            ),
            local_is_stale=replayed,
            force=self._force_refresh,
        )

        # A TTL match says the row has not expired, not that the supplier is
        # reachable, so a fetch that failed since the row was read still
        # stands: clearing it took its Repairs card down while it held. Any
        # other message is one a failed tick left, a key ENTSO-E refused for
        # one, and the step that raised it says so again if it still fails.
        failure = None
        if (
            result.row is not None
            and result.source != "fetch"
            and not result.probe_confirmed
        ):
            failure = failure_since(self.hass, self._shared_key(), result.row)

        if result.source == "local" and result.row is not None:
            # Our own row stood. Nothing to re-resolve: the snapshot already IS
            # this entry's, and putting it back through _set_snapshot would
            # resolve VAT a second time on every quiet tick. Only the clock
            # moves, and only when a probe actually answered: stamping it on
            # a TTL match would push the expiry out every tick and the supplier
            # would never be re-fetched at all.
            self._snapshot_fetched_at = result.row.fetched_at
            self._last_error = failure or ""
            if result.probe_confirmed:
                self._snapshot_read_on = None
                _shared_failed_fetches(self.hass).pop(self._shared_key(), None)
            return

        if result.row is not None:
            behind = self._supplier_is_behind(result.row.snapshot)
            if behind:
                self._snapshot_read_on = self._card_read_on()
                self._snapshot_fetched_at = dt_util.utcnow() - timedelta(
                    hours=SNAPSHOT_REFRESH_HOURS
                )
            else:
                self._set_snapshot(result.row.snapshot)
                self._snapshot_fetched_at = result.row.fetched_at
                self._snapshot_probe_key = result.row.probe_key
            self._last_error = failure or ""
            # A card with a text layer came in, ours or a sibling's, so the
            # notice that the prices were read off a picture of the card no
            # longer holds. This is the one arm a readable card lands on,
            # which is why the reset lives here and nowhere else.
            if not behind:
                self._card_read_by_ocr = False
                self._sync_card_read_by_ocr_issue(False)
            # No pop here. A successful fetch already clears the negative row
            # inside fetch_shared, and the ADOPT arm must not: adopting a
            # sibling's card says nothing about whether the supplier answered
            # us, so resetting the consecutive-failure counter there delays
            # the "could not reach the supplier" card, or suppresses it while
            # a quiet sibling keeps re-adopting. A row fetched since clears
            # _last_error all the same: that fetch popped the negative row.
            if result.source == "fetch":
                # Only a real fetch satisfies a forced refresh, and only a real
                # fetch clears the extractor issue.
                self._force_refresh = False
                self._card_fetched = True
                self._sync_extractor_issue(None)
            if behind:
                await self._serve_archived_card("it still serves a card that has ended")
            return

        # Failed here, or at a sibling moments ago (``backoff``). Its failure
        # is this entry's too: the one that asks second otherwise never got
        # the notice, and on Ecofix never took the archive's reading.
        err = result.error
        self._last_error = result.error_message
        if err is None:
            # The refused card is known, the failure row behind it gone.
            await self._serve_stand_in_card(result.error_message)
            return
        # A transient network failure (timeout / reset / 5xx / anti-bot 403)
        # usually recovers on the next tick, so defer its softer "could not
        # reach the supplier" card until it has crossed the threshold. A parse
        # error / 404 / non-PDF payload will not self-heal, so raise its card
        # on the first failure.
        transient = isinstance(err, asyncio.TimeoutError) or is_transient_fetch_error(
            result.error_message
        )
        # A forced refresh is one attempt. It bypasses the backoff on a card
        # that could not be read, so kept after such a failure it downloaded
        # and parsed the same card on every tick. A network failure keeps it,
        # and the next tick asks again.
        if not transient:
            self._force_refresh = False
        # A card with no text layer is a third case: it downloaded fine and no
        # parser change can read it, so the user needs the workaround rather
        # than a request to report a layout change. Derived from THIS download,
        # so it stops by itself when the supplier publishes text again.
        unreadable = isinstance(err, CardNotReadableError)
        self._card_unreadable = unreadable
        if unreadable and await self._serve_card_read_by_ocr():
            return
        missing = is_missing_card_error(result.error_message)
        contract = self._entry_contract()
        if missing and contract is not None and contract.withdrawn is not None:
            await self._keep_withdrawn_card(contract.withdrawn, result.error_message)
            return
        if unreadable and self._snapshot is None:
            # Nothing left to keep serving but the blob the schema gate
            # rejected on load, or else last month's card until the archive
            # has read this one's, a day or two into the month. Before the
            # repair below picks which of the two unreadable cards to raise.
            self._replay_stale_snapshot("publishes its tariff card as page images")
            if self._snapshot is None:
                await self._serve_archived_card(result.error_message)
        elif not unreadable:
            await self._serve_stand_in_card(result.error_message)
        if self._snapshot is not None:
            # Whichever notice stays below, the entry has prices.
            self._sync_issue("extractor_unreadable_no_prices", False)
        # A card that stopped being readable is told at once, but not to an
        # entry priced on the archive's reading of one: the archive files the
        # new month's a day or two into it.
        held = (
            (not unreadable or self._card_read_by_ocr)
            and self._snapshot is not None
            and dt_util.now().day <= MONTH_START_HOLD_DAYS
        )
        if not transient:
            # A 404 or 410, or a web page where the card should be, says the
            # supplier has no card at that address, which is a late card, a
            # withdrawn product or a moved one, never a layout to report.
            if not held:
                self._sync_extractor_issue(
                    result.error_message,
                    transient=False,
                    unreadable=unreadable,
                    missing=missing,
                )
        elif result.fail_count >= _EXTRACTOR_ISSUE_THRESHOLD:
            self._sync_extractor_issue(result.error_message, transient=True)
        # An error no extractor raises on purpose is a parser meeting a layout
        # it does not expect. Its traceback is logged for the bug report, but
        # it is not raised: that escaped the tick and made every entity
        # unavailable although the cached card could still price them. With
        # no card in hand the tick fails anyway, on "no supplier snapshot".
        if result.source == "backoff":
            return
        expected = isinstance(err, (ExtractorError, asyncio.TimeoutError))
        _LOGGER.warning(
            "snapshot refresh failed for %s/%s: %s; %s (consecutive failure %d)",
            self.entry.data.get(CONF_SUPPLIER),
            self.entry.data.get(CONF_CONTRACT),
            result.error_message,
            "keeping cached" if self._snapshot is not None else "no card to price with",
            result.fail_count,
            exc_info=None if expected else err,
        )

    def _supplier_is_behind(self, card: SupplierSnapshot) -> bool:
        """Whether ``card``, the supplier's answer, has ended and the card held
        ends later: the archive's of the new month, which stays until the
        archive has a better one, dated a TTL back so that the supplier is
        asked again. Put back at each answer, a supplier still on last month's
        card moved the price between two months whenever a refresh failed.
        Settings saved since this coordinator started name another contract
        until the reload they cause, and the card held says nothing of that
        one's."""
        held = self._snapshot_raw
        if held is None or self._shared_key() != self._supplier_tuple:
            return False
        ours, theirs = _ends(held, card)
        if ours is None or theirs is None:
            return False
        return theirs < min(ours, dt_util.now().date())

    async def _serve_card_read_by_ocr(self) -> bool:
        """Price this month off the archive's reading of an unreadable card.

        The supplier published its card as page images, so nothing here can
        parse it. The repository's daily walk reads those with an OCR engine
        and files the result as an ordinary row; this reads that row. True
        when one was found and adopted, and the caller stops treating the
        tick as a failure.

        Deliberately not cached as a probe hit: the row is a fallback, not a
        card this entry fetched, and the next tick should ask the supplier
        again in case readable cards have come back.
        """
        try:
            archived = await card_for_unreadable_month(
                self._session,
                self.entry.data[CONF_SUPPLIER],
                self.entry.data[CONF_CONTRACT],
                self.entry.data[CONF_REGION],
                dt_util.now().date(),
                self.entry,
            )
        except Exception as err:  # a blip on the archive is not this tick's problem
            _LOGGER.debug("card archive read failed for an unreadable card: %s", err)
            return False
        if archived is None:
            return False
        # The card is still one no reader here can read, so the Repairs card
        # that says so would be true, but the entry is being priced, which
        # is the opposite of what it says. This one replaces it, and says
        # where the figures came from instead.
        self._adopt_archived_card(archived)
        return True

    async def _keep_withdrawn_card(self, withdrawn: date, error: str) -> None:
        """Keep a withdrawn product priced once its card's address is gone.

        The contract_withdrawn card already says the entry stays on the
        product's last card, so a file the supplier took down is expected
        rather than a card gone missing, and raises nothing of its own. With
        a card in hand that is all. With none, after a restart or a schema
        bump that refused the stored one, the archive's copy of the last
        month the product was sold stands in, and failing that the refused
        blob, as for a supplier that has left the market. With neither (the
        archive box unticked or the archive out of reach, and nothing stored)
        the sensors are unavailable whatever the withdrawn-product card says,
        so the missing-card card is raised to say why, and clears by itself
        once a card is found. A card an older parser read is asked for again,
        once a day while the archive answers, and a row parsed no earlier
        replaces it: the archive's row otherwise outlived the archive's re-read
        of it until a restart.
        """
        held = self._snapshot is not None
        older = self._snapshot_schema_version < _SNAPSHOT_SCHEMA_VERSION
        if not held or (older and self._snapshot_age_hours() >= SNAPSHOT_REFRESH_HOURS):
            try:
                archived = await card_of_last_month_sold(
                    self._session,
                    self.entry.data[CONF_SUPPLIER],
                    self.entry.data[CONF_CONTRACT],
                    self.entry.data[CONF_REGION],
                    withdrawn,
                    self.entry,
                )
            except Exception as err:  # a blip on the archive is not this tick's problem
                _LOGGER.debug(
                    "card archive read failed for a withdrawn product: %s", err
                )
                archived = None
            if archived is not None and (
                not held or archived.schema_version >= self._snapshot_schema_version
            ):
                self._adopt_archived_card(archived)
            elif not held:
                self._replay_stale_snapshot(f"no longer sells this product ({error})")
        self._sync_extractor_issue(
            error if self._snapshot is None else None, missing=True
        )

    async def _serve_stand_in_card(self, error: str) -> None:
        """Give an entry its supplier leaves with no card the closest one.

        Any failure but page images can heal on a later fetch, but until then
        the card the schema gate rejected beats no prices at all, and last
        month's card beats it being missing too.
        """
        if self._snapshot is None:
            self._replay_stale_snapshot(
                f"could not be refreshed ({error})", refetch=True
            )
        if self._snapshot is None:
            await self._serve_archived_card(error)

    async def _serve_archived_card(self, error: str) -> None:
        """Price an entry off the card archive's newest row for its card.

        Reached when nothing is held and a fetch fails
        (``_serve_stand_in_card``) or finds page images the archive has not
        read yet, when the supplier answers with an older card than the one
        held (``_supplier_is_behind``), and when that one has ended or the
        supplier has left it unconfirmed (``_maybe_refresh_snapshot``). The row
        is taken only if nothing is held or it is a better card than the one
        held (``_newer_card``). Unlike a withdrawn product's last card it is no
        answer, so a failure's Repairs card stays up, and it is dated a TTL
        back, so that the next refresh asks the supplier. An earlier month's is
        dated to that month's end at the latest. Dated to the start of its
        month, this month's own card was called out of date from the 8th on.
        One that names no month it is good for is dated a month later still: of
        those on sale only Ecopower's, still in use the month after the one it
        is filed under.
        """
        self._archive_asked = True
        today = dt_util.now().date()
        try:
            found = await newest_archived_card(
                self._session,
                self.entry.data[CONF_SUPPLIER],
                self.entry.data[CONF_CONTRACT],
                self.entry.data[CONF_REGION],
                # Of a card published as page images this month's row has just
                # been asked for (_serve_card_read_by_ocr).
                month_before(today) if self._card_unreadable else today,
                self.entry,
            )
        except Exception as err:  # a blip on the archive is not this tick's problem
            _LOGGER.debug("card archive read failed for a stand-in card: %s", err)
            return
        if found is None:
            return
        month, archived, _ = found
        held = self._snapshot_raw
        if held is not None and not _newer_card(
            archived, held, self._snapshot_schema_version, self._card_read_on()
        ):
            return
        card = archived.snapshot
        ended = month_after(month)
        if card_valid_until(card.valid_until, card.publication_label) is None:
            ended = month_after(ended)
        self._hold_archived_card(
            archived,
            min(
                dt_util.utcnow() - timedelta(hours=SNAPSHOT_REFRESH_HOURS),
                datetime(ended.year, ended.month, 1, tzinfo=UTC),
            ),
        )
        _LOGGER.warning(
            "%s could not be refreshed (%s); serving the card archive's card "
            "of %s instead",
            self.entry.data.get(CONF_SUPPLIER),
            error,
            month.strftime("%Y-%m"),
        )

    def _adopt_archived_card(self, archived: ArchivedCard) -> None:
        """Price the entry off a row of the repository's card archive that is
        the answer for its card, as good as one it fetched."""
        self._hold_archived_card(archived, dt_util.utcnow())
        self._last_error = ""
        self._sync_extractor_issue(None)

    def _hold_archived_card(self, archived: ArchivedCard, dated: datetime) -> None:
        """Hold a row of the repository's card archive, under its row's schema
        and ``dated``. It has no probe key, so no sibling takes it for a card
        this entry fetched, and no day its supplier confirmed it to the entry,
        so the next edition the archive files takes its place."""
        self._set_snapshot(archived.snapshot)
        self._snapshot_schema_version = archived.schema_version
        self._snapshot_fetched_at = dated
        self._snapshot_read_on = ""
        self._snapshot_probe_key = None
        self._card_read_by_ocr = archived.read_by_ocr
        self._sync_card_read_by_ocr_issue(archived.read_by_ocr)

    def _card_read_on(self) -> str:
        """The day the supplier last confirmed the card held to this entry,
        ISO, and empty where it never did. Kept apart from the stamp the card
        is dated by, which a supplier back on an older card sets back a day
        at each answer."""
        if self._snapshot_read_on is not None:
            return self._snapshot_read_on
        read_at = self._snapshot_fetched_at
        return "" if read_at is None else dt_util.as_local(read_at).date().isoformat()

    def _snapshot_age_hours(self) -> float:
        if self._snapshot_fetched_at is None:
            return float("inf")
        return (dt_util.utcnow() - self._snapshot_fetched_at).total_seconds() / 3600.0
