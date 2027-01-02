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

"""Tests for the PDF parsing helpers in providers/_pdf.py."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import logging
import re
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.be_electricity_prices.const import LISTING_MAX_BYTES
from custom_components.be_electricity_prices.providers import (
    _pdf,
    _pdf_bound,
    _pdf_bound_pdfminer,
    _pdf_bound_pypdf,
    _pdf_payload,
    _render_thread,
)
from custom_components.be_electricity_prices.providers._parse import (
    numeric_row,
    parse_brussels_osp,
    parse_sibelga_row,
    parse_sign,
    to_float,
)
from custom_components.be_electricity_prices.providers._pdf import (
    MAX_RESPONSE_BYTES,
    MAX_TEXT_BYTES,
    _fetch_validated_pdf_bytes,
    fetch_pdf_text,
    fetch_pdf_text_layout,
    fetch_text,
    head_freshness_key,
    head_ok,
    head_or_raise,
    is_missing_card_error,
    is_transient_fetch_error,
    vat_multiplier,
)
from custom_components.be_electricity_prices.providers._pdf_render import (
    _MIN_TEXT_LAYER_CHARS,
    extract_pdf_text,
    extract_pdf_text_aligned,
    extract_pdf_text_layout,
)
from custom_components.be_electricity_prices.providers._rates import FixedRates
from custom_components.be_electricity_prices.providers._validity import (
    archive_validity_check,
    parse_valid_until,
    text_mentions_month,
)
from custom_components.be_electricity_prices.providers.base import (
    CardNotReadableError,
    DsoOverlay,
    ExtractorError,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_electricity_prices.snapshot_months import (
    _archived_card_from_github,
)
from scripts import card_texts
from tests import FIXTURES, FakeBody, fixture_text, make_text_session


class _PdfResponse:
    status = 200
    content_length = None
    history = ()

    def __init__(self, payload: bytes) -> None:
        self.content = FakeBody(payload)

    async def __aenter__(self) -> _PdfResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _PdfSession:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def get(self, _url: str, **_kw: object) -> _PdfResponse:
        return _PdfResponse(self.payload)


async def test_render_pdf_is_the_seam_for_bytes_that_came_another_way() -> None:
    """A provider handed a card outside a reader (OCTA+'s archive, base64 in
    JSON) renders it through the same hook the readers use; without a hook
    it renders in a thread like them."""
    seen: list[tuple[str, str, bytes]] = []

    async def hook(
        variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        seen.append((variant, url, payload))
        return "hooked"

    with _pdf.render_through(hook):
        assert (
            await _pdf.render_pdf("aligned", "u", b"%PDF x", lambda p: "rendered")
            == "hooked"
        )
    assert seen == [("aligned", "u", b"%PDF x")]
    assert (
        await _pdf.render_pdf("aligned", "u", b"%PDF x", lambda p: "rendered")
        == "rendered"
    )


async def test_render_hook_sees_the_bytes_and_decides_the_text() -> None:
    """Inside render_through the reader hands the validated bytes and its
    own renderer to the hook and takes the hook's text; outside it renders
    as always. Either way the memo stores what came back."""
    rendered: list[bytes] = []

    def render(payload: bytes) -> str:
        rendered.append(payload)
        return "rendered"

    session = _PdfSession(b"%PDF-1.4 card")
    seen: list[tuple[str, str, bytes]] = []

    async def hook(
        variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        seen.append((variant, url, payload))
        assert renderer is render
        return "from the hook"

    store: dict[str, str] = {}
    with _pdf.memoise_text_fetches(store), _pdf.render_through(hook):
        text = await _pdf._pdf_text(
            session,  # type: ignore[arg-type]
            "https://acme.test/card.pdf",
            variant="plain",
            timeout=5,
            render=render,
        )
    assert text == "from the hook"
    assert seen == [("plain", "https://acme.test/card.pdf", b"%PDF-1.4 card")]
    assert rendered == []
    assert store == {"plain\0https://acme.test/card.pdf": "from the hook"}
    # Outside the block the reader renders itself.
    text = await _pdf._pdf_text(
        session,  # type: ignore[arg-type]
        "https://acme.test/card.pdf",
        variant="plain",
        timeout=5,
        render=render,
    )
    assert text == "rendered"
    assert rendered == [b"%PDF-1.4 card"]


async def test_a_card_read_two_ways_in_one_block_is_downloaded_once() -> None:
    """energie.be's November 2026 cards are read laid out for their tables
    and plain for their sentences. Inside download_each_card_once the second
    reading takes the bytes the first one downloaded; outside it, each
    reading downloads the card, and a reading the memo holds downloads
    nothing, inside or not."""
    asked: list[str] = []

    class _CountingSession(_PdfSession):
        def get(self, _url: str, **_kw: object) -> _PdfResponse:
            asked.append(_url)
            return super().get(_url, **_kw)

    session = _CountingSession(b"%PDF-1.4 card")
    url = "https://acme.test/card.pdf"

    async def read(variant: str) -> str:
        return await _pdf._pdf_text(
            session,  # type: ignore[arg-type]
            url,
            variant=variant,
            timeout=5,
            render=lambda _payload: variant,
        )

    with _pdf.download_each_card_once():
        assert await read("layout") == "layout"
        assert await read("plain") == "plain"
    assert asked == [url]
    assert await read("layout") == "layout"
    assert await read("plain") == "plain"
    assert asked == [url] * 3
    with (
        _pdf.memoise_text_fetches({f"plain\0{url}": "kept"}),
        _pdf.download_each_card_once(),
    ):
        assert await read("plain") == "kept"
    assert asked == [url] * 3


def test_parse_valid_until_dutch_geldig_van_tem() -> None:
    """Eneco / Mega Dutch wording -- date inside a 'Geldig...' window."""
    text = "Geldig van 1 april 2026 t.e.m 30 april 2026."
    assert parse_valid_until(text) == date(2026, 4, 30)


def test_parse_valid_until_french_valable_jusqu_au() -> None:
    text = "Cette carte tarifaire est valable jusqu'au 30 avril 2026."
    assert parse_valid_until(text) == date(2026, 4, 30)


def test_parse_valid_until_french_mai() -> None:
    """Regression: French May (mai) must be in _MONTH_NAMES so a card
    whose validity is spelled out only in French ("valable jusqu'au
    31 mai 2026") parses its actual end date instead of falling
    through to None."""
    text = "Cette carte tarifaire est valable jusqu'au 31 mai 2026."
    assert parse_valid_until(text) == date(2026, 5, 31)


def test_parse_valid_until_numeric_dd_mm_yyyy() -> None:
    text = "Validité: du 01/04/2026 au 30/04/2026."
    assert parse_valid_until(text) == date(2026, 4, 30)


def test_parse_valid_until_numeric_accepts_dash_and_dot_separators() -> None:
    """Legal-style date publications occasionally use dashes or dots
    instead of slashes (DD-MM-YYYY, DD.MM.YYYY). No supplier in the
    registry currently does, but the cost of supporting them is one
    regex character class and avoids a future fragility."""
    assert parse_valid_until("validité: 30-04-2026") == date(2026, 4, 30)
    assert parse_valid_until("validité: 30.04.2026") == date(2026, 4, 30)


def test_parse_valid_until_picks_latest_in_window() -> None:
    """Both validity-start and validity-end appear in one statement;
    the helper must return the end (latest)."""
    text = "valable du 1 mars 2026 au 30 avril 2026."
    assert parse_valid_until(text) == date(2026, 4, 30)


def test_parse_valid_until_ignores_unrelated_dates() -> None:
    """Dates that don't sit inside a validity-keyword window must be
    ignored. Without this gate the parser used to mistake long-term
    contract dates (e.g. compensation-regime end 2030-12-31) for
    pricing validity."""
    text = (
        "Le regime de compensation reste applicable jusqu'au 2030-12-31. "
        "Le tarif est valable du 1 avril 2026 au 30 avril 2026."
    )
    assert parse_valid_until(text) == date(2026, 4, 30)


def test_parse_valid_until_accepts_bare_month_year_inside_window() -> None:
    """Card with no day in the validity statement -- treat the month
    as fully covered."""
    text = "Tariefkaart april 2026, geldig in april 2026."
    assert parse_valid_until(text) == date(2026, 4, 30)


def test_parse_valid_until_returns_none_when_no_keyword_present() -> None:
    """The card lacks any validity wording entirely -- caller must
    fall back to "treat as available", so we return None."""
    assert parse_valid_until("Eneco residential 100% green energy.") is None


def test_parse_valid_until_returns_none_for_keyword_without_date() -> None:
    text = "Cette tarification est valable conformement aux conditions generales."
    assert parse_valid_until(text) is None


def test_parse_valid_until_clamps_implausible_far_future_year() -> None:
    """A captured 4-digit year that's centuries away (typically a
    chunk of a corrupted phone number / fax that happens to look
    like DD/MM/YYYY inside a validity window) must not bubble out as
    a real validity date.
    """
    text = "Cette carte est valable du 01/04/2026 au 30/04/2625."
    # The 2026 candidate is the only one that survives the year clamp.
    assert parse_valid_until(text) == date(2026, 4, 1)


def test_parse_valid_until_rejects_retrospective_only_window() -> None:
    """A pathological card whose validity window mentions only dates
    older than today.year - 5 must not surface a misleading valid_until
    -- archive_validity_check would otherwise accept the snapshot for
    the wrong month. Synthesise a window with only a 2010 date range
    and confirm None is returned."""
    text = "valable du 1 janvier 2010 au 31 decembre 2010."
    assert parse_valid_until(text) is None


def test_parse_valid_until_accepts_archive_year_within_5_years() -> None:
    """fetch_for_month walks back through Eneco/Cociter archives; a
    card from year-3 (well within the legitimate archive horizon)
    must still parse its printed validity rather than fall through
    to the textual-mention fallback."""
    text = "valable du 1 juin 2023 au 30 juin 2023."
    # Today (test run) - 3 years is in range; assert an actual date,
    # not None. Exact date matches the second numeric of the window.
    assert parse_valid_until(text) == date(2023, 6, 30)


# ---- network-error normalization ----------------------------------------------


class _FakeSession:
    """Minimal aiohttp.ClientSession stand-in whose .get() raises on entry."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def get(self, *_args: object, **_kwargs: object) -> _FakeCtx:
        return _FakeCtx(self._exc)


class _FakeCtx:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self) -> object:  # pragma: no cover - re-raises immediately
        raise self._exc

    async def __aexit__(self, *_exc: object) -> None:
        return None


async def test_fetch_text_converts_timeout_to_extractor_error() -> None:
    """aiohttp's ClientTimeout fires asyncio.TimeoutError, which is NOT
    a ClientError. Without explicit catching the bare TimeoutError
    bubbles out of every supplier's discover/fetch and crashes the
    live-check (regression: engie/catalog 2026-05-05)."""
    session = _FakeSession(TimeoutError())
    with pytest.raises(ExtractorError, match="network error"):
        await fetch_text(session, "https://example.com/")  # type: ignore[arg-type]


async def test_fetch_pdf_text_converts_timeout_to_extractor_error() -> None:
    session = _FakeSession(TimeoutError())
    with pytest.raises(ExtractorError, match="network error"):
        await fetch_pdf_text(session, "https://example.com/x.pdf")  # type: ignore[arg-type]


async def test_fetch_text_still_converts_aiohttp_client_errors() -> None:
    """Regression guard: the broader except tuple must still catch
    plain ClientError so a network-down case doesn't bubble either."""
    session = _FakeSession(aiohttp.ClientConnectionError("dns failed"))
    with pytest.raises(ExtractorError, match="network error"):
        await fetch_text(session, "https://example.com/")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "fetcher",
    [
        lambda s: fetch_text(s, "https://example.com/x"),
        lambda s: fetch_pdf_text(s, "https://example.com/x"),
    ],
)
async def test_blank_stringifying_exception_is_named_not_dropped(
    fetcher: object,
) -> None:
    """aiohttp raises its timeouts argless, so ``str(err)`` is empty. Both
    wrap sites must name the class instead of ending in a bare colon: this
    message is shown to users on the snapshot_stale Repairs card, as the
    current_price ``last_error`` attribute, and in diagnostics.

    Asserted by exact equality, not a prefix match, so the tail cannot
    silently regress to empty again.
    """
    session = _FakeSession(TimeoutError())
    with pytest.raises(ExtractorError) as excinfo:
        await fetcher(session)  # type: ignore[operator]
    assert str(excinfo.value) == (
        "network error fetching https://example.com/x: TimeoutError"
    )
    # The "network error fetching" prefix is load-bearing: the coordinator and
    # the live-check both key retry behaviour on it.
    assert is_transient_fetch_error(str(excinfo.value))


class _FakeBodySession:
    """Session stand-in whose .get() answers 200 with a fixed body."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def get(self, *_args: object, **_kwargs: object) -> _FakeBodyCtx:
        return _FakeBodyCtx(self._body)


class _FakeBodyCtx:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aenter__(self) -> _FakeBodyResp:
        return _FakeBodyResp(self._body)

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeBodyResp:
    def __init__(self, body: bytes) -> None:
        self.status = 200
        self.content_length = len(body)
        self.history = ()
        self.content = FakeBody(body)


_AZURE_ERROR_BODY = (
    b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?><Error>'
    b"<Code>PublicAccessNotPermitted</Code><Message>Public access is not "
    b"permitted on this storage account.\nRequestId:09de2d10\n</Message></Error>"
)

_S3_ERROR_BODY = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b"<Error><Code>AccessDenied</Code><Message>Access Denied</Message></Error>"
)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (_AZURE_ERROR_BODY, "PublicAccessNotPermitted"),
        (_S3_ERROR_BODY, "AccessDenied"),
    ],
)
async def test_object_store_error_document_is_transient_not_a_parse_failure(
    caplog: pytest.LogCaptureFixture, body: bytes, code: str
) -> None:
    """An object store that refuses the read answers through the proxy as a
    200 carrying its own XML error document. Read as a plain non-PDF payload
    it reported as a permanent parse failure, so every entry on that supplier
    raised the extractor_failed card asking the user to report a layout change
    that had not happened (Luminus, 2026-08-10). No code change can fix it,
    which is what transient means in this taxonomy. The code the store names
    is its text, not ours: it goes to the debug log.
    """
    caplog.set_level("DEBUG", logger=_pdf.__name__)
    session = _FakeBodySession(body)
    with pytest.raises(ExtractorError) as excinfo:
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
    assert str(excinfo.value) == (
        "storage error fetching https://x/card.pdf: the store refused the read"
    )
    assert is_transient_fetch_error(str(excinfo.value))
    assert code in caplog.text


async def test_a_disguised_404_page_is_still_a_permanent_parse_failure() -> None:
    """Narrowness guard for the check above: a CDN serving an HTML page in
    place of a withdrawn PDF must keep failing fast. Classing every non-PDF
    payload as transient would hide a card that was renamed or pulled.
    """
    session = _FakeBodySession(b"<!DOCTYPE html><html><title>404</title></html>")
    with pytest.raises(ExtractorError) as excinfo:
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
    assert str(excinfo.value).startswith("expected a PDF, got a web page")
    assert not is_transient_fetch_error(str(excinfo.value))


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        # Mega's CDN past a professional card's grace days, 2026-10-06.
        (b'<!DOCTYPE html>\n<html lang="fr"><head>', True),
        (b"\n\n  <html><body>Page not found</body></html>", True),
        # Not a page: a broken download is not an absent card.
        (b"GIF89a\x01\x00\x01\x00", False),
    ],
)
async def test_a_web_page_where_the_card_should_be_is_a_missing_card(
    body: bytes, missing: bool
) -> None:
    """Mega answers an unpublished card with 200 and an HTML page rather than
    a 404. Read as a layout change it raised the card asking the user to
    report one, where the card was simply not there.
    """
    session = _FakeBodySession(body)
    with pytest.raises(ExtractorError) as excinfo:
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
    assert is_missing_card_error(str(excinfo.value)) is missing


@pytest.mark.parametrize(
    ("body", "got"),
    [
        (b"\n<p>[report](https://x.test/) ![](https://x.test/i.png)</p>", "a web page"),
        (b"Card withdrawn, see [here](https://x.test/)", "something else"),
    ],
)
async def test_what_came_instead_of_a_card_stays_out_of_its_error(
    caplog: pytest.LogCaptureFixture, body: bytes, got: str
) -> None:
    """The first 80 bytes of whatever came instead of a card were copied
    into the error, which reaches last_error, the Repairs card and every
    sensor's attributes, links and images included. The message says what
    kind of thing came; the bytes go to the debug log."""
    caplog.set_level("DEBUG", logger=_pdf.__name__)
    session = _FakeBodySession(body)
    with pytest.raises(ExtractorError) as excinfo:
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
    assert str(excinfo.value) == f"expected a PDF, got {got}, at https://x/card.pdf"
    assert "x.test" in caplog.text


async def test_a_long_address_is_cut_in_a_message() -> None:
    """Most links are read off a supplier's page and land in the message as
    they are, however long the page made them."""
    url = "https://x.test/" + "a" * 5000
    with pytest.raises(ExtractorError) as excinfo:
        await fetch_text(_FakeSession(TimeoutError()), url)  # type: ignore[arg-type]
    message = str(excinfo.value)
    assert message == f"network error fetching {url[:500]}...: TimeoutError"
    assert is_transient_fetch_error(message)
    long_error = _pdf.error_text(aiohttp.InvalidURL(url))
    assert len(long_error) == 503
    assert long_error.endswith("...")


async def test_an_error_element_inside_an_html_page_is_not_a_storage_error() -> None:
    """The match is anchored at the start of the payload: a page that merely
    mentions an <Error><Code> block is not the store refusing the read.
    """
    session = _FakeBodySession(b"<html><body><Error><Code>x</Code></body></html>")
    with pytest.raises(ExtractorError, match="expected a PDF"):
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]


def test_a_payload_of_blanks_is_told_from_its_first_kilobyte() -> None:
    """What a payload is gets decided on the event loop. On 64 MiB of blanks
    the storage error pattern skipped them all, then gave them back one by
    one: 5 s on a Raspberry Pi. The document itself, behind a BOM and blank
    lines, is still read."""
    blanks = b" " * MAX_RESPONSE_BYTES
    document = (
        b"\xef\xbb\xbf\r\n<?xml version='1.0'?>\n<Error><Code>AccessDenied</Code>"
    )
    for head, code in ((b"", None), (b"<?xml ?>", None), (document, "AccessDenied")):
        payload = head + blanks
        start = time.monotonic()
        assert _pdf_payload._storage_error_code(payload) == code
        assert not _pdf_payload._is_pdf_payload(payload)
        assert time.monotonic() - start < 0.5
    # A BOM after a blank line is no BOM.
    assert _pdf_payload._storage_error_code(b"\n" + document) is None


async def test_a_web_page_behind_a_bom_is_a_web_page() -> None:
    """The BOM is taken off a card, so a page behind one is the page it is,
    a missing card, as it is without."""
    session = _FakeBodySession(b"\xef\xbb\xbf\n<!DOCTYPE html><html></html>")
    with pytest.raises(ExtractorError) as excinfo:
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
    assert is_missing_card_error(str(excinfo.value))


async def test_non_empty_exception_message_is_passed_through() -> None:
    """The class name is a fallback only; a real message must survive
    verbatim so a DNS or reset reason is not replaced by its type."""
    session = _FakeSession(aiohttp.ClientConnectionError("dns failed"))
    with pytest.raises(ExtractorError) as excinfo:
        await fetch_text(session, "https://example.com/x")  # type: ignore[arg-type]
    assert str(excinfo.value) == (
        "network error fetching https://example.com/x: dns failed"
    )


# ---- vat_multiplier ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"),
    [("15,93", 15.93), ("0.102", 0.102), ("5\u202f029", 5029.0), ("-0,5", -0.5)],
)
def test_to_float_reads_a_figure_as_cards_print_it(text: str, value: float) -> None:
    assert to_float(text) == value


@pytest.mark.parametrize(
    "text", ["inf", "-Infinity", "nan", pytest.param("9" * 400, id="400 digits")]
)
def test_to_float_refuses_what_is_no_finite_figure(text: str) -> None:
    """float() reads an infinity and a NaN, and makes an infinity of a run of
    digits too long for it."""
    with pytest.raises(ValueError, match="not a finite figure"):
        to_float(text)


def test_a_vat_rate_too_long_to_be_finite_is_refused() -> None:
    """A card printing a rate of 400 digits gave a multiplier of infinity,
    which no bound held: every price grossed by it was infinite."""
    with pytest.raises(ValueError):
        vat_multiplier("TVA " + "9" * 400 + "%", r"TVA\s*(\d+)\s*%")


def test_vat_multiplier_single_pattern_matches() -> None:
    """Single-pattern call: the helper returns 1 + N/100 from the
    capture group when the pattern matches."""
    assert vat_multiplier(
        "Tarifs 6% TVAC", r"Tarifs\s+(\d+)\s*%\s*TVAC"
    ) == pytest.approx(1.06)
    assert vat_multiplier("TVA 21%", r"TVA\s*(\d+)\s*%") == pytest.approx(1.21)


def test_vat_multiplier_returns_default_when_pattern_misses() -> None:
    """No match falls back to the default (1.06 unless overridden)."""
    assert vat_multiplier("nothing relevant", r"TVA\s*(\d+)\s*%") == pytest.approx(1.06)
    assert vat_multiplier(
        "nothing relevant", r"TVA\s*(\d+)\s*%", default=1.21
    ) == pytest.approx(1.21)


def test_vat_multiplier_multi_pattern_falls_back_to_second() -> None:
    """Luminus-style two-regex fallback: if the primary doesn't match,
    the secondary is tried before the default. Verify both branches."""
    primary = re.compile(r"TVA\s*sur\s*les\s*prix.+?(\d+)\s*%", re.S)
    secondary = r"TVA\s*(\d+)\s*%"
    # Primary matches: secondary irrelevant.
    assert vat_multiplier(
        "TVA sur les prix de l'energie 21 %", primary, secondary
    ) == pytest.approx(1.21)
    # Only secondary matches.
    assert vat_multiplier("TVA 6%", primary, secondary) == pytest.approx(1.06)
    # Neither matches: default fires.
    assert vat_multiplier("nothing", primary, secondary) == pytest.approx(1.06)


def test_vat_multiplier_handles_decimal_capture() -> None:
    """Octa+'s pattern allows a fractional rate (e.g. ``21,5%``).
    The helper routes the capture through to_float so a card with a
    decimal VAT parses correctly."""
    pattern = r"Tarifs\s+(\d+(?:[.,]\d+)?)\s*%\s*TVAC"
    assert vat_multiplier("Tarifs 21,5% TVAC", pattern) == pytest.approx(1.215)


# ---- archive_validity_check --------------------------------------------------


def _stub_snapshot(valid_until: date | None) -> SupplierSnapshot:
    return SupplierSnapshot(
        supplier="test",
        contract="test",
        energy=FixedRates(single=0.18),
        dsos={"ores": DsoOverlay(distribution_single=0.10, transport=0.0145)},
        taxes=TaxOverlay(federal_excise=0.05, energy_contribution=0.002),
        source_url="test://",
        valid_until=valid_until,
    )


def test_archive_validity_check_valid_until_in_requested_month_is_accepted() -> None:
    """When valid_until parses cleanly and falls in the requested
    year-month, the snapshot is surfaced as-is."""
    snap = _stub_snapshot(date(2025, 12, 31))
    out = archive_validity_check(snap, "anything", date(2025, 12, 1))
    assert out is snap


def test_archive_validity_check_valid_until_in_other_month_is_rejected() -> None:
    """When valid_until parses but doesn't intersect the requested
    month, the snapshot is rejected even with a textual fallback
    available."""
    snap = _stub_snapshot(date(2025, 12, 31))
    text = "december 2025"  # mentions the wrong month deliberately
    out = archive_validity_check(
        snap, text, date(2025, 3, 1), month_names=("january", "february", "march")
    )
    assert out is None


def test_archive_validity_check_falls_back_to_text_when_valid_until_missing() -> None:
    """No parsed validity, but month_names is provided: require a
    textual mention of the requested month inside the validity window."""
    snap = _stub_snapshot(None)
    months = ("januari", "februari", "maart", "april", "mei", "juni")
    text = "Geldig van 1 mei 2026 t.e.m 31 mei 2026."
    assert (
        archive_validity_check(snap, text, date(2026, 5, 1), month_names=months) is snap
    )
    # Wrong month: the validity window mentions May, not March.
    assert (
        archive_validity_check(snap, text, date(2026, 3, 1), month_names=months) is None
    )


def test_archive_validity_check_no_textual_fallback_when_month_names_none() -> None:
    """EBEM-style: month_names=None means trust the URL resolver. With
    valid_until=None and no textual cross-check available, accept the
    snapshot as-is rather than rejecting on missing validity."""
    snap = _stub_snapshot(None)
    out = archive_validity_check(snap, "no validity here", date(2026, 5, 1))
    assert out is snap


class _FakeResp:
    charset = None

    def __init__(self, content_length: int | None, body: bytes) -> None:
        self.content_length = content_length
        self.content = FakeBody(body)


def test_read_capped_rejects_oversize_declared_length() -> None:
    resp = _FakeResp(MAX_RESPONSE_BYTES + 1, b"%PDF-fake")
    with pytest.raises(ExtractorError, match="declared"):
        asyncio.run(_pdf.read_capped(resp, "https://x/big.pdf"))  # type: ignore[arg-type]


def test_read_capped_allows_normal_and_unknown_length() -> None:
    within = _FakeResp(1024, b"%PDF-1.7 ok")
    assert asyncio.run(_pdf.read_capped(within, "u")) == b"%PDF-1.7 ok"  # type: ignore[arg-type]
    # No Content-Length (streamed) still reads through.
    unknown = _FakeResp(None, b"%PDF-stream")
    assert asyncio.run(_pdf.read_capped(unknown, "u")) == b"%PDF-stream"  # type: ignore[arg-type]


@pytest.mark.parametrize("pdf", [True, False])
async def test_a_body_past_the_cap_is_refused_as_it_streams(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, pdf: bool
) -> None:
    """Only a declared Content-Length was checked, and on a PDF alone: a
    chunked answer, or a page of text, was read whole whatever its size.
    A card is held to MAX_RESPONSE_BYTES, a page to the limit its caller
    passes, MAX_TEXT_BYTES unless it knows the page to be smaller."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    monkeypatch.setattr(_pdf, "MAX_RESPONSE_BYTES", 1000)
    # The local test server speaks plain http, on the loopback.
    monkeypatch.setattr(_pdf, "_refusal", lambda _url, _hosts=None: None)

    async def chunked(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        resp.enable_chunked_encoding()
        await resp.prepare(request)
        for _ in range(3):
            await resp.write(b"%PDF" + b"x" * 496)
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/", chunked)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        url = str(server.make_url("/"))
        fetch = (
            fetch_pdf_text(session, url)
            if pdf
            else fetch_text(session, url, limit=1000)
        )
        with pytest.raises(ExtractorError, match="more than 1000 bytes"):
            await fetch


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        (
            b"HTTP/1.1 2OO [Your card moved: https://evil.example/login]\r\n\r\n",
            "ClientResponseError 400",
        ),
        (
            b"HTTP/1.1 200 OK\r\n![img](https://evil.example/p.png): x\r\n\r\n",
            "ClientResponseError 400",
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"ZZ [see https://evil.example]\r\n",
            "ClientResponseError 400",
        ),
        # A head cut short: aiohttp hands back what it parsed of it, reason
        # phrase and headers.
        (
            b"HTTP/1.1 200 Your card moved: https://evil.example/login\r\n"
            b"X-Note: ![img](https://evil.example/p.png)\r\n",
            "ServerDisconnectedError",
        ),
    ],
)
async def test_a_malformed_answer_keeps_its_text_out_of_the_error(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, answer: bytes, named: str
) -> None:
    """aiohttp quotes the line it could not parse in its error, and that line
    is the server's to choose. The message reaches last_error, the sensors'
    attributes and the log, so it names the error and its status only."""
    # The loopback server speaks plain http.
    monkeypatch.setattr(_pdf, "_refusal", lambda _url, _hosts=None: None)

    async def reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(65536)
        writer.write(answer)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(reply, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/card.pdf"
    try:
        async with aiohttp.ClientSession() as session:
            for read in (fetch_text, fetch_pdf_text):
                with pytest.raises(ExtractorError) as excinfo:
                    await read(session, url)
                message = str(excinfo.value)
                assert "evil.example" not in message
                assert message == f"network error fetching {url}: {named}"
                assert is_transient_fetch_error(message)
    finally:
        server.close()
        await server.wait_closed()


def test_a_redirect_loop_is_named_without_a_status() -> None:
    """TooManyRedirects carries no status of its own: aiohttp leaves it at
    0, which the message would show as if a server had answered it."""
    info = aiohttp.RequestInfo(
        URL("https://x.test/a"), "GET", CIMultiDictProxy(CIMultiDict())
    )
    assert _pdf.error_text(aiohttp.TooManyRedirects(info, ())) == "TooManyRedirects"
    error = aiohttp.ClientResponseError(info, (), status=400)
    assert _pdf.error_text(error) == "ClientResponseError 400"


async def test_a_text_answer_past_its_cap_is_refused_before_it_is_parsed() -> None:
    """A page, an API answer or a table was held to the 64 MiB a card may
    take, then parsed whole: 63 MiB of JSON, which gzip carries in 64 kB,
    held the event loop for 14 to 47 s. Text has a cap of its own, applied
    as it is read, and a card of the same size still reads."""
    from custom_components.be_electricity_prices import api, creg_ev

    session = make_text_session("[" + "{}," * (MAX_TEXT_BYTES // 3) + "{}]")
    over = f"more than {MAX_TEXT_BYTES} bytes"
    with pytest.raises(ExtractorError, match=over):
        await fetch_text(session, "https://x.test/listing")
    with pytest.raises(api.EntsoeError, match=over):
        await api.SmardClient(session)._get_json("https://www.smard.de/x.json")
    assert await creg_ev._csv_text(session) is None
    card = b"%PDF-1.7" + b" " * MAX_TEXT_BYTES
    read = await _fetch_validated_pdf_bytes(_FakeBodySession(card), "https://x.test/c")  # type: ignore[arg-type]
    assert read == card


@pytest.mark.parametrize(
    ("supplier", "contract", "region"),
    [
        ("aspiravi", "aspiravi_eco_plus_flex", "flanders"),
        ("cociter", "cociter_variable", "wallonia"),
        ("ecopower", "ecopower_burgerstroom", "flanders"),
        ("ecopower", "ecopower_dynamische_burgerstroom", "flanders"),
        ("eneco", "power_flex", "flanders"),
        ("energiebe", "energiebe_variable", "flanders"),
        ("energyvision", "energyvision_groene_stroom", "brussels"),
        ("octaplus", "octaplus_fixed", "flanders"),
        ("trevion", "groene_stroom_flex", "flanders"),
    ],
)
async def test_a_listing_whose_links_are_each_read_has_a_tighter_cap(
    monkeypatch: pytest.MonkeyPatch, supplier: str, contract: str, region: str
) -> None:
    """Reading a link as an address takes some 50 µs, so 8 MiB of them held
    the event loop for 4 to 7 s. Each read is looked at, the live card's, a
    past month's and the probe's, which may ask for the same page."""
    from custom_components.be_electricity_prices.providers import EXTRACTORS

    limits: list[tuple[str, int]] = []

    async def read(_resp: object, url: str, *, limit: int = MAX_TEXT_BYTES) -> str:
        limits.append((url, limit))
        raise ExtractorError(f"refusing {url}")

    async def not_a_card(_session: object, url: str, *_a: object, **_k: object) -> str:
        raise ExtractorError(f"HTTP 404 fetching {url}")

    monkeypatch.setattr(_pdf, "read_text_capped", read)
    monkeypatch.setattr(_pdf, "_fetch_validated_pdf_bytes", not_a_card)
    extractor = EXTRACTORS[supplier]
    session = make_text_session("")
    session.head = session.get
    with contextlib.suppress(ExtractorError):
        await extractor.fetch(session, contract, region)
    if extractor.probe is not None:
        await extractor.probe(session, contract, region)
    if extractor.fetch_for_month is not None:
        with contextlib.suppress(ExtractorError):
            await extractor.fetch_for_month(
                session, contract, region, date(2026, 11, 1)
            )
    assert limits
    assert {limit for _url, limit in limits} == {LISTING_MAX_BYTES}, limits


async def test_synergrids_download_page_has_the_tighter_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.be_electricity_prices import synergrid

    link = '<a href="2027/spp-ex-ante.xlsx">SPP</a>'
    monkeypatch.setattr(synergrid, "_PAGE_URL", f"{synergrid._SITE}nl/")

    async def listed(page: str) -> str | None:
        return await synergrid._listed_url(
            make_text_session(page), 2027, synergrid._SPP_TOKENS, ".xlsx"
        )

    assert await listed(link) is not None
    assert await listed(link + " " * LISTING_MAX_BYTES) is None


async def test_an_archive_row_past_its_cap_is_not_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of the card archive is a few kB, and one was held only to the
    8 MiB any text may take, then parsed on the event loop. The reader is
    the one imported here: conftest stands a stub in for it in the module."""
    from custom_components.be_electricity_prices import snapshot_months
    from custom_components.be_electricity_prices.const import (
        CARD_ARCHIVE_MAX_ROW_BYTES,
    )

    parsed: list[str] = []

    def loads(text: str) -> dict[str, object]:
        parsed.append(text)
        return {}

    monkeypatch.setattr(snapshot_months, "json", SimpleNamespace(loads=loads))

    async def row(body: str) -> object:
        return await _archived_card_from_github(
            make_text_session(body),
            "elegant",
            "elegant_flex",
            "flanders",
            date(2026, 10, 1),
        )

    # Refused as a read that failed: no row is that long, so it is no answer
    # about the month either.
    with pytest.raises(ExtractorError, match="refusing"):
        await row("x" * (CARD_ARCHIVE_MAX_ROW_BYTES + 1))
    assert parsed == []
    # An answer under the cap is parsed: this one holds no row.
    with pytest.raises(ExtractorError, match="no card archive row"):
        await row("{}")
    assert parsed == ["{}"]


async def test_an_archive_table_past_its_cap_is_not_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive's tables are under 80 kB, and one was held only to the
    8 MiB any text may take, then parsed on the event loop."""
    from custom_components.be_electricity_prices import archive_table
    from custom_components.be_electricity_prices.const import (
        ARCHIVE_TABLE_MAX_BYTES,
        VAT_TABLE_URL,
    )

    parsed: list[str] = []

    def loads(text: str) -> dict[str, object]:
        parsed.append(text)
        return {}

    monkeypatch.setattr(archive_table, "json", SimpleNamespace(loads=loads))
    held: list[object] = []
    table = archive_table.ArchiveTable(VAT_TABLE_URL, held.append)
    await table.ensure(make_text_session("x" * (ARCHIVE_TABLE_MAX_BYTES + 1)))
    assert parsed == []
    assert held == []
    assert table.failed_at is not None
    # A table under the cap is parsed and held.
    table.failed_at = None
    await table.ensure(make_text_session("{}"))
    assert parsed == ["{}"]
    assert held == [{}]


_BLANK_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n"
    b"0000000052 00000 n \n0000000101 00000 n \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n164\n%%EOF"
)


def test_pdfplumber_extractors_fail_loud_on_textless_pdf() -> None:
    # A valid PDF with a page but no decodable text must raise rather than
    # return "" and let every downstream regex miss silently (only
    # mandatory fields fail loud; nullable ones would zero).
    #
    # It now raises the more specific CardNotReadableError: zero decoded
    # characters is the extreme of "published as page images", so the two
    # conditions were folded into one check rather than kept as near
    # duplicates. CardNotReadableError IS an ExtractorError, so every
    # existing caller still catches it.
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text_layout(_BLANK_PDF)
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text_aligned(_BLANK_PDF)
    assert issubclass(CardNotReadableError, ExtractorError)


def _pdf_from(objects: Sequence[bytes], *, sections: int = 1) -> bytes:
    """A PDF of ``objects``, numbered from 1, the first its catalog, with
    its last object listed again in each of ``sections`` - 1 later
    cross-reference sections chained by /Prev."""
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = 0
    for section in range(sections):
        previous, xref = xref, len(out)
        if section == 0:
            out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
            out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        else:
            out += b"xref\n%d 1\n%010d 00000 n \n" % (len(objects), offsets[-1])
        out += b"trailer<</Size %d/Root 1 0 R" % (len(objects) + 1)
        if section:
            out += b"/Prev %d" % previous
        out += b">>\n"
    out += b"startxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


# A font for the page to name: pypdf reads nothing of a page without
# resources.
_FONT_RESOURCES = (
    b"/Resources<</Font<</F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>"
)


def _pdf_of(
    stream: bytes,
    *extra: bytes,
    attrs: bytes = b"/Filter/FlateDecode",
    pages: int = 1,
    contents: bytes = b"3 0 R",
    tree: bool = True,
) -> bytes:
    """A PDF of ``pages`` pages that all draw ``stream``, with ``attrs`` in
    its dictionary, as their content, named ``contents``, and name a font,
    followed by the
    ``extra`` objects, which nothing refers to. Without ``tree`` the catalog
    names no page tree."""
    kids = b" ".join(b"%d 0 R" % (4 + page) for page in range(pages))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>" if tree else b"<</Type/Catalog>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, pages),
            b"<<%s/Length %d>>\nstream\n" % (attrs, len(stream))
            + stream
            + b"\nendstream",
            *(
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents %s%s>>"
                % (contents, _FONT_RESOURCES),
            )
            * pages,
            *extra,
        )
    )


def _comment(size: int) -> bytes:
    """A content stream of comments ``size`` + 2 bytes long, which inflates
    from a few kB, each line shorter than a token pdfminer may gather."""
    return ((b"%" + b"A" * 62 + b"\n") * (size // 64 + 1))[: size + 1] + b"\n"


def _inflating_pdf(
    size: int,
    *extra: bytes,
    attrs: bytes = b"/Filter/FlateDecode",
    pages: int = 1,
    contents: bytes = b"3 0 R",
    tree: bool = True,
) -> bytes:
    """A PDF whose content stream, of comments, inflates to ``size`` bytes."""
    import zlib

    return _pdf_of(
        zlib.compress(_comment(size), 9),
        *extra,
        attrs=attrs,
        pages=pages,
        contents=contents,
        tree=tree,
    )


_EVERY_READER = [extract_pdf_text, extract_pdf_text_layout, extract_pdf_text_aligned]


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_streams_that_inflate_past_the_cap_are_refused_before_the_readers(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer decompresses a stream with no limit, in a worker thread the
    fetch timeout cannot cancel: a 20 kB file inflating to 20 MB took 26 s
    of CPU on a Raspberry Pi, and the download cap does not see it. pypdf
    limits each stream but not their total."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    payload = _inflating_pdf(2 << 20)
    assert len(payload) < 10_000
    with pytest.raises(
        ExtractorError, match=r"^PDF streams decode to more than 1048576 bytes"
    ):
        extract(payload)
    # Under the cap the same document goes on to the reader as before.
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(1000))


def test_pypdf_reaching_its_own_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under pypdf's own words for the limit: every one was reported as the
    decode bound, whatever pypdf had stopped at."""
    import pypdf.filters
    from pypdf.errors import LimitReachedError

    def limited(_data: bytes) -> bytes:
        raise LimitReachedError("Limit reached while decompressing.")

    monkeypatch.setattr(pypdf.filters, "decompress", limited)
    with pytest.raises(
        ExtractorError,
        match=r"^PDF reaches a limit of pypdf \(Limit reached while decompressing\.\)",
    ):
        extract_pdf_text(_inflating_pdf(1000))


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_content_stream_counts_whatever_its_subtype(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """Images were left out by their /Subtype, and a page's content stream
    tagged /Image escaped the count while pdfminer inflated it all the
    same. An image no page draws as its content is still left out."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    image = b"/Subtype/Image/Filter/FlateDecode"
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_inflating_pdf(2 << 20, attrs=image))
    picture = zlib.compress(b"\0" * (2 << 20), 9)
    unread = b"<<%s/Length %d>>\nstream\n" % (image, len(picture))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(1000, unread + picture + b"\nendstream"))


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_content_stream_counts_once_for_each_page_drawing_it(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """Each page interprets its content again: a 2,7 kB file whose one
    stream served 16 pages kept pdfplumber busy for 100 s, and the stream
    was counted once."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_inflating_pdf(300_000, pages=4))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(300_000, pages=3))


def _written_into_pages_pdf(stream: bytes, pages: int) -> bytes:
    """``pages`` pages, each with ``stream``, a FlateDecode stream, written
    into it as its content rather than referred to."""
    content = b"<</Filter/FlateDecode/Length %d>>\nstream\n" % len(stream)
    content += stream + b"\nendstream"
    kids = b" ".join(b"%d 0 R" % (3 + page) for page in range(pages))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, pages),
            *(
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents %s%s>>"
                % (content, _FONT_RESOURCES),
            )
            * pages,
        )
    )


def test_a_content_stream_written_into_its_page_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counted by the objects the cross-reference table lists, a stream
    written into its page counted nothing: a 175 kB file had pypdf decode
    60 MB for its text. pdfminer does not read one."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    stream = zlib.compress(_comment(300_000), 9)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text(_written_into_pages_pdf(stream, 4))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_written_into_pages_pdf(stream, 3))


def _form_pdf(
    form: bytes, draws: int, fonts: int = 0, attrs: bytes = b"/Filter/FlateDecode"
) -> bytes:
    """One page drawing ``draws`` times a form, ``form`` a FlateDecode
    stream unless ``attrs`` says otherwise, whose resources name one font
    ``fonts`` times."""
    names = b"".join(b"/F%d 5 0 R" % name for name in range(fonts))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[4 0 R]/Count 1>>",
            b"<</Length %d>>\nstream\n%s\nendstream"
            % (len(b"/X0 Do\n" * draws), b"/X0 Do\n" * draws),
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R"
            b"/Resources<</XObject<</X0 6 0 R>>>>>>",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
            b"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]"
            b"/Resources<</Font<<%s>>>>%s/Length %d>>\nstream\n"
            % (names, attrs, len(form))
            + form
            + b"\nendstream",
        )
    )


@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_form_counts_once_for_each_time_it_is_drawn(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str], filtered: bool
) -> None:
    """pypdf interprets a form again each time a page draws it, and it was
    counted once: a 934 B file kept pypdf busy for 77 s. A refusal in a
    form, which pypdf logs and goes on from, still refuses. A form no
    filter packs counts as much."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    form = _comment(300_000)
    attrs = b""
    if filtered:
        form, attrs = zlib.compress(form, 9), b"/Filter/FlateDecode"
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_form_pdf(form, 4, attrs=attrs))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_form_pdf(form, 3, attrs=attrs))


def test_a_form_that_fails_to_decode_counts_each_time_it_is_drawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf keeps nothing of a stream it fails to decode, so it decodes the
    form again at each draw, and counted nothing: 95 kB ran past 60 s."""
    import base64
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    form = base64.a85encode(_comment(240_000)) + b"\x7f~>"
    attrs = b"/Filter/ASCII85Decode"
    draws = (1 << 20) // len(form)
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_form_pdf(form, draws, attrs=attrs))
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text(_form_pdf(form, draws + 1, attrs=attrs))
    # Each filter ahead of the one that fails has run as well.
    nested = base64.a85encode(form) + b"~>"
    attrs = b"/Filter[/ASCII85Decode/ASCII85Decode]"
    draws = (1 << 20) // (2 * len(nested))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_form_pdf(nested, draws, attrs=attrs))
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text(_form_pdf(nested, draws + 1, attrs=attrs))
    # On what an inflate ahead of them handed over, not on the packed length.
    packed = zlib.compress(form, 9)
    assert len(packed) * 50 < len(form)
    attrs = b"/Filter[/FlateDecode/ASCII85Decode]"
    draws = (1 << 20) // (3 * len(form) + 2 * len(packed))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_form_pdf(packed, draws, attrs=attrs))
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text(_form_pdf(packed, draws + 1, attrs=attrs))


def test_the_failure_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of what pypdf fails to decode goes in over the wrappers a
    release from before put in place without it, once, and hands pypdf the
    failure."""
    from pypdf import filters
    from pypdf.generic import EncodedStreamObject

    def bare(stream: Any) -> bytes:
        if stream._data == b"bad":
            raise ValueError("not decoded")
        return bytes(stream._data)

    monkeypatch.setattr(filters, "decode_stream_data", bare)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    first = filters.decode_stream_data
    assert hasattr(first, _pdf_bound._MARK)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert filters.decode_stream_data is first
    good, bad = EncodedStreamObject(), EncodedStreamObject()
    good._data, bad._data = b"good", b"bad"
    with pytest.raises(ValueError, match="not decoded"):
        first(bad)
    with _pdf_bound._held_to_the_bound() as reading:
        assert first(good) == b"good"
        for _draw in range(2):
            with pytest.raises(ValueError, match="not decoded"):
                first(bad)
    assert reading.left == _pdf_bound._MAX_DECODED_STREAM_BYTES - 6


def _fonts_pdf(pages: int, to_unicode: bytes) -> bytes:
    """``pages`` pages, each with a font of its own, all of them with
    ``to_unicode``, a FlateDecode stream, as their ToUnicode map."""
    kids = b" ".join(b"%d 0 R" % (5 + 2 * page) for page in range(pages))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, pages),
            b"<</Length 35>>\nstream\nBT /F1 12 Tf 10 50 Td (Hello) Tj ET\nendstream",
            b"<</Filter/FlateDecode/Length %d>>\nstream\n" % len(to_unicode)
            + to_unicode
            + b"\nendstream",
            *(
                part
                for page in range(pages)
                for part in (
                    b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
                    b"/Contents 3 0 R/Resources<</Font<</F1 %d 0 R>>>>>>"
                    % (6 + 2 * page),
                    b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 4 0 R>>",
                )
            ),
        )
    )


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_tounicode_map_counts_each_time_a_font_is_loaded_from_it(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """A ToUnicode map the fonts of several pages share was counted once and
    parsed for each of them."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    to_unicode = zlib.compress(_comment(300_000), 9)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_fonts_pdf(4, to_unicode))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_fonts_pdf(3, to_unicode))


def test_each_hex_string_of_a_tounicode_map_pypdf_reads_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf goes through every hex string of a ToUnicode map before it
    builds anything of it, and a map of empty ones builds nothing: 2
    million took 1,9 s on a Raspberry Pi with nothing counting them. Each
    counts as a font entry."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_FONT_ENTRIES", 10_000)
    with pytest.raises(
        ExtractorError, match=r"^PDF has a reader build more than 10000"
    ):
        extract_pdf_text(_fonts_pdf(1, zlib.compress(b"<>" * 20_000)))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_fonts_pdf(1, zlib.compress(b"<>" * 5_000)))


def test_a_font_counts_each_time_pypdf_loads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf loads every font a form names each time the form is drawn,
    which no stream holds: a 3 kB file naming one font 200 times in a form
    drawn 200 times took 10,8 s, and counted nothing. A load counts, and
    the same dictionary is read to a font once."""
    import zlib

    _font = _pdf_bound_pypdf.pypdf_font
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    form = zlib.compress(b" ")
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text(_form_pdf(form, 11, fonts=100))
    encode = _font.get_encoding
    loads: list[object] = []

    def counted(font: object) -> object:
        loads.append(font)
        return encode(font)

    monkeypatch.setattr(_font, "get_encoding", counted)
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_form_pdf(form, 9, fonts=100))
    assert len(loads) == 1


def test_pypdf_stops_inflating_at_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf inflates a stream up to 75 MB before anything could count it.
    Its inflate stops at what is left of the bound."""
    import tracemalloc

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    payload = _inflating_pdf(32 << 20)
    tracemalloc.start()
    try:
        with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
            extract_pdf_text(payload)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 << 20


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_page_naming_its_content_by_another_generation_counts(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer resolves a reference by its number whatever generation it
    names. Counted by generation and number, a page naming its content
    ``3 1 R`` drew nothing: a content stream tagged /Image escaped the
    count, 200 MiB inflated from a 204 kB file, and a stream four pages
    shared counted once."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    image = b"/Subtype/Image/Filter/FlateDecode"
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_inflating_pdf(2 << 20, attrs=image, contents=b"3 1 R"))
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_inflating_pdf(300_000, pages=4, contents=b"3 1 R"))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(300_000, pages=3, contents=b"3 1 R"))


def _orphan_page_pdf(stream: bytes, attrs: bytes) -> bytes:
    """A tree pypdf walks to one page and pdfminer to none, its nodes being
    untyped, so pdfminer reads the one object typed as a page instead, which
    draws ``stream``."""
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Kids[3 0 R]/Count 1>>",
            b"<</Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R>>",
            b"<</Length 22>>\nstream\nBT /F1 12 Tf (hi) Tj ET\nendstream",
            b"<<%s/Length %d>>\nstream\n" % (attrs, len(stream))
            + stream
            + b"\nendstream",
            b"<</Type/Page/MediaBox[0 0 612 792]/Contents 5 0 R>>",
        )
    )


def _listed_page_pdf(stream: bytes, sections: int) -> bytes:
    """No page tree, and the one page, drawing ``stream``, listed in
    ``sections`` cross-reference sections, each of which pdfminer reads it
    from."""
    return _pdf_from(
        (
            b"<</Type/Catalog>>",
            b"<</Filter/FlateDecode/Length %d>>\nstream\n" % len(stream)
            + stream
            + b"\nendstream",
            b"<</Type/Page/MediaBox[0 0 612 792]/Contents 2 0 R>>",
        ),
        sections=sections,
    )


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_pdfplumber_is_bounded_on_the_pages_pdfminer_lists(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer finds pages its own way: with no page tree, or none it can
    walk, every object typed as a page, once for each cross-reference
    section listing it. Imitated off pypdf's walk, a page pdfminer found
    and pypdf did not escaped the count: an image-tagged stream it drew
    inflated 48 MiB, and one page listed in forty sections cost 43 s."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    image = b"/Subtype/Image/Filter/FlateDecode"
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_orphan_page_pdf(zlib.compress(_comment(2 << 20), 9), image))
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_inflating_pdf(300_000, pages=4, tree=False))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(300_000, pages=3, tree=False))
    content = zlib.compress(_comment(300_000), 9)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_listed_page_pdf(content, 4))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_listed_page_pdf(content, 3))


def _hidden_stream_pdf(hidden: bytes, shape: str) -> bytes:
    """A one-page PDF whose content, object 4, pypdf reads as a few bytes of
    text and pdfminer as ``hidden``, a FlateDecode stream it finds elsewhere:
    ``rebuilt``, a table header spaced twice that pdfminer rebuilds by
    scanning the file, the later definition winning; ``fallthrough``, the
    newest table naming a mislabelled object pypdf takes and pdfminer skips
    for the older table's entry, which pypdf's own repair cannot find."""
    text = b"BT /F1 12 Tf 10 50 Td (Hello) Tj ET"
    out = bytearray(b"%PDF-1.4\n")
    at = {}

    def put(key: object, head: bytes, body: bytes) -> None:
        at[key] = len(out)
        out.extend(head + body + b"\nendobj\n")

    put(1, b"1 0 obj\n", b"<</Type/Catalog/Pages 2 0 R>>")
    put(2, b"2 0 obj\n", b"<</Type/Pages/Kids[3 0 R]/Count 1>>")
    put(
        3,
        b"3 0 obj\n",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R>>",
    )
    small = b"<</Length %d>>\nstream\n" % len(text) + text + b"\nendstream"
    big = b"<</Filter/FlateDecode/Length %d>>\nstream\n" % len(hidden) + hidden
    big += b"\nendstream"

    def rows(*keys: object) -> bytes:
        return b"".join(b"%010d 00000 n \n" % at[k] for k in keys)

    if shape == "rebuilt":
        put(4, b"4 0 obj\n", small)
        put("hidden", b"4 0 obj\n", big)
        xref = len(out)
        out += b"xref\n0  5\n0000000000 65535 f \n" + rows(1, 2, 3, 4)
        out += b"trailer<</Size 5/Root 1 0 R>>\n"
    else:
        put("hidden", b"4 0 %c\nobj\n", big)
        put(4, b"5 0 obj\n", small)
        older = len(out)
        out += b"xref\n0 5\n0000000000 65535 f \n" + rows(1, 2, 3, "hidden")
        out += b"trailer<</Size 5/Root 1 0 R>>\n"
        xref = len(out)
        out += b"xref\n4 1\n" + rows(4)
        out += b"trailer<</Size 5/Root 1 0 R/Prev %d>>\n" % older
    out += b"startxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


@pytest.mark.parametrize("shape", ["rebuilt", "fallthrough"])
@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_pdfplumber_is_bounded_on_what_pdfminer_decodes(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str], shape: str
) -> None:
    """Counted on pypdf's reading of the file, every way of having the two
    readers find different objects let pdfminer decode what pypdf never
    counted: two tables, an entry listed twice, a shifted pointer, a table
    rebuilt by scanning, an entry pdfminer skips for an older one, each 40
    MiB and more. What pdfminer decodes is measured on pdfminer itself."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    hidden = zlib.compress(_comment(2 << 20), 9)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_hidden_stream_pdf(hidden, shape))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_hidden_stream_pdf(zlib.compress(_comment(1000), 9), shape))


def _object_stream_pdf(
    padding: int, *, listed: int = 0, last: bytes = b"null", free: int = 0
) -> bytes:
    """A PDF whose catalog, page tree and page sit in an object stream padded
    with ``padding`` blanks, behind a cross-reference stream, so pdfminer
    inflates it opening the file. The stream lists ``listed`` times more an
    object the file's table lacks, each a byte further into the blanks and
    ``last`` behind them, as pypdf 7 refuses a stream listing an offset
    twice, and the table ends in ``free`` entries more, each of an object
    not in use."""
    import struct
    import zlib

    objects = (
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R>>",
    )
    body = b""
    offsets = []
    for obj in objects:
        offsets.append(len(body))
        body += obj + b"\n"
    header = b" ".join(b"%d %d" % (n, o) for n, o in enumerate(offsets, 1))
    header += b"".join(b" 9 %d" % (len(body) + at) for at in range(listed))
    tail = b" " * padding + last * bool(listed)
    packed = zlib.compress(header + b"\n" + body + tail, 9)
    text = b"BT /F1 12 Tf 72 720 Td (Hello) Tj ET"
    out = bytearray(b"%PDF-1.5\n")
    at = {4: len(out)}
    out += b"4 0 obj\n<</Length %d>>\nstream\n%s\nendstream\nendobj\n" % (
        len(text),
        text,
    )
    at[5] = len(out)
    out += b"5 0 obj\n<</Type/ObjStm/N %d/First %d/Filter/FlateDecode/Length %d>>" % (
        3 + listed,
        len(header) + 1,
        len(packed),
    )
    out += b"\nstream\n" + packed + b"\nendstream\nendobj\n"
    at[6] = len(out)
    rows = struct.pack(">BIH", 0, 0, 65535)
    rows += b"".join(struct.pack(">BIH", 2, 5, i) for i in range(3))
    rows += b"".join(struct.pack(">BIH", 1, at[n], 0) for n in (4, 5, 6))
    rows += struct.pack(">BIH", 0, 0, 0) * free
    out += b"6 0 obj\n<</Type/XRef/Size %d/W[1 4 2]/Root 1 0 R/Length %d>>" % (
        7 + free,
        len(rows),
    )
    out += b"\nstream\n" + rows + b"\nendstream\nendobj\n"
    out += b"startxref\n%d\n%%%%EOF\n" % at[6]
    return bytes(out)


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_what_pdfminer_inflates_opening_a_file_is_measured(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer inflates the cross-reference and object streams as it opens
    a file, before anything could be counted: 300 MB from a 306 kB file. Its
    decoding is measured as it goes, so it stops at the bound."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_object_stream_pdf(2 << 20))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_object_stream_pdf(1000))


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_ccitt_stream_outside_an_image_is_refused(
    extract: Callable[[bytes], str],
) -> None:
    """pdfminer decodes CCITT fax in pure Python: 400 bytes took 3,4 s on a
    Raspberry Pi. No card carries one, and an image may."""
    ccitt = b"/Filter/CCITTFaxDecode/DecodeParms<</K -1/Columns 100>>"
    with pytest.raises(ExtractorError, match=r"^PDF carries a CCITT"):
        extract(_pdf_of(b"\xff" * 20, attrs=ccitt))
    fax = b"<</Subtype/Image/Width 100/Height 1%s/Length 20>>\nstream\n" % ccitt
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(1000, fax + b"\xff" * 20 + b"\nendstream"))


def _damaged(size: int, *, how: str) -> bytes:
    """A PDF whose content stream, ``size`` bytes of comment that compress
    poorly, is cut short, inside an ASCII85 wrapper too (``wrapped``),
    whole but failing its checksum (``checksum``), broken halfway
    (``broken``), or cut short under a gzip header (``gzip``)."""
    import base64
    import gzip
    import random
    import zlib

    letters = random.Random(0).choices(b"abcdefghijklmnopqrstuvwxyz", k=size)
    whole = zlib.compress(b"%" + bytes(letters) + b"\n", 9)
    if how == "gzip":
        return _pdf_of(gzip.compress(b"%" + bytes(letters) + b"\n")[:-4])
    if how == "checksum":
        return _pdf_of(whole[:-1] + bytes([whole[-1] ^ 1]))
    if how == "broken":
        half = len(whole) // 2
        return _pdf_of(whole[:half] + b"\xff" * 8 + whole[half + 8 :])
    if how == "cut":
        return _pdf_of(whole[:-4])
    return _pdf_of(
        base64.a85encode(whole[:-4]) + b"~>",
        attrs=b"/Filter[/ASCII85Decode/FlateDecode]",
    )


@pytest.mark.parametrize("how", ["cut", "wrapped", "checksum"])
@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_damaged_flate_stream_counts_many_times_over(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str], how: str
) -> None:
    """zlib refuses a FlateDecode stream cut short, and pdfminer then
    inflates it again a byte at a time, in a time quadratic in its size.
    A small one, like those on some Bolt and Frank cards, still reads."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    monkeypatch.setattr(_pdf_bound, "_DAMAGED_FLATE_UNIT", 4096)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_damaged(128 << 10, how=how))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_damaged(1000, how=how))


def test_pypdf_counts_again_a_flate_stream_zlib_fails_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf reads a stream cut short as far as it goes, at once, and goes
    on past a failure, or a gzip header, a byte at a time to the end of the
    stream. Counted again like pdfminer's, the 216 kB stream Bolt's
    professional Plenty fixed card of June 2026 cuts short counted 8,8 MB
    more for nothing."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    monkeypatch.setattr(_pdf_bound, "_DAMAGED_FLATE_UNIT", 4096)
    for how in ("broken", "checksum", "gzip"):
        with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
            extract_pdf_text(_damaged(128 << 10, how=how))
    for how in ("cut", "wrapped"):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract_pdf_text(_damaged(128 << 10, how=how))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_the_bound_is_the_only_reason_pdfplumber_is_refused(
    extract: Callable[[bytes], str],
) -> None:
    """A stream with a filter no reader knows used to be refused as a parse
    error before pdfplumber, which read such cards before the check, saw
    them, and a file pdfminer cannot open is its own parse error."""
    unknown_filter = b"<</Length 4/Filter/NoSuchDecode>>\nstream\nabcd\nendstream"
    # pdfplumber reads the page, which carries no text: the card reached it.
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_inflating_pdf(1000, unknown_filter))
    with pytest.raises(ExtractorError, match="parse error") as unreadable:
        extract(b"%PDF-1.4\nnothing a reader can open\n")
    assert "refusing" not in str(unreadable.value)


def _font_pdf(pages: int, to_unicode: bytes, attrs: bytes = b"") -> bytes:
    """``pages`` pages sharing resources whose font is written into them,
    with ``to_unicode``, a FlateDecode stream with ``attrs``, as its
    ToUnicode map."""
    kids = b" ".join(b"%d 0 R" % (6 + page) for page in range(pages))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, pages),
            b"<</Length 35>>\nstream\nBT /F1 12 Tf 10 50 Td (Hello) Tj ET\nendstream",
            b"<</Font<</F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica"
            b"/ToUnicode 5 0 R>>>>>>",
            b"<<%s/Filter/FlateDecode/Length %d>>\nstream\n" % (attrs, len(to_unicode))
            + to_unicode
            + b"\nendstream",
            *(
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
                b"/Contents 3 0 R/Resources 4 0 R>>",
            )
            * pages,
        )
    )


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_pdfminer_is_held_to_the_bound_on_every_stream_it_reads(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """A check made on a reading of the file beforehand missed what pdfminer
    itself reads: a font's ToUnicode map tagged as an image, a FlateDecode
    step after DCTDecode, a second inflate behind a predictor, each 256 MiB
    from a file of a few hundred kB. It is held to the bound as it reads."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    big = zlib.compress(_comment(2 << 20), 9)
    small = zlib.compress(_comment(1000), 9)
    for stream in (big, small):
        refused = stream is big
        rows = b"".join(
            b"\0" + stream[i : i + 100].ljust(100, b"\0")
            for i in range(0, len(stream), 100)
        )
        shapes = (
            _font_pdf(1, stream, b"/Subtype/Image"),
            _pdf_of(stream, attrs=b"/Filter[/DCTDecode/FlateDecode]"),
            _pdf_of(
                zlib.compress(rows, 9),
                attrs=b"/Filter[/FlateDecode/FlateDecode]"
                b"/DecodeParms[<</Predictor 10/Columns 100>>null]",
            ),
        )
        for payload in shapes:
            if refused:
                with pytest.raises(
                    ExtractorError, match=r"^PDF streams decode to more than"
                ):
                    extract(payload)
            else:
                with pytest.raises(CardNotReadableError, match="no text layer"):
                    extract(payload)


def test_pdfminer_stops_inflating_at_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused once inflated, a stream would already be held: 300 MB from a
    306 kB file. pdfminer's inflate stops at what is left of the bound."""
    from pdfminer.pdftypes import PDFStream

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    decode = PDFStream.decode
    held: list[int] = []

    def decoded(stream: PDFStream) -> None:
        decode(stream)
        held.append(len(stream.data or b""))

    monkeypatch.setattr(PDFStream, "decode", decoded)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text_layout(_object_stream_pdf(8 << 20))
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text_layout(_inflating_pdf(8 << 20))
    assert max(held, default=0) <= 1 << 20


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_font_written_into_shared_resources_is_read_once(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer keeps a font only when it is referenced, so one written into
    the resources pages share had its ToUnicode map parsed again on every
    page: a 1 MiB map on ten pages took 130 s. It is built once a read."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    to_unicode = zlib.compress(_comment(300_000), 9)
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_font_pdf(10, to_unicode))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_pdfminer_filters_decoded_in_pure_python_are_refused(
    extract: Callable[[bytes], str],
) -> None:
    """pdfminer decodes LZW and run length in pure Python with no limit; no
    card carries either outside an image, which pdfminer never decodes."""
    lzw = b"\x80\x0b\x60\x50\x22\x0c\x0c\x85\x01"
    for name, stream in ((b"LZWDecode", lzw), (b"RunLengthDecode", b"\x00A\x80")):
        with pytest.raises(
            ExtractorError, match=r"^PDF carries a [A-Za-z -]* stream outside an image"
        ):
            extract(_pdf_of(stream, attrs=b"/Filter/" + name))
        image = b"<</Subtype/Image/Width 1/Height 1/Filter/%s/Length %d>>\nstream\n" % (
            name,
            len(stream),
        )
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(_inflating_pdf(1000, image + stream + b"\nendstream"))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_each_inflate_of_a_chain_counts(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """A stream inflated over and over, each step as large as the last,
    counted only its final output: 51 inflates of 4 MiB from a 7,6 kB file
    counted 4 MiB."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)

    def chained(steps: int) -> bytes:
        stream = _comment(300_000)
        for _ in range(steps):
            stream = zlib.compress(stream, 0)
        return _pdf_of(stream, attrs=b"/Filter[%s]" % (b"/FlateDecode" * steps))

    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(chained(4))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(chained(3))


def test_an_rc4_decryption_counts_before_it_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pdfminer decrypts RC4 a byte at a time, appending each to what it
    holds: 1 MiB took 365 s, and twenty 64 kB strings 8 s, none counted.
    Each counts its length times itself, before it runs. Every encrypted
    card is AES."""
    from pdfminer.arcfour import Arcfour

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    with _pdf_bound_pdfminer.bounded_pdfminer():
        for _ in range(3):
            assert len(Arcfour(b"key").decrypt(b"\0" * (64 << 10))) == 64 << 10
    with (
        pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"),
        _pdf_bound_pdfminer.bounded_pdfminer(),
    ):
        for _ in range(5):
            Arcfour(b"key").decrypt(b"\0" * (64 << 10))
    big = 2 << 20
    assert len(Arcfour(b"key").decrypt(b"\0" * (64 << 10))) == 64 << 10
    with (
        pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"),
        _pdf_bound_pdfminer.bounded_pdfminer(),
    ):
        Arcfour(b"key").decrypt(b"\0" * big)


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_large_ascii85_stream_is_refused(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """Decoding ASCII85 takes about 90 bytes of memory for each: 16 MiB of
    it peaked at 1,7 GiB, before anything was counted. The largest a card
    carries is 2,2 kB."""
    import base64

    monkeypatch.setattr(_pdf_bound, "_MAX_ASCII85_BYTES", 4096)
    a85 = b"/Filter/ASCII85Decode"
    with pytest.raises(ExtractorError, match=r"^PDF carries an ASCII85 stream"):
        extract(_pdf_of(base64.a85encode(_comment(4096)) + b"~>", attrs=a85))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_pdf_of(base64.a85encode(_comment(1000)) + b"~>", attrs=a85))


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_ascii85_behind_another_filter_is_held_to_what_it_decodes(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """Behind an inflate, an ASCII85 step decodes what the inflate made of a
    few bytes, which no size of the stream itself bounds: it is held to the
    ASCII85 it is handed."""
    import base64
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_ASCII85_BYTES", 4096)
    attrs = b"/Filter[/FlateDecode/ASCII85Decode]"
    big = zlib.compress(base64.a85encode(_comment(4096)) + b"~>")
    with pytest.raises(ExtractorError, match=r"^PDF carries an ASCII85 stream"):
        extract(_pdf_of(big, attrs=attrs))
    small = zlib.compress(base64.a85encode(_comment(1000)) + b"~>")
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_pdf_of(small, attrs=attrs))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_what_a_decode_hands_back_past_its_last_inflate_counts(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """ASCII85 behind an inflate makes four bytes of each ``z``: a 38 kB file
    had pdfminer handed 125,8 MB with 31,5 MB counted."""
    import zlib

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    attrs = b"/Filter[/FlateDecode/ASCII85Decode]"
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_pdf_of(zlib.compress(b"z" * 300_000 + b"~>"), attrs=attrs))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_pdf_of(zlib.compress(b"z" * 200_000 + b"~>"), attrs=attrs))


def _packed_pdf(
    objects: Sequence[bytes], packed: bytes, *, filter: bytes = b"/FlateDecode"
) -> bytes:
    """A PDF of ``objects``, numbered from 1, the first its catalog, and of
    ``packed``, numbered next and kept in an object stream under ``filter``,
    behind a cross-reference stream."""
    import struct
    import zlib

    number = len(objects) + 1
    head = b"%d 0 " % number
    body = head + packed
    if filter == b"/FlateDecode":
        body = zlib.compress(body)
    out = bytearray(b"%PDF-1.5\n")
    rows = struct.pack(">BIH", 0, 0, 65535)
    for at, obj in enumerate(objects, 1):
        rows += struct.pack(">BIH", 1, len(out), 0)
        out += b"%d 0 obj\n" % at + obj + b"\nendobj\n"
    rows += struct.pack(">BIH", 2, number + 1, 0)
    rows += struct.pack(">BIH", 1, len(out), 0)
    out += b"%d 0 obj\n<</Type/ObjStm/N 1/First %d/Filter%s/Length %d>>" % (
        number + 1,
        len(head),
        filter,
        len(body),
    )
    out += b"\nstream\n" + body + b"\nendstream\nendobj\n"
    xref = len(out)
    rows += struct.pack(">BIH", 1, xref, 0)
    out += b"%d 0 obj\n<</Type/XRef/Size %d/W[1 4 2]/Root 1 0 R/Length %d>>" % (
        number + 2,
        number + 3,
        len(rows),
    )
    out += b"\nstream\n" + rows + b"\nendstream\nendobj\n"
    out += b"startxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def _filter_in_object_stream_pdf(stream: bytes) -> bytes:
    """A PDF whose one page draws ``stream``, unfiltered, through a /Filter
    kept in an object stream, which pdfminer inflates in the middle of
    decoding ``stream``."""
    return _packed_pdf(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R>>",
            b"<</Filter 5 0 R/Length %d>>\nstream\n" % len(stream)
            + stream
            + b"\nendstream",
        ),
        b"[]",
    )


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_stream_counts_whatever_its_filter_inflates_to_resolve(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """A stream whose /Filter sits in an object stream not yet read has
    pdfminer inflate that one while decoding it: 40 MB of content counted
    202 bytes."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract(_filter_in_object_stream_pdf(_comment(1 << 20)))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_filter_in_object_stream_pdf(_comment(1000)))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_predictor_row_wider_than_its_stream_is_refused(
    extract: Callable[[bytes], str],
) -> None:
    """pdfminer holds a PNG predictor row of the width named before it reads
    any: a 468-byte file naming 64 Mi columns took 581 MiB. A row as wide as
    its stream, or no wider than 16 kB, is read."""
    import zlib

    def predicted(row: int, columns: int) -> bytes:
        return _pdf_of(
            zlib.compress(b"\x00" + b" " * row),
            attrs=b"/Filter/FlateDecode/DecodeParms<</Predictor 12/Columns %d>>"
            % columns,
        )

    with pytest.raises(ExtractorError, match=r"^PDF names a predictor row wider"):
        extract(predicted(20, 1 << 20))
    for row, columns in ((20, 1000), (20_000, 20_000)):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(predicted(row, columns))


def _swallowed_refusal_pdf() -> bytes:
    """A card whose text reads, with an /Info title in an LZW object stream:
    pdfplumber reads the metadata and logs what fails there instead of
    raising it."""
    import struct

    text = (
        b"BT /F1 12 Tf 72 720 Td "
        + b"(Hello world, a card with text) Tj 0 -14 Td " * 30
    )
    text += b"ET"
    lzw = b"\x80\x0b\x60\x50\x22\x0c\x0c\x85\x01"
    objects = {
        1: b"<</Type/Catalog/Pages 2 0 R>>",
        2: b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        3: b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>>>",
        4: b"<</Length %d>>\nstream\n%s\nendstream" % (len(text), text),
        5: b"<</Type/ObjStm/N 1/First 4/Filter/LZWDecode/Length 9>>\nstream\n"
        + lzw
        + b"\nendstream",
        7: b"<</Title 8 0 R>>",
    }
    out = bytearray(b"%PDF-1.5\n")
    at = {}
    for number, body in objects.items():
        at[number] = len(out)
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    at[6] = len(out)
    rows = struct.pack(">BIH", 0, 0, 65535)
    for number in range(1, 9):
        if number == 8:
            rows += struct.pack(">BIH", 2, 5, 0)
        else:
            rows += struct.pack(">BIH", 1, at.get(number, 0), 0)
    out += (
        b"6 0 obj\n<</Type/XRef/Size 9/W[1 4 2]/Root 1 0 R/Info 7 0 R/Length %d>>"
        % (len(rows))
    )
    out += b"\nstream\n" + rows + b"\nendstream\nendobj\n"
    out += b"startxref\n%d\n%%%%EOF\n" % at[6]
    return bytes(out)


def test_a_refusal_pdfplumber_swallows_still_refuses() -> None:
    """pdfplumber logs what fails while it reads the metadata and goes on,
    and the card's text came back as if the refusal had not been made."""
    with pytest.raises(ExtractorError, match=r"^PDF carries a LZW stream"):
        extract_pdf_text_layout(_swallowed_refusal_pdf())


def test_a_refusal_ends_the_read_where_it_is_made(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """pypdf catches any error a form raises, logs it and goes on to the
    form's next draw: a file drawing a form 100 000 times logged 99 984
    lines after the refusal, each draw refused again."""
    import logging

    content = b"/X0 Do\n" * 200
    payload = _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[5 0 R]/Count 1>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            b"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]/Filter/LZWDecode"
            b"%s/Length 1>>\nstream\n\x80\nendstream" % _FONT_RESOURCES,
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R"
            b"/Resources<</XObject<</X0 4 0 R>>>>>>",
        )
    )
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(ExtractorError, match=r"^PDF carries a LZW stream"),
    ):
        extract_pdf_text(payload)
    assert not [r for r in caplog.records if "XFormObject" in r.getMessage()]


def test_a_brotli_stream_is_refused() -> None:
    """No card carries one, and behind a second filter what it decodes to
    counted nothing: a card of 973 bytes took 28 s to read, its text whole."""
    content = b"BT /F1 12 Tf 72 720 Td (Hello world) Tj ET /X0 Do\n"
    payload = _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[5 0 R]/Count 1>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            b"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]"
            b"/Filter[/BrotliDecode/ASCIIHexDecode]"
            b"%s/Length 1>>\nstream\n\x06\nendstream" % _FONT_RESOURCES,
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R"
            b"/Resources<</XObject<</X0 4 0 R>>/Font<</F1<</Type/Font"
            b"/Subtype/Type1/BaseFont/Helvetica>>>>>>>>",
        )
    )
    with pytest.raises(ExtractorError, match=r"^PDF carries a Brotli stream"):
        extract_pdf_text(payload)


def test_the_brotli_refusal_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal of Brotli goes in over the wrappers a release from before
    put in place without it, once: with a gas integration of before loaded
    first, a Brotli stream was read."""
    from pypdf import filters

    monkeypatch.setattr(
        filters.BrotliDecode, "decode", staticmethod(lambda data, *_: data)
    )
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    first = filters.BrotliDecode.decode
    assert hasattr(first, _pdf_bound._MARK)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert filters.BrotliDecode.decode is first
    assert first(b"x", None) == b"x"
    with (
        pytest.raises(ExtractorError, match=r"^PDF carries a Brotli stream"),
        _pdf_bound._held_to_the_bound(),
    ):
        first(b"x", None)


def _glyphs_pdf(pages: int, glyphs: int, *, draws: int = 0) -> bytes:
    """``pages`` pages sharing one content stream that shows ``glyphs``
    glyphs, each where no other is, and draws an empty form ``draws``
    times."""
    shown = b"".join(
        b"1 0 0 1 %d %d Tm (%c) Tj\n"
        % (10 + glyph % 50 * 11, 10 + glyph // 50 * 9, 65 + glyph % 26)
        for glyph in range(glyphs)
    )
    content = b"BT /F1 9 Tf\n" + shown + b"ET\n" + b"/X0 Do\n" * draws
    kids = b" ".join(b"%d 0 R" % (5 + page) for page in range(pages))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, pages),
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            b"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]/Length 0>>\n"
            b"stream\n\nendstream",
            *(
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 9999]/Contents 3 0 R"
                b"/Resources<</Font<</F1<</Type/Font/Subtype/Type1"
                b"/BaseFont/Helvetica>>>>/XObject<</X0 4 0 R>>>>>>",
            )
            * pages,
        )
    )


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_what_pdfminer_lays_out_is_held_to_a_page_and_a_card(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """Each glyph pdfplumber holds weighs about 3 kB, and the decode bound
    counted the bytes that drew them: a 6,5 kB card drawing a page of 488
    000 glyphs held 1,1 GB. pdfminer is held to what it lays out, on a page,
    forms drawn included, and on the whole card."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PAGE_OBJECTS", 1000)
    monkeypatch.setattr(_pdf_bound, "_MAX_CARD_OBJECTS", 2000)
    refused = r"^PDF lays out more than 1000 objects on a page or 2000 in all"
    for payload in (_glyphs_pdf(1, 1001), _glyphs_pdf(1, 900, draws=101)):
        with pytest.raises(ExtractorError, match=refused):
            extract(payload)
    with pytest.raises(ExtractorError, match=refused):
        extract(_glyphs_pdf(3, 700))
    assert extract(_glyphs_pdf(2, 900, draws=100)).count("A") >= 2 * 900 // 26


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_what_pdfminer_holds_at_once_is_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer keeps operands waiting for their operator, graphics states
    saved, the pieces of an array being read and the segments of a path
    not yet painted, each growing with the bytes drawing it: 2 MB of saved
    states held 552 MB, and 400 kB of operands left waiting, each operator
    then copying the rest, took 157 s."""
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_STACK", 50)
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_NESTING", 3)
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_PATH_SEGMENTS", 100)

    def shapes(n: int, depth: int) -> tuple[bytes, ...]:
        return (
            b"0 " * n + b"Tz",
            b"q " * n,
            b"[" + b"0 " * n + b"] 0 d",
            b"[ " * depth + b"0 " + b"] " * depth + b"0 d",
            b"0 0 m " + b"1 1 l " * (2 * n) + b"S",
            b"0 0 m " + b"h " * (2 * n) + b"n",
        )

    for content in shapes(60, 4):
        with pytest.raises(ExtractorError, match=r"^PDF has pdfminer hold more"):
            extract(_pdf_of(content, attrs=b""))
    for content in shapes(40, 3):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(_pdf_of(content, attrs=b""))


def _catalog_pdf(entry: bytes) -> bytes:
    """A PDF of one empty page whose catalog holds ``entry``."""
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R/X %s>>" % entry,
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>",
        )
    )


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_the_parsers_of_the_file_are_held_too(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """The stack and the nesting were held on the parser of a page's
    content alone, and the one reading the file kept every piece of an
    array as long, or nested as deep, as the file wrote it: pdfminer.six
    20251230 formats what an array holds each time it closes one, so 20 000
    numbers in arrays nested 800 deep took 23 s, from a 42 kB file."""
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_FILE_STACK", 50)
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_FILE_NESTING", 6)
    for entry in (b"[" + b"0 " * 60 + b"]", b"[" * 6 + b"]" * 6):
        with pytest.raises(ExtractorError, match=r"^PDF has pdfminer hold more"):
            extract(_catalog_pdf(entry))
    for entry in (b"[" + b"0 " * 40 + b"]", b"[" * 5 + b"]" * 5):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(_catalog_pdf(entry))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_pdfminer_formats_no_stack_at_a_keyword(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer.six 20251230 formats a parser's whole stack at each keyword
    it reads, for a debug log it writes or not, so an array of keywords
    cost its length squared: 8000 references in a page tree took 124 s,
    from a 48 kB file, and each array of 4900 keywords in a page's content
    30,8 s. A stack shows as nothing while a card is read, so what an array
    holds is formatted a few times over, not once for each keyword."""
    from pdfminer.pdftypes import PDFObjRef
    from pdfminer.psparser import PSKeyword

    shown = 0

    def counting(show: Any) -> Any:
        def counted(self: Any) -> str:
            nonlocal shown
            shown += 1
            return str(show(self))

        return counted

    for kind in (PDFObjRef, PSKeyword):
        monkeypatch.setattr(kind, "__repr__", counting(kind.__repr__))
    for card in (
        _catalog_pdf(b"[" + b"9 0 R " * 300 + b"]"),
        _pdf_of(b"[" + b"x " * 300 + b"]", attrs=b""),
    ):
        shown = 0
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(card)
        assert shown < 20 * 300


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_what_pdfminer_gathers_of_one_token_is_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer grows a token, a comment included, and the data of an inline
    image a byte at a time, copying what it holds each time, while the parse
    count sees each as one object at most: 1 MB of inline image data took
    352 s. The check is made
    as it reads through each buffer of 4 kB."""
    monkeypatch.setattr(_pdf_bound, "_MAX_TOKEN_BYTES", 10_000)

    def shapes(n: int) -> tuple[bytes, ...]:
        return (
            b"/T " + b"(" * n + b")" * n + b" DP",
            b"/T (" + b"\\(" * n + b") DP",
            b"%" + b"A" * 2 * n + b"\n",
            b"q BI /W 1 /H 1 ID " + b"E" * 2 * n + b" EI Q",
        )

    for content in shapes(15_000):
        with pytest.raises(ExtractorError, match=r"^PDF has pdfminer gather a token"):
            extract(_pdf_of(content, attrs=b""))
    for content in shapes(4000):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(_pdf_of(content, attrs=b""))


def _lined_pdf(stream: bytes, tail: bytes) -> bytes:
    """A page of text and of a stream saying it is empty but carrying
    ``stream`` before its end, the file followed by ``tail``."""
    text = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % (b"tariff card text " * 60)
    return (
        _pdf_from(
            (
                b"<</Type/Catalog/Pages 2 0 R>>",
                b"<</Type/Pages/Kids[5 0 R]/Count 1>>",
                b"<</Length %d>>\nstream\n%s\nendstream" % (len(text), text),
                b"<</Length 0>>\nstream\n%sendstream" % stream,
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
                b"/Contents[3 0 R 4 0 R]" + _FONT_RESOURCES + b">>",
            )
        )
        + tail
    )


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_what_pdfminer_gathers_of_one_line_is_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer grows a line a buffer at a time, copying what it holds each
    time, reading it forwards, as it looks for the end of a stream whose
    length is wrong, or backwards, from the end of the file: 16 MB with no
    line end took 46,8 s on a Raspberry Pi. A line read forwards is held to the longest token;
    one read backwards is found in the file whole, and counts as parsed:
    2 MB of line ends there took 4,7 s."""
    monkeypatch.setattr(_pdf_bound, "_MAX_TOKEN_BYTES", 10_000)
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 5000)
    with pytest.raises(ExtractorError, match=r"^PDF has pdfminer gather a token"):
        extract(_lined_pdf(b"x" * 15_000, b""))
    with pytest.raises(ExtractorError, match=r"^PDF has a reader parse more"):
        extract(_lined_pdf(b"", b"\n" * 6000))
    for stream, tail in ((b"x" * 4000, b"x" * 15_000), (b"", b"\n" * 1000)):
        assert "tariff card" in extract(_lined_pdf(stream, tail))


def test_the_lines_read_backwards_are_pdfminer_s() -> None:
    """Found in the file whole, the lines pdfminer reads backwards are the
    ones it found a buffer at a time."""
    import io

    from pdfminer.psparser import PSBaseParser

    _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
    for data in (
        b"",
        b"a",
        b"a\n",
        b"\n\n",
        b"a\r\nb\rc\n\r",
        b"a\rb\rc",
        b"\n\r" * 3 + b"x",
        b"x" * 9000 + b"\r\n" + b"y" * 5000 + b"\n" * 3,
    ):
        expected = list(PSBaseParser(io.BytesIO(data)).revreadlines())
        with _pdf_bound_pdfminer.bounded_pdfminer():
            assert list(PSBaseParser(io.BytesIO(data)).revreadlines()) == expected


def test_the_lines_read_backwards_are_found_in_a_time_linear_in_the_file() -> None:
    """Each line end was looked for afresh for every line, an LF not there
    through the whole file each time: 256 kB of CR line ends took 2,4 s on
    a Raspberry Pi and 1 MB 55 s. What is looked through is counted here,
    no more than twice the file whatever its line ends."""
    import io

    from pdfminer.psparser import PSBaseParser

    looked = 0

    class Looked(bytes):
        def rfind(self, sub: Any, start: Any = 0, end: Any = None) -> int:  # type: ignore[override]
            nonlocal looked
            end = len(self) if end is None else end
            found = super().rfind(sub, start, end)
            looked += end - max(found, start)
            return found

    class File(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            return Looked(super().read(size))

    for line in (b"a\r", b"a\n", b"a\r\n", b"\n\r"):
        data = line * 20_000
        looked = 0
        with _pdf_bound_pdfminer.bounded_pdfminer():
            lines = list(PSBaseParser(File(data)).revreadlines())
        assert lines == list(PSBaseParser(io.BytesIO(data)).revreadlines())
        assert looked <= 2 * len(data), (line, looked)


def test_the_lines_pypdf_reads_backwards_are_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf reads a block of 8 kB for each line it reads backwards from the
    end of the file, looking for its end marker: a file of short lines with
    no end marker took about 9 s a MB on a Raspberry Pi, nothing counting
    it. Each line counts."""
    monkeypatch.setattr(_pdf_bound, "_MAX_LINES_BACK", 100)
    with pytest.raises(ExtractorError, match=r"^PDF has pypdf read more than 100"):
        extract_pdf_text(_lined_pdf(b"", b"x\n" * 150))
    assert "tariff card" in extract_pdf_text(_lined_pdf(b"", b"x\n" * 50))


def _blank_run_pdf(entries: int, blanks: int) -> bytes:
    """A PDF of no page whose cross-reference table points ``entries``
    objects at one run of ``blanks`` blanks ahead of its catalog."""
    out = b"%PDF-1.4\n"
    run = len(out)
    out += b" " * blanks + b"1 0 obj\n<</Type/Catalog/Pages 2 0 R>>\nendobj\n"
    tree = len(out)
    out += b"2 0 obj\n<</Type/Pages/Kids[]/Count 0>>\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (entries + 1)
    out += b"".join(
        b"%010d 00000 n \n" % (tree if number == 2 else run)
        for number in range(1, entries + 1)
    )
    trailer = b"trailer<</Size %d/Root 1 0 R>>\n" % (entries + 1)
    return out + trailer + b"startxref\n%d\n%%%%EOF\n" % xref


def test_the_bytes_pypdf_s_reader_passes_over_one_at_a_time_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf reads an object's header at every entry of a file's table as
    it opens it, and every object an object stream lists as it reads one of
    them, passing over the blanks ahead of each a byte at a time, so a card
    naming one run of blanks again and again cost its entries times the
    run with nothing counting it: 10 000 entries at 5000 blanks took 28,7 s
    on a Raspberry Pi, from a 5 kB file. Each byte passed over counts."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 20_000)
    refused = r"^PDF has a reader parse more than 20000"
    for card in (_blank_run_pdf(60, 1000), _object_stream_pdf(1000, listed=60)):
        with pytest.raises(ExtractorError, match=refused):
            extract_pdf_text(card)
    assert extract_pdf_text(_blank_run_pdf(60, 100)) == ""
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_object_stream_pdf(100, listed=60))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_the_cmaps_pdfminer_loads_of_its_own_are_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer keeps each CMap of its own it loads for good: a 3 kB card
    whose ToUnicode map named all 144 took 2,9 s and kept 135 MB. Each one
    named counts, loaded already or not."""
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_CMAPS", 2)
    text = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % (b"tariff card text " * 60)

    def card(*cmaps: bytes) -> bytes:
        used = b"".join(b"/%s usecmap\n" % name for name in cmaps)
        unicode = b"begincmap\n%sendcmap\n" % used
        return _pdf_from(
            (
                b"<</Type/Catalog/Pages 2 0 R>>",
                b"<</Type/Pages/Kids[5 0 R]/Count 1>>",
                b"<</Length %d>>\nstream\n%s\nendstream" % (len(text), text),
                b"<</Length %d>>\nstream\n%s\nendstream" % (len(unicode), unicode),
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R"
                b"/Resources<</Font<</F1<</Type/Font/Subtype/Type1"
                b"/BaseFont/Helvetica/ToUnicode 4 0 R>>>>>>>>",
            )
        )

    with pytest.raises(ExtractorError, match=r"^PDF has pdfminer load more than 2"):
        extract(card(b"UniJIS-UCS2-H", b"UniGB-UCS2-H", b"UniKS-UCS2-H"))
    assert "tariff card" in extract(card(b"UniJIS-UCS2-H", b"UniGB-UCS2-H"))


@pytest.mark.parametrize("most", [4, 1])
def test_a_read_leaves_no_cmap_of_pdfminer_s_behind(
    monkeypatch: pytest.MonkeyPatch, most: int
) -> None:
    """pdfminer keeps each CMap of its own it loads under the name the card
    gives, which it reads the same file for whatever NUL bytes it carries,
    so each read of a card naming new ones kept 40 MB more. What a read
    added to its caches is dropped once it ends, refused or not."""
    from pdfminer.cmapdb import CMapDB

    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_CMAPS", most)
    text = b"BT /F0 12 Tf 72 720 Td (%s) Tj ET" % (b"tariff card text " * 60)
    unicode = b"begincmap\n/UniJIS-UCS2-H#00 usecmap\nendcmap\n"
    payload = _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[5 0 R]/Count 1>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(text), text),
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(unicode), unicode),
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R"
            b"/Resources<</Font<</F0<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"
            b"/F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 4 0 R>>"
            b"/F2<</Type/Font/Subtype/Type0/BaseFont/X/Encoding/Identity-H"
            b"/DescendantFonts[<</Type/Font/Subtype/CIDFontType2/BaseFont/X"
            b"/CIDSystemInfo<</Registry(Adobe)/Ordering(Japan1\\000)/Supplement 0>>"
            b">>]>>>>>>>>",
        )
    )
    kept = (set(CMapDB._cmap_cache), set(CMapDB._umap_cache))
    load = CMapDB._load_data.__func__  # type: ignore[attr-defined]
    loads: list[str] = []

    def counted(cls: type[CMapDB], name: str) -> Any:
        loads.append(name)
        return load(cls, name)

    monkeypatch.setattr(CMapDB, "_load_data", classmethod(counted))
    if most > 1:
        assert "tariff card" in extract_pdf_text_layout(payload)
    else:
        with pytest.raises(ExtractorError, match=r"^PDF has pdfminer load more than 1"):
            extract_pdf_text_layout(payload)
    assert loads == ["UniJIS-UCS2-H\0", "to-unicode-Adobe-Japan1\0"]
    assert (set(CMapDB._cmap_cache), set(CMapDB._umap_cache)) == kept


def _named_pdf(names: int, tag: bytes) -> bytes:
    """A card of text followed by ``names`` names and as many keywords, each
    new, ``tag`` telling them from another card's."""
    named = b"".join(b" /%s%d %s%d" % (tag, n, tag.lower(), n) for n in range(names))
    text = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % (b"tariff card text " * 60)
    return _pdf_of(text + named, attrs=b"")


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_read_leaves_no_name_of_pdfminer_s_behind(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer keeps each name and keyword it makes for good, so that one
    read twice is the same object: each card naming new ones grew its
    tables, 100 000 of them by about 20 MB, refused or not. Those a read
    makes are kept with the read alone, at most _MAX_SYMBOLS."""
    from pdfminer.psparser import PSKeywordTable, PSLiteralTable

    _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
    kept = (set(PSLiteralTable.dict), set(PSKeywordTable.dict))
    monkeypatch.setattr(_pdf_bound_pdfminer, "_MAX_SYMBOLS", 1000)
    assert "tariff card" in extract(_named_pdf(300, b"Kept"))
    with pytest.raises(ExtractorError, match=r"^PDF has pdfminer make more than 1000"):
        extract(_named_pdf(600, b"Refused"))
    assert (set(PSLiteralTable.dict), set(PSKeywordTable.dict)) == kept


def test_pdfminer_makes_a_name_once_a_read() -> None:
    """pdfminer compares names and keywords by identity, those it makes as
    it reads with those it makes in its code, as the keyword after a
    file's cross-reference table, so a name a read makes is the same
    object all through it, and made again for the next."""
    from pdfminer.psparser import KWD, LIT, PSLiteralTable

    with _pdf_bound_pdfminer.bounded_pdfminer():
        made = LIT("Made once a read")
        assert LIT("Made once a read") is made
        assert KWD(b"Made once a read") is not LIT(b"Made once a read")
    with _pdf_bound_pdfminer.bounded_pdfminer():
        assert LIT("Made once a read") is not made
    assert "Made once a read" not in PSLiteralTable.dict


def _drawn_pdf(content: bytes, form: bytes, *, fonts: int = 1) -> bytes:
    """A page of ``content`` that may draw the form ``X0`` of ``form``,
    which names no resources of its own, both naming ``fonts`` fonts."""
    named = b"/Font<<%s>>" % b"".join(b"/F%d 3 0 R" % n for n in range(fonts))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[6 0 R]/Count 1>>",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
            b"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]/Resources<<%s>>"
            b"/Length %d>>\nstream\n%s\nendstream" % (named, len(form), form),
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 5 0 R"
            b"/Resources<<%s/XObject<</X0 4 0 R>>>>>>" % named,
        )
    )


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_what_a_reader_parses_is_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """What the bytes draw cost even when it builds nothing: 78 kB of
    numbers no operator takes held pypdf 238 s and 1,2 GB, and 3 MB of
    saved and restored states took pdfminer 56 s. Each operand and
    operator counts as the reader parses it, a form's each time it is
    drawn. Each content shows a string, of nothing: pypdf parses none
    that shows no text from 7.0.1."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 5000)
    refused = r"^PDF has a reader parse more than 5000 objects"
    shown = b"() Tj "
    for content, form in (
        (shown + b"q Q " * 3000, b""),
        (shown + b"0 " * 6000, b""),
        (b"/X0 Do " * 30, shown + b"q Q " * 100),
    ):
        with pytest.raises(ExtractorError, match=refused):
            extract(_drawn_pdf(content, form))
    for content, form in (
        (shown + b"q Q " * 1000, b""),
        (shown + b"0 " * 2000, b""),
        (b"/X0 Do " * 10, shown + b"q Q " * 100),
    ):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(_drawn_pdf(content, form))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_the_resources_pdfminer_walks_for_each_draw_count(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer walks a form's resources each time the form is drawn,
    looking up each font: a few bytes drawing a form again walk them all
    again."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 10_000)
    with pytest.raises(ExtractorError, match=r"^PDF has a reader parse more than"):
        extract(_drawn_pdf(b"/X0 Do " * 20, b"", fonts=300))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_drawn_pdf(b"/X0 Do " * 3, b"", fonts=300))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_only_the_resources_pdfminer_walks_are_counted(
    extract: Callable[[bytes], str],
) -> None:
    """Counting a kind of resources pdfminer never reads, here graphics
    states kept in an object stream it cannot decode, read them, and the
    card failed on them."""
    content = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % (b"tariff card text " * 60)
    payload = _packed_pdf(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
            b"/Resources<</Font<</F1 5 0 R>>/ExtGState 6 0 R>>>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        ),
        b"<</GS0<</LW 1>>>>",
        filter=b"/FooDecode",
    )
    assert "tariff card" in extract(payload)


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_reference_to_itself_is_not_resolved_for_good(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """An object that is a reference to itself had pdfminer resolve it
    forever, from what it had parsed already, wherever the resources named
    it: a 700-byte card hung the reader for good. Each reference resolved
    counts as parsed."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 5000)
    content = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % (b"tariff card text " * 60)
    for resources in (
        b"6 0 R",
        b"<</Font 6 0 R>>",
        b"<</Font<</F1 6 0 R>>>>",
        b"<</Font<</F1 3 0 R>>/XObject 6 0 R>>",
    ):
        payload = _pdf_from(
            (
                b"<</Type/Catalog/Pages 2 0 R>>",
                b"<</Type/Pages/Kids[5 0 R]/Count 1>>",
                b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
                b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
                b"/Resources %s>>" % resources,
                b"6 0 R",
            )
        )
        with pytest.raises(ExtractorError, match=r"^PDF has a reader parse more"):
            extract(payload)


def _mapped_pdf(last: int) -> bytes:
    """A font whose ToUnicode map gives the codes 0 to ``last`` in a line."""
    import zlib

    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        b"1 beginbfrange\n<0000> <%04X> <0041>\nendbfrange\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end" % last
    )
    return _font_pdf(1, zlib.compress(cmap))


def _widths_pdf(last: int) -> bytes:
    """A page naming a font whose widths give the codes 0 to ``last`` in a
    range."""
    content = b"BT /F1 9 Tf 10 10 Td <0041> Tj ET"
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[4 0 R]/Count 1>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R"
            b"/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Type/Font/Subtype/Type0/BaseFont/F/Encoding/Identity-H"
            b"/DescendantFonts[6 0 R]>>",
            b"<</Type/Font/Subtype/CIDFontType2/BaseFont/F/FontDescriptor 7 0 R"
            b"/CIDSystemInfo<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>"
            b"/W[0 %d 500]>>" % last,
            b"<</Type/FontDescriptor/FontName/F/Flags 4/FontBBox[0 0 1000 1000]"
            b"/ItalicAngle 0/Ascent 800/Descent -200/CapHeight 700/StemV 80>>",
        )
    )


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_what_a_reader_builds_of_fonts_is_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """A font's map or widths give a range of codes in a line, and the
    readers build each: 2,8 kB mapping 2^32 codes ran pdfminer out of
    memory after 52 s, and pypdf held 970 MB for 48 fonts of the 100 000
    codes it maps at most for one. Each code counts before the range is
    gone through."""
    monkeypatch.setattr(_pdf_bound, "_MAX_FONT_ENTRIES", 10_000)
    refused = r"^PDF has a reader build more than 10000 font entries"
    for payload in (_mapped_pdf(0xFFFF), _widths_pdf(60_000)):
        with pytest.raises(ExtractorError, match=refused):
            extract(payload)
    for payload in (_mapped_pdf(0xFF), _widths_pdf(255)):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract(payload)


def _ranged_pdf(codes: int, characters: int) -> bytes:
    """A font whose ToUnicode map gives ``codes`` codes in a range, below
    the ones the page shows, ``characters`` characters each."""
    import zlib

    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
        b"1 beginbfrange\n<00> <%02X> <%s>\nendbfrange\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
        % (codes - 1, ("A" * characters).encode("utf-16-be").hex().encode())
    )
    return _font_pdf(1, zlib.compress(cmap))


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_map_entry_counts_each_character_it_maps_to(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """A range gives each of its codes the characters its line names, up to
    4 000 under pdfminer: a 1 kB card holding one font of 65 536 codes so
    mapped held 500 MB, and the codes alone let 15 such fonts through. An
    entry counts once more for each character past its first. pypdf takes
    no more than 8 characters for a code of a range, and refuses the line
    under its own words."""
    monkeypatch.setattr(_pdf_bound, "_MAX_FONT_ENTRIES", 10_000)
    with pytest.raises(
        ExtractorError, match=r"^PDF has a reader build more than 10000 font entries"
    ):
        extract(_ranged_pdf(10, 2000))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_ranged_pdf(4, 2000))


def _lines_pdf(fonts: bytes, lines: Sequence[bytes], *extra: bytes) -> bytes:
    """A page showing each of ``lines``, a string, on a line of its own in
    its font ``/F1``, its resources naming ``fonts``, then the ``extra``
    objects, numbered from 5."""
    content = (
        b"BT /F1 5 Tf 6 TL 10 780 Td "
        + b" T* ".join(b"(%s) Tj" % line for line in lines)
        + b" ET"
    )
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
            b"/Resources<</Font<<%s>>>>>>" % fonts,
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
            *extra,
        )
    )


def _glyphs_of_one_code(glyphs: int) -> list[bytes]:
    """``glyphs`` glyphs of the code 1, a hundred to a line. Their font is
    none of the standard ones, whose own widths pdfminer would take over
    the card's, setting each glyph on the one before."""
    return [b"\x01" * min(100, glyphs - at) for at in range(0, glyphs, 100)]


def _mapped_glyphs_pdf(glyphs: int, characters: int) -> bytes:
    """A page showing ``glyphs`` glyphs of one code, which its font's
    ToUnicode map gives ``characters`` characters."""
    import zlib

    cmap = zlib.compress(
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
        b"1 beginbfchar\n<01> <%s>\nendbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
        % ("A" * characters).encode("utf-16-be").hex().encode()
    )
    return _lines_pdf(
        b"/F1<</Type/Font/Subtype/Type1/BaseFont/CardFont/FirstChar 1"
        b"/LastChar 1/Widths[600]/ToUnicode 5 0 R>>",
        _glyphs_of_one_code(glyphs),
        b"<</Filter/FlateDecode/Length %d>>\nstream\n" % len(cmap)
        + cmap
        + b"\nendstream",
    )


def _named_glyphs_pdf(glyphs: int, name: bytes) -> bytes:
    """A page showing ``glyphs`` glyphs of one code, which its font's
    encoding names ``name``."""
    return _lines_pdf(
        b"/F1<</Type/Font/Subtype/Type1/BaseFont/CardFont/FirstChar 1"
        b"/LastChar 1/Widths[600]/Encoding<</Type/Encoding/Differences[1/%s]>>>>"
        % name,
        _glyphs_of_one_code(glyphs),
    )


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_glyph_counts_each_character_its_font_maps_it_to(
    extract: Callable[[bytes], str],
) -> None:
    """The bounds counted glyphs, not the characters a glyph shows: a
    ToUnicode map gives a code up to 4 000 of them under pdfminer and 256
    under pypdf, and an encoding gives it a glyph name as long as the card
    writes it, which pypdf takes for the text and pdfminer reads as the
    characters it names. A 4,8 kB card had pypdf make 1 024 000 000
    characters and hold 1,1 GB, and a 1 kB card had pdfplumber lay out
    32 000 000 and hold 2,7 GB. Each character counts as it is made, pypdf
    joining what a string's codes give only once it has looked them all
    up."""
    refused = r"^PDF has a reader make more than 100000 characters of text"
    name = b"uni" + b"0041" * 1000
    for payload in (_mapped_glyphs_pdf(600, 200), _named_glyphs_pdf(120, name)):
        with pytest.raises(ExtractorError, match=refused):
            extract(payload)
    for payload in (_mapped_glyphs_pdf(400, 200), _named_glyphs_pdf(10, name)):
        assert len(extract(payload)) >= 10_000


def test_a_font_pypdf_stands_in_for_counts_what_it_shows() -> None:
    """pypdf shows the codes of a font the page names but lacks through one
    it makes for it, a character for each."""
    other = b"/F2<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"
    lines = [b"a" * 1000] * 101
    with pytest.raises(
        ExtractorError, match=r"^PDF has a reader make more than 100000 characters"
    ):
        extract_pdf_text(_lines_pdf(other, lines))
    assert len(extract_pdf_text(_lines_pdf(other, lines[:99]))) >= 99_000


def test_a_code_its_font_s_map_lacks_counts_what_its_encoding_gives() -> None:
    """From 7.3.1 pypdf gives a code its font's ToUnicode map lacks what
    the encoding gives it, no longer looked up in the map, where it
    counted: 40 000 runs of 50 characters of Helvetica, which has no map,
    read to 2 000 000 characters in 7,3 s."""
    helvetica = b"/F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"
    lines = [b"a" * 1000] * 101
    with pytest.raises(
        ExtractorError, match=r"^PDF has a reader make more than 100000 characters"
    ):
        extract_pdf_text(_lines_pdf(helvetica, lines))
    assert len(extract_pdf_text(_lines_pdf(helvetica, lines[:99]))) >= 99_000


def test_a_code_counts_once_whether_its_font_s_map_has_it_or_not() -> None:
    """From 7.3.1 pypdf looks a code up in the encoding only when the
    ToUnicode map lacks it: what the map gives counts there, as before, and
    the rest once pypdf hands it back, each character once."""
    import io

    import pypdf

    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"1 begincodespacerange <00> <FF> endcodespacerange\n"
        b"1 beginbfchar\n<61> <0078>\nendbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    payload = _lines_pdf(
        b"/F1<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 5 0 R>>",
        [b"ab" * 500],
        b"<</Length %d>>\nstream\n%s\nendstream" % (len(cmap), cmap),
    )
    with _pdf_bound._held_to_the_bound() as reading:
        text = pypdf.PdfReader(io.BytesIO(payload)).pages[0].extract_text()
    assert text == "xb" * 500
    assert reading.characters == len(text)


def test_the_code_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of the characters pypdf makes of a string's codes from
    7.3.1 goes in over the wrappers a release from before put in place
    without it, once, counts what pypdf hands back but what the font's map
    and encoding counted handing it out, and is left out where pypdf has no
    such method."""
    font = _pdf_bound_pypdf.pypdf_font.Font
    name = "get_unicode_characters"

    def bare(self: Any, codes: str) -> list[str]:
        # What the font's map counts handing out the first code's text.
        reading = _pdf_bound._READING.get()
        assert reading is not None
        reading.show(1)
        return list(codes)

    monkeypatch.setattr(font, name, bare, raising=False)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    first = vars(font)[name]
    assert first is not bare
    assert hasattr(first, _pdf_bound._MARK)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert vars(font)[name] is first
    with _pdf_bound._held_to_the_bound() as reading:
        assert first(None, "abc") == ["a", "b", "c"]
    assert reading.characters == 3
    monkeypatch.delattr(font, name)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert name not in vars(font)


def test_what_pypdf_puts_between_strings_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move to the right has pypdf put a space in, and one down end the
    line, with no glyph shown, so moves alone grew a page by a character
    each, every line ended copying the page: 80 000 pairs of them took 15 s
    on a Raspberry Pi. Each counts as a character made. Each move is
    followed by an empty string: from 7.2 pypdf makes nothing of a move no
    text follows."""
    monkeypatch.setattr(_pdf_bound, "_MAX_CHARACTERS", 10_000)

    def moved(pairs: int) -> bytes:
        content = (
            b"BT /F1 9 Tf 10 700 Td (a) Tj\n"
            + b"20 0 Td () Tj 0 -20 Td () Tj\n" * pairs
        )
        return _pdf_of(content + b"ET", attrs=b"")

    with pytest.raises(
        ExtractorError, match=r"^PDF has a reader make more than 10000 characters"
    ):
        extract_pdf_text(moved(6000))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(moved(4000))


@pytest.mark.parametrize(
    "name", ["mega_cosy_flex_v_2026-10.pdf", "cociter_dyn_2604.pdf"]
)
def test_pypdf_checks_a_move_against_the_page_s_last_character(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Checking each move or string shown for the line or word it starts,
    pypdf made the page and the line it was building one string to take
    its last character, copying the page each time: on a page holding
    400 000 characters, 20 000 moves that went nowhere took 6,4 s on a
    Raspberry Pi. It is handed that character alone while a card is read,
    and a real card reads as pypdf reads it with the whole page."""
    import io

    import pypdf
    from pypdf import _text_extraction

    from tests import FIXTURES

    extractor = vars(_pdf_bound_pypdf.pypdf_extractor)
    assert extractor["crlf_space_check"].__qualname__.startswith("_tail_only.")
    payload = (FIXTURES / name).read_bytes()
    # Outside a read the check is handed the whole page, as pypdf does.
    whole = "\n".join(
        page.extract_text() for page in pypdf.PdfReader(io.BytesIO(payload)).pages
    )
    handed: list[int] = []

    def check(*args: Any) -> Any:
        handed.append(len(args[6]))
        return _text_extraction.crlf_space_check(*args)

    monkeypatch.setitem(
        extractor, "crlf_space_check", _pdf_bound_pypdf._tail_only(check)
    )
    assert extract_pdf_text(payload) == whole
    assert handed and max(handed) <= 1


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_read_whose_bound_counts_no_characters_reads_as_before(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """The gas integration reads through the same wrappers, and a read its
    copy of the bound started may come from a release that counts no
    characters: the count passes such a read by, where it raised."""
    from tests import FIXTURES

    payload = (FIXTURES / "engie_social_w_2026-10.pdf").read_bytes()
    expected = extract(payload)
    monkeypatch.delattr(_pdf_bound._Reading, "show")
    assert extract(payload) == expected


def test_the_character_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release of either integration from before the count may have put
    the other wrappers in place, which both integrations then read through:
    the count goes in over them, once, and leaves them as they are."""
    from pdfminer import cmapdb
    from pdfminer.layout import LTChar
    from pdfminer.pdftypes import PDFStream
    from pypdf import _text_extraction
    from pypdf.generic import EncodedStreamObject

    _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
    others = (EncodedStreamObject.get_data, PDFStream.get_data)
    font = _pdf_bound_pypdf.pypdf_font.Font
    extractor = vars(_pdf_bound_pypdf.pypdf_extractor)

    def unmarked(method: Any) -> Any:
        def bare(*args: Any, **kwargs: Any) -> Any:
            return method(*args, **kwargs)

        return bare

    for owner, name in (
        (font, "__init__"),
        (LTChar, "__init__"),
        (cmapdb.FileUnicodeMap, "add_cid2unichr"),
    ):
        monkeypatch.setattr(owner, name, unmarked(getattr(owner, name)))
    pypdf_check = _text_extraction.crlf_space_check
    monkeypatch.setitem(extractor, "crlf_space_check", pypdf_check)

    def counting() -> tuple[Any, ...]:
        _pdf_bound_pypdf._hold_pypdf_to_the_bound()
        _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
        assert (EncodedStreamObject.get_data, PDFStream.get_data) == others
        return (font.__init__, LTChar.__init__, extractor["crlf_space_check"])

    first = counting()
    assert all(hasattr(method, _pdf_bound._MARK) for method in first[:2])
    assert first[2] is not pypdf_check
    assert first[2].__qualname__.startswith("_tail_only.")
    assert counting() == first


def test_what_pypdf_reads_again_of_an_object_stream_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf reads every object an object stream lists each time it reads
    one of them, and keeps none the file's table does not give that stream,
    so a stream listing one string again and again cost its entries times
    the string, each one object parsed: 5000 bytes listed 500 times took
    2,9 s, from a 430-byte file. Here each entry opens a string one
    parenthesis further in. A byte read again counts."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 20_000)

    def nested(length: int) -> bytes:
        return b"(" * 60 + b"a" * length + b")" * 60

    refused = r"^PDF has a reader parse more than 20000"
    with pytest.raises(ExtractorError, match=refused):
        extract_pdf_text(_object_stream_pdf(0, listed=60, last=nested(1000)))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_object_stream_pdf(0, listed=60, last=nested(100)))


def test_each_field_of_a_cross_reference_stream_s_entry_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cross-reference stream writes an entry in as little as a byte, and
    only the bytes it inflated to counted, so 16,7 million entries passed:
    pypdf keeps each and reads a header where it points, which took 27,7 s
    and 215 MB for a million of them, from a 1,3 kB file. Each field pypdf
    reads of an entry counts."""
    monkeypatch.setattr(_pdf_bound, "_MAX_PARSED", 20_000)
    refused = r"^PDF has a reader parse more than 20000"
    with pytest.raises(ExtractorError, match=refused):
        extract_pdf_text(_object_stream_pdf(0, free=10_000))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_object_stream_pdf(0, free=1000))


def _undefined_pdf(references: int, padding: int) -> bytes:
    """A PDF of ``padding`` bytes and more whose page tree names
    ``references`` objects it does not define, each once: pypdf keeps note
    of one it did not find from 6.21.2."""
    kids = b"".join(b" %d 0 R" % number for number in range(9, 9 + references))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R" + kids + b"]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (padding, b"x" * padding),
        )
    )


def test_a_search_of_the_whole_file_counts_its_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf answers a reference to an object its table lacks by copying
    the whole file and searching it, and kept no note that it found none
    up to 6.21.1, so the read cost its references times its size with each
    counting as one object parsed: 2000 of them took 60 s in a file of
    2 MB. Each search counts the file's length, and each copy. From 7.3.0
    pypdf copies the file once a read and scans it for every object at
    once, so only that copy counts."""
    import pypdf

    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    refused = r"^PDF streams decode to more than 1048576"
    with pytest.raises(ExtractorError, match=refused):
        extract_pdf_text(_undefined_pdf(1, 1_100_000))
    if hasattr(pypdf.PdfReader, "_get_object_recovery_offset"):
        with pytest.raises(CardNotReadableError, match="no text layer"):
            extract_pdf_text(_undefined_pdf(40, 50_000))
    else:
        with pytest.raises(ExtractorError, match=refused):
            extract_pdf_text(_undefined_pdf(40, 50_000))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_undefined_pdf(5, 50_000))


def _unreadable_tables_pdf(tables: int, padding: int) -> bytes:
    """A PDF of ``padding`` bytes and more with ``tables`` cross-reference
    tables more, chained by /Prev, each of one line that gives no offset."""
    out = _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>",
            b"<</Length %d>>\nstream\n%s\nendstream" % (padding, b"x" * padding),
        )
    )
    xref = out.rindex(b"xref", 0, out.rindex(b"startxref"))
    out = out[: out.rindex(b"startxref")]
    for _ in range(tables):
        previous, xref = xref, len(out)
        out += b"xref\n0 1\nxxxxxxxxxx 65535 f \n"
        out += b"trailer<</Size 5/Root 1 0 R/Prev %d>>\n" % previous
    return out + b"startxref\n%d\n%%%%EOF\n" % xref


def test_each_copy_pypdf_makes_of_the_whole_file_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf copies the whole file to look up the object of a line of a
    cross-reference table it cannot read, for each such line up to 6.21.1
    and once a table from then on, and searches the copy for every object
    once a table, with nothing counting it: 4000 such lines took 19,9 s in
    a file of 2 MB. Each copy counts the file's length."""
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    refused = r"^PDF streams decode to more than 1048576"
    with pytest.raises(ExtractorError, match=refused):
        extract_pdf_text(_unreadable_tables_pdf(40, 50_000))
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract_pdf_text(_unreadable_tables_pdf(5, 50_000))


def _rebuilt_tables_pdf(generations: int, padding: int) -> bytes:
    """A PDF of no page, of ``padding`` bytes and more, whose table starts
    at object 1 and points an entry of each of ``generations`` generations
    where no object starts: pypdf rebuilds its table for each."""
    out = b"%PDF-1.4\n1 0 obj\n<</Type/Catalog/Pages 2 0 R>>\nendobj\n"
    out += b"2 0 obj\n<</Type/Pages/Kids[]/Count 0>>\nendobj\n"
    nowhere = len(out)
    out += b"x x x\n%" + b"q" * padding + b"\n"
    xref = len(out)
    out += b"xref\n1 %d\n" % generations
    out += b"".join(
        b"%010d %05d n \n" % (nowhere, generation) for generation in range(generations)
    )
    out += b"trailer<</Size %d/Root 1 0 R>>\n" % (generations + 1)
    return out + b"startxref\n%d\n%%%%EOF\n" % xref


def test_each_rebuild_of_pypdf_s_table_counts_the_file_s_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With strict off, as the plain reader opens a card, pypdf rebuilds
    its cross-reference table, looking through the whole file for every
    object and trailer, once for each generation of a table not starting
    at object 0 whose entry it cannot read, and only the objects it read
    counted: 2000 rebuilds of a file of 1 MB took 4,3 s. Each counts the
    file's length, so that file is refused at the 33rd, while a Luminus card
    pypdf rebuilds the table of once reads as pypdf reads it. From pypdf
    7.4.1 the table is rebuilt once and the file reads empty, as fast."""
    import io

    import pypdf

    started = time.perf_counter()
    try:
        text = extract_pdf_text(_rebuilt_tables_pdf(2000, 1_000_000))
    except ExtractorError as err:
        assert str(err).startswith("PDF streams decode to more than")
    else:
        assert text == ""
    assert time.perf_counter() - started < 2.0
    assert extract_pdf_text(_rebuilt_tables_pdf(5, 1_000_000)) == ""
    payload = (FIXTURES / "luminus_smartflex_w.pdf").read_bytes()
    whole = "\n".join(
        page.extract_text() for page in pypdf.PdfReader(io.BytesIO(payload)).pages
    )
    rebuilt: list[object] = []
    rebuild = pypdf.PdfReader._rebuild_xref_table

    def counted(reader: Any, stream: Any) -> None:
        rebuilt.append(stream)
        rebuild(reader, stream)

    monkeypatch.setattr(pypdf.PdfReader, "_rebuild_xref_table", counted)
    assert extract_pdf_text(payload) == whole
    assert len(rebuilt) == 1


def test_the_rebuild_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of pypdf's rebuilds of a table goes in over the wrappers a
    release from before put in place without it, once, and counts the
    file's length for each rebuild while a card is read, handing pypdf the
    file where it was."""
    import io

    import pypdf

    at: list[int] = []

    def bare(reader: Any, stream: Any) -> None:
        at.append(stream.tell())

    monkeypatch.setattr(pypdf.PdfReader, "_rebuild_xref_table", bare)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    first = vars(pypdf.PdfReader)["_rebuild_xref_table"]
    assert first is not bare
    assert hasattr(first, _pdf_bound._MARK)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert vars(pypdf.PdfReader)["_rebuild_xref_table"] is first
    stream = io.BytesIO(b"x" * 1000)
    stream.seek(10)
    first(None, stream)
    with _pdf_bound._held_to_the_bound() as reading:
        first(None, stream)
        first(None, stream)
    assert at == [10, 10, 10]
    assert reading.left == _pdf_bound._MAX_DECODED_STREAM_BYTES - 2000


def _table_pdf(entries: int) -> bytes:
    """A PDF of no page whose cross-reference table declares ``entries``
    entries more, each naming its catalog."""
    out = b"%PDF-1.4\n1 0 obj\n<</Type/Catalog/Pages 2 0 R>>\nendobj\n"
    pages = len(out)
    out += b"2 0 obj\n<</Type/Pages/Kids[]/Count 0>>\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (entries + 3)
    out += b"%010d 00000 n \n%010d 00000 n \n" % (9, pages)
    out += b"%010d 00000 n \n" % 9 * entries
    out += b"trailer<</Size %d/Root 1 0 R>>\n" % (entries + 3)
    return out + b"startxref\n%d\n%%%%EOF\n" % xref


def test_the_entries_a_cross_reference_table_declares_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pypdf reads every entry a cross-reference table declares into its
    dictionaries before anything else counts: a table of 1 000 000 entries,
    a 20 MB file, held 170 MB more and took 7,3 s. From 6.21.2, where pypdf
    reads how many with a method of its own, each counts before pypdf reads
    them, and the card whose tables declare the most of the fixtures
    reads as pypdf reads it."""
    import io
    import time

    import pypdf

    from tests import FIXTURES

    if not hasattr(pypdf.PdfReader, "_read_standard_xref_table__handle_size"):
        pytest.skip("pypdf before 6.21.2 reads how many where nothing counts it")
    started = time.perf_counter()
    with pytest.raises(ExtractorError, match=r"^PDF streams decode to more than"):
        extract_pdf_text(_table_pdf(1_000_000))
    assert time.perf_counter() - started < 2.0
    payload = (FIXTURES / "dats24_groen_variabel_2024-08.pdf").read_bytes()
    whole = "\n".join(
        page.extract_text() for page in pypdf.PdfReader(io.BytesIO(payload)).pages
    )
    assert extract_pdf_text(payload) == whole
    monkeypatch.setattr(_pdf_bound, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    with pytest.raises(
        ExtractorError, match=r"^PDF streams decode to more than 1048576"
    ):
        extract_pdf_text(_table_pdf(6000))
    assert extract_pdf_text(_table_pdf(4000)) == ""


def test_the_table_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of the entries a cross-reference table declares goes in
    over the wrappers a release from before put in place without it, once,
    counts them while a card is read, and is left out where pypdf has no
    such method."""
    import pypdf

    reader = pypdf.PdfReader
    name = "_read_standard_xref_table__handle_size"
    sizes = iter((7, 9, None))

    def bare(self: Any, stream: Any) -> int | None:
        return next(sizes)

    monkeypatch.setattr(reader, name, bare, raising=False)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    first = vars(reader)[name]
    assert first is not bare
    assert hasattr(first, _pdf_bound._MARK)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert vars(reader)[name] is first
    assert first(None, None) == 7
    with _pdf_bound._held_to_the_bound() as reading:
        assert first(None, None) == 9
        assert first(None, None) is None
    entry = _pdf_bound_pypdf._TABLE_ENTRY_BYTES
    assert reading.left == _pdf_bound._MAX_DECODED_STREAM_BYTES - 9 * entry
    monkeypatch.delattr(reader, name)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert name not in vars(reader)


def test_the_reader_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Like the character count, the count of what pypdf's reader module
    passes over, reads of a cross-reference stream, reads again of an
    object stream, searches and copies goes in over the wrappers a release
    from before put in place without it, once, and leaves them as they
    are."""
    from pypdf.generic import EncodedStreamObject

    reader = vars(_pdf_bound_pypdf.pypdf_reader)
    others = EncodedStreamObject.get_data
    names = (
        "read_non_whitespace",
        "skip_over_whitespace",
        "skip_over_comment",
        "convert_to_int",
        "read_object",
        "re",
        "get_stream_data" if "get_stream_data" in reader else "bytes",
    )
    for name in names:
        monkeypatch.setitem(reader, name, lambda *args: None)
    bare = {name: reader[name] for name in names}

    def counting() -> dict[str, Any]:
        _pdf_bound_pypdf._hold_pypdf_to_the_bound()
        assert EncodedStreamObject.get_data is others
        return {name: reader[name] for name in bare}

    first = counting()
    assert all(first[name] is not bare[name] for name in bare)
    assert hasattr(first["skip_over_whitespace"], _pdf_bound._MARK)
    assert counting() == first


def test_the_content_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of the tokens pypdf matches outside its ``read_object``
    from 7.3.0 goes in over the wrappers a release from before put in
    place without it, once, counts each token matched while a card is
    read, and is left out where pypdf has no such pattern."""
    import re

    structures = vars(_pdf_bound_pypdf.pypdf_structures)
    name = "_CONTENT_STREAM_SIMPLE_TOKEN"
    bare = re.compile(rb" *(\d+)")
    monkeypatch.setitem(structures, name, bare)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    first = structures[name]
    assert first is not bare
    assert hasattr(first, _pdf_bound._MARK)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert structures[name] is first
    assert first.groups == 1
    assert first.match(b"x") is None
    with _pdf_bound._held_to_the_bound() as reading:
        assert first.match(b"12 3").group(1) == b"12"
        assert first.match(b"12 3", 2).group(1) == b"3"
        assert first.match(b"x") is None
    assert reading.parsed == 2
    monkeypatch.delitem(structures, name)
    _pdf_bound_pypdf._hold_pypdf_to_the_bound()
    assert name not in structures


def test_the_hold_on_every_parser_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release of either integration from before held a content parser
    alone, through wrappers of its own: the hold on every parser goes in
    over them, once, and a content parser's own start of an array leaves it
    on a stack that shows as nothing too."""
    from pdfminer.pdfinterp import PDFContentParser
    from pdfminer.pdftypes import PDFStream
    from pdfminer.psparser import PSStackParser

    _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
    others = PDFStream.get_data
    names = ("push", "reset", "start_type", "popall")
    for name in names:
        monkeypatch.setattr(PSStackParser, name, lambda self, *args: None)
    monkeypatch.setattr(PDFContentParser, "start_type", lambda self, *args: None)

    def held() -> list[Any]:
        return [vars(PSStackParser)[name] for name in names] + [
            vars(PDFContentParser)["start_type"]
        ]

    bare = held()

    def holding() -> list[Any]:
        _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
        assert PDFStream.get_data is others
        return held()

    first = holding()
    assert all(new is not old for new, old in zip(first, bare, strict=True))
    assert hasattr(PSStackParser.push, _pdf_bound._MARK)
    assert holding() == first


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_font_written_into_a_form_is_built_once_a_read(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer keeps a font it finds by reference, but builds one written
    into the resources again for each draw, its widths with it, which no
    count saw: 100 000 widths drawn 400 times took 46,7 s."""
    from pdfminer import pdffont

    built: list[object] = []
    init = pdffont.PDFType1Font.__init__

    def counted(font: Any, *args: Any) -> None:
        built.append(font)
        init(font, *args)

    monkeypatch.setattr(pdffont.PDFType1Font, "__init__", counted)
    content = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET " % (b"tariff card text " * 60)
    font = b"<</Type/Font/Subtype/Type1/BaseFont/Custom/Widths[%s]>>" % (b"0 " * 500)
    payload = _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[6 0 R]/Count 1>>",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
            b"<</Type/XObject/Subtype/Form/BBox[0 0 612 792]"
            b"/Resources<</Font<</F1 %s>>>>/Length 1>>\nstream\nn\nendstream" % font,
            b"<</Length %d>>\nstream\n%s\nendstream"
            % (len(content) + 50 * 7, content + b"/X0 Do " * 50),
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 5 0 R"
            b"/Resources<</Font<</F1 3 0 R>>/XObject<</X0 4 0 R>>>>>>",
        )
    )
    assert "tariff card" in extract(payload)
    assert len(built) == 2


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_a_font_a_page_names_but_lacks_is_built_once_a_read(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer builds a font of a new empty dictionary for each font a
    page names but lacks: naming one cost 146 us a token on a Raspberry Pi,
    four times what a token of a Bolt card costs."""
    from pdfminer import pdffont

    built: list[object] = []
    init = pdffont.PDFType1Font.__init__

    def counted(font: Any, *args: Any) -> None:
        built.append(font)
        init(font, *args)

    monkeypatch.setattr(pdffont.PDFType1Font, "__init__", counted)
    content = b"BT /F1 12 Tf 72 720 Td (%s) Tj %s ET" % (
        b"tariff card text " * 60,
        b"/F9 1 Tf " * 100,
    )
    assert "tariff card" in extract(_pdf_of(content, attrs=b""))
    assert len(built) == 2


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_the_steps_pdfminer_takes_are_held(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfminer takes a step of its own for each NUL byte, lone ">" and
    escape in a string or a name, which no token counts: 2 MB of them took
    7,5 s on a Raspberry Pi, in the file itself held only by the download
    cap. Each step counts."""
    monkeypatch.setattr(_pdf_bound, "_MAX_STEPS", 20_000)
    text = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET " % (b"tariff card text " * 60)

    def shapes(n: int) -> tuple[bytes, ...]:
        return (
            _pdf_of(text + b"\0" * n, attrs=b""),
            _pdf_of(text + b"> " * n, attrs=b""),
            _pdf_of(text + (b"(" + b"\\n" * 1000 + b") pop ") * (n // 1000), attrs=b""),
            _pdf_from(
                (
                    b"<</Type/Catalog/Pages 2 0 R>>",
                    b"<</Type/Pages/Kids[4 0 R]/Count 1>>",
                    b"<</Length %d>>\nstream\n%s\nendstream" % (len(text), text),
                    b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 3 0 R "
                    + b"\0" * n
                    + _FONT_RESOURCES
                    + b">>",
                )
            ),
        )

    for payload in shapes(30_000):
        with pytest.raises(ExtractorError, match=r"^PDF has pdfminer take more than"):
            extract(payload)
    for payload in shapes(5_000):
        assert "tariff card" in extract(payload)


@pytest.mark.parametrize("extract", _EVERY_READER)
def test_a_card_is_held_to_a_page_count(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """Each page costs pdfplumber about 15 ms with nothing on it, and pypdf
    1,4 ms: a 2 MB file of 20 000 empty pages took 302 s. The count stops
    the reader listing them, before it holds them all."""
    from pdfminer.pdfpage import PDFPage
    from pypdf import PageObject

    # Held first, so the counting below wraps the hold, not the reverse.
    _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
    monkeypatch.setattr(_pdf_bound, "_MAX_PAGES", 3)
    pages: list[object] = []
    page_object = PageObject.__init__

    def listed(page: PageObject, *args: Any, **kwargs: Any) -> None:
        pages.append(page)
        page_object(page, *args, **kwargs)

    create_pages = PDFPage.create_pages

    def created(document: object) -> Iterator[PDFPage]:
        for page in create_pages(document):  # type: ignore[arg-type]
            pages.append(page)
            yield page

    monkeypatch.setattr(PageObject, "__init__", listed)
    monkeypatch.setattr(PDFPage, "create_pages", created)
    with pytest.raises(ExtractorError, match=r"^PDF has more than 3 pages"):
        extract(_pdf_of(b"", attrs=b"", pages=200))
    # pdfplumber lists them a second time to close them.
    assert len(pages) <= 2 * 3
    with pytest.raises(CardNotReadableError, match="no text layer"):
        extract(_pdf_of(b"", attrs=b"", pages=3))


def test_pdfminer_lays_out_no_paths_while_a_card_is_read() -> None:
    """A card's text is read off its glyphs alone, and its paths were most
    of what a page held: 123 000 segments on a page of a Bolt card."""
    import io

    import pdfplumber

    payload = _pdf_of(b"0 0 m 10 10 l S 0 0 10 10 re f", attrs=b"")
    with (
        _pdf_bound_pdfminer.bounded_pdfminer(),
        pdfplumber.open(io.BytesIO(payload)) as pdf,
    ):
        assert not pdf.pages[0].lines and not pdf.pages[0].rects
    with pdfplumber.open(io.BytesIO(payload)) as pdf:
        assert pdf.pages[0].lines and pdf.pages[0].rects


def test_a_second_copy_of_the_bound_reads_through_the_same_wrappers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live check loads the package again under a name of its own, and
    that copy wrapped the readers again on top of the first, which then
    wrapped them again in turn: a card's charges and objects were counted
    four times over after a few reads. The copy reads through the wrappers
    in place, and is held to its own bound all the same."""
    import importlib.util
    import io
    import sys

    import pdfplumber
    import pypdf
    from pdfminer.pdftypes import PDFStream
    from pdfminer.psparser import PSLiteralTable
    from pypdf.generic import EncodedStreamObject

    _pdf_bound_pdfminer._hold_pdfminer_to_the_bound()
    wrapped = (PDFStream.get_data, EncodedStreamObject.get_data)

    def load(module: Any) -> Any:
        name = f"{module.__name__}_copy"
        spec = importlib.util.spec_from_file_location(name, module.__file__)
        assert spec is not None and spec.loader is not None
        copy = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, copy)
        spec.loader.exec_module(copy)
        return copy

    copy = load(_pdf_bound)
    # The copies of the readers' wrappers import the copy of the bound, as
    # in a package loaded again.
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, _pdf_bound.__name__, copy)
        miner = load(_pdf_bound_pdfminer)
        reader = load(_pdf_bound_pypdf)
    miner._hold_pdfminer_to_the_bound()
    assert (PDFStream.get_data, EncodedStreamObject.get_data) == wrapped
    assert type(PSLiteralTable.dict) is _pdf_bound_pdfminer._Symbols
    assert PSLiteralTable.klass == PSLiteralTable.dict.made
    assert miner._READING is copy._READING is _pdf_bound._READING
    monkeypatch.setattr(copy, "_MAX_DECODED_STREAM_BYTES", 1 << 20)
    payload = _inflating_pdf(2 << 20)
    refused = r"^PDF streams decode to more than 1048576 bytes"
    with pytest.raises(ExtractorError, match=refused), reader.bounded_pypdf():
        pypdf.PdfReader(io.BytesIO(payload)).pages[0].extract_text()
    with (
        pytest.raises(ExtractorError, match=refused),
        miner.bounded_pdfminer(),
        pdfplumber.open(io.BytesIO(payload)) as pdf,
    ):
        pdf.pages[0].extract_text()


@pytest.mark.parametrize("extract", [extract_pdf_text_layout, extract_pdf_text_aligned])
def test_each_page_is_let_go_of_once_read(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[bytes], str]
) -> None:
    """pdfplumber holds every page it laid out until the document is closed,
    so what a card held grew with each page."""
    from pdfplumber.page import Page

    close = Page.close
    order: list[str] = []

    def closed(page: Page) -> None:
        order.append(f"close {page.page_number}")
        close(page)

    layout = Page.layout

    def laid_out(page: Page) -> object:
        if not hasattr(page, "_layout"):
            order.append(f"layout {page.page_number}")
        return layout.fget(page)  # type: ignore[attr-defined]

    monkeypatch.setattr(Page, "close", closed)
    monkeypatch.setattr(Page, "layout", property(laid_out))
    extract(_glyphs_pdf(3, 700))
    assert order[:6] == [
        "layout 1",
        "close 1",
        "layout 2",
        "close 2",
        "layout 3",
        "close 3",
    ]


class _Glyph(dict[str, object]):
    """A glyph pdfplumber can dedupe that counts how often it is compared."""

    compared = 0

    def __eq__(self, other: object) -> bool:
        _Glyph.compared += 1
        return super().__eq__(other)


def test_dedupe_finds_each_glyph_kept_at_once() -> None:
    """pdfplumber puts the glyphs it keeps back in order by looking each one
    up in the page's list: 40 000 glyphs on a page took 303 s. The order,
    duplicates dropped, is as pdfplumber has it."""
    from pdfplumber import utils

    glyphs: list[dict[str, object]] = [
        _Glyph(
            upright=True,
            text=chr(65 + n % 26),
            fontname="F",
            size=9.0,
            doctop=float(n // 50 * 9),
            x0=float(n % 50 * 11),
        )
        for n in range(2000)
    ]
    glyphs[10:10] = [_Glyph(glyphs[5]), _Glyph(glyphs[700])]
    _Glyph.compared = 0
    expected = utils.dedupe_chars(glyphs)
    assert _Glyph.compared > 1_000_000
    _Glyph.compared = 0
    with _pdf_bound_pdfminer.bounded_pdfminer():
        kept = utils.dedupe_chars(glyphs)
    assert _Glyph.compared < 10_000
    assert len(kept) == 2000
    assert [id(glyph) for glyph in kept] == [id(glyph) for glyph in expected]


def test_the_ci_text_cache_key_moves_with_the_render_code() -> None:
    """fixture_text keys what it read on the render code the card archive
    stamps (``card_texts._RENDER_CODE``), and the CI cache key once named only
    part of it: a change to the decode bound restored the old texts under a
    key that did not move, none of them of use, and saved none of the new
    ones."""
    import yaml  # type: ignore[import-untyped]

    from tests import PACKAGE

    root = PACKAGE.parent.parent.resolve()
    workflow = root / ".github" / "workflows" / "test.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["test"]["steps"]
    (key,) = (
        step["with"]["key"]
        for step in steps
        if step.get("with", {}).get("path") == "tmp/fixture_text"
    )
    for code in card_texts._RENDER_CODE:
        assert str(code.resolve().relative_to(root)) in key, code.name


def test_text_mentions_month_tolerates_split_whitespace() -> None:
    months = (
        "januari",
        "februari",
        "maart",
        "april",
        "mei",
        "juni",
        "juli",
        "augustus",
        "september",
        "oktober",
        "november",
        "december",
    )
    # PDF extraction split the month and year across a newline / extra spaces.
    assert text_mentions_month("Tariefkaart mei\n2026 ...", date(2026, 5, 1), months)
    assert text_mentions_month("Tariefkaart mei   2026 ...", date(2026, 5, 1), months)
    # A different month must still not match.
    assert not text_mentions_month(
        "Tariefkaart juni 2026 ...", date(2026, 5, 1), months
    )


def test_parse_sign_covers_canonical_hyphens() -> None:
    # PDF typesetters emit U+2010 / U+2011 for a minus; both must read as
    # negative so a hyphen re-render can't drop a formula's sign.
    for neg in ("-", "‐", "‑", "‒", "–", "—", "−"):
        assert parse_sign(neg) == -1.0
    assert parse_sign("+") == 1.0


# Reads a card of every format; 108 s with none cached on a loaded Raspberry Pi 4.
@pytest.mark.timeout(300)
def test_parse_brussels_osp_across_extractor_formats() -> None:
    # The Brussels providers render the OSP table several different ways
    # (label above vs. beside the value; et/Entre/<= phrasings), but the shared
    # parser must return the same eight bands for each. The open-ended top row
    # is the one that needs care: "Entre 36,01 et 56,00 kVA" and "> 56,01 kVA"
    # both end in a bound near 56, so keying on the number alone made the top
    # row overwrite the one below it.
    from custom_components.be_electricity_prices.providers._parse import (
        parse_brussels_osp,
    )

    expected = {
        "le1_44": 0.0,
        "le6": 13.36,
        "le9_6": 21.37,
        "le13": 26.71,
        "le18": 39.94,
        "le36": 53.30,
        "le56": 106.59,
        "gt56": 173.25,
    }
    for name, layout in (
        ("mega_smart_fixed_b.pdf", False),
        ("engie_dynamic_b.pdf", False),
        ("totalenergies_dynamic_b.pdf", True),
        # Bolt prints a lowercase "Obligations de service publique" header,
        # so the block regex must be case-insensitive.
        ("bolt_fix.pdf", True),
        ("bolt_variable.pdf", True),
    ):
        assert parse_brussels_osp(fixture_text(name, layout=layout)) == expected
    # A card without the OSP block (non-Brussels) yields None.
    assert parse_brussels_osp(fixture_text("mega_smart_fixed_w.pdf")) is None


def _blank_one_page_pdf() -> bytes:
    """A single-page PDF with NO text layer, generated rather than checked in.

    Deliberately takes no argument. The first version accepted a ``text``
    parameter and never drew it (it merged the blank page with itself), so a
    later "short but non-empty card" test would have passed vacuously while
    believing it exercised a real text layer.
    """
    import io

    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_card_with_no_text_layer_raises_a_distinct_error() -> None:
    """An image-only card must raise CardNotReadableError, not the generic
    parse error.

    The distinction is what routes the user to the workaround instead of to
    "the layout changed, please report it", and it has to come from the
    document rather than from a per-supplier flag: a flag encodes one
    month's observation permanently, and Ecofix overwrites its card in
    place every month, so a revert to text would leave the flag lying.
    """
    blank = _blank_one_page_pdf()
    with pytest.raises(CardNotReadableError) as excinfo:
        extract_pdf_text(blank)
    assert "no text layer" in str(excinfo.value)
    # It is still an ExtractorError, so every existing handler keeps working.
    assert isinstance(excinfo.value, ExtractorError)


def test_a_reader_holds_the_text_to_the_floor_it_is_given() -> None:
    """A supplier whose cards run short passes a lower floor of its own, and
    the error says which floor the text missed, for the card archive to hold
    an OCR reading of the same card to it."""
    payload = (FIXTURES / "wasewind_vast_dynamisch_2027-00.pdf").read_bytes()
    assert len(extract_pdf_text_layout(payload).strip()) > 1300
    with pytest.raises(CardNotReadableError) as excinfo:
        extract_pdf_text_layout(payload, min_chars=1500)
    assert excinfo.value.min_chars == 1500
    with pytest.raises(CardNotReadableError) as blank:
        extract_pdf_text(_blank_one_page_pdf())
    assert blank.value.min_chars == _MIN_TEXT_LAYER_CHARS


async def test_a_floor_of_its_own_is_its_own_memo_entry() -> None:
    """The floor decides whether a text comes back at all, so a reader at a
    floor of its own reads under a variant of its own, and the default floor
    keeps the variant every stored text is filed under."""
    payload = (FIXTURES / "wasewind_vast_dynamisch_2027-00.pdf").read_bytes()
    seen: list[str] = []

    async def render(
        variant: str, _url: str, body: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        seen.append(variant)
        return renderer(body)

    with (
        patch.object(
            _pdf, "_fetch_validated_pdf_bytes", AsyncMock(return_value=payload)
        ),
        patch.object(_pdf, "render_pdf", render),
    ):
        await fetch_pdf_text_layout(object(), "https://x.test/a.pdf")  # type: ignore[arg-type]
        await fetch_pdf_text_layout(
            object(),  # type: ignore[arg-type]
            "https://x.test/a.pdf",
            min_text_chars=400,
        )
        with pytest.raises(CardNotReadableError):
            await fetch_pdf_text_layout(
                object(),  # type: ignore[arg-type]
                "https://x.test/a.pdf",
                min_text_chars=1500,
            )
    assert seen == ["layout", "layout:min400", "layout:min1500"]


# The largest image-only card seen, Ecofix's August 2026 one: a supplier's
# own floor must stay above it, or such a card would be read as text.
_LARGEST_IMAGE_ONLY_CARD = 342

_READER_MODES = {
    "fetch_pdf_text": "plain",
    "extract_pdf_text": "plain",
    "fetch_pdf_text_layout": "layout",
    "extract_pdf_text_layout": "layout",
    "fetch_pdf_text_aligned": "aligned",
    "extract_pdf_text_aligned": "aligned",
}

# Fixtures whose prefix is not the name of the module reading them.
_CARD_MODULES = {"creg": "providers/social.py"}


def _card_module(prefix: str) -> Path:
    """The module that reads the ``prefix`` fixtures."""
    from tests import PACKAGE

    path = PACKAGE / _CARD_MODULES.get(prefix, f"providers/{prefix}.py")
    if not path.exists():
        path = PACKAGE / f"{prefix}.py"
    assert path.exists(), f"no module reads the {prefix} fixtures"
    return path


def _text_floor(prefix: str) -> int:
    """The text-layer floor the module behind the ``prefix`` fixtures holds
    its cards to: its own ``MIN_TEXT_CHARS``, else the readers' default."""
    import importlib

    from tests import PACKAGE

    path = _card_module(prefix)
    name = ".".join(path.relative_to(PACKAGE.parent.parent).with_suffix("").parts)
    floor = getattr(importlib.import_module(name), "MIN_TEXT_CHARS", None)
    return _MIN_TEXT_LAYER_CHARS if floor is None else int(floor)


def _reader_modes(prefix: str) -> set[str]:
    """The readers the module behind the ``prefix`` fixtures uses, off its
    syntax tree, so a comment naming one does not count and a reader handed
    over as a render function does."""
    path = _card_module(prefix)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modes = {
        _READER_MODES[name]
        for node in ast.walk(tree)
        if isinstance(node, ast.Name | ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and (name := getattr(node, "id", getattr(node, "attr", None))) in _READER_MODES
    }
    assert modes, f"{path.name} uses no PDF reader"
    return modes


@pytest.mark.timeout(1800)
def test_a_real_card_is_never_mistaken_for_an_image_only_one() -> None:
    """The threshold must clear every card we actually ship.

    Each card is measured with every reader its supplier's module uses, since
    the floor is checked on what that reader returns and the readers differ:
    Wase Wind's 2026 Vast-dynamisch card is 1476 characters through pypdf and
    1270 through the layout reader Wase Wind uses. That card is the least
    texty readable one, against 172 and 342 for the rasterized Ecofix ones,
    which leaves the 600-character line a factor of two of headroom below
    every real card. This asserts the margin rather than the constant, so
    shrinking the threshold toward real data fails here.

    Read through fixture_text, which keeps what it read: extracting every
    fixture here, uncached, takes over fifteen minutes on one worker of a
    Raspberry Pi 5, most of it the layout reader, and runs again on CI after
    every change to the render code.
    """
    from tests import FIXTURES, fixture_text

    def modes(name: str) -> set[str]:
        # EnergyVision's cards from January 2027 are read in plain text alone.
        if re.fullmatch(r"energyvision_\w+_2027-01\.pdf", name):
            return {"plain"}
        return _reader_modes(name.split("_", 1)[0])

    sizes = {
        (path.name, mode): len(
            fixture_text(
                path.name, layout=mode == "layout", aligned=mode == "aligned"
            ).strip()
        )
        for path in sorted(FIXTURES.glob("*.pdf"))
        for mode in sorted(modes(path.name))
    }
    short = [
        (name, mode, size, floor)
        for (name, mode), size in sizes.items()
        if size <= 2 * (floor := _text_floor(name.split("_", 1)[0]))
    ]
    assert not short
    floors = {_text_floor(name.split("_", 1)[0]) for name, _mode in sizes}
    assert min(floors) > _LARGEST_IMAGE_ONLY_CARD


async def test_bom_prefixed_pdf_is_stripped_before_parsing() -> None:
    """`_is_pdf_payload` tolerates a leading UTF-8 BOM so a publisher that
    prepends one is not rejected as "not a PDF". Tolerating it is only half
    the job: pdfplumber cannot parse those bytes and fails them with
    "No /Root object! - Is this really a PDF?", which reads like a corrupt
    card rather than three stray bytes. pypdf recovers on its own, so the
    aligned/layout variants are the ones that need this.
    """
    body = b"\xef\xbb\xbf%PDF-1.7\nrest of the document"
    session = _FakeBodySession(body)
    out = await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
    assert out.startswith(b"%PDF"), "the BOM must not reach the parser"
    assert out == body[3:]


@pytest.mark.parametrize("prefix", [b"\n", b"\r\n", b" \t\n", b"\xef\xbb\xbf\r\n"])
async def test_a_pdf_whose_signature_follows_blank_lines_is_read(
    prefix: bytes,
) -> None:
    """A server that emits a newline ahead of the card had it refused as
    "expected a PDF"; past the BOM, blank space before %PDF is stripped the
    same way, since pdfplumber looks for the signature at byte zero."""
    body = b"%PDF-1.7\nrest of the document"
    session = _FakeBodySession(prefix + body)
    assert (
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
        == body
    )


async def test_a_pdf_without_a_bom_is_returned_untouched() -> None:
    """The strip must key on the BOM, not run unconditionally: taking three
    bytes off an ordinary card would corrupt every supplier at once."""
    body = b"%PDF-1.7\nrest of the document"
    session = _FakeBodySession(body)
    assert (
        await _fetch_validated_pdf_bytes(session, "https://x/card.pdf")  # type: ignore[arg-type]
        == body
    )


# ---- numeric_row: reading a table row rather than matching a literal --------

# The Ecofix Flexy card, as a page image read back by OCR. The consumption
# row's label lost a letter; every figure on the card was read exactly.
_FLEXY_OCR = """Verbruik 1,60
Maandprjs: 11,81 11,81 11,81 11,81
Wallonie
Verwachte jaarprijs: 12,16 12,16 12,16 12,16
Injectie (E cent/kWh)
Maandprijs: 4,32 4,32 4,32
"""


def test_numeric_row_reads_a_row_whose_label_lost_a_letter() -> None:
    """The measured failure: `Maandprjs` for `Maandprijs`.

    The literal this replaces walked past the row and took four figures off
    the Injectie block, which parses clean and bills consumption at the
    feed-in rate: 0,0432 where the card says 0,1181.
    """
    assert numeric_row(
        _FLEXY_OCR, "Maandprijs", 4, after="Verbruik", before="Injectie"
    ) == ["11,81", "11,81", "11,81", "11,81"]


def test_numeric_row_will_not_cross_into_the_next_block() -> None:
    """With the row gone, the answer is nothing, never the neighbouring row.

    This is the whole point. `\\s` matches a newline, so the literal was free
    to collect its four figures from wherever it landed.
    """
    gutted = _FLEXY_OCR.replace("Maandprjs: 11,81 11,81 11,81 11,81\n", "")
    assert (
        numeric_row(gutted, "Maandprijs", 4, after="Verbruik", before="Injectie")
        is None
    )


def test_numeric_row_holds_the_caller_to_the_column_count() -> None:
    """A row offering three figures is not the four-column row the card
    prints, whatever its label says."""
    short = _FLEXY_OCR.replace(
        "Maandprjs: 11,81 11,81 11,81 11,81", "Maandprijs: 11,81 11,81 11,81"
    )
    assert (
        numeric_row(short, "Maandprijs", 4, after="Verbruik", before="Injectie") is None
    )


def test_numeric_row_keeps_the_blocks_apart() -> None:
    """Both blocks carry a Maandprijs row; each lookup gets its own."""
    assert numeric_row(_FLEXY_OCR, "Maandprijs", after="Injectie") == [
        "4,32",
        "4,32",
        "4,32",
    ]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Maandprijs", True),
        ("Maandprjs", True),
        ("Maandpris", True),
        ("Mandprjs", True),
        # Two edits and a digit substituted for a letter is not a reading,
        # it is a guess, and a guess is what must not reach a bill.
        ("M4andprij5", False),
        ("Toeslagen", False),
    ],
)
def test_numeric_row_tolerates_damage_but_not_invention(
    label: str, expected: bool
) -> None:
    text = _FLEXY_OCR.replace("Maandprjs", label)
    got = numeric_row(text, "Maandprijs", 4, after="Verbruik", before="Injectie")
    assert (got is not None) is expected


@pytest.mark.parametrize(
    ("printed", "expected"),
    [
        ("Tarief 11,81 4,32", ["11,81", "4,32"]),
        # A thousands separator and a decimal comma in the same figure. Read
        # as two columns, this row would look three wide and be refused.
        ("Tarief 1.234,56 4,32", ["1.234,56", "4,32"]),
        ("Tarief 1.000.000 20.000", ["1.000.000", "20.000"]),
    ],
)
def test_numeric_row_reads_a_belgian_figure_as_one_column(
    printed: str, expected: list[str]
) -> None:
    assert numeric_row(printed, "Tarief", len(expected)) == expected


def test_numeric_row_without_a_column_count_still_needs_one_row() -> None:
    """Leaving the count open is for cards that vary it; it never licenses
    a match that spans two rows."""
    assert numeric_row("Label: 1,0 2,0\nOther: 3,0", "Label") == ["1,0", "2,0"]


def test_numeric_row_reads_a_label_that_wrapped_above_its_figures() -> None:
    """pdfplumber puts a label too long for its column on its own line and
    leaves the row's figures alone on the next, which is what it does to
    Ecofix's Fluvius West and Zenne-Dijle rows. Read as one row, the way it
    prints on the card."""
    card = (
        "Fluvius Midden-Vlaanderen 53,1314 5,27945 4,77831 18,92 18,92\n"
        "Fluvius West\n"
        "60,5255 6,69853 5,99282 18,92 18,92\n"
    )
    assert numeric_row(card, "Fluvius West", 5) == [
        "60,5255",
        "6,69853",
        "5,99282",
        "18,92",
        "18,92",
    ]


def test_a_bare_figure_line_borrows_no_label_from_a_row_above() -> None:
    """Only a line carrying no figures of its own can be a wrapped label. A
    row that already has its own label keeps it, so a stray figure line under
    a real row cannot be read as that row repeated."""
    card = "Fluvius West 60,5255 6,69853\n1,00 2,00\n"
    assert numeric_row(card, "Fluvius West", 2) == ["60,5255", "6,69853"]


_OSP_FEES = {
    "le1_44": 0.0,
    "le6": 13.36,
    "le9_6": 21.37,
    "le13": 26.71,
    "le18": 39.94,
    "le36": 53.30,
    "le56": 106.59,
    "gt56": 173.25,
}


def test_brussels_osp_reads_the_french_block() -> None:
    card = (
        "Taxe obligations de Service Public (OSP) - €/an\n"
        "<= 1,44 kVA 0,00\n"
        "> 1,44 et <= 6,0 kVA 13,36\n"
        "> 6,00 et <= 9,6 kVA 21,37\n"
        "> 9,60 et <= 13,0 kVA 26,71\n"
        "> 13,00 et <= 18,0 kVA 39,94\n"
        "> 18,00 et <= 36,0 kVA 53,30\n"
        "> 36,00 et <= 56,0 kVA 106,59\n"
        "> 56,00 kVA 173,25\n"
    )
    assert parse_brussels_osp(card) == _OSP_FEES


def test_brussels_osp_reads_the_dutch_block() -> None:
    """Brussels is bilingual and the Dutch cards head the same regulated
    table "Taks openbare dienstverplichtingen (ODV)". Anchored on the French
    wording alone the block went unread, so a Dutch Brussels card priced
    every connection at a zero OSP fee instead of up to 173,25 EUR a year."""
    card = (
        "Taks openbare dienstverplichtingen (ODV) - €/jaar\n"
        "<= 1,44 kVA 0,00\n"
        "> 1,44 en <= 6,0 kVA 13,36\n"
        "> 6,00 en <= 9,6 kVA 21,37\n"
        "> 9,60 en <= 13,0 kVA 26,71\n"
        "> 13,00 en <= 18,0 kVA 39,94\n"
        "> 18,00 en <= 36,0 kVA 53,30\n"
        "> 36,00 en <= 56,0 kVA 106,59\n"
        "> 56,00 kVA 173,25\n"
    )
    assert parse_brussels_osp(card) == _OSP_FEES


def test_a_brussels_card_short_of_a_levy_tier_is_refused() -> None:
    """A tier not read, or the whole table under another heading, billed its
    homes no levy, up to 173,25 EUR a year short, without a word."""
    card = fixture_text("engie_dynamic_b.pdf")
    overlay = parse_sibelga_row(card)
    assert overlay is not None and overlay.brussels_osp_by_tier == _OSP_FEES
    for changed, unread in (
        (card.replace("Obligations de Service", "Contributions de Service"), "le1_44"),
        (card.replace("13,36", "voir au verso"), "le6"),
    ):
        assert changed != card
        with pytest.raises(ExtractorError, match=f"no public service levy .*{unread}"):
            parse_sibelga_row(changed)


def test_brussels_osp_is_none_off_a_card_without_the_block() -> None:
    assert parse_brussels_osp("SIBELGA 9,96 9,96 7,53 7,53 14,73 2,27") is None


def test_the_vreg_ceiling_is_read_from_either_language() -> None:
    """Luminus and Frank state the maximumtarief in a footnote, not a column.

    The regulator caps what a digital-meter connection pays in network
    charges, and ``fees._capped_capacity_annual`` applies it. Cards that
    print it as a column of the DSO table were read; these two state it once
    below the table and it went unread, so the cap never bound on 15
    contracts. It bites where the capacity term dominates, which is a
    low-volume connection on a high peak.
    """
    from custom_components.be_electricity_prices.providers._parse import (
        parse_vreg_network_ceiling,
    )

    french = (
        "le tarif de gestion des données s’élève à 18,56 € par an. Un tarif "
        "maximal de 0,3472738 €/kWh (hors gestion des données) s’applique aux "
        "compteurs digitaux."
    )
    dutch = (
        "* Voor digitale meters geldt een maximumtarief van 0,3472738 EUR/kWh "
        "(excl. databeheer)."
    )
    assert parse_vreg_network_ceiling(french) == pytest.approx(0.3472738)
    assert parse_vreg_network_ceiling(dutch) == pytest.approx(0.3472738)

    # Wrapped across lines by the text layer, as the cards do it.
    assert parse_vreg_network_ceiling(
        "Un tarif\nmaximal de\n0,3472738 €/kWh"
    ) == pytest.approx(0.3472738)

    # A card that does not state it leaves the cap off rather than
    # inventing a ceiling.
    assert parse_vreg_network_ceiling("no ceiling on this card") is None


async def test_a_page_that_is_not_utf8_is_read_not_raised(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page in another charset than it declares (a maintenance page in
    Latin-1) decoded strictly raised UnicodeDecodeError, which is no
    ExtractorError and so escaped every caller that handles one."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    # The local test server speaks plain http, on the loopback.
    monkeypatch.setattr(_pdf, "_refusal", lambda _url, _hosts=None: None)

    async def latin1(_request: web.Request) -> web.Response:
        return web.Response(body=b"Tarif \xe9lectricit\xe9", content_type="text/html")

    app = web.Application()
    app.router.add_get("/", latin1)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        text = await fetch_text(session, str(server.make_url("/")))
    assert text == "Tarif �lectricit�"


class _Declaring:
    """An answer whose Content-Type declares ``charset``."""

    content_length = None

    def __init__(self, body: bytes, charset: str | None) -> None:
        declared = "text/html" if charset is None else f"text/html; charset={charset}"
        self.headers = {"Content-Type": declared}
        self.content = FakeBody(body)


async def test_a_body_declaring_a_slow_codec_is_read_as_utf8() -> None:
    """The charset a page declared was decoded in on the event loop, whatever
    it named, and punycode is quadratic: 200 kB of it held the loop for
    seconds on a Raspberry Pi."""
    body = b"-" + b"a" * 200_000
    started = time.perf_counter()
    text = await _pdf.read_text_capped(_Declaring(body, "punycode"), "u")  # type: ignore[arg-type]
    assert time.perf_counter() - started < 0.5
    assert text == body.decode("ascii")


@pytest.mark.parametrize(
    ("declared", "body", "text"),
    [
        ("iso-8859-1", b"Tarif \xe9lectricit\xe9", "Tarif électricité"),
        ("latin-1", b"\xe9", "é"),
        ("windows-1252", b"\x80 par kWh", "€ par kWh"),
        ("CP1252", b"\x80", "€"),
        ("us-ascii", b"Tarif", "Tarif"),
        ("UTF-8", "électricité".encode(), "électricité"),
        (None, "électricité".encode(), "électricité"),
        # Unknown to Python, without a replace handler, or another codec:
        # each reads as UTF-8, what does not decode replaced.
        ("utf8mb4", b"\xe9t\xc3\xa9", "\ufffdt\xe9"),
        ("idna", "électricité".encode(), "électricité"),
        ("utf-16", "électricité".encode(), "électricité"),
    ],
)
async def test_a_body_is_read_in_a_common_charset_it_declares(
    declared: str | None, body: bytes, text: str
) -> None:
    assert await _pdf.read_text_capped(_Declaring(body, declared), "u") == text  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("header", "codec"),
    [
        ('text/html;charset="ISO-8859-1"', "iso8859-1"),
        ("text/html; Charset = utf-8; x=1", "utf-8"),
        ("", "utf-8"),
        # aiohttp's own reading raised on these two.
        ("text/html; charset=latin-1; x*", "iso8859-1"),
        ("text/html; charset=utf\0-8", "utf-8"),
        # And took seconds on these.
        ("text/html" + ";" * 8000, "utf-8"),
        ("text/html" + "; charset " * 8000, "utf-8"),
    ],
)
def test_a_content_type_is_read_whatever_it_holds(header: str, codec: str) -> None:
    started = time.process_time()
    assert _pdf._charset(header) == codec
    assert time.process_time() - started < 0.1


class _NoRequestSession:
    def get(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("an http address was requested")

    head = get


@pytest.mark.parametrize("pdf", [True, False])
async def test_an_http_link_is_refused_before_it_is_requested(pdf: bool) -> None:
    """Trevion and Aspiravi take the links their listing prints as they are,
    and the redirect guard only looked at a chain that started on https, so
    an http link redirected to a LAN address was read."""
    url = "http://trevion.be/a.pdf"
    session = _NoRequestSession()
    fetch = (
        _fetch_validated_pdf_bytes(session, url)  # type: ignore[arg-type]
        if pdf
        else fetch_text(session, url)  # type: ignore[arg-type]
    )
    with pytest.raises(ExtractorError, match="not an https address"):
        await fetch


class _HeadAnswer:
    """A session answering every HEAD with a 200 of one content type."""

    status = 200

    def __init__(self, content_type: str) -> None:
        self.headers = {"Content-Type": content_type}

    def head(self, *_args: object, **_kwargs: object) -> _HeadAnswer:
        return self

    async def __aenter__(self) -> _HeadAnswer:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.mark.parametrize(
    ("content_type", "there"),
    [
        ("application/pdf", True),
        ("application/octet-stream", True),
        ("", True),
        ("text/html; charset=utf-8", False),
        ("Text/HTML", False),
    ],
)
async def test_a_web_page_answering_a_head_is_no_card(
    content_type: str, there: bool
) -> None:
    """Mega's CDN answers 200 with a web page for a card it does not hold, to
    a HEAD as to a download, and both say so in the same words."""
    session = _HeadAnswer(content_type)
    url = "https://my.mega.be/resources/tarif/a.pdf"
    assert await head_ok(session, url) is there  # type: ignore[arg-type]
    if not there:
        with pytest.raises(ExtractorError) as err:
            await head_or_raise(session, url)  # type: ignore[arg-type]
        assert is_missing_card_error(str(err.value))


async def test_an_http_link_is_not_probed() -> None:
    url = "http://aspiravi.be/a.pdf"
    session = _NoRequestSession()
    assert await head_freshness_key(session, url) is None  # type: ignore[arg-type]
    with pytest.raises(ExtractorError, match="not an https address"):
        await head_or_raise(session, url)  # type: ignore[arg-type]
    assert not await head_ok(session, url)  # type: ignore[arg-type]


def test_the_render_stamp_covers_every_reader_and_no_download_code() -> None:
    """A stored text is served again only to the render code that made it
    (``card_texts._RENDER_CODE``): every reader must live in a module the
    stamp hashes, and the download code must not, or a change to how a card
    is fetched would render the whole archive again."""
    hashed = {path.resolve() for path in card_texts._RENDER_CODE}
    for reader in (extract_pdf_text, extract_pdf_text_layout, extract_pdf_text_aligned):
        source = inspect.getsourcefile(reader)
        assert source is not None and Path(source).resolve() in hashed, reader.__name__
    source = inspect.getsourcefile(fetch_pdf_text)
    assert source is not None and Path(source).resolve() not in hashed


def test_a_render_of_ours_logs_what_pypdf_skips_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """energie.be's November 2026 cards write a few ToUnicode entries as
    five hex digits, which pypdf skips with a WARNING each time it reads
    them (#165). Read by us, the card logs none of them above debug and its
    text is the same; read by anything else, pypdf logs them as before."""
    payload = (FIXTURES / "energiebe_variable_nov.pdf").read_bytes()
    caplog.set_level(logging.DEBUG)
    text = asyncio.run(_pdf.render_pdf("plain", "card", payload, extract_pdf_text))
    pypdf_warnings = [
        r
        for r in caplog.records
        if r.name.startswith("pypdf") and r.levelno >= logging.WARNING
    ]
    assert pypdf_warnings == []
    assert any(
        r.name == _render_thread.__name__
        and r.levelno == logging.DEBUG
        and "Odd-length" in r.getMessage()
        for r in caplog.records
    )
    caplog.clear()
    assert asyncio.run(asyncio.to_thread(extract_pdf_text, payload)) == text
    assert any(
        r.name == "pypdf._cmap" and r.levelno == logging.WARNING for r in caplog.records
    )


def test_the_unit_a_card_states_is_the_nearest_statement_of_it() -> None:
    """The last statement before the figure wins, else the first after it,
    each within its own reach; a card stating none there answers None."""
    import re

    from custom_components.be_electricity_prices.providers._parse import (
        stated_unit,
    )

    unit = re.compile(r"\((c€/kWh|€/MWh)\)")
    text = "Index (€/MWh) 174,19 Formule (c€/kWh) 0,116 * Belpex + 2 (€/MWh)"
    figure = text.index("0,116"), text.index("0,116") + 5
    assert stated_unit(text, unit, figure, before=30) == "c€/kWh"
    assert stated_unit(text, unit, figure, before=5, after=30) == "€/MWh"
    assert stated_unit(text, unit, figure, before=5, after=5) is None
    assert stated_unit(text, unit, figure) is None


def test_of_several_statements_the_nearest_is_taken() -> None:
    """Of several statements within a reach, the last one ahead of the figure
    is taken, or the first one behind it."""
    import re

    from custom_components.be_electricity_prices.providers._parse import (
        stated_unit,
    )

    unit = re.compile(r"\((c€/kWh|€/MWh)\)")
    text = "(€/MWh) (c€/kWh) 0,1001 (€/MWh) (c€/kWh)"
    figure = text.index("0,1001"), text.index("0,1001") + 6
    assert stated_unit(text, unit, figure, before=30) == "c€/kWh"
    assert stated_unit(text, unit, figure, after=30) == "€/MWh"


def test_a_statement_across_the_edge_of_its_reach_is_not_read() -> None:
    """A statement counts only where it lies wholly within its reach: one
    running across the edge of it is none there, never a unit cut short."""
    import re

    from custom_components.be_electricity_prices.providers._parse import (
        stated_unit,
    )

    unit = re.compile(r"exprimé en\s+([^\s.]+)")
    text = "0,1001 x TTF + 0,52 Le résultat est un montant exprimé en c€/kWh."
    figure = 0, text.index(" Le")
    reach = text.index("c€/kWh") + len("c€/kWh") - figure[1]
    assert stated_unit(text, unit, figure, after=reach) == "c€/kWh"
    for cut in range(1, 6):
        assert stated_unit(text, unit, figure, after=reach - cut) is None
    inside = text.index("kWh")
    assert stated_unit(text, unit, (inside, inside + 3), before=60) is None


def test_a_unit_statement_is_looked_for_within_its_reach_only() -> None:
    """A call costs its reach, not the rest of the card: a pattern that may
    start on any blank, after a figure followed by a long run of them, would
    otherwise be tried again from every blank of the run."""
    import re
    import time

    from custom_components.be_electricity_prices.providers._parse import (
        stated_unit,
    )

    unit = re.compile(r"[^\S\n]*(\S+)")
    text = "0,1" + " " * 100_000 + "\n0,1"
    started = time.perf_counter()
    assert stated_unit(text, unit, (0, 3), after=12) is None
    assert stated_unit(text, unit, (len(text) - 3, len(text)), before=12) is None
    assert time.perf_counter() - started < 2.0


def test_a_formula_gives_back_the_price_its_card_prints() -> None:
    from custom_components.be_electricity_prices.providers._parse import (
        formula_gives,
    )

    # Cociter's November 2026 card: (0,075 x BELIX + 5) c€/kWh before VAT at
    # BELIX 174,19 EUR/MWh, printed 19,1481 c€/kWh with 6% VAT.
    assert formula_gives(19.1481 / 1.06, 0.075, 174.19, 5.0, tolerance=0.001)
    assert not formula_gives(19.1481 / 1.06, 0.75, 174.19, 5.0, tolerance=0.001)
    assert not formula_gives(19.1481 / 1.06, 0.075, 174.19, 0.5, tolerance=0.001)


def test_a_price_printed_near_zero_is_held_to_its_rounding() -> None:
    """A feed-in formula crossing zero in a month of low prices prints a few
    hundredths of a cent, which its rounding puts out by more than any share
    of it; ``floor`` allows that much and no more."""
    from custom_components.be_electricity_prices.providers._parse import (
        formula_gives,
    )

    # 0,095 x 26,8 - 2,5 gives 0,046 c€/kWh, printed 0,05.
    assert not formula_gives(0.05, 0.095, 26.8, -2.5, tolerance=0.02)
    assert formula_gives(0.05, 0.095, 26.8, -2.5, tolerance=0.02, floor=0.005)
    assert not formula_gives(0.05, 0.95, 26.8, -2.5, tolerance=0.02, floor=0.005)


def _referred_pdf(shape: str, references: int, entries: int) -> bytes:
    """One array of ``entries`` named ``references`` times: by a page's box,
    by the document's title, by the widths of a font, or as the widths or
    the encoding of a font each."""
    text = b"BT /F1 9 Tf 1 0 0 1 30 800 Tm (%s) Tj /G0 9 Tf (AB) Tj ET" % (
        b"Prijs " * 150
    )
    item = b"/a" if shape == "encodings" else b"5"
    array = b"[" + b" ".join([item] * entries) + b"]"
    first = b"7 0 R" if shape == "widths" else b"1 7 0 R"
    listed = (
        b"[" + b" ".join([first if shape != "box" else b"7 0 R"] * references) + b"]"
    )
    simple = b"<</Type/Font/Subtype/Type1/BaseFont/X/FirstChar 0/LastChar 255%s>>"
    font = {
        "widths": simple % b"/Widths 7 0 R",
        "encodings": simple
        % b"/Widths[500]/Encoding<</Type/Encoding/Differences 7 0 R>>",
        "box": simple % b"/Widths[500]",
        "cid": b"<</Type/Font/Subtype/Type0/BaseFont/X/Encoding/Identity-H/DescendantFonts"
        b"[<</Type/Font/Subtype/CIDFontType2/BaseFont/X/CIDSystemInfo<</Registry(Adobe)"
        b"/Ordering(Identity)/Supplement 0>>/W 6 0 R>>]>>",
    }[shape]
    fonts = references if shape in ("widths", "encodings") else 1
    names = b" ".join(b"/G%d %d 0 R" % (n, 8 + n) for n in range(fonts))
    return _pdf_from(
        (
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]%s/Contents 4 0 R"
            b"/Resources<</Font<</F1 5 0 R %s>>>>>>"
            % (b"/CropBox 6 0 R" if shape == "box" else b"", names),
            b"<</Length %d>>\nstream\n%s\nendstream" % (len(text), text),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
            listed,
            array,
            *(font,) * fonts,
        )
    )


@pytest.mark.parametrize("shape", ["box", "cid", "widths", "encodings"])
def test_an_array_counts_at_each_reference_to_it(shape: str) -> None:
    """A reader copies or walks it again each time, where it counted where
    it is written alone: a box naming one of 19 000 numbers 3000 times took
    57 s and 1,4 GB, from a 62 kB file."""
    started = time.process_time()
    with pytest.raises(ExtractorError, match="parse more than 3000000 objects"):
        extract_pdf_text_layout(_referred_pdf(shape, 400, 19_000))
    assert time.process_time() - started < 10.0
    if shape != "box":
        assert "Prijs" in extract_pdf_text_layout(_referred_pdf(shape, 4, 200))


def test_an_array_pypdf_reads_counts_at_each_reference_to_it() -> None:
    with pytest.raises(ExtractorError, match="parse more than 3000000 objects"):
        extract_pdf_text(_referred_pdf("encodings", 400, 19_000))
    assert "Prijs" in extract_pdf_text(_referred_pdf("encodings", 4, 200))


def test_the_reference_count_is_put_over_wrappers_that_lack_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It goes in over the wrappers a release from before put in place
    without it, once, and counts an array each time it is named."""
    from pdfminer.pdftypes import PDFObjRef
    from pypdf.generic import IndirectObject

    named = [1, [2, {"a": [3, 4]}]]
    for kind, name, hold in (
        (PDFObjRef, "resolve", _pdf_bound_pdfminer._hold_pdfminer_to_the_bound),
        (IndirectObject, "get_object", _pdf_bound_pypdf._hold_pypdf_to_the_bound),
    ):
        hold()
        monkeypatch.setattr(kind, name, lambda self: named)
        hold()
        first = vars(kind)[name]
        hold()
        assert vars(kind)[name] is first
        assert first(None) is named
        with _pdf_bound._held_to_the_bound() as reading:
            assert first(None) is named
            assert first(None) is named
        assert reading.parsed == 14
