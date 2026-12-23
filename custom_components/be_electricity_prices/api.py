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

"""ENTSO-E day-ahead price client (Belgian bidding zone).

Uses ``aiohttp`` (provided by Home Assistant) for HTTP and ``defusedxml``
for safe XML parsing; ``defusedxml`` is declared in ``manifest.json``
requirements.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta

import aiohttp

# defusedxml's ElementTree disables entity expansion / external-entity
# loading on the stdlib parser. The ENTSO-E endpoint is HTTPS-trusted,
# but a bare xml.etree parse leaves a TLS-MitM-exposed XXE surface for
# free; defusedxml is declared in manifest.json requirements.
from defusedxml import ElementTree as ET  # type: ignore[import-untyped]
from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]
from homeassistant.util import dt as dt_util

from .const import (
    BELGIAN_TIME,
    ENERGY_CHARTS_BE_ZONE,
    ENERGY_CHARTS_UNIT,
    ENERGY_CHARTS_URL,
    ENTSOE_BASE_URL,
    ENTSOE_BE_DOMAIN,
    SMARD_BE_URL,
    SMARD_QUARTERS_FROM,
)
from .providers._parse import finite_number
from .providers._pdf import checked_request, error_text, read_text_capped
from .providers.base import ExtractorError

_NS = {"ns": "urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"}

# Strip the credential from any error text that may surface to the user.
_TOKEN_RE = re.compile(r"(securityToken=)[^&\s'\"]+")

_LOGGER = logging.getLogger(__name__)


class EntsoeAuthError(Exception):
    """Raised when the API rejects the security token."""


class EntsoeError(Exception):
    """Raised on transport or parsing failure."""


def _answered(what: str, body: str) -> None:
    """Log the start of an answer that did not read, at debug level only.

    The message raised for it reaches last_error, the Repairs card and
    diagnostics, and the answer's text is whatever the server chose to
    send, so the message names the failure and the text stays here.
    """
    _LOGGER.debug("%s answered %r", what, body[:200])


class EntsoeClient:
    """Minimal ENTSO-E client for day-ahead document A44."""

    def __init__(self, api_key: str, session: aiohttp.ClientSession) -> None:
        self._api_key = api_key
        self._session = session

    def _redact(self, text: str) -> str:
        """Strip the security token from error text.

        aiohttp client errors stringify with the full request URL, which
        carries ``securityToken=<api_key>``. The resulting EntsoeError
        message reaches user-visible surfaces (the current_price
        last_error attribute, the snapshot_stale Repairs card, the HA
        log), so scrub the credential before it is raised. Diagnostics
        scrubs the same field separately.
        """
        if self._api_key:
            text = text.replace(self._api_key, "***")
        return _TOKEN_RE.sub(r"\1***", text)

    async def fetch_day_ahead(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        """Fetch BE day-ahead prices in EUR/kWh for the given UTC window.

        Returns a mapping of slot-start (UTC) -> EUR/kWh.  ENTSO-E
        publishes prices in EUR/MWh; we convert here.  Sub-hourly points
        are aggregated to the hour by default; pass
        ``quarter_hourly=True`` to keep the native 15-minute slots.
        """
        params = {
            "documentType": "A44",
            "in_Domain": ENTSOE_BE_DOMAIN,
            "out_Domain": ENTSOE_BE_DOMAIN,
            "contract_MarketAgreement.type": "A01",
            "periodStart": _fmt(period_start),
            "periodEnd": _fmt(period_end),
            "securityToken": self._api_key,
        }
        try:
            async with checked_request(
                self._session, ENTSOE_BASE_URL, params=params, timeout=30
            ) as resp:
                if resp.status == 401:
                    raise EntsoeAuthError("ENTSO-E rejected the API key")
                if resp.status >= 400:
                    body = await read_text_capped(resp, ENTSOE_BASE_URL)
                    _answered(f"ENTSO-E HTTP {resp.status}", self._redact(body))
                    # Unlabelled, as every message raised here: whoever shows
                    # it names ENTSO-E, and labelling it twice read "ENTSO-E:
                    # ENTSO-E: ENTSO-E HTTP 503" on the sensor.
                    raise EntsoeError(f"HTTP {resp.status}")
                payload = await read_text_capped(resp, ENTSOE_BASE_URL)
        except (aiohttp.ClientError, TimeoutError, ExtractorError) as err:
            # aiohttp.ClientTimeout fires asyncio.TimeoutError, which is
            # NOT an aiohttp.ClientError on 3.11+; without the second
            # alternative, a slow ENTSO-E response would bubble a bare
            # TimeoutError through the wizard and the coordinator's paths.
            raise EntsoeError(self._redact(error_text(err))) from err

        # ENTSO-E's A44 doc is small today (~100 KB hourly, larger if
        # the bidding zone moves to PT15M). Offload XML parsing to a
        # worker thread so the coordinator's update tick can't ever
        # stall HA's event loop.
        return await asyncio.to_thread(parse_day_ahead_xml, payload, quarter_hourly)


def _MAX_PERIOD_SLOTS(step: timedelta) -> int:  # reads as a bound
    """Most points one Period may contribute, for a resolution step.

    Bounds the forward-fill by 31 days' worth of slots. The document's own
    ``timeInterval`` end drives that loop, so an out-of-range end would
    otherwise allocate without limit.
    """
    return math.ceil(timedelta(days=31).total_seconds() / step.total_seconds())


def parse_day_ahead_xml(
    xml: str, quarter_hourly: bool = False
) -> dict[datetime, float]:
    """Parse an A44 publication document into slot-start -> EUR/kWh.

    By default sub-hourly publications (PT15M, PT30M) are aggregated to
    hour-start by averaging every sub-hour point that falls inside the
    same UTC hour, because most consumers (YTD billing, hourly-billed
    suppliers) assume hourly keys.

    Pass ``quarter_hourly=True`` to keep the native sub-hour slots: each
    point is keyed by its own start instant instead of being folded into
    the hour. Used for suppliers that bill per quarter-hour (Engie
    Dynamic). A PT60M source still yields hourly keys either way.
    """
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as err:
        raise EntsoeError(f"invalid XML: {err}") from err
    except DefusedXmlException as err:
        # defusedxml rejects entity expansion / external references with
        # its own exceptions, which are NOT ParseError subclasses; wrap
        # them so a hostile (TLS-MitM) payload surfaces as EntsoeError
        # rather than an unhandled exception out of the coordinator tick.
        raise EntsoeError(f"unsafe XML rejected: {err}") from err

    # An Acknowledgement_MarketDocument carries no TimeSeries, and returning
    # {} for it would silently blank the dynamic price table. A rejected
    # token is not one of them: it is answered HTTP 401 (with an ack reading
    # "999 Authentication failed.", measured in October 2026), which
    # fetch_day_ahead raises before parsing. "No matching data found" is
    # ENTSO-E holding nothing for the window, a late publication for
    # instance, which the keyless fallback or the cached curve can cover and
    # rotating the key cannot. Any other acknowledgement keeps the auth error
    # and its "rotate your token" Repairs card: a quota answer has not been
    # seen, and a key problem must not be papered over.
    if _local_name(root.tag) == "Acknowledgement_MarketDocument":
        reason = _ack_reason(root)
        if "no matching data" in reason.lower():
            raise EntsoeError(f"no data ({reason})")
        raise EntsoeAuthError(
            f"ENTSO-E returned no data ({reason}); the API key "
            "may be invalid or its daily quota exhausted"
        )

    # Per-slot accumulators: (sum, count) so we can take the mean at the
    # end without holding every sub-hour point in memory. The slot key is
    # the hour (default) or the native sub-hour instant (quarter_hourly).
    # Bucket per resolution step so two overlapping TimeSeries of
    # different resolution are never blended into an unweighted mean.
    # ENTSO-E returns BOTH a PT60M and a PT15M series for the same
    # delivery period in 15-minute day-ahead zones (Belgium; entsoe-py
    # #204), and averaging "1 hourly point + 4 quarter points" mis-prices
    # every hour. Within one resolution, duplicate points still average
    # (a corrected re-publication). Keyed by the resolution step seconds.
    sums: dict[float, dict[datetime, float]] = {}
    counts: dict[float, dict[datetime, int]] = {}

    for ts in root.findall("ns:TimeSeries", _NS):
        # The day-ahead (A01) only: an intraday auction's series (A07) at the
        # same resolution would be averaged into it.
        contract = ts.findtext("ns:contract_MarketAgreement.type", namespaces=_NS)
        if contract is not None and contract.strip() != "A01":
            continue
        # Iterate EVERY Period, not just the first. `find` returned one, so a
        # TimeSeries carrying consecutive Periods (a publication that splits
        # the window per day) silently lost every slot after the first block.
        for period in ts.findall("ns:Period", _NS):
            interval = period.find("ns:timeInterval", _NS)
            resolution = period.findtext("ns:resolution", default="", namespaces=_NS)
            if interval is None or not resolution.startswith("PT"):
                continue
            start_text = interval.findtext("ns:start", default="", namespaces=_NS)
            end_text = interval.findtext("ns:end", default="", namespaces=_NS)
            if not start_text:
                continue
            start = _parse_iso_utc(start_text)
            step = _resolution_to_timedelta(resolution)
            if step is None:
                # Skip series at a resolution we don't know how to bucket
                # (e.g. PT5M) instead of aborting the whole document; other
                # series in the same publication may still be hourly.
                continue
            step_s = step.total_seconds()
            bucket_sum = sums.setdefault(step_s, {})
            bucket_count = counts.setdefault(step_s, {})
            # IEC 62325-451-3 / A44 lets a publication document omit any
            # Point whose price is unchanged from the previous position
            # ("carry forward" semantics). Collect only the explicit points
            # first, then forward-fill across the whole interval so the
            # caller never sees a gap that they'd interpolate as a stale
            # neighbour hour.
            explicit: dict[int, float] = {}
            for point in period.findall("ns:Point", _NS):
                position_text = point.findtext(
                    "ns:position", default="0", namespaces=_NS
                )
                price_text = point.findtext(
                    "ns:price.amount", default="", namespaces=_NS
                )
                if not price_text:
                    continue
                try:
                    position = int(position_text)
                    price = float(price_text)
                except ValueError as err:
                    raise EntsoeError(f"malformed point in document: {err}") from err
                # float() accepts "NaN" / "Infinity" / "-Infinity", and overflows a
                # long literal like "1e400" to inf, so a malformed price reached
                # the spot cache as a real-looking number. From there it spreads:
                # factor*spot + base is nan, _mean_of_month propagates it so a
                # spot-monthly contract's whole flat rate goes nan, and the
                # backfill writes it into recorder statistics where it outlives
                # the document. Reject it like any other unparseable point; the
                # coordinator already degrades that to the cached curve.
                if not math.isfinite(price):
                    raise EntsoeError(
                        f"malformed point in document: non-finite price {price_text!r}"
                    )
                explicit[position] = price / 1000.0
            if not explicit:
                continue
            if end_text:
                end = _parse_iso_utc(end_text)
                # Round up so a window that isn't an exact multiple of the
                # resolution doesn't drop its trailing sub-hour slot. Use
                # max() with the explicit positions as a floor in case the
                # publication shrinks the interval relative to the points.
                span_s = max(0.0, (end - start).total_seconds())
                inferred = math.ceil(span_s / step.total_seconds())
                # Cap the span before it becomes a point count. `end` is taken
                # from the document, so a malformed one drives the forward-fill
                # loop below directly: a 100-year PT15M interval produced 3.5M
                # slots, 1 GB of RSS and eight seconds of CPU, which is an OOM on
                # the hardware this usually runs on. A day-ahead publication
                # covers a day or two; 31 days is far past anything legitimate
                # and far short of doing damage.
                inferred = min(inferred, _MAX_PERIOD_SLOTS(step))
                total = max(inferred, max(explicit))
            else:
                total = max(explicit)
            # The cap above bounds what the document's own timeInterval can
            # ask for, but a single Point carrying an out-of-range position
            # walked straight past it: one bogus <position>3000000</position>
            # on an ordinary day-ahead document produced 3 000 000 slots,
            # 870 MB of peak memory and 163 s of CPU, which is the same OOM
            # the interval cap exists to prevent. Bound the loop itself.
            total = min(total, _MAX_PERIOD_SLOTS(step))
            # A period the calendar cannot carry (a year-9999 timeInterval)
            # overflowed the date arithmetic below, and one in its first or
            # last year the local-day arithmetic every caller does on the
            # curve, as a bare OverflowError that no caller catches: the entry
            # went unavailable instead of serving its cached curve or asking
            # the keyless sources. Ask once per period, before the loop.
            try:
                if start.year < 2 or (start + step * total).year > 9998:
                    raise OverflowError("no room for the period's local days")
            except OverflowError as err:
                raise EntsoeError(
                    f"malformed timeInterval: {start_text!r} cannot carry {total} slots"
                ) from err
            # Carry-forward only: ENTSO-E documents fill *forward* from the
            # previous explicit point, never backward. If position 1 itself
            # is missing, every position before the first explicit one
            # contributes nothing to the hourly buckets and the affected
            # hours simply don't appear in the output dict. Downstream
            # callers treat a missing key as "no data for that hour"
            # (current_price falls back to the nearest hour, sensors go
            # unknown), which is the correct degradation when the upstream
            # document is genuinely unspecified for the slot.
            last: float | None = None
            for position in range(1, total + 1):
                if position in explicit:
                    last = explicit[position]
                if last is None:
                    continue
                point_start = start + step * (position - 1)
                if quarter_hourly:
                    key = point_start
                else:
                    key = point_start.replace(minute=0, second=0, microsecond=0)
                bucket_sum[key] = bucket_sum.get(key, 0.0) + last
                bucket_count[key] = bucket_count.get(key, 0) + 1

    # Prefer the native resolution for the requested grid: the hourly
    # product (largest step) in hourly mode, the 15-minute series
    # (smallest step) in quarter mode. Other resolutions only fill keys
    # the preferred one does not cover, so overlapping series never blend.
    result: dict[datetime, float] = {}
    for step_s in sorted(sums, reverse=not quarter_hourly):
        bucket_sum = sums[step_s]
        bucket_count = counts[step_s]
        for key, summed in bucket_sum.items():
            result.setdefault(key, summed / bucket_count[key])
    return result


def _local_name(tag: str) -> str:
    """Strip the ``{namespace}`` prefix ElementTree prepends to a tag."""
    return tag.rsplit("}", 1)[-1]


def _ack_reason(root: object) -> str:
    """Best-effort ``code text`` from an Acknowledgement's Reason block."""
    for el in root.iter():  # type: ignore[attr-defined]
        if _local_name(el.tag) != "Reason":
            continue
        code = ""
        text = ""
        for child in el:
            name = _local_name(child.tag)
            if name == "code":
                code = (child.text or "").strip()
            elif name == "text":
                text = (child.text or "").strip()
        return f"{code} {text}".strip() or "no reason given"
    return "no reason given"


def _fmt(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y%m%d%H%M")


def _parse_iso_utc(text: str) -> datetime:
    # A malformed timeInterval start/end would otherwise raise a bare
    # ValueError out of parse_day_ahead_xml, and one whose UTC instant leaves
    # the calendar (0001-01-01T00:30+01:00) a bare OverflowError: both are
    # wrapped as EntsoeError, so the coordinator serves cached spots. A zoneless
    # timestamp is UTC, as the publication document is by spec, never the HA
    # host's local time astimezone would take it for.
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError) as err:
        raise EntsoeError(f"malformed timeInterval timestamp {text!r}: {err}") from err


def _resolution_to_timedelta(resolution: str) -> timedelta | None:
    if resolution == "PT60M":
        return timedelta(hours=1)
    if resolution == "PT15M":
        return timedelta(minutes=15)
    if resolution == "PT30M":
        return timedelta(minutes=30)
    return None


# ---- keyless day-ahead fallback ----------------------------------------------


# When the keyless endpoint may be asked again, or None while it is clear.
#
# Module-level, not per client or per entry, because the limit it tracks is
# per client IP: every config entry on this host, plus the compare page, share
# one bucket. An instance-level cooldown would have the second entry walk
# straight into the 429 the first one just earned, and learn nothing from it.
_energy_charts_retry_at: datetime | None = None

# What to wait when a 429 arrives without a usable Retry-After. Measured, the
# endpoint does send one (an integer count of seconds), so this is the belt to
# that braces: anything other than a sane number falls back to a minute rather
# than to zero, which would retry straight into the limit.
_ENERGY_CHARTS_FALLBACK_COOLDOWN = timedelta(seconds=60)

# Refuse a Retry-After longer than this. The header is a hint from a server we
# do not control, and a wild value (or a units mix-up) would otherwise park the
# fallback for the rest of the year.
_ENERGY_CHARTS_MAX_COOLDOWN = timedelta(minutes=15)


def _retry_after(value: str | None) -> timedelta:
    """How long a 429's ``Retry-After`` asks us to wait.

    RFC 9110 allows a delay in seconds or an HTTP-date; energy-charts sends
    seconds (measured: ``retry-after: 29``). Anything else (absent, a date,
    a negative, nonsense) takes the fallback wait. The count is capped so a
    hostile or mistaken value cannot park the source indefinitely, and capped
    as a count: a timedelta past 999999999 days raised OverflowError instead.
    """
    try:
        seconds = int((value or "").strip())
    except ValueError:
        return _ENERGY_CHARTS_FALLBACK_COOLDOWN
    if seconds <= 0:
        return _ENERGY_CHARTS_FALLBACK_COOLDOWN
    return timedelta(seconds=min(seconds, _ENERGY_CHARTS_MAX_COOLDOWN.total_seconds()))


class EnergyChartsClient:
    """Keyless BE day-ahead client, used only when ENTSO-E is unreachable.

    Same contract as ``EntsoeClient.fetch_day_ahead``: slot-start (UTC) ->
    EUR/kWh, aggregated to the hour unless ``quarter_hourly``. The upstream
    publishes EUR/MWh on whatever grid the auction cleared on, so a pre-2025
    range comes back hourly and a current one quarter-hourly, exactly as the
    ENTSO-E path already handles.

    Unlike ENTSO-E this returns ONE series, never a PT60M and a PT15M for the
    same period, so there is no resolution-blending hazard to guard against
    here: the hour is simply the mean of whatever slots fall inside it.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def fetch_day_ahead(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        """Fetch BE day-ahead prices in EUR/kWh for the given UTC window.

        Honours the rate limit the endpoint publishes. A 429 carries a
        ``Retry-After``, and the documentation asks clients to obey it rather
        than assume a fixed rate, because the limit is tuned down under load.
        Until it expires this refuses without a request: sending one anyway
        cannot succeed, and every attempt inside the window is what the server
        is counting.
        """
        global _energy_charts_retry_at

        now = dt_util.utcnow()
        if _energy_charts_retry_at is not None:
            if now < _energy_charts_retry_at:
                wait = (_energy_charts_retry_at - now).total_seconds()
                raise EntsoeError(
                    f"energy-charts: rate limited, not retrying for {wait:.0f}s"
                )
            _energy_charts_retry_at = None
        # The endpoint windows on the Brussels day and takes plain dates,
        # inclusive at both ends. Callers hand us UTC instants anchored on
        # Home Assistant's midnight, so resolve the Brussels days they span
        # and trim the response back to the exact window afterwards. Asked in
        # Home Assistant's own days, one set to UTC or London never got the
        # last hour of the last day. `end` is exclusive for us, so step back
        # inside it before taking its date.
        start_day = period_start.astimezone(BELGIAN_TIME).date()
        end_day = (period_end - timedelta(seconds=1)).astimezone(BELGIAN_TIME).date()
        if end_day < start_day:
            return {}
        params = {
            "bzn": ENERGY_CHARTS_BE_ZONE,
            "start": start_day.isoformat(),
            "end": end_day.isoformat(),
        }
        try:
            async with checked_request(
                self._session, ENERGY_CHARTS_URL, params=params, timeout=30
            ) as resp:
                if resp.status == 429:
                    cooldown = _retry_after(resp.headers.get("Retry-After"))
                    _energy_charts_retry_at = now + cooldown
                    raise EntsoeError(
                        "energy-charts HTTP 429: rate limited, "
                        f"waiting {cooldown.total_seconds():.0f}s"
                    )
                if resp.status >= 400:
                    body = await read_text_capped(resp, ENERGY_CHARTS_URL)
                    _answered(f"energy-charts HTTP {resp.status}", body)
                    raise EntsoeError(f"energy-charts HTTP {resp.status}")
                payload = await read_text_capped(resp, ENERGY_CHARTS_URL)
        except (aiohttp.ClientError, TimeoutError, ExtractorError) as err:
            raise EntsoeError(f"energy-charts: {error_text(err)}") from err

        return await asyncio.to_thread(
            _parse_energy_charts, payload, period_start, period_end, quarter_hourly
        )


class SmardClient:
    """Keyless BE day-ahead client on SMARD, the second fallback.

    Same contract as ``EnergyChartsClient.fetch_day_ahead``. SMARD is the
    Bundesnetzagentur's portal and the source energy-charts republishes, so
    it answers with the same prices while being a separate service: one of
    the two being down does not take the other with it.

    A window costs the index plus one file per week it touches, fetched one
    after another: two requests for the live curve, about 44 for a year.
    No rate limit has been seen or announced, so a 429 is an ordinary
    failure here rather than a cooldown.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _get_json(self, url: str) -> object:
        try:
            async with checked_request(self._session, url, timeout=30) as resp:
                if resp.status >= 400:
                    raise EntsoeError(f"smard HTTP {resp.status}")
                body = await read_text_capped(resp, url)
        except (aiohttp.ClientError, TimeoutError, ExtractorError) as err:
            raise EntsoeError(f"smard: {error_text(err)}") from err
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as err:
            # A JSONDecodeError, a ValueError of its own on an integer of
            # more than 4300 digits, or a RecursionError on a body nested
            # deeper than the decoder's stack: none of them an EntsoeError
            # the fallback goes on past.
            _answered(f"smard {url}", body)
            raise EntsoeError("smard: non-JSON response") from err

    async def fetch_day_ahead(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        quarter_hourly: bool = False,
    ) -> dict[datetime, float]:
        """Fetch BE day-ahead prices in EUR/kWh for the given UTC window."""
        index = await self._get_json(f"{SMARD_BE_URL}/index_quarterhour.json")
        stamps = index.get("timestamps") if isinstance(index, dict) else None
        if not isinstance(stamps, list):
            raise EntsoeError("smard: index carried no timestamps")
        weeks = sorted(t for t in stamps if type(t) is int)
        if not weeks:
            # The strict zip below raises a ValueError on an empty list, and
            # no caller of the fallback catches one.
            raise EntsoeError("smard: index carried no week stamp")
        start_ms = period_start.timestamp() * 1000
        end_ms = period_end.timestamp() * 1000
        # A week file runs from its own stamp to the next one's.
        wanted = [
            week
            for week, after in zip(weeks, [*weeks[1:], math.inf], strict=True)
            if week < end_ms and after > start_ms
        ]
        points: list[tuple[object, object]] = []
        for week in wanted:
            doc = await self._get_json(
                f"{SMARD_BE_URL}/4996_DE_quarterhour_{week}.json"
            )
            series = doc.get("series") if isinstance(doc, dict) else None
            if not isinstance(series, list):
                raise EntsoeError("smard: week file carried no series")
            points.extend(
                (point[0], point[1])
                for point in series
                if isinstance(point, list) and len(point) == 2
            )
        return await asyncio.to_thread(
            _bucket_slots,
            points,
            period_start,
            period_end,
            quarter_hourly,
            millis=True,
            quarters_from=SMARD_QUARTERS_FROM,
        )


def _parse_energy_charts(
    body: str,
    period_start: datetime,
    period_end: datetime,
    quarter_hourly: bool,
) -> dict[datetime, float]:
    """Parse an energy-charts /price payload into slot-start -> EUR/kWh.

    A range the upstream holds no data for answers 200 with a PLAIN-TEXT body
    ("end must be >= start"), not JSON and not an error status, so the decode
    failure is the only thing standing between that and an uncaught exception
    out of the coordinator tick.
    """
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError) as err:
        # As SmardClient._get_json reads it: past the decode errors, the
        # integer of more than 4300 digits and the body nested too deep.
        _answered("energy-charts", body)
        raise EntsoeError("energy-charts: non-JSON response") from err
    if not isinstance(doc, dict):
        raise EntsoeError("energy-charts: response was not an object")
    # The answer names its unit ("EUR / MWh" on 15 November 2026), and the
    # prices are read on that scale: one in any other would bill every spot
    # leg at a thousandth or a tenth of itself, inside every bound. An answer
    # that names none is read as before, as SMARD's always is.
    unit = doc.get("unit")
    if unit is not None and unit != ENERGY_CHARTS_UNIT:
        raise EntsoeError(
            f"energy-charts: prices in another unit than {ENERGY_CHARTS_UNIT}"
        )
    seconds = doc.get("unix_seconds")
    prices = doc.get("price")
    if not isinstance(seconds, list) or not isinstance(prices, list):
        raise EntsoeError("energy-charts: response carried no price series")
    # Truncated to the shorter of the two if the answer is malformed.
    return _bucket_slots(
        zip(seconds, prices, strict=False), period_start, period_end, quarter_hourly
    )


def _bucket_slots(
    points: Iterable[tuple[object, object]],
    period_start: datetime,
    period_end: datetime,
    quarter_hourly: bool,
    *,
    millis: bool = False,
    quarters_from: datetime | None = None,
) -> dict[datetime, float]:
    """Keyless (timestamp, EUR/MWh) points into slot-start -> EUR/kWh.

    Shared by energy-charts (seconds) and SMARD (``millis``). A slot before
    ``quarters_from`` is always an hour: SMARD repeats the hour's price in
    each quarter before the 15-minute MTU, where energy-charts publishes the
    hour itself.
    """
    # Bucket per slot, then mean. Same shape as the ENTSO-E parser so the
    # sources are interchangeable to every caller.
    sums: dict[datetime, float] = {}
    counts: dict[datetime, int] = {}
    for raw_when, raw_price in points:
        stamp, price = finite_number(raw_when), finite_number(raw_price)
        if stamp is None or price is None:
            # A gap is published as null. Skipping leaves the slot absent,
            # which every caller already reads as "no data for that slot".
            # json.loads also accepts the NaN / Infinity / -Infinity literals,
            # overflows a long float literal like 1e400 to inf, and reads an
            # integer literal of 309 digits or more as an int no float holds,
            # which float() raised OverflowError on, out of the fallback and
            # the tick. The XML parser rejects these (see parse_day_ahead_xml)
            # and this one has to as well, because the two sources are
            # interchangeable to every caller downstream: the value spreads
            # through factor*spot + base, through _mean_of_month into a
            # spot-monthly contract's whole flat rate, and through the
            # backfill into recorder statistics, which outlive the response
            # that carried it. Each is skipped like a gap: an unusable point
            # costs its own slot, not the whole window.
            continue
        try:
            when = datetime.fromtimestamp(stamp / (1000.0 if millis else 1.0), UTC)
        except (OverflowError, OSError, ValueError):
            # Finite but not an instant the platform can represent (1e18, or
            # a negative year): skipped like a null gap, so the point costs
            # its own slot rather than escaping as a bare error the fallback
            # path does not catch.
            continue
        if not period_start <= when < period_end:
            # The request is day-granular, so the response overhangs the
            # asked-for window whenever it does not start at local midnight.
            continue
        quarter = quarter_hourly and (quarters_from is None or when >= quarters_from)
        slot = when if quarter else when.replace(minute=0, second=0, microsecond=0)
        sums[slot] = sums.get(slot, 0.0) + price / 1000.0
        counts[slot] = counts.get(slot, 0) + 1
    return {slot: sums[slot] / counts[slot] for slot in sums}


# How a spot fetch failure starts, with a key and on the keyless sources
# alone. The coordinator clears last_error on the next good fetch only when
# it holds one of these, so a card fetch's error is left for its own path.
SPOT_ERROR_PREFIXES: tuple[str, ...] = ("ENTSO-E:", "day-ahead:")


async def fetch_day_ahead_or_fallback(
    api_key: str | None,
    session: aiohttp.ClientSession,
    period_start: datetime,
    period_end: datetime,
    *,
    quarter_hourly: bool = False,
) -> tuple[dict[datetime, float], str]:
    """Day-ahead prices plus the sources that supplied them.

    ENTSO-E stays the source of record. The keyless sources, energy-charts
    then SMARD, answer for the local days ENTSO-E did not: all of them when
    it could not be reached, or the ones its answer left out. The source
    names every contributor, joined by ``+``, such as ``entsoe+smard``. An
    ``EntsoeAuthError`` is deliberately NOT caught: a rejected or exhausted
    token has to keep raising its Repairs card, and quietly papering over it
    with a keyless source is how an entry runs for months on a credential
    its owner never renews.

    Without ``api_key`` ENTSO-E is not asked and the keyless sources answer
    for the whole window, which is what an entry on the keyless setting
    fetches. A failure then reads ``day-ahead: <each cause>``.

    Not used by the config flow's key check. That check exists to tell an
    invalid key from an unreachable server, and a fallback that answered for
    it would let a user finalise an entry whose key never worked.
    """
    if not api_key:
        prices, sources, errors = await fill_missing_days(
            session, {}, period_start, period_end, quarter_hourly
        )
        if not prices:
            cause = "; ".join(errors) or "no prices for the window"
            raise EntsoeError(f"day-ahead: {cause}")
        return prices, "+".join(sources)
    client = EntsoeClient(api_key, session)
    primary: EntsoeError | None = None
    try:
        answered = await client.fetch_day_ahead(
            period_start, period_end, quarter_hourly=quarter_hourly
        )
    except EntsoeAuthError:
        raise
    except EntsoeError as err:
        primary = err
        answered = {}
        _LOGGER.debug("ENTSO-E unavailable (%s); trying the keyless fallback", err)
    prices, sources, errors = await fill_missing_days(
        session, answered, period_start, period_end, quarter_hourly
    )
    if primary is None:
        contributors = (["entsoe"] if answered else []) + sources
        return prices, "+".join(contributors) or "entsoe"
    if not prices:
        # Both messages travel together. When the fallback fails too this is
        # what reaches last_error and the log, and the ENTSO-E half is the
        # half that explains the outage: reporting only "energy-charts:
        # non-JSON response" for a day ENTSO-E spent returning 503 sends the
        # reader after the wrong service entirely. Raised rather than
        # returned empty so the caller's EntsoeError path decides what to
        # degrade to.
        cause = "; ".join(errors) or "returned no prices for the window"
        raise EntsoeError(f"ENTSO-E: {primary}; fallback: {cause}")
    return prices, "+".join(sources)


# ---- one keyless curve per installation ------------------------------------


# The recent days this process already holds from a keyless source, shared by
# every entry: the Belgian day-ahead is one curve whoever asks, and these are
# free services every installation leans on as its backup. Yesterday on only,
# which is what the live ticks of several entries keep asking for; a backfill's
# year is asked once and kept per entry. Stored on the auction's own grid with
# the source that answered, and only once whole.
_shared_days: dict[date, tuple[str, dict[datetime, float]]] = {}

# A recent day a source just had nothing for, with when and why: tomorrow
# before the auction is out. That source is not asked for it again for
# _MISS_TTL, so entries ticking a few minutes apart do not each ask in turn.
_missed_days: dict[tuple[str, date], tuple[datetime, str]] = {}
_MISS_TTL = timedelta(minutes=20)

# Keyless requests in flight. Entries refreshing at once, every one of them at
# startup, await the same request rather than each spending energy-charts'
# two a minute.
_inflight: dict[
    tuple[str, datetime, datetime], asyncio.Future[dict[datetime, float]]
] = {}


def _local_day_hours(day: date) -> int:
    """The hours the local day ``day`` has: 23 on the spring-forward day, 25
    on the fall-back Sunday, 24 otherwise.

    A day is shared only once it holds all of them. One with fewer is still
    being published, has gaps, or was cut by a request that did not start at
    local midnight, and would be served short to every entry. Timestamps,
    because two datetimes in one zone subtract as wall clocks.
    """
    start = dt_util.start_of_local_day(day).timestamp()
    end = dt_util.start_of_local_day(day + timedelta(days=1)).timestamp()
    return round((end - start) / 3600)


def _on_grid(
    slots: dict[datetime, float], quarter_hourly: bool
) -> dict[datetime, float]:
    """Slots on the auction's grid, as the caller bills them.

    An hour is the mean of the slots inside it, summed in time order, which is
    the arithmetic the parsers apply when asked for hours directly, so a
    shared answer prices to the same float as a request of its own.
    """
    if quarter_hourly:
        return dict(slots)
    sums: dict[datetime, float] = {}
    counts: dict[datetime, int] = {}
    for slot, value in slots.items():
        hour = slot.replace(minute=0, second=0, microsecond=0)
        sums[hour] = sums.get(hour, 0.0) + value
        counts[hour] = counts.get(hour, 0) + 1
    return {hour: sums[hour] / counts[hour] for hour in sums}


def _settle(
    key: tuple[str, datetime, datetime],
) -> Callable[[asyncio.Future[dict[datetime, float]]], None]:
    def done(future: asyncio.Future[dict[datetime, float]]) -> None:
        _inflight.pop(key, None)
        # Read here so a request whose every waiter was cancelled does not
        # log "exception was never retrieved".
        if not future.cancelled():
            future.exception()

    return done


async def _keyless_fetch(
    name: str,
    client: type[EnergyChartsClient | SmardClient],
    session: aiohttp.ClientSession,
    start: datetime,
    end: datetime,
) -> dict[datetime, float]:
    """One request per window and source at a time, on the auction's grid."""
    key = (name, start, end)
    pending = _inflight.get(key)
    if pending is None:
        pending = asyncio.ensure_future(
            client(session).fetch_day_ahead(start, end, quarter_hourly=True)
        )
        _inflight[key] = pending
        pending.add_done_callback(_settle(key))
    # Shielded: one caller giving up must not cancel the request the others
    # are waiting on.
    return await asyncio.shield(pending)


async def fill_missing_days(
    session: aiohttp.ClientSession,
    prices: dict[datetime, float],
    period_start: datetime,
    period_end: datetime,
    quarter_hourly: bool,
) -> tuple[dict[datetime, float], list[str], list[str]]:
    """Fill the local days ``prices`` leaves out from the keyless sources.

    Returns the prices, the sources that added any, in the order they are
    asked whichever day each served, and each failure. Every source is asked
    only for the days still empty, from the first of them to the window's
    end, and kept for those days alone, so a day already held keeps the
    source that served it. A recent day another entry already fetched is
    taken from the installation's shared days without a request.

    ENTSO-E answering for today while tomorrow is not published yet is a
    success, and without this tomorrow stayed empty until ENTSO-E caught up
    though the keyless sources already carried it. A day held in part is not
    filled. A source that fails or has nothing yet adds nothing, and the
    next tick asks again.
    """
    day = dt_util.as_local(period_start).date()
    last = dt_util.as_local(period_end - timedelta(seconds=1)).date()
    held = {dt_util.as_local(slot).date() for slot in prices}
    missing: set[date] = set()
    while day <= last:
        if day not in held:
            missing.add(day)
        day += timedelta(days=1)
    now = dt_util.utcnow()
    recent = dt_util.now().date() - timedelta(days=1)
    for old in [d for d in _shared_days if d < recent]:
        del _shared_days[old]
    for old_key in [k for k in _missed_days if k[1] < recent]:
        del _missed_days[old_key]
    sources: set[str] = set()
    errors: list[str] = []
    for day in sorted(missing & _shared_days.keys()):
        name, slots = _shared_days[day]
        shared = {
            slot: value
            for slot, value in _on_grid(slots, quarter_hourly).items()
            if period_start <= slot < period_end
        }
        if shared:
            prices = {**prices, **shared}
            missing.discard(day)
            sources.add(name)
    keyless: tuple[tuple[str, type[EnergyChartsClient | SmardClient]], ...] = (
        ("energy-charts", EnergyChartsClient),
        ("smard", SmardClient),
    )
    for name, client in keyless:
        if not missing:
            break
        marks = [_missed_days.get((name, d)) for d in missing]
        fresh = [m for m in marks if m is not None and now - m[0] < _MISS_TTL]
        if len(fresh) == len(marks):
            errors.append(fresh[0][1])
            continue
        start = max(
            period_start, dt_util.start_of_local_day(min(missing)).astimezone(UTC)
        )
        try:
            answer = await _keyless_fetch(name, client, session, start, period_end)
        except EntsoeError as err:
            _LOGGER.debug("%s left %s unpriced: %s", name, sorted(missing), err)
            errors.append(str(err))
            # Tomorrow alone: today is out, so a request that failed is a
            # source or a network down, and a setup retried seconds after a
            # start with no network was refused from here for 20 minutes.
            for d in missing:
                if d > dt_util.now().date():
                    _missed_days[(name, d)] = (now, str(err))
            continue
        by_day: dict[date, dict[datetime, float]] = {}
        for slot, value in answer.items():
            by_day.setdefault(dt_util.as_local(slot).date(), {})[slot] = value
        for d, slots in by_day.items():
            hours = {slot.replace(minute=0) for slot in slots}
            if d >= recent and len(hours) >= _local_day_hours(d):
                _shared_days[d] = (name, slots)
        for d in missing - by_day.keys():
            if d >= recent:
                _missed_days[(name, d)] = (now, f"{name}: no prices for {d}")
        extra = {
            slot: value
            for slot, value in _on_grid(answer, quarter_hourly).items()
            if dt_util.as_local(slot).date() in missing
        }
        if not extra:
            continue
        prices = {**prices, **extra}
        missing -= {dt_util.as_local(slot).date() for slot in extra}
        sources.add(name)
    # Named once each and always in this order: a day taken from the shared
    # days and the next fetched from the same source read
    # "energy-charts+energy-charts", and the label flipping between ticks
    # logged a source change that never happened.
    named = [name for name, _client in keyless if name in sources]
    return dict(sorted(prices.items())), named, errors
