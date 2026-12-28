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

"""Everything the comparison page renders, assembled once.

The result step is a single description-placeholder dict: the ranking table,
the chart series, the caveats and the per-row breakdown all arrive as one
blob of pre-formatted text. That formatting is long, and none of it decides
anything, so it lives away from the steps that do.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry, OptionsFlow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .cohort import _cohort_legs, signing_month_snapshot
from .compare_engine import _SweepEngine
from .compare_household import _meters_rewired
from .compare_inputs import (
    _detached_spot_view,
    _kva,
    _label_for_contract,
    _label_for_supplier,
    _quote_entry,
    _sells_export,
    _target_dso_mode,
)
from .compare_quote import (
    _annual_bill,
    _candidate_welcome_credit,
    _own_credits,
)
from .compare_table import (
    _YTD_NOT_READ,
    YTD_METERS,
    _card_caveats,
    _day_ahead_note,
    _no_day_ahead,
    _own_year_note,
    _populate_charts,
    _signing_note,
    _solar_note,
    _uncredited_note,
    _unpriced_reason,
    _vintage_note,
    _whatif_note,
    _ytd_left_out,
)
from .compare_weighting import _compare_injection_credit, _tou_weighted_per_kwh
from .compare_year import YearSpots
from .const import (
    CONF_CONTRACT,
    CONF_DIRECT_DEBIT,
    CONF_METER,
    CONF_SUPPLIER,
    METER_MONO,
    SOLAR_REGIME_INJECTION,
)
from .energy_meters import _kwh_sensor_ids, noting_failed_reads
from .flow_contracts import _contract_kind
from .markdown_text import escape_markdown
from .providers import get as get_extractor
from .providers import settlement_answer
from .spot_stats import quarter_start
from .year_gaps import YTD_NO_CARD, _spots_cover

_LOGGER = logging.getLogger(__name__)


class _PlaceholdersMixin(OptionsFlow):
    """Mixed into _CompareStepsMixin."""

    # State the concrete class owns, declared as BARE annotations with no
    # value: a valued class attribute would change hasattr() and instance-dict
    # behaviour. __init__ over there is what actually creates these.
    _compare: dict[str, Any]

    if TYPE_CHECKING:
        # Provided by _CompareStepsMixin (compare_flow.py), which mixes this
        # one in; a stub, since a subclass cannot also be a base.
        @property
        def _engine(self) -> _SweepEngine: ...

    async def _build_compare_placeholders(self) -> dict[str, str] | None:
        """Fetch the picked supplier's snapshot and compute a side-by-side
        annual estimate against the user's current entry.

        Annual = per_kwh_now * the resolved yearly volume + yearly fees, where the
        yearly fees are yearly_fixed_fee + 12 * energy_fund + 12 *
        capacity (Flanders) + 12 * prosumer (Wallonia compensation +
        solar). Errors collapse to ``-`` so the page always renders.
        ``None`` while the entry has no coordinator to quote from, and
        ``MetersUnreadError`` where the recorder did not answer for a meter.
        """

        from .coordinator import BePricesCoordinator

        current = self.config_entry.data
        coord = getattr(self.config_entry, "runtime_data", None)
        # Coordinator may not be a BePricesCoordinator if the entry is
        # mid-reload (runtime_data absent) or never finished setup. There is
        # nothing to quote then, and the step aborts with a translated reason
        # rather than render a page of dashes around English placeholders.
        if not isinstance(coord, BePricesCoordinator):
            return None

        meter = self._compare.get(CONF_METER, current.get(CONF_METER, METER_MONO))
        settlement = settlement_answer(self._compare)
        hh = await self._engine.read_household(
            coord,
            candidates=[
                (
                    self._compare[CONF_SUPPLIER],
                    self._compare[CONF_CONTRACT],
                    settlement,
                )
            ],
            year_basis=True,
        )
        region = hh.region
        day_start = hh.day_start
        dso = hh.dso
        current_meter = hh.current_meter
        dso_mode = hh.dso_mode
        peak_kw = hh.peak_kw
        stored_regime = hh.stored_regime
        regime = hh.regime
        quote_entry = hh.quote_entry
        overridden = hh.overridden
        now_utc = hh.now_utc
        today_local = hh.today_local
        spot_dict = hh.spot_dict
        avg_spot = hh.avg_spot
        rolling_inj_kwh = hh.rolling_inj_kwh
        annual_kwh = hh.annual_kwh
        volumes_typed = hh.volumes_typed
        placeholders = hh.placeholders
        current_snapshot = hh.current_snapshot
        raw_snapshot = hh.raw_snapshot
        baseline_snapshot = hh.baseline_snapshot
        hour_weights = hh.hour_weights
        inj_hour_weights = hh.inj_hour_weights
        current_per_kwh = hh.current_per_kwh
        current_export_per_kwh = hh.current_export_per_kwh
        _spot_for = hh.spot_for
        _credit_month_spot_for = hh.credit_month_spot_for
        _export_rate_for = hh.export_rate_for

        # The target side. Unlike everything above, each of these is a
        # property of the ONE contract being quoted, and a ranking recomputes
        # them per row against the household context resolved once.
        other_kind = _contract_kind(
            self._compare[CONF_SUPPLIER],
            self._compare[CONF_CONTRACT],
            quarter_hourly=settlement,
        )
        other_dso_mode = _target_dso_mode(other_kind, dso_mode)
        # The quote's proxy, built once its card is in hand.
        target_entry = self.config_entry
        other_export_per_kwh: float | None = None

        # Other supplier: fetch + compute.
        session = async_get_clientsession(self.hass)
        other_extractor = get_extractor(self._compare[CONF_SUPPLIER])
        other_per_kwh: float | None = None
        other_credit = 0.0
        other_register_rates: Any = None
        other_snap = None
        other_raw = None
        # The quoted card before the own contract's cohort splice, or before
        # any other's energy goes onto the running month's index, for what the
        # own side reads off raw_snapshot: the energy kind the feed-in credit
        # asks whether it rides a month mean, and the card the year-to-date
        # walk resolves the cohort on per month.
        other_card = None
        own_contract = (
            self._compare[CONF_SUPPLIER] == current[CONF_SUPPLIER]
            and self._compare[CONF_CONTRACT] == current[CONF_CONTRACT]
        )
        # Resolve the quote against this entry's site facts through the same
        # helper the coordinator uses, not apply_vat alone. Both transforms are
        # per-entry, and skipping the excise band priced a professional quote
        # at the card's first tier however much the household actually uses:
        # 1,421 c€/kWh instead of 1,139 at 60 000 kWh/yr, overstating the
        # alternative by about 169 EUR/yr. The user's own side comes off the
        # coordinator and IS resolved, so the comparison was biased. Through
        # the ranking's resolver (``_resolve_quoted``), which reads this year's
        # network sheet first for a card of another year.
        from .snapshot_store import fetch_shared

        # Through the shared policy rather than extractor.fetch directly, but
        # asking for a fresh card: this is one quote the user explicitly asked
        # for, and four compare targets (Engie, Luminus, energie.be, Dots
        # Energy) publish no probe, so adopting a cached row would quote them
        # off a card up to a day old where this page always downloaded. The
        # other two wins of going through the policy are kept: the per-key
        # lock, so two dialogs on one tuple do not both download, and the
        # write into the shared cache on success, so the coordinators can
        # adopt what this fetched.
        #
        # record_failure=False because this is a read-only page. A background
        # tick's failure is evidence about the supplier and the negative row
        # exists so siblings back off; a dialog's failure is not, and writing
        # it here cancels a real entry's due download for five minutes and
        # inflates the counter the Repairs card is thresholded on.
        fetched = await fetch_shared(
            self.hass,
            session,
            other_extractor,
            self._compare[CONF_CONTRACT],
            region,
            supplier=self._compare[CONF_SUPPLIER],
            force=True,
            record_failure=False,
        )
        archived = (
            None
            if fetched.row is not None
            else await self._engine._ocr_fallback(
                self._compare[CONF_SUPPLIER],
                self._compare[CONF_CONTRACT],
                region,
                fetched,
            )
        )
        # The own contract's card is the one the coordinator holds, and keeps
        # pricing when the supplier stops serving the file: a withdrawn
        # product's address answers 404 once its last month is over, while
        # the picker still offers it for this what-if. The own side and the
        # ranking's own row price off that card, so the target falls back to
        # it, as parsed, and is resolved below like a downloaded one.
        held = (
            hh.parsed_snapshot
            if own_contract and fetched.row is None and archived is None
            else None
        )
        if fetched.row is None and archived is None and held is None:
            # Includes the backoff arm, which carries a sibling's recent
            # failure and no exception of its own. The page is markdown, and
            # the message quotes what the supplier's server answered.
            placeholders["error"] = (
                f"could not fetch quote: {escape_markdown(fetched.error_message)}"
            )
        else:
            if archived is not None:
                # Page images: the archive's OCR reading is the only price
                # that exists for this month, and the note below says so.
                other_read_by_ocr = archived.read_by_ocr
                fetched_snapshot = archived.snapshot
            elif held is not None:
                # An OCR reading too when that is what the coordinator holds.
                other_read_by_ocr = coord.card_read_by_ocr
                fetched_snapshot = held
            else:
                # Not None here: the branch above covers the failed fetch, so
                # one of the three always carries a card.
                assert fetched.row is not None
                other_read_by_ocr = False
                fetched_snapshot = fetched.row.snapshot
            other_raw = fetched_snapshot
            # On the settlement asked for the target, as the ranking's
            # _target_side builds it. The year-to-date engine resolves every
            # archived month against this entry, and the household's own answer
            # turned a Bolt card quoted on monthly settlement back into a dynamic
            # one there, which the static walk then dropped month by month.
            target_entry = _quote_entry(
                self.config_entry,
                regime,
                other_dso_mode,
                quarter_hourly=settlement,
                meter=meter,
                direct_debit=self._compare.get(CONF_DIRECT_DEBIT),
                volumes=self._engine._typed_volumes(),
                # The contract as configured keeps the entry's own source, as
                # the own side does, so it is quoted at no difference.
                day_ahead=None
                if own_contract
                and not overridden
                and settlement == settlement_answer(current)
                else await self._engine._day_ahead_for(
                    fetched_snapshot,
                    hh.spot_dict,
                    raw_snapshot,
                    sells=_sells_export(hh),
                    quarter_hourly=settlement,
                ),
            )
            other_snap = await self._engine._resolve_quoted(
                target_entry, fetched_snapshot, hh.spot_dict
            )
            other_card = other_snap
            quoted = (
                self.hass,
                session,
                other_extractor,
                self._compare[CONF_CONTRACT],
                region,
                target_entry,
            )
            if own_contract:
                # The household's own contract on another meter or regime is
                # still the contract it signed: the rates it locked in, not
                # today's card for a new signer. The own side is spliced the
                # same way, so a quote that changes nothing reads zero.
                legs = await _cohort_legs(*quoted, other_snap)
                other_snap = legs.splice(other_snap)
            else:
                other_snap = await self._engine._on_running_month(hh, other_snap)
            # And the card its credit is read off, on the page's own answers.
            other_signing = await signing_month_snapshot(*quoted, other_snap)
            if dso not in other_snap.dsos:
                placeholders["error"] = (
                    f"{self._compare[CONF_SUPPLIER]} doesn't serve DSO {dso}"
                )
            else:
                other_per_kwh = _tou_weighted_per_kwh(
                    other_snap,
                    dso,
                    region,
                    dt_util.as_local(now_utc),
                    await _spot_for(other_snap),
                    meter,
                    other_dso_mode,
                    hour_weights,
                    day_start=day_start,
                )
                other_export_per_kwh = await _export_rate_for(
                    other_snap, meter, other_dso_mode
                )
                other_register_rates = await hh.register_rates_for(
                    other_snap, meter, other_dso_mode
                )
                if other_per_kwh is None:
                    placeholders["error"] = _unpriced_reason(
                        other_snap, await _spot_for(other_snap)
                    )
                elif own_contract:
                    # A contract already held grants no new welcome credit:
                    # only what is left of the household's own first year, and
                    # the loyalty discount it has come to, read off the card it
                    # signed, on the meter quoted.
                    other_credit = sum(
                        await _own_credits(
                            self.hass,
                            target_entry,
                            other_snap,
                            other_signing,
                            dt_util.as_local(now_utc),
                            dso,
                            region,
                            await _spot_for(other_snap),
                            meter,
                            other_dso_mode,
                            hour_weights,
                            annual_kwh,
                            rolling_inj_kwh,
                            regime=regime,
                            day_start=day_start,
                            inj_hour_weights=inj_hour_weights,
                        )
                    )
                else:
                    # A customer signing this card today, over the coming
                    # year, off the card as it prints today. The own side
                    # carries what its own contract takes off.
                    other_credit = _candidate_welcome_credit(
                        other_snap,
                        today_local,
                        dt_util.as_local(now_utc),
                        dso,
                        region,
                        await _spot_for(other_snap),
                        meter,
                        other_dso_mode,
                        hour_weights,
                        annual_kwh,
                        rolling_inj_kwh,
                        regime=regime,
                        day_start=day_start,
                    )

        # Per-supplier injection price (only used in the "injection"
        # regime; compensation regime nets at the meter, none has
        # nothing to credit). Compute from each snapshot via the
        # coordinator's existing helper, which returns None when the
        # snapshot has no injection data or the user isn't on the
        # injection regime.
        current_inj_price: float | None = None
        compare_inj_price: float | None = None
        # One clause per side that ends up crediting nothing. Both the
        # "no injection tariff on the card" and the "spot-indexed but no
        # spot" cases land on the same silent no-credit branch of
        # _annual_bill, so the page has to name them or it reads as if the
        # printed credit applied to both sides.
        uncredited: list[str] = []
        if regime == SOLAR_REGIME_INJECTION:
            if current_snapshot is not None:
                current_inj_price = _compare_injection_credit(
                    current_snapshot,
                    quote_entry,
                    spot_dict,
                    avg_spot,
                    await _credit_month_spot_for(
                        current_snapshot,
                        entry=quote_entry,
                        own=True,
                        raw=raw_snapshot,
                    ),
                    inj_hour_weights,
                    raw_snapshot=raw_snapshot,
                    credit_year=hh.own_credit_year,
                    year_basis=hh.year_spot is not None,
                )
                if current_inj_price is None and rolling_inj_kwh > 0:
                    uncredited.append(
                        _uncredited_note(
                            current_snapshot,
                            _label_for_supplier(current[CONF_SUPPLIER]),
                        )
                    )
            if other_snap is not None:
                compare_inj_price = _compare_injection_credit(
                    other_snap,
                    target_entry,
                    spot_dict,
                    avg_spot,
                    await _credit_month_spot_for(
                        other_snap, entry=target_entry, own=False, raw=other_card
                    ),
                    inj_hour_weights,
                    raw_snapshot=other_card,
                    meter=meter,
                    # The own contract on the own side's year, or a quote that
                    # changes nothing reads a saving: an entry with no source
                    # holds only the year a contract it left fetched.
                    credit_year=hh.own_credit_year if own_contract else hh.credit_year,
                    year_basis=hh.year_spot is not None,
                )
                if compare_inj_price is None and rolling_inj_kwh > 0:
                    uncredited.append(
                        _uncredited_note(
                            other_snap,
                            _label_for_supplier(self._compare[CONF_SUPPLIER]),
                        )
                    )

        current_register_rates = await hh.register_rates_for(
            current_snapshot, current_meter, dso_mode
        )
        current_annual: float | None = None
        if current_per_kwh is not None:
            current_annual = _annual_bill(
                current_snapshot,
                quote_entry,
                peak_kw,
                current_per_kwh,
                annual_kwh,
                rolling_inj_kwh,
                current_inj_price,
                export_per_kwh=current_export_per_kwh,
                register_weights=hh.register_weights,
                register_rates=current_register_rates,
                meter=current_meter,
                credit_eur=hh.own_credit,
            )
            placeholders["current_per_kwh"] = f"{current_per_kwh:.4f}"
            placeholders["current_annual"] = f"{current_annual:.2f}"
        if other_per_kwh is not None and other_snap is not None:
            placeholders["compare_per_kwh"] = f"{other_per_kwh:.4f}"
            placeholders["compare_annual"] = (
                f"{_annual_bill(other_snap, target_entry, peak_kw, other_per_kwh, annual_kwh, rolling_inj_kwh, compare_inj_price, export_per_kwh=other_export_per_kwh, register_weights=hh.register_weights_for(meter, other_dso_mode), register_rates=other_register_rates, meter=meter, credit_eur=other_credit):.2f}"
            )

        # A what-if moves BOTH sides together, so the printed supplier delta
        # barely shifts and the interesting number goes missing. Price the
        # user's own contract once more under the entry AS CONFIGURED: that
        # difference is the whole question a what-if is asking.
        #
        # It matters more now that the picker offers the user's own contract:
        # quoting that against itself with a different meter or regime makes
        # the supplier delta zero by construction, and this baseline is the
        # only line on the page that answers what the change is worth.
        baseline_annual: float | None = None
        if overridden and hh.baseline_per_kwh is not None:
            baseline_inj_price = (
                _compare_injection_credit(
                    baseline_snapshot,
                    hh.baseline_entry,
                    spot_dict,
                    avg_spot,
                    await _credit_month_spot_for(
                        baseline_snapshot,
                        entry=hh.baseline_entry,
                        own=True,
                        raw=hh.baseline_raw,
                    ),
                    inj_hour_weights,
                    raw_snapshot=hh.baseline_raw,
                    credit_year=hh.own_credit_year,
                    year_basis=hh.year_spot is not None,
                )
                if stored_regime == SOLAR_REGIME_INJECTION
                else None
            )
            baseline_annual = _annual_bill(
                baseline_snapshot,
                hh.baseline_entry,
                peak_kw,
                hh.baseline_per_kwh,
                annual_kwh,
                rolling_inj_kwh,
                baseline_inj_price,
                export_per_kwh=hh.baseline_export_per_kwh,
                register_weights=hh.register_weights,
                register_rates=await hh.register_rates_for(
                    baseline_snapshot, current_meter, dso_mode
                ),
                meter=current_meter,
                # The same first-year share the what-if side carries, on the
                # card and under the regime as configured: a what-if moves the
                # regime or the meter, never the day the household signed,
                # and the regime decides whether the ristourne is netted and
                # whether a feed-in bonus applies, so the what-if regime here
                # moved the credit the note says the change is worth.
                credit_eur=sum(
                    await _own_credits(
                        self.hass,
                        hh.baseline_entry,
                        baseline_snapshot,
                        hh.signing_snapshot,
                        dt_util.as_local(now_utc),
                        dso,
                        region,
                        await _spot_for(baseline_snapshot),
                        current_meter,
                        dso_mode,
                        hour_weights,
                        annual_kwh,
                        rolling_inj_kwh,
                        regime=stored_regime,
                        day_start=day_start,
                        inj_hour_weights=inj_hour_weights,
                    )
                ),
            )
        # Once each, as the caveats below: two sides on one supplier give the
        # same clause.
        placeholders["solar_note"] = _whatif_note(
            _solar_note(
                regime,
                rolling_inj_kwh,
                list(dict.fromkeys(uncredited)),
                wired=any(_kwh_sensor_ids(self.config_entry, "injection")),
            ),
            stored_regime=stored_regime,
            regime=regime,
            baseline_eur=baseline_annual,
            whatif_eur=current_annual,
            volumes_typed=volumes_typed,
            missing_kva=_kva(current) <= 0.0,
        )
        caveats: list[str] = []
        own_gaps = hh.index_gaps(current_snapshot, own=True)
        other_gaps = hh.index_gaps(other_snap)
        if hh.signing_unread is not None:
            caveats.append(_signing_note(hh.signing_unread))
        if current_snapshot is not None:
            caveats += _card_caveats(
                current_snapshot,
                _label_for_supplier(current[CONF_SUPPLIER]),
                gaps=own_gaps,
            )
        if other_snap is not None:
            caveats += _card_caveats(
                other_snap,
                _label_for_supplier(self._compare[CONF_SUPPLIER]),
                read_by_ocr=other_read_by_ocr,
                gaps=other_gaps,
            )
        # What a side priced off the day-ahead price holds for its year, said
        # only of a side the page priced.
        for snap, supplier, per_kwh in (
            (current_snapshot, current[CONF_SUPPLIER], current_per_kwh),
            (other_snap, self._compare[CONF_SUPPLIER], other_per_kwh),
        ):
            if per_kwh is not None:
                caveats.append(
                    _day_ahead_note(
                        snap,
                        _label_for_supplier(supplier),
                        year=hh.year_spot is not None,
                    )
                )
        # Once each: the own contract quoted against itself is one card on
        # both sides, and its every caveat read twice in a row.
        caveats = [note for note in dict.fromkeys(caveats) if note]
        if own_gaps.day_ahead or other_gaps.day_ahead:
            caveats.append(
                _no_day_ahead(
                    own_gaps.day_ahead, other_gaps.day_ahead, billed=not overridden
                )
            )
        vintage = _vintage_note(
            current_snapshot,
            _label_for_supplier(current[CONF_SUPPLIER]),
            other_snap,
            _label_for_supplier(self._compare[CONF_SUPPLIER]),
        )
        if vintage:
            caveats.append(vintage)
        if (
            current_per_kwh is not None
            and other_per_kwh is not None
            and other_snap is not None
            and current_snapshot is not None
        ):
            delta = _annual_bill(
                other_snap,
                target_entry,
                peak_kw,
                other_per_kwh,
                annual_kwh,
                rolling_inj_kwh,
                compare_inj_price,
                export_per_kwh=other_export_per_kwh,
                register_weights=hh.register_weights_for(meter, other_dso_mode),
                register_rates=other_register_rates,
                meter=meter,
                credit_eur=other_credit,
            ) - _annual_bill(
                current_snapshot,
                quote_entry,
                peak_kw,
                current_per_kwh,
                annual_kwh,
                rolling_inj_kwh,
                current_inj_price,
                export_per_kwh=current_export_per_kwh,
                register_weights=hh.register_weights,
                register_rates=current_register_rates,
                meter=current_meter,
                credit_eur=hh.own_credit,
            )
            placeholders["delta_annual"] = f"{'+' if delta >= 0 else ''}{delta:.2f}"

        # Both year-to-date rows replay the household's own meter history,
        # which was recorded under the configured regime and whose
        # consumption register may already be netted. Typed volumes are a
        # yearly hypothesis with no history behind them, so the legs stay
        # blank rather than mixing a what-if with a measured past.
        if not volumes_typed and current_snapshot is not None:
            caveats += await self._year_rows(
                placeholders,
                hh,
                coord,
                target_entry,
                meter,
                (other_card, other_raw)
                if other_snap is not None and dso in other_snap.dsos
                else None,
            )
        placeholders["card_note"] = ("Note: " + "; ".join(caveats)) if caveats else ""
        _populate_charts(
            placeholders,
            current_label=_chart_labels(current, self._compare)[0],
            compare_label=_chart_labels(current, self._compare)[1],
        )
        return placeholders

    async def _year_rows(
        self,
        placeholders: dict[str, str],
        hh: Any,
        coord: Any,
        entry: ConfigEntry,
        meter: Any,
        quoted_card: tuple[Any, Any] | None,
    ) -> list[str]:
        """Fill the year-to-date rows of the page, and return what its note
        has to say of them.

        The own row is the household's actual year, as the current_year_cost
        sensor prices it, and the quoted one the same walk on each month's
        card and index of the contract quoted. Either is left out where it
        cannot be right, with the reason (``compare_year._YearMixin``). Under
        a solar regime picked on this page, which that sensor does not bill,
        both are priced on one and the same day-ahead.
        ``quoted_card`` is that contract's card as resolved for ``entry``, the
        quote's proxy, and as parsed, both before any splice; None where the
        page has none to price.

        Both are left out where the recorder did not answer for a meter, which
        reads as one that measured nothing: a year at its fees alone.
        """
        other, other_gap = None, ""
        with noting_failed_reads() as failed:
            held = await self._quoted_day_ahead(hh, coord) if hh.overridden else None
            own, gap = await self._engine.own_year(hh, coord, held)
            if quoted_card is not None and not failed:
                other, other_gap = await self._quoted_year(
                    hh, coord, held, entry, meter, *quoted_card
                )
        if failed:
            return [_YTD_NOT_READ]
        notes: list[str] = []
        if gap:
            notes.append(
                _own_year_note(gap, shown=own is not None, billed=not hh.overridden)
            )
        if other_gap:
            supplier = _label_for_supplier(self._compare[CONF_SUPPLIER])
            notes.append(_ytd_left_out(other_gap, supplier))
        if own is not None:
            placeholders["current_ytd"] = f"{own:.2f}"
        if other is not None:
            placeholders["compare_ytd"] = f"{other:.2f}"
        if own is not None and other is not None:
            delta = other - own
            placeholders["delta_ytd"] = f"{'+' if delta >= 0 else ''}{delta:.2f}"
        return notes

    async def _quoted_year(
        self,
        hh: Any,
        coord: Any,
        held: YearSpots | None,
        entry: ConfigEntry,
        meter: Any,
        card: Any,
        parsed: Any,
    ) -> tuple[float | None, str]:
        """The year of the contract quoted, or ``None`` and why it is left
        out.

        Meters rewired or replaced at a switch are one reason: it reads the
        entry's sensors, which hold nothing for the earlier contract's days,
        and bills them on the entry's meter, analog or digital.
        """
        if _meters_rewired(self.config_entry, hh.today_local):
            return None, YTD_METERS
        current = self.config_entry.data
        supplier, contract = self._compare[CONF_SUPPLIER], self._compare[CONF_CONTRACT]
        try:
            return await self._engine.quoted_year(
                hh,
                coord,
                held or await self._quoted_day_ahead(hh, coord),
                get_extractor(supplier),
                contract,
                entry,
                meter,
                card,
                parsed,
                own=(supplier, contract)
                == (current[CONF_SUPPLIER], current[CONF_CONTRACT])
                and settlement_answer(entry.data) == settlement_answer(current),
            )
        except Exception as err:  # degrade to '-'
            _LOGGER.debug("year to date of %s/%s: %s", supplier, contract, err)
            return None, YTD_NO_CARD

    async def _quoted_day_ahead(self, hh: Any, coord: Any) -> YearSpots:
        """The day-ahead the year of the quoted contract is priced on: what
        the household holds, or, for a feed-in credited on the spot of each
        slot, the window fetched with the key typed on the page or the entry's
        own.

        The household's own entry need not read the spot, so its coordinator
        may hold none of it, or the part of the year an earlier contract read
        it. Fetched into a copy of the coordinator, so a
        read-only comparison neither mutates live coordinator state nor has
        the next tick persist it, and from the first day of the window's
        quarter, as the tick fetches its own: a credit or an energy leg
        indexed on the month or the quarter reads the whole period the window
        opens in. One cut off partway counts as none, so no side is credited
        for a part of its export."""
        held = self._engine.held_day_ahead(hh, coord)
        borrowed, keyless = self._engine._page_day_ahead()
        if (
            not hh.compare_spot_injection
            or not (borrowed or keyless)
            or _spots_cover(held[0], hh.ytd_from, hh.today_local)
        ):
            return held
        view = _detached_spot_view(coord, isolate=not held[0])
        with contextlib.suppress(Exception):  # the days held then stand
            await view._ensure_historical_spots(
                quarter_start(hh.ytd_from), hh.today_local, borrowed, keyless=keyless
            )
        # Laid over the days the coordinator has, stale ones included.
        spots = {**coord._historical_spots, **view._historical_spots}
        if not _spots_cover(spots, hh.ytd_from, hh.today_local):
            return held
        return spots, {
            **coord._historical_spot_quarters,
            **view._historical_spot_quarters,
        }


def _chart_labels(
    current: Mapping[str, Any], compare: Mapping[str, Any]
) -> tuple[str, str]:
    """The two row labels for the comparison charts.

    The supplier name alone stops distinguishing the sides as soon as both
    contracts come from one supplier, which the picker now allows outright.
    Fall back through what actually differs: supplier, then contract, then
    neither - the same contract quoted against itself under a different meter
    or regime, where the only honest labels are which side is which.
    """
    cur_supplier = _label_for_supplier(current[CONF_SUPPLIER])
    cmp_supplier = _label_for_supplier(compare[CONF_SUPPLIER])
    if cur_supplier != cmp_supplier:
        return cur_supplier, cmp_supplier
    cur_contract = _label_for_contract(current[CONF_SUPPLIER], current[CONF_CONTRACT])
    cmp_contract = _label_for_contract(compare[CONF_SUPPLIER], compare[CONF_CONTRACT])
    if cur_contract != cmp_contract:
        return cur_contract, cmp_contract
    return "Your entry", "Quoted"
