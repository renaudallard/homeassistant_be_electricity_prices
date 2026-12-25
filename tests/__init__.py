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

"""Shared test helpers."""

from __future__ import annotations

import ast
import hashlib
import logging
import os
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.be_electricity_prices import fluvius
from custom_components.be_electricity_prices.const import (
    DOMAIN,
    WELCOME_CREDIT_PRO_RATA,
)
from custom_components.be_electricity_prices.providers._pdf_render import (
    extract_pdf_text,
    extract_pdf_text_aligned,
    extract_pdf_text_layout,
    extract_pdf_text_words,
)
from custom_components.be_electricity_prices.providers._rates import (
    EnergyRates,
    FixedRates,
    InjectionRates,
)
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    LoyaltyDiscount,
    MinimumFee,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_electricity_prices.snapshot_store import (
    _month_key,
    _monthly_snapshots,
)
from scripts.card_texts import readers_line
from tests.harness import MockConfigEntry

FIXTURES = Path(__file__).parent / "fixtures"
# The maximumtarief each year's Fluvius tariff sheet prints, EUR/kWh excl. VAT,
# which conftest holds in place of the network.
FLUVIUS_CEILINGS = {2023: 0.1920264, 2024: 0.1920264, 2025: 0.3276168, 2026: 0.3276168}
PACKAGE = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / ("be_electricity_prices")
)


def _text_cache_dir() -> Path:
    """Where ``fixture_text`` keeps what it extracted, across runs.

    One directory per extractor, named by what the card archive stamps a
    stored text with (``card_texts.readers_line``): the pypdf and pdfplumber
    versions and a digest of the render code, so a change to any of them
    reads every card afresh instead of serving text the current code would
    not produce, or would refuse. Under ``tmp/`` by default, which git
    ignores; ``BE_FIXTURE_TEXT_CACHE`` moves it, which the gate does so its
    throwaway worktree reuses the main one's.
    """
    extractor = hashlib.sha256(readers_line().encode())
    base = os.environ.get("BE_FIXTURE_TEXT_CACHE") or (
        Path(__file__).resolve().parent.parent / "tmp" / "fixture_text"
    )
    return Path(base).resolve() / extractor.hexdigest()[:16]


_TEXT_CACHE = _text_cache_dir()

# pdfminer logs every token it reads at DEBUG, which the harness turns on for
# a run with captured logs: a Frank card took over 60 s to lay out instead of
# 15, past the test timeout whenever the text cache was cold.
logging.getLogger("pdfminer").setLevel(logging.INFO)


def hold_month_cards(
    hass: Any,
    supplier: str,
    contract: str,
    card: SupplierSnapshot,
    months: Collection[int],
    region: str = "wallonia",
) -> None:
    """The month cache after a walk of 2026: ``card`` for each of ``months``,
    and for the year's others that no archive has one."""
    cache = _monthly_snapshots(hass)
    for month in range(1, 13):
        cache[_month_key(supplier, contract, region, date(2026, month, 1))] = (
            card if month in months else None
        )


def compare_page_sources() -> dict[str, str]:
    """The source of every ``compare_*.py`` module, keyed by file name.

    The compare page's source guards read the whole family through this
    rather than a list of modules: a list goes stale the moment a split moves
    code into a new file, which the 0.27.5 split did with compare_inputs.py,
    and a guard that stops reading a file keeps passing while it covers less.
    """
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(PACKAGE.glob("compare_*.py"))
    }


def compare_page_calls(function: str) -> list[tuple[str, ast.Call]]:
    """Every call to ``function`` in the compare modules, with its file name.

    Read off the syntax tree, so the function's own definition and a docstring
    that names it are not taken for calls, while a call inside an f-string is.
    A call through a name the module imported it under, or wrapped in
    ``partial``, is a call too: matching the bare name alone let either one
    through a guard written to see every call. Any other use of the function,
    held in a variable or handed to another as an argument, is a call this
    cannot see, so it fails every guard built on it rather than pass one.
    """

    def _named(node: ast.expr) -> str | None:
        return getattr(node, "id", getattr(node, "attr", None))

    calls: list[tuple[str, ast.Call]] = []
    unfollowed: list[str] = []
    for name, source in compare_page_sources().items():
        tree = ast.parse(source)
        names = {function} | {
            alias.asname
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name == function and alias.asname
        }
        followed: set[int] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _named(node.func) in names:
                calls.append((name, node))
                followed.add(id(node.func))
            elif (
                _named(node.func) == "partial"
                and node.args
                and _named(node.args[0]) in names
            ):
                calls.append((name, node))
                followed.add(id(node.args[0]))
        unfollowed += [
            f"{name} line {node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Name | ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and _named(node) in names
            and id(node) not in followed
        ]
    assert not unfollowed, f"{function} used other than by a call: {unfollowed}"
    return calls


@cache
def fixture_text(
    name: str, *, layout: bool = False, aligned: bool = False, words: bool = False
) -> str:
    """Read ``tests/fixtures/<name>`` and run it through the PDF extractor.

    ``layout=True`` routes through ``extract_pdf_text_layout`` for
    suppliers whose tariff cards rely on column positions (Bolt,
    DATS 24, Ecopower, TotalEnergies, Trevion), ``aligned=True`` through
    ``extract_pdf_text_aligned`` with OCTA+'s word joining, and
    ``words=True`` through ``extract_pdf_text_words`` (energie.be's cards of
    16 December 2026). Default is
    ``extract_pdf_text`` (pypdf), which is fine for the rest.

    The text is also kept on disk (``_text_cache_dir``), keyed on the PDF's
    own digest and the mode, because reading the cards is most of what the
    suite spends: every card once, in both modes, is about 2900 CPU seconds
    on a Raspberry Pi 5, a single Bolt card over a minute of layout. A card
    that fails to read raises as before and leaves nothing behind. Stored as
    bytes, so the text comes back exactly, carriage returns included.

    Also cached in memory for the life of the process, so a worker reads a
    file off the disk once. Tests must not mutate the returned string. A
    fixture rewritten mid-session (``pytest-watch``, ``--looponfail``) keeps
    its old text until the process restarts or ``fixture_text.cache_clear()``
    runs; the copy on disk is keyed on the new bytes and needs nothing.
    """
    if layout + aligned + words > 1:
        raise ValueError("pick one of layout, aligned and words")
    payload = (FIXTURES / name).read_bytes()
    mode = (
        "aligned" if aligned else "layout" if layout else "words" if words else "plain"
    )
    kept = _TEXT_CACHE / f"{hashlib.sha256(payload).hexdigest()}.{mode}.txt"
    try:
        return kept.read_bytes().decode("utf-8", "surrogatepass")
    except FileNotFoundError:
        pass
    if aligned:
        text = extract_pdf_text_aligned(payload, x_join_threshold=1.0)
    elif layout:
        text = extract_pdf_text_layout(payload)
    elif words:
        text = extract_pdf_text_words(payload)
    else:
        text = extract_pdf_text(payload)
    # Written aside and renamed into place: the xdist workers read and write
    # the same directory, and a reader must never see half a file. Synced
    # before the rename: a crash after an unsynced rename left an empty file
    # under the card's name, which every later run read as its text.
    kept.parent.mkdir(parents=True, exist_ok=True)
    partial = kept.with_name(f"{kept.name}.{os.getpid()}")
    with partial.open("wb") as out:
        out.write(text.encode("utf-8", "surrogatepass"))
        out.flush()
        os.fsync(out.fileno())
    os.replace(partial, kept)
    return text


def make_snapshot(
    *,
    supplier: str = "test",
    contract: str = "test",
    energy: EnergyRates | None = None,
    dsos: dict[str, DsoOverlay] | None = None,
    taxes: TaxOverlay | None = None,
    source_url: str = "test://",
    publication_label: str = "",
    injection: InjectionRates | None = None,
    valid_until: date | None = None,
    supplier_prosumer_eur_per_kva_year: float | None = None,
    welcome_credit_eur: float | None = None,
    welcome_credit_kind: str = WELCOME_CREDIT_PRO_RATA,
    welcome_credit_eur_per_kwh: float | None = None,
    welcome_credit_cap_eur: float | None = None,
    welcome_credit_lump_capped: bool = False,
    welcome_credit_direct_debit_eur: float | None = None,
    welcome_credit_requires_direct_debit: bool = False,
    welcome_credit_after_months: int = 12,
    welcome_credit_pct_of_energy: float | None = None,
    welcome_credit_kwh: float | None = None,
    welcome_credit_excludes_night_meter: bool = False,
    welcome_credit_injection_eur_per_kwh: float | None = None,
    loyalty_discounts: tuple[LoyaltyDiscount, ...] = (),
    minimum_fee: MinimumFee | None = None,
) -> SupplierSnapshot:
    """SupplierSnapshot with sensible defaults for tests.

    Defaults are a canonical Wallonia fixed-rate snapshot under ORES;
    override any field a test cares about. ``dsos={}`` is preserved (the
    factory only fills in defaults when the kwarg is ``None``).
    """
    if energy is None:
        energy = FixedRates(single=0.18)
    if dsos is None:
        dsos = {"ores": DsoOverlay(distribution_single=0.10, transport=0.0145)}
    if taxes is None:
        taxes = TaxOverlay(federal_excise=0.05, energy_contribution=0.002)
    return SupplierSnapshot(
        supplier=supplier,
        contract=contract,
        energy=energy,
        dsos=dsos,
        taxes=taxes,
        source_url=source_url,
        publication_label=publication_label,
        injection=injection,
        valid_until=valid_until,
        supplier_prosumer_eur_per_kva_year=supplier_prosumer_eur_per_kva_year,
        welcome_credit_eur=welcome_credit_eur,
        welcome_credit_kind=welcome_credit_kind,
        welcome_credit_eur_per_kwh=welcome_credit_eur_per_kwh,
        welcome_credit_cap_eur=welcome_credit_cap_eur,
        welcome_credit_lump_capped=welcome_credit_lump_capped,
        welcome_credit_direct_debit_eur=welcome_credit_direct_debit_eur,
        welcome_credit_requires_direct_debit=welcome_credit_requires_direct_debit,
        welcome_credit_after_months=welcome_credit_after_months,
        welcome_credit_pct_of_energy=welcome_credit_pct_of_energy,
        welcome_credit_kwh=welcome_credit_kwh,
        welcome_credit_excludes_night_meter=welcome_credit_excludes_night_meter,
        welcome_credit_injection_eur_per_kwh=welcome_credit_injection_eur_per_kwh,
        loyalty_discounts=loyalty_discounts,
        minimum_fee=minimum_fee,
    )


def make_entry(
    *,
    supplier: str = "eneco",
    contract: str = "power_fix",
    region: str = "wallonia",
    dso: str = "ores",
    meter: str = "mono",
    title: str = "Eneco - Eneco Zon & Wind Vast (Wallonia)",
    options: dict[str, object] | None = None,
    **extra: object,
) -> MockConfigEntry:
    """MockConfigEntry with the canonical Eneco / Wallonia / mono base.

    Override any of the five base fields; pass extra entry-data keys as
    keyword arguments (e.g. ``solar_regime="none"``) and ``options`` for
    the entry options mapping.

    Zon & Wind Vast was withdrawn on 30 October 2026 and a withdrawn
    product's card is final: it never goes stale, the archive never stands
    in for it, and the compare picker offers it only to an entry already on
    it. A test of any of those passes ``contract="power_fix_one"``, the
    fixed card still sold.
    """
    data: dict[str, object] = {
        "supplier": supplier,
        "contract": contract,
        "region": region,
        "dso": dso,
        "meter": meter,
        **extra,
    }
    if options is None:
        return MockConfigEntry(domain=DOMAIN, data=data, title=title)
    return MockConfigEntry(domain=DOMAIN, data=data, options=options, title=title)


def make_stub_extractor(
    *, extractor_id: str = "test", label: str = "Test", fetch: Any = None
) -> SupplierExtractor:
    """A no-op SupplierExtractor for tests that only need a registry entry.

    ``fetch`` defaults to a fresh ``AsyncMock``; pass a coroutine function
    to control what fetch does (e.g. raise).
    """
    return SupplierExtractor(
        id=extractor_id,
        label=label,
        contracts=(),
        fetch=fetch or AsyncMock(),
    )


def device_info_field(info: object, name: str) -> Any:
    """A field of an entity's DeviceInfo.

    A TypedDict, so a plain dict, up to Home Assistant 2026.11, and a
    dataclass from 2026.12, which reports reading it as a mapping as
    deprecated use and drops that in 2027.12.
    """
    if isinstance(info, dict):
        return info[name]
    return getattr(info, name)


@contextmanager
def dats24_leaving() -> Iterator[None]:
    """The registry with DATS 24 declared as a supplier leaving the market,
    as it was until issue #169: ``deprecated_until`` 2026-08-31, EnergyVision
    its successor. No supplier carries the flag now, and the tests of what
    it does need one."""
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    leaving = replace(
        EXTRACTORS["dats24"],
        deprecated_until=date(2026, 8, 31),
        deprecated_successor="energyvision",
    )
    with patch.dict(EXTRACTORS, {"dats24": leaving}):
        yield


def let_the_fetch_interval_pass(coordinator: Any) -> None:
    """Have the coordinator's next refresh run a full tick, as it does once
    ``MIN_FETCH_INTERVAL``, a quarter of an hour, has passed since the last."""
    coordinator._last_fetch_at = None


__all__ = [
    "FIXTURES",
    "FakeBody",
    "dats24_leaving",
    "fixture_text",
    "let_the_fetch_interval_pass",
    "make_entry",
    "make_snapshot",
    "make_stub_extractor",
]


class FakeBody:
    """What a fetch helper streams a response body from, over bytes in hand."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield self._body


@cache
def fluvius_network(year: int) -> dict[str, fluvius.AreaTerms]:
    """Each Fluvius area's network rates off its own sheet of ``year``, as
    ``tests/fixtures/fluvius_<area>_<year>.xlsx`` keeps it."""
    out: dict[str, fluvius.AreaTerms] = {}
    for dso, slug in fluvius._AREA_SLUGS.items():
        name = f"fluvius_{slug.replace('-', '_')}_{year}.xlsx"
        terms = fluvius.parse_area_terms((FIXTURES / name).read_bytes(), year)
        assert terms is not None, name
        out[dso] = terms
    return out


def make_text_session(body: str) -> Any:
    """A minimal stand-in for an aiohttp session that serves ``body``.

    Three provider test modules pasted the same _Resp / _Session pair
    (md5-identical) to exercise a listing fetch. Do NOT fold in
    test_discover.py's stub: that one is a deliberate superset with a
    configurable status, a headers dict and a head() method.
    """

    class _Resp:
        status = 200
        content_length = None
        headers: ClassVar[dict[str, str]] = {}
        history = ()
        content = FakeBody(body.encode("utf-8"))

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _Session:
        def get(self, *_args: Any, **_kwargs: Any) -> _Resp:
            return _Resp()

    return _Session()


def make_recorder(executor: Any = None) -> MagicMock:
    """A recorder instance answering each read through ``executor``, with no
    rows by default, but holding the cost sensor's first five minutes of the
    year: the cost rows join a live row of their cycle, and nothing is
    imported before there is one."""
    from homeassistant.components.recorder.statistics import (
        statistics_during_period,
    )
    from homeassistant.util import dt as dt_util

    async def answer(fn: Any, *args: Any) -> Any:
        if fn is statistics_during_period and args[4:6] == ("5minute", None):
            start, ids = args[1], args[3]
            jan1 = dt_util.start_of_local_day(date(dt_util.now().year, 1, 1))
            return {
                sid: [
                    {
                        "start": start.timestamp(),
                        "state": 0.0,
                        "sum": 0.0,
                        "last_reset": jan1.timestamp(),
                    }
                ]
                for sid in ids
            }
        return {} if executor is None else await executor(fn, *args)

    instance = MagicMock()
    instance.async_add_executor_job = AsyncMock(side_effect=answer)
    instance.async_block_till_done = AsyncMock()
    return instance


def serialized_schema(schema: Any) -> Any:
    """A flow form's schema as Home Assistant's flow API hands it to the
    frontend: probatio's field list from 2026.11, voluptuous_serialize's
    before."""
    from homeassistant.helpers import config_validation as cv

    try:
        import probatio  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        import voluptuous_serialize

        return voluptuous_serialize.convert(
            schema, custom_serializer=cv.custom_serializer
        )
    return probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)


def as_the_frontend_fills(result: Any) -> dict[str, Any]:
    """What the frontend submits for a flat flow form left as it was shown
    (computeInitialHaFormData): a field's suggested value, else its
    default."""
    fields = serialized_schema(result["data_schema"])
    assert isinstance(fields, list)
    data: dict[str, Any] = {}
    for field in fields:
        suggested = (field.get("description") or {}).get("suggested_value")
        if suggested is not None:
            data[field["name"]] = suggested
        elif "default" in field:
            data[field["name"]] = field["default"]
    return data
