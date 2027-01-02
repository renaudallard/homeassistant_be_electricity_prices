#!/usr/bin/env python3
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

"""Live end-to-end check of every supplier extractor.

Walks every (supplier, contract) tuple, hits the supplier's real
publication, parses the result, and verifies the snapshot is structurally
sane: energy populated, expected DSO keys present, taxes populated, rates
inside loose plausibility bounds. Runs every check, prints a markdown
report to stdout and exits bit-coded: 1 for an extractor failure, 2 for a
catalog signal, 4 for a drift alert, or 8 when the harness itself crashed.

Run by ``.github/workflows/live_check.yml`` daily; on persistent failure
the workflow opens or updates a GitHub issue with this report attached.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util as iu
import io
import itertools
import json
import re
import sys
import time
import traceback
import types
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import partial
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.util import dt as dt_util

sys.path.insert(0, str(Path(__file__).resolve().parent))
# scripts/ is not a package, so it is put on sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import card_finder  # type: ignore[import-not-found]
import month_jump  # type: ignore[import-not-found]
from card_texts import StoredTexts, read_text  # type: ignore[import-not-found]

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "be_electricity_prices"


# Every supplier the live check covers, in report order. The single list the
# loader, the module map and the gather are all driven from: these used to be
# five parallel enumerations, and _load_providers returned a bare 15-tuple that
# _run destructured BY POSITION. Inserting a supplier into one list and not the
# other silently rebound every module after the insertion point, so the check
# would fetch one supplier's card and assert it under another's name while
# reporting green.
_SUPPLIERS: tuple[str, ...] = (
    "eneco",
    "cociter",
    "dats24",
    "ebem",
    "ecofix",
    "ecopower",
    "engie",
    "luminus",
    "mega",
    "totalenergies",
    "trevion",
    "bolt",
    "octaplus",
    "frank",
    "energiebe",
    "energyvision",
    "energyknights",
    "aspiravi",
    "social",
    "elegant",
    "dots",
    "belvus",
    "wasewind",
)


def _load_providers() -> dict[str, types.ModuleType]:
    """Load the providers package without dragging Home Assistant into scope.

    Keyed by supplier id: ``_check_catalogs`` indexes it by name, and a dict
    cannot be destructured into the wrong variables the way the old positional
    tuple could.
    """
    parent = types.ModuleType("be_pkg")
    parent.__path__ = [str(PKG)]
    sys.modules["be_pkg"] = parent
    prov = types.ModuleType("be_pkg.providers")
    prov.__path__ = [str(PKG / "providers")]
    sys.modules["be_pkg.providers"] = prov

    def _load(name: str, path: Path) -> types.ModuleType:
        spec = iu.spec_from_file_location(name, str(path))
        assert spec is not None and spec.loader is not None
        mod = iu.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    const = _load("be_pkg.const", PKG / "const.py")
    global _FLUVIUS_KEYS, _WALLONIA_DSO_KEYS, _BRUSSELS_DSO_KEYS
    global _VAT_RATE_REDUCED
    global _MAX_WELCOME_CREDIT_MONTHS
    _FLUVIUS_KEYS = const.FLUVIUS_KEYS
    _WALLONIA_DSO_KEYS = const.WALLONIA_DSO_KEYS
    _BRUSSELS_DSO_KEYS = const.BRUSSELS_DSO_KEYS
    _VAT_RATE_REDUCED = const.VAT_RATE_REDUCED
    _MAX_WELCOME_CREDIT_MONTHS = const.MAX_QUOTED_WELCOME_WAIT_MONTHS
    _EXPECTED_DSOS.update(
        {
            "flanders": const.FLUVIUS_KEYS,
            "wallonia": const.WALLONIA_DSO_KEYS,
            "brussels": const.BRUSSELS_DSO_KEYS,
        }
    )

    base = _load("be_pkg.providers.base", PKG / "providers" / "base.py")
    # Bind the rate classes for isinstance-based validation in
    # _validate_energy. They live in _rates, which base and every provider
    # import through the package, so import_module hands back that one copy;
    # loading the file a second time would mint classes no card is built with.
    rates = importlib.import_module("be_pkg.providers._rates")
    global _RATE_FIXED, _RATE_VARIABLE, _RATE_DYNAMIC, _RATE_TOU, _RATE_IMPACT
    global _RATE_SPOT_MONTHLY
    _RATE_FIXED = rates.FixedRates
    _RATE_VARIABLE = rates.VariableRates
    _RATE_DYNAMIC = rates.DynamicRates
    _RATE_TOU = rates.TimeOfUseRates
    _RATE_IMPACT = rates.ImpactRates
    _RATE_SPOT_MONTHLY = rates.SpotMonthlyRates
    pdf = _load("be_pkg.providers._pdf", PKG / "providers" / "_pdf.py")
    global _fetch_error_heals, _fetch_text, _EXTRACTOR_ERROR, _render_through
    global _memoise_text_fetches, _checked_request
    # The readers' render seam, from the copy of _pdf the providers loaded
    # here actually consult; the real package's would be a different
    # ContextVar and the hook would never be seen.
    _render_through = pdf.render_through
    _memoise_text_fetches = pdf.memoise_text_fetches
    _fetch_error_heals = pdf.is_transient_fetch_error
    _fetch_text = pdf.fetch_text
    _checked_request = pdf.checked_request
    # The providers read every body through this copy's read_capped, looked
    # up at call time, so wrapping it here counts the bytes of all of them.
    setattr(pdf, "read_capped", _counting_reads(pdf.read_capped))  # noqa: B010
    global _parse_vreg_ceiling
    # The extractors' own reader, so the consensus row below sees exactly what
    # a card gives the parser rather than a second pattern that could drift.
    _parse_vreg_ceiling = importlib.import_module(
        "be_pkg.providers._parse"
    ).parse_vreg_network_ceiling
    _EXTRACTOR_ERROR = base.ExtractorError
    # The integration is loaded under a synthetic ``be_pkg`` package, so a
    # plain ``import custom_components...`` does NOT work here: it raises
    # ModuleNotFoundError, and the first version of the spot-fallback check
    # did exactly that and never ran.
    api = _load("be_pkg.api", PKG / "api.py")
    global _ENERGY_CHARTS_CLIENT, _SMARD_CLIENT, _FETCH_TARIFF_SHEET
    global _READ_ANALOG_SURCHARGE, _FLUVIUS_AREAS
    _ENERGY_CHARTS_CLIENT = api.EnergyChartsClient
    _SMARD_CLIENT = api.SmardClient
    # The integration's own reader of Fluvius's sheet, for the same reason.
    fluvius = _load("be_pkg.fluvius", PKG / "fluvius.py")
    _FETCH_TARIFF_SHEET = fluvius._fetch_sheet
    # And its reader of each area's analog kWh rate, over the areas it knows.
    _READ_ANALOG_SURCHARGE = fluvius.read_analog_surcharge
    _FLUVIUS_AREAS = tuple(fluvius._AREA_SLUGS.values())
    # And the readers a custom entry takes its whole network from in each
    # region, which the network sheet rows hold against the cards.
    global _READ_AREA_TERMS, _FLUVIUS_AREA_KEYS, _READ_BRUGEL_NETWORK
    global _READ_CWAPE_LISTING, _READ_CWAPE_NETWORK, _CWAPE_DSOS
    _READ_AREA_TERMS = fluvius.read_area_terms
    _FLUVIUS_AREA_KEYS = dict(fluvius._AREA_SLUGS)
    _READ_BRUGEL_NETWORK = _load("be_pkg.brugel", PKG / "brugel.py").read_network_terms
    cwape = _load("be_pkg.cwape", PKG / "cwape.py")
    _READ_CWAPE_LISTING = cwape.read_listing
    _READ_CWAPE_NETWORK = cwape.read_network
    _CWAPE_DSOS = tuple(cwape._OPERATORS)
    # And the hours it bills by, which the schedule watch holds against what
    # the operators publish.
    global _DAY_NIGHT, _IMPACT_BAND
    _DAY_NIGHT = _load("be_pkg.day_night", PKG / "day_night.py")
    _IMPACT_BAND = _load("be_pkg.pricing", PKG / "pricing.py").dso_impact_band
    # And the VAT table it grosses a figure on a card stating no rate with,
    # the copy the providers import, which _check_vat_table fills.
    global _VAT_RATES
    _VAT_RATES = importlib.import_module("be_pkg.vat_rates")
    # And the ceilings it holds the regional green levies of an archived row
    # to, which _expect_regional_levies holds every card to.
    global _REGIONAL_LEVY_CEILINGS
    _REGIONAL_LEVY_CEILINGS = importlib.import_module(
        "be_pkg.snapshot_figures"
    ).REGIONAL_LEVY_CEILINGS
    # And its reader of the excise law, the copy the providers bill from,
    # which _check_excise_law fills, with the month the law struck the
    # energy contribution from.
    global _EXCISE_LAW, _CONTRIBUTION_ZEROED_FROM
    _EXCISE_LAW = importlib.import_module("be_pkg.excise_law")
    _CONTRIBUTION_ZEROED_FROM = const.FEDERAL_CONTRIBUTION_ZEROED_FROM
    # And its tag stripper, the one the excise law reads Justel with, which
    # _page_text reads the operators' pages with.
    global _strip_tags
    _strip_tags = importlib.import_module("be_pkg.providers._markup").strip_tags
    loaded = {
        supplier: _load(
            f"be_pkg.providers.{supplier}", PKG / "providers" / f"{supplier}.py"
        )
        for supplier in _SUPPLIERS
    }
    # The candidates the integration reads a moved card from, bound to the
    # suppliers just loaded: the card finder reports from them, and a copy
    # left from an earlier load would read that load's registries.
    _load("be_pkg.providers._moved", PKG / "providers" / "_moved.py")
    # Every module must be the supplier it is filed under. The old positional
    # unpack could bind a module to the wrong name and still report green, so
    # make that impossible rather than merely unlikely: the extractor knows its
    # own id, and a mismatch means the list and the filenames have diverged.
    mismatched = {
        supplier: mod.EXTRACTOR.id
        for supplier, mod in loaded.items()
        if mod.EXTRACTOR.id != supplier
    }
    if mismatched:
        raise RuntimeError(f"provider module / supplier id mismatch: {mismatched}")
    _DEPRECATED_UNTIL.update(
        {
            supplier: mod.EXTRACTOR.deprecated_until
            for supplier, mod in loaded.items()
            if getattr(mod.EXTRACTOR, "deprecated_until", None) is not None
        }
    )
    _WITHDRAWN_CONTRACTS.update(
        {
            c.id: c.withdrawn
            for mod in loaded.values()
            for c in mod.EXTRACTOR.contracts
            if getattr(c, "withdrawn", None) is not None
        }
    )
    _DECLARED_SWEEP_COST.update(
        {supplier: mod.EXTRACTOR.sweep_cost_s for supplier, mod in loaded.items()}
    )
    return loaded


@dataclass
class Check:
    label: str
    ok: bool
    detail: str = ""
    # "extractor" -> a fetch / parse regression, the spot fallback and the
    #                card freshness check included, or a check phase that
    #                crashed; opens the existing issue
    # "catalog"   -> a new product detected at the supplier, or a
    #                discovery that failed; opens a
    #                separate issue so the two failure modes don't get
    #                conflated in one thread.
    # "tax"       -> a supplier's federal tax block disagrees with the
    #                month's consensus. Shares the catalog exit bit, since
    #                neither is this repository's bug to fix and neither
    #                should fail a pull request, but it is reported in its
    #                own file and files its own issue: a run with no new
    #                product at all was opening one titled "new supplier
    #                products detected".
    # "network"   -> a supplier's regulated network figure disagrees with
    #                the month's consensus for its DSO. Same bit as "tax",
    #                own report and own issue, because it is billed as
    #                printed where a tax block is billed from the law.
    # "jump"      -> a card's figure moved far from its contract's card of
    #                the month before. Same bit, own report and own issue:
    #                a misread or the supplier's change, read on both cards.
    kind: str = "extractor"
    # A failure that is real but KNOWN and unactionable: the supplier
    # publishes its card as page images, so no parser change can read it.
    # Still reported, still visibly failing in the table, but it does not
    # set the extractor bit, otherwise one such supplier fails every run
    # forever, exhausts the workflow's retry loop, and refiles a fresh
    # issue each time the last one is closed. Set by _record from the
    # exception type, so it tracks the current card rather than a
    # hardcoded supplier list.
    expected: bool = False
    # For a row that passed only because its page did not read, the scope it
    # could not judge: its own label unless it covers other rows. Set by
    # _record_unjudged; _unevaluated_scopes names it, so the retry loop keeps
    # a failure it already holds there.
    unjudged: str = ""


CHECKS: list[Check] = []

# Populated from custom_components.be_electricity_prices.const at startup.
# Each supplier's declared per-card sweep cost, filled by _load_providers.
_DECLARED_SWEEP_COST: dict[str, float] = {}

# Declared here so module-load doesn't fail before _load_providers() runs.
_FLUVIUS_KEYS: frozenset[str] = frozenset()
_WALLONIA_DSO_KEYS: frozenset[str] = frozenset()
_BRUSSELS_DSO_KEYS: frozenset[str] = frozenset()
# Filled from const.py by the loader above, like the DSO key sets.
_VAT_RATE_REDUCED: float = 0.06
# The package's vat_rates and excise_law, bound by the loader above.
_VAT_RATES: Any = None
_EXCISE_LAW: Any = None
# The package's ceilings on the regional green levies, bound by the loader.
_REGIONAL_LEVY_CEILINGS: dict[str, float] = {}
_CONTRIBUTION_ZEROED_FROM: tuple[int, int] = (2026, 8)
# How many cards have to PRINT the sentence before a disagreeing majority
# among them is read as the regulator having moved. Two is the smallest number
# that is a fleet rather than a card. Counted on the cards seen and not on the
# cards that agree: a fleet-wide move leaves nothing in agreement, and a gate
# on the agreeing side cannot open in exactly the case worth reporting.
_VREG_CONSENSUS_QUORUM: int = 2


def _no_vreg_ceiling(_text: str) -> float | None:
    """Placeholder until ``_load_providers`` swaps in the extractors' reader."""
    return None


_parse_vreg_ceiling: Callable[[str], float | None] = _no_vreg_ceiling

# The DSO set and the renewables field a region's card must carry. Seven
# checks each restated these as local literals, in two arity groups, and the
# only thing separating a two-region supplier's map from a three-region one
# was whether the Brussels row was present, so a supplier that gained
# Brussels had to have its map remembered as well as its region tuple.
_EXPECTED_DSOS: dict[str, frozenset[str]] = {}
_RENEWABLES_FIELD: dict[str, str] = {
    "flanders": "flanders_renewables",
    "wallonia": "wallonia_renewables",
    "brussels": "brussels_renewables",
}

# Rate-class references bound by _load_providers; ``object`` placeholder
# until startup so isinstance() in _validate_energy still type-checks
# pre-load (it runs only after _load_providers, but mypy walks both
# paths). Bound to the actual _rates.FixedRates / VariableRates /
# DynamicRates / TimeOfUseRates / ImpactRates / SpotMonthlyRates classes
# once the providers package is loaded.
_RATE_FIXED: type = object
_RATE_VARIABLE: type = object
_RATE_DYNAMIC: type = object
_RATE_TOU: type = object
_RATE_IMPACT: type = object
_RATE_SPOT_MONTHLY: type = object


# Bound by _load_providers to providers/_pdf.render_through; a no-op until then.
_render_through: Any = None


# Bound the same way to providers/_pdf.memoise_text_fetches; memoises
# nothing until then.
def _memoise_text_fetches(_store: dict[str, str]) -> AbstractContextManager[None]:
    return nullcontext()


# Bound by _load_providers to providers/_pdf.is_transient_fetch_error so
# _fetch_with_retry shares the coordinator's transient/permanent split
# rather than duplicating it. Placeholder until the providers package loads.
def _fetch_error_heals(_message: str) -> bool:
    return False


# What aiohttp's error for a certificate the client cannot verify names,
# inside the network error the fetch helpers wrap it in.
_CERTIFICATE_REFUSED = "SSLCertVerificationError"


def _is_transient_fetch_error(message: str) -> bool:
    """The coordinator's split, except that a certificate the client cannot
    verify is never transient. The fetch helpers wrap it as a network error,
    but a host that changed its chain stays unverifiable until a release
    ships what verifies it, as api.atrias.be's did for the gas integration
    on 10 November 2026: such a row fails rather than passing as not
    fetched."""
    return _CERTIFICATE_REFUSED not in message and _fetch_error_heals(message)


# Bound by _load_providers to providers/_pdf.fetch_text, so the freshness
# probe can read a supplier's listing page directly rather than reaching
# into whichever provider module happens to re-export the helper.
async def _fetch_text(_session: aiohttp.ClientSession, _url: str) -> str:
    raise RuntimeError("providers not loaded")


# Bound by _load_providers to providers/_pdf.checked_request, so a HEAD the
# live check sends itself follows a redirect only where the fetches would.
_checked_request: Any = None


# supplier -> its own EXTRACTOR.deprecated_until, bound by _load_providers.
# Read from the registry rather than restated here so a withdrawal date is
# declared in exactly one place and the checks below expire with it.
_DEPRECATED_UNTIL: dict[str, date] = {}
# contract id -> its Contract.withdrawn, bound the same way: a product the
# supplier stopped selling, whose last card stays up and stays stale.
_WITHDRAWN_CONTRACTS: dict[str, date] = {}


# Bound by _load_providers to providers/base.ExtractorError. The freshness
# probe catches ONLY this, so a page that will not load stays a pass while a
# renamed symbol or a changed signature surfaces as a failure.
_EXTRACTOR_ERROR: type[Exception] = RuntimeError
# Bound by _load_providers to api.EnergyChartsClient. The spot-fallback check
# exercises OUR client rather than the endpoint alone, so an upstream that
# changes shape under it fails here instead of silently at a user's next
# ENTSO-E outage.
_ENERGY_CHARTS_CLIENT: Any = None
# Bound by _load_providers to api.SmardClient, the second keyless source.
_SMARD_CLIENT: Any = None
# Bound by _load_providers to fluvius._fetch_sheet, the reader under
# ensure_tariff_sheet, which raises where ensure_tariff_sheet logs.
_FETCH_TARIFF_SHEET: Any = None
# Bound by _load_providers to fluvius.read_analog_surcharge, the reader under
# ensure_analog_surcharge, and to the areas fluvius reads it for.
_READ_ANALOG_SURCHARGE: Any = None
_FLUVIUS_AREAS: tuple[str, ...] = ()
# Sized on the slip it catches, a factor of ten on the 2 to 4 c/kWh an analog
# meter pays over a peak-metered one, not on what that ought to be.
_MAX_ANALOG_SURCHARGE = 0.2
# Bound by _load_providers to the readers a custom entry takes its whole
# network from, each raising on a network error where the integration logs:
# fluvius.read_area_terms over the areas it knows, by DSO key,
# brugel.read_network_terms, and cwape.read_listing and read_network over the
# operators it knows.
_READ_AREA_TERMS: Any = None
_FLUVIUS_AREA_KEYS: dict[str, str] = {}
_READ_BRUGEL_NETWORK: Any = None
_READ_CWAPE_LISTING: Any = None
_READ_CWAPE_NETWORK: Any = None
_CWAPE_DSOS: tuple[str, ...] = ()
# Bound by _load_providers to the day_night module and pricing.dso_impact_band.
_DAY_NIGHT: Any = None
_IMPACT_BAND: Any = None


# Per-supplier fetch-time (how long at least one request was open) +
# bytes-received accounting. Populated via an aiohttp TraceConfig that tags
# every request with whichever supplier is currently being checked (set by
# the _attributed() context manager). Surfaces silent slowdowns and PDF-size
# jumps in the report; both are leading indicators that a supplier
# reworked its tariff publication.
METRICS: dict[str, dict[str, float]] = {}
# The spans of time each supplier's fetch time is made of, in order and apart
# from one another (_cover).
_SPANS: dict[str, list[tuple[float, float]]] = {}
_CURRENT_SUPPLIER: ContextVar[str | None] = ContextVar(
    "be_live_check_supplier", default=None
)


def _metrics_bucket(supplier: str) -> dict[str, float]:
    return METRICS.setdefault(
        supplier,
        {
            "fetches": 0.0,
            "elapsed_s": 0.0,
            "bytes": 0.0,
            "failed": 0.0,
            "failed_s": 0.0,
        },
    )


def _cover(spans: list[tuple[float, float]], start: float, end: float) -> float:
    """Add a request open from ``start`` to ``end`` to ``spans`` and return the
    time it adds to them, less than its own where it ran beside others.

    Requests are added as they end, so the spans one overlaps are the last.
    """
    counted = 0.0
    while spans and spans[-1][1] >= start:
        first, last = spans.pop()
        counted += last - first
        start = min(start, first)
    spans.append((start, end))
    return end - start - counted


async def _on_request_start(
    _session: aiohttp.ClientSession,
    ctx: SimpleNamespace,
    _params: aiohttp.TraceRequestStartParams,
) -> None:
    ctx.start = time.monotonic()


async def _on_request_end(
    _session: aiohttp.ClientSession,
    ctx: SimpleNamespace,
    _params: aiohttp.TraceRequestEndParams,
) -> None:
    supplier = _CURRENT_SUPPLIER.get()
    if supplier is None:
        return
    bucket = _metrics_bucket(supplier)
    bucket["fetches"] += 1.0
    now = time.monotonic()
    bucket["elapsed_s"] += _cover(
        _SPANS.setdefault(supplier, []), getattr(ctx, "start", now), now
    )
    # Two things this hook does NOT cover, both counted elsewhere:
    #  - Body bytes. `response.content_length` is just the ``Content-Length``
    #    header verbatim and is None on ``Transfer-Encoding: chunked``
    #    (aiohttp.helpers.HeadersMixin.content_length), so bytes are summed
    #    by `_counting_reads` instead. Note this hook fires
    #    BEFORE the body is read, so `elapsed_s` is time-to-headers only.
    #  - Failed requests. aiohttp fires `on_request_exception` for those, so
    #    they never reach here: see `_on_request_exception`.


def _counting_reads[**P](
    read: Callable[P, Awaitable[bytes]],
) -> Callable[P, Awaitable[bytes]]:
    """``read``, adding each body it returns to the supplier being checked.

    Every body the providers fetch goes through providers/_pdf.read_capped,
    which streams it off ``resp.content``. aiohttp fires
    ``on_response_chunk_received`` from ``ClientResponse.read()`` only, so a
    trace hook sees none of those bytes and every supplier read ``-``.

    The wrapper takes what ``read`` takes and passes it all on, so the
    limit read_text_capped asks for a page reaches read_capped too.

    The count is of the body once read whole, so a transfer that stalls
    halfway records zero bytes, not a partial count, which is why a counted
    fetch with no bytes means "headers arrived, body never finished".
    """

    async def counted(*args: P.args, **kwargs: P.kwargs) -> bytes:
        payload = await read(*args, **kwargs)
        supplier = _CURRENT_SUPPLIER.get()
        if supplier is not None:
            _metrics_bucket(supplier)["bytes"] += float(len(payload))
        return payload

    return counted


async def _on_request_exception(
    _session: aiohttp.ClientSession,
    ctx: SimpleNamespace,
    params: aiohttp.TraceRequestExceptionParams,
) -> None:
    """Count a request that never produced a response.

    Without this hook a failed request is invisible in the metrics table: it
    fires no `on_request_end` and returns no body, so it
    contributes 0 fetches, 0 s and 0 bytes, and a supplier whose every
    attempt died read as though it had barely been tried. Failures are kept
    in their OWN counters rather than folded into `fetches` / `elapsed_s`,
    because the drift budgets in `_LATENCY_BUDGET_OVERRIDES` are calibrated
    against successful-fetch latency and must not start tripping on time
    burnt by an unreachable endpoint.

    ``params.url`` is the url of the hop that actually failed, which the
    wrapped ExtractorError cannot tell us: the providers pass the original
    url to the fetch helper, so a supplier fetched through a redirect (for
    example energie.be's document API, which 302s to an Azure blob) reports
    only that first url no matter which hop timed out.
    """
    supplier = _CURRENT_SUPPLIER.get()
    if supplier is None:
        return
    elapsed = time.monotonic() - getattr(ctx, "start", time.monotonic())
    bucket = _metrics_bucket(supplier)
    bucket["failed"] += 1.0
    bucket["failed_s"] += elapsed
    print(
        f"warning: {supplier}: request failed after {elapsed:.2f}s: "
        f"{type(params.exception).__name__} on {params.url}",
        file=sys.stderr,
    )


def _trace_config() -> aiohttp.TraceConfig:
    tc = aiohttp.TraceConfig()
    tc.on_request_start.append(_on_request_start)
    tc.on_request_end.append(_on_request_end)
    tc.on_request_exception.append(_on_request_exception)
    return tc


@contextmanager
def _attributed(supplier: str) -> Iterator[None]:
    """Attribute every aiohttp request inside this block to ``supplier``.

    Wrapping each ``_check_<supplier>`` call lets the trace hooks tag
    timing + Content-Length without each check function having to
    thread the supplier id through. Re-entry is safe via ContextVar.
    """
    token = _CURRENT_SUPPLIER.set(supplier)
    started = time.monotonic()
    try:
        yield
    finally:
        _CURRENT_SUPPLIER.reset(token)
        _record_sweep_cost(supplier, time.monotonic() - started)


def _record_sweep_cost(supplier: str, wallclock_s: float) -> None:
    """Log what one card cost here, against the declared ``sweep_cost_s``.

    Reported, never warned on. The declared value is fetch PLUS parse measured
    on a Raspberry Pi, and parse CPU dominates it for the expensive suppliers;
    a GitHub runner's CPU and network are neither comparable nor stable. Four
    suppliers in _LATENCY_BUDGET_OVERRIDES already carry notes explaining that
    they are slow only from runners, and this workflow opens issues by itself,
    so a threshold here would file supplier-side bugs for runner variance.

    What the number IS good for is tuning: sweep_cost_s schedules the ranking
    page's budget, and a supplier that reworks its cards changes it. Keeping
    the measurement in the log means adjusting the value later needs no rerun.
    """
    bucket = METRICS.get(supplier)
    if not bucket:
        return
    cards = bucket.get("fetches", 0.0)
    if cards <= 0:
        return
    declared = _DECLARED_SWEEP_COST.get(supplier)
    if declared is None:
        return
    print(
        f"sweep-cost: {supplier} {wallclock_s / cards:.2f}s per card over "
        f"{int(cards)} fetches (declares {declared:.1f}s; runner CPU and "
        f"network are not the Pi this was measured on)",
        file=sys.stderr,
    )


# Hard cap for a single supplier's whole check. aiohttp's session-level
# total=60 s only bounds individual requests, so a check that issues many
# sequential requests can still drag for minutes if one of them is slow
# but not stalled. wait_for cuts that off so a single broken supplier can
# never block the gather() and starve the rest of the run.
#
# INVARIANT: this must stay ABOVE every latency budget in
# _LATENCY_BUDGET_OVERRIDES. Those budgets warn that a supplier has got
# slow; this cap kills it. A budget at or above the cap can never fire,
# because the supplier is killed before it can report the drift.
#
# Raised from 240 s when the professional editions roughly doubled the
# sequential fetch counts (engie 29 -> 53, mega 28 -> 52): those two walk
# their catalogue one card at a time, so their wallclock scales with it
# and they were landing on the old cap on a slow-CDN day.
_SUPPLIER_HARD_TIMEOUT_S = 600.0


async def _attributed_check(
    supplier: str,
    fn: Callable[..., Awaitable[None]],
    *args: object,
) -> None:
    """asyncio.gather-friendly wrapper around an `_attributed()` block.

    asyncio.create_task copies the parent context, so each gather'd
    task gets its own ContextVar slot; setting `_CURRENT_SUPPLIER`
    inside the task only affects that task's view, which is what the
    TraceConfig hooks observe when aiohttp issues a request.

    A per-supplier wait_for caps total wallclock so one hung supplier
    can't starve the gather. Timeouts surface as a recorded extractor
    failure instead of propagating, mirroring how individual fetch
    errors are handled inside each `_check_*`.
    """
    with _attributed(supplier):
        try:
            await asyncio.wait_for(fn(*args), timeout=_SUPPLIER_HARD_TIMEOUT_S)
        except TimeoutError:
            _record(
                f"{supplier}: hard timeout",
                False,
                f"exceeded {_SUPPLIER_HARD_TIMEOUT_S:.0f}s wallclock",
            )
        except asyncio.CancelledError:
            # wait_for cancels the inner coroutine when the cap expires and
            # normally re-raises that as TimeoutError. It cannot when the
            # coroutine is parked on something uncancellable: the PDF parse
            # runs under asyncio.to_thread, and a thread cannot be
            # interrupted, so the CancelledError surfaces here instead. It
            # is a BaseException, so the clause below never saw it, and one
            # slow supplier took the whole run down with it: no report
            # printed at all, and the workflow filed an issue with an empty
            # body (2026-08-03, totalenergies at the 240 s cap).
            #
            # Only swallow the cancellation we caused ourselves. A pending
            # cancel request on this task means the run is being torn down
            # from outside, which must keep propagating.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            _record(
                f"{supplier}: hard timeout",
                False,
                f"exceeded {_SUPPLIER_HARD_TIMEOUT_S:.0f}s wallclock "
                "(cancelled inside an uncancellable parse)",
            )
        except Exception as err:
            # Record any other failure as this supplier's row instead of
            # letting it propagate out of the top-level gather, which would
            # abort every other supplier's check and mis-report a real data
            # regression as a harness crash (rc=8).
            _record(
                f"{supplier}: unexpected error",
                False,
                f"{type(err).__name__}: {err}",
            )


# Every fetch call site records its failure detail as
# f"{type(err).__name__}: {err}", so the exception type is machine-written
# at the front of the string. Matching on it is exact, not prose matching.
_UNREADABLE_MARKER = "CardNotReadableError"
# A supplier past its own deprecated_until has left the market, or a product
# its supplier withdrew; the final card stays up and stays stale forever.
# Real, visible, and not actionable by any change here: the same class as an
# unreadable card.
_WITHDRAWN_MARKER = "SupplierWithdrawn"
# A federal tax block we have already looked at and decided about: the card
# prints it, the integration does not bill it, and nothing here can make the
# supplier reprint. Reported in its own table, never filed.
_ALLOWED_TAX_MARKER = "KnownTaxBlock"
# A regulated network figure a card prints that the fleet contradicts,
# already looked at. Unlike a tax block it IS billed as printed, so its table
# says so.
_ALLOWED_NETWORK_MARKER = "KnownNetworkFigure"

# (supplier, excise, contribution) -> (expires, why). Keyed on the exact pair
# the card prints, so a supplier that changes either figure by a digit stops
# matching and files: that is how Bolt and Trevion were seen correcting
# themselves between August and September.
#
# Every allowance for 2026 expires on the same date and for the same reason: the
# taxshift steps the residential excise down on 2027-01-01, so every card in
# the country has to be reprinted by then and a card still printing these
# figures after it is news again. An allowance that cannot expire is a mute
# button, which is the thing this check exists not to have. It lapses with
# the month of the cards compared (_allowed), not the run's day.
_KNOWN_TAX_BLOCKS: dict[tuple[str, float, float], tuple[date, str]] = {
    ("ecofix", 0.0503288, 0.0020417): (
        date(2027, 1, 1),
        "card is an image of its July card; both levies are billed from the law",
    ),
    ("cociter", 0.04876, 0.0020417): (
        date(2027, 1, 1),
        "prints the abolished contribution beside the current excise; not billed",
    ),
    ("totalenergies", 0.0488, 0.002): (
        date(2027, 1, 1),
        "prints both levies rounded; billed from the law either way",
    ),
    ("aspiravi", 0.0503288, 0.002042): (
        date(2027, 1, 1),
        "prints the excise and the contribution of before August 2026; both "
        "levies are billed from the law",
    ),
    ("dots", 0.04876, 0.002042): (
        date(2027, 1, 1),
        "the November 2026 cards print October's excise beside the abolished "
        "contribution; both levies are billed from the law",
    ),
    ("dots", 0.041552, 0.002042): (
        date(2028, 1, 1),
        "the January 2027 cards print the abolished contribution beside the "
        "year's excise; not billed",
    ),
    ("belvus", 0.050329, 0.002042): (
        date(2027, 1, 1),
        "prints the excise and the contribution of before August 2026; both "
        "levies are billed from the law",
    ),
    ("energyvision", 0.04876, 0.0): (
        date(2027, 1, 1),
        "prints October's excise from November 2026, and again on the "
        "Flemish fixed cards in December after printing November's; both "
        "levies are billed from the law",
    ),
    **{
        (supplier, excise, 0.0): (
            date(2027, 2, 1),
            "the January 2027 cards print the excise of 2026; billed from the law",
        )
        for supplier, excise in (
            ("ebem", 0.044732),
            ("energyvision", 0.04473),
            ("octaplus", 0.044732),
        )
    },
}


# A VREG ceiling a card prints that the fleet contradicts, already looked at:
# the integration bills the regulator's figure through
# resolve_vreg_network_ceiling, so no household sees the card's. Same class as
# a known tax block, and reported the same way. Keyed on the exact figure, so
# a supplier that changes it by a digit stops matching and files.
#
# Every allowance expires on 1 January, when the DSOs publish next year's
# tariffs and every card is reprinted, with the month of the cards compared
# (_allowed).
_KNOWN_VREG_CEILINGS: dict[tuple[str, float], tuple[date, str]] = {
    ("bolt", 0.2035480): (
        date(2028, 1, 1),
        "still prints the 2023 and 2024 ceiling in January 2027, on its Wallonia and Brussels cards "
        "too where no VREG tariff applies; billed from Fluvius's sheet either way",
    ),
}


# Suppliers, or single products, whose residential cards state their VAT rate,
# which the parser records as taxes.card_vat_rate and grosses its formula by. A
# card of one of them that comes back without it was grossed on the assumed
# residential rate instead: a reworded sentence, silent until a rate change bills it wrong.
# Bolt, energie.be and Belvus state none; OCTA+ stopped in June 2026, and
# EnergyVision in January 2027 but for the two products named here.
_STATES_VAT = frozenset(
    {
        "aspiravi",
        "cociter",
        "dots",
        "ebem",
        "ecofix",
        "ecopower",
        "elegant",
        "eneco",
        "energyknights",
        "energyvision_goedkope_groene_stroom",
        "energyvision_laadpunt",
        "engie",
        "frank",
        "luminus",
        "mega",
        "totalenergies",
        "trevion",
        "wasewind",
    }
)
# A card of one of those stating none, already looked at: it is priced on the
# month's rate, as a card of a supplier stating none always is.
_ALLOWED_VAT_MARKER = "KnownVatStatement"
# (supplier, region) -> (expires, why).
_KNOWN_VAT_GAPS: dict[tuple[str, str], tuple[date, str]] = {
    ("totalenergies", "brussels"): (
        date(2027, 1, 1),
        "the September 2026 Brussels cards render 'TVA % incluse', the digit "
        "missing from the text layer; priced on the month's rate",
    ),
}

# A figure that moved far from the same contract's card of the month before,
# already read on both cards: the supplier changed it.
_ALLOWED_JUMP_MARKER = "KnownJump"
# (contract, region, field, before, after) -> (expires, why). Keyed on both
# figures, so another move of the same figure files again. Each expires with
# the month after the card's, when the card is no longer the newest compared.
_KNOWN_JUMPS: dict[tuple[str, str, str, float, float], tuple[date, str]] = {
    **{
        ("power_dynamic", region, "energy.yearly_fixed_fee", 15.0, 100.0): (
            date(2027, 1, 1),
            "the December 2026 card prints a fixed fee of 100,00 EUR a year",
        )
        for region in ("flanders", "wallonia")
    },
    **{
        ("power_flex_one", region, "energy.formula_base", 0.0039326, 0.0181154): (
            date(2027, 1, 1),
            "the December 2026 card prints (0,102 X BELPEX-RLP-M + 1,709) X 1,06",
        )
        for region in ("flanders", "wallonia")
    },
    **{
        ("octaplus_basiconline", region, "energy.yearly_fixed_fee", 40.0, 10.0): (
            date(2027, 1, 1),
            "the December 2026 card prints a fixed fee of 10,00 EUR a year",
        )
        for region in ("flanders", "wallonia")
    },
}


def _allowed(until: date, month: str) -> bool:
    """Whether an allowance lapsing on ``until`` covers a card of ``month``
    (``YYYY-MM``), which a month that does not read never is.

    The card's month, not the run's day: a December card is still the one
    served, and accepted as fresh, in the first days of January, and an
    allowance for the tariff year lapsing on 1 January failed it then."""
    parsed = label_month(month)
    return parsed is not None and date(parsed[0], parsed[1], 1) < until


def _snap_label_month(snap: object) -> tuple[int, int] | None:
    """The ``(year, month)`` a card's publication label names, or None."""
    return label_month(str(getattr(snap, "publication_label", "") or ""))


def _held_month(snap: object, today: date) -> str:
    """The month a live card is held to an allowance in: the one it is
    labelled for, but never one before the oldest a card may still be for
    on ``today`` (:func:`_expect_card_period`), so an old label does not keep
    an allowance alive. The run's month when the label does not read."""
    parsed = _snap_label_month(snap)
    oldest = today.replace(day=1)
    if parsed is None:
        return f"{oldest:%Y-%m}"
    if today.day <= _PERIOD_GRACE_DAYS:
        oldest = (oldest - timedelta(days=1)).replace(day=1)
    return f"{max(oldest, date(parsed[0], parsed[1], 1)):%Y-%m}"


def _expect_vat_stated(
    prefix: str, contract_id: str, region: str, snap: object
) -> None:
    """A residential card of a supplier, or a product, that states its VAT
    rate carries it."""
    supplier = _supplier_of(prefix)
    registered = _CONTRACTS_BY_ID.get(contract_id)
    if (
        _STATES_VAT.isdisjoint((supplier, contract_id))
        or registered is None
        or getattr(registered, "professional", False)
    ):
        return
    stated = getattr(getattr(snap, "taxes", None), "card_vat_rate", None)
    if stated is not None:
        return
    detail = (
        "the card states no VAT rate the parser reads, so its formula was "
        "grossed on the assumed residential rate"
    )
    known = _KNOWN_VAT_GAPS.get((supplier, region))
    today = datetime.now(ZoneInfo("Europe/Brussels")).date()
    if known is not None and _allowed(known[0], _held_month(snap, today)):
        detail = f"{_ALLOWED_VAT_MARKER}: {detail}; {known[1]}"
    _record(f"{prefix}: VAT rate stated", False, detail)


# A card the supplier published broken, already looked at: another document
# served at the card's URL, a figure or formula the card leaves out, or a
# region it is not for while the supplier lists none that is. Nothing here can
# make the supplier reprint. Keyed on the exact check label and failure
# detail, so another failure on the same card still files, and each entry
# expires on the day the supplier's next card is due: a card still broken
# then is news again. It lapses with the month the card is for (_held_month),
# not the run's day: a card is still served, and accepted as fresh, in the
# first days of the month after it.
_ALLOWED_CARD_MARKER = "KnownCardDefect"
# (label, detail) -> (expires, why).
_KNOWN_CARD_DEFECTS: dict[tuple[str, str], tuple[date, str]] = {
    (
        "mega/mega_pro_smart_flex/flanders: month-indexed energy matches the "
        "registry flag",
        "parsed month_indexed=False, registry month_indexed_energy=True",
    ): (
        date(2027, 1, 1),
        "the October to December 2026 cards print no price formula in French "
        "or Dutch, where the Wallonia and Brussels cards do; billed on the "
        "printed rates",
    ),
    (
        "totalenergies/totalenergies_electricite_fixe/wallonia: French and Dutch "
        "cards agree",
        "energy.single_under_impact: French True, Dutch False",
    ): (
        date(2027, 1, 1),
        "the October to December 2026 Dutch cards leave out the notice that "
        "their day/night rate does not apply under Tarif Impact, which the "
        "French card and every other Walloon card print; the French card is "
        "billed",
    ),
    (
        "totalenergies/totalenergies_myessential/flanders: French and Dutch "
        "cards agree",
        "the French card does not read: ExtractorError: TotalEnergies: yearly "
        "fee + renewables row not found; the Dutch card stands in",
    ): (
        date(2027, 1, 1),
        "the October to December 2026 French cards leave their green "
        "contribution blank; the Dutch card is billed",
    ),
    (
        "totalenergies/totalenergies_pro_proessential/flanders: French and Dutch "
        "cards agree",
        "the Dutch card does not read: ExtractorError: TotalEnergies: the first "
        "excise tranche not found",
    ): (
        date(2027, 1, 1),
        "the November and December 2026 Dutch cards leave the figure of their "
        "first excise tranche blank, which the French card prints (1,11); the "
        "French card is billed",
    ),
    (
        "totalenergies/totalenergies_mycomfort_smart_fixed/brussels: French and "
        "Dutch cards agree",
        "minimum_fee.months: French 12, Dutch 6",
    ): (
        date(2027, 1, 1),
        "the December 2026 Dutch card has who leaves early owe six months of the "
        "standing charge, as the variable cards do, where the French card and the "
        "Dutch ones of Flanders and Wallonia say the first year; the French card "
        "is billed",
    ),
    (
        "totalenergies/totalenergies_myessential_fixed/wallonia: French and Dutch "
        "cards agree",
        "minimum_fee.months: French 12, Dutch 6",
    ): (
        date(2027, 1, 1),
        "the September to December 2026 Dutch cards have who leaves early owe six "
        "months of the standing charge, as the variable cards do, where the French "
        "card and the Dutch ones of Flanders and Brussels say the first year; the "
        "French card is billed",
    ),
    **{
        (
            f"bolt/{contract}/{region}: fetch",
            "OtherRegionCardError: HTTP 404 fetching "
            "https://www.boltenergie.be/fr/listes-des-prix: Bolt: the Janvier 2027 "
            f"card is for Flanders alone, and Bolt files none for {region}",
        ): (
            date(2027, 2, 1),
            "Bolt files no January 2027 Plenty Online card for this region",
        )
        for contract in ("bolt_plenty_online", "bolt_pro_plenty_online")
        for region in ("wallonia", "brussels")
    },
    **{
        (
            f"luminus/{contract}/wallonia: the loyalty discounts and the registry "
            "agree",
            "card states (), registry loyalty_discount is True",
        ): (
            date(2027, 2, 1),
            "the January 2027 Walloon cards have no page of discounts, which the "
            "Flemish ones and December's Walloon ones print; none is credited to "
            "a contract signed on them",
        )
        for contract in (
            "luminus_comfy",
            "luminus_comfy_plus",
            "luminus_comfyflex",
            "luminus_comfyflex_plus",
        )
    },
    **{
        (
            f"social/{contract}/wallonia: connection fee",
            "0.0 EUR/kWh, flagged unavailable",
        ): (
            date(2027, 4, 1),
            "Luminus's Walloon social card of the first quarter of 2027 prints a "
            "dash where the fee goes; the entry says it is missing",
        )
        for contract in ("social_luminus", "social_other")
    },
}


def _mark_if_known_defect(label: str, detail: str, card: object = None) -> str:
    """Prefix the card-defect marker when this exact failure was looked at,
    on ``card``, the one the check read, while its allowance covers the
    month that card is held in. Without one, a fetch that failed, the month
    before stays covered as long as its card is still accepted as fresh."""
    known = _KNOWN_CARD_DEFECTS.get((label, detail))
    today = datetime.now(ZoneInfo("Europe/Brussels")).date()
    if card is None:
        today -= timedelta(days=_PERIOD_GRACE_DAYS)
    if known is None or not _allowed(known[0], _held_month(card, today)):
        return detail
    return f"{_ALLOWED_CARD_MARKER}: {detail}; {known[1]}"


def _vreg_ceiling_allowance(supplier: str, printed: float, month: str) -> str | None:
    """The reason this exact ceiling is allowed on a card of ``month``, or
    ``None``.

    Matched on the figure rather than the supplier, for the reason
    :func:`_tax_block_allowance` is: an allowance covers the disagreement that
    was looked at and nothing else.
    """
    known = _KNOWN_VREG_CEILINGS.get((supplier, round(printed, 7)))
    if known is None or not _allowed(known[0], month):
        return None
    return known[1]


def _tax_block_allowance(
    supplier: str, excise: float, contribution: float, month: str
) -> str | None:
    """The reason this exact block is allowed on a card of ``month``, or
    ``None``.

    Matched on the figures rather than on the supplier, so an allowance covers
    the disagreement that was looked at and nothing else.
    """
    known = _KNOWN_TAX_BLOCKS.get((supplier, round(excise, 7), round(contribution, 7)))
    if known is None or not _allowed(known[0], month):
        return None
    return known[1]


# Each marker of an expected failure, with what the report's headline calls
# its rows and the section that explains them. _record reads its markers off
# this table and _render_report its sections, so a marker cannot be honoured
# by one and left out of the other: the VAT one was, and its rows counted in
# no headline and appeared under no heading. The withdrawal marker is the one
# more _record takes; its rows split into two sections of their own.
_EXPECTED_SECTIONS: tuple[tuple[str, str, str, str], ...] = (
    (
        _ALLOWED_TAX_MARKER,
        "known tax blocks",
        "## Known tax blocks (expected, not a regression)",
        "These cards print a federal levy that disagrees with the rest of "
        "the fleet, and each has been looked at: the integration bills both "
        "federal levies from the law rather than from the card, so no "
        "household is billed these figures. They are listed because the "
        "card is still wrong and the supplier may fix it. Each allowance is "
        "keyed on the exact pair printed, so a supplier that changes either "
        "figure by a digit files again, and each expires on a set date, "
        "after which the same card files again.",
    ),
    (
        _ALLOWED_NETWORK_MARKER,
        "known network figures",
        "## Known network figures (expected, not a regression)",
        "These cards print a regulated network figure that disagrees with "
        "the other suppliers' cards for the same DSO, and each has been "
        "looked at. The integration bills what each card prints, so an "
        "entry on one of these cards pays the figure shown. Each allowance "
        "is keyed on the exact figure, so a supplier that changes it by a "
        "digit files again, and each expires on 2027-01-01, when the DSOs "
        "publish next year's tariffs and every card is reprinted.",
    ),
    (
        _ALLOWED_VAT_MARKER,
        "known VAT statements",
        "## Known VAT statements (expected, not a regression)",
        "These cards come from a supplier that prints its VAT rate, yet the "
        "parser reads none on them, and each has been looked at. They are "
        "priced on the month's VAT rate, as a card of a supplier stating "
        "none always is. Each allowance is keyed on the supplier and the "
        "region and expires on a set date, after which the same card files "
        "again.",
    ),
    (
        _ALLOWED_CARD_MARKER,
        "known card defects",
        "## Known card defects (expected, not a regression)",
        "These cards were published broken and each has been looked at: "
        "the URL serves another document, the card leaves out a figure or "
        "a formula, or it is not for the region and the supplier lists none "
        "that is. Nothing in this repository can make the supplier "
        "reprint. Affected entries keep pricing on their last good card, "
        "or on what the card prints when it still parses. Each allowance "
        "is keyed on the exact failure, so another failure on the same "
        "card files, and each expires when the supplier's next card is due.",
    ),
    (
        _ALLOWED_JUMP_MARKER,
        "known jumps",
        "## Known jumps (expected, not a regression)",
        "These cards hold a figure far from the same contract's card of the "
        "month before, and both cards have been read: the supplier changed "
        "it. Each allowance is keyed on both figures, so another move of the "
        "same figure files again, and each expires once the card is no "
        "longer the newest compared.",
    ),
    (
        _UNREADABLE_MARKER,
        "unreadable",
        "## Unreadable cards (expected, not a regression)",
        "These suppliers publish their tariff card as page images, so there "
        "is no text layer to parse. No change to this repository can fix "
        "them; affected entries raise the `extractor_unreadable` Repairs "
        "card when a cached card is still being served, or its "
        "`_no_prices` twin when there is none, both pointing at the "
        "custom-supplier workaround. These rows do "
        "not fail the run, and they disappear on their own if the supplier "
        "goes back to publishing text.",
    ),
)
_EXPECTED_MARKERS: tuple[str, ...] = (
    *(marker for marker, *_ in _EXPECTED_SECTIONS),
    _WITHDRAWN_MARKER,
)


def _record(
    label: str,
    ok: bool,
    detail: str = "",
    kind: str = "extractor",
    *,
    card: object = None,
) -> None:
    """Record a check; ``card`` is the card it read, which a known defect's
    allowance is held to."""
    if not ok:
        detail = _mark_if_known_defect(label, _mark_if_withdrawn(label, detail), card)
    CHECKS.append(
        Check(
            label=label,
            ok=ok,
            detail=detail,
            kind=kind,
            expected=not ok and detail.startswith(_EXPECTED_MARKERS),
        )
    )


def _record_unjudged(label: str, detail: str, scope: str = "") -> None:
    """Record a row whose page did not read this attempt.

    It passes: an outage is not a regression, and the supplier's own fetch
    rows report a real break. It is still not a pass the retry loop may read
    as a fix, so it names its scope there (_unevaluated_scopes), as a card
    that did not fetch does. That scope is the row itself, or ``scope``
    where the page was what its sibling rows read too: a wider one would
    cover rows this attempt did judge.
    """
    CHECKS.append(Check(label=label, ok=True, detail=detail, unjudged=scope or label))


def _supplier_of(label: str) -> str:
    """The supplier segment of a check label: ``<supplier>: <what>`` or
    ``<supplier>/<contract>[/<region>]: <what>``, so whatever precedes the
    first separator of either kind."""
    return label.split(":", 1)[0].split("/", 1)[0].strip()


def _withdrawn_product(label: str) -> date | None:
    """The date the product a check's label names stopped being sold, or
    None when it names no withdrawn product. Keyed on the contract segment."""
    segments = label.split(":", 1)[0].split("/")
    return _WITHDRAWN_CONTRACTS.get(segments[1]) if len(segments) > 1 else None


def _mark_if_withdrawn(label: str, detail: str) -> str:
    """Prefix the withdrawal marker when this check's supplier has left.

    ``_expect_card_period`` already allowed for a supplier past its own
    ``deprecated_until``, but only for the staleness question. Everything else
    still filed: DATS 24 left residential on 2026-08-31 and its August card
    404ed the next morning, which opened an extractor-broken issue naming a
    supplier that no longer sells electricity (issue #78).

    Marking here rather than at each of the six fetch call sites keeps the one
    rule in one place, and it keys on the supplier segment of the label so a
    check with no supplier prefix is untouched. The segment is read the way
    the exit bit reads it: keyed on the slash alone, the three labels with no
    contract segment (the two hard timeouts and the unexpected error) stayed
    unexpected, so a withdrawn supplier whose host stopped answering would
    have filed the issue this marker exists to prevent.
    """
    if detail.startswith((_UNREADABLE_MARKER, _WITHDRAWN_MARKER)):
        return detail
    today = datetime.now(ZoneInfo("Europe/Brussels")).date()
    # A withdrawn product's date is the first day it was no longer sold, so
    # the allowance starts on it: from then on its card is the last one the
    # supplier will ever publish for it, and it goes stale and then away.
    product_gone = _withdrawn_product(label)
    if product_gone is not None and today >= product_gone:
        return f"{_WITHDRAWN_MARKER}: {detail}"
    supplier = _supplier_of(label)
    withdrawn = _DEPRECATED_UNTIL.get(supplier)
    if withdrawn is None:
        return detail
    # Up to and including its last day the supplier is still trading, so a
    # failure then is a real one. The allowance starts the day after, and
    # ends by itself when the supplier is removed.
    if today <= withdrawn:
        return detail
    return f"{_WITHDRAWN_MARKER}: {detail}"


def _expect(
    label: str, condition: bool, detail: str = "", *, card: object = None
) -> bool:
    _record(label, condition, detail if not condition else "", card=card)
    return condition


# Upper bound for the federal "bijdrage op de energie" / "cotisation sur
# l'energie". It was 0,0020417 EUR/kWh until it was abolished on 2026-08-01,
# so anything above a cent per kWh is a unit slip rather than a real rate.
_MAX_ENERGY_CONTRIBUTION = 0.01

# Ceiling on the federal excise and the regional certificate levies, in
# EUR/kWh. Measured over the September 2026 archive the excise runs 0,0142
# (a professional band) to 0,0503, and over the December 2026 one the levies
# reach 0,0339 (Wallonia), so a figure read in c/kWh instead of EUR/kWh lands
# ten times above this and a figure in EUR/MWh a hundred times below the
# floor the > 0 checks keep. Each region's levy is held closer still by
# REGIONAL_LEVY_CEILINGS (_expect_regional_levies).
_MAX_LEVY = 0.10

# Bounds on the per-kWh rates every rate shape and every DSO overlay can
# carry, in EUR/kWh. Sized on the unit slip they catch: a distribution rate
# read in c/kWh (4,98 for 0,0498) clears the ceiling by a factor ten, one read
# in EUR/MWh falls a hundred below the floor. The energy registers run
# 0,056 to 0,38 over the archive (SmartFlex off-peak, May 2026, is the
# cheapest) and the network rates 0,05 to 0,19; the floors sit close to
# three times below the cheapest register, since a slipped figure lands a
# hundred times away and a cheap month must not file. The energy ceiling
# follows the market: after November 2026's day-ahead mean of 232,8 EUR/MWh
# Engie's Empty House printed 0,5648 on its December card and Flextime's
# peak 0,3824, so it sits at 1,00, still far under a figure read in c/kWh.
_ENERGY_RATE_CEILING = 1.00
_ENERGY_RATE_BOUNDS = (0.02, _ENERGY_RATE_CEILING)
_NETWORK_RATE_BOUNDS = (0.02, 0.50)
# The rate a fixed, variable, TOU or Impact card prints for its main
# register or bands, held a little tighter at the floor than the registers.
_PRINTED_RATE_BOUNDS = (0.05, _ENERGY_RATE_CEILING)
# A month-indexed coefficient pair, factor and base, on the energy side: the
# factor is dimensionless and the base is in EUR/kWh. The cards state both in
# c/kWh per EUR/MWh, so a missing conversion moves the factor by ten (Trevion
# parsed 0,113 for 1,13 in 0.22.0) and the base by a hundred. Measured over
# the same archive the factors run 0,43 to 2,28 and the bases 0,0012 to 0,053.
# The factor band can widen no further: a tenfold slip of the largest factor
# lands at 0,23 and of the smallest (0,4346, SmartFlex off-peak, March 2026)
# at 4,35, so each end sits between a real figure and its slip. The
# spot-monthly leg keeps its own tighter pair below, which predates these.
_COEFFICIENT_FACTOR_BOUNDS = (0.25, 4.0)
_COEFFICIENT_BASE_BOUNDS = (-0.10, 0.20)
# A feed-in formula, on a per-slot shape (every Bolt and Cociter card, every
# dynamic card) or on a month, SPP or forward index. The cards state the factor
# in c/kWh per EUR/MWh, so a missing conversion lands it ten times low: the
# archive runs 0,21 (TotalEnergies) to 1,02 on it, and the floor sits under the
# smallest and over a tenfold slip of the largest (0,102). The per-slot base
# runs -0,04 to 0,0003, so one read in c/kWh (-1,13 for Bolt's -0,0113) falls
# below its floor, which sits five times below the largest real constant so a
# card with a bigger one does not file.
_INJECTION_FACTOR_BOUNDS = (0.15, 2.0)
_INJECTION_BASE_BOUNDS = (-0.2, 0.05)
# The printed feed-in rates: the indicative, a register pair, a slot triplet.
# A producer can pay to inject at a very low spot, hence the negative floor.
# The ceiling follows the market: November 2026's day-ahead mean of 232,8
# EUR/MWh put Engie's Flextime peak at 0,2176 and Belvus's SPP credit at
# 0,2097 on the December cards. 0,50 leaves room for a month above 500
# EUR/MWh and still catches a credit of more than 0,005 read in c/kWh (2,10
# for 0,021). A smaller one read so lands under it: Mega's Smart and Online
# cards print 0,002 to 0,005, which the 0,20 ceiling still caught.
_INJECTION_RATE_BOUNDS = (-0.10, 0.50)


def _expect_rate(
    prefix: str, label: str, value: object, bounds: tuple[float, float]
) -> None:
    """Bound one populated figure; a None is a field the card does not print
    and is asserted where presence matters, not here."""
    if value is None:
        return
    lo, hi = bounds
    _expect(
        f"{prefix}: {label} in [{lo:g}, {hi:g}]",
        isinstance(value, (int, float)) and lo <= value <= hi,
        detail=f"{label}={value}",
    )


def _expect_printed_rate(
    prefix: str, label: str, field: str, rate: float | None
) -> None:
    """Bound a printed rate the card must carry; None fails."""
    lo, hi = _PRINTED_RATE_BOUNDS
    _expect(
        f"{prefix}: {label} in [{lo:.2f}, {hi:.2f}] EUR/kWh",
        rate is not None and lo <= rate <= hi,
        detail=f"{field}={rate}",
    )


def _expect_coefficient_pair(
    prefix: str, label: str, factor: object, base: object
) -> None:
    """Bound a month-indexed coefficient pair, which comes whole or not at
    all: half a pair silently sends the leg back to the printed rate."""
    if factor is None and base is None:
        return
    _expect(
        f"{prefix}: {label} coefficient pair is complete",
        factor is not None and base is not None,
        detail=f"factor={factor}, base={base}",
    )
    _expect_rate(prefix, f"{label} factor", factor, _COEFFICIENT_FACTOR_BOUNDS)
    _expect_rate(prefix, f"{label} base", base, _COEFFICIENT_BASE_BOUNDS)


# Professional contracts whose CARD exempts injection from VAT. Being a
# business edition does not settle the question and Mega proves it: the pro
# fixed and smart cards read "Les prix d'injection sont a majorer de la TVA,
# sauf si vous etes soumis au regime d'exoneration", while the pro DYNAMIC
# card reads "Les prix d'injection sont exemptes de TVA", exactly like its
# residential twin.
#
# mega._injection_vat_applies reads that sentence off each card, which is the
# correct behaviour and is what this check has to expect. Keying the
# assertion on the edition instead failed three live rows a day (issue #71)
# for a card the extractor was reading right.
#
# TotalEnergies' professional feed-in card says "exonérée de TVA" for every
# product of the range.
#
# test_pro_injection_vat_expectation_matches_the_cards holds this set against
# what the extractor actually parses from the fixtures, so the two cannot
# drift the way this one did.
_PRO_INJECTION_VAT_EXEMPT: frozenset[str] = frozenset(
    {
        "mega_pro_dynamic",
        "totalenergies_pro_procomfort",
        "totalenergies_pro_procomfort_fixed",
        "totalenergies_pro_prodrive",
        "totalenergies_pro_proessential",
        "totalenergies_pro_proessential_fixed",
    }
)


def _expect_professional_basis(prefix: str, contract: object, snap: object) -> None:
    """Assert what a professional card must carry, and a residential one
    must not.

    The whole professional lane rests on the card being published
    excluding VAT: if a supplier quietly switched to VAT-inclusive
    printing, every price would come out 21% high and nothing else here
    would notice, because each individual field would still parse. Gate
    the basis itself, in both directions, so the asymmetry can't hide.
    """
    professional = bool(getattr(contract, "professional", False))
    taxes = snap.taxes  # type: ignore[attr-defined]
    injection = snap.injection  # type: ignore[attr-defined]
    if professional:
        _expect(
            f"{prefix}: professional card is ex-VAT",
            taxes.vat_rate == 0.21,
            detail=f"vat_rate={taxes.vat_rate}",
        )
        if injection is not None:
            # Both shapes reach here: the registry Contract names the field
            # "id", a provider's internal _ContractDef names it
            # "contract_id", and this helper is called with each. Reading
            # only one silently yielded "", which matches no exemption and
            # failed three Mega rows a day on a card parsed correctly.
            cid = str(
                getattr(contract, "id", None) or getattr(contract, "contract_id", "")
            )
            exempt = cid in _PRO_INJECTION_VAT_EXEMPT
            _expect(
                f"{prefix}: professional injection VAT matches the card",
                injection.vat_applies is not exempt,
                detail=(
                    f"vat_applies={injection.vat_applies}, "
                    f"card exempts injection={exempt}"
                ),
            )
    else:
        _expect(
            f"{prefix}: residential card is VAT-inclusive",
            taxes.vat_rate == 0.0,
            detail=f"vat_rate={taxes.vat_rate}",
        )
        if injection is not None:
            _expect(
                f"{prefix}: residential injection is exempt",
                not injection.vat_applies,
            )


def _expect_excise_bands(prefix: str, taxes: object) -> None:
    """A degressive excise schedule must be ordered and plausible.

    Checked on the Bolt, Engie and Mega cards, whose professional editions
    print the professional schedule. A household card owes one rate since
    August 2026, and most print one; the July table a few kept printing is
    read all the same and dropped by ``resolve_federal_excise``. So an absent
    schedule is not a failure.
    """
    bands = taxes.federal_excise_bands  # type: ignore[attr-defined]
    if not bands:
        return
    uppers = [b[0] for b in bands]
    rates = [b[1] for b in bands]
    _expect(
        f"{prefix}: excise bands ascend by volume",
        uppers == sorted(uppers) and len(set(uppers)) == len(uppers),
        detail=f"uppers={uppers}",
    )
    _expect(
        f"{prefix}: excise bands are degressive",
        all(a >= b for a, b in itertools.pairwise(rates)),
        detail=f"rates={rates}",
    )
    _expect(
        f"{prefix}: excise band bounds are whole kWh",
        all(u >= 1000.0 for u in uppers),
        detail=f"uppers={uppers} (a thousands-separator slip reads 20.000 as 20)",
    )


def _expect_energy_contribution(prefix: str, taxes: object) -> None:
    """Bounds-check the federal energy contribution on a fetched snapshot.

    This used to assert ``> 0`` on four suppliers. The levy fell to zero on
    2026-08-01, so EBEM's August card failed CI three times over for
    reporting the rate the card actually prints (issue #49). Zero is now a
    valid value; the useful assertion is that the number is non-negative and
    still of a plausible magnitude, which keeps catching the unit slip the
    original gate was really there for.
    """
    value = getattr(taxes, "energy_contribution", None)
    _expect(
        f"{prefix}: energy contribution in [0, {_MAX_ENERGY_CONTRIBUTION}] EUR/kWh",
        value is not None and 0.0 <= value <= _MAX_ENERGY_CONTRIBUTION,
        detail=str(taxes),
    )


# The regional levies a card prints, fenced like the welcome credit: five
# times past the largest figure the archive holds and a fifth under the
# smallest. The Flemish energy fund is 10,07 EUR a month on every card that
# prints it, the Walloon connection fee 0,00075 EUR/kWh (0,0007 on
# TotalEnergies).
_MIN_ENERGY_FUND_EUR_PER_MONTH = 2.014
_MAX_ENERGY_FUND_EUR_PER_MONTH = 50.35
_MIN_CONNECTION_FEE = 0.00014
_MAX_CONNECTION_FEE = 0.00375
# The residential products sold to a home that is not the customer's
# domicile, which pay the fund like a business does. Engie's parser reads the
# non-domiciled row for the same one (``sans_domicile``, providers/engie.py).
_NON_DOMICILED_CONTRACTS = frozenset({"engie_empty_house"})


def _expect_regional_levies(
    prefix: str, contract_id: str, region: str, taxes: object
) -> None:
    """The levies nothing else read, the energy fund alone worth 120,84 EUR a
    year on a Flemish card that carries it.

    The fund is owed by a professional contract and by a non-domiciled one,
    and by no residential one, so a Flemish card of a contract the registry
    knows must carry it exactly then. That is what catches the failure the
    readers actually have: each returns 0 when its pattern misses, and Bolt's
    once billed 0,00 where the card said 10,07. A zero allowed everywhere let
    that through, and the other way round a residential reader switching to
    the non-domiciled row would bill a household 120,84 EUR a year it does
    not owe.

    The fee is zero on a card for another region. What is not allowed is a
    fund outside Flanders; a Walloon card with neither the fee nor the flag
    saying it could not read one, which under-bills without a word to the
    user; the flag anywhere but on a Walloon card with no fee; and a published
    VAT rate, which only the resolver stamps when it grosses a card, and which
    an extractor must leave at zero for ``published_vat_rate or vat_rate`` to
    answer.
    """
    fund = float(getattr(taxes, "energy_fund_eur_per_month", 0.0))
    fee = float(getattr(taxes, "region_connection_fee", 0.0))
    unavailable = bool(getattr(taxes, "region_connection_fee_unavailable", False))
    # Each green levy under its region's ceiling, whichever region the card
    # was fetched for: the checks above ask for a levy above zero only, and
    # energie.be's December 2026 dynamic card passed them with its feed-in
    # figure read as the WKK levy, 8,17 c€/kWh where the card bills 1,56.
    for field, ceiling in _REGIONAL_LEVY_CEILINGS.items():
        levy = float(getattr(taxes, field, 0.0))
        _expect(
            f"{prefix}: {field.replace('_', ' ')} at most {ceiling} EUR/kWh",
            levy <= ceiling,
            detail=f"{field}={levy}",
        )
    _expect(
        f"{prefix}: energy fund 0 or in [{_MIN_ENERGY_FUND_EUR_PER_MONTH}, "
        f"{_MAX_ENERGY_FUND_EUR_PER_MONTH}] EUR/month",
        fund == 0.0
        or _MIN_ENERGY_FUND_EUR_PER_MONTH <= fund <= _MAX_ENERGY_FUND_EUR_PER_MONTH,
        detail=f"energy_fund_eur_per_month={fund}",
    )
    _expect(
        f"{prefix}: energy fund only on a Flemish card",
        fund == 0.0 or region == "flanders",
        detail=f"region={region} energy_fund_eur_per_month={fund}",
    )
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if region == "flanders" and contract is not None:
        owed = bool(getattr(contract, "professional", False)) or (
            contract_id in _NON_DOMICILED_CONTRACTS
        )
        _expect(
            f"{prefix}: energy fund printed exactly where the contract owes it",
            (fund > 0.0) is owed,
            detail=f"energy_fund_eur_per_month={fund}, owed={owed}",
        )
    _expect(
        f"{prefix}: connection fee 0 or in [{_MIN_CONNECTION_FEE}, "
        f"{_MAX_CONNECTION_FEE}] EUR/kWh",
        fee == 0.0 or _MIN_CONNECTION_FEE <= fee <= _MAX_CONNECTION_FEE,
        detail=f"region_connection_fee={fee}",
    )
    if region == "wallonia":
        _expect(
            f"{prefix}: Walloon connection fee read, or flagged unavailable",
            fee > 0.0 or unavailable,
            detail=str(taxes),
        )
    _expect(
        f"{prefix}: connection fee flagged unavailable only on a Walloon card "
        "without one",
        not unavailable or (region == "wallonia" and fee == 0.0),
        detail=str(taxes),
    )
    _expect(
        f"{prefix}: published VAT rate left to the resolver",
        float(getattr(taxes, "published_vat_rate", 0.0)) == 0.0,
        detail=str(taxes),
    )


_RETRY_BACKOFF_S: tuple[float, ...] = (1.0, 3.0)


async def _fetch_with_retry[RetryT](
    factory: Callable[[], Awaitable[RetryT]],
    *,
    attempts: int = 3,
    transient: Callable[[str], bool] | None = None,
) -> RetryT:
    """Call ``factory()`` up to ``attempts`` times, retrying transient
    network failures with a short backoff between attempts.

    A "transient" failure is either a bare ``TimeoutError`` or an
    ``ExtractorError``-shaped exception whose message starts with
    ``"network error fetching"`` or ``"HTTP "``: the two strings the
    shared PDF helpers in ``providers/_pdf.py`` use to wrap aiohttp
    surface errors. Any other exception (parse error, regex miss, ...)
    propagates immediately so a real regression isn't masked by retries.

    A fresh awaitable is created via ``factory()`` for every attempt
    because awaitables can only be awaited once.

    ``transient`` is the classifier for a caller that loads the package
    itself rather than through ``_load_providers``, where the default is
    still the placeholder that retries nothing.
    """
    is_transient = transient or _is_transient_fetch_error
    last_err: BaseException | None = None
    for i in range(attempts):
        try:
            return await factory()
        except Exception as err:
            # Same transient classification the coordinator uses: a bare
            # timeout, a wrapped "network error fetching", or a 5xx / 408 /
            # 429 / 403 status. A 404 / 410 (card renamed or withdrawn) is
            # not transient and fails fast. The string predicate is shared
            # from providers/_pdf.py so the two paths can't drift apart.
            if (
                not (isinstance(err, TimeoutError) or is_transient(str(err)))
                or i == attempts - 1
            ):
                raise
            last_err = err
            await asyncio.sleep(_RETRY_BACKOFF_S[min(i, len(_RETRY_BACKOFF_S) - 1)])
    assert last_err is not None  # unreachable
    raise last_err


async def _check_eneco(session: aiohttp.ClientSession, eneco: types.ModuleType) -> None:
    # Derive the contracts from the runtime registry so a product added
    # to EXTRACTOR.contracts is validated here without editing this list.
    # A region has its own card since January 2027.
    for cid, region in (
        (c.id, region)
        for c in eneco.EXTRACTOR.contracts
        for region in sorted(c.regions)
    ):
        prefix = f"eneco/{cid}/{region}"
        try:
            snap = await _fetch_with_retry(partial(eneco.fetch, session, cid, region))
        except Exception as err:
            _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
            continue
        expected_dso_keys = _EXPECTED_DSOS[region]
        _expect(f"{prefix}: publication label", bool(snap.publication_label))
        _expect(
            f"{prefix}: all DSO keys present",
            expected_dso_keys <= set(snap.dsos),
            detail=f"missing: {sorted(expected_dso_keys - set(snap.dsos))}",
        )
        _expect(
            f"{prefix}: federal excise > 0",
            snap.taxes.federal_excise > 0,
            detail=str(snap.taxes),
        )
        # The Flemish card prints no green cost since January 2027, its prices
        # including it.
        _expect(
            f"{prefix}: {region} renewables > 0",
            getattr(snap.taxes, f"{region}_renewables") > 0
            or (region == "flanders" and snap.taxes.renewables_in_energy),
            detail=str(snap.taxes),
        )
        _expect(
            f"{prefix}: Walloon connection fee read",
            region != "wallonia"
            or snap.taxes.region_connection_fee > 0
            or snap.taxes.region_connection_fee_unavailable,
            detail=str(snap.taxes),
        )
        _validate_snapshot(
            prefix, cid, snap, region=region, require_capacity=_CAPACITY_REQUIRED
        )


async def _check_cociter(
    session: aiohttp.ClientSession, cociter: types.ModuleType
) -> None:
    expected_dso_keys = _WALLONIA_DSO_KEYS
    for contract in cociter.EXTRACTOR.contracts:
        cid = contract.id
        prefix = f"cociter/{cid}"
        try:
            snap = await _fetch_with_retry(
                partial(cociter.fetch, session, cid, "wallonia")
            )
        except Exception as err:
            _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
            continue
        _expect(f"{prefix}: publication label", bool(snap.publication_label))
        _expect(
            f"{prefix}: wallonia DSO keys present",
            expected_dso_keys <= set(snap.dsos),
            detail=f"missing: {sorted(expected_dso_keys - set(snap.dsos))}",
        )
        _expect(
            f"{prefix}: federal excise > 0",
            snap.taxes.federal_excise > 0,
            detail=str(snap.taxes),
        )
        _expect(
            f"{prefix}: wallonia renewables > 0",
            snap.taxes.wallonia_renewables > 0,
            detail=str(snap.taxes),
        )
        if cid in ("cociter_variable", "cociter_variable_impact"):
            # The supplier-side PV forfait, 37,10 EUR/kVA/an TVAC, billed on
            # top of the DSO prosumer tariff. The variable parser raises when
            # it is missing; the trihoraire one returns None, because its DSO
            # table has already dropped the prosumer column and a card that
            # drops the forfait too would be an editorial change rather than a
            # layout drift. This is where that change has to surface, or a
            # compensation-regime entry silently loses ~185 EUR/yr on 5 kVA.
            _expect(
                f"{prefix}: supplier PV forfait present",
                snap.supplier_prosumer_eur_per_kva_year is not None,
                detail=str(snap.supplier_prosumer_eur_per_kva_year),
            )
        _validate_snapshot(prefix, cid, snap, region="wallonia")


async def _check_dats24(
    session: aiohttp.ClientSession, dats24: types.ModuleType
) -> None:
    expected = {"flanders": _FLUVIUS_KEYS, "wallonia": _WALLONIA_DSO_KEYS}
    cid = "dats24_groen_variabel"
    for region in ("flanders", "wallonia"):
        prefix = f"dats24/{cid}/{region}"
        try:
            snap = await _fetch_with_retry(partial(dats24.fetch, session, cid, region))
        except Exception as err:
            _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
            continue
        _expect(f"{prefix}: publication label", bool(snap.publication_label))
        _expect(
            f"{prefix}: expected DSOs present",
            expected[region] <= set(snap.dsos),
            detail=f"missing: {sorted(expected[region] - set(snap.dsos))}",
        )
        _expect(
            f"{prefix}: federal excise > 0",
            snap.taxes.federal_excise > 0,
            detail=str(snap.taxes),
        )
        if region == "flanders":
            _expect(
                f"{prefix}: flanders renewables > 0",
                snap.taxes.flanders_renewables > 0,
                detail=str(snap.taxes),
            )
        else:
            _expect(
                f"{prefix}: wallonia renewables > 0",
                snap.taxes.wallonia_renewables > 0,
                detail=str(snap.taxes),
            )
        # DATS 24's teruglevering is reserved to Flemish digital-meter
        # customers, so the Wallonia card pays no feed-in; the Flanders
        # card is monthly-indexed (current only, no spot factor/base).
        _validate_snapshot(
            prefix,
            cid,
            snap,
            region=region,
            # Flanders carries the BE_spotSPP formula plus the printed
            # figure; Wallonia pays no feed-in at all.
            injection_shape="spp" if region == "flanders" else "none",
        )


async def _check_ebem(session: aiohttp.ClientSession, ebem: types.ModuleType) -> None:
    # EBEM only sells residential electricity in Flanders. Up to December 2026
    # the 'elek' card carries both Groen Variabel and Groen B@sic+ in one PDF
    # and the 'dynamic' card Groen Dyn@mic; from January 2027 each has a card
    # and a feed-in card. Walk every contract: they all hit the same
    # listing-page resolver but parse different blocks.
    expected_dsos = _FLUVIUS_KEYS
    for contract in ebem._CONTRACTS:
        cid = contract.contract_id
        prefix = f"ebem/{cid}/flanders"
        try:
            snap = await _fetch_with_retry(
                partial(ebem.fetch, session, cid, "flanders")
            )
        except Exception as err:
            _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
            continue
        _expect(f"{prefix}: publication label", bool(snap.publication_label))
        _expect(
            f"{prefix}: all eight Fluvius DSOs present",
            expected_dsos <= set(snap.dsos),
            detail=f"missing: {sorted(expected_dsos - set(snap.dsos))}",
        )
        _expect(
            f"{prefix}: flanders renewables > 0",
            snap.taxes.flanders_renewables > 0,
            detail=str(snap.taxes),
        )
        _expect(
            f"{prefix}: federal excise > 0",
            snap.taxes.federal_excise > 0,
            detail=str(snap.taxes),
        )
        _validate_snapshot(prefix, cid, snap, region="flanders")


async def _check_flanders_supplier(
    session: aiohttp.ClientSession, mod: types.ModuleType, supplier: str
) -> None:
    """Walk every contract of a supplier that sells in Flanders only."""
    for contract in mod.EXTRACTOR.contracts:
        cid = contract.id
        prefix = f"{supplier}/{cid}/flanders"
        try:
            snap = await _fetch_with_retry(partial(mod.fetch, session, cid, "flanders"))
        except Exception as err:
            _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
            continue
        _expect(f"{prefix}: publication label", bool(snap.publication_label))
        _expect_region_basics(prefix, "flanders", snap)
        _validate_snapshot(
            prefix, cid, snap, region="flanders", require_capacity=_CAPACITY_REQUIRED
        )


async def _check_trevion(
    session: aiohttp.ClientSession, trevion: types.ModuleType
) -> None:
    await _check_flanders_supplier(session, trevion, "trevion")


async def _check_aspiravi(
    session: aiohttp.ClientSession, aspiravi: types.ModuleType
) -> None:
    await _check_flanders_supplier(session, aspiravi, "aspiravi")


async def _check_elegant(
    session: aiohttp.ClientSession, elegant: types.ModuleType
) -> None:
    await _check_flanders_supplier(session, elegant, "elegant")


async def _check_dots(session: aiohttp.ClientSession, dots: types.ModuleType) -> None:
    await _check_flanders_supplier(session, dots, "dots")


async def _check_belvus(
    session: aiohttp.ClientSession, belvus: types.ModuleType
) -> None:
    await _check_flanders_supplier(session, belvus, "belvus")


async def _check_wasewind(
    session: aiohttp.ClientSession, wasewind: types.ModuleType
) -> None:
    await _check_flanders_supplier(session, wasewind, "wasewind")


async def _check_social(
    session: aiohttp.ClientSession, social: types.ModuleType
) -> None:
    """Walk the social tariff in every region, on its own bounds.

    The shared snapshot validation does not fit it: the network component is
    flat and carries no capacity term, and the excise is the protected
    customer's, which the card leaves to the law and the run reads only
    after the cards (:func:`_check_excise_law` asserts the month's rate), so
    the card carries ``protected_excise_unread`` here for any month the law
    decides.
    What is checked is what this run can know: the CREG card of the running
    quarter parses and prices within bounds, the feed-in of the two suppliers
    that print one is read, and the Walloon connection fee is there.
    """
    today = datetime.now(ZoneInfo("Europe/Brussels")).date()
    quarter = (today.month + 2) // 3
    label = f"Q{quarter} {today.year}"
    for contract in social.EXTRACTOR.contracts:
        cid = contract.id
        for region in sorted(contract.regions):
            prefix = f"social/{cid}/{region}"
            try:
                snap = await _fetch_with_retry(
                    partial(social.fetch, session, cid, region)
                )
            except Exception as err:
                _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
                continue
            _expect(
                f"{prefix}: the running quarter's card",
                snap.publication_label == label,
                f"{snap.publication_label!r}, expected {label!r}",
            )
            _expect(
                f"{prefix}: every operator of the region",
                set(snap.dsos) == set(_EXPECTED_DSOS[region]),
                f"{sorted(snap.dsos)}",
            )
            overlay = next(iter(snap.dsos.values()), None)
            # A unit slip is a factor of ten or a hundred, so the bounds are
            # wide: the single register's price was 17 to 31 c/kWh since 2022.
            total = (
                snap.energy.current + overlay.distribution_single
                if overlay is not None
                else 0.0
            )
            _expect(f"{prefix}: price", 0.08 < total < 0.8, f"{total} EUR/kWh")
            if cid != "social_other":
                inj = snap.injection
                _expect(
                    f"{prefix}: feed-in",
                    inj is not None
                    and inj.current is not None
                    and -0.05 < inj.current < 0.5,
                    f"{inj}",
                )
                # Both cards print a formula per register, without which a
                # closed period never settles, and whose factor a missing x10
                # would cut to a tenth.
                if inj is not None:
                    _expect(f"{prefix}: feed-in formulas", inj.month_indexed, f"{inj}")
                for slot in ("peak", "offpeak"):
                    _expect_rate(
                        prefix,
                        f"{slot} injection factor",
                        getattr(inj, f"factor_{slot}", None),
                        _INJECTION_FACTOR_BOUNDS,
                    )
            if region == "wallonia":
                fee = snap.taxes.region_connection_fee
                missing = snap.taxes.region_connection_fee_unavailable
                _expect(
                    f"{prefix}: connection fee",
                    not missing and 0.0001 < fee < 0.01,
                    f"{fee} EUR/kWh{', flagged unavailable' if missing else ''}",
                    card=snap,
                )


async def _check_two_region_supplier(
    session: aiohttp.ClientSession, mod: types.ModuleType, supplier: str
) -> None:
    """Walk every (contract, region) pair of a Flanders + Wallonia supplier.

    Ecofix, Luminus and OCTA+ each sell into those two regions only, and
    checked them with the same loop and the same assertions in the same order.
    Only OCTA+ carried the per-contract region guard, which all three want: a
    contract restricted to one region must not have the other region's card
    parsed against it.

    That guard reads ``regions`` defensively because only OCTA+'s private
    ``_ContractDef`` declares the field: Ecofix's and Luminus's do not, so a
    plain attribute access raises AttributeError. Their public registry
    ``Contract`` does have it, but that is a different object from the
    ``_CONTRACTS`` entries walked here.
    """
    for contract in mod._CONTRACTS:
        cid = contract.contract_id
        for region_key in ("flanders", "wallonia"):
            regions = getattr(contract, "regions", None)
            if regions and region_key not in regions:
                continue
            prefix = f"{supplier}/{cid}/{region_key}"
            try:
                snap = await _fetch_with_retry(
                    partial(mod.fetch, session, cid, region_key)
                )
            except Exception as err:
                _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
                continue
            _expect(f"{prefix}: publication label", bool(snap.publication_label))
            _expect_region_basics(prefix, region_key, snap)
            _validate_snapshot(prefix, cid, snap, region=region_key)


async def _check_ecofix(
    session: aiohttp.ClientSession, ecofix: types.ModuleType
) -> None:
    # Ecofix sells residential electricity in Flanders and Wallonia
    # (no Brussels offering). The same PDF carries both regions; the
    # parser narrows the snapshot down to the requested region.
    await _check_two_region_supplier(session, ecofix, "ecofix")


async def _expect_newest_listed_card(
    session: aiohttp.ClientSession,
    ecopower: types.ModuleType,
    snap: object,
    prefix: str,
) -> None:
    """Fail when the listing carries a dynamic card newer than the resolved one.

    This replaces the calendar lag for a card republished only on a rate
    change. The pattern here is deliberately looser than the extractor's and
    written independently of it: any link whose filename holds
    ``_dbs_tariefkaart`` after a run of leading digits, whatever sits between
    the two, normalised to YYYYMM. That independence is the point. In 0.12.5
    the extractor demanded exactly six digits, the August card arrived as
    ``20260801_dbs_tariefkaart.pdf``, and the resolver quietly served January's
    card for eleven days, billing a superseded tax block that parsed clean.
    When the November card was renamed ``20261101-1231_dbs_tariefkaart.pdf``,
    this pattern, which then let only a letter sit between the two, went
    blind along with the extractor's.

    A listing that cannot be read is not a regression, so it records a pass,
    unjudged, and says so: the fetch assertions above already cover the page
    being down. Only the provider fetch error, as in _freshness_row: a renamed
    symbol is a failure, never an outage.
    """
    label = f"{prefix}: resolved the newest card the listing carries"
    try:
        html = await _fetch_text(session, ecopower._DBS_PAGE)
    except _EXTRACTOR_ERROR as err:
        _record_unjudged(label, f"listing unread: {err}")
        return
    stamps = {d[:6] for d in re.findall(r"/(\d{6,8})[^/\"\s_]*_dbs_tariefkaart", html)}
    if not stamps:
        _record(label, True, "no dated link on the page")
        return
    newest = max(stamps)
    resolved = str(getattr(snap, "publication_label", "") or "").replace("-", "")
    _expect(
        label,
        bool(resolved) and resolved >= newest,
        detail=f"listing newest {newest}, resolved {resolved or '<none>'}",
    )


async def _check_ecopower(
    session: aiohttp.ClientSession, ecopower: types.ModuleType
) -> None:
    expected_dso_keys = _FLUVIUS_KEYS
    # Ecopower sells the static "Groene burgerstroom" and the dynamic
    # "Dynamische burgerstroom"; both are Flanders-only HTVA cards with
    # the same tax/DSO shape, so the assertions are shared. Derive the
    # contracts from the runtime registry so a third product is validated
    # here without editing this list.
    for cid in (c.id for c in ecopower.EXTRACTOR.contracts):
        prefix = f"ecopower/{cid}"
        try:
            snap = await _fetch_with_retry(
                partial(ecopower.fetch, session, cid, "flanders")
            )
        except Exception as err:
            _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
            continue
        _expect(f"{prefix}: publication label", bool(snap.publication_label))
        if cid in _PERIOD_NO_ROTATION:
            await _expect_newest_listed_card(session, ecopower, snap, prefix)
        _expect(
            f"{prefix}: all eight Fluvius DSOs present",
            expected_dso_keys <= set(snap.dsos),
            detail=f"missing: {sorted(expected_dso_keys - set(snap.dsos))}",
        )
        _expect(
            f"{prefix}: federal excise > 0",
            snap.taxes.federal_excise > 0,
            detail=str(snap.taxes),
        )
        _expect(
            f"{prefix}: flanders renewables > 0",
            snap.taxes.flanders_renewables > 0,
            detail=str(snap.taxes),
        )
        # Ecopower publishes HTVA values; vat_rate must be 0.06.
        _expect(
            f"{prefix}: vat_rate is 0.06",
            snap.taxes.vat_rate == 0.06,
            detail=str(snap.taxes),
        )
        _validate_snapshot(
            prefix, cid, snap, region="flanders", require_capacity=_CAPACITY_REQUIRED
        )


async def _check_flanders_card(
    session: aiohttp.ClientSession,
    mod: types.ModuleType,
    supplier: str,
    cid: str,
) -> None:
    """One Flanders-only card: all eight Fluvius rows, the federal and
    regional levies, and a VAT-inclusive card.

    Frank and energie.be checked exactly this, in two functions that differed
    only in the supplier token. ``cid`` stays a parameter rather than looping
    ``mod.EXTRACTOR.contracts`` here, so each caller picks the cards it walks.

    Nothing here is dynamic-specific: the energy leg is validated by shape in
    _validate_energy, so energie.be's spot-monthly variable card reuses it.
    """
    prefix = f"{supplier}/{cid}"
    try:
        snap = await _fetch_with_retry(partial(mod.fetch, session, cid, "flanders"))
    except Exception as err:
        _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
        return
    _expect(f"{prefix}: publication label", bool(snap.publication_label))
    _expect(
        f"{prefix}: all eight Fluvius DSOs present",
        set(snap.dsos) >= _FLUVIUS_KEYS,
        detail=f"missing: {sorted(_FLUVIUS_KEYS - set(snap.dsos))}",
    )
    _expect(
        f"{prefix}: federal excise > 0",
        snap.taxes.federal_excise > 0,
        detail=str(snap.taxes),
    )
    _expect(
        f"{prefix}: flanders renewables > 0",
        snap.taxes.flanders_renewables > 0,
        detail=str(snap.taxes),
    )
    _expect(
        f"{prefix}: vat_rate is 0.0 (VAT-inclusive card)",
        snap.taxes.vat_rate == 0.0,
        detail=str(snap.taxes),
    )
    _validate_snapshot(
        prefix, cid, snap, region="flanders", require_capacity=_CAPACITY_REQUIRED
    )


async def _check_frank(session: aiohttp.ClientSession, frank: types.ModuleType) -> None:
    # One card per tier, each its own PDF with its own fee and coefficients,
    # so each one is fetched: checking the base tier alone left a suffixed
    # tier whose card stopped resolving or parsing unseen.
    for contract in frank.EXTRACTOR.contracts:
        await _check_flanders_card(session, frank, "frank", contract.id)


async def _check_energiebe(
    session: aiohttp.ClientSession, energiebe: types.ModuleType
) -> None:
    # One independently published PDF per product, one fetch each: each card
    # is its own document and drifts on its own.
    for contract in energiebe.EXTRACTOR.contracts:
        await _check_flanders_card(session, energiebe, "energiebe", contract.id)


async def _check_energyknights(
    session: aiohttp.ClientSession, energyknights: types.ModuleType
) -> None:
    # Six products, six independently published PDFs. Each is served from its
    # own product-keyed URL and carries its own coefficients, which drift every
    # month, so each one is fetched. The green twins are the same cards plus a
    # "Groene stroom" row whose rate also moves (0,42 c€/kWh in September 2025
    # against 0,32 since), so they are not derivable from their base product.
    for contract in energyknights.EXTRACTOR.contracts:
        await _check_flanders_card(session, energyknights, "energyknights", contract.id)


async def _check_energyvision(
    session: aiohttp.ClientSession, energyvision: types.ModuleType
) -> None:
    # Each product is published per region (the Flemish cards in Dutch, the
    # Walloon one in French, the Brussels ones as Brusol), so walk the
    # contract's own regions rather than assuming Flanders: fetching a
    # contract as a region it is not sold in raises, and each region's card
    # carries its own DSOs and its own green levy.
    for contract in energyvision.EXTRACTOR.contracts:
        cid = contract.id
        for region in sorted(contract.regions):
            prefix = f"energyvision/{cid}/{region}"
            try:
                snap = await _fetch_with_retry(
                    partial(energyvision.fetch, session, cid, region)
                )
            except Exception as err:
                _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
                continue
            _expect(f"{prefix}: publication label", bool(snap.publication_label))
            # The three region-level assertions, off the shared map rather
            # than a copy of it here: this check carried its own two-region
            # conditional, which would have asked a Brussels card for Walloon
            # DSOs and a Walloon levy.
            _expect_region_basics(prefix, region, snap)
            _expect(
                f"{prefix}: vat_rate is 0.0 (VAT-inclusive card)",
                snap.taxes.vat_rate == 0.0,
                detail=str(snap.taxes),
            )
            _validate_snapshot(
                prefix,
                cid,
                snap,
                region=region,
                require_capacity=_CAPACITY_REQUIRED,
                # The Walloon card of the tiered product prints "Frais fixes
                # 0 €/an" where the Flemish and Brussels ones charge 50, so
                # the floor is dropped for that region alone. The extractor
                # raises on a missing row, so a zero here was read.
                no_standing_charge=(
                    region == "wallonia" and cid == "energyvision_tiered_1800"
                ),
            )
            if contract.kind == "spot_monthly":
                _check_energyvision_tier(
                    prefix,
                    snap,
                    tranche=energyvision._CONTRACTS_BY_ID[cid].tranche,
                )
            if "ores" in snap.dsos:
                # The Walloon card prints the CWaPE Impact bands cheapest
                # first, the reverse of the DATS 24 layout: a positional
                # mis-map silently swaps peak and off-peak distribution.
                o = snap.dsos["ores"]
                _expect(
                    f"{prefix}: impact bands ordered eco < medium < pic",
                    None not in (o.distribution_eco, o.distribution_medium)
                    and o.distribution_pic is not None
                    and o.distribution_eco < o.distribution_medium
                    and o.distribution_medium < o.distribution_pic,
                    detail=str(o),
                )


def _check_energyvision_tier(prefix: str, snap: object, *, tranche: bool) -> None:
    """The monthly range's own shape: the Flanders RLP curve the indexed leg
    resolves against, and where the card bills one, a tranche and its rate.

    Every bound here is sized on the unit slip it catches rather than on what
    the tariff happens to cost. The tranche bound is the one that matters:
    the card prints "1.800 kWh" with a thousands separator, and reading it
    with ``to_float`` instead of ``tier_bound_kwh`` yields 1,8 kWh, which
    would put essentially the whole year on the variable leg and leave every
    other assertion here green.

    ``tranche=False`` is Brusol's "Groene stroom", which bills the formula
    from the first kWh. Asserted both ways rather than skipped: a tranche
    appearing on that card, or vanishing from the three that print one, is a
    drift either way.
    """
    energy = getattr(snap, "energy", None)
    tier_kwh = getattr(energy, "tier_kwh", None)
    tier_rate = getattr(energy, "tier_rate", None)
    if tranche:
        _expect(
            f"{prefix}: tranche parsed as whole kWh",
            tier_kwh is not None and tier_kwh >= 100.0,
            detail=f"tier_kwh={tier_kwh}",
        )
        _expect(
            f"{prefix}: tranche rate in EUR/kWh",
            tier_rate is not None and 0.01 <= tier_rate <= 1.0,
            detail=f"tier_rate={tier_rate}",
        )
    else:
        _expect(
            f"{prefix}: no tranche, as this card prints none",
            tier_kwh is None and tier_rate is None,
            detail=f"tier_kwh={tier_kwh}, tier_rate={tier_rate}",
        )
    factor = getattr(energy, "factor", None)
    base = getattr(energy, "base", None)
    _expect(
        f"{prefix}: remainder coefficients in EUR/kWh",
        factor is not None
        and 0.1 <= factor <= 10.0
        and base is not None
        and abs(base) < 1.0,
        detail=f"factor={factor}, base={base}",
    )
    # The card names the mean over the Flemish DSOs, and every Flemish
    # sub-area shares one Synergrid curve. A leg that lost the flag would
    # settle on the plain arithmetic mean, which runs a few percent below.
    _expect(
        f"{prefix}: remainder indexed on the Flanders RLP curve",
        getattr(energy, "rlp_indexed", False)
        and getattr(energy, "rlp_blend", None) == "flanders",
        detail=(
            f"rlp_indexed={getattr(energy, 'rlp_indexed', None)}, "
            f"rlp_blend={getattr(energy, 'rlp_blend', None)}"
        ),
    )


async def _check_luminus(
    session: aiohttp.ClientSession, luminus: types.ModuleType
) -> None:
    # Luminus serves Flanders and Wallonia for every market product
    # (Brussels carries only the regulated Social tariff, which is
    # excluded from the registry).
    await _check_two_region_supplier(session, luminus, "luminus")


async def _check_bolt(session: aiohttp.ClientSession, bolt: types.ModuleType) -> None:
    # Bolt's PDFs up to December 2026 are nationwide (all 3 regions in one
    # document) and one per region since, and each (contract, region) reads
    # the card fetch() would. The listing is read once and each distinct card
    # downloaded once: Bolt's own products are linked under Flanders only, so
    # up to December 2026 their three regions share one card.
    # The cards are fetched concurrently. Sequential fetches turned the
    # 240 s per-supplier wallclock cap into the binding constraint on
    # slow-CDN days (issue #13: 5 contracts each at 30 s timeout already
    # hit the cap). Concurrent gather makes max(individual time) the
    # wallclock instead of the sum, so a 60 s per-request budget still fits
    # comfortably under the cap.
    regions = ("flanders", "wallonia", "brussels")
    try:
        html = await _fetch_with_retry(
            partial(bolt.fetch_text, session, bolt._LISTING_URL)
        )
    except Exception as err:
        for contract in bolt._CONTRACTS:
            for region_key in regions:
                _record(
                    f"bolt/{contract.contract_id}/{region_key}: fetch",
                    False,
                    f"listing: {type(err).__name__}: {err}",
                )
        return
    urls: dict[tuple[str, str], str | BaseException] = {}
    for contract in bolt._CONTRACTS:
        for region_key in regions:
            try:
                urls[contract.contract_id, region_key] = bolt._in_force(
                    html, contract, region_key
                )
            except Exception as err:
                urls[contract.contract_id, region_key] = err
    # The card another is priced on, paired as fetch() pairs it: the one of
    # that card's own day where the listing has moved on to a later one.
    index_urls: dict[tuple[str, str], str | BaseException] = {}
    for contract in bolt._CONTRACTS:
        reference = bolt._index_card(contract)
        if reference is None:
            continue
        for region_key in regions:
            own = urls[contract.contract_id, region_key]
            listed = urls[reference.contract_id, region_key]
            index_urls[contract.contract_id, region_key] = (
                bolt.beside_card(listed, own)
                if isinstance(own, str) and isinstance(listed, str)
                else listed
            )
    cards = sorted(
        {url for url in (*urls.values(), *index_urls.values()) if isinstance(url, str)}
    )
    fetch_results = await asyncio.gather(
        *(
            _fetch_with_retry(
                partial(bolt.fetch_pdf_text_layout, session, url, timeout=60)
            )
            for url in cards
        ),
        return_exceptions=True,
    )
    texts = dict(zip(cards, fetch_results, strict=True))

    def fetched(url: str | BaseException) -> tuple[str, str] | BaseException:
        if isinstance(url, BaseException):
            return url
        text = texts[url]
        if not isinstance(text, BaseException):
            return url, text
        # A region Bolt files no card for reads the Flemish one, as fetch()
        # does, which the parser says is for another region.
        flemish = bolt.flemish_card_instead(url, text)
        return fetched(flemish) if flemish in texts else text

    dutch: dict[str, str | None] = {}
    for contract in bolt._CONTRACTS:
        cid = contract.contract_id
        for region_key in regions:
            prefix = f"bolt/{cid}/{region_key}"
            result = fetched(urls[cid, region_key])
            index = (
                fetched(index_urls[cid, region_key])
                if (cid, region_key) in index_urls
                else None
            )
            # Without either card fetch() raises its error, and no other row
            # reads an index card the listing has moved on from.
            if isinstance(result, BaseException) or isinstance(index, BaseException):
                unread = result if isinstance(result, BaseException) else index
                _record(f"{prefix}: fetch", False, f"{type(unread).__name__}: {unread}")
                continue
            url, text = result
            index_text = None if index is None else index[1]
            # And the Dutch edition a professional card's offer is read off,
            # as fetch() reads it, once per card.
            if url not in dutch:
                try:
                    dutch[url] = await _fetch_with_retry(
                        partial(bolt._dutch_edition, session, contract, url, text)
                    )
                except Exception as err:
                    _record(
                        f"{prefix}: fetch",
                        False,
                        f"Dutch edition: {type(err).__name__}: {err}",
                    )
                    continue
            dutch_text = dutch[url]
            try:
                snap = bolt.parse_snapshot(
                    cid,
                    text,
                    region_key,
                    url,
                    index_text=index_text,
                    dutch_text=dutch_text,
                )
            except Exception as err:
                # A card for another region leaves this one with none, as a
                # product the listing does not link: no misread.
                missing = isinstance(err, bolt.OtherRegionCardError)
                row = "fetch" if missing else "parse"
                _record(f"{prefix}: {row}", False, f"{type(err).__name__}: {err}")
                continue
            _expect_professional_basis(prefix, contract, snap)
            _expect_excise_bands(prefix, snap.taxes)
            _expect_region_basics(prefix, region_key, snap)
            _expect(
                f"{prefix}: publication label",
                bool(snap.publication_label),
                detail=f"label={snap.publication_label!r}",
            )
            _validate_snapshot(prefix, cid, snap, region=region_key)


async def _check_totalenergies(
    session: aiohttp.ClientSession, totalenergies: types.ModuleType
) -> None:
    # TotalEnergies serves all 3 regions for every product. Walk every
    # (contract, region) pair against the real /latest/ PDFs.
    # One memo for the walk, so the edition comparison reads the French card
    # the fetch already read instead of downloading and parsing it again.
    with _memoise_text_fetches({}):
        cards = await _walk_totalenergies(session, totalenergies)
    _expect_indicatives_at_the_range_index(cards)


async def _walk_totalenergies(
    session: aiohttp.ClientSession, totalenergies: types.ModuleType
) -> list[tuple[str, Any]]:
    cards: list[tuple[str, Any]] = []
    for contract in totalenergies._CONTRACTS:
        cid = contract.contract_id
        for region_key in ("flanders", "wallonia", "brussels"):
            if region_key not in contract.regions:
                continue
            prefix = f"totalenergies/{cid}/{region_key}"
            try:
                snap = await _fetch_with_retry(
                    partial(totalenergies.fetch, session, cid, region_key)
                )
            except Exception as err:
                _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
                continue
            cards.append((prefix, snap))
            _expect_region_basics(prefix, region_key, snap)
            _expect(
                f"{prefix}: publication label",
                bool(snap.publication_label),
                detail=f"label={snap.publication_label!r}",
            )
            _validate_snapshot(prefix, cid, snap, region=region_key)
            _expect_professional_basis(prefix, contract, snap)
            if contract.professional:
                # The residential cards print the household rate on every row
                # of the old table, the last one to more digits (4,47 and
                # 4,4732), which the law's rate replaces.
                _expect_excise_bands(prefix, snap.taxes)
            await _compare_totalenergies_editions(
                session, totalenergies, contract, region_key
            )
    return cards


# How far, in EUR/MWh, a variable card's indicative figures may solve from the
# index the rest of the range solves to. Every TotalEnergies variable card
# prints its "A titre indicatif" block at the same index, last month's
# BELPEX_M_RLP, and in October 2026 each card's columns solved to within 1,3
# of each other and every card to within 1,7 of the rest of the range. The
# Electricité Variable card in Brussels of 1 October printed myComfort's block
# to the cent under its own bases, 0,51 c/kWh higher, and solved about 5
# below until TotalEnergies reprinted it.
_INDICATIVE_INDEX_SPREAD = 2.5
_INDICATIVE_COLUMNS = (
    ("current", "formula_factor", "formula_base"),
    ("peak", "formula_factor_peak", "formula_base_peak"),
    ("offpeak", "formula_factor_offpeak", "formula_base_offpeak"),
    (
        "exclusive_night",
        "formula_factor_exclusive_night",
        "formula_base_exclusive_night",
    ),
)


def _indicative_indices(energy: object) -> list[tuple[str, float, float, float, float]]:
    """Each printed column of a variable leg with its formula, as
    ``(column, rate, factor, base, index)``, the index in EUR/MWh the rate
    solves to. Empty for a leg with no month formula."""
    out: list[tuple[str, float, float, float, float]] = []
    for column, factor_name, base_name in _INDICATIVE_COLUMNS:
        rate = getattr(energy, column, None)
        factor = getattr(energy, factor_name, None)
        base = getattr(energy, base_name, None)
        if rate is not None and factor and base is not None:
            out.append((column, rate, factor, base, (rate - base) / factor * 1000.0))
    return out


def _expect_indicatives_at_the_range_index(cards: list[tuple[str, Any]]) -> None:
    """A variable card's printed indicative prices are its own formula at the
    index it names, which is the index every card of the range names.

    A keyless entry bills that block as printed, so a block that does not
    follow from the card's formula bills wrong for as long as the card is
    current. The parser cannot see it: the block solves to an index, just
    not the one the card says it used. The month's value of that index is
    what the rest of the range solves to, so each card is held to the median
    of the others, one vote per card. The cards are read as the parser left
    them, contribution and all, so a card whose formula leaves out the
    contribution its footnote names solves on the same footing as the rest.
    Only cards titled for the same month vote: on 2 December 2026 myDrive
    and Impact still served their November cards, printed at October's
    index, beside a range already printed at November's. A card whose title
    does not read votes with every card and is held to all of them.
    """
    solved = {
        prefix: (_snap_label_month(snap), columns)
        for prefix, snap in cards
        if (columns := _indicative_indices(getattr(snap, "energy", None)))
    }
    for prefix, (month, columns) in solved.items():
        others = sorted(
            sorted(c[4] for c in other)[len(other) // 2]
            for name, (other_month, other) in solved.items()
            if name != prefix
            and (month is None or other_month is None or other_month == month)
        )
        if len(others) < 3:
            continue
        index = others[len(others) // 2]
        off = [c for c in columns if abs(c[4] - index) > _INDICATIVE_INDEX_SPREAD]
        _expect(
            f"{prefix}: indicative prices are the formula at the range's index",
            not off,
            "; ".join(
                f"{column} {rate * 100:.2f} c/kWh printed solves to "
                f"{solved_at:.1f} EUR/MWh, where the rest of the range solves "
                f"to {index:.1f}, at which this card's formula gives "
                f"{(factor * index / 1000.0 + base) * 100:.2f}"
                for column, rate, factor, base, solved_at in off
            ),
        )


# What a card's two editions may differ in without either being wrong: where
# each was fetched from, and the VAT rate the card states, which the Dutch
# Brussels cards of October 2026 print without its digit and which every
# card is priced at either way.
_EDITION_IGNORED = frozenset(
    {"source_url", "card_vat_rate", "assumed_vat_rate", "published_vat_rate"}
)


def _edition_differences(french: Any, dutch: Any, path: str = "") -> list[str]:
    """Every billed figure the two editions of one card disagree on."""
    if isinstance(french, dict) and isinstance(dutch, dict):
        return [
            line
            for key in sorted(set(french) | set(dutch))
            if key not in _EDITION_IGNORED
            for line in _edition_differences(
                french.get(key), dutch.get(key), f"{path}.{key}" if path else key
            )
        ]
    if french == dutch:
        return []
    return [f"{path}: French {french!r}, Dutch {dutch!r}"]


async def _compare_totalenergies_editions(
    session: aiohttp.ClientSession,
    totalenergies: types.ModuleType,
    contract: Any,
    region: str,
) -> None:
    """Assert a TotalEnergies card reads the same in French and in Dutch.

    The integration reads the French card and falls back to the Dutch one
    when the French one does not parse, which is only worth anything while
    the Dutch card is right. In October 2026 four Dutch addresses served
    another product or a typo, and Electricité Variable in Wallonia charged
    a 100,00 EUR fee in French and 94,34 in Dutch. A French card that does
    not parse while the Dutch one does is reported too: the fetch succeeds
    on the Dutch card, so the extractor check stays green, and on 6 October
    2026 the French myEssential address in Brussels started serving a gas
    card. A French card that did not arrive, or that fails along with the
    Dutch one, fails the fetch, which is the extractor check's to report.
    """
    label = (
        f"totalenergies/{contract.contract_id}/{region}: French and Dutch cards agree"
    )
    figures: list[dict[str, Any]] = []
    french_error: Exception | None = None
    # The first edition that read, which a known defect is held to.
    card: Any = None
    # A withdrawn product is read off its last month's copies, so those are
    # the editions compared.
    dated = (
        None
        if contract.withdrawn is None
        else totalenergies.last_card_month(contract.withdrawn)
    )
    for language in ("FR", "NL"):
        url = totalenergies._document_url(contract, region, language, dated)
        text = None
        try:
            text = await _fetch_with_retry(
                partial(totalenergies.fetch_pdf_text_layout, session, url)
            )
            snap = totalenergies.parse_snapshot(contract.contract_id, text, region, url)
        except Exception as err:
            if language == "FR":
                if text is None:
                    return
                french_error = err
                continue
            if french_error is None and not _is_transient_fetch_error(str(err)):
                _record(
                    label,
                    False,
                    f"the Dutch card does not read: {type(err).__name__}: {err}",
                    kind="edition",
                    card=card,
                )
            return
        if card is None:
            card = snap
        figures.append(asdict(snap))
    if french_error is not None:
        _record(
            label,
            False,
            f"the French card does not read: {type(french_error).__name__}: "
            f"{french_error}; the Dutch card stands in",
            kind="edition",
            card=card,
        )
        return
    french, dutch = figures
    differences = _edition_differences(french, dutch)
    _record(label, not differences, "; ".join(differences), kind="edition", card=card)


async def _check_mega(session: aiohttp.ClientSession, mega: types.ModuleType) -> None:
    # Mega serves all 3 regions for every contract and resolves the URL
    # by scraping mega.be/fr/energie/cartes-tarifaires; walk every (contract,
    # region) pair to verify both the listing scrape and the PDF parse.
    #
    # Mega's fetch() pulls the listing on every call (~342KB x 33 pairs
    # = ~11MB redundant traffic + 33 round-trips). Pre-fetch the
    # listing once and override _fetch_listing_html for the duration of
    # this check so the fetch path is still exercised end-to-end while
    # the harness stops paying for the same HTML 33 times.
    try:
        listing_html = await _fetch_with_retry(
            partial(mega._fetch_listing_html, session)
        )
    except Exception as err:
        _record("mega: listing fetch", False, f"{type(err).__name__}: {err}")
        return

    async def _cached_listing(_session: aiohttp.ClientSession) -> str:
        return listing_html

    # mypy treats module-attribute assignment as widening; setattr keeps
    # the patch contained without forcing a stub for the private helper.
    original_fetch_listing = mega._fetch_listing_html
    setattr(mega, "_fetch_listing_html", _cached_listing)  # noqa: B010
    try:
        await _check_mega_pairs(session, mega)
    finally:
        setattr(mega, "_fetch_listing_html", original_fetch_listing)  # noqa: B010


async def _check_mega_pairs(
    session: aiohttp.ClientSession, mega: types.ModuleType
) -> None:
    for contract in mega._CONTRACTS:
        cid = contract.contract_id
        for region_key in ("flanders", "wallonia", "brussels"):
            if region_key not in contract.regions:
                continue
            prefix = f"mega/{cid}/{region_key}"
            try:
                snap = await _fetch_with_retry(
                    partial(mega.fetch, session, cid, region_key)
                )
            except Exception as err:
                _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
                continue
            _expect_professional_basis(prefix, contract, snap)
            _expect_excise_bands(prefix, snap.taxes)
            _expect_region_basics(prefix, region_key, snap)
            _expect(
                f"{prefix}: publication label",
                bool(snap.publication_label),
                detail=f"label={snap.publication_label!r}",
            )
            _validate_snapshot(prefix, cid, snap, region=region_key)


async def _check_octaplus(
    session: aiohttp.ClientSession, octaplus: types.ModuleType
) -> None:
    # OCTA+ only sells residential electricity in Flanders and Wallonia
    # (Brussels offerings are professional-only). One PDF per (contract,
    # region) at https://files.octaplus.be/tariffs/E_OCTA_<SLUG>_RE_<VL|WL>_FR.pdf
    # The Impact contracts are Wallonia-only (CWaPE bands); the shared
    # loop's region guard keeps the Flanders fixed cards out of them.
    await _check_two_region_supplier(session, octaplus, "octaplus")


async def _check_engie(session: aiohttp.ClientSession, engie: types.ModuleType) -> None:
    # Engie now fetches one PDF per (contract, region) on demand, so the
    # check walks every supported region per contract instead of asking
    # for a single merged snapshot. If a region fetch ever stops working
    # the report flags the specific (contract, region) pair.
    region_letter = {"flanders": "V", "wallonia": "W", "brussels": "B"}
    for contract in engie._CONTRACTS:
        cid = contract.contract_id
        for region_key, letter in region_letter.items():
            if letter not in contract.months_per_region:
                continue
            prefix = f"engie/{cid}/{region_key}"
            try:
                snap = await _fetch_with_retry(
                    partial(engie.fetch, session, cid, region_key)
                )
            except Exception as err:
                _record(f"{prefix}: fetch", False, f"{type(err).__name__}: {err}")
                continue
            _expect_professional_basis(prefix, contract, snap)
            _expect_excise_bands(prefix, snap.taxes)
            _expect(f"{prefix}: publication label", bool(snap.publication_label))
            _expect_region_basics(prefix, region_key, snap)
            _validate_snapshot(prefix, cid, snap, region=region_key)


# Each supplier's registered identifier set, in the shape its own
# ``discover()`` returns, derived from the provider module so the CI baseline
# cannot silently drift away from the code.
#
# The baseline has to cover exactly what that supplier's discovery surface
# enumerates, no more. Bolt advertises only its RESIDENTIAL cards (its discover
# filters on the ``res`` segment), and so does Mega apart from the SME pair,
# while a professional edition of the same product reuses the residential
# product name or slug. Counting every professional contract here let a B2B
# card vouch for a product that had left the residential listing: Mega dropped
# Zen Fixed from the listing in August 2026 and put it back that month, and
# the diff stayed quiet through both because mega_pro_zen_fixed carried the
# name the whole time. Mega's own ``advertised`` says which side a contract is
# on, since its SME cards ARE linked from the listing and have to be counted or
# they report as new every day. Engie is not filtered on purpose: its surface
# is the public sitemap, which does not split by segment.
_CATALOG_BASELINES: dict[str, Callable[[types.ModuleType], set[str]]] = {
    # A withdrawn product is left out, so its name coming back reads as new.
    "mega": lambda m: {
        c.product_name for c in m._CONTRACTS if c.advertised and c.withdrawn is None
    },
    "bolt": lambda m: {c.slug for c in m._CONTRACTS if not c.professional},
    "engie": lambda m: {c.family for c in m._CONTRACTS},
    "luminus": lambda m: {c.slug for c in m._CONTRACTS},
    # A withdrawn product is left out, so its slug coming back reads as new.
    "eneco": lambda m: set(m._CONTRACT_SLUGS) - set(m._WITHDRAWN),
    # A withdrawn product is left out, so its slug coming back reads as new.
    "totalenergies": lambda m: {c.slug for c in m._CONTRACTS if c.withdrawn is None},
    # A withdrawn product is left out, so its slug coming back reads as new.
    "octaplus": lambda m: {c.slug for c in m._CONTRACTS if c.withdrawn is None},
    "cociter": lambda m: set(m._DISCOVER_FAMILIES.values()),
    "ebem": lambda m: {c.contract_id for c in m._CONTRACTS},
    "ecofix": lambda m: {c.contract_id for c in m._CONTRACTS},
    "ecopower": lambda m: set(m.DISCOVER_IDS),
    # A withdrawn tier is left out, so its link coming back reads as new.
    "frank": lambda m: {
        t[0] for t in (*m._TIERS, *m._VARIABLE_TIERS) if t[0] not in m._WITHDRAWN
    },
    "energyvision": lambda m: set(m.DISCOVER_IDS),
    "energyknights": lambda m: set(m.DISCOVER_IDS),
    "aspiravi": lambda m: {c.id for c in m.EXTRACTOR.contracts},
    # A withdrawn product is left out, so its link coming back reads as new.
    "elegant": lambda m: {c.contract_id for c in m._CONTRACTS if c.withdrawn is None},
    "trevion": lambda m: {c.id for c in m._CONTRACTS},
    "dots": lambda m: {p.contract_id for p in m._PRODUCTS},
    "belvus": lambda m: {p.contract_id for p in m._PRODUCTS},
    "wasewind": lambda m: {p.contract_id for p in m._PRODUCTS},
}


# Suppliers whose discovery surface does not list every product it sells, so
# a registered product missing from it says nothing. Engie's is its public
# sitemap, which on 2026-10-01 named no page for Basic Online, Direct Online
# or Empty House while all three cards were current.
_CATALOG_PARTIAL: frozenset[str] = frozenset({"engie"})

# The product names whose cards are found without the listing, so the listing
# leaving them out is no news: Mega builds a professional card's name, and
# asks for a residential product with a last_card under that name. A name is
# one of them only if every contract still sold under it is found that way;
# it stays registered, so the listing showing it again is not new either.
# Mega's listing left out Zen Fixed, Dynamic and the SME pair on 1 November
# 2026 while their cards were published, and the row reported all four.
_CATALOG_OFF_LISTING: dict[str, Callable[[types.ModuleType], set[str]]] = {
    "mega": lambda m: (
        {c.product_name for c in m._CONTRACTS if c.withdrawn is None}
        - {
            c.product_name
            for c in m._CONTRACTS
            if c.withdrawn is None and not c.professional and not c.last_card
        }
    ),
    # The Be Motion and Be Flexy pairs, which its tariff-card page never linked.
    "ecofix": lambda m: {c.contract_id for c in m._CONTRACTS if not c.listed},
}


async def _discover(
    discover: Callable[[aiohttp.ClientSession], Awaitable[set[str]]],
    session: aiohttp.ClientSession,
) -> set[str]:
    """``discover()``, asked again after the card fetch's backoff while it
    finds nothing.

    Most implementations turn a failed listing fetch into an empty set, so
    one timeout on the last attempt of the run filed a discovery failure,
    which the workflow does not retry, while the extractor rows fetching the
    same listing retried it and passed.
    """
    discovered = await discover(session)
    for wait in _RETRY_BACKOFF_S:
        if discovered:
            break
        await asyncio.sleep(wait)
        discovered = await discover(session)
    return discovered


async def _check_catalogs(
    session: aiohttp.ClientSession, modules: dict[str, types.ModuleType]
) -> None:
    """Run each supplier's ``discover()`` and surface any new product ids,
    and any registered product its listing no longer names.

    The second half is what a supplier withdrawing a product looks like from
    here. OCTA+ replaced four products with its October 2026 cards and left
    their files up, serving the August cards with a clean parse, so nothing
    else in this script failed: only the listing had stopped naming them."""
    for name, mod in modules.items():
        discover = getattr(mod, "discover", None)
        if discover is None:
            continue
        try:
            discovered = await _discover(discover, session)
        except Exception as err:
            _record(
                f"{name}/catalog: discovery raised",
                False,
                f"{type(err).__name__}: {err}",
                kind="catalog",
            )
            continue
        if not discovered:
            # discover() returned an empty set: either a listing fetch that
            # failed or a discovery surface that changed shape. A supplier
            # with registered contracts never has an empty catalog, so this
            # fails. It used to pass with a warning on stderr, and Luminus's
            # re-sharded sitemap kept its new products unseen for at least
            # the first three weeks of September 2026 while nothing failed
            # and nobody looked. A supplier that has left the market is
            # marked withdrawn by _record and files nothing.
            _record(
                f"{name}/catalog: discover() returned no ids",
                False,
                "listing fetch failed or discovery surface changed",
                kind="catalog",
            )
            continue
        baseline = _CATALOG_BASELINES.get(name)
        if baseline is None:
            # Without a baseline every product found would read as new, which
            # is how Aspiravi's one registered product was filed as a new one
            # (issue #110). Say what is missing instead.
            _record(
                f"{name}/catalog: has a baseline",
                False,
                "discover() is implemented but _CATALOG_BASELINES has no entry",
                kind="catalog",
            )
            continue
        registered = baseline(mod)
        new_ids = sorted(discovered - registered)
        _record(
            f"{name}/catalog: no new products at supplier",
            not new_ids,
            detail=", ".join(new_ids) if new_ids else "",
            kind="catalog",
        )
        if name in _CATALOG_PARTIAL:
            continue
        off_listing = _CATALOG_OFF_LISTING.get(name)
        gone = sorted(
            registered - discovered - (off_listing(mod) if off_listing else set())
        )
        _record(
            f"{name}/catalog: no products gone from supplier",
            not gone,
            detail=", ".join(gone) if gone else "",
            kind="catalog",
        )


def _expect_newest_card(
    label: str,
    html: str,
    pattern: str,
    served: str,
    key: Callable[[str], int],
    exclude: str = "",
    empty_is_ok: bool = True,
) -> None:
    """Assert ``served`` is the highest card stamp ``html`` advertises.

    ``pattern`` is deliberately looser than the extractor's own: that is
    the whole mechanism. When a supplier changes the filename SHAPE the
    strict pattern stops seeing the new file and keeps resolving the old
    one, which still exists, still returns 200 and still parses, so
    every other check in this script passes. The loose pattern still sees
    it, and the two disagree.

    ``empty_is_ok`` decides what a page carrying no recognisable card
    means, and that differs per supplier. Where the extractor RAISES when
    it cannot resolve a card, the extractor phase already reports the
    breakage and a redesigned page reported here too would be noise. Where
    the extractor instead falls back to a hardcoded version, nothing else
    fails, and a pass here would leave that pin serving silently.

    Matching is case-INSENSITIVE, and not as a convenience: every provider
    module compiles its card patterns with ``re.IGNORECASE``, so a gate
    matching case-sensitively is stricter than the extractor it audits in
    that one dimension, and goes blind exactly where the extractor still
    sees. A supplier recasing a filename would keep resolving fine while
    this scan found nothing and, for a supplier whose empty case is a
    pass, reported green.
    """
    advertised = [
        m.group(1)
        for m in re.finditer(pattern, html, re.IGNORECASE)
        if not exclude or exclude not in m.group(0).lower()
    ]
    if not advertised:
        _record(
            label,
            empty_is_ok,
            "page advertises no card in the expected shape"
            + ("" if empty_is_ok else "; extractor is serving its hardcoded fallback"),
        )
        return
    newest = max(advertised, key=key)
    if key(served) >= key(newest):
        _record(label, True)
        return
    _expect(label, False, f"supplier advertises {newest}, extractor resolves {served}")


def _day_key(stamp: str, today: date | None = None) -> int:
    """Order a Bolt card's day stamp, "20261201".

    A stamp that is NOT eight digits sorts above every real one on purpose:
    the extractor cannot resolve such a card at all, so it must become the
    "newest advertised" and fail the comparison. Scoring it low instead
    made the filename-shape change this gate exists to catch pass green,
    which is the exact failure mode it was written for. A card whose day
    is still to come sorts below every one in force: the extractor bills
    the card in force, and Bolt may link the next before its first day.
    """
    if not re.fullmatch(r"[0-9]{8}", stamp):
        return 10**9
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    return int(stamp) if int(stamp) <= int(f"{today:%Y%m%d}") else 0


# Every stamp format below fails a naive max(), each at a different
# boundary, so each supplier needs its own key. The shared rule: a stamp
# that does not fit the expected shape scores _UNREADABLE_STAMP, ABOVE
# every real one, so it becomes the "newest advertised" and fails the
# comparison. Scoring an unparseable stamp low is what let Bolt's
# filename-shape case pass green.
_UNREADABLE_STAMP = 10**9

# Dutch month names, 3-letter prefixes, as they appear in EBEM and Frank
# filenames. "maa"/"mrt" both occur for March.
_NL_MONTH_PREFIX = {
    "jan": 1,
    "feb": 2,
    "maa": 3,
    "mrt": 3,
    "apr": 4,
    "mei": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "okt": 10,
    "nov": 11,
    "dec": 12,
}


def _ecopower_date_key(stamp: str) -> int:
    """Order an Ecopower ``YYYYMM`` or ``YYYYMMDD`` stamp.

    Year-major, so it sorts once both widths are padded to eight: a dated
    reissue then outranks the bare month card it replaces.
    """
    return int(stamp.ljust(8, "0")) if stamp.isdigit() else _UNREADABLE_STAMP


def _mega_month_key(stamp: str) -> int:
    """Order a Mega ``MMYYYY`` stamp.

    Month-major, so it sorts neither numerically nor lexically: 122026
    (December 2026) outranks 012027 (January 2027) both ways. Left naive,
    the gate would call a fresh January card stale every year end.
    """
    if len(stamp) == 6 and stamp.isdigit():
        return int(stamp[2:]) * 100 + int(stamp[:2])
    return _UNREADABLE_STAMP


def _eneco_issue_key(stamp: str) -> int:
    """Order an Eneco ``BC_<form>_<VOLYYMM>`` stamp.

    The issue is volume-major (``01`` = first publication of that month,
    ``02``+ a re-issue), so a plain int mis-orders: an April re-issue
    022604 outranks May's first issue 012605, and a genuinely stale April
    card would pass green. Since January 2027 the first digit is the region,
    112701 and 212701 being one issue, and left out. A feed-in card's issue
    ends on an i.
    """
    issue = stamp.rsplit("_", 1)[-1].removesuffix("i")
    if len(issue) != 6 or not issue.isdigit():
        return _UNREADABLE_STAMP
    return int(issue[2:6]) * 100 + int(issue[1])


def _month_year_key(stamp: str) -> int:
    """Order an EBEM ``MM-YYYY`` / ``<maand>-YYYY`` / ``YYYY-MM`` stamp.

    "12-2025" outranks "08-2026" lexically, and a month NAME does not sort
    at all. Accepts all three shapes the page has carried and normalises
    to YYYYMM.
    """
    parts = re.split(r"[-_]", stamp, maxsplit=1)
    if len(parts) != 2:
        return _UNREADABLE_STAMP
    first, second = parts
    if not second.isdigit():
        return _UNREADABLE_STAMP
    if first.isdigit():
        # YYYY-MM when the first half is the wider one, else MM-YYYY.
        if len(first) == 4:
            return int(first) * 100 + int(second)
        return int(second) * 100 + int(first)
    month = _NL_MONTH_PREFIX.get(first[:3].lower())
    return int(second) * 100 + month if month else _UNREADABLE_STAMP


def _frank_month_key(stamp: str) -> int:
    """Order a Frank ``<maand> YYYY`` label, or a numeric ``YYYY-MM``.

    Frank names its cards with a Dutch month WORD, which sorts wrong in
    every direction: "April 2026" > "Augustus 2026" and "December 2026" <
    "Januari 2027" lexically.
    """
    stamp = stamp.strip().lower()
    numeric = re.fullmatch(r"(20\d{2})[-_ ]?(0[1-9]|1[0-2])", stamp)
    if numeric:
        return int(numeric.group(1)) * 100 + int(numeric.group(2))
    worded = re.fullmatch(r"([a-z]+)\s+(20\d{2})", stamp)
    if not worded:
        return _UNREADABLE_STAMP
    month = _NL_MONTH_PREFIX.get(worded.group(1)[:3])
    return int(worded.group(2)) * 100 + month if month else _UNREADABLE_STAMP


def _mmyy_key(stamp: str) -> int:
    """Order an EnergyVision ``MMYY`` stamp: 0826, 1226, 0127.

    Month-major like Mega's, one digit shorter.
    """
    if len(stamp) == 4 and stamp.isdigit():
        return int(stamp[2:]) * 100 + int(stamp[:2])
    return _UNREADABLE_STAMP


def _yymm_key(stamp: str) -> int:
    """Order a Cociter ``YYMM`` stamp, ignoring any trailing tail.

    Year-major, so the leading four digits do sort, but the captured
    stamp carries the language token and a WordPress duplicate counter
    ("2608-fr-1"), which must not join the comparison.
    """
    head = re.match(r"(\d{4})", stamp)
    return int(head.group(1)) if head else _UNREADABLE_STAMP


async def _freshness_row(
    label: str,
    session: aiohttp.ClientSession,
    page: str,
    pattern: str,
    served_of: Callable[[str], Awaitable[list[str | None]]],
    key: Callable[[str], int],
    exclude: str = "",
) -> None:
    """One supplier-family freshness row.

    ``served_of`` receives the page HTML (several resolvers are pure and
    take the already-fetched document) and returns every stamp the
    extractor resolves for that family. The NEWEST is compared, not the
    oldest. Comparing the oldest looks stricter and is actually wrong: a
    supplier that rolls one product's or one region's card ahead of its
    siblings then fails the row and gets named broken for its own
    publication schedule. Mega's listing is demonstrably not atomic. The
    defect this gate exists for, a resolver that cannot see the new
    filename shape, takes out every card in the family at once, so the
    newest resolved stamp still falls behind the newest advertised and the
    row still fails. Where a break really can hit one member at a time,
    the caller emits a row per member instead of collapsing them.

    An unreadable or unrecognisable page passes here: every resolver this
    row covers RAISES on one, which the extractor phase already reports. A
    resolver that fell back to a constant or an older card instead would
    leave every other check green, and this row would then have to fail on
    such a page, the only thing that could report it.
    """
    try:
        html = await _fetch_text(session, page)
        served = await served_of(html)
    except _EXTRACTOR_ERROR as err:
        # Only the provider fetch error. A renamed symbol or a changed
        # signature propagates to the caller and is recorded as a failure:
        # catching those made the gate pass green precisely when it had
        # stopped working.
        _record_unjudged(label, f"page unreadable: {type(err).__name__}: {err}")
        return
    if not served:
        _expect(label, False, "extractor resolved no card at all")
        return
    if any(stamp is None for stamp in served):
        # The gate's own pattern cannot read a URL the extractor resolved,
        # so there is nothing to compare. That is a finding: it means the
        # two have diverged, which is the whole point of the row.
        _expect(label, False, "cannot read a card stamp out of a resolved URL")
        return
    _expect_newest_card(
        label,
        html,
        pattern,
        max([s for s in served if s is not None], key=key),
        key=key,
        exclude=exclude,
    )


def _stamps_from(pattern: str, *urls: str | None) -> list[str | None]:
    """Pull the stamp out of each resolved URL with the gate's own pattern.

    Using the same pattern on both sides keeps the comparison honest: a
    URL the loose pattern cannot read is a finding, not something to skip.
    ``None`` marks exactly that, and the caller fails the row on it.

    The unreadable SENTINEL cannot be reused here. It sorts above every
    real stamp so an unknown ADVERTISED shape becomes the newest and fails
    the comparison, but applied to the SERVED side that same score reads
    as "newer than anything advertised" and PASSES. The two sides need
    opposite treatment of the same unknown.
    """
    out: list[str | None] = []
    for url in urls:
        if url is None:
            continue
        m = re.search(pattern, url, re.IGNORECASE)
        out.append(m.group(1) if m else None)
    return out


async def _check_mega_professional(
    session: aiohttp.ClientSession, mega: types.ModuleType
) -> None:
    """Assert Mega's B2B cards for the current month exist.

    These cannot use a freshness ROW: Mega links none of the professional
    cards but the SME pair, so there is no advertised set to compare against.
    The CDN answers for itself instead: a published month returns
    ``application/pdf`` and an unpublished one a ``text/html`` stub under
    the same 200, so HEAD is the whole check, and no card is downloaded.

    What makes this worth a check at all is that ``fetch`` rolls back one
    month when the current card is missing, for the first
    ``mega._PRO_PUBLICATION_GRACE_DAYS`` days of it. On the professional
    contracts that are variable or dynamic, last month's card carries last
    month's index: the prices are WRONG, not merely old. Past the grace the
    extractor raises instead, and this names every card at once.

    Early in a month the rollback is correct behaviour, not a defect, so
    this only fails past the same grace the extractor reads. Mega does not
    publish ahead: next month's URL is a stub today, so failing without
    that grace would file an issue every month. Each card is looked for
    under every name the extractor asks for: both spellings of its fixed
    variant, and both editions of an SME card, whichever is filed.
    """
    today = mega.dt_util.now().date()
    label = "mega/freshness: professional cards published for the current month"
    missing: list[str] = []
    for contract in mega._CONTRACTS:
        if not contract.professional:
            continue
        # From its withdrawal date a product's last card is its last, so no
        # card for the month is expected.
        if contract.withdrawn is not None and today >= contract.withdrawn:
            continue
        for region, code in mega._REGION_TO_CODE.items():
            if region not in contract.regions:
                continue
            published = False
            for url in mega._pro_pdf_urls(contract, code, today):
                try:
                    async with _checked_request(
                        session, url, head=True, timeout=60
                    ) as resp:
                        ctype = resp.headers.get("Content-Type", "")
                except (aiohttp.ClientError, TimeoutError, _EXTRACTOR_ERROR) as err:
                    # A transport failure is not a publication signal, and the
                    # supplier's own extractor rows already report a real break.
                    # aiohttp raises a bare TimeoutError past the total timeout,
                    # and checked_request an ExtractorError for a redirect it
                    # refuses.
                    _record_unjudged(label, f"HEAD failed: {type(err).__name__}: {err}")
                    return
                if "pdf" in ctype.lower():
                    published = True
                    break
            if not published:
                missing.append(f"{contract.contract_id}/{region}")
    if not missing:
        _record(label, True)
        return
    if today.day <= mega._PRO_PUBLICATION_GRACE_DAYS:
        _record(
            label,
            True,
            f"day {today.day} of the month, still within the publication "
            f"grace; {len(missing)} card(s) not yet up, extractor is serving "
            f"last month's",
        )
        return
    _expect(
        label,
        False,
        f"{len(missing)} professional card(s) missing for {today:%Y-%m} well "
        f"past publication; entries keep last month's, "
        f"which carries last month's index on the variable and dynamic "
        f"contracts: {', '.join(sorted(missing)[:6])}"
        + (" ..." if len(missing) > 6 else ""),
    )


async def _check_mega_sme_edition(
    session: aiohttp.ClientSession, mega: types.ModuleType
) -> None:
    """Assert Mega links the SME edition a closed month is read on.

    Mega files each SME card twice, with a discount on the first year and
    without, and links one of the two. This month's card follows the link; a
    closed month's goes by the date the link last moved
    (``mega._pro_pdf_urls``), which a next move leaves behind.
    """
    label = "mega/freshness: a closed month is read on the SME edition listed"
    try:
        listing = await mega._fetch_listing_html(session)
    except _EXTRACTOR_ERROR as err:
        _record_unjudged(label, f"page unreadable: {type(err).__name__}: {err}")
        return
    today = mega.dt_util.now().date()
    moved: list[str] = []
    for contract in mega._CONTRACTS:
        if not contract.b2b_listed:
            continue
        for code in mega._REGION_TO_CODE.values():
            urls = mega._pro_pdf_urls(contract, code, today)
            linked = mega.linked_first(listing, urls, today)[0]
            if ("-ND" in linked) != ("-ND" in urls[0]):
                moved.append(linked.rsplit("/", 1)[1])
    _expect(label, not moved, f"the listing links {', '.join(moved)}")


# The place the listing keeps in each product for its feed-in card, and what
# stands there: the comment opening the next place while it is empty.
_MEGA_FEED_IN_SLOT_RE = re.compile(r"<!-- Cartes tarifaires INJECTION -->\s*(.{0,4})")


async def _check_mega_feed_in_card(
    session: aiohttp.ClientSession, mega: types.ModuleType
) -> None:
    """Say when Mega links its feed-in cards, which nothing reads yet.

    Its cards from January 2027 print no feed-in price, and a contract signed
    on one is credited none until the card that has it is found.
    """
    label = "mega/freshness: no feed-in card is listed yet"
    try:
        listing = await mega._fetch_listing_html(session)
    except _EXTRACTOR_ERROR as err:
        _record_unjudged(label, f"page unreadable: {type(err).__name__}: {err}")
        return
    slots = _MEGA_FEED_IN_SLOT_RE.findall(listing)
    _expect(
        label,
        bool(slots) and all(slot == "<!--" for slot in slots),
        "the listing fills its feed-in place" if slots else "no feed-in place found",
    )


async def _check_spot_fallback(session: aiohttp.ClientSession) -> None:
    """Both keyless day-ahead fallbacks still answer for Belgium."""
    await _check_keyless_source(
        session,
        "spot/fallback: energy-charts serves the Belgian day-ahead",
        _ENERGY_CHARTS_CLIENT,
    )
    await _check_keyless_source(
        session, "spot/fallback: SMARD serves the Belgian day-ahead", _SMARD_CLIENT
    )


async def _check_keyless_source(
    session: aiohttp.ClientSession, label: str, client: Any
) -> None:
    """One keyless day-ahead fallback still answers for Belgium.

    These are the sources that have to work on the day ENTSO-E does not, so
    leaving one unexercised until then is how it rots unnoticed. Checked on
    its shape rather than its values: a full local day of slots, all inside
    the publishable band, on whichever grid the auction cleared on.

    Recorded as extractor rows: this runs our client against a live source,
    as a card fetch does, so an outage is retried like one and only one that
    lasts the whole retry loop is filed. As catalog rows they were filed on
    the first failure under "new supplier products detected".
    """
    # Brussels explicitly, as elsewhere in this script: dt_util's default time
    # zone is UTC until brussels_clock() sets it, and asking UTC for "local
    # midnight" would slice 22 hours out of the middle of two Belgian days.
    brussels = ZoneInfo("Europe/Brussels")
    today = datetime.now(brussels).date()
    tomorrow = today + timedelta(days=1)
    # Local midnight to local midnight, so a DST day is still one whole day
    # (adding 24 UTC hours to the start would cut or overrun it by an hour).
    start = datetime(today.year, today.month, today.day, tzinfo=brussels).astimezone(
        UTC
    )
    end = datetime(
        tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=brussels
    ).astimezone(UTC)
    try:
        prices = await client(session).fetch_day_ahead(start, end)
    except Exception as err:  # any failure is the finding
        _record(label, False, f"{type(err).__name__}: {err}")
        return
    # 23/24/25 hours: a DST boundary day is a real local day, not a fault.
    if not 23 <= len(prices) <= 25:
        _record(label, False, f"got {len(prices)} hourly slots for today")
        return
    bad = [v for v in prices.values() if not -1.0 <= v <= 5.0]
    _record(
        label,
        not bad,
        f"{len(bad)} slot(s) outside the publishable band, e.g. {bad[:3]}"
        if bad
        else "",
    )


# How far the index a card settles its energy on for a closed month (the
# ``index_realised`` of the energy leg in its archive row) may be from that
# month's plain mean of the keyless day-ahead, as a ratio either way. The
# archive's 1637 such values of January 2024 to October 2026 lay between
# 0,79 and 1,30 of it, forward-indexed and RLP-weighted ones included. A price source read on another scale is ten times off or more:
# Engie's gas index page read in c€/kWh gave a tenth of every value. The
# feed-in legs are left out, their SPP-weighted index falling to 0,25 of the
# plain mean in a sunny month (EBEM, May 2025).
_SPOT_SCALE_RATIO = 2.0
# Closed months looked at, newest first: a month is settled on the archive
# only once its next card is out, in the first days of the month after.
_SPOT_SCALE_MONTHS = 2
# The share of a month's hours the keyless prices must cover to be averaged.
_SPOT_SCALE_COVERAGE = 0.9


def _settled_indices(archive: Path, month: str) -> list[tuple[str, float]]:
    """Every archived row of ``month`` whose energy leg names the index its
    card settled at, as (supplier/contract/region, EUR/kWh). Not a row settled
    on indices the archive job worked out (``_WORKED_OUT``, archive_cards.py),
    from the very day-ahead these are held against."""
    settled: list[tuple[str, float]] = []
    for row in sorted(archive.glob(f"cards/*/*/*/{month}.json")):
        try:
            card = json.loads(row.read_text(encoding="utf-8"))
            energy = None if "_worked_out" in card else card.get("energy")
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        value = energy.get("index_realised") if isinstance(energy, dict) else None
        # A bool is an int too, and no index.
        if isinstance(value, int | float) and not isinstance(value, bool):
            settled.append(("/".join(row.parts[-4:-1]), float(value)))
    return settled


async def _check_spot_scale(
    session: aiohttp.ClientSession, archive: Path | None, today: date | None = None
) -> None:
    """The keyless day-ahead against the index the cards settled a closed
    month at.

    Every spot leg bills on these prices, read as EUR/MWh whatever unit
    they come in, and a tenth or a thousandth of themselves would still pass
    the publishable band of :func:`_check_keyless_source`. The cards print
    the index their month settled at, so the newest closed month the archive
    holds such values for is averaged from the keyless sources and each value
    has to lie within ``_SPOT_SCALE_RATIO`` of that mean. One value out is a
    card misread; all of them out, the prices.
    """
    if archive is None:
        return
    label = (
        "spot/scale: the keyless day-ahead is on the scale of the cards' settled index"
    )
    brussels = ZoneInfo("Europe/Brussels")
    first = (today or datetime.now(brussels).date()).replace(day=1)
    settled: list[tuple[str, float]] = []
    for _ in range(_SPOT_SCALE_MONTHS):
        first = (first - timedelta(days=1)).replace(day=1)
        settled = _settled_indices(archive, f"{first:%Y-%m}")
        if settled:
            break
    if not settled:
        return
    after = (first + timedelta(days=32)).replace(day=1)
    start = datetime(first.year, first.month, 1, tzinfo=brussels).astimezone(UTC)
    end = datetime(after.year, after.month, 1, tzinfo=brussels).astimezone(UTC)
    hours = round((end - start).total_seconds() / 3600)
    prices: dict[datetime, float] = {}
    errors: list[str] = []
    for name, client in (
        ("energy-charts", _ENERGY_CHARTS_CLIENT),
        ("SMARD", _SMARD_CLIENT),
    ):
        try:
            prices = await client(session).fetch_day_ahead(start, end)
        except Exception as err:  # any failure is the finding
            errors.append(f"{name}: {type(err).__name__}: {err}")
            prices = {}
            continue
        if len(prices) >= hours * _SPOT_SCALE_COVERAGE:
            break
        errors.append(f"{name}: {len(prices)} of {hours} hours of {first:%Y-%m}")
        prices = {}
    if not prices:
        _record(label, False, "; ".join(errors))
        return
    mean = sum(prices.values()) / len(prices)
    off = [
        (name, value)
        for name, value in settled
        if mean <= 0 or not 1 / _SPOT_SCALE_RATIO <= value / mean <= _SPOT_SCALE_RATIO
    ]
    shown = ", ".join(f"{name} at {value * 1000:.2f}" for name, value in off[:5])
    more = f" and {len(off) - 5} more" if len(off) > 5 else ""
    _record(
        label,
        not off,
        f"{first:%Y-%m} averages {mean * 1000:.2f} EUR/MWh on the keyless day-ahead, "
        f"and {len(off)} of {len(settled)} cards settle the month off its scale: "
        f"{shown}{more} EUR/MWh"
        if off
        else "",
    )


# Suppliers whose archived rows are not market cards and legitimately differ
# from the fleet on the regulated figures: the social tariff carries the
# protected customer's excise and the CREG's flat network component in place
# of each operator's tariffs, so the consensus checks on those leave it out.
_OFF_MARKET_SUPPLIERS = frozenset({"social"})
# Suppliers whose cards print no network table, whose rows carry the
# regulator's sheet: a vote of theirs would be the sheet agreeing with itself.
_SHEET_NETWORK_SUPPLIERS = frozenset({"wasewind"})


def _consensus_month(rows: Iterable[Path], today: date | None = None) -> str | None:
    """The month (``YYYY-MM``) the archive consensus checks compare among
    ``rows``: the running Brussels month once more than half the suppliers
    holding a row for the month before hold one for it, else the month
    before, which most of them are still on; None when neither month holds
    a row.

    The calendar names the month, the rows only say whether the fleet has
    moved on to it. Not the newest month present: a card is filed under the
    month its label names and a label ahead of the calendar is allowed, so
    one supplier publishing early moved the comparison to a month with a
    single row and every disagreement of the month the others are on went
    unreported. Nor the month holding the most rows: withdrawn products'
    last rows, a supplier publishing in arrears and a backfill of kept cards
    made it October 2026 from 7 December 2026 on, ahead of a full January
    too, so no December card was held to the fleet or the law, nor would a
    January one have been, and the allowances lapsing with the tariff year
    would never have lapsed.
    """
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    running = f"{today:%Y-%m}"
    before = _month_before(running)
    suppliers: dict[str, set[str]] = {running: set(), before: set()}
    for row in rows:
        if row.stem in suppliers:
            suppliers[row.stem].add(row.parts[-4])
    if 2 * len(suppliers[running]) > len(suppliers[before]):
        return running
    return before if suppliers[before] else None


def _check_vreg_ceiling_consensus(
    archive: Path | None,
    ceilings: Mapping[int, float | None],
    today: date | None = None,
) -> None:
    """Assert the Flemish cards that print a ceiling agree with Fluvius's sheet.

    The maximumtarief is one rate for the whole of Flanders, so a card stating
    another one is wrong. Read from the card TEXT, not from the archived
    snapshot: the resolver overwrites the parsed field, so a check on the
    snapshot would be tautological, and the field only started being parsed at
    schema 65 so older rows carry ``None`` whatever their card said.

    ``ceilings`` is the maximumtarief of each year's sheet, ex-VAT, as the
    integration reads it (``fluvius._fetch_sheet``); a month whose
    year it does not hold is not checked, and
    :func:`_check_fluvius_sheet` reports that.

    Two things it catches. A single supplier drifting, which is what Bolt does
    at 0,2035480 against the others' 0,3472738. And the sheet being misread,
    which shows as the MAJORITY disagreeing: that is the signal to look at
    the reader rather than to file against a card.

    Only what the shared reader sees. Mega states the same wrong figure in a
    phrasing ``parse_vreg_network_ceiling`` does not match ("Ce tarif maximum
    est de ..."), so it is absent here rather than reported; widening that
    pattern would change what every extractor using it parses, and the
    resolver already bills the regulator's figure either way.

    Either VAT basis is accepted, because a professional card prints the
    regulator's ex-VAT figure and a residential one the same figure grossed,
    at the month's rate (:func:`_residential_vat`). So is either rounded to
    the decimals a card prints, four at the least: Frank's January 2027 cards
    print 0,3599 for 0,35987.

    The month compared is :func:`_consensus_month`'s.
    """
    if archive is None:
        return
    rows = [
        row
        for row in card_rows(archive, "cards/*/*/flanders/????-??.json")
        if (registered := _CONTRACTS_BY_ID.get(row.parts[-3])) is not None
        and not getattr(registered, "professional", False)
        and row.parts[-4] not in _OFF_MARKET_SUPPLIERS
    ]
    month = _consensus_month(rows, today)
    if month is None:
        return
    sheet = ceilings.get(int(month[:4]))
    if sheet is None:
        return
    printed: dict[str, float] = {}
    for row in rows:
        if row.stem != month or row.parts[-4] in printed:
            continue
        try:
            sources = json.loads(row.read_text(encoding="utf-8"))["_sources"]
            texts = [archive / s["text"] for s in sources if s.get("text")]
        except (KeyError, TypeError, ValueError):
            continue
        for path in reversed(texts):
            if not path.exists():
                continue
            value = _parse_vreg_ceiling(read_text(path))
            if value is not None:
                printed[row.parts[-4]] = value
            break
    if not printed:
        return
    tvac = sheet * (1.0 + _residential_vat(month))
    agree = {
        name
        for name, value in printed.items()
        if min(abs(value - tvac), abs(value - sheet)) < 5e-6
        or value in (round(tvac, 4), round(sheet, 4))
    }
    odd = sorted(set(printed) - agree)
    if not odd:
        return
    # A figure with an allowance is a card error somebody has looked at, not
    # evidence that the regulator moved the ceiling, so it neither votes nor
    # counts toward the quorum. Bolt prints one, and is one of only four
    # suppliers whose sentence the reader matches: with one card unread and
    # another moved, its vote made the stale side a majority and the run
    # asked for the figure billed to be moved.
    allowances = {
        name: _vreg_ceiling_allowance(name, printed[name], month) for name in odd
    }
    moved = [name for name in odd if allowances[name] is None]
    seen = len(printed) - (len(odd) - len(moved))
    detail = ", ".join(f"{name}={printed[name]:.7f}" for name in moved)
    # A majority needs a fleet to be a majority OF, and the fleet is the cards
    # SEEN, not the cards that agree. Counting the agreeing ones instead
    # silenced this branch in the one case it exists for: when the regulator
    # moves the ceiling and the cards follow, every printing card lands in
    # ``odd``, ``agree`` collapses to zero, and a gate on ``len(agree)`` can
    # never open however many cards moved. The rows below would then call the
    # CORRECT cards stale and say no money is lost, while a misread sheet is
    # what is being billed. Only four suppliers print the sentence at all, so
    # that gate needed five printing cards to ever report a fleet-wide move.
    #
    # The floor is still worth having, and it is a floor on the EVIDENCE: one
    # card is not a fleet, so a month that captured a single stale card and
    # none of its peers says nothing about the sheet. Below it the
    # per-supplier rows still file, and those say the card is stale, which is
    # the claim one card can support.
    #
    # The federal twin guards the same way, by refusing to rank a top pair
    # that is only as large as its runner-up.
    if len(moved) > len(agree) and seen >= _VREG_CONSENSUS_QUORUM:
        _record(
            "_federal: Fluvius's VREG ceiling disagrees with the fleet",
            False,
            f"{len(moved)} of {seen} Flemish cards printing a "
            f"maximumtarief for {month} disagree with Fluvius's sheet "
            f"({sheet} ex-VAT, {tvac:.7f} incl.): {detail}. A majority means "
            "the sheet is being misread (fluvius.py), not that the cards are "
            "wrong",
            kind="tax",
        )
        return
    # One row per supplier, so an allowance can cover the one that was looked
    # at without silencing the next card to drift.
    for name in odd:
        line = (
            f"{month}: {name} prints {printed[name]:.7f} against the fleet's "
            f"{tvac:.7f} including VAT ({sheet} excluding it) on "
            f"{len(agree)} other suppliers. The ceiling is one rate for all of "
            "Flanders, so this card is stale; resolve_vreg_network_ceiling "
            "already bills the regulator's figure, so it is a card to report "
            "rather than money lost"
        )
        allowed = allowances[name]
        if allowed is not None:
            line = f"{_ALLOWED_TAX_MARKER}: {line}; {allowed}"
        _record(
            f"{name}/VREG ceiling disagrees for {month}",
            False,
            line,
            kind="tax",
        )


async def _fluvius_sheets(
    session: aiohttp.ClientSession, today: date | None = None
) -> tuple[dict[int, Any], dict[int, str]]:
    """This year's and last year's Fluvius sheets, as ``fluvius.SheetTerms``
    or ``None``, and the fetch error of each year that raised one."""
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    sheets: dict[int, Any] = {}
    errors: dict[int, str] = {}
    for year in (today.year - 1, today.year):
        try:
            sheets[year] = await _FETCH_TARIFF_SHEET(session, year)
        except Exception as err:
            sheets[year] = None
            errors[year] = _sheet_error(err)
    return sheets, errors


async def _fluvius_analog_surcharges(
    session: aiohttp.ClientSession, today: date | None = None
) -> tuple[dict[str, float | None], dict[str, str]]:
    """This year's analog kWh rate off each area's Fluvius sheet, or ``None``,
    and the fetch error of each area that raised one."""
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    surcharges: dict[str, float | None] = {}
    errors: dict[str, str] = {}
    for area in _FLUVIUS_AREAS:
        try:
            surcharges[area] = await _READ_ANALOG_SURCHARGE(session, today.year, area)
        except Exception as err:
            surcharges[area] = None
            errors[area] = _sheet_error(err)
    return surcharges, errors


def _check_fluvius_analog(
    surcharges: Mapping[str, float | None],
    errors: Mapping[str, str],
    today: date | None = None,
) -> None:
    """Assert this year's analog kWh rate still reads off every area's sheet.

    Without it an analog meter is billed the peak-metered kWh rate, 2 to 4
    c/kWh short, with a log line in Home Assistant for the only sign. One tax
    row for the eight areas, filed in the federal block's thread. An area whose
    fetch failed the way a later one recovers from passes, as in
    :func:`_check_fluvius_sheet`; a sheet that is not listed, does not read or
    gives a figure outside the bound fails.
    """
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    label = f"_federal: Fluvius {today.year} analog kWh rate unreadable"
    unread: list[str] = []
    passed: list[str] = []
    for area, surcharge in sorted(surcharges.items()):
        error = errors.get(area)
        if error is not None and _is_transient_fetch_error(error):
            passed.append(f"{area}: sheet not fetched: {error}")
        elif surcharge is None:
            unread.append(f"{area}: {error or 'not listed or not read'}")
        elif not 0.0 < surcharge < _MAX_ANALOG_SURCHARGE:
            unread.append(f"{area}: {surcharge:.7f} EUR/kWh")
    if unread:
        _record(
            label,
            False,
            "the analog meter's kWh rate could not be read off this year's "
            "Fluvius sheet, so analog meters there are billed the peak-metered "
            f"one ({'; '.join(unread)}); see fluvius.py",
            kind="tax",
        )
    elif passed:
        _record(label, True, "; ".join(passed), kind="tax")


def _check_fluvius_sheet(
    sheets: Mapping[int, Any],
    errors: Mapping[int, str],
    today: date | None = None,
) -> None:
    """Assert this year's Fluvius tariff sheet can still be read, whole.

    Without it the integration bills an earlier year's ceiling and minimum
    contribution, or where it holds no sheet the ceiling each card prints and
    the constant floor; nothing else would say the reader broke. Reported as a
    tax row, so it files in the federal block's thread and fails no pull
    request. A fetch that failed the way a later one recovers from passes, as
    the Frank freshness rows do: the integration retries it within hours, and
    a DNS blip on the runner is no broken reader.
    """
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    label = f"_federal: Fluvius {today.year} tariff sheet unreadable"
    error = errors.get(today.year)
    if error is not None and _is_transient_fetch_error(error):
        _record(label, True, f"sheet not fetched: {error}", kind="tax")
        return
    terms = sheets.get(today.year)
    if terms is None:
        detail = (
            "the maximumtarief could not be read off this year's Fluvius sheet, "
            "so Flemish cards are billed with the latest earlier sheet's, or the "
            "one they print where that is higher or no earlier sheet is held"
        )
    elif terms.floor_kw is None:
        detail = (
            "the minimum contribution could not be read off this year's Fluvius "
            "sheet, so the capacity floor falls back to the latest earlier "
            "sheet's, or to VREG_CAPACITY_FLOOR_KW where none is held"
        )
    else:
        return
    if error is not None:
        detail = f"{detail} ({error})"
    _record(
        label,
        False,
        f"{detail}; see fluvius.py and the listing it starts from",
        kind="tax",
    )


def _record_law_failure(label: str, err: BaseException) -> None:
    """A read of the law that raised: passed with the error when the network
    failed the way a later read recovers from, a tax row otherwise."""
    error = (
        str(err)
        if isinstance(err, _EXTRACTOR_ERROR)
        else f"{type(err).__name__}: {err}"
    )
    if isinstance(err, TimeoutError) or _is_transient_fetch_error(error):
        _record(label, True, f"not fetched: {error}", kind="tax")
        return
    _record(label, False, f"{error}; see excise_law.py", kind="tax")


async def _check_excise_law(
    session: aiohttp.ClientSession, today: date | None = None
) -> bool:
    """Assert Justel's article 419 still reads the way the integration reads
    it, and hold it for the federal tax block to be measured against.

    The integration bills every residential month's excise from it, and the
    social tariff's protected rate, so a page it no longer reads leaves each
    card billed on the excise it prints, a stale card's included, and the
    social tariff unpriced, with nothing else saying the reader broke. The
    wording before the current one is read the same way, with the law that
    ended it: when they no longer read, a card standing in for one of their
    months is billed the levies it prints. Tax rows, like the Fluvius sheet:
    they file in the federal block's thread and fail no pull request, and a
    fetch that failed the way a later one recovers from passes.

    True when the current wording was read and held, which the federal check
    then measures the fleet against.
    """
    law = _EXCISE_LAW
    if law is None:
        return False
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    label = "_federal: the excise law on Justel unreadable"
    try:
        page = await _fetch_with_retry(
            partial(_fetch_text, session, law.EXCISE_LAW_URL)
        )
        table = law.parse(page)
    except Exception as err:
        _record_law_failure(label, err)
        return False
    law.hold_read(table)
    missing = [
        kind
        for kind, rate in (
            ("household", law.standard_excise(today)),
            ("protected customer's", law.protected_excise(today)),
        )
        if rate is None
    ]
    _record(
        label,
        not missing,
        f"no {' or '.join(missing)} rate for {today:%Y-%m}; see excise_law.py"
        if missing
        else "",
        kind="tax",
    )
    label = "_federal: the excise law's earlier wording on Justel unreadable"
    try:
        archived = await _fetch_with_retry(
            partial(_fetch_text, session, law.EXCISE_LAW_ARCHIVE_URL)
        )
        schedule, dossier = law.parse_archive(archived)
        amending = await _fetch_with_retry(
            partial(_fetch_text, session, law.law_url(dossier))
        )
        law.after_transitions(schedule, dossier, amending)
    except Exception as err:
        _record_law_failure(label, err)
        return True
    _record(label, True, kind="tax")
    return True


# The pages the operators publish the hours on that day_night.is_offpeak and
# pricing.dso_impact_band bill by. sibelga.be answers 403, so Brussels is not
# watched.
_FLUVIUS_HOURS_URL = (
    "https://www.fluvius.be/nl/aansluitingen/uren-van-het-dag-en-nachttarief"
)
_ORES_BIHORAIRE_URL = "https://www.ores.be/comprendre-ma-facture/bihoraire/"
_ORES_IMPACT_URL = "https://www.ores.be/comprendre-ma-facture/impact/"
# "van 7 tot 22 uur", "de 11h à 17 h", "entre 1h et 7h".
_HOUR_RANGE_RE = re.compile(
    r"(\d{1,2})\s*(?:h|uur)?\s*(?:à|tot|et)\s*(\d{1,2})\s*(?:h|uur)"
)
# A script or style block runs from its opening tag to the first closing tag
# of the same name in any case. The opening is read as the pattern
# "<(script|style)\b.*?</\1>" read it, and the close is looked for in a copy
# folded the way that pattern compared it: A to Z, and the capital I with a
# dot, which folds to "i".
_NOISE_OPEN_RE = re.compile(r"<(script|style)\b", re.I)
_TAG_CASE = {**{c: c + 32 for c in range(ord("A"), ord("Z") + 1)}, 0x130: ord("i")}


def _without_noise(page: str) -> str:
    """``page`` with each script and style block replaced by a space.

    A block with no closing tag after it stays as it is and the next opening
    is looked for past its "<", as the pattern did. A closing tag is looked
    for once and serves every opening before it: the pattern read to the end
    of the page from each opening with no close, the square of a page of
    them.
    """
    folded = page.translate(_TAG_CASE)
    found: dict[str, int] = {}
    out: list[str] = []
    kept = pos = 0
    while (opening := _NOISE_OPEN_RE.search(page, pos)) is not None:
        close = f"</{opening[1].translate(_TAG_CASE)}>"
        end = found.get(close)
        if end is None or 0 <= end < opening.end():
            end = found[close] = folded.find(close, opening.end())
        if end < 0:
            pos = opening.start() + 1
            continue
        out.append(page[kept : opening.start()])
        out.append(" ")
        kept = pos = end + len(close)
    out.append(page[kept:])
    return "".join(out)


# Bound by _load_providers to providers/_markup.strip_tags, the integration's
# own tag stripper, rather than a copy of its pattern here: a page of stray
# "<" cost that copy the square of its length.
def _strip_tags(_page: str) -> str:
    raise RuntimeError("providers not loaded")


def _page_text(page: str) -> str:
    """An HTML page as one line of visible text."""
    return " ".join(unescape(_strip_tags(_without_noise(page))).split())


def _published_hours(sentence: str) -> set[int]:
    """The hours of the day every range in ``sentence`` covers, across
    midnight where one runs over it (22h à 7h)."""
    hours: set[int] = set()
    for start, end in _HOUR_RANGE_RE.findall(sentence):
        hour, stop = int(start) % 24, int(end) % 24
        while hour != stop:
            hours.add(hour)
            hour = (hour + 1) % 24
    return hours


def _schedule_watch(day: date) -> list[tuple[str, str, re.Pattern[str], set[int]]]:
    """Each watched schedule: its name, page, the sentence stating it and the
    hours of ``day``, a working day, the integration bills that way."""
    flanders = _DAY_NIGHT.REGION_FLANDERS
    wallonia = _DAY_NIGHT.REGION_WALLONIA

    def hours(test: Callable[[datetime], bool]) -> set[int]:
        return {h for h in range(24) if test(datetime(day.year, day.month, day.day, h))}

    def offpeak(region: str, **kwargs: Any) -> Callable[[datetime], bool]:
        return lambda when: bool(_DAY_NIGHT.is_offpeak(when, region, **kwargs))

    def band(name: str) -> Callable[[datetime], bool]:
        return lambda when: bool(_IMPACT_BAND(when) == name)

    early = _DAY_NIGHT.DAY_START_EARLY
    return [
        (
            "Fluvius day",
            _FLUVIUS_HOURS_URL,
            re.compile(
                r"dagtarief geldt van maandag tot en met vrijdag "
                r"(van \d{1,2} tot \d{1,2} uur)"
            ),
            set(range(24)) - hours(offpeak(flanders)),
        ),
        (
            "Fluvius early day",
            _FLUVIUS_HOURS_URL,
            re.compile(
                r"is het dagtarief (van \d{1,2} tot \d{1,2} uur) van maandag tot en met"
            ),
            set(range(24)) - hours(offpeak(flanders, day_start=early)),
        ),
        (
            "ORES off-peak",
            _ORES_BIHORAIRE_URL,
            re.compile(
                r"Heures creuses\s*:\s*"
                r"((?:(?:et\s+)?de\s+\d{1,2}\s*h\s*à\s*\d{1,2}\s*h\s*)+)"
            ),
            hours(offpeak(wallonia)),
        ),
        (
            "ORES Impact ECO",
            _ORES_IMPACT_URL,
            re.compile(r"ECO \(€\)([^.]*)\."),
            hours(band("eco")),
        ),
        (
            "ORES Impact MEDIUM",
            _ORES_IMPACT_URL,
            re.compile(r"MEDIUM \(€€\)([^.]*)\."),
            hours(band("medium")),
        ),
        (
            "ORES Impact PIC",
            _ORES_IMPACT_URL,
            re.compile(r"PIC \(€€€\)([^.]*)\."),
            hours(band("pic")),
        ),
    ]


async def _check_dso_schedules(
    session: aiohttp.ClientSession, today: date | None = None
) -> None:
    """Assert the operators still publish the hours the integration bills by.

    The bi-hourly schedules and the Walloon Impact bands are written into
    ``day_night.py`` and ``pricing.py``: no source states them in a form to
    bill from. So each page's sentence is turned into the hours it covers and
    held against what the code classifies on the next working day, and a page
    that no longer states them, or states other hours, is reported. Reported
    as a tax row, under its own issue title, so it fails no pull request. A
    page that failed the way a later fetch recovers from passes, as in
    :func:`_check_fluvius_sheet`.
    """
    day = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    while day.weekday() >= 5 or _DAY_NIGHT.is_belgian_holiday(day):
        day += timedelta(days=1)
    pages: dict[str, str] = {}
    errors: dict[str, str] = {}
    for name, url, pattern, billed in _schedule_watch(day):
        if url not in pages and url not in errors:
            try:
                pages[url] = _page_text(await _fetch_text(session, url))
            except _EXTRACTOR_ERROR as err:
                errors[url] = str(err)
        label = f"_schedule: {name} hours no longer match"
        if url in errors:
            ok = _is_transient_fetch_error(errors[url])
            _record(label, ok, f"{url} could not be read: {errors[url]}", kind="tax")
            continue
        match = pattern.search(pages[url])
        if match is None:
            detail = f"{url} no longer states the hours in the words this reads"
        elif (published := _published_hours(match.group(1))) != billed:
            detail = (
                f"{url} says {match.group(1).strip()!r}, hours {sorted(published)}, "
                f"where the integration bills {sorted(billed)}; update "
                "day_night.py or pricing.py, with the date it changed"
            )
        else:
            continue
        _record(label, False, detail, kind="tax")


def _check_federal_tax_consensus(
    archive: Path | None, *, law_read: bool = False, today: date | None = None
) -> None:
    """Assert every supplier prints the same federal tax block for a month,
    and the one the integration bills.

    The federal excise and the federal energy contribution are set by law, so
    for one month and one region every card in the country carries the same
    pair. A supplier whose generator renders the tax block from a template and
    forgets to update it therefore prints last quarter's figures while parsing
    perfectly, which is the same blind spot ``_check_card_freshness`` covers
    for a superseded card: healthy fetch, healthy parse, wrong money.

    Ecofix is why this exists. Its September 2026 card carried excise
    0,0503288 with a 0,0020417 contribution beside it, the scheme that ended on
    1 August 2026, where every other supplier's card for the same month carried
    a flat 0,04876 and no contribution: 0,0036105 EUR/kWh, about 12,64 EUR a
    year on 3.500 kWh, billed silently.

    Read from the card archive the run already clones rather than from the
    network, so it costs nothing and compares what installations are actually
    served, on the month :func:`_consensus_month` picks. Skipped when the
    archive is not there, which is a fork's run.

    Residential contracts only. A professional card bills a DEGRESSIVE excise,
    so its rate is a blend over the entry's volume and legitimately sits far
    below the residential one: measured on the September 2026 archive, every
    `_pro_` contract carries 0,01421 against the residential 0,04876, and
    grouping them together would file eight rows a day against cards that are
    correct.

    Each pair is compared including VAT, the basis nearly every card prints.
    Ecopower prints its levies excluding VAT and stores vat_rate 0.06, so its
    0,046 is the fleet's 0,04876: compared raw, its September 2026 card filed
    against a figure that was right.

    The majority is the answer, and a tie is not reported: with two suppliers
    disagreeing there is no consensus to measure against, and guessing which
    is right is how a check starts filing issues against the wrong card.

    The majority is the pair printed in full by the most suppliers, and a
    card printing it rounded agrees with it and counts towards it
    (:func:`_rounded_block`). Bolt and Elegant print the household excise
    to three decimals in c/kWh and TotalEnergies to two, so November 2026's
    4,4732 filed all three against the fleet on December 2026's first
    comparison.

    Every card agreeing is not enough. With the law read (``law_read``,
    :func:`_check_excise_law`), the pair two suppliers or more print is
    measured against what the integration bills each of them
    (:func:`_billed_tax_block`): a fleet agreeing with itself and not with
    the law means the law was misread or changed and was not followed, or
    the contribution the integration strikes out came back, and every
    residential month is billed on it.
    """
    if archive is None:
        return
    rows = card_rows(archive, "cards/*/*/*/????-??.json")
    residential = [
        row
        for row in rows
        # getattr, like the shape lookup below: the provider modules are loaded
        # dynamically, so the registry is typed as object here.
        if (registered := _CONTRACTS_BY_ID.get(row.parts[-3])) is not None
        and not getattr(registered, "professional", False)
        and row.parts[-4] not in _OFF_MARKET_SUPPLIERS
    ]
    month = _consensus_month(residential, today)
    if month is None:
        return
    # region -> {(excise, contribution): [supplier, ...]}
    seen: dict[str, dict[tuple[float, float], list[str]]] = {}
    for row in residential:
        if row.stem != month:
            continue
        supplier, _contract, region = row.parts[-4:-1]
        try:
            taxes = json.loads(row.read_text(encoding="utf-8"))["taxes"]
            # A card leaving a levy out has no whole block to compare: its
            # placeholders are billed from the law.
            if taxes.get("federal_levies_unread"):
                continue
            basis = 1.0 + float(taxes.get("vat_rate") or 0.0)
            pair = (
                round(float(taxes["federal_excise"]) * basis, 7),
                round(float(taxes["energy_contribution"]) * basis, 7),
            )
        except (KeyError, TypeError, ValueError):
            continue
        by_pair = seen.setdefault(region, {})
        if supplier not in by_pair.setdefault(pair, []):
            by_pair[pair].append(supplier)
    billed = _billed_tax_block(month) if law_read else None
    measured: list[str] = []
    apart: list[str] = []
    for region, by_pair in sorted(seen.items()):
        # The majority is the pair printed in full by the most suppliers, and
        # a card printing it rounded agrees with it and counts towards it.
        # Only towards it: stale pairs round one another too, Aspiravi's and
        # Belvus's that of Ecofix's pre-August block, and pooling them could
        # outnumber the cards that are right.
        full = sorted(
            (
                pair
                for pair in by_pair
                if not any(_rounded_block(pair, other) for other in by_pair)
            ),
            key=lambda pair: (-len(by_pair[pair]), pair),
        )
        top_pair = full[0]
        if len(full) > 1 and len(by_pair[full[1]]) == len(by_pair[top_pair]):
            continue
        top_suppliers = set(by_pair[top_pair])
        rivals: list[tuple[float, float]] = []
        for pair in sorted(by_pair, key=lambda pair: (-len(by_pair[pair]), pair)):
            if _rounded_block(pair, top_pair):
                top_suppliers.update(by_pair[pair])
            elif pair != top_pair:
                rivals.append(pair)
        if rivals and len(by_pair[rivals[0]]) >= len(top_suppliers):
            continue
        if billed is not None and len(top_suppliers) >= 2:
            measured.append(region)
            if any(abs(a - b) >= 5e-6 for a, b in zip(top_pair, billed, strict=True)):
                apart.append(
                    f"{region}: excise {top_pair[0]} + contribution {top_pair[1]} "
                    f"on {', '.join(sorted(top_suppliers))}"
                )
        # One row per supplier, each judged on its own allowance: several
        # suppliers can print the same stale pair, and naming the row after the
        # first of them let an allowance granted to one cover the others.
        for pair in rivals:
            for supplier in sorted(by_pair[pair]):
                detail = (
                    f"{region}: excise {pair[0]} + contribution {pair[1]} against "
                    f"{top_pair[0]} + {top_pair[1]} on {len(top_suppliers)} other "
                    f"suppliers ({', '.join(sorted(top_suppliers))})"
                )
                allowed = _tax_block_allowance(supplier, pair[0], pair[1], month)
                if allowed is not None:
                    detail = f"{_ALLOWED_TAX_MARKER}: {detail}; {allowed}"
                _record(
                    f"{supplier}/federal tax block disagrees for {month}",
                    False,
                    detail,
                    kind="tax",
                )
    if billed is not None and measured:
        _record(
            f"_federal: the tax block of {month} disagrees with the law",
            not apart,
            f"{'; '.join(apart)}, where the integration bills excise "
            f"{billed[0]} + contribution {billed[1]}"
            if apart
            else "",
            kind="tax",
        )


def _rounded_block(printed: tuple[float, float], exact: tuple[float, float]) -> bool:
    """Whether the ``printed`` pair is the ``exact`` one with a figure or
    both rounded half up to fewer decimals.

    Bolt and Elegant print December 2026's 4,4732 c/kWh as 4,473 and
    TotalEnergies as 4,47: the right figure, and nothing to report. Four
    decimals in EUR at least, two in c/kWh: a coarser figure could hide a
    step of the excise, which moves it by 0,2 c/kWh or more.
    """
    return printed != exact and all(
        shown == figure or _rounds_to(shown, figure)
        for shown, figure in zip(printed, exact, strict=True)
    )


def _rounds_to(shown: float, figure: float) -> bool:
    """Whether ``shown`` is ``figure`` rounded half up to four decimals or
    more, but fewer than it has."""
    printed = Decimal(str(shown)).normalize()
    exact = Decimal(str(figure)).normalize()
    if not (printed.is_finite() and exact.is_finite()):
        return False
    places = -int(printed.as_tuple().exponent)
    if not 4 <= places < -int(exact.as_tuple().exponent):
        return False
    return exact.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP) == printed


def _billed_tax_block(month: str) -> tuple[float, float] | None:
    """What the integration bills a residential card of ``month``
    (``YYYY-MM``) for the federal excise and the energy contribution,
    including VAT at the month's rate, whatever the card prints: the law's
    household excise, as :func:`_check_excise_law` held it, and no
    contribution from the month the law struck it
    (``providers/_resolve.py``). None for a month either is billed as the
    card prints it."""
    parsed = label_month(month)
    if _EXCISE_LAW is None or parsed is None or parsed < _CONTRIBUTION_ZEROED_FROM:
        return None
    excise = _EXCISE_LAW.standard_excise(date(parsed[0], parsed[1], 1))
    if excise is None:
        return None
    return round(excise * (1.0 + _residential_vat(month)), 7), 0.0


def _residential_vat(month: str) -> float:
    """The rate the integration grosses a figure on a card of ``month``
    (``YYYY-MM``) that states none at: the month's in the card archive's VAT
    table once :func:`_check_vat_table` has held it, else const.py's."""
    parsed = label_month(month)
    if _VAT_RATES is None or parsed is None:
        return _VAT_RATE_REDUCED
    return float(_VAT_RATES.residential_vat(date(parsed[0], parsed[1], 1)))


def _check_vat_table(archive: Path | None) -> None:
    """Hold the card archive's VAT table, as installations read it, so the
    checks after it gross a figure on a card stating no rate at the month's
    rate, as the integration does: run before them. Without the archive,
    which is a fork's run, they gross at const.py's rate. A table that does
    not read is a tax row, like the Fluvius sheet: every installation then
    keeps the table it held before."""
    if archive is None or _VAT_RATES is None:
        return
    label = "_federal: the archive's VAT table unreadable"
    path = archive / "vat.json"
    try:
        table = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(table, Mapping) or "residential" not in table:
            raise ValueError("no residential rates")
    except (OSError, ValueError) as err:
        _record(label, False, f"{path.name}: {type(err).__name__}: {err}", kind="tax")
        return
    _VAT_RATES.hold(table)
    _record(label, True, kind="tax")


def _check_vat_consensus(archive: Path | None, today: date | None = None) -> None:
    """Assert every residential card of a month states the same VAT rate.

    The rate is set by law, so a card stating another one is out of date or
    misread, and the month it disagrees about is one the archive's vat.json
    leaves out, installations holding the last month the cards agreed on. Same
    shape as :func:`_check_federal_tax_consensus`: the month
    :func:`_consensus_month` picks, the majority is the answer, a tie is not
    reported, and it files under the tax kind, being no parser bug of this
    repository.
    """
    if archive is None:
        return
    rows = card_rows(archive, "cards/*/*/*/????-??.json")
    residential = [
        row
        for row in rows
        if (registered := _CONTRACTS_BY_ID.get(row.parts[-3])) is not None
        and not getattr(registered, "professional", False)
    ]
    month = _consensus_month(residential, today)
    if month is None:
        return
    by_rate: dict[float, set[str]] = {}
    for row in residential:
        if row.stem != month:
            continue
        try:
            rate = json.loads(row.read_text(encoding="utf-8"))["taxes"].get(
                "card_vat_rate"
            )
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(rate, (int, float)):
            by_rate.setdefault(round(float(rate), 4), set()).add(row.parts[-4])
    if len(by_rate) < 2:
        return
    ranked = sorted(by_rate.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    (top_rate, top_suppliers), (_, runner_up) = ranked[0], ranked[1]
    if len(top_suppliers) == len(runner_up):
        return
    for rate, suppliers in ranked[1:]:
        for supplier in sorted(suppliers):
            _record(
                f"{supplier}/VAT rate disagrees for {month}",
                False,
                f"states {rate:g} against {top_rate:g} on {len(top_suppliers)} "
                f"other suppliers ({', '.join(sorted(top_suppliers))})",
                kind="tax",
            )


# The regulated network figures a card prints, compared across suppliers.
# Each is set by the distribution system operator and the regional regulator,
# so for one month and one DSO every card carries the same figure once put on
# one VAT basis. Excluded: the VREG ceiling, which has its own check above,
# and the Brussels OSP table, which is a dict of tiers.
_NETWORK_FIELDS: tuple[str, ...] = (
    "distribution_single",
    "distribution_peak",
    "distribution_offpeak",
    "distribution_exclusive_night",
    "distribution_pic",
    "distribution_medium",
    "distribution_eco",
    "transport",
    "data_management_per_year",
    "capacity_eur_per_kw_year",
    "prosumer_eur_per_kva_year",
    "brussels_power_term_above_13kva",
)

# Two figures within this share of each other are the same figure: a
# residential card prints four decimals including 6% VAT and a professional
# one the regulator's ex-VAT figure, and the round trip moves the last digit.
# The smallest real disagreement in the September 2026 archive is 2%.
_NETWORK_TOLERANCE = 0.01

# Figures that differ from the fleet by the card's STRUCTURE rather than by a
# stale or mistyped number, keyed (contract or supplier, region, field). They
# do not vote and are not reported, like _NO_STANDING_CHARGE: a structure does
# not drift the way a price does. Each one is documented where it is billed.
_NETWORK_STRUCTURAL: dict[tuple[str, str, str], str] = {
    # Bolt prints the metering term alone; resolve_brussels_power_term adds
    # the Brugel power term the other cards fold into this figure.
    ("bolt", "brussels", "data_management_per_year"): "power term added from Brugel",
    # The trihoraire card prints only the three Impact bands, and tou_impact
    # forces the Impact mode, so the single rate it stores (the Pic figure) is
    # never billed.
    ("cociter_variable_impact", "wallonia", "distribution_single"): "never billed",
    # The same card's terme fixe: the Impact configuration charges none, which
    # the card prints as 0,00 from October 2026, and fees.py drops the Walloon
    # fixed term on an Impact entry whatever the card says.
    ("cociter_variable_impact", "wallonia", "data_management_per_year"): "never billed",
}

# A card figure that disagrees with the fleet, already looked at: the
# integration bills what each card prints, so an entry on these cards pays
# the card's figure. Keyed on the exact figure stored, so a supplier that
# changes it by a digit files again. Every allowance expires on 2027-01-01,
# when the DSOs publish next year's tariffs and every card is reprinted, with
# the month of the cards compared (_allowed).
_KNOWN_NETWORK_FIGURES: dict[tuple[str, str, str, float], tuple[date, str]] = {}


def _allow_network(
    supplier: str, dso: str, figures: dict[str, float], why: str
) -> None:
    for field, value in figures.items():
        _KNOWN_NETWORK_FIGURES[(supplier, dso, field, round(value, 6))] = (
            date(2027, 1, 1),
            why,
        )


_BOLT_PRO_STALE = (
    "the professional card prints the ORES and AIEG rates half the cards printed "
    "in January and every other card had dropped by February; billed as printed"
)
_BOLT_PRO_MEDIUM = (
    "the professional card prints the Pic rate in the Medium column; billed as printed"
)
_allow_network(
    "bolt",
    "ores",
    {
        "distribution_single": 0.1085,
        "distribution_peak": 0.1207,
        "distribution_offpeak": 0.0652,
        "distribution_exclusive_night": 0.0652,
        "distribution_pic": 0.1518,
        "distribution_eco": 0.0435,
    },
    _BOLT_PRO_STALE,
)
_allow_network(
    "bolt",
    "ores",
    {"distribution_medium": 0.1518},
    f"{_BOLT_PRO_STALE}, and the Pic rate in the Medium column",
)
_allow_network(
    "bolt",
    "aieg",
    {
        "distribution_single": 0.0998,
        "distribution_peak": 0.111,
        "distribution_offpeak": 0.0602,
        "distribution_exclusive_night": 0.0602,
        "distribution_pic": 0.1395,
        "distribution_medium": 0.0899,
        "distribution_eco": 0.0403,
    },
    _BOLT_PRO_STALE,
)
_allow_network("bolt", "aiesh", {"distribution_medium": 0.1799}, _BOLT_PRO_MEDIUM)
_allow_network("bolt", "resa", {"distribution_medium": 0.1426}, _BOLT_PRO_MEDIUM)
_allow_network("bolt", "rew", {"distribution_medium": 0.1615}, _BOLT_PRO_MEDIUM)
_allow_network(
    "bolt",
    "ores",
    {"distribution_medium": 0.1038},
    "the residential card's ORES Medium rate is 4% under every other card's; "
    "billed as printed",
)
_allow_network(
    "ebem",
    "fluvius_antwerpen",
    {"distribution_single": 0.0524},
    "the dynamic card prints 5,24 where EBEM's own other cards print 5,35; "
    "billed as printed",
)
_allow_network(
    "belvus",
    "fluvius_west",
    {"distribution_exclusive_night": 0.056},
    "prints 5,6 where Fluvius's sheet and every other card print 5,99; "
    "billed as printed",
)
_allow_network(
    "belvus",
    "fluvius_imewo",
    {"distribution_single": 0.0542},
    "prints 5,42 where Fluvius's sheet and every other card print 5,54; "
    "billed as printed",
)
_allow_network(
    "mega",
    "fluvius_halle_vilvoorde",
    {"prosumer_eur_per_kva_year": 58.43},
    "prints 58,43 where every other card prints 62,66; billed as printed",
)
_allow_network(
    "mega",
    "fluvius_halle_vilvoorde",
    {"prosumer_eur_per_kva_year": 55.12},
    "the professional card prints 55,12 ex VAT where the others print 59,11; "
    "billed as printed",
)


def _network_allowance(
    supplier: str, dso: str, field: str, printed: float, month: str
) -> str | None:
    """The reason this exact network figure is allowed on a card of
    ``month``, or ``None``."""
    known = _KNOWN_NETWORK_FIGURES.get((supplier, dso, field, round(printed, 6)))
    if known is None or not _allowed(known[0], month):
        return None
    return known[1]


def _check_archive_row_months(archive: Path | None) -> None:
    """Assert every live row of the card archive holds a card of its month.

    The archive files a card it caught live under the month its title names
    (``_card_month``, scripts/archive_cards.py), and the integration bills a
    closed month on that row. A live row naming another month was written
    over: the replay of 3 November 2026 put November's cards into four
    October rows (issue #156), found only because the federal tax check
    happened to compare October rows that day. A row mirrored from a
    supplier's archive answers for the month it was asked for, whatever its
    title says, so it is left out: Ecopower's dynamic card stays in force
    across months. So is a card with no end date naming an earlier month,
    filed under each month it was seen in force in as well (``copied_row``).
    """
    if archive is None:
        return
    rows = sorted(archive.glob("cards/*/*/*/????-??.json"))
    wrong = 0
    for row in rows:
        try:
            data = json.loads(row.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, Mapping) or data.get("_via", "live") != "live":
            continue
        if copied_row(data, row.stem):
            continue
        label = str(data.get("publication_label") or "")
        named = label_month(label)
        if named is None or f"{named[0]:04d}-{named[1]:02d}" == row.stem:
            continue
        wrong += 1
        supplier, contract, region = row.parts[-4:-1]
        _record(
            f"_archive: {supplier}/{contract}/{region}/{row.stem} holds its month's card",
            False,
            f"the row holds the card of {named[0]:04d}-{named[1]:02d} ({label!r})",
        )
    if not wrong:
        _record(
            "_archive: every live row holds its month's card", True, f"{len(rows)} rows"
        )


@dataclass(frozen=True)
class _NetworkVote:
    """What the month's cards print for one DSO's network field: each
    supplier's printed figure with its ex-VAT value and the number of its
    cards printing it, and those figures grouped within
    ``_NETWORK_TOLERANCE`` of each other, the most voters first."""

    figures: dict[tuple[str, float], list[Any]]
    ranked: list[list[tuple[str, float]]]


def _voters(cluster: list[tuple[str, float]]) -> set[str]:
    return {supplier for supplier, _ in cluster}


def _same_network_figure(figure: float, anchor: float) -> bool:
    return figure == anchor or (
        bool(anchor) and abs(figure / anchor - 1.0) < _NETWORK_TOLERANCE
    )


def _network_votes(
    archive: Path, today: date | None = None
) -> tuple[str, dict[tuple[str, str, str], _NetworkVote]] | None:
    """The month :func:`_consensus_month` picks and, by region, DSO and
    field, what its cards print, or ``None`` when no row is of that month.

    Each row is put on the ex-VAT basis first: a residential card stores the
    figure including VAT, at the rate it states or else the month's
    (:func:`_residential_vat`), and a professional one the regulator's ex-VAT
    figure. The social tariff's rows, those of a card printing no network
    table (``_SHEET_NETWORK_SUPPLIERS``), those of a card named as printing
    another year's (``network_year``), which the month is not billed on once
    its own sheet is read, and the figures a card's structure sets apart
    (``_NETWORK_STRUCTURAL``) do not vote.
    """
    rows = [
        row
        for row in card_rows(archive, "cards/*/*/*/????-??.json")
        if row.parts[-4] not in _OFF_MARKET_SUPPLIERS | _SHEET_NETWORK_SUPPLIERS
    ]
    month = _consensus_month(rows, today)
    if month is None:
        return None
    # (region, dso, field) -> {(supplier, printed): [ex-VAT value, contracts]}
    seen: dict[tuple[str, str, str], dict[tuple[str, float], list[Any]]] = {}
    for row in rows:
        if row.stem != month:
            continue
        supplier, contract, region = row.parts[-4:-1]
        try:
            snap = json.loads(row.read_text(encoding="utf-8"))
            if snap.get("network_year") not in (None, int(month[:4])):
                continue
            vat = float(snap["taxes"].get("vat_rate") or 0.0)
            stated = float(
                snap["taxes"].get("card_vat_rate") or _residential_vat(month)
            )
            dsos = snap.get("dsos") or {}
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        # A VAT-inclusive card, at the rate it states or else the residential one.
        basis = 1.0 + stated if vat == 0.0 else 1.0
        for dso, overlay in dsos.items():
            if not isinstance(overlay, dict):
                continue
            for field in _NETWORK_FIELDS:
                value = overlay.get(field)
                # A zero votes like any other figure. Where a whole region
                # folds the term away (Flemish transport) every card prints
                # it, and a reader falling back to zero for a column it could
                # not read disagrees with the cards that read one.
                if not isinstance(value, (int, float)):
                    continue
                if (contract, region, field) in _NETWORK_STRUCTURAL or (
                    supplier,
                    region,
                    field,
                ) in _NETWORK_STRUCTURAL:
                    continue
                printed = round(float(value), 6)
                entry = seen.setdefault((region, dso, field), {}).setdefault(
                    (supplier, printed), [printed / basis, 0]
                )
                entry[1] += 1
    votes: dict[tuple[str, str, str], _NetworkVote] = {}
    for key, figures in seen.items():
        clusters: list[list[tuple[str, float]]] = []
        for voted in sorted(figures, key=lambda k: figures[k][0]):
            for cluster in clusters:
                if _same_network_figure(figures[voted][0], figures[cluster[0]][0]):
                    cluster.append(voted)
                    break
            else:
                clusters.append([voted])
        ranked = sorted(clusters, key=lambda c: (-len(_voters(c)), figures[c[0]][0]))
        votes[key] = _NetworkVote(figures, ranked)
    return month, votes


def _check_network_consensus(archive: Path | None, today: date | None = None) -> None:
    """Assert every supplier prints the same regulated network figures.

    Distribution, transport, metering, capacity and prosumer tariffs are set
    per DSO by the regulators, so for one month and one DSO every card carries
    the same figures. The integration bills each card as printed, so a card
    carrying a stale or mistyped row bills its households that figure: Bolt's
    professional card printed the Pic rate in the Medium column for four
    Walloon DSOs, which billed every Medium hour of an Impact entry at Pic,
    and nothing reported it.

    Read from the card archive like the federal check, on the month
    :func:`_consensus_month` picks, each figure on the ex-VAT basis
    (:func:`_network_votes`). Figures within ``_NETWORK_TOLERANCE`` of each
    other are one figure, the supplier is the voter, and a tie is not
    reported.
    """
    if archive is None:
        return
    held = _network_votes(archive, today)
    if held is None:
        return
    month, votes = held
    for (region, dso, field), vote in sorted(votes.items()):
        figures, ranked = vote.figures, vote.ranked
        if len(ranked) < 2:
            continue
        top, runner_up = ranked[0], ranked[1]
        if len(_voters(top)) == len(_voters(runner_up)):
            continue
        agreed = figures[top[0]][0]
        for cluster in ranked[1:]:
            for supplier, printed in cluster:
                detail = (
                    f"{region} {dso}: {field} {printed} "
                    f"({figures[(supplier, printed)][0]:.6f} ex VAT) on "
                    f"{figures[(supplier, printed)][1]} card(s) against "
                    f"{agreed:.6f} ex VAT on {len(_voters(top))} suppliers' cards"
                )
                allowed = _network_allowance(supplier, dso, field, printed, month)
                if allowed is not None:
                    detail = f"{_ALLOWED_NETWORK_MARKER}: {detail}; {allowed}"
                _record(
                    f"{supplier}/{dso} {field} {printed} disagrees for {month}",
                    False,
                    detail,
                    kind="network",
                )


def _month_before(month: str) -> str:
    """The ``YYYY-MM`` before ``month``."""
    year, number = int(month[:4]), int(month[5:7])
    return f"{year - 1}-12" if number == 1 else f"{year}-{number - 1:02d}"


def _month_after(month: str) -> str:
    """The ``YYYY-MM`` after ``month``."""
    year, number = int(month[:4]), int(month[5:7])
    return f"{year + 1}-01" if number == 12 else f"{year}-{number + 1:02d}"


def _check_month_jumps(archive: Path | None, today: date | None = None) -> None:
    """Assert no card holds a figure far from its contract's card of the
    month before (:mod:`month_jump`).

    Each contract and region is judged on its newest row against the row of
    the month before, when the newest is of the running month, the one
    before it (a card published in arrears or late) or the next (one
    published ahead). An older newest row is a withdrawn product, which
    would repeat its last move for good. A figure the network check reads
    as the card's structure is left out here too, and so is another
    region's green cost, which bills nobody in the row's own: a card printed
    for every region carried the three until the supplier split it.
    """
    if archive is None:
        return
    if today is None:
        today = datetime.now(ZoneInfo("Europe/Brussels")).date()
    running = f"{today:%Y-%m}"
    recent = {_month_before(running), running, _month_after(running)}
    for folder in sorted(p for p in archive.glob("cards/*/*/*") if p.is_dir()):
        rows = sorted(folder.glob("????-??.json"))
        if len(rows) < 2 or rows[-1].stem not in recent:
            continue
        before, newest = rows[-2], rows[-1]
        if before.stem != _month_before(newest.stem):
            continue
        supplier, contract, region = folder.parts[-3:]
        # A row that does not read as a card is left out, as the network
        # check leaves it, rather than ending the check for every folder.
        try:
            moved = month_jump.jumps(
                json.loads(before.read_text(encoding="utf-8")),
                json.loads(newest.read_text(encoding="utf-8")),
            )
        except (OSError, ValueError, AttributeError):
            continue
        for jump in moved:
            name = jump.field.rsplit(".", 1)[-1]
            if (contract, region, name) in _NETWORK_STRUCTURAL or (
                supplier,
                region,
                name,
            ) in _NETWORK_STRUCTURAL:
                continue
            if name in _RENEWABLES_FIELD.values() and name != _RENEWABLES_FIELD.get(
                region
            ):
                continue
            # Seven decimals, as _KNOWN_JUMPS keys them, so an allowance can
            # be written from the report.
            was, now = round(jump.before, 7), round(jump.after, 7)
            detail = (
                f"{jump.field} {was!r} on the {before.stem} card, "
                f"{now!r} on the {newest.stem} card"
            )
            known = _KNOWN_JUMPS.get((contract, region, jump.field, was, now))
            if known is not None and _allowed(known[0], newest.stem):
                detail = f"{_ALLOWED_JUMP_MARKER}: {detail}; {known[1]}"
            _record(
                f"{supplier}/{contract}/{region}: {jump.field} moved from "
                f"{was!r} to {now!r} in {newest.stem}",
                False,
                detail,
                kind="jump",
            )


# Each regulator a custom entry can take its whole network from, by region,
# and the module that reads its sheet, for the row to send the triager to.
_NETWORK_SHEETS: dict[str, tuple[str, str]] = {
    "flanders": ("Fluvius", "fluvius.py"),
    "brussels": ("Brugel", "brugel.py"),
    "wallonia": ("CWaPE", "cwape.py"),
}
# How many suppliers have to print a figure before a sheet giving another one
# is read as misread. One card is not a fleet: a stale one would call a sheet
# read right wrong.
_NETWORK_SHEET_QUORUM: int = 2


def _sheet_error(err: BaseException) -> str:
    """What a sheet read raised, in the words ``is_transient_fetch_error``
    reads: an ExtractorError keeps its own text, a status its code, and a
    connection or a timeout aiohttp raised is a network error."""
    if isinstance(err, _EXTRACTOR_ERROR):
        return str(err)
    if isinstance(err, aiohttp.ClientResponseError):
        return f"HTTP {err.status} fetching {err.request_info.real_url}"
    if isinstance(err, (aiohttp.ClientError, TimeoutError)):
        return f"network error fetching: {type(err).__name__}: {err}"
    return f"{type(err).__name__}: {err}"


_REFUSED_RE: re.Pattern[str] = re.compile(r"HTTP 403 fetching https?://([^/\s]+)")


def _check_refusals() -> None:
    """Fail once per site behind the cards that turned a read away.

    The rows on the Fluvius sheets, the excise law, the CWaPE grids and the
    published hours pass on a 403, as a later read may be let in, so a site
    that refuses for good passed on every run and nothing said it. An
    extractor row of its own is retried over the hour and files only when the
    site refused in every attempt, as the day-ahead sources' rows do; one that
    timed out in an attempt files on another day. Brugel's sheet needs none:
    its reader answers a refusal with no sheet, which fails its own row.
    """
    refused: dict[str, str] = {}
    for check in CHECKS:
        if check.ok and check.kind in ("tax", "network"):
            for host in _REFUSED_RE.findall(check.detail):
                refused.setdefault(host, check.label)
    for host, label in sorted(refused.items()):
        _record(
            f"_source/{host}: lets the check read it",
            False,
            f"HTTP 403, met by {label!r}",
        )


async def _network_sheets(
    session: aiohttp.ClientSession, today: date | None = None
) -> tuple[dict[tuple[str, str], dict[str, float | None]], dict[tuple[str, str], str]]:
    """What each regulator's sheet gives a custom entry this year, by region
    and DSO key, as the overlay fields it bills, excluding VAT, read through
    the integration's own readers; and for each key a sheet left short, what
    went wrong."""
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    sheets: dict[tuple[str, str], dict[str, float | None]] = {}
    problems: dict[tuple[str, str], str] = {}
    for dso, area in sorted(_FLUVIUS_AREA_KEYS.items()):
        try:
            terms = await _READ_AREA_TERMS(session, today.year, area)
        except Exception as err:
            problems[("flanders", dso)] = _sheet_error(err)
            continue
        if terms is None:
            problems[("flanders", dso)] = "not listed or not read"
        else:
            sheets[("flanders", dso)] = terms.overlay_fields()
    try:
        network = await _READ_BRUGEL_NETWORK(session, today.year)
        failure = "not served or not read"
    except Exception as err:
        network, failure = None, _sheet_error(err)
    for dso in sorted(_BRUSSELS_DSO_KEYS):
        if network is None:
            problems[("brussels", dso)] = failure
        else:
            sheets[("brussels", dso)] = network.overlay_fields()
    try:
        documents = await _READ_CWAPE_LISTING(session)
    except Exception as err:
        documents, failure = None, _sheet_error(err)
    for dso in _CWAPE_DSOS:
        key = ("wallonia", dso)
        if documents is None:
            problems[key] = failure
            continue
        try:
            read = await _READ_CWAPE_NETWORK(session, documents, today, dso)
        except Exception as err:
            problems[key] = _sheet_error(err)
            continue
        fields: dict[str, float | None] = {}
        missing: list[str] = []
        for what, terms in zip(("grid", "transport grid"), read, strict=True):
            if terms is None:
                missing.append(f"no {what} read")
            else:
                fields.update(terms.overlay_fields())
        if fields:
            sheets[key] = fields
        if missing:
            problems[key] = ", ".join(missing)
    return sheets, problems


def _check_network_sheets(
    sheets: Mapping[tuple[str, str], Mapping[str, float | None]],
    problems: Mapping[tuple[str, str], str],
    archive: Path | None,
    today: date | None = None,
) -> None:
    """Assert each regulator's sheet still reads, and reads as the cards do.

    A custom entry can take its whole network off its Fluvius area sheet,
    Brugel's sheet or its operator's CWaPE grid, and without the sheet it
    bills what the card archive kept of the month, else an earlier sheet it
    holds, else the figures typed into it, with a log line in Home Assistant
    for the only sign. One row per regulator says a sheet stopped reading; a
    fetch that failed the way a later one recovers from passes, as for the
    Fluvius ceiling.

    A sheet can also read and be misread, one column taken for another,
    which no bound refuses. So each figure, in the overlay field the
    resolver bills it in (``overlay_fields``), is held to what the cards
    print for the DSO in the month :func:`_consensus_month` picks, on the
    ex-VAT basis and within the tolerance of the network consensus, where at
    least ``_NETWORK_SHEET_QUORUM`` suppliers print it and outnumber any
    other figure. Only a month of this year is compared, the year the sheets
    are read for: in the first days of January, while most suppliers are
    still on their December cards, nothing is.
    """
    today = today or datetime.now(ZoneInfo("Europe/Brussels")).date()
    for region, (reader, module) in _NETWORK_SHEETS.items():
        unread: list[str] = []
        passed: list[str] = []
        for (where, dso), problem in sorted(problems.items()):
            if where == region:
                healing = _is_transient_fetch_error(problem)
                (passed if healing else unread).append(f"{dso}: {problem}")
        label = f"_network: {reader} {today.year} network sheet unreadable"
        if unread:
            _record(
                label,
                False,
                f"{reader}'s sheet could not be read ({'; '.join(unread)}), so a "
                "custom entry taking its network from it bills what the card "
                "archive kept of the month, else an earlier sheet it holds, else "
                f"the figures typed into it; see {module}",
                kind="network",
            )
        elif passed:
            _record(label, True, "; ".join(passed), kind="network")
    held = None if archive is None else _network_votes(archive, today)
    if held is None or int(held[0][:4]) != today.year:
        return
    month, votes = held
    for (region, dso), fields in sorted(sheets.items()):
        reader, module = _NETWORK_SHEETS[region]
        for field, value in sorted(fields.items()):
            vote = votes.get((region, dso, field))
            if value is None or vote is None:
                continue
            top = vote.ranked[0]
            voters = len(_voters(top))
            if voters < _NETWORK_SHEET_QUORUM or (
                len(vote.ranked) > 1 and voters == len(_voters(vote.ranked[1]))
            ):
                continue
            agreed = vote.figures[top[0]][0]
            if _same_network_figure(value, agreed):
                continue
            _record(
                f"_network: {reader} {dso} {field} disagrees with the cards for {month}",
                False,
                f"the sheet gives {value:.6f} ex VAT where {voters} suppliers' "
                f"cards print {agreed:.6f}, so a custom entry taking its network "
                f"from the sheet is billed the sheet's figure; see {module}",
                kind="network",
            )


async def _check_card_freshness(
    session: aiohttp.ClientSession, modules: dict[str, types.ModuleType]
) -> None:
    """Assert every listing-resolved supplier serves its NEWEST card.

    Every other check here asks whether the fetch succeeded and the parse
    made sense. Both are true of a superseded card, so a pinned or
    unmatched URL reads as a perfectly healthy run: Bolt served June's
    formula for ten weeks behind a green board, and Ecopower served
    January's tax block once its dynamic card was renamed to YYYYMMDD.

    Covered: the eight supplier-families that pick a card from a set of
    several advertised ones, which is the shape that can silently resolve
    an older card. OCTA+, TotalEnergies, Engie, Luminus and Dots construct
    one URL per contract with no candidate set, so a wrong resolution 404s
    loudly instead; a row here would be noise, not coverage.
    """
    bolt = modules.get("bolt")
    if bolt is not None:
        # \w+ where the extractor demands a day: a stamp that changes shape
        # must fail loudly, not resolve to the old card.
        bolt_pattern = r"pricelists/[0-9]{4}/bolt_res_el_fr_vlg_(\w+)\.pdf"

        async def _bolt_served(html: str) -> list[str | None]:
            contract = bolt._CONTRACTS_BY_ID["bolt_variable"]
            return _stamps_from(
                bolt_pattern, bolt._in_force(html, contract, "flanders")
            )

        await _freshness_row(
            "bolt/freshness: serving the newest advertised variable card",
            session,
            bolt._LISTING_URL,
            bolt_pattern,
            _bolt_served,
            key=_day_key,
            # Bolt's resolver raises when the listing will not load or lists
            # no such card, so the extractor rows already report it.
        )

    ecopower = modules.get("ecopower")
    if ecopower is not None:
        for family, page, resolver, exclude in (
            ("dynamic", ecopower._DBS_PAGE, ecopower._resolve_latest_dbs_pdf, ""),
            (
                "definitive",
                ecopower._PRICE_PAGE,
                ecopower._resolve_latest_pdf,
                "inschatting",
            ),
        ):
            # Spans the whole filename, not just the stamp: ``exclude``
            # tests the matched text and "inschatting" sits AFTER the stamp.
            # Anything may sit between the digits and the family, where the
            # extractor allows a letter or a last day (20261101-1231).
            pattern = (
                r"/(\d{4,8})[^/\"\s_]*"
                rf"_{'dbs' if family == 'dynamic' else 'gbs'}_"
                r"[^\"\s]*?\.pdf"
            )

            async def _eco_served(
                _html: str, _r: object = resolver, _p: str = pattern
            ) -> list[str | None]:
                url, _label = await _r(session)  # type: ignore[operator]
                return _stamps_from(_p, url)

            await _freshness_row(
                f"ecopower/freshness: serving the newest advertised {family} card",
                session,
                page,
                pattern,
                _eco_served,
                key=_ecopower_date_key,
                exclude=exclude,
            )

    mega = modules.get("mega")
    if mega is not None:
        # Drops the data-product-element anchor, the product name and the
        # per-region pin the extractor requires, and widens FR/B2C/\d{6} to
        # \w+. Keeps the literal -EL- so the gas cards sharing the page
        # cannot match. "prepaid" is advertised but is not a billed card.
        pattern = r"/tarif/Mega-\w+-EL-\w+-(?:BX|VL|WL)-(\w+)-[^\"'\s]*\.pdf"

        async def _mega_served(html: str) -> list[str | None]:
            urls = [
                mega._resolve_pdf_url(html, c.product_name, code)
                for c in mega._CONTRACTS
                if not getattr(c, "professional", False)
                for region, code in mega._REGION_TO_CODE.items()
                if region in c.regions
            ]
            return _stamps_from(pattern, *urls)

        await _freshness_row(
            "mega/freshness: serving the newest advertised card",
            session,
            mega._LISTING_URL,
            pattern,
            _mega_served,
            key=_mega_month_key,
            exclude="prepaid",
        )
        await _check_mega_professional(session, mega)
        await _check_mega_sme_edition(session, mega)
        await _check_mega_feed_in_card(session, mega)

    eneco = modules.get("eneco")
    if eneco is not None:
        # POWER_ keeps the gas cards out; the stamp group spans the form
        # number and the issue, which _eneco_issue_key splits.
        pattern = r"BC_([\w.-]+?)_NL_ENECO_POWER_"

        async def _eneco_served(html: str) -> list[str | None]:
            urls = [
                eneco._resolve_url(html, cid, region)
                for cid in eneco._CONTRACT_SLUGS
                for region in sorted(eneco._ENECO_REGIONS)
            ]
            return _stamps_from(pattern, *urls)

        await _freshness_row(
            "eneco/freshness: serving the newest advertised card",
            session,
            eneco._LISTING_URL,
            pattern,
            _eneco_served,
            key=_eneco_issue_key,
        )

    ebem = modules.get("ebem")
    if ebem is not None:
        # Tolerates a trailing _v2 suffix, any words for the kind and either
        # separator, not all of which the extractor's patterns allow; the
        # extractor reads a _web suffix too since December 2026. The names from
        # January 2027 carry an edition and a customer before the month
        # ("groen-variabel-27_01-hh-2027-01"), and a business's card ("kz") is
        # none of the ones read.
        pattern = (
            r"tariefkaart[-_](?:[a-z@]{1,20}[-_]){0,4}"
            r"(?:\d{2}[-_]\d{2}[-_](?!kz[-_])[a-z]+[-_])?"
            r"([a-z]{3,10}[-_]\d{4}|\d{2}[-_]\d{4}|\d{4}[-_]\d{2})"
            r"[^\"'/]*\.pdf"
        )

        async def _ebem_served(_html: str) -> list[str | None]:
            # The label is YYYY-MM already, which the key accepts.
            return [
                (await ebem._find_latest(session, contract)).label
                for contract in ebem._CONTRACTS
            ]

        await _freshness_row(
            "ebem/freshness: serving the newest advertised card",
            session,
            ebem._LISTING_URL,
            pattern,
            _ebem_served,
            key=_month_year_key,
            # The kind token is matched loosely so a renamed electricity
            # card still registers, and that same looseness swallows "gas".
            # EBEM publishes 42 gas cards on this page and has twice rolled
            # them days ahead of the electricity ones, which would fail this
            # row for a card the integration does not even parse. Every
            # other multi-fuel supplier here pins its fuel in the pattern
            # (mega -EL-, eneco POWER_, frank dynamis); EBEM cannot, because
            # the token it would pin is the one being kept loose.
            exclude="gas",
        )

    cociter = modules.get("cociter")
    if cociter is not None:
        for family, contract_id, head in (
            ("variable", "cociter_variable", "RCVar_YMR"),
            ("trihoraire", "cociter_variable_impact", "RCVaI_SM3"),
            ("dynamic", "cociter_dynamic", "RCDyn_SM3"),
        ):
            # \d{2,8} with optional dashed groups, so a dashed or widened
            # date is visible; the extractor pins an exact 4-digit YYMM.
            pattern = (
                rf"{head}[^\"\s]*?[-_]"
                r"(\d{2,8}(?:[-_]\d{1,2}){0,2}[^\"/\s]*)\.pdf"
            )

            async def _coc_served(
                _html: str, _cid: str = contract_id, _p: str = pattern
            ) -> list[str | None]:
                url, _label = await cociter._find_latest(
                    session, cociter._CONTRACT_PATTERNS[_cid]
                )
                return _stamps_from(_p, url)

            await _freshness_row(
                f"cociter/freshness: serving the newest advertised {family} card",
                session,
                cociter._INDEX_URL,
                pattern,
                _coc_served,
                key=_yymm_key,
            )

    frank = modules.get("frank")
    if frank is not None:
        # Frank has no listing page: its cards live in a Sanity CMS and the
        # resolved URL is a content hash carrying no month at all, so the
        # served stamp is the parsed LABEL. The advertised side is a
        # deliberately loose GROQ with no filename predicate, scanned for a
        # Dutch month word. Keeping it loose is what caught the September
        # 2026 rename: the extractor filtered on an "Elektriciteit" token
        # Frank dropped, and a check sharing that predicate would have gone
        # green while every tier served August's card. The variable tiers
        # are scanned the same way on their own word, gas's "Gas Variabel"
        # files left out.
        stamp = (
            r".*?((?:januari|februari|maart|april|mei|juni|juli|"
            r"augustus|september|oktober|november|december)\s+20\d{2}"
            r"|20\d{2}[-_ ]?(?:0[1-9]|1[0-2]))"
        )
        products = (
            (frank._TIERS, r"(?m)^(?=.*dynamis)" + stamp),
            (frank._VARIABLE_TIERS, r"(?m)^(?=.*variabel)(?!.*gas)" + stamp),
        )
        try:
            rows = await frank._sanity_query(
                session,
                '*[_type=="sanity.fileAsset"]{originalFilename,_createdAt}'
                " | order(_createdAt desc)[0..59]",
            )
        except _EXTRACTOR_ERROR as err:
            # Every tier's row below reads this answer, so it covers them all.
            _record_unjudged(
                "frank/freshness: serving the newest advertised cards",
                f"CMS unreadable: {type(err).__name__}: {err}",
                scope="frank/freshness",
            )
        else:
            blob = "\n".join(str(r.get("originalFilename", "")) for r in rows)
            # One row PER TIER, not one collapsed row. The break that
            # actually happened hit the four suffixed tiers while the base
            # tier stayed fine, so a family-wide comparison would have gone
            # green on it: the base tier's correct stamp is the newest and
            # hides the other four. Each tier resolves on its own too: one
            # whose card was not found used to pass the whole block as an
            # unreadable CMS and leave every later tier without a row.
            today = datetime.now(ZoneInfo("Europe/Brussels")).date()
            running = today.year * 100 + today.month
            for tiers, pattern in products:
                for tier_id, _tier_label, _suffix in tiers:
                    label = f"frank/freshness: newest advertised {tier_id} card"
                    gone = _WITHDRAWN_CONTRACTS.get(tier_id)
                    if gone is not None and today >= gone:
                        # A tier Frank no longer sells has no next card to wait
                        # for; its fetch and card rows are marked withdrawn.
                        continue
                    try:
                        _url, card_label = await frank._resolve_pdf_url(
                            session, tier_id
                        )
                    except _EXTRACTOR_ERROR as err:
                        what = f"{type(err).__name__}: {err}"
                        if _is_transient_fetch_error(str(err)):
                            _record_unjudged(label, f"CMS unreadable: {what}")
                        else:
                            _record(label, False, f"no card resolved: {what}")
                        continue
                    served = _frank_month_key(card_label)
                    if served == _UNREADABLE_STAMP:
                        _expect(
                            label, False, f"cannot read a month out of {card_label!r}"
                        )
                        continue
                    if served >= running:
                        # On the running month's card the tier is current, whatever
                        # its siblings already show of the next month: Frank
                        # uploads each tier's next card on its own day, VT's after
                        # the five others' on 30 October 2026. A resolver that
                        # cannot see a renamed card is still caught, the day the
                        # month turns.
                        _record(
                            label,
                            True,
                            f"serving the running month's card ({card_label})",
                        )
                        continue
                    _expect_newest_card(
                        label,
                        blob,
                        pattern,
                        card_label,
                        key=_frank_month_key,
                        exclude="combi",
                    )

    energyvision = modules.get("energyvision")
    if energyvision is not None:
        for contract in energyvision._CONTRACTS:
            for region, card in sorted(contract.cards.items()):
                if card.index_url is None:
                    # Found by its name, as the listing's own script finds
                    # it: no page links a card to measure the fetch against.
                    continue
                # The trailing literal hyphen after the code keeps the GS1JVG
                # gas card out of the GS1JV row. The directory is not anchored:
                # the Brussels cards live under the month Brusol uploaded them
                # rather than in one folder.
                pattern = (
                    rf"/files/[^\"]*?EV-([^\"]*?)-{re.escape(contract.code)}"
                    rf"-{re.escape(card.token)}[^\"]*\.pdf"
                )

                async def _ev_served(
                    _html: str,
                    _c: object = contract,
                    _card: object = card,
                    _page: str = card.index_url,
                    _p: str = pattern,
                ) -> list[str | None]:
                    url = await energyvision._resolve_card_url(
                        session, _c, _card, _page
                    )
                    return _stamps_from(_p, url)

                await _freshness_row(
                    f"energyvision/freshness: newest advertised "
                    f"{contract.code} card ({region})",
                    session,
                    card.index_url,
                    pattern,
                    _ev_served,
                    key=_mmyy_key,
                )


def _validate_injection(prefix: str, snap: object, shape: str = "present") -> None:
    """Gate that injection parsed AND kept the right shape (issues #31, F53).

    The coordinator drops the feed-in credit entirely when ``injection``
    is None, so a relabelled injection row silently zeroes a solar user's
    credit and used to pass CI green for all but two suppliers. ``shape``
    additionally pins the expected shape so a 0.6.7-class regression
    (monthly-indexed card flipping to a spot factor/base, applied to the
    hourly spot) fails loud instead of shipping green:

      * ``"none"``    - the card prints no feed-in price (OCTA+ since January
        2027) or the region/contract pays none (DATS 24 in
        Wallonia, Frank Variabel Analoog Injectie); injection must be absent.
      * ``"monthly"`` - a realized monthly indicative; ``current`` set and
        ``factor``/``base`` must be None.
      * ``"spot"``    - a per-hour spot formula; ``factor``/``base`` set.
      * ``"spp"``     - a formula indexed on the SOLAR-weighted monthly mean,
        with the card's printed indicative kept as the fallback: ``current``,
        ``factor``/``base`` AND ``spp_indexed`` all set. The flag is what stops
        the coordinator resolving the formula against the energy leg's mean,
        which is a different index and roughly doubles the credit in a sunny
        month, so losing it is a silent mis-credit rather than a failure.
      * ``"month"``   - the same, on the PLAIN arithmetic monthly mean
        (``month_indexed``). Eneco's Belpex-injectie is the case. The flag
        carries the same weight: without it the coefficients read as a
        per-hour formula and the credit follows the current slot's spot.
      * ``"forward"`` - the same, on a forward price the card names for its
        own month (``forward_indexed``): Engie Easy Variable's ENDEX101. The
        printed figure is the month's credit, and the pair re-prices only a
        signing cohort, so the flag is what keeps a spot price off it.
      * ``"bihourly"`` - a static current / peak / offpeak credit with no
        transition slot or index formula, flagged ``bi_hourly`` so the
        engine reads the pair as the meter's registers. Trevion Vast is
        the case.
      * ``"triplet"`` - a per-slot peak / transition / offpeak credit whose
        three slots are each a month formula: the printed triplet, the three
        coefficient pairs AND ``month_indexed``. Engie Empower Flextime is the
        case. Losing the pairs puts the credit back on last month's index for
        the whole month, which is what the printed triplet is.
      * ``"present"`` - present, shape unconstrained (default).

    Monthly indicatives can settle slightly negative (a producer pays to
    inject at very low spot), so the magnitude lower bound allows a small
    negative floor; the upper bound catches a column-index misread.
    """
    injection = getattr(snap, "injection", None)
    if shape == "none":
        _expect(
            f"{prefix}: injection absent (no feed-in price on this card)",
            injection is None,
            detail=f"injection={injection}",
        )
        return
    _expect(
        f"{prefix}: injection rates present",
        injection is not None,
        detail="injection is None",
    )
    if injection is None:
        return
    current = getattr(injection, "current", None)
    factor = getattr(injection, "factor", None)
    base = getattr(injection, "base", None)
    if shape == "monthly":
        _expect(
            f"{prefix}: monthly-indexed injection (current set, no spot factor/base)",
            current is not None and factor is None and base is None,
            detail=f"current={current}, factor={factor}, base={base}",
        )
    elif shape == "spot":
        _expect(
            f"{prefix}: spot-indexed injection (factor + base present)",
            factor is not None and base is not None,
            detail=f"factor={factor}, base={base}",
        )
    elif shape == "bihourly":
        peak = getattr(injection, "peak", None)
        transition = getattr(injection, "transition", None)
        offpeak = getattr(injection, "offpeak", None)
        _expect(
            f"{prefix}: static bi-hourly injection rates present",
            current is not None
            and peak is not None
            and offpeak is not None
            and transition is None
            and factor is None
            and base is None
            and bool(getattr(injection, "bi_hourly", False)),
            detail=f"current={current}, peak={peak}, transition={transition}, "
            f"offpeak={offpeak}, factor={factor}, base={base}, "
            f"bi_hourly={getattr(injection, 'bi_hourly', None)}",
        )
    elif shape in ("spp", "month", "forward"):
        # All three are month coefficients plus the card's printed
        # indicative; they differ only in WHICH index they name, and the flag
        # that says so is the part that must not go missing.
        flag, index = {
            "spp": ("spp_indexed", "SPP"),
            "month": ("month_indexed", "month"),
            "forward": ("forward_indexed", "forward"),
        }[shape]
        _expect(
            f"{prefix}: {index}-indexed injection (formula + indicative + flag)",
            current is not None
            and factor is not None
            and base is not None
            and bool(getattr(injection, flag, False)),
            detail=f"current={current}, factor={factor}, base={base}, "
            f"{flag}={getattr(injection, flag, None)}",
        )
        # Presence alone would ship a coefficient drift green. The old
        # "monthly" pin at least guaranteed structurally that no coefficient
        # could reach the bake; now that one does, bound it. The bounds catch
        # a UNIT slip, not an economic one: a missing conversion puts the
        # factor ten times low, under the floor. Paying back the whole index
        # is a tariff a supplier is free to publish, as Engie's September 2026
        # Flextime card does on its peak slot, so a 1.0 ceiling only cries
        # wolf. The offset stays a small deduction in EUR/kWh.
        _expect_rate(
            prefix, f"{index} injection factor", factor, _INJECTION_FACTOR_BOUNDS
        )
        if base is not None:
            _expect(
                f"{prefix}: {index} injection base in [-0.05, 0.05] EUR/kWh",
                -0.05 <= base <= 0.05,
                detail=f"base={base}",
            )
    if current is not None:
        lo, hi = _INJECTION_RATE_BOUNDS
        _expect(
            f"{prefix}: injection credit in [{lo:.2f}, {hi:.2f}] EUR/kWh",
            lo <= current <= hi,
            detail=f"current={current}",
        )
    if shape not in ("spp", "month", "forward"):
        # A per-slot formula, whatever the card prints beside it: the shapes
        # above bound theirs; every Bolt and Cociter card and every dynamic
        # card carries one, and it billed without a bound.
        _expect_rate(prefix, "injection factor", factor, _INJECTION_FACTOR_BOUNDS)
        _expect_rate(prefix, "injection base", base, _INJECTION_BASE_BOUNDS)
    # And the figures per CWaPE band a Walloon Bolt variable card prints,
    # which a band index left in EUR/MWh puts a thousand times out.
    for slot in (
        "peak",
        "transition",
        "offpeak",
        "impact_pic",
        "impact_medium",
        "impact_eco",
    ):
        _expect_rate(
            prefix,
            f"injection {slot} EUR/kWh",
            getattr(injection, slot, None),
            _INJECTION_RATE_BOUNDS,
        )
    # Asserted whatever the card prints alongside. Several dynamic cards
    # publish BOTH a formula and an indicative, and this used to hang off the
    # else of the check above, so the shape was only tested while current
    # happened to be absent: a card redesign that dropped the formula and kept
    # the indicative passed green while the credit silently went flat.
    if shape == "present":
        _expect(
            f"{prefix}: dynamic injection factor + base present",
            factor is not None and base is not None,
            detail=f"factor={factor}, base={base}",
        )
    elif shape == "triplet":
        peak = getattr(injection, "peak", None)
        transition = getattr(injection, "transition", None)
        offpeak = getattr(injection, "offpeak", None)
        _expect(
            f"{prefix}: per-slot injection triplet present",
            peak is not None and transition is not None and offpeak is not None,
            detail=f"peak={peak}, transition={transition}, offpeak={offpeak}",
        )
        # The triplet is last month's figure; the three pairs plus the flag
        # are what bill the delivery month. Bounded like the "month" shape:
        # each pair is an order-of-magnitude check plus a small offset.
        pairs = {
            slot: (
                getattr(injection, f"factor_{slot}", None),
                getattr(injection, f"base_{slot}", None),
            )
            for slot in ("peak", "transition", "offpeak")
        }
        _expect(
            f"{prefix}: month-indexed injection triplet (three pairs + flag)",
            all(f is not None and b is not None for f, b in pairs.values())
            and bool(getattr(injection, "month_indexed", False)),
            detail=f"{pairs}, month_indexed="
            f"{getattr(injection, 'month_indexed', None)}",
        )
        for slot, (slot_factor, slot_base) in pairs.items():
            if slot != "offpeak":
                _expect_rate(
                    prefix,
                    f"{slot} injection factor",
                    slot_factor,
                    _INJECTION_FACTOR_BOUNDS,
                )
            elif slot_factor is not None:
                # Flextime's off-peak slot pays next to nothing on the index
                # (0,001 on the September 2026 card), so no floor holds there.
                _expect(
                    f"{prefix}: {slot} injection factor in (0, 2]",
                    0.0 < slot_factor <= 2.0,
                    detail=f"factor={slot_factor}",
                )
            if slot_base is not None:
                _expect(
                    f"{prefix}: {slot} injection base in [-0.05, 0.05] EUR/kWh",
                    -0.05 <= slot_base <= 0.05,
                    detail=f"base={slot_base}",
                )


# Explicit injection-shape overrides per contract id (see _validate_injection).
# Anything not listed is derived from contract metadata by
# _expected_injection_shape, so a new card is covered without editing this map.
_INJECTION_SHAPE: dict[str, str] = {
    # For solar homes whose meter runs backwards: the card prints no feed-in.
    "frank_variable_analoog_injectie": "none",
    # Eneco Power Fix and Flex index their credit on Belpex-injectie,
    # Belpex-AVG-M since January 2027, the
    # plain arithmetic monthly mean, and print the LAST KNOWN value of it as
    # an estimate. Both the coefficients and the flag have to survive: the
    # printed figure alone is the previous month's rate.
    "power_fix": "month",
    "power_fix_one": "month",
    "power_flex": "month",
    "power_flex_one": "month",
    # Aspiravi Eco Plus Flex indexes its credit on the same plain monthly
    # Belpex mean as its energy, and prints last month's figure.
    "aspiravi_eco_plus_flex": "month",
    # EBEM indexes on SPP0, the solar-weighted mean, same reasoning.
    "ebem_variable": "spp",
    "ebem_basic_plus": "spp",
    # Trevion Vast publishes a day/night feed-in pair beside its fixed
    # commodity rates. Flex, LifePowr and FlexiO Max settle feed-in on
    # Belpex_SPP_BE.
    "groene_energie_vast": "bihourly",
    "groene_stroom_flex": "spp",
    "lifepowr": "spp",
    "flexio_max": "spp",
    # Ecofix Flexy states "Injectie: (BELPEX-SPP-M * 0,0884) - 0,5000" and
    # settles on the billed period's index. Its printed Maandprijs runs two
    # months behind: the Mei 2026 card's 4,32 inverts to an index of 54,52,
    # which is March's.
    # Flexy Online prints the same injection formula and the same indicative
    # as Flexy, so it is pinned beside it: left to the default its flag would
    # go unchecked, since spot_indexed_injection alone derives the weaker
    # "spot" shape. So do Be Flexy and Be Flexy+.
    "ecofix_flexy": "spp",
    "ecofix_flexy_online": "spp",
    "ecofix_be_flexy": "spp",
    "ecofix_be_flexy_plus": "spp",
    # Every Bolt card prints the quarter-hourly Belpex formula beside its
    # illustrative figure and says the billing multiplies each quarter by that
    # quarter's own index, whichever settlement the consumption side is on.
    # Losing the formula puts the credit back on a quarterly-lagged constant
    # that can never go negative, and 15% of Apr-Aug 2026 quarters are.
    "bolt_fix": "spot",
    "bolt_plenty_fix": "spot",
    "bolt_variable": "spot",
    "bolt_plenty": "spot",
    "bolt_online": "spot",
    "bolt_plenty_online": "spot",
    "bolt_pro_fix": "spot",
    "bolt_pro_plenty_fix": "spot",
    "bolt_pro_variable": "spot",
    "bolt_pro_plenty": "spot",
    "bolt_pro_online": "spot",
    "bolt_pro_plenty_online": "spot",
    # Cociter Variable's injection is itself spot-indexed (factor x BELPEX
    # + base, current None at parse time). Pinning it to "spot" asserts
    # factor+base unconditionally; the "present" default only checks them
    # while current happens to be None, so a regression that set current
    # would slip the shape check.
    "cociter_variable": "spot",
    # Empower Flextime is the only card whose feed-in tariff varies by TOU
    # slot, so it carries the peak/transition/offpeak triplet the pricing
    # engine selects on. It prints an indicative too, which is what hid the
    # loss of the triplet from the shape check.
    "engie_empower_flextime": "triplet",
    "engie_pro_empower_flextime": "triplet",
    # energie.be Variabel indexes its injection on Belpex_SPP while its energy
    # indexes on Belpex_RLP, so it carries the formula, the card's printed
    # indicative as a fallback, AND the flag that keeps the two indices apart.
    # Dropping any of the three is a silent mis-credit: without the flag the
    # formula resolves against the energy leg's mean and roughly doubles the
    # credit in a sunny month, and without the indicative there is nothing to
    # credit while the Synergrid profile is unavailable.
    # Engie's EPEXDAM cards index the credit on the arithmetic mean of the
    # DELIVERY month's daily EPEX day-ahead quotations and say the month's
    # value is only known at month-end, so the printed Injection(3) figure is
    # the formula on the PREVIOUS month. Flextime carries the same sentence
    # with three coefficient pairs, one per slot, which the "triplet" shape
    # pins together with the flag.
    "engie_empower_variable": "month",
    "engie_flow": "month",
    "engie_direct_online": "month",
    "engie_basic_online": "month",
    "engie_empty_house": "month",
    "engie_pro_direct_online": "month",
    "engie_pro_empower_variable": "month",
    "engie_pro_flow": "month",
    "engie_pro_empty_house": "month",
    # Easy Variable's credit is "-0,8490 + (0,0548 x ENDEX101)" on the value
    # its card names for its own month, so the printed figure is the month's
    # and the pair is a signing cohort's.
    "engie_easy_variable": "forward",
    "engie_pro_easy_variable": "forward",
    # Every non-dynamic TotalEnergies feed-in offer prints "f * BELPEXM - b"
    # beside a figure the card says is computed from "la derniere valeur
    # connue du Belpex_M": on the product card until September 2026, on the
    # feed-in card read beside it since October. myDynamic's is per hour on
    # BELPEXH and is derived.
    "totalenergies_electricite_fixe": "month",
    "totalenergies_electricite_variable": "month",
    "totalenergies_impact": "month",
    "totalenergies_mycomfort": "month",
    "totalenergies_mycomfort_fixed": "month",
    "totalenergies_mycomfort_smart": "month",
    "totalenergies_mycomfort_smart_fixed": "month",
    "totalenergies_mydrive": "month",
    "totalenergies_myessential": "month",
    "totalenergies_myessential_fixed": "month",
    "totalenergies_pro_procomfort": "month",
    "totalenergies_pro_procomfort_fixed": "month",
    "totalenergies_pro_prodrive": "month",
    "totalenergies_pro_proessential": "month",
    "totalenergies_pro_proessential_fixed": "month",
    # Every Mega variable ("Flex") and Impact card states "le prix de
    # rachat ... est indexe mensuellement ... pondere par le SPP (publie par
    # Synergrid), sur le mois de fourniture ... : Epex SPP * 0,85 - 2,2
    # c€/kWh", while the commodity leg indexes on the RLP mean. The printed
    # figure is the PREVIOUS month's regularisation. The fixed cards lock
    # the credit for a year and stay derived as "monthly".
    "mega_smart_flex": "spp",
    "mega_online_flex": "spp",
    "mega_cosy_flex": "spp",
    "mega_offpeak_flex": "spp",
    "mega_offpeak_impact_var": "spp",
    "mega_pro_smart_flex": "spp",
    "mega_pro_cosy_flex": "spp",
    "mega_pro_sme_flex": "spp",
    # Luminus non-dynamic cards say "Votre tarif sera indexe tous les mois. La
    # valeur Belpex du mois en cours n'est connue qu'a la fin du mois. Les prix
    # affiches sont calcules sur la base de la derniere valeur Belpex connue
    # (mois precedent)."
    "luminus_comfy": "month",
    "luminus_comfy_plus": "month",
    "luminus_maxxfix": "month",
    "luminus_maxxflex": "month",
    "luminus_basicfix": "month",
    "luminus_basicflex": "month",
    "luminus_smartflex": "month",
    # The same formula indexed QUARTERLY, "tous les trimestres": month indexed
    # all the same, the one period flag a feed-in leg has, and its months
    # settle on the index the next quarter's card names.
    "luminus_comfyflex": "month",
    "luminus_comfyflex_plus": "month",
    # Ecopower's July 2026 card split the feed-in credit 50/50: "VAST 50% x
    # 0,02 euro / VARIABEL +50% ... volgt de formule 0,9 x <index> [EPEX SPP]
    # - 0,01", footnote 2 naming the index as the delivery month's realized
    # SPP-weighted mean. Definitive cards publish in ARREARS, so the printed
    # figure is always a settled past month.
    "ecopower_burgerstroom": "spp",
    "energiebe_variable": "spp",
    # The fixed card prints the same Belpex_SPP formula and settles on it too:
    # a fixed ENERGY leg does not make the feed-in credit fixed. Same shape as
    # the variable card, so a drift that drops the formula from one card is
    # caught on both.
    "energiebe_fixed": "spp",
    # Both EnergyVision fixed cards state "0,6 x Belpex-SPP-M - 15 EUR/MWh"
    # and say in the same breath that the delivery month's value is only known
    # at month-end, so the printed figure is a placeholder and the formula is
    # the contract.
    "energyvision_fixed_3y": "spp",
    "energyvision_fixed_5y": "spp",
    "energyvision_fixed_1y": "spp",
    # The tiered cards that index their credit monthly, same Belpex-SPP-M
    # formula as the fixed pair above. Pinned rather than derived: their kind
    # is spot_monthly, which the default reads as presence-only.
    "energyvision_tiered_1800": "spp",
    "energyvision_laadpunt": "spp",
    "energyvision_goedkope_groene_stroom": "spp",
    # The withdrawn Goedkope stroom, on its last card, prints the same pair.
    "energyvision_goedkope_stroom": "spp",
    # GSVI3 fixes its feed-in price for the term instead of indexing it, so
    # its card prints a figure and no formula. "monthly" is the shape that
    # asserts exactly that pair (current set, no factor/base); the label reads
    # as monthly-indexed, which this one is not, but the invariant is the one
    # worth holding: a formula appearing here would mean the parser had picked
    # up a sibling card's wording.
    "energyvision_fixed_injection_3y": "monthly",
    # Energy Knights Essentia settles the credit on Belpex-SPP-M while its
    # energy leg indexes on the load-weighted Belpex-RLP-M, up to December 2026
    # (_INJECTION_SHAPE_FROM_YEAR). Pinned because an
    # unlisted spot_monthly derives "present", which asserts only that a leg
    # exists: the spp_indexed flag and both coefficients would go unchecked,
    # and losing the flag resolves the credit against the wrong monthly mean.
    "energyknights_essentia": "spp",
    "energyknights_essentia_green": "spp",
    # Elegant's Budget products index the credit on EPEXDAMREK, the delivery
    # month's plain mean, and the three sold up to December 2026 on
    # EPEXDAMSPP, the SPP-weighted one. Each prints last month's figure, and
    # Budget Fix and Zeker & Vast fix their energy alone.
    "elegant_budget_flex": "month",
    "elegant_budget_fix": "month",
    "elegant_flex": "spp",
    "elegant_comfortflex": "spp",
    "elegant_zeker_vast": "spp",
    # Every non-dynamic OCTA+ card prints "Le prix de votre injection est
    # indexe mensuellement sur base du parametre d'indexation de la Epex SPP"
    # and puts its c/kWh figure under a "Prix estimes" heading. The formula is
    # the contract; the figure is the fallback.
    "octaplus_fixed": "spp",
    "octaplus_fixed_impact": "spp",
    "octaplus_ecofixed": "spp",
    "octaplus_smartvariable": "spp",
    "octaplus_flux": "spp",
    "octaplus_ecoflux": "spp",
    "octaplus_boostfix": "spp",
    "octaplus_boostfix_impact": "spp",
    "octaplus_ecoboostfix": "spp",
    "octaplus_ecoboostfix_impact": "spp",
    "octaplus_boostflex": "spp",
    "octaplus_ecoboostflex": "spp",
    "octaplus_basiconline": "spp",
}

# Contracts whose feed-in changes shape with the year of the card: each year
# a shape starts from, the newest at or before the card's year applying.
# Wase Wind fixes the feed-in of Vast-dynamisch and Vast-variabel at 2,0
# c€/kWh on every 2026 card, and its 2027 cards price it on a formula, the
# quarter-hourly Belpex for the first and the month's for the second. Energy
# Knights Essentia went from the solar-weighted mean to the plain one. OCTA+'s
# cards print no feed-in price since January 2027.
_INJECTION_SHAPE_FROM_YEAR: dict[str, tuple[tuple[int, str], ...]] = {
    "energyknights_essentia": ((2027, "month"),),
    "energyknights_essentia_green": ((2027, "month"),),
    "wasewind_vast_dynamisch": ((2026, "monthly"), (2027, "spot")),
    "wasewind_vast_variabel": ((2026, "monthly"), (2027, "month")),
    "octaplus_smartvariable": ((2027, "none"),),
    "octaplus_dynamic": ((2027, "none"),),
    "octaplus_boostfix": ((2027, "none"),),
    "octaplus_boostfix_impact": ((2027, "none"),),
    "octaplus_boostflex": ((2027, "none"),),
    "octaplus_basiconline": ((2027, "none"),),
    "octaplus_boostfixplus": ((2027, "none"),),
    "octaplus_boostfixplus_impact": ((2027, "none"),),
    "octaplus_boostflexplus": ((2027, "none"),),
    "octaplus_dynamicplus": ((2027, "none"),),
}

# contract id -> Contract, populated in _run once the providers are loaded so
# _expected_injection_shape can derive a shape for every card.
_CONTRACTS_BY_ID: dict[str, object] = {}


def _expected_injection_shape(contract_id: str, year: int | None = None) -> str:
    """Expected injection shape for a contract, on a card of ``year``.

    A shape of the card's year (_INJECTION_SHAPE_FROM_YEAR) comes first, then
    explicit _INJECTION_SHAPE entries; otherwise derive from the
    contract's own metadata so a fixed/variable (monthly-indexed) card can't
    silently gain a spot factor/base: the 0.6.7-class latent mispricing,
    without failing here. ``spot_indexed_injection`` marks the one variable
    card whose injection is a spot formula (Cociter Variable); dynamic and TOU
    cards carry factor/base or per-slot rates, so they stay presence-only."""
    if contract_id.startswith("mega_") and year is not None and year >= 2027:
        # Every Mega card of January 2027 leaves its feed-in to a card of its
        # own, which none of them links (_check_mega_feed_in_card).
        return "none"
    by_year = _INJECTION_SHAPE_FROM_YEAR.get(contract_id)
    if by_year is not None and year is not None:
        started = [shape for first, shape in by_year if first <= year]
        if started:
            return started[-1]
    if contract_id in _INJECTION_SHAPE:
        return _INJECTION_SHAPE[contract_id]
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None:
        return "present"
    if getattr(contract, "spot_indexed_injection", False):
        return "spot"
    kind = getattr(contract, "kind", "")
    if kind in ("fixed", "variable", "tou", "tou_impact"):
        # A time-of-use ENERGY leg does not make the feed-in credit per-slot.
        # Every TOU and Impact card indexes its injection monthly, except the
        # two Empower Flextime cards, which are pinned to "triplet" above.
        return "monthly"
    return "present"


def _expect_region_basics(prefix: str, region_key: str, snap: object) -> None:
    """The three assertions every per-(contract, region) check makes.

    Expected DSOs present, that region's renewables levy above zero (zero on
    a card whose energy row carries it), and the federal excise above zero.
    Seven checks carried these three byte-identical _expect calls plus their
    own copy of the region maps, so a new region-level invariant had to be
    added seven times and the copies had already fallen into two arity groups.

    Deliberately only these three. The publication-label assertion differs
    between checks (some pass a detail=), and the per-supplier extras,
    professional VAT basis, excise bands, energy contribution, the ORES band
    ordering: stay at their call sites where their reasons live.
    """
    taxes = getattr(snap, "taxes", None)
    dsos = getattr(snap, "dsos", None) or {}
    expected = _EXPECTED_DSOS[region_key]
    _expect(
        f"{prefix}: expected DSOs present",
        expected <= set(dsos),
        detail=f"missing: {sorted(expected - set(dsos))}",
    )
    renewables = getattr(taxes, _RENEWABLES_FIELD[region_key])
    if getattr(taxes, "renewables_in_energy", False):
        # The energy row bills the cost, so a figure here would bill it twice.
        _expect(
            f"{prefix}: regional renewables carried in the energy row",
            renewables == 0,
            detail=str(taxes),
        )
    else:
        _expect(
            f"{prefix}: regional renewables > 0",
            renewables > 0,
            detail=str(taxes),
        )
    if getattr(taxes, "federal_levies_unread", False):
        # The resolver bills the law's for what the card leaves out: both
        # levies, or the contribution alone beside an excise it prints.
        _expect(
            f"{prefix}: federal levies left to the law",
            getattr(taxes, "energy_contribution", None) == 0.0,
            detail=str(taxes),
        )
    else:
        _expect(
            f"{prefix}: federal excise > 0",
            getattr(taxes, "federal_excise", 0) > 0,
            detail=str(taxes),
        )
    # Ceilings sized on the unit slip they catch, not on tariff economics:
    # the Walloon certificate levy tops out at 0,0339 in the archive and the
    # residential excise sits at 0,05 EUR/kWh, so a value read in c/kWh lands
    # a factor ten above either. A floor alone let that through green.
    for label, field in (
        ("regional renewables", _RENEWABLES_FIELD[region_key]),
        ("federal excise", "federal_excise"),
    ):
        _expect(
            f"{prefix}: {label} at most {_MAX_LEVY} EUR/kWh",
            getattr(taxes, field, 0) <= _MAX_LEVY,
            detail=str(taxes),
        )


# Suppliers whose card legitimately is NOT for the current month, with the
# reason. Everything else is expected to serve a card labelled for the month
# it is being billed in; measured across all 251 contract-regions, 202 of 206
# non-exempt ones did, and the four that did not were the Bolt bug this gate
# was built for.
# How many months behind the current one a contract's card may legitimately
# be. Zero for almost everything: a supplier bills the month it is in. An
# entry here is an ALLOWANCE WITH A CEILING, not a skip: a card further
# behind than its entry still fails, so a supplier that stops publishing
# altogether is caught even where some lag is expected.
#
# A supplier winding down is NOT handled here; its date lives on its own
# EXTRACTOR (deprecated_until) and is read below, so that allowance expires
# with the withdrawal.
_PERIOD_MAX_LAG_MONTHS: dict[str, int] = {
    # Ecopower's DEFINITIVE card publishes in arrears, landing at the end of
    # the month it covers, so through August the newest definitive card is
    # July's: exactly one month, every month. Measured on the live page,
    # which carries 202604..202607 contiguously with no gap. Two months
    # behind is therefore not arrears, it is Ecopower having stopped, and
    # still fails. Keyed on the CONTRACT: the dynamic sibling publishes
    # normally and exempting the supplier would re-hide the 0.12.5 bug.
    "ecopower_burgerstroom": 1,
}

# Contracts whose card is republished only when a rate actually changes, so a
# calendar lag says nothing about it. Ecopower's dynamic card was the billing
# card for nine, three and seven consecutive months across 2025 and 2026: the
# page carries four of them in twenty months, and the extractor says so too
# ("Dynamic cards don't rotate monthly"). A ceiling cannot express that, and a
# ceiling big enough to try would be the skip the test below forbids.
#
# Freshness is not dropped for these, it is asserted better: the supplier check
# re-reads the listing with a deliberately looser pattern than the extractor
# uses and fails when the page carries a card newer than the one resolved. That
# is the 0.12.5 shape, where the filename gained a day component, the
# extractor's six-digit pattern stopped matching it, and the resolver fell back
# to a January card that downloaded and parsed clean.
_PERIOD_NO_ROTATION: frozenset[str] = frozenset({"ecopower_dynamische_burgerstroom"})

# The arrears allowance above rests on a publishing convention, not on a
# date the supplier declares, so nothing can expire it automatically the way
# deprecated_until does. It is pinned to a review date instead, enforced by
# a test rather than at runtime: a runtime expiry would start failing on
# perfectly normal arrears, which is a false alarm by construction. Same
# convention as the Bolt re-verify note in providers/bolt.py.
_PERIOD_LAG_REVIEW_BY = date(2027, 2, 1)

# Days into a month before a card still labelled for the previous month is
# treated as stale rather than as a supplier publishing a little late. Same
# reasoning as Mega's _PRO_PUBLICATION_GRACE_DAYS.
_PERIOD_GRACE_DAYS = 5

_FR_MONTH_NAMES: dict[str, int] = {
    "janvier": 1,
    "février": 2,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "août": 8,
    "aout": 8,
    "aôut": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12,
    "decembre": 12,
}
_NL_MONTH_NAMES: dict[str, int] = {
    "januari": 1,
    "februari": 2,
    "maart": 3,
    "april": 4,
    "mei": 5,
    "juni": 6,
    "juli": 7,
    "augustus": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "december": 12,
}


def label_month(label: str) -> tuple[int, int] | None:
    """Read ``(year, month)`` out of a card's publication label.

    Every shape the suppliers actually print: ``08/2026``, ``2026-08`` and a
    French or Dutch month name with a year. The name match is unicode-aware
    on purpose: a class that forgets the ``u`` in ``août`` silently fails to
    read 104 of the 236 live labels, and an unreadable label is skipped, so
    the check would have quietly covered almost nothing.

    Returns None when the shape is unknown, which the caller reports without
    failing: an unrecognised label is not evidence of staleness.
    """
    s = label.strip().lower()
    m = re.fullmatch(r"(\d{2})/(\d{4})", s)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.fullmatch(r"(\d{4})-(\d{2})", s)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.fullmatch(r"([^\W\d_]+)\s+(\d{4})", s, re.UNICODE)
    if m:
        num = _FR_MONTH_NAMES.get(m.group(1)) or _NL_MONTH_NAMES.get(m.group(1))
        if num:
            return int(m.group(2)), num
    return None


def copied_row(held: object, month: str) -> bool:
    """Whether ``held``, the archive's row for ``month``, is a copy of an
    earlier month's card, filed there for being seen in force in it
    (``_seen_in_force``, scripts/archive_cards.py), not a card published for
    that month. Known by its shape, as in the gas archive: a live card with
    no end date whose label names an earlier month."""
    if not isinstance(held, Mapping) or held.get("_via", "live") != "live":
        return False
    label = held.get("publication_label")
    named = label_month(label) if isinstance(label, str) else None
    return (
        held.get("valid_until") is None
        and named is not None
        and f"{named[0]:04d}-{named[1]:02d}" < month
    )


def card_rows(archive: Path, pattern: str) -> list[Path]:
    """The archive's rows ``pattern`` matches, less those :func:`copied_row`
    names: the checks comparing a month's cards compare the cards published
    for it."""
    rows = []
    for row in sorted(archive.glob(pattern)):
        try:
            held = json.loads(row.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = None
        if not copied_row(held, row.stem):
            rows.append(row)
    return rows


def _expect_card_period(prefix: str, contract_id: str, snap: object) -> None:
    """Assert the card being billed says it is for the current month.

    The other freshness checks ask whether a NEWER card exists somewhere.
    This asks the card itself, which is the only question available when the
    supplier overwrites one fixed URL in place: OCTA+, TotalEnergies, Engie
    and Luminus each construct a single URL per contract, so no comparison
    against an advertised set is possible, and a supplier that simply stopped
    updating that file would serve a year-old card behind a green board.

    Two assertions, both from the snapshot the caller already fetched:
    ``valid_until`` must not have passed, and the publication label must not
    name a month earlier than this one. A label NEWER than the current month
    passes: publishing early is not staleness.
    """
    supplier = prefix.split("/", 1)[0]
    today = datetime.now(ZoneInfo("Europe/Brussels")).date()

    # A supplier on its way out keeps publishing until its last day, so an
    # older card is not yet evidence of anything. Past that date it has left
    # the market: its final card stays up and stays stale forever, which is
    # real and worth showing but cannot be fixed here, so it reports without
    # setting the extractor bit or filing an issue every night. The date is
    # the supplier's own deprecated_until, so this allowance ends when the
    # withdrawal does, with nothing here to remember to remove.
    withdrawn = _DEPRECATED_UNTIL.get(supplier)
    if withdrawn is not None and today <= withdrawn:
        return
    marker = f"{_WITHDRAWN_MARKER}: " if withdrawn is not None else ""

    valid_until = getattr(snap, "valid_until", None)
    if valid_until is not None and valid_until < today:
        # The lag check below forgives a supplier that has not published yet
        # in the first few days of a month; this one did not, so on the 1st
        # every card written to run to the end of the previous month tripped
        # it. Seven did on 2026-09-01 (Cociter, EnergyVision, Mega pro),
        # which is a monthly false alarm, not a signal.
        #
        # Scoped to a card that expired at the END OF LAST MONTH: one that
        # lapsed earlier really is stale and keeps failing, so the allowance
        # cannot hide a card that has been rotting since June.
        last_month_end = today.replace(day=1) - timedelta(days=1)
        just_published_late = (
            today.day <= _PERIOD_GRACE_DAYS and valid_until >= last_month_end
        )
        if not just_published_late:
            _expect(
                f"{prefix}: card has not expired",
                False,
                f"{marker}valid_until {valid_until} passed on {today}",
            )

    label = str(getattr(snap, "publication_label", "") or "")
    parsed = label_month(label)
    if parsed is None:
        # Not a failure: an unknown label shape is not evidence of staleness.
        # Reported so a new shape is visible rather than silently uncovered.
        _record(f"{prefix}: card period readable", True, f"unparsed label {label!r}")
        return
    year, month = parsed
    if contract_id in _PERIOD_NO_ROTATION:
        # Recorded rather than skipped, so the row is visibly present and can
        # be told apart from a check that never ran.
        _record(
            f"{prefix}: card is recent enough",
            True,
            f"{label!r}: republished on rate changes only, so freshness is "
            "asserted against the listing instead of the calendar",
        )
        return
    lag = (today.year - year) * 12 + (today.month - month)
    allowed = _PERIOD_MAX_LAG_MONTHS.get(contract_id, 0)
    if today.day <= _PERIOD_GRACE_DAYS:
        # A supplier publishing a few days late is not a stale card.
        allowed += 1
    # Recorded pass or fail, like every other assertion here. A check that
    # emits a row only when it fails cannot be told apart from one that never
    # ran, which is the shape this whole gate exists to stamp out.
    _expect(
        f"{prefix}: card is recent enough",
        lag <= allowed,
        f"{marker}card is labelled {label!r} on {today}: {lag} month(s) behind, "
        f"at most {allowed} expected",
    )


def _validate_snapshot(
    prefix: str,
    contract_id: str,
    snap: object,
    *,
    region: str,
    injection_shape: str | None = None,
    require_capacity: frozenset[str] = frozenset(),
    no_standing_charge: bool = False,
) -> None:
    """Validate the energy rates and the injection coverage/shape of one
    fetched snapshot. Called by every ``_check_*`` after its
    supplier-specific DSO / tax assertions. ``region`` is the one the card
    was fetched for, which the regional levies are judged by; it has no
    default, so a new check cannot leave them unjudged. ``injection_shape`` overrides
    the per-contract default (used for region-dependent cases like
    DATS 24, whose Wallonia card pays no feed-in), and
    ``no_standing_charge`` does the same for the abonnement floor, which
    the ``_NO_STANDING_CHARGE`` allowlist can only answer per contract:
    EnergyVision's 1.800 kWh card charges 50 EUR/yr in Flanders and
    Brussels and nothing in Wallonia."""
    _expect_card_period(prefix, contract_id, snap)
    # For every supplier, not the three that used to ask for it at their own
    # call sites: the levy is federal and the unit slip it catches is not.
    _expect_energy_contribution(prefix, getattr(snap, "taxes", None))
    _expect_regional_levies(prefix, contract_id, region, getattr(snap, "taxes", None))
    _expect_vat_stated(prefix, contract_id, region, snap)
    _validate_energy(
        prefix,
        contract_id,
        getattr(snap, "energy", None),
        no_standing_charge=no_standing_charge,
    )
    _expect_welcome_credit(prefix, contract_id, snap)
    _expect_direct_debit_registry(prefix, contract_id, snap)
    _expect_green_option_registry(prefix, contract_id, snap)
    _expect_loyalty_discounts(prefix, contract_id, snap)
    _expect_month_indexed_registry(
        prefix, contract_id, getattr(snap, "energy", None), snap
    )
    _expect_quarter_hourly_registry(prefix, contract_id, getattr(snap, "energy", None))
    valid_until = getattr(snap, "valid_until", None)
    shape = injection_shape or _expected_injection_shape(
        contract_id, valid_until.year if isinstance(valid_until, date) else None
    )
    _validate_injection(prefix, snap, shape)
    _expect_feed_in_fixed_for_term(prefix, contract_id, snap)
    _validate_dsos(
        prefix,
        snap,
        require_capacity=require_capacity,
        impact_only=getattr(_CONTRACTS_BY_ID.get(contract_id), "kind", "")
        == "tou_impact",
    )


def _feed_in_fixed_for_term(contract_id: str) -> bool:
    """Whether this contract's card fixes its printed feed-in price for the
    term. Every Mega fixed card says so, and Engie's injection conditions
    tie every Engie fixed card's, so those follow the registry kind; the
    other two are one product each."""
    if contract_id.startswith(("mega_", "engie_")):
        contract = _CONTRACTS_BY_ID.get(contract_id)
        return getattr(contract, "kind", "") == "fixed"
    return contract_id in ("groene_energie_vast", "energyvision_fixed_injection_3y")


def _expect_feed_in_fixed_for_term(prefix: str, contract_id: str, snap: object) -> None:
    """The flag that makes a signing cohort keep its own card's feed-in price.

    Read off a sentence, so a redesign that drops it unlocks every such
    cohort without a word: a January Mega Online Fixed signer would be
    credited today's 3,56 c/kWh where the contract pays 0,98. Both ways: the
    flag on any other card would mean the parser had picked up a sibling's
    wording and locked a credit the contract lets move.
    """
    injection = getattr(snap, "injection", None)
    if injection is None:
        return
    flagged = bool(getattr(injection, "fixed_for_term", False))
    expected = _feed_in_fixed_for_term(contract_id)
    _expect(
        f"{prefix}: feed-in price fixed for the term only where the card says so",
        flagged is expected,
        detail=f"fixed_for_term={flagged}, expected {expected}",
    )


# Bounds for the welcome credit, sized on the unit slip each one catches and
# not on what any card happens to grant. Each fence sits five times past the
# largest figure the archive holds, or a fifth under the smallest: a x10 slip
# then lands twice beyond it whichever way the float rounds, and a supplier
# moving an offer by less than that does not trip it. The fences used to sit
# exactly ten times out, and the comparison includes the fence, so that very
# slip passed. A share above 1 is a percentage that was never divided by a
# hundred, the slip that turns 33% into 3.300%.
# Bolt's professional Plenty Fixe offer of July 2026, 470 EUR "TVA incluse",
# carried at 388,43 on that card's ex-VAT basis.
_MAX_WELCOME_CREDIT_EUR: float = 1942.15
_MAX_WELCOME_CREDIT_PER_KWH: float = 0.5194  # Mega's 0,10388
_MAX_WELCOME_CREDIT_KWH: float = 3750.0  # Luminus's 750 kWh
# Not a unit slip: the longest wait the year-ahead quote reaches, filled from
# const.MAX_QUOTED_WELCOME_WAIT_MONTHS by the loader. A card stating a longer
# one is quoted no credit at all, which nothing else would notice.
_MAX_WELCOME_CREDIT_MONTHS: int = 14
# And a floor under each, because the slip this repository actually had ran the
# other way: TotalEnergies' month factor came out a thousand times too SMALL
# and every upper bound was satisfied (issue #103). A credit read that way is
# money the household silently does not get, which is the loss this gate exists
# to catch and the one the upper bounds cannot see.
#
# A fifth of the smallest figure any card prints: the smallest flat credit on
# the fleet is 15,00 EUR, the smallest per-kWh leg 0,003, the smallest volume
# 750 kWh. Zero is exempt, because zero is not a small credit but no credit, and a
# card granting none does NOT always say so with None: EnergyVision's 3-year
# fixed card carries a flat credit of exactly 0,0. Checked against all 1.689
# archived rows before shipping the floor, which is how that card was found
# and how a nightly issue about it was avoided.
_MIN_WELCOME_CREDIT_EUR: float = 3.0
_MIN_WELCOME_CREDIT_PER_KWH: float = 0.0006
_MIN_WELCOME_CREDIT_KWH: float = 150.0
# The supplement, the cap and the share are fenced on their own figures, not
# on the flat credit's: the cap borrowed a floor fifty times under the
# smallest cap any card prints, so a cap read ten times low passed, and the
# share had no floor at all. Mega's supplements run from 5,00 to 42,40 and the
# caps of the cards it sells from 800 to the 1.480 of its SME ones, after 371
# to 530 up to August 2025; Luminus's share from 29% to 33%.
_MIN_WELCOME_SUPPLEMENT_EUR: float = 1.0
_MIN_WELCOME_CAP_EUR: float = 160.0
_MAX_WELCOME_CAP_EUR: float = 7400.0
_MIN_WELCOME_CREDIT_SHARE: float = 0.058
# The supplement is the one field that cannot share the flat ceiling: its
# largest real value is 42,40, a thirty-fifth of the flat fence, so a x10 slip
# would pass there. Five times its own largest.
_MAX_WELCOME_SUPPLEMENT_EUR: float = 212.0
# The first-year feed-in bonus, fenced on its own figures for the same
# reason: 0,5 c/kWh on Bolt's spring Plenty cards to 5,32 on Mega's residential
# Smart Flex.
_MIN_WELCOME_INJECTION_BONUS: float = 0.001
_MAX_WELCOME_INJECTION_BONUS: float = 0.266


def _expect_welcome_credit(prefix: str, contract_id: str, snap: object) -> None:
    """Bounds and self-consistency for whatever welcome credit a card grants.

    Nothing gated any of the twelve credit fields until now: blanking every
    one of them on a real Mega card and running this validator produced no new
    failure, while a unit slip on the federal contribution beside it is caught
    at once. The credit is worth up to 215,18 EUR a year on a Cosy Fixed at
    3.500 kWh, and the file already argues the case for the OTHER credit it
    gates: losing it is a silent mis-credit rather than a failure.

    The near risk is named in the commit that added the campaign: Luminus
    prints a 5% year-2 loyalty discount, a 10% year-3 one and the campaign
    itself in nearly the same words, and only the scope rule keeps a loyalty
    discount from being read as a welcome credit. A share above 1 or a flat
    amount ten times the largest printed means the wrong sentence was read,
    and a wait longer than the year-ahead quote reaches means either that or
    a card the quote credits nothing for.
    """
    flat = getattr(snap, "welcome_credit_eur", None)
    per_kwh = getattr(snap, "welcome_credit_eur_per_kwh", None)
    cap = getattr(snap, "welcome_credit_cap_eur", None)
    supplement = getattr(snap, "welcome_credit_direct_debit_eur", None)
    pct = getattr(snap, "welcome_credit_pct_of_energy", None)
    kwh = getattr(snap, "welcome_credit_kwh", None)
    bonus = getattr(snap, "welcome_credit_injection_eur_per_kwh", None)
    months = getattr(snap, "welcome_credit_after_months", None)
    for label, value, floor, ceiling in (
        ("flat", flat, _MIN_WELCOME_CREDIT_EUR, _MAX_WELCOME_CREDIT_EUR),
        (
            "supplement",
            supplement,
            _MIN_WELCOME_SUPPLEMENT_EUR,
            _MAX_WELCOME_SUPPLEMENT_EUR,
        ),
        ("cap", cap, _MIN_WELCOME_CAP_EUR, _MAX_WELCOME_CAP_EUR),
        (
            "per-kWh",
            per_kwh,
            _MIN_WELCOME_CREDIT_PER_KWH,
            _MAX_WELCOME_CREDIT_PER_KWH,
        ),
        ("volume", kwh, _MIN_WELCOME_CREDIT_KWH, _MAX_WELCOME_CREDIT_KWH),
        (
            "feed-in bonus",
            bonus,
            _MIN_WELCOME_INJECTION_BONUS,
            _MAX_WELCOME_INJECTION_BONUS,
        ),
    ):
        if value is None:
            continue
        amount = float(value)
        _expect(
            f"{prefix}: welcome credit {label} is 0 or in [{floor}, {ceiling}]",
            amount == 0.0 or floor <= amount <= ceiling,
            detail=f"{label}={value}",
        )
    if pct is not None:
        # A share, not a percentage. 0,33 and never 33, nor 0,033.
        _expect(
            f"{prefix}: welcome credit share in [{_MIN_WELCOME_CREDIT_SHARE}, 1]",
            _MIN_WELCOME_CREDIT_SHARE <= float(pct) <= 1.0,
            detail=f"pct_of_energy={pct}",
        )
    if months is not None:
        _expect(
            f"{prefix}: welcome credit wait in [0, {_MAX_WELCOME_CREDIT_MONTHS}] months",
            0 <= int(months) <= _MAX_WELCOME_CREDIT_MONTHS,
            detail=f"after_months={months}",
        )
    if cap is not None and flat is not None:
        # A ceiling under the amount it caps is two figures read out of order.
        _expect(
            f"{prefix}: welcome credit cap is not below the flat amount",
            float(cap) >= float(flat),
            detail=f"cap={cap}, flat={flat}",
        )


def _expect_direct_debit_registry(prefix: str, contract_id: str, snap: object) -> None:
    """A card that prices a direct-debit payer has to be flagged in the
    registry, for the same reason the month-indexed pair does and with a
    sharper consequence one way round.

    The dependence is parsed off the card; whether the flow ASKS comes from
    ``Contract.direct_debit_discount``. Unflagged and card-conditional is the
    bad direction: the question is never put, so the stored answer can only be
    False, ``resolve_direct_debit`` clears the base, the per-kWh leg and the
    cap, and the household has no box to tick to get any of it back. That is
    522,58 EUR a year on a Cosy Flex at 3.500 kWh, unrecoverable.

    The reverse is neither wrong nor rare, so it is not asserted: 21 archived
    rows are flagged while that month's card states nothing, because a product
    that printed the supplement in some months prints nothing in others, and
    Mega's pro Cosy Flex has printed each wording in different months. A
    symmetric check would file those every night, and a check that cries about
    a shape the fleet really has is a check people learn to ignore.

    Nothing checked this. The unit test beside the registry compares the flag
    set with the very frozenset the registry is built from, which is a
    tautology, and then a hand-written list of ids, which an eighteenth
    product would not be on.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or snap is None:
        return
    conditional = bool(getattr(snap, "welcome_credit_requires_direct_debit", False))
    supplement = getattr(snap, "welcome_credit_direct_debit_eur", None)
    discount = getattr(snap, "direct_debit_discount_eur", None)
    prices_it = conditional or supplement is not None or discount is not None
    offered = bool(getattr(contract, "direct_debit_discount", False))
    _expect(
        f"{prefix}: a card pricing direct debit is offered the question",
        offered or not prices_it,
        detail=(
            f"card prices it (conditional={conditional}, "
            f"supplement={supplement}, standing charge={discount}) but the "
            f"registry's direct_debit_discount is {offered}, so the flow never "
            "asks and the answer can only be no"
        ),
    )


def _expect_green_option_registry(prefix: str, contract_id: str, snap: object) -> None:
    """A card printing a green option and the registry's ``green_option`` say
    the same thing, both ways round.

    Unflagged with a figure, the flow never asks and a household that took the
    option is billed without it. Flagged with none, the flow asks a question
    nothing prices: the card dropped the option or its column moved, and
    either way the household's yes is billed as a no.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or snap is None:
        return
    figure = getattr(snap, "green_option_eur_per_kwh", None)
    offered = bool(getattr(contract, "green_option", False))
    _expect(
        f"{prefix}: the green option and the registry agree",
        offered == (figure is not None),
        detail=f"card prices it at {figure}, registry green_option is {offered}",
    )


def _expect_loyalty_discounts(prefix: str, contract_id: str, snap: object) -> None:
    """A card granting loyalty discounts and the registry's
    ``loyalty_discount`` say the same thing, both ways round.

    Unflagged with some, the flow never asks how the household pays, and the
    answer the discount waits on can only be no. Flagged with none, the clause
    was dropped or reworded past its reader, and a household in its third year
    is billed a tenth of its energy too much.

    Every card of Luminus's four Comfy products from December 2023 to December
    2026 states 5 % after 12 months and 10 % after 24. A share or a wait far
    from those is another figure read in its place.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or snap is None:
        return
    stated = getattr(snap, "loyalty_discounts", ())
    flagged = bool(getattr(contract, "loyalty_discount", False))
    _expect(
        f"{prefix}: the loyalty discounts and the registry agree",
        flagged == bool(stated),
        detail=f"card states {stated}, registry loyalty_discount is {flagged}",
    )
    for held in stated:
        _expect(
            f"{prefix}: loyalty discount of 1 to 25 % after 1 to 5 years",
            0.01 <= held.pct_of_energy <= 0.25 and 12 <= held.after_months <= 60,
            detail=str(held),
        )


def _expect_month_indexed_registry(
    prefix: str, contract_id: str, energy: object, card: object = None
) -> None:
    """The parser's ``month_indexed`` and the registry's ``month_indexed_energy``
    have to agree, for the same reason the injection pair does: the flow offers
    the optional ENTSO-E key from the registry flag, before any card is fetched,
    and the coordinator re-prices from the parsed one. A card that gains or
    loses its monthly formula changes what the key buys, and this is where
    that shows. Contracts the harness does not know are left alone."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or energy is None:
        return
    # Bolt's variable cards are quarter indexed, which the re-price reads as
    # it reads month_indexed.
    parsed = bool(getattr(energy, "month_indexed", False)) or bool(
        getattr(energy, "quarter_indexed", False)
    )
    flagged = bool(getattr(contract, "month_indexed_energy", False))
    _expect(
        f"{prefix}: month-indexed energy matches the registry flag",
        parsed == flagged,
        detail=f"parsed month_indexed={parsed}, registry month_indexed_energy={flagged}",
        card=card,
    )


def _expect_quarter_hourly_registry(
    prefix: str, contract_id: str, energy: object
) -> None:
    """A contract that offers the customer the 15-minute grid must parse to a
    leg the entry's answer can actually move.

    ``quarter_hourly_option`` says the supplier lets the household choose, and
    ``resolve_settlement_grid`` reads the parsed leg to build the other half.
    Only two shapes give it anything to work with:

    * ``DynamicRates`` still on the hourly grid, which is Frank Energie. Its
      card must keep printing the hourly index, because that is the half the
      unticked box claims; a card that started printing the quarter-hourly one
      would leave a ticked box flipping a leg already there and an unticked
      one claiming a grid the supplier no longer sells.
    * ``VariableRates`` carrying ``formula_factor``, which is Bolt. Losing
      those coefficients silently disables the box: the leg cannot become the
      dynamic one and the entry keeps billing the printed monthly rate.

    Contracts the harness does not know are left alone.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or energy is None:
        return
    if not bool(getattr(contract, "quarter_hourly_option", False)):
        return
    if type(energy).__name__ == "VariableRates":
        _expect(
            f"{prefix}: card still prints the coefficients the choice sits on",
            getattr(energy, "formula_factor", None) is not None,
            detail="no formula_factor on a contract that offers the choice",
        )
        return
    _expect(
        f"{prefix}: card still prints the hourly index the choice sits on",
        not bool(getattr(energy, "quarter_hourly", False)),
        detail="parsed quarter_hourly=True on a contract that offers the choice",
    )


# The Fluvius row five Flanders checks spot-checked by hand for a PRESENT
# capacity tariff. Kept as exactly the one key they used: widening it to all
# eight areas is a real coverage increase, not a refactor, and would want a
# look at a live report first.
_CAPACITY_REQUIRED = frozenset({"fluvius_antwerpen"})


def _validate_dsos(
    prefix: str,
    snap: object,
    *,
    require_capacity: frozenset[str] = frozenset(),
    impact_only: bool = False,
) -> None:
    """Bounds-check the capacity tariff on every DSO overlay a supplier
    populates, so a column-index misread fails CI instead of shipping
    silently (the capaciteitstarief is the dominant cost for a Flemish
    digital-meter user). It's a regulated, supplier-independent rate; the
    field is None on non-Flemish overlays, which are skipped.

    ``require_capacity`` names DSO keys whose capacity must additionally be
    PRESENT, not merely in range. The loop below cannot catch a None: it has
    nothing to bounds-check. Five suppliers spot-checked exactly that on
    fluvius_antwerpen with their own pasted block, each one sitting directly
    after the _validate_snapshot call that already runs this function, so the
    same bound was recorded twice per run. Those blocks are the leftovers this
    parameter replaces: a key absent from the snapshot is still not asserted,
    which is what they did.

    ``impact_only`` marks a contract sold on the Impact tariff alone. Impact
    has no Walloon fixed term, so its card may print 0,00 there (Cociter's
    trihoraire card does from October 2026) and the integration never bills
    the figure anyway. Only an exact zero is let through: a column misread
    still lands outside the bounds."""
    dsos = getattr(snap, "dsos", None) or {}
    for key, overlay in dsos.items():
        metering = getattr(overlay, "data_management_per_year", None)
        if impact_only and key in _WALLONIA_DSO_KEYS and metering == 0.0:
            metering = None
        if metering is not None:
            # A Brussels row also carries the <= 13 kVA Sibelga power term when
            # the supplier folds it in, so it runs well above what every
            # Flemish and Walloon row measures. Two ceilings and not one,
            # because a single ceiling clearing the Brussels figure would miss
            # the misread this exists for: a Walloon row read one column right
            # takes the prosumer tariff, 85,84 instead of ORES's 14,10. One
            # column left takes the transport rate in c/kWh, which the floor
            # catches.
            ceiling = 120.0 if key in _BRUSSELS_DSO_KEYS else 40.0
            _expect(
                f"{prefix}: {key} metering fee in [5, {ceiling:.0f}] EUR/yr",
                5.0 <= metering <= ceiling,
                detail=f"data_management_per_year={metering}",
            )
        for field in (
            "distribution_single",
            "distribution_peak",
            "distribution_offpeak",
            "distribution_exclusive_night",
            "distribution_pic",
            "distribution_medium",
            "distribution_eco",
        ):
            _expect_rate(
                prefix,
                f"{key} {field} EUR/kWh",
                getattr(overlay, field, None),
                _NETWORK_RATE_BOUNDS,
            )
        # An exclusive-night meter only runs in off-peak hours, and no DSO
        # tariff charges it more than the single register: in October 2026
        # every archived row sat at or below 0,92 of it. A row above is a
        # swapped or misread column, which the bounds above cannot see, as
        # Bolt's professional cards of late 2025 print for Fluvius Intergem.
        night = getattr(overlay, "distribution_exclusive_night", None)
        single = getattr(overlay, "distribution_single", None)
        if night is not None and single is not None:
            _expect(
                f"{prefix}: {key} exclusive night distribution <= single",
                night <= single,
                detail=f"exclusive_night={night} single={single}",
            )
        # Zero is a published value here: the Flemish cards fold transport
        # into the distribution rate. The ceiling is the slip check.
        _expect_rate(
            prefix,
            f"{key} transport EUR/kWh",
            getattr(overlay, "transport", None),
            (0.0, 0.05),
        )
        _expect_rate(
            prefix,
            f"{key} prosumer tariff EUR/kVA/yr",
            getattr(overlay, "prosumer_eur_per_kva_year", None),
            (20.0, 200.0),
        )
        _expect_rate(
            prefix,
            f"{key} network ceiling EUR/kWh",
            getattr(overlay, "network_ceiling_eur_per_kwh", None),
            (0.10, 1.0),
        )
        _expect_rate(
            prefix,
            f"{key} power term above 13 kVA EUR/yr",
            getattr(overlay, "brussels_power_term_above_13kva", None),
            (50.0, 300.0),
        )
        capacity = getattr(overlay, "capacity_eur_per_kw_year", None)
        if key in require_capacity:
            _expect(
                f"{prefix}: {key} publishes a capacity tariff",
                capacity is not None,
                detail=str(overlay),
            )
        if capacity is not None:
            _expect(
                f"{prefix}: {key} capacity tariff in [20, 200] EUR/kW/yr",
                20.0 <= capacity <= 200.0,
                detail=f"capacity={capacity}",
            )


# Contracts whose card prints no standing charge at all, so 0,00 EUR/yr is the
# right value and not an anchor that stopped matching. Engie's Empty House
# carries no "vaste vergoeding" row, no "abonnement" and no EUR/jaar figure
# anywhere in its 10 073 characters, which is what an empty-property product is
# for; Ecopower's Groene Burgerstroom prints none either, being a cooperative
# that sells shares rather than a subscription, while its own dynamic card
# prints 60,00. Listed and not inferred, because the miss this bound exists to
# catch reads exactly 0,00, so a rule that let any contract off would catch
# nothing. test_no_standing_charge_matches_the_cards holds this set against
# what the extractors parse, so it cannot drift.
_NO_STANDING_CHARGE: frozenset[str] = frozenset(
    {"ecopower_burgerstroom", "engie_empty_house", "engie_pro_empty_house"}
)


# A product that bundles hardware into its abonnement sits in a different band
# from every supply-only card: EnergyVision's Laadpunt prints 410 EUR/yr where
# its siblings charge 50. Carved out rather than widening the shared ceiling to
# fit it, which would stop that ceiling catching a ten-fold misread on the
# 50-EUR cards it exists for. Same shape as _NO_STANDING_CHARGE above and for
# the same reason: this is the product's structure, not its current price, so
# it does not drift the way a re-pricing would.
# Frank's tier for solar homes without a digital meter prints 440,04 EUR/yr where
# the standard tier charges 50,04.
_BUNDLED_STANDING_CHARGE: frozenset[str] = frozenset(
    {"energyvision_laadpunt", "frank_variable_analoog_injectie"}
)


def _expect_registers(prefix: str, energy: object) -> None:
    """Bound the bi-hourly and exclusive-night registers a fixed or variable
    card prints beside its mono rate. They bill the two-register meters, and
    were the one energy figure no gate read."""
    for band in ("peak", "offpeak", "exclusive_night"):
        _expect_rate(
            prefix,
            f"{band} rate EUR/kWh",
            getattr(energy, band, None),
            _ENERGY_RATE_BOUNDS,
        )


def _validate_energy(
    prefix: str, contract_id: str, energy: object, *, no_standing_charge: bool = False
) -> None:
    # The supplier's standing charge, on every rate shape. The floor is the
    # half that pays: the field defaults to 0,0, so an anchor that stops
    # matching after a re-render drops the whole abonnement in silence. Bounds
    # and not a per-contract table, because a supplier re-pricing its
    # abonnement is ordinary publishing and must not red the daily run. One
    # misread still gets through: Eneco Dynamic's fee anchor takes the first
    # number after "Enkelvoudige meter" and the neighbouring cell reads a
    # c/kWh rate, which no bound can separate from a real fee of the same
    # magnitude. That one wants a tighter anchor in the extractor, not a wider
    # assertion here.
    fee = getattr(energy, "yearly_fixed_fee", None)
    floor = 0.0 if no_standing_charge or contract_id in _NO_STANDING_CHARGE else 5.0
    # The ceiling is sized on the misread it catches, not on what an abonnement
    # ought to cost: 600 admits the 410 a bundled product prints, with room for
    # it to be re-priced, and still catches the ten-fold slip that would put it
    # in the thousands. A ceiling picked from tariff economics reds the run on
    # a card that is simply expensive, which is how this one first fired.
    ceiling = 600.0 if contract_id in _BUNDLED_STANDING_CHARGE else 300.0
    _expect(
        f"{prefix}: standing charge in [{floor:.0f}, {ceiling:.0f}] EUR/yr",
        fee is not None and floor <= fee <= ceiling,
        detail=f"yearly_fixed_fee={fee}",
    )
    # Bounded from above only: a card that prints "-" for the exclusive-night
    # abonnement means that circuit carries none, and four Luminus products do
    # exactly that, so 0,0 is a published value here and not a miss.
    night = getattr(energy, "yearly_fixed_fee_exclusive_night", None)
    if night is not None:
        _expect(
            f"{prefix}: exclusive-night standing charge at most 300 EUR/yr",
            0.0 <= night <= 300.0,
            detail=f"yearly_fixed_fee_exclusive_night={night}",
        )
    if isinstance(energy, _RATE_FIXED):
        _expect_printed_rate(
            prefix, "fixed rate", "single", getattr(energy, "single", None)
        )
        _expect_registers(prefix, energy)
    elif isinstance(energy, _RATE_VARIABLE):
        _expect_printed_rate(
            prefix, "variable rate", "current", getattr(energy, "current", None)
        )
        _expect_registers(prefix, energy)
        # The month coefficients a variable card re-prices on when the entry
        # holds a key, mono and per register, and the Impact bands and price
        # ceilings Bolt's and Cociter's Walloon cards print beside the
        # standard rates.
        _expect_coefficient_pair(
            prefix,
            "variable month",
            getattr(energy, "formula_factor", None),
            getattr(energy, "formula_base", None),
        )
        for band in ("peak", "offpeak", "exclusive_night"):
            _expect_coefficient_pair(
                prefix,
                f"variable {band} month",
                getattr(energy, f"formula_factor_{band}", None),
                getattr(energy, f"formula_base_{band}", None),
            )
        # The two registers of a bi-hourly meter are read from one sentence
        # and billed as a pair: pricing splits the bands only when both are
        # there, so one without the other sends that meter back to the mono
        # formula every hour. Mega's September 2026 Cosy Flex card in Flanders
        # printed its off-peak unit as "€/kWh" and lost it that way.
        _expect(
            f"{prefix}: variable peak and off-peak month formulas come together",
            (getattr(energy, "formula_factor_peak", None) is None)
            == (getattr(energy, "formula_factor_offpeak", None) is None),
            detail=(
                f"formula_factor_peak={getattr(energy, 'formula_factor_peak', None)}, "
                f"formula_factor_offpeak="
                f"{getattr(energy, 'formula_factor_offpeak', None)}"
            ),
        )
        for band in ("pic", "medium", "eco"):
            _expect_rate(
                prefix,
                f"variable impact {band} EUR/kWh",
                getattr(energy, f"impact_{band}", None),
                _ENERGY_RATE_BOUNDS,
            )
        for band in ("single", "peak", "offpeak", "exclusive_night"):
            _expect_rate(
                prefix,
                f"variable {band} ceiling EUR/kWh",
                getattr(energy, f"ceiling_{band}", None),
                _ENERGY_RATE_BOUNDS,
            )
    elif isinstance(energy, _RATE_DYNAMIC):
        factor = getattr(energy, "factor", None)
        base = getattr(energy, "base", None)
        # factor is in EUR/kWh per spot in EUR/kWh; ~1.0-1.2 today.
        _expect(
            f"{prefix}: dynamic factor in [0.5, 3.0]",
            factor is not None and 0.5 <= factor <= 3.0,
            detail=f"factor={factor}",
        )
        # Sized on the slip, as the bands above are, not on what a base can
        # sensibly be: a base read in c/kWh lands a hundred times away. The
        # floor was once zero and was lowered for OCTA+ Dynamic's January 2026
        # row at factor x spot - 0,0102, which was the parser reading the AMR
        # clause rather than the card (1,083 x Belpex + 4,17); no archived card
        # prints a negative base.
        _expect(
            f"{prefix}: dynamic base in [-0.10, 0.10] EUR/kWh",
            base is not None and -0.10 <= base <= 0.10,
            detail=f"base={base}",
        )
    elif isinstance(energy, _RATE_SPOT_MONTHLY):
        factor = getattr(energy, "factor", None)
        base = getattr(energy, "base", None)
        # Same units as the dynamic leg: the monthly mean spot is substituted
        # for the slot price, so the coefficients live on the same scale.
        _expect(
            f"{prefix}: spot-monthly factor in [0.5, 3.0]",
            factor is not None and 0.5 <= factor <= 3.0,
            detail=f"factor={factor}",
        )
        _expect(
            f"{prefix}: spot-monthly base in [0, 0.10] EUR/kWh",
            base is not None and 0.0 <= base <= 0.10,
            detail=f"base={base}",
        )
        # The per-meter pairs, which until Energy Knights Essentia no card
        # populated at parse time: energie.be Variabel and the custom supplier
        # both print one formula for every meter, so the two bounds above were
        # the whole of this branch. A card that prints them per register can
        # now drift a band without failing anything, which is the shape of the
        # gap this whole map exists to close.
        for band in ("peak", "offpeak", "exclusive_night"):
            band_factor = getattr(energy, f"factor_{band}", None)
            band_base = getattr(energy, f"base_{band}", None)
            if band_factor is None and band_base is None:
                continue
            _expect(
                f"{prefix}: spot-monthly {band} factor in [0.5, 3.0]",
                band_factor is not None and 0.5 <= band_factor <= 3.0,
                detail=f"factor_{band}={band_factor}",
            )
            _expect(
                f"{prefix}: spot-monthly {band} base in [0, 0.10] EUR/kWh",
                band_base is not None and 0.0 <= band_base <= 0.10,
                detail=f"base_{band}={band_base}",
            )
        # A bi-hourly meter needs both halves or neither: pricing routes it
        # onto the bands only when both are set, so half a pair silently sends
        # both back to the mono formula.
        peak_factor = getattr(energy, "factor_peak", None)
        offpeak_factor = getattr(energy, "factor_offpeak", None)
        _expect(
            f"{prefix}: spot-monthly bi-hourly pair is complete or absent",
            (peak_factor is None) == (offpeak_factor is None),
            detail=f"factor_peak={peak_factor}, factor_offpeak={offpeak_factor}",
        )
        # And the day band never costs LESS than the night one. Swapping the
        # two rows is the misread the bounds cannot see, since both land
        # inside the same range. Not strict: this supplier's own predecessor
        # product printed one formula in all four registers for nineteen
        # consecutive months, and Essentia's two bands have been converging
        # since March, so a card that flattens them is normal publishing and
        # must not gate CI.
        if peak_factor is not None and offpeak_factor is not None:
            _expect(
                f"{prefix}: spot-monthly peak factor not below offpeak",
                peak_factor >= offpeak_factor,
                detail=(f"factor_peak={peak_factor}, factor_offpeak={offpeak_factor}"),
            )
    elif isinstance(energy, _RATE_TOU):
        peak = getattr(energy, "peak", None)
        transition = getattr(energy, "transition", None)
        offpeak = getattr(energy, "offpeak", None)
        for label, rate in (
            ("peak", peak),
            ("transition", transition),
            ("offpeak", offpeak),
        ):
            _expect_printed_rate(prefix, f"TOU {label}", label, rate)
        # peak should be the most expensive band, offpeak the cheapest.
        if peak is not None and transition is not None and offpeak is not None:
            _expect(
                f"{prefix}: TOU bands ordered peak >= transition >= offpeak",
                peak >= transition >= offpeak,
                detail=f"peak={peak}, transition={transition}, offpeak={offpeak}",
            )
        # The per-slot month coefficients the entry actually bills on with a
        # key (Engie Flextime, Luminus SmartFlex); the printed triplet above
        # is last month's figure.
        for slot in ("peak", "transition", "offpeak"):
            _expect_coefficient_pair(
                prefix,
                f"TOU {slot} month",
                getattr(energy, f"formula_factor_{slot}", None),
                getattr(energy, f"formula_base_{slot}", None),
            )
    elif isinstance(energy, _RATE_IMPACT):
        pic = getattr(energy, "pic", None)
        medium = getattr(energy, "medium", None)
        eco = getattr(energy, "eco", None)
        for label, rate in (
            ("pic", pic),
            ("medium", medium),
            ("eco", eco),
        ):
            _expect_printed_rate(prefix, f"Impact {label}", label, rate)
        # pic should be the most expensive band, eco the cheapest.
        if pic is not None and medium is not None and eco is not None:
            _expect(
                f"{prefix}: Impact bands ordered pic >= medium >= eco",
                pic >= medium >= eco,
                detail=f"pic={pic}, medium={medium}, eco={eco}",
            )
        # The per-band month coefficients and price ceilings (Cociter
        # trihoraire, Mega Off-peak Impact).
        for band in ("pic", "medium", "eco"):
            _expect_coefficient_pair(
                prefix,
                f"Impact {band} month",
                getattr(energy, f"{band}_factor", None),
                getattr(energy, f"{band}_base", None),
            )
            _expect_rate(
                prefix,
                f"Impact {band} ceiling EUR/kWh",
                getattr(energy, f"ceiling_{band}", None),
                _ENERGY_RATE_BOUNDS,
            )
    else:
        _record(
            f"{prefix}: energy type",
            False,
            f"unknown energy class {type(energy).__name__}",
        )


def _render_metrics(metrics: dict[str, dict[str, float]]) -> str:
    """Per-supplier fetch-time + bytes-received block for the report.

    The time column is how long at least one of the supplier's requests was
    open: fetches that overlap count once. Empty when nothing was traced
    (e.g. the catalog-only report). Emits a leading blank line so it slots
    cleanly between sections without collapsing into an adjacent table.
    """
    if not metrics:
        return ""
    rows = ["", "## Per-supplier latency / size", ""]
    rows.append(
        "| Supplier | Fetches | Fetch time (s) | Bytes received | Failed (n / s) |"
    )
    rows.append("| --- | ---: | ---: | ---: | ---: |")
    for supplier, m in sorted(metrics.items()):
        bytes_str = f"{int(m['bytes']):,}" if m["bytes"] else "-"
        # Failed attempts are counted separately from Fetches: a request that
        # raised produced no response, so folding it into the success columns
        # would corrupt the latency the drift budgets are calibrated on. A
        # supplier with fetches but no bytes and no failures got its headers
        # and then stalled mid-body.
        failed = m.get("failed", 0.0)
        failed_str = f"{int(failed)} / {m.get('failed_s', 0.0):.2f}" if failed else "-"
        rows.append(
            f"| `{supplier}` | {int(m['fetches'])} | "
            f"{m['elapsed_s']:.2f} | {bytes_str} | {failed_str} |"
        )
    return "\n".join(rows) + "\n"


def _code_span(text: str) -> str:
    """``text`` as a code span for a table cell, or nothing when it is blank.

    A detail quotes what a supplier serves (a product name off its listing,
    an address off its pages, an error about its card), and a label can
    carry a card's file name or what the card archive holds, which its walk
    writes; the reports are posted as issues. Inside a code span GitHub
    renders no mention, link, image, issue reference or HTML. A backtick
    would close the span, so none is kept. A CR or LF would end the table
    row, and the runner splits the printed report on either, so what
    followed could start a workflow command. A pipe ends the cell even
    inside a span, so it keeps its escape.
    """
    flat = text.replace("`", "").replace("\r", " ").replace("\n", " ")
    if not flat.strip():
        return ""
    escaped = flat.replace("|", "\\|")
    return f"`{escaped}`"


def _check_table(checks: Iterable[Check]) -> list[str]:
    """A report table of checks and their failure details."""
    rows = ["| Check | Detail |", "| --- | --- |"]
    for c in checks:
        rows.append(f"| {_code_span(c.label)} | {_code_span(c.detail or '')} |")
    return rows


def _render_report(
    checks: Iterable[Check], metrics: dict[str, dict[str, float]] | None = None
) -> str:
    rows: list[str] = []
    checks = list(checks)
    pass_count = sum(1 for c in checks if c.ok)
    regressions = [c for c in checks if not c.ok and not c.expected]
    expected = [c for c in checks if not c.ok and c.expected]
    unjudged = [c for c in checks if c.unjudged]
    sections = [
        (phrase, heading, text, [c for c in expected if c.detail.startswith(marker)])
        for marker, phrase, heading, text in _EXPECTED_SECTIONS
    ]
    # Reported apart from the unreadable cards: a page-image card can come
    # back, a supplier that has left the market cannot, and reporting a
    # withdrawal under "unreadable cards" would tell the reader to go
    # looking for a text layer.
    withdrawn = [c for c in expected if c.detail.startswith(_WITHDRAWN_MARKER)]
    headline = f"# Live extractor check: {pass_count} pass, {len(regressions)} fail"
    # Say each kind in the headline. A run that reads "0 fail" while the
    # tables below list failing rows reads like a bug in the harness.
    for phrase, _heading, _text, of in sections:
        if of:
            headline += f", {len(of)} {phrase} (expected)"
    if withdrawn:
        headline += f", {len(withdrawn)} withdrawn (expected)"
    if unjudged:
        headline += f", {len(unjudged)} not judged"
    rows.append(headline)
    rows.append("")
    if regressions:
        rows.append("## Failures")
        rows.append("")
        rows += _check_table(regressions)
        rows.append("")
    # They pass, so "All checks" ticks them and says nothing more, yet they
    # are why the attempt retried, and why a failure the last report shows
    # passing can still be filed: the issue keeps this section.
    if unjudged:
        rows.append("## Not judged this attempt")
        rows.append("")
        rows.append(
            "The page these rows read did not answer, so they pass without "
            "judging anything. The retry loop keeps a failure it already holds "
            "on them and tries again while they stay unjudged; a page that "
            "never answers files nothing."
        )
        rows.append("")
        rows += _check_table(unjudged)
        rows.append("")
    # One marker covers a supplier that left and a product its supplier
    # withdrew, but their entries raise different Repairs cards and only one
    # of them has a successor, so each gets its own explanation.
    products = [c for c in withdrawn if _withdrawn_product(c.label) is not None]
    shown = [(heading, text, of) for _phrase, heading, text, of in sections]
    shown += [
        (
            "## Withdrawn suppliers (expected, not a regression)",
            "These suppliers are past their own `deprecated_until`: they have "
            "left the residential market, so their cards stop being published "
            "and eventually stop resolving at all. Nothing in this repository "
            "can fix that. Affected entries raise the supplier-deprecated "
            "Repairs card naming the successor. These rows do not fail the "
            "run, and they go away when the supplier is removed.",
            [c for c in withdrawn if c not in products],
        ),
        (
            "## Withdrawn products (expected, not a regression)",
            "Their supplier has stopped selling these products and left the "
            "last card up, which goes stale and may later be taken down. "
            "Nothing in this repository can fix that. Affected entries keep "
            "pricing on that last card and raise the contract-withdrawn "
            "Repairs card. These rows do not fail the run, and they go away "
            "when the product is removed from the registry.",
            products,
        ),
    ]
    for heading, text, of in shown:
        if not of:
            continue
        rows.append(heading)
        rows.append("")
        rows.append(text)
        rows.append("")
        rows += _check_table(of)
        rows.append("")
    rows.append("## All checks")
    rows.append("")
    for c in checks:
        marker = "[x]" if c.ok else "[ ]"
        rows.append(f"- {marker} {_code_span(c.label)}")
    out = "\n".join(rows) + "\n"
    if metrics:
        out += _render_metrics(metrics)
    return out


# supplier id -> its check coroutine. Defined here because every _check_* has
# to exist first. The keys must equal _SUPPLIERS exactly, which the assert
# below pins: a supplier added to one and not the other is the failure this
# whole arrangement exists to make impossible.
_CHECKS_BY_SUPPLIER: dict[
    str, Callable[[aiohttp.ClientSession, types.ModuleType], Awaitable[None]]
] = {
    "eneco": _check_eneco,
    "cociter": _check_cociter,
    "dats24": _check_dats24,
    "ebem": _check_ebem,
    "ecofix": _check_ecofix,
    "ecopower": _check_ecopower,
    "engie": _check_engie,
    "luminus": _check_luminus,
    "mega": _check_mega,
    "totalenergies": _check_totalenergies,
    "trevion": _check_trevion,
    "bolt": _check_bolt,
    "octaplus": _check_octaplus,
    "frank": _check_frank,
    "energiebe": _check_energiebe,
    "energyvision": _check_energyvision,
    "energyknights": _check_energyknights,
    "aspiravi": _check_aspiravi,
    "social": _check_social,
    "elegant": _check_elegant,
    "dots": _check_dots,
    "belvus": _check_belvus,
    "wasewind": _check_wasewind,
}
assert set(_CHECKS_BY_SUPPLIER) == set(_SUPPLIERS), (
    "live check supplier list and check registry disagree: "
    f"{set(_SUPPLIERS) ^ set(_CHECKS_BY_SUPPLIER)}"
)


async def _render_noting_ocr(
    cache: StoredTexts,
    seen: set[tuple[str, str]],
    variant: str,
    url: str,
    payload: bytes,
    renderer: Callable[[bytes], str],
) -> str:
    """``cache.render``, noting each card it served the archive's OCR text for.

    Such a card has no text layer: the integration's own reader raises
    CardNotReadableError on it, and an installation is priced from this same
    OCR text through the archive. Served it here, every row of the card
    passed and the report never said the card is page images, until its bytes
    changed and the rows flipped to unreadable. The parse still runs on the
    OCR text, since that is what is billed, and _record_read_by_ocr reports
    the card besides.
    """
    text = await cache.render(variant, url, payload, renderer)
    digest = cache.digest_for(url)
    if digest in cache.ocr and (variant, digest) not in cache.fresh:
        seen.add((_CURRENT_SUPPLIER.get() or "_texts", url))
    return text


def _record_read_by_ocr(seen: Iterable[tuple[str, str]]) -> None:
    """One unreadable row per card that was parsed from the archive's OCR
    text, so it is counted and listed with the other unreadable cards."""
    for supplier, url in sorted(seen):
        name = url.rstrip("/").rsplit("/", 1)[-1]
        _record(
            f"{supplier}: {name} has a text layer",
            False,
            f"{_UNREADABLE_MARKER}: published as page images; parsed from the "
            f"archive's OCR text, which is what an installation is priced "
            f"from ({url})",
        )


async def _run(texts: Path | None = None) -> int:
    modules = _load_providers()
    # With the card archive checked out, a card whose bytes it already holds is
    # served its stored text instead of being rendered: the download, its
    # timing, its bytes and the freshness gate all stay, and the twenty minutes
    # of pdfplumber go only to cards that changed since the archive walked them
    # an hour earlier. Entered here and left at the
    # end of the run rather than around the session block, so the block
    # below keeps its shape.
    hooks = ExitStack()
    cache: StoredTexts | None = None
    read_by_ocr: set[tuple[str, str]] = set()
    if texts is not None:
        cache = StoredTexts(texts)
        hooks.enter_context(
            _render_through(partial(_render_noting_ocr, cache, read_by_ocr))
        )
    # Index every contract so _expected_injection_shape can derive a shape
    # for cards not explicitly listed in _INJECTION_SHAPE.
    for _mod in modules.values():
        for _contract in _mod.EXTRACTOR.contracts:
            _CONTRACTS_BY_ID[_contract.id] = _contract
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(
        timeout=timeout, trace_configs=[_trace_config()]
    ) as session:
        # Run the per-supplier checks concurrently. ContextVars are
        # copy-on-write per asyncio.Task, so the _attributed() ContextVar
        # set inside each task only changes that task's view; aiohttp's
        # TraceConfig hooks run in the same task that issued the request,
        # so per-supplier byte / latency attribution stays correct.
        await asyncio.gather(
            *(
                _attributed_check(
                    supplier, _CHECKS_BY_SUPPLIER[supplier], session, modules[supplier]
                )
                for supplier in _SUPPLIERS
            )
        )
        _record_read_by_ocr(read_by_ocr)
        # Catalog probes fan out across suppliers; attribute them
        # to a synthetic bucket so they don't double-count against
        # any one supplier's per-card timing.
        with _attributed("_catalog"):
            try:
                await _check_catalogs(session, modules)
            except Exception as err:
                # The catalog phase dereferences provider-internal attributes
                # (renamed by a refactor -> AttributeError). Record it instead
                # of letting it escape and discard the extractor report that
                # was already computed above. Like every crash below, it is an
                # extractor row: a crash is a bug here, so it fails the pull
                # request that brings it and files when it persists. As a
                # catalog row it did neither, and was filed on the first run
                # as "new supplier products detected".
                _record(
                    "_catalog: probe crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            # Its own try: a catalog crash must not swallow the freshness
            # gate, which is the one check that sees a supplier superseding
            # a card we still resolve.
            try:
                sheets, sheet_errors = await _fluvius_sheets(session)
                _check_fluvius_sheet(sheets, sheet_errors)
                ceilings = {
                    year: None if terms is None else terms.ceiling
                    for year, terms in sheets.items()
                }
            except Exception as err:
                ceilings = {}
                _record(
                    "_federal: Fluvius sheet check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                surcharges, analog_errors = await _fluvius_analog_surcharges(session)
                _check_fluvius_analog(surcharges, analog_errors)
            except Exception as err:
                _record(
                    "_federal: Fluvius analog rate check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            # The VAT table the checks below gross a card stating no rate at.
            try:
                _check_vat_table(texts)
            except Exception as err:
                _record(
                    "_federal: VAT table check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                _check_vreg_ceiling_consensus(texts, ceilings)
            except Exception as err:
                _record(
                    "_federal: VREG ceiling consensus check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                await _check_dso_schedules(session)
            except Exception as err:
                _record(
                    "_schedule: watch crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            # The law the federal block is measured against, read as the
            # integration reads it.
            try:
                law_read = await _check_excise_law(session)
            except Exception as err:
                law_read = False
                _record(
                    "_federal: excise law check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                _check_federal_tax_consensus(texts, law_read=law_read)
            except Exception as err:
                _record(
                    "_federal: consensus check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                _check_vat_consensus(texts)
            except Exception as err:
                _record(
                    "_federal: VAT consensus check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                _check_network_consensus(texts)
            except Exception as err:
                _record(
                    "_network: consensus check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                _check_month_jumps(texts)
            except Exception as err:
                _record(
                    "_jump: month check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            # The sheets a custom entry takes its network from, held to the
            # same cards.
            try:
                network_sheets, sheet_problems = await _network_sheets(session)
                _check_network_sheets(network_sheets, sheet_problems, texts)
            except Exception as err:
                _record(
                    "_network: sheet check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            _check_refusals()
            try:
                _check_archive_row_months(texts)
            except Exception as err:
                _record(
                    "_archive: row month check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                await _check_card_freshness(session, modules)
            except Exception as err:
                _record(
                    "_freshness: probe crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            # Its own try, so a failure here is reported as ITS failure. Folded
            # into the block above, the first version of this check crashed and
            # was filed as "_freshness: probe crashed", which named a check that
            # had in fact completed.
            try:
                await _check_spot_fallback(session)
            except Exception as err:
                _record(
                    "spot/fallback: check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            try:
                await _check_spot_scale(session, texts)
            except Exception as err:
                _record(
                    "spot/scale: check crashed",
                    False,
                    f"{type(err).__name__}: {err}",
                )
            # Report only, last: where a covered card failed to fetch or is
            # still the month before's, say where the supplier's own pages
            # put this month's card, if anywhere (scripts/card_finder.py).
            try:
                await card_finder.annotate(
                    CHECKS,
                    session,
                    modules,
                    datetime.now(ZoneInfo("Europe/Brussels")).date(),
                )
            except Exception as err:
                print(f"card finder: {type(err).__name__}: {err}", file=sys.stderr)

    extractor_checks = [c for c in CHECKS if c.kind == "extractor"]
    catalog_checks = [c for c in CHECKS if c.kind == "catalog"]
    tax_checks = [c for c in CHECKS if c.kind == "tax"]
    network_checks = [c for c in CHECKS if c.kind == "network"]
    edition_checks = [c for c in CHECKS if c.kind == "edition"]
    jump_checks = [c for c in CHECKS if c.kind == "jump"]
    # Stdout = extractor report (existing workflow consumes this).
    # Metrics piggyback on the extractor report so silent slowdowns and
    # PDF-size jumps surface daily without a separate pipeline.
    print(_render_report(extractor_checks, METRICS))
    hooks.close()
    if cache is not None:
        rendered = cache.rendered
        served = cache.unrendered
        print(
            f"\n_{served} of {served + rendered} cards were served from the archive's"
            f" texts; {rendered} were rendered._"
        )
        print(f"archive texts: {served} served, {rendered} rendered", file=sys.stderr)
    # Side-channel: catalog report goes to a known file the workflow
    # picks up to open / update its own issue, separate from the
    # extractor-broken issue so the two failure modes don't conflate.
    # Anchor side-channel reports on the repo root rather than the
    # process CWD so a developer running this script from any directory
    # gets the file alongside the existing logs (CI happens to invoke
    # from repo root, so behaviour there is unchanged).
    _hand_over(ROOT / "catalog_report.md", _render_report(catalog_checks))
    # Its own file, so the workflow can title the issue after what actually
    # failed. A tax block that disagrees is a supplier printing a levy the
    # month's other cards do not, which is neither a new product nor
    # something a release here fixes.
    _hand_over(ROOT / "tax_report.md", _render_report(tax_checks))
    # And network figures apart from both: they are billed as printed, so the
    # issue says a household pays the figure, which a tax row cannot say.
    _hand_over(ROOT / "network_report.md", _render_report(network_checks))
    # And a card whose two editions disagree, which is neither: the French one
    # is billed, and the Dutch one only stands in when the French one breaks.
    _hand_over(ROOT / "edition_report.md", _render_report(edition_checks))
    # And a figure far from its contract's card of the month before, which
    # may be a misread or the supplier's own change: a person reads both.
    _hand_over(ROOT / "jump_report.md", _render_report(jump_checks))
    # What the workflow fingerprints those issues on: the failing labels.
    # Each report also carries its pass count and every passing row, so a
    # fingerprint over it changed with any unrelated row and the same open
    # failure got a comment a day instead of a week.
    _write_failure_labels(
        ROOT / "catalog_failures.txt", _extractor_regressions(catalog_checks)
    )
    _write_failure_labels(ROOT / "tax_failures.txt", _extractor_regressions(tax_checks))
    _write_failure_labels(
        ROOT / "network_failures.txt", _extractor_regressions(network_checks)
    )
    _write_failure_labels(
        ROOT / "edition_failures.txt", _extractor_regressions(edition_checks)
    )
    _write_failure_labels(
        ROOT / "jump_failures.txt", _extractor_regressions(jump_checks)
    )
    failed_suppliers = _failed_suppliers(extractor_checks)
    drift_warnings = _drift_warnings(METRICS, failed_suppliers)
    _hand_over(ROOT / "drift_report.md", _render_drift(drift_warnings))
    # Side-channel: what the workflow fingerprints the drift issue on. The
    # report above carries the measurements, and a fingerprint over it never
    # matched the previous day's.
    _hand_over(
        ROOT / "drift_fingerprint.txt", _drift_fingerprint(METRICS, failed_suppliers)
    )
    regressions = _extractor_regressions(extractor_checks)
    unjudged = _unevaluated_scopes(extractor_checks)
    # Side-channel: this attempt's failing check labels for the workflow's
    # retry loop to intersect across attempts, and what it could not judge.
    # Written first, so a failure list on disk always has its scopes.
    _hand_over(ROOT / "unevaluated.txt", "".join(f"{s}\n" for s in unjudged))
    _write_failure_labels(ROOT / "extractor_failures.txt", regressions)
    # An attempt that left a scope unjudged is not a green one either, even
    # with nothing failing: the loop goes on to judge it.
    extractor_failed = bool(regressions or unjudged)
    # One bit for both: neither fails a pull request, and the workflow tells
    # them apart by which report carries failures.
    catalog_failed = _catalog_gates_ci(
        [*catalog_checks, *tax_checks, *network_checks, *edition_checks, *jump_checks]
    )
    drift_alert = bool(drift_warnings)
    # Bit-encoded exit codes:
    #   bit 0 (1) = extractor failure, or a check this attempt left unjudged
    #   bit 1 (2) = catalog signal (a new product or a failed discovery,
    #               a tax block, a network figure or a card's two editions
    #               that disagree, or a figure that jumped; the five
    #               reports say which)
    #   bit 2 (4) = drift alert
    return (
        (1 if extractor_failed else 0)
        | (2 if catalog_failed else 0)
        | (4 if drift_alert else 0)
    )


# Static drift thresholds. The default (5 MB / 90 s) catches a fresh
# regression at any supplier; per-supplier overrides cover known-large
# catalogs whose total over the full check is honestly above the
# default but stable. The override is the budget we expect plus ~25%
# headroom; cross it and something genuinely changed.
LATENCY_WARN_THRESHOLD_S = 90.0
BYTES_WARN_THRESHOLD = 5_000_000

# Per-supplier byte budgets (override the global). Picked off the
# steady-state metrics table after the bolt 3x-refetch fix:
#   * bolt: 94,4 MB for the 32 cards of January 2027, one per region at
#     ~2,95 MB each. Allow 120 MB.
#   * totalenergies: ~20 MB measured on 3 October 2026, every card in both
#     languages for the edition comparison: 9,72 MB French and 10,24 MB
#     Dutch over 25 cards each. The professional range adds 15 cards in each
#     language and their feed-in cards, 12,3 MB on the November 2026 cards
#     (10,24 MB of cards at 0,25 to 0,39 MB, 15 feed-in cards at 0,14 MB).
#     The two Smart products took the pass to 39,8 MB and 138 fetches on 22
#     December 2026. Allow 50 MB.
#   * engie: ~5.4 MB (sitemap discovery + ~24 region PDFs). Allow 8 MB
#     so we don't fire on a slow day.
#   * ecofix: 27.9 MB (8 contracts x 2 regions, no per-PDF cache), measured
#     2026-12-30 at the 1.46-1.89 MB the rasterized cards weigh. Allow 35 MB.
#     Latency stays on the 90 s default deliberately: the same pass takes
#     about a second from a residential line, and Ecofix has never been one
#     of the runner-slow hosts, so there is no measurement that would justify
#     an override.
#   * mega: ~5.3 MB (~342KB listing fetched once via the harness's
#     listing-cache + 33 region PDFs at ~150KB each). Allow 7 MB so a
#     slow CI day or a slightly larger PDF batch doesn't fire.
#   * frank: ~24.1 MB measured on 5 November 2026, one card per tier of
#     both products, twelve at 1.45-1.9 MB each with the withdrawn VT
#     pair's last cards, the two October JN cards their waivers name, and a
#     small CMS query per tier. Allow 30 MB. Latency stays on the 90 s
#     default: one card fetched in 0.56 s from a runner, so fourteen sum to
#     well under it.
#   * octaplus: ~32.7 MB measured on 2 October 2026, 27 cards at ~1.2 MB:
#     the October Boost range plus the withdrawn products, still checked
#     while their cards are served (the Impact contracts are Wallonia-only).
#     Allow 40 MB; the figure falls back once the withdrawn cards go.
#   * luminus: ~8.1 MB measured on 29 October 2026, 20 cards at ~220 KB
#     plus, since the reissue of that day prints no green energy cost, the
#     archived card of each it is read from, 20 more at ~175 KB, and the
#     archive's product listings. Allow 10 MB.
#   * energyvision: ~6.43 MB measured on 6 November 2026 (issue #164), 64
#     fetches of which 14 bodies: eleven November cards at 423-614 KB, nine
#     EnergyVision and two Brusol, where the October ones were 221-246 KB
#     but one; the withdrawn one-year Walloon contract's October card,
#     236 KB; and two Brusol pages. The daily total rose from 4.4 MB on 1
#     November to 6.43 MB on the 6th. 14.7 MB on 2 January 2027: seventeen
#     cards, four of them feed-in cards of their own since that month, one at
#     2.09 MB, and the others up to 1.01 MB. Allow 18 MB. Its latency
#     override below is for the index walk added since.
#   * energyknights: 7.20 MB for the six cards of January 2027 and the
#     feed-in card beside each, a file of its own since then; 2.01 MB for
#     the six alone before. Allow 9 MB.
_BYTES_BUDGET_OVERRIDES: dict[str, int] = {
    "bolt": 120_000_000,
    # engie and mega each gained a professional edition of most of their
    # catalogue (August 2026), which roughly doubles the number of cards
    # fetched: engie ~24 -> ~48 region PDFs, mega 33 -> ~57. Budgets doubled
    # to match, still with the same slack the residential-only figures
    # carried.
    "totalenergies": 50_000_000,
    "engie": 16_000_000,
    "ecofix": 35_000_000,
    "mega": 14_000_000,
    "octaplus": 40_000_000,
    "frank": 30_000_000,
    "luminus": 10_000_000,
    "energyvision": 18_000_000,
    "energyknights": 9_000_000,
}

# Per-supplier latency budgets (override the global). elapsed_s is how long
# at least one of the supplier's requests was open (_on_request_end), so
# fetches that overlap count once: bolt's PDFs (see _check_bolt) and
# energyvision's index walk, eight documents at a time. Summed, that walk
# read 319.5 s where the whole check took 113, and grew with each card the
# supplier put up (issue #225). Sized to "observed slow-day fetch time +
# ~20-25% headroom" so the retry helper's per-PDF overhead (1-3s per fired
# retry, see _fetch_with_retry) doesn't push a normal slow day over
# budget. The professional editions double the fetch count for bolt, engie
# and mega. Every value here must stay under _SUPPLIER_HARD_TIMEOUT_S, or
# the supplier is killed before it can ever report the drift these budgets
# exist to catch.
_LATENCY_BUDGET_OVERRIDES: dict[str, float] = {
    # Its check took 165 to 215 s, parsing included, on the slow day of its
    # move to a new CDN, 18 December 2026.
    "bolt": 240.0,
    # EBEM and Luminus (below) are slow only from GitHub runners, the same
    # shape as eneco: from a residential line their 6 and 20 fetches sum to
    # 0.7s and 1.4s for byte-identical payloads. Sized off 63 attempts
    # across 11 runs, where ebem ran 41s median / 112s max and luminus 111s
    # median / 169s max. The old 90s default and 150s budget sat on their
    # p95, so the alert fired on whichever attempt the extractor retry loop
    # happened to end on rather than on any change to the cards (issue #60).
    "ebem": 130.0,
    # eneco.be answers slowly from GitHub runners and fast from anywhere
    # else: the listing page it times out on in CI serves in ~1.3 s and
    # ~180 KB from a residential line. Its listing plus one card per
    # contract summed to 35-96 s across the six attempts of one run, with a
    # TimeoutError on every attempt, so the 90 s default fires on host
    # latency rather than on any change to the cards. Stated per contract
    # rather than as a count: the count moved the day Flex One was added.
    # Same shape as the bolt CDN and the mega runner-IP block.
    "eneco": 150.0,
    # Energy Knights is the same shape again, and was simply never sized: it
    # arrived after these overrides were written and sat on the 90s default.
    # From a residential line its six fetches sum to 2.89s with no failures;
    # the 2026-08-30 run summed 53.0 / 73.3 / 84.8 / 90.1 / 91.5 / 120.9s
    # across its six attempts for a byte-identical 2,010,065 payload every
    # time, so the default fires on runner latency and not on the cards. Sized
    # off the slow-day max rather than the one attempt the issue happens to
    # report, which showed 1 failure where the run had 13 (issue #75).
    "energyknights": 150.0,
    # EnergyVision walks its document index since 19 December 2026 for the
    # later versions of each card: 296 requests where it made 98, for the
    # same 7.1 MB. Its check took 74 to 113 s on GitHub runners, parsing
    # included, over the 17 attempts of 20 to 23 December, and the walk gets
    # longer with each month's cards until the site rebuilds the snapshot it
    # starts from (issues #219 and #225).
    "energyvision": 180.0,
    "engie": 260.0,
    # See the EBEM note above.
    "luminus": 210.0,
    "mega": 240.0,
    # TotalEnergies and OCTA+ fetch every (contract, region) PDF
    # sequentially (25 and 27 fetches; OCTA+'s 27 since its October 2026
    # range, summed 63,9 s on a loaded Pi), so their summed elapsed_s blows
    # the 90 s default on a slow day even though each fetch is small and
    # the snapshot succeeds. Budget like the other multi-fetch suppliers,
    # well under _SUPPLIER_HARD_TIMEOUT_S. TotalEnergies' professional range
    # took it to 40 (contract, region) pairs in November 2026, and its 150 s
    # to 240.
    "totalenergies": 240.0,
    "octaplus": 130.0,
}


def _bytes_budget(supplier: str) -> int:
    return _BYTES_BUDGET_OVERRIDES.get(supplier, BYTES_WARN_THRESHOLD)


def _latency_budget(supplier: str) -> float:
    return _LATENCY_BUDGET_OVERRIDES.get(supplier, LATENCY_WARN_THRESHOLD_S)


def _extractor_regressions(checks: Iterable[Check]) -> list[Check]:
    """Failures that should gate CI.

    An unreadable card is a real failure but not a regression: the supplier
    publishes page images, and no change to this repository can read them.
    Letting it set the extractor bit meant one such supplier failed every
    run forever, exhausted the workflow's retry loop, and refiled a fresh
    issue each time the last was closed. It still shows in the report, in
    its own table, so it is visible without being actionable noise.
    """
    return [c for c in checks if not c.ok and not c.expected]


def _catalog_gates_ci(checks: Iterable[Check]) -> bool:
    """Whether the catalog rows set the exit bit: a failure that _record
    marked expected does not, on this side as on the extractor side.

    The extractor bit goes through _extractor_regressions, which honours the
    marker; this one read every failing row, so a withdrawn supplier whose
    listing started raising would have filed a new-products issue naming a
    supplier that left the market, weekly, for as long as the page was gone.
    """
    return any(not c.ok and not c.expected for c in checks)


def _hand_over(path: Path, text: str) -> None:
    """Write a file the workflow reads, as UTF-8 with what strict UTF-8
    refuses written as an escape, the way stdout prints it: a label or a
    detail can quote half a surrogate pair off a card, and the issue job
    posts the labels and hashes the file, so it has to be UTF-8 and the
    same bytes on every attempt."""
    path.write_text(text, encoding="utf-8", errors="backslashreplace")


def _write_failure_labels(path: Path, checks: Iterable[Check]) -> None:
    """Write one check label per line, sorted, for the workflow's retry loop
    and for the catalog and tax issues' fingerprints.

    The loop intersects this file across its attempts and only files an
    issue for what failed in EVERY attempt. On a slow runner each attempt
    times out on a different random subset of suppliers, so no attempt is
    green and the loop used to file whichever hosts were unlucky on the
    last one (issue #61); a parse error or a withdrawn card fails the same
    checks every attempt and still files. An attempt that could not judge a
    check, its card not fetched, does not count against it: the loop keeps
    what _unevaluated_scopes names.

    Only pass regressions here. An unreadable card fails every attempt by
    definition, so feeding it in would intersect with itself and refile
    daily - the exact noise _extractor_regressions exists to drop.
    """
    _hand_over(path, "".join(f"{label}\n" for label in sorted(c.label for c in checks)))


def _unevaluated_scopes(checks: Iterable[Check]) -> list[str]:
    """What this attempt could not judge, as label scopes for the retry loop.

    A label is in a scope when it is the scope, or the scope followed by
    ``:`` or ``/``. A card that did not fetch never reaches its assertions,
    a supplier that hit its hard timeout or an unexpected error none of its
    own, Mega none when its listing did not fetch, a freshness phase that
    crashed no freshness row, and a row whose page did not read
    (_record_unjudged) did not judge itself. The loop keeps a failure it
    already holds when its scope is listed here, rather than
    reading the missing label or the pass as a fix: otherwise one fetch
    timeout on a card in one of up to seven attempts dropped a real parse
    regression on it, and the run ended green.

    An expected failure names nothing: it is never filed, and its scope
    would stay unjudged on every attempt, keeping the loop retrying for it.
    """
    scopes: set[str] = set()
    for check in checks:
        scope, _, what = check.label.partition(": ")
        if check.unjudged:
            scopes.add(check.unjudged)
            continue
        if check.ok or check.expected:
            continue
        if what in ("fetch", "listing fetch", "hard timeout", "unexpected error"):
            scopes.add(scope)
        elif check.label == "_freshness: probe crashed":
            scopes.update(f"{supplier}/freshness" for supplier in _SUPPLIERS)
        elif check.label == "spot/fallback: check crashed":
            scopes.add("spot/fallback")
    return sorted(scopes)


def _failed_suppliers(checks: Iterable[Check]) -> frozenset[str]:
    """Suppliers carrying at least one failed check that gates CI.

    Labels are `<supplier>: <what>` or `<supplier>/<contract>[/<region>]:
    <what>`, so the supplier is whatever precedes the first separator.

    An expected failure is left out: it is never filed, so it is not the
    louder signal the drift skip defers to, and counting it switched off
    Mega's and TotalEnergies' budgets for as long as an allowance on one of
    their cards ran.
    """
    return frozenset(
        _supplier_of(check.label) for check in _extractor_regressions(checks)
    )


def _drift_warnings(
    metrics: dict[str, dict[str, float]],
    failed: frozenset[str] = frozenset(),
) -> list[str]:
    """Static-threshold drift signals: latency or byte budgets blown."""
    return [message for _key, message in _drift_alerts(metrics, failed)]


def _drift_fingerprint(
    metrics: dict[str, dict[str, float]],
    failed: frozenset[str] = frozenset(),
) -> str:
    """What the drift issue is filed on: one line per supplier and budget
    kind, with no measurement in it.

    The issue used to be fingerprinted on the report, and the report carries
    the measured seconds and bytes, so a supplier over its budget for weeks
    read as a new failure every morning and got a comment a day, which is
    the noise the seven-day cooldown was written to stop. The same supplier
    over the same budget is the same situation whatever it measured today;
    a supplier joining or leaving the list is what changes the shape.
    """
    return "".join(f"{key}\n" for key, _message in _drift_alerts(metrics, failed))


def _drift_alerts(
    metrics: dict[str, dict[str, float]],
    failed: frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    """Each blown budget as ``(stable key, human message)``."""
    warnings: list[tuple[str, str]] = []
    for supplier, m in sorted(metrics.items()):
        if supplier == "_catalog":
            # The catalog pass aggregates every supplier's discovery
            # listing fetch under one synthetic bucket, so its bytes and
            # wallclock blow any single-supplier budget by design. It is
            # not a per-supplier regression signal; skip it rather than
            # auto-open a spurious drift issue.
            continue
        if supplier in failed:
            # This supplier's extractor already failed, which is both the
            # louder signal and the likely cause of the numbers: a
            # supplier that reworks its cards changes their size, and the
            # workflow then retries the whole run for an hour, so every
            # other supplier gets several more rolls against its budget
            # and drift is judged on whichever attempt happened to be
            # last. Reporting drift as well splits one supplier-side
            # event across two issues and refiles it daily for as long as
            # the extractor stays broken. Keep the measurement in the log
            # so tuning a budget later does not need a rerun.
            print(
                f"drift: {supplier} skipped, extractor failed "
                f"(elapsed {m['elapsed_s']:.1f}s, {int(m['bytes']):,} bytes)",
                file=sys.stderr,
            )
            continue
        latency_budget = _latency_budget(supplier)
        if m["elapsed_s"] > latency_budget:
            warnings.append(
                (
                    f"{supplier} latency",
                    f"`{supplier}` fetch time {m['elapsed_s']:.1f}s "
                    f"exceeds {latency_budget:.0f}s budget",
                )
            )
        budget = _bytes_budget(supplier)
        if m["bytes"] > budget:
            warnings.append(
                (
                    f"{supplier} bytes",
                    f"`{supplier}` received {int(m['bytes']):,} bytes "
                    f"exceeds {budget:,} byte budget",
                )
            )
    return warnings


def _render_drift(warnings: list[str]) -> str:
    if not warnings:
        return "# Live-check drift: no warnings\n"
    rows = ["# Live-check drift: alerts", ""]
    for w in warnings:
        rows.append(f"- {w}")
    return "\n".join(rows) + "\n"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch every supplier's live card and check it."
    )
    parser.add_argument(
        "--texts",
        type=Path,
        default=None,
        metavar="DIR",
        help="a clone of the card archive; cards it already holds are not "
        "rendered again",
    )
    return parser.parse_args(argv)


def brussels_clock() -> None:
    """Have ``dt_util`` tell the time in Brussels, as it does in Home Assistant.

    Run standalone its default time zone is UTC, and the providers read the
    running month through ``dt_util.now()``: from 22:00 or 23:00 UTC on a
    month's last day, a month already closed in Brussels would still be the
    running one. Called once at the start of each script that runs them.
    """
    dt_util.set_default_time_zone(ZoneInfo("Europe/Brussels"))


def escape_stdout() -> None:
    """Have stdout print as an escape what strict UTF-8 refuses.

    A failure can quote its card, and pypdf reads a font map naming half a
    surrogate pair as just that. Printed to a strict stream it raised once
    the work was done: the archive's walk failed after its rows were
    written, and the live check exited as crashed and filed nothing."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")


def main() -> int:
    brussels_clock()
    escape_stdout()
    args = _parse_args(sys.argv[1:])
    try:
        return asyncio.run(_run(args.texts))
    except Exception:
        # Harness crash. Use rc=8 (outside the documented 1/2/4 bit
        # space) so the workflow doesn't open a "supplier extractor
        # broken" issue for what's actually a bug in this script.
        traceback.print_exc()
        return 8


if __name__ == "__main__":
    sys.exit(main())
