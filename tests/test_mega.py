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

"""Mega PDF extractor tests against April 2026 fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices import cohort, cohort_green
from custom_components.be_electricity_prices.const import FLUVIUS_KEYS, REGIONS
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers import _mega_cards as cards_mod
from custom_components.be_electricity_prices.providers import _mega_days as days_mod
from custom_components.be_electricity_prices.providers import _mega_green as green_mod
from custom_components.be_electricity_prices.providers import (
    _mega_overlays as overlays_mod,
)
from custom_components.be_electricity_prices.providers import _mega_settle as settle_mod
from custom_components.be_electricity_prices.providers import mega as mega_mod
from custom_components.be_electricity_prices.providers._mega_days import listed_cards
from custom_components.be_electricity_prices.providers._rates import (
    DynamicRates,
    FixedRates,
    ImpactRates,
    SpotMonthlyRates,
    VariableRates,
)
from custom_components.be_electricity_prices.providers._resolve import (
    resolve_direct_debit,
)
from custom_components.be_electricity_prices.providers._validity import label_month_end
from custom_components.be_electricity_prices.providers.base import (
    DsoOverlay,
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.mega import (
    _resolve_pdf_url,
    parse_snapshot,
)
from custom_components.be_electricity_prices.providers.mega import fetch as mega_fetch
from custom_components.be_electricity_prices.signing_month import (
    _signed_as,
    credited_from,
)
from custom_components.be_electricity_prices.welcome_credit import (
    grants_a_welcome_credit,
)
from tests import FIXTURES, fixture_text, make_entry, make_snapshot

_CDN = "https://my.mega.be/resources/tarif/Mega-FR-EL-"


class _Cdn:
    """Mega's CDN holding ``cards``, by the end of their name: any other name
    answers a HEAD and a download with a web page."""

    def __init__(self, cards: Mapping[str, str | ExtractorError]) -> None:
        self._cards = cards
        self.asked: list[str] = []
        self.read: list[str] = []
        self.most_at_once = 0
        self._asking = 0

    async def head(self, _session: object, url: str, **_kw: object) -> None:
        self.asked.append(url.removeprefix(_CDN))
        self._asking += 1
        self.most_at_once = max(self.most_at_once, self._asking)
        await asyncio.sleep(0)
        self._asking -= 1
        self._card(url)

    async def fetch(self, _session: object, url: str, **_kw: object) -> str:
        self.read.append(url.removeprefix(_CDN))
        return self._card(url)

    def _card(self, url: str) -> str:
        card = self._cards.get(url.removeprefix(_CDN))
        if card is None:
            raise ExtractorError(f"expected a PDF, got a web page, at {url}")
        if isinstance(card, ExtractorError):
            raise card
        return card


@contextlib.contextmanager
def _cdn(
    cards: Mapping[str, str | ExtractorError], listed: str | None = None, *also: str
) -> Iterator[_Cdn]:
    """Mega's site holding ``cards``, its listing linking ``listed`` as Smart
    Fixed's, and ``also`` for other products, or nothing."""
    cdn = _Cdn(cards)
    link = f'<a data-product-element="Smart Fixed" href="{_CDN}{listed}">'
    link += "".join(f'<a href="{_CDN}{name}">' for name in also)
    with (
        patch.object(
            mega_mod,
            "_fetch_listing_html",
            new=AsyncMock(return_value=link if listed else ""),
        ),
        patch.object(days_mod, "head_or_raise", new=cdn.head),
        patch.object(mega_mod, "fetch_pdf_text", new=cdn.fetch),
    ):
        yield cdn


def test_mega_is_registered() -> None:
    assert "mega" in EXTRACTORS
    assert EXTRACTORS["mega"].label == "Mega"
    contract_ids = {c.id for c in EXTRACTORS["mega"].contracts}
    # Spot-check the flagship products.
    assert "mega_smart_fixed" in contract_ids
    assert "mega_smart_flex" in contract_ids
    assert "mega_dynamic" in contract_ids
    # Zen Fixed was off the residential listing for the August 2026 card only
    # and came back for September, in all three regions.
    assert "mega_zen_fixed" in contract_ids
    # Off-peak Fixed was pulled in July 2026 and came back for the August card.
    assert "mega_offpeak_fixed" in contract_ids
    assert "mega_pro_offpeak_fixed" in contract_ids
    # Mega Cap was discontinued with the September 2026 cards, residential and
    # B2B together: no listing block in any region and the CDN serves its HTML
    # stub for the September filename of both editions.
    assert "mega_cap" not in contract_ids
    assert "mega_pro_cap" not in contract_ids
    # Eleven residential products, plus the ten professional editions.
    assert len(contract_ids) == 21


def test_listing_url_finder_picks_electricity_for_region() -> None:
    listing = (FIXTURES / "mega_listing.html").read_text()
    cards = listed_cards(listing)
    url = cards["Smart Fixed", "WL"]
    assert url.startswith("https://my.mega.be/resources/tarif/")
    assert "Mega-FR-EL-B2C-WL-" in url
    assert url.endswith("Smart2204-Fixed.pdf")
    # The same listing has gas variants and other regions; they must NOT
    # match Smart Fixed/Wallonia.
    assert "NG" not in url
    assert ("Bogus Product", "WL") not in cards


def test_resolver_returns_direct_url_when_block_present() -> None:
    # When the listing carries the requested region's block, the resolver
    # is a pass-through of listed_cards: no rewrite, byte-identical.
    listing = (FIXTURES / "mega_listing.html").read_text()
    url = listed_cards(listing)["Dynamic", "WL"]
    assert _resolve_pdf_url(listing, "Dynamic", "WL") == url


def test_resolver_falls_back_to_sibling_region_when_block_missing() -> None:
    # Reproduce #42: Mega dropped the Wallonia Dynamic block from the
    # listing while the card PDF stayed published. The three regional
    # editions differ only by the -B2C-<REGION>- filename segment, so the
    # resolver must rewrite a surviving sibling's URL to the Wallonia code.
    listing = (FIXTURES / "mega_listing.html").read_text()
    gapped = re.sub(
        r'<a data-product-element="Dynamic"[^>]*Mega-FR-EL-B2C-WL-[^<]*</a>',
        "",
        listing,
    )
    cards = listed_cards(gapped)
    assert ("Dynamic", "WL") not in cards
    assert ("Dynamic", "VL") in cards
    resolved = _resolve_pdf_url(gapped, "Dynamic", "WL")
    assert (
        resolved
        == "https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-WL-042026-Dynamic0104.pdf"
    )


def test_resolver_returns_none_when_no_region_has_the_product() -> None:
    listing = (FIXTURES / "mega_listing.html").read_text()
    assert _resolve_pdf_url(listing, "Bogus Product", "WL") is None


@pytest.mark.parametrize("asks", ["the card", "a signing day"])
async def test_a_page_naming_products_it_links_no_card_of_is_read_once(
    asks: str,
) -> None:
    """Searched for each product and region in turn, a page of 8 MiB held Home
    Assistant's event loop for a minute."""
    names = {c.product_name for c in mega_mod._CONTRACTS}
    page = "".join(f'<a data-product-element="{name}" ' for name in sorted(names))
    page = page.replace("Cosy Flex", "Cosy") + " " * 8_000_000
    listing = AsyncMock(return_value=page)
    started = time.perf_counter()
    with _cdn({}), patch.object(mega_mod, "_fetch_listing_html", new=listing):
        if asks == "the card":
            with pytest.raises(ExtractorError, match="no listing entry"):
                await mega_fetch(None, "mega_cosy_flex", "wallonia")  # type: ignore[arg-type]
        else:
            page = await mega_mod._fetch_listing_html(None)  # type: ignore[arg-type]
            assert not await mega_mod.holds_a_listed_card(None, page)  # type: ignore[arg-type]
    assert time.perf_counter() - started < 2.0


async def test_a_past_month_is_the_newest_card_mega_issued_in_it(freezer: Any) -> None:
    """Smart Fixed's card of April 2026 came out on the 1st, the 8th and the
    22nd, when its price went from 18,40 to 17,12 c/kWh. The month was asked
    for under the day the listing shows today, else under the 1st, whatever
    was issued since."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    text = fixture_text("mega_smart_fixed_w.pdf")
    april = "B2C-WL-042026-Smart{}04-Fixed.pdf"
    issued = {april.format(day): text for day in ("01", "08", "22")}
    with _cdn(issued, "B2C-WL-062026-Smart1306-Fixed.pdf") as cdn:
        snap = await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_smart_fixed",
            "wallonia",
            date(2026, 4, 1),
        )
    assert snap is not None
    assert snap.source_url == _CDN + april.format("22")
    assert cdn.read == [april.format("22")]
    # The card of the 1st first, then every other day of the month.
    assert cdn.asked == [april.format(f"{day:02d}") for day in range(1, 31)]
    assert cdn.most_at_once == 8


async def test_the_running_month_is_asked_up_to_today(freezer: Any) -> None:
    freezer.move_to("2026-08-10 12:00:00+02:00")
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    august = "B2B-WL-082026-Smart{}08-Fixed.pdf"
    with _cdn({august.format(day): text for day in ("01", "08", "15")}) as cdn:
        snap = await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_pro_smart_fixed",
            "wallonia",
            date(2026, 8, 1),
        )
    assert snap is not None
    assert snap.source_url == _CDN + august.format("08")
    assert cdn.asked == [august.format(f"{day:02d}") for day in range(1, 11)]


async def test_a_day_that_did_not_answer_is_not_a_day_without_a_card(
    freezer: Any,
) -> None:
    """Taken for one, the month would be kept on the card before it."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    april = "B2C-WL-042026-Smart{}04-Fixed.pdf"
    with (
        _cdn(
            {
                april.format("01"): "an older card",
                april.format("22"): ExtractorError("network error fetching: Timeout"),
            },
            "B2C-WL-062026-Smart0106-Fixed.pdf",
        ) as cdn,
        pytest.raises(ExtractorError, match="network error fetching"),
    ):
        await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_smart_fixed",
            "wallonia",
            date(2026, 4, 1),
        )
    assert cdn.read == []


async def test_a_month_with_no_card_of_the_1st_is_not_searched(freezer: Any) -> None:
    """Every month of a product has one, so a month before the product costs
    the card archive two requests more, not thirty."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    with _cdn({}, "B2C-WL-062026-Smart0106-Fixed.pdf") as cdn:
        snap = await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_smart_fixed",
            "wallonia",
            date(2024, 1, 1),
        )
    assert snap is None
    undated = "B2C-WL-012024-Smart-Fixed.pdf"
    assert cdn.asked == ["B2C-WL-012024-Smart0101-Fixed.pdf", undated]
    assert cdn.read == [undated]


@pytest.mark.parametrize(
    ("name", "undated"),
    [
        ("122025-Zen0112-Fix", ["122025-Zen-Fix"]),
        ("082025-Online0108-Green", ["082025-Online-Green"]),
        ("022025-Cosy0102", ["022025-Cosy"]),
        ("092026-SME0109-ND-Fixed", ["092026-SME-ND-Fixed"]),
        # A name with no day is asked for once.
        ("092026-Offpeak-Bi-Var", []),
    ],
)
def test_the_names_without_a_day_follow(name: str, undated: list[str]) -> None:
    urls = [f"{_CDN}B2C-WL-{n}.pdf" for n in (name, *undated)]
    assert days_mod.with_undated(urls[:1]) == urls


async def test_a_card_filed_without_its_day_is_found(freezer: Any) -> None:
    """Zen Fixed is a price for three years, first sold in February 2026 on a
    card whose name has no day. Never asked for by that name, it was missing,
    and a contract signed on it at 15,48 c/kWh was billed at the current card's
    price, 23,31 in December."""
    freezer.move_to("2026-12-24 12:00:00+01:00")
    text = (FIXTURES / "archive_text_mega_zen_fixed_v_2026-02.txt").read_text(
        encoding="utf-8"
    )
    card = "B2C-VL-022026-Zen-Fixed.pdf"
    with _cdn({card: text}) as cdn:
        snap = await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_zen_fixed",
            "flanders",
            date(2026, 2, 1),
        )
    dated = "B2C-VL-022026-Zen0102-{}.pdf"
    assert cdn.asked == [dated.format("Fixed"), dated.format("Fix"), card]
    assert snap is not None
    assert snap.source_url == _CDN + card
    assert isinstance(snap.energy, FixedRates)
    assert (
        snap.energy.single,
        snap.energy.peak,
        snap.energy.offpeak,
        snap.energy.yearly_fixed_fee,
    ) == pytest.approx((0.1548, 0.1672, 0.1439, 68.9))


def test_a_card_that_prints_no_price_is_refused() -> None:
    """Mega filed a draft of Zen Fixed's card in January 2026, before it sold
    any, with every kWh and the fee at 0."""
    text = (FIXTURES / "archive_text_mega_zen_fixed_v_2026-01.txt").read_text(
        encoding="utf-8"
    )
    with pytest.raises(ExtractorError, match="energy block"):
        parse_snapshot("mega_zen_fixed", text, "flanders")


async def test_the_month_the_listing_shows_is_not_served_as_a_past_one(
    freezer: Any,
) -> None:
    """Whatever day its newest card came out on."""
    freezer.move_to("2026-04-25 12:00:00+02:00")
    april = "B2C-WL-042026-Smart{}04-Fixed.pdf"
    cards = {april.format(day): "a card" for day in ("01", "22")}
    with _cdn(cards, april.format("22")) as cdn:
        snap = await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_smart_fixed",
            "wallonia",
            date(2026, 4, 1),
        )
    assert snap is None
    assert cdn.asked == cdn.read == []


async def test_a_month_settles_on_the_next_months_card_of_the_1st(
    freezer: Any,
) -> None:
    """One issued later that month states the same figures for this one, so
    the days are not asked for. With the listing on the April re-issue,
    Cosy0804, February was asked for as Cosy0802, which does not exist:
    January and April 2026 of Cosy Flex were filed with no settlement that
    way, April billing 15,34 c/kWh where the May card states 13,81."""
    freezer.move_to("2026-04-25 12:00:00+02:00")
    listing = (FIXTURES / "mega_listing.html").read_text()
    contract = mega_mod._CONTRACTS_BY_ID["mega_cosy_flex"]
    february = "B2C-VL-022026-Cosy0102.pdf"
    with (
        _cdn({february: ExtractorError("a card that does not read")}) as cdn,
        patch.object(
            mega_mod, "_fetch_listing_html", new=AsyncMock(return_value=listing)
        ),
    ):
        assert (
            await mega_mod._realized_rates_for_month(
                None,  # type: ignore[arg-type]
                contract,
                "flanders",
                "VL",
                date(2026, 1, 1),
            )
            is None
        )
    assert "-Cosy0804.pdf" in listing
    assert cdn.asked == [february]


@pytest.mark.parametrize(
    ("listed", "day", "name"),
    [
        ("042026-Smart2204-Fixed", date(2026, 3, 1), "032026-Smart0103-Fixed"),
        ("122026-Cosy1112", date(2026, 12, 1), "122026-Cosy0112"),
        ("012026-Cosy0101", date(2025, 12, 31), "122025-Cosy3112"),
        ("092026-Online0109-Green", date(2026, 9, 10), "092026-Online1009-Green"),
        ("122026-SME0112-ND-Fixed", date(2026, 12, 5), "122026-SME0512-ND-Fixed"),
        # No day in the name.
        (
            "092026-Offpeak-Impact-Var",
            date(2026, 10, 7),
            "102026-Offpeak-Impact-Var",
        ),
    ],
)
def test_a_cards_name_on_another_day(listed: str, day: date, name: str) -> None:
    base = f"{_CDN}B2C-WL-"
    assert days_mod.issued_on(f"{base}{listed}.pdf", day) == f"{base}{name}.pdf"


@pytest.mark.parametrize("url", ["https://my.mega.be/122026-Cosy1112", "", "x.pdf"])
def test_a_name_that_gives_no_month_is_left_as_it_is(url: str) -> None:
    assert days_mod.issued_on(url, date(2026, 3, 1)) == url


async def test_a_card_filed_under_two_spellings_is_followed_under_the_first() -> None:
    """From March to September 2026 Zen Fixed had a card "-Fixed", which the
    listing linked, and one "-Fix" with another discount, which alone came
    out again on 15 May."""
    name = "B2C-WL-052026-Zen{}05-{}.pdf"
    urls = [_CDN + name.format("01", variant) for variant in ("Fixed", "Fix")]
    later = _CDN + name.format("15", "Fix")
    both = {url.removeprefix(_CDN): "a card" for url in (*urls, later)}
    may = date(2026, 5, 31)
    with _cdn(both):
        assert await days_mod.issued_cards(None, urls, may) == {  # type: ignore[arg-type]
            date(2026, 5, 1): urls[0]
        }
    del both[urls[0].removeprefix(_CDN)]
    with _cdn(both):
        assert await days_mod.issued_cards(None, urls, may) == {  # type: ignore[arg-type]
            date(2026, 5, 1): urls[1],
            date(2026, 5, 15): later,
        }


async def test_a_card_whose_name_holds_no_day_is_asked_for_once() -> None:
    name = "B2C-WL-122026-Offpeak-Impact-Var.pdf"
    with _cdn({name: "a card"}) as cdn:
        issued = await days_mod.issued_cards(
            None,  # type: ignore[arg-type]
            [_CDN + name],
            date(2026, 12, 31),
        )
    assert issued == {date(2026, 12, 1): _CDN + name}
    assert cdn.asked == [name]


async def _signed(day: date, contract: str = "mega_smart_fixed") -> Any:
    """The card ``contract`` is on for a Walloon household that signed it on
    ``day``."""
    return await mega_mod.fetch_on_day(
        None,  # type: ignore[arg-type]
        contract,
        "wallonia",
        day,
    )


@pytest.mark.parametrize(
    ("signed", "card", "sold_on"),
    [
        (1, "01", "2026-04-01 to 2026-04-07"),
        (7, "01", "2026-04-01 to 2026-04-07"),
        (8, "08", "2026-04-08 to 2026-04-21"),
        (21, "08", "2026-04-08 to 2026-04-21"),
        (22, "22", "2026-04-22 to 2026-04-30"),
        (30, "22", "2026-04-22 to 2026-04-30"),
    ],
)
async def test_a_signing_card_is_the_one_in_force_that_day(
    freezer: Any, signed: int, card: str, sold_on: str
) -> None:
    """Smart Fixed of April 2026 was sold at 18,40 c/kWh up to the 21st and at
    17,12 from the 22nd, with another discount from the 8th. All three cards
    say "avril 2026", so the days each was sold on tell them apart."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    text = fixture_text("mega_smart_fixed_w.pdf")
    april = "B2C-WL-042026-Smart{}04-Fixed.pdf"
    issued = {april.format(day): text for day in ("01", "08", "22")}
    with _cdn(issued, "B2C-WL-062026-Smart0106-Fixed.pdf") as cdn:
        snap = await _signed(date(2026, 4, signed))
    assert snap is not None
    assert snap.source_url == _CDN + april.format(card)
    assert cdn.read == [april.format(card)]
    assert snap.publication_label == sold_on
    assert label_month_end(snap.publication_label) is None
    assert EXTRACTORS["mega"].fetch_on_day is mega_mod.fetch_on_day


async def test_the_day_a_professional_contract_was_signed_picks_its_card(
    freezer: Any,
) -> None:
    freezer.move_to("2026-10-15 12:00:00+02:00")
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    august = "B2B-WL-082026-Smart{}08-Fixed.pdf"
    with _cdn({august.format(day): text for day in ("01", "08")}):
        snap = await _signed(date(2026, 8, 7), "mega_pro_smart_fixed")
    assert snap is not None
    assert snap.source_url == _CDN + august.format("01")


async def test_a_month_with_one_mega_card_has_no_day_to_read(freezer: Any) -> None:
    """Its card is the month's, which the month's own lookup reads."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    may = "B2C-WL-052026-Smart0105-Fixed.pdf"
    with _cdn({may: "a card"}, "B2C-WL-062026-Smart0106-Fixed.pdf") as cdn:
        assert await _signed(date(2026, 5, 20)) is None
    assert cdn.asked[0] == may
    assert len(cdn.asked) == 31
    assert cdn.read == []


async def test_a_day_of_the_month_the_listing_still_shows_is_read(freezer: Any) -> None:
    """On the 1st the listing can still link the month before's newest card,
    which the month's own lookup refuses as a current one."""
    freezer.move_to("2026-05-01 08:00:00+02:00")
    text = fixture_text("mega_smart_fixed_w.pdf")
    april = "B2C-WL-042026-Smart{}04-Fixed.pdf"
    with _cdn({april.format(d): text for d in ("01", "22")}, april.format("22")):
        snap = await _signed(date(2026, 4, 3))
    assert snap is not None
    assert snap.source_url == _CDN + april.format("01")


async def test_a_month_without_a_card_is_told_from_a_site_down(
    freezer: Any,
) -> None:
    """A month Mega files no card for is answered by its own lookup, which
    finds nothing either. A site answering every name with a web page looks
    the same but for the card the listing links, and that one is asked again."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    listed = "B2C-WL-062026-Smart0106-Fixed.pdf"
    old = ["B2C-WL-112023-Smart0111-Fixed.pdf", "B2C-WL-112023-Smart-Fixed.pdf"]
    with _cdn({listed: "a card"}, listed) as cdn:
        assert await _signed(date(2023, 11, 20)) is None
    assert cdn.asked == [*old, listed]
    with _cdn({}, listed), pytest.raises(ExtractorError, match="could not look"):
        await _signed(date(2023, 11, 20))
    # A listing that names no card of the product leaves nothing to ask for.
    with _cdn({}), pytest.raises(ExtractorError, match="could not look"):
        await _signed(date(2026, 4, 20))


async def test_a_signing_card_that_does_not_read_is_asked_again(freezer: Any) -> None:
    """Raised, never None, which would keep the month's card for good: a card
    the reader refuses, another month's under the name, a download that fails."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    listed = "B2C-WL-062026-Smart0106-Fixed.pdf"
    march = "B2C-WL-032026-Smart{}03-Fixed.pdf"
    of_april = fixture_text("mega_smart_fixed_w.pdf")
    for text, says in (("a card", "Mega"), (of_april, "did not read")):
        with (
            _cdn({march.format(d): text for d in ("01", "06")}, listed) as cdn,
            pytest.raises(ExtractorError, match=says),
        ):
            await _signed(date(2026, 3, 3))
        assert cdn.read == [march.format("01")]
    timeout = ExtractorError("network error fetching a card: Timeout")
    with (
        _cdn({march.format(d): of_april for d in ("01", "06")}, listed),
        patch.object(mega_mod, "fetch_pdf_text", new=AsyncMock(side_effect=timeout)),
        pytest.raises(ExtractorError, match="network error"),
    ):
        await _signed(date(2026, 3, 3))


def test_fetch_for_month_builds_the_b2b_url_for_a_professional_contract() -> None:
    # Smart Fixed's professional card is absent from the public listing, and
    # the B2C entry it used to match carries the same product name ("Smart
    # Fixed"), so resolving them through the listing billed a B2B contract
    # at residential rates. The archive must build the B2B filename the
    # same way fetch() does, without touching the listing at all.
    listing_calls = AsyncMock(side_effect=AssertionError("listing must not be used"))

    async def _run() -> None:
        with (
            _cdn({}) as cdn,
            patch.object(mega_mod, "_fetch_listing_html", new=listing_calls),
        ):
            captured = cdn.asked
            for contract_id, expected in (
                (
                    "mega_pro_smart_fixed",
                    [
                        "-072026-Smart0107-Fixed.pdf",
                        "-072026-Smart0107-Fix.pdf",
                        "-072026-Smart-Fixed.pdf",
                        "-072026-Smart-Fix.pdf",
                    ],
                ),
                (
                    "mega_pro_smart_flex",
                    ["-072026-Smart0107.pdf", "-072026-Smart.pdf"],
                ),
            ):
                captured.clear()
                out = await mega_mod.fetch_for_month(
                    None,  # type: ignore[arg-type]
                    contract_id,
                    "wallonia",
                    date(2026, 7, 1),
                )
                assert out is None  # there is no card
                # The month's own card only, under each spelling of its
                # variant, with its day and without: no previous-month retry,
                # or an unpublished month would bill the neighbour's card.
                assert len(captured) == len(expected)
                for url, tail in zip(captured, expected, strict=True):
                    assert url.startswith("B2B-WL-")
                    assert url.endswith(tail)

    asyncio.run(_run())


def test_dynamic_consumption_formula_is_grossed_by_the_cards_vat() -> None:
    """The card prints "Day Ahead Epex Spot * 1,05 + 1,35 c€/kWh" and does not
    say on which basis, but its own table does: it prices the formula at the
    year's forecast and adds 6%. The April 2026 card prints 13,76 c/kWh, and
    (1,05 x 11,075 + 1,35) x 1,06 is 13,757 at the 110,75 EUR/MWh forecast the
    same month's Engie and Luminus dynamic cards state. Read as VAT-inclusive,
    every residential hour was billed about 6% low."""
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, DynamicRates)
    # Spot in EUR/kWh: factor 1,05 and base 1,35 c/kWh, both times 1,06.
    assert snap.energy.factor == pytest.approx(1.05 * 1.06)
    assert snap.energy.base == pytest.approx(0.0135 * 1.06)
    assert snap.energy.factor * 0.11075 + snap.energy.base == pytest.approx(
        0.1376, abs=5e-5
    )
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.energy.yearly_fixed_fee == pytest.approx(42.4)


def test_the_professional_dynamic_formula_stays_excluding_vat() -> None:
    """The professional card prints the same formula Hors TVA, with its table
    at the bare formula (14,18 c/kWh at the August forecast of 122,20), and
    its snapshot carries the 21% the entry resolves later."""
    snap = parse_snapshot(
        "mega_pro_dynamic", fixture_text("mega_pro_dynamic_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(1.05)
    assert snap.energy.base == pytest.approx(0.0135)
    assert snap.energy.factor * 0.12220 + snap.energy.base == pytest.approx(
        0.1418, abs=5e-5
    )
    assert snap.taxes.vat_rate == pytest.approx(0.21)


def test_dynamic_bills_per_clock_hour() -> None:
    """Mega quotes "Day Ahead Epex Spot" per hour, so the contract stays on
    the hourly ENTSO-E product. Unpinned until now."""
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.quarter_hourly is False


def test_dynamic_injection_uses_separate_htva_formula_with_endash() -> None:
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
    )
    inj = snap.injection
    assert inj is not None
    # Injection block: "formule suivante (HTVA) : Day Ahead EPEX SPOT
    # Belgium * 1 – 4 c€/kWh". The dash here is a Unicode en-dash, not
    # an ASCII hyphen - the parser must read it as negative.
    assert inj.factor == pytest.approx(1.0)
    assert inj.base == pytest.approx(-0.04)


def test_dynamic_consumption_and_injection_are_not_swapped() -> None:
    # Mega prints the injection formula BEFORE the consumption formula
    # in the document. A naive 'first formula' / 'second formula' policy
    # gets them backwards. The parser anchors on each formula's distinct
    # label ('formule tarifaire suivante' vs 'formule suivante (HTVA)').
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, DynamicRates)
    assert snap.injection is not None
    assert snap.injection.factor is not None
    assert snap.injection.base is not None
    # Consumption factor is higher and base is positive.
    assert snap.energy.factor > snap.injection.factor
    assert snap.energy.base > 0.0
    # Injection base is negative (you pay to inject at low spot).
    assert snap.injection.base < 0.0


def test_smart_fixed_wallonia_extracts_bihourly_rates() -> None:
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, FixedRates)
    # PDF: 17.12 (mono), 19.38 (jour), 15.49 (nuit / excl_nuit).
    assert snap.energy.single == pytest.approx(0.1712)
    assert snap.energy.peak == pytest.approx(0.1938)
    assert snap.energy.offpeak == pytest.approx(0.1549)
    assert snap.energy.exclusive_night == pytest.approx(0.1549)
    assert snap.energy.yearly_fixed_fee == pytest.approx(111.3)


def test_smart_fixed_brussels_extracts_sibelga_row() -> None:
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_b.pdf"), "brussels"
    )
    sibelga = snap.dsos["sibelga"]
    assert sibelga.distribution_single == pytest.approx(0.0996)
    assert sibelga.distribution_peak == pytest.approx(0.0996)
    assert sibelga.distribution_offpeak == pytest.approx(0.0753)
    assert sibelga.transport == pytest.approx(0.0227)
    # Metering fee 14.73 + the Sibelga power term for the band, both billed to
    # a Brussels connection (no separate capacity charge). The card prints two
    # bands and a 3x400 V / 25 A house is 17,3 kVA, so both are carried.
    assert sibelga.data_management_per_year == pytest.approx(14.73 + 50.0744)
    assert sibelga.brussels_power_term_above_13kva == pytest.approx(14.73 + 100.1488)
    # Brugel OSP fee tiers, billed per the configured connection power. Every
    # band the card prints, not just the four at or below 13 kVA.
    assert sibelga.brussels_osp_by_tier == {
        "le1_44": pytest.approx(0.0),
        "le6": pytest.approx(13.36),
        "le9_6": pytest.approx(21.37),
        "le13": pytest.approx(26.71),
        "le18": pytest.approx(39.94),
        "le36": pytest.approx(53.30),
        "le56": pytest.approx(106.59),
        "gt56": pytest.approx(173.25),
    }


def test_brussels_osp_printed_per_month_read_as_yearly() -> None:
    # The January 2024 Smart card prints the OSP tiers per month under its
    # "(€/mois)" heading (1,05 for 1,44 to 6 kVA); the March card prints the
    # yearly fees under the same heading (12,59, as Engie did). Both read as
    # the yearly fee the field holds.
    january = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_b_2024-01.pdf"), "brussels"
    )
    assert january.dsos["sibelga"].brussels_osp_by_tier == {
        "le1_44": 0.0,
        "le6": 12.6,
        "le9_6": 20.28,
        "le13": 25.2,
        "le18": 37.92,
        "le36": 50.52,
        "le56": 101.04,
        "gt56": 164.04,
    }
    march = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_b_2024-03.pdf"), "brussels"
    )
    assert march.dsos["sibelga"].brussels_osp_by_tier == {
        "le1_44": 0.0,
        "le6": 12.59,
        "le9_6": 20.22,
        "le13": 25.19,
        "le18": 37.91,
        "le36": 50.5,
        "le56": 101.0,
        "gt56": 164.09,
    }


def test_brussels_osp_zero_for_the_lowest_paid_tier_is_not_monthly() -> None:
    # The January 2024 card's monthly tiers with 1,44 to 6 kVA at zero, as a
    # misread would leave it: no monthly card, so no tier taken twelve times.
    tiers = {"le1_44": 0.0, "le6": 0.0, "le9_6": 1.69, "gt56": 13.67}
    assert overlays_mod._yearly_osp(tiers) == tiers
    assert overlays_mod._yearly_osp({**tiers, "le6": 1.05}) == {
        "le1_44": 0.0,
        "le6": 12.6,
        "le9_6": 20.28,
        "gt56": 164.04,
    }


def test_wallonia_dso_carries_prosumer_rate_from_separate_table() -> None:
    # Mega lists prosumer rates in their own small table further down
    # the PDF, separate from the main DSO row. The parser cross-references
    # the two and still produces a complete DsoOverlay.
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.1087)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(81.03)


def test_wallonia_card_before_the_impact_bands_reads_six_figures() -> None:
    """The cards up to December 2025 print six figures a row, without the
    three Impact bands, and no row of them read: a Walloon month before
    2026 was left out of the bill whole. The prosumer tariff still comes
    from its own table."""
    snap = parse_snapshot(
        "mega_cosy_fixed", fixture_text("mega_cosy_fixed_w_2025-11.pdf"), "wallonia"
    )
    assert {"aieg", "aiesh", "ores", "resa", "rew"} <= set(snap.dsos)
    # AIEG 9.46 9.56 7.65 6.99 2.98 19.08, prosumer 78.99.
    aieg = snap.dsos["aieg"]
    assert aieg.distribution_single == pytest.approx(0.0946)
    assert aieg.distribution_peak == pytest.approx(0.0956)
    assert aieg.distribution_offpeak == pytest.approx(0.0765)
    assert aieg.distribution_exclusive_night == pytest.approx(0.0699)
    assert aieg.transport == pytest.approx(0.0298)
    assert aieg.data_management_per_year == pytest.approx(19.08)
    assert aieg.prosumer_eur_per_kva_year == pytest.approx(78.99)
    assert aieg.distribution_pic is None
    resa = snap.dsos["resa"]
    assert resa.distribution_single == pytest.approx(0.1062)
    assert resa.data_management_per_year == pytest.approx(26.5)


def test_supplier_pv_forfait_extracted_where_card_prints_it() -> None:
    # Compensation-regime cards print a supplier-side "Forfait panneaux
    # solaires (EUR/kVA par mois) 7.63" that is billed on top of the DSO
    # prosumer column. 7,63/month annualises to 91,56 EUR/kVA/an (TVAC, so
    # not VAT-scaled). pypdf splits the label/value differently per card.
    for contract, fixture, region in (
        ("mega_smart_fixed", "mega_smart_fixed_w.pdf", "wallonia"),
        ("mega_smart_fixed", "mega_smart_fixed_v.pdf", "flanders"),
        ("mega_smart_flex", "mega_smart_flex_w.pdf", "wallonia"),
        ("mega_offpeak_impact_var", "mega_offpeak_impact_w.pdf", "wallonia"),
        ("mega_dynamic", "mega_dynamic_w.pdf", "wallonia"),
    ):
        snap = parse_snapshot(contract, fixture_text(fixture), region)
        assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(91.56)


def test_day_and_night_formulas_of_the_cards_up_to_august_2025() -> None:
    # "Compteur bi-horaire - Jour : Epex * 1,265 + 3,6" (before VAT) where a later card says
    # "heures pleines :". Unread, a bi-hourly signer was billed the single
    # formula on both registers.
    cosy = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2025-05.pdf"), "flanders"
    ).energy
    assert isinstance(cosy, VariableRates)
    assert cosy.formula_factor == pytest.approx(1.1713)
    assert cosy.formula_factor_peak == pytest.approx(1.3409)
    assert cosy.formula_factor_offpeak == pytest.approx(1.0176)
    assert cosy.formula_base_peak == cosy.formula_base_offpeak == cosy.formula_base
    # The page footer falls between the day label and its formula here.
    text = (FIXTURES / "archive_text_mega_pro_smart_flex_w_2025-01.txt").read_text(
        encoding="utf-8"
    )
    pro = parse_snapshot("mega_pro_smart_flex", text, "wallonia").energy
    assert isinstance(pro, VariableRates)
    assert pro.formula_factor == pytest.approx(1.115)
    assert pro.formula_factor_peak == pytest.approx(1.265)
    assert pro.formula_factor_offpeak == pytest.approx(0.98)


@pytest.mark.parametrize(
    ("month", "factor", "base", "feed_in"),
    [
        # "... suivante : Day-Ahead Epex Spot * 1,06 + 1", with a hyphen.
        ("2023-12", 1.1236, 0.0106, (0.9, -0.01)),
        # "la formule" ends its line, "tarifaire suivante" opens the next.
        ("2024-10", 1.113, 0.016165, (0.85, -0.015)),
    ],
)
def test_the_first_dynamic_cards_word_their_formula_their_own_way(
    month: str, factor: float, base: float, feed_in: tuple[float, float]
) -> None:
    text = (FIXTURES / f"archive_text_mega_dynamic_v_{month}.txt").read_text(
        encoding="utf-8"
    )
    snap = parse_snapshot("mega_dynamic", text, "flanders")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.factor == pytest.approx(factor)
    assert snap.energy.base == pytest.approx(base)
    assert snap.energy.yearly_fixed_fee == pytest.approx(42.4)
    assert snap.injection is not None
    assert (snap.injection.factor, snap.injection.base) == pytest.approx(feed_in)


def test_the_first_flex_cards_carry_their_formulas() -> None:
    # Those of December 2023 name the index Belpex, "Compteur mono-horaire :
    # Belpex * 1,195 + 2,95 c€/kWh" and "Belpex SPP * 0.75 – 1 c€/kWh".
    cosy = parse_snapshot(
        "mega_cosy_flex",
        (FIXTURES / "archive_text_mega_cosy_flex_w_2023-12.txt").read_text(
            encoding="utf-8"
        ),
        "wallonia",
    )
    assert isinstance(cosy.energy, VariableRates)
    assert cosy.energy.month_indexed
    # On "la moyenne arithmétique", up to March 2024.
    assert not cosy.energy.rlp_indexed
    assert cosy.energy.formula_factor == pytest.approx(1.195 * 1.06)
    assert cosy.energy.formula_base == pytest.approx(0.0295 * 1.06)
    assert cosy.energy.formula_factor_peak == pytest.approx(1.425 * 1.06)
    assert cosy.energy.formula_factor_offpeak == pytest.approx(1.065 * 1.06)
    assert cosy.energy.formula_factor_exclusive_night == pytest.approx(1.065 * 1.06)
    assert cosy.injection is not None
    assert cosy.injection.spp_indexed
    assert not cosy.injection.month_indexed
    assert (cosy.injection.factor, cosy.injection.base) == pytest.approx((0.75, -0.01))
    # Up to November 2023 the feed-in is on the plain mean as well, "basé sur la
    # moyenne arithmétique ... formule suivante (HTVA) : Belpex * 0.6 – 1 c€/kWh".
    november = parse_snapshot(
        "mega_cosy_flex",
        (FIXTURES / "archive_text_mega_cosy_flex_w_2023-11.txt").read_text(
            encoding="utf-8"
        ),
        "wallonia",
    )
    assert isinstance(november.energy, VariableRates)
    assert november.energy.formula_factor == pytest.approx(1.195 * 1.06)
    assert november.injection is not None
    assert november.injection.month_indexed
    assert not november.injection.spp_indexed
    assert november.injection.formula == "Belpex * 0.6 – 1 c€/kWh"
    assert (november.injection.factor, november.injection.base) == pytest.approx(
        (0.6, -0.01)
    )
    # Online Flex had one formula for every meter up to February 2024.
    online = parse_snapshot(
        "mega_online_flex",
        (FIXTURES / "archive_text_mega_online_flex_w_2024-01.txt").read_text(
            encoding="utf-8"
        ),
        "wallonia",
    ).energy
    assert isinstance(online, VariableRates)
    assert online.month_indexed
    assert online.rlp_indexed
    assert online.formula_factor == pytest.approx(1.15 * 1.06)
    assert online.formula_base == pytest.approx(0.0215 * 1.06)
    assert online.formula_factor_peak is None
    assert online.formula_factor_exclusive_night is None


def test_a_feed_in_on_the_plain_mean_takes_no_solar_weighted_index() -> None:
    """A month settles on the solar-weighted index since December 2023, whose
    card states November's. A contract signed on the older formula is credited
    on the plain mean, so on neither that index nor a later month's."""
    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_injection_from_archived,
    )
    from custom_components.be_electricity_prices.providers.base import InjectionRates

    plain = InjectionRates(current=0.0481, factor=0.6, base=-0.01, month_indexed=True)
    solar = InjectionRates(current=0.0574, factor=0.75, base=-0.01, spp_indexed=True)
    settled = settle_mod._settled_injection(plain, 0.0549, solar)
    assert (settled.current, settled.index_realised) == (0.0549, None)
    index = (0.0549 + 0.01) / 0.75
    solar_month = settle_mod._settled_injection(solar, 0.0549, solar)
    assert solar_month.index_realised == pytest.approx(index)
    june = make_snapshot(injection=solar_month)
    for signed, held in ((plain, None), (solar, index)):
        leg = _cohort_injection_from_archived(make_snapshot(injection=signed), june)
        assert leg is not None
        assert (leg.factor, leg.month_indexed) == (signed.factor, signed.month_indexed)
        assert leg.index_realised == (held if held is None else pytest.approx(held))


@pytest.mark.parametrize(
    ("contract", "signed_card", "region"),
    [
        (
            "mega_pro_smart_flex",
            "archive_text_mega_pro_smart_flex_w_2026-10.txt",
            "wallonia",
        ),
        ("mega_pro_smart_fixed", "mega_pro_smart_fixed_v_2026-11.pdf", "flanders"),
    ],
)
async def test_a_signed_feed_in_outlives_a_card_that_prints_none(
    hass: HomeAssistant, freezer: Any, contract: str, signed_card: str, region: str
) -> None:
    """The cards of January 2027 leave the feed-in to a card of their own. A
    contract of 2026 keeps the one it signed: it was credited nothing."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to("2027-01-20 12:00:00+01:00")
    if signed_card.endswith(".txt"):
        text = (FIXTURES / signed_card).read_text()
    else:
        text = fixture_text(signed_card)
    signed = parse_snapshot(contract, text, region)
    january = parse_snapshot(
        "mega_pro_smart_flex",
        fixture_text("mega_pro_smart_flex_w_2027-01.pdf"),
        "wallonia",
    )
    assert signed.injection is not None
    assert january.injection is None
    entry = make_entry(
        supplier="mega",
        contract=contract,
        region=region,
        contract_start_date="2026-11-10",
    )
    with patch.object(cohort, "month_card", AsyncMock(return_value=signed)):
        legs = await _cohort_legs(
            hass, MagicMock(), EXTRACTORS["mega"], contract, region, entry, january
        )
    credited = legs.splice(january).injection
    assert credited is not None
    assert credited.index_realised is None
    assert not credited.settled_as_stated
    for name in ("current", "factor", "base", "spp_indexed", "fixed_for_term"):
        assert getattr(credited, name) == getattr(signed.injection, name)


def test_supplier_pv_forfait_read_when_printed_as_a_whole_number() -> None:
    # The May 2025 Cosy Flex card prints "(€/kVA par mois) 7 0", and the
    # energy-sharing forfait "(€/an) 90,75 0" on the next row: a read of the
    # first decimal after the label took 90,75, 1089 EUR/kVA/an for 84.
    snap = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2025-05.pdf"), "flanders"
    )
    assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(84.0)


def test_supplier_pv_forfait_absent_on_brussels_and_flanders_dynamic() -> None:
    # Brussels cards, and the Flanders Dynamic card up to June 2026 (this
    # fixture), omit the forfait line; that absence is legitimate, not a
    # drift, so the field stays None rather than raising.
    brussels = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_b.pdf"), "brussels"
    )
    assert brussels.supplier_prosumer_eur_per_kva_year is None
    flanders_dynamic = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_v.pdf"), "flanders"
    )
    assert flanders_dynamic.supplier_prosumer_eur_per_kva_year is None


def test_the_walloon_dynamic_card_of_may_2026_reads_without_a_prosumer_table() -> None:
    # Those of May and June 2026 print neither the forfait nor the "Tarif
    # Prosumer" table, and were refused whole: both months, and a contract
    # signed in them, were billed on a later card.
    text = fixture_text("mega_dynamic_w_2026-05.pdf")
    snap = parse_snapshot("mega_dynamic", text, "wallonia")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.energy.base == pytest.approx(0.01431)
    assert snap.supplier_prosumer_eur_per_kva_year is None
    assert snap.dsos["ores"].prosumer_eur_per_kva_year is None
    # The table without the forfait is still a layout that changed.
    with pytest.raises(ExtractorError, match="forfait"):
        parse_snapshot("mega_dynamic", text + "\nTarif Prosumer", "wallonia")


@pytest.mark.parametrize("regime", ["compensation", "injection"])
async def test_a_month_without_a_prosumer_tariff_takes_the_years(
    hass: HomeAssistant, freezer: Any, regime: str
) -> None:
    """The tariff is the operator's, one figure all year, so the May card of
    Mega's Walloon Dynamic owes the one the April card prints."""
    from custom_components.be_electricity_prices.snapshot_months import month_card

    freezer.move_to("2026-09-10 12:00:00+02:00")
    april = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
    )
    may = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w_2026-05.pdf"), "wallonia"
    )
    asked: list[int] = []

    async def served(_s: object, _c: str, _r: str, month: date) -> Any:
        asked.append(month.month)
        return {4: april, 5: may}.get(month.month)

    entry = make_entry(
        supplier="mega",
        contract="mega_dynamic",
        region="wallonia",
        dso="ores",
        solar_regime=regime,
        solar_kva=5.0,
        include_vat=True,
        card_archive=False,
    )
    extractor = replace(EXTRACTORS["mega"], fetch_for_month=served)
    args = (hass, MagicMock(), extractor, "mega_dynamic", "wallonia")
    alone = await month_card(*args, date(2026, 5, 1), entry, nearest_area=True)
    assert alone is not None and alone.dsos["ores"].prosumer_eur_per_kva_year is None
    await month_card(*args, date(2026, 4, 1), entry, nearest_area=True)
    card = await month_card(*args, date(2026, 5, 1), entry, nearest_area=True)
    assert card is not None
    owed = april.dsos["ores"].prosumer_eur_per_kva_year
    assert owed is not None
    got = card.dsos["ores"].prosumer_eur_per_kva_year
    assert got == (pytest.approx(owed) if regime == "compensation" else None)
    # Read off what is held, never asked for.
    assert asked == [5, 4]


def test_flanders_dynamic_smaller_dso_table_with_external_data_fee() -> None:
    # Dynamic V cards list only 2 columns per Fluvius row (digital meter
    # only). The Tarif de gestion des données fee is broken out in a
    # separate paragraph - the parser pulls it from there.
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_v.pdf"), "flanders"
    )
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(52.3679)
    assert antwerpen.distribution_single == pytest.approx(0.053533)
    assert antwerpen.transport == 0.0  # Rolled into distribution.
    assert antwerpen.data_management_per_year == pytest.approx(18.92)
    # Dynamic cards print only the two digital columns, no exclusive-night.
    assert antwerpen.distribution_exclusive_night is None


def test_flanders_static_carries_exclusive_night_distribution() -> None:
    # Static cards print a third digital column, the exclusive-night
    # distribution rate (lower than the normal digital rate).
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.distribution_single == pytest.approx(0.053533)
    excl = antwerpen.distribution_exclusive_night
    assert excl == pytest.approx(0.048130)
    assert excl is not None and excl < antwerpen.distribution_single


def test_flanders_2024_table_reads_its_transport_column() -> None:
    """The 2024 cards open each Fluvius row with a "Tous les compteurs"
    transport column: "Fluvius Antwerpen 0.44791 40.2419 4.14453 2.95796
    ...". Read as the later layout, the transport became the capacity
    tariff and the capacity tariff the distribution rate, 0,40 EUR/kWh.
    Transport is folded into both distribution rates, giving the 4,59244
    c/kWh Engie's June 2024 card prints for the same area."""
    text = (FIXTURES / "mega_smart_fixed_v_2024-06.pypdf72.txt").read_text(
        encoding="utf-8"
    )
    snap = parse_snapshot("mega_smart_fixed", text, "flanders")
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.capacity_eur_per_kw_year == pytest.approx(40.2419)
    assert antwerpen.distribution_single == pytest.approx(0.0459244)
    assert antwerpen.distribution_exclusive_night == pytest.approx(0.0340587)
    assert antwerpen.transport == 0.0
    # The other areas print the names of that year, which match no key.
    assert set(snap.dsos) == {"fluvius_antwerpen", "fluvius_limburg", "fluvius_west"}


def test_flanders_static_carries_fluvius_prosumer_rate() -> None:
    # Compensation-regime Flanders cards print a Fluvius "Tarif Prosumer"
    # (EUR/kW/an) table; the per-DSO rate must be billed on top of the
    # supplier forfait, so it has to land on the DSO overlay.
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    assert snap.dsos["fluvius_antwerpen"].prosumer_eur_per_kva_year == pytest.approx(
        54.63
    )
    assert snap.dsos["fluvius_west"].prosumer_eur_per_kva_year == pytest.approx(69.59)


def test_flanders_dynamic_has_no_prosumer_rate() -> None:
    # The Flanders Dynamic card carries no compensation regime, so the
    # prosumer table is absent and the DSO overlay must leave the field unset.
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_v.pdf"), "flanders"
    )
    assert snap.dsos["fluvius_antwerpen"].prosumer_eur_per_kva_year is None


def test_taxes_split_correctly_per_region() -> None:
    w = parse_snapshot("mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia")
    v = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    b = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_b.pdf"), "brussels"
    )
    # Federal excise + energy contribution match across regions.
    assert w.taxes.federal_excise == pytest.approx(0.0503288)
    assert v.taxes.federal_excise == pytest.approx(0.0503288)
    assert b.taxes.federal_excise == pytest.approx(0.0503288)
    assert w.taxes.energy_contribution == pytest.approx(0.0020417)
    # Wallonia: Cotisation Verte + Redevance de raccordement.
    assert w.taxes.wallonia_renewables == pytest.approx(0.03008)
    assert w.taxes.region_connection_fee == pytest.approx(0.00075)
    # Flanders: combined green + cogeneration into flanders_renewables.
    assert v.taxes.flanders_renewables > 0.0
    assert v.taxes.region_connection_fee == 0.0
    # Brussels: brussels_renewables only.
    assert b.taxes.brussels_renewables > 0.0
    assert b.taxes.flanders_renewables == 0.0
    assert b.taxes.wallonia_renewables == 0.0


def test_publication_month_keeps_version_for_august() -> None:
    # "août" contains û, which the version-month token class must include
    # so an August Smart Fixed card keeps its version number ("2 août
    # 2026") instead of falling back to the month-only label.
    assert mega_mod._extract_publication_month("Prix V2 août 2026 ...") == "2 août 2026"


def test_missing_yearly_fee_is_fatal() -> None:
    # The Redevance fixe standing charge is mandatory; a miss must raise.
    with pytest.raises(ExtractorError, match="Redevance fixe"):
        cards_mod._extract_yearly_fee("no fee row here")


def test_missing_wallonia_connection_fee_is_fatal() -> None:
    # The Wallonia raccordement is mandatory; a miss must raise rather
    # than silently zero it.
    text = fixture_text("mega_dynamic_w.pdf").replace(
        "Redevance de raccordement", "XXX"
    )
    with pytest.raises(ExtractorError, match="connection fee"):
        parse_snapshot("mega_dynamic", text, "wallonia")


def test_missing_flanders_renewables_is_fatal() -> None:
    # The combined green-energy / cogeneration line gone means the block
    # drifted; raise rather than silently zero the surcharge.
    text = fixture_text("mega_smart_fixed_v.pdf").replace("Cotisation", "XXX")
    with pytest.raises(ExtractorError, match="green-energy"):
        parse_snapshot("mega_smart_fixed", text, "flanders")


def test_green_levy_is_found_past_a_page_footer() -> None:
    """The October 2026 Cosy Flex Flanders card breaks its page between the
    "Cotisation Verte (c€/kWh)" heading and the "Flandre" row, so the page
    footer sits in between: 407 characters where its siblings print 33. A
    400-character window failed the whole card on it."""
    text = fixture_text("mega_cosy_flex_v_2026-10.pdf")
    heading = text.index("Cotisation Verte (c€/kWh)")
    assert text.index("\nFlandre", heading) - heading > 400
    snap = parse_snapshot("mega_cosy_flex", text, "flanders")
    assert snap.taxes.flanders_renewables == pytest.approx(0.01554)


def test_green_levy_is_found_run_into_its_label() -> None:
    """pypdf 7.2 runs the region into the label before it on some cards, the
    August 2026 Brussels Cosy Fixed card among them: "Certificat
    vertBruxelles 2.482"."""
    text = (FIXTURES / "mega_offpeak_impact_w.pypdf72.txt").read_text(encoding="utf-8")
    joined = text.replace(
        "Certificat vert\nWallonie 3.008", "Certificat vertWallonie 3.008"
    )
    assert joined != text
    snap = parse_snapshot("mega_offpeak_impact_var", joined, "wallonia")
    assert snap.taxes.wallonia_renewables == pytest.approx(0.03008)


@pytest.mark.parametrize(
    ("contract", "name", "region"),
    [
        ("mega_cosy_flex", "mega_cosy_flex_v_2026-10", "flanders"),
        ("mega_offpeak_impact_var", "mega_offpeak_impact_w", "wallonia"),
        ("mega_smart_fixed", "mega_smart_fixed_b", "brussels"),
        ("mega_smart_flex", "mega_smart_flex_w", "wallonia"),
    ],
)
def test_a_card_reads_alike_from_either_pypdf_layout(
    contract: str, name: str, region: str
) -> None:
    """pypdf up to 7.1 puts every piece a card draws on a line of its own,
    7.2 keeps the pieces of one line together. An install keeps the pypdf it
    has, so both are read, to the same figures, kept as 6.21.4 and 7.2.0 put
    them whatever pypdf the suite runs on."""
    old = (FIXTURES / f"{name}.pypdf6.txt").read_text(encoding="utf-8")
    new = (FIXTURES / f"{name}.pypdf72.txt").read_text(encoding="utf-8")
    # The yearly fee under its label, or beside it.
    assert re.search(r"\(€/an\)\n[\d.,]+\n", old)
    assert re.search(r"\(€/an\) [\d.,]+ ", new)
    snap = parse_snapshot(contract, fixture_text(f"{name}.pdf"), region)
    assert parse_snapshot(contract, old, region) == snap
    assert parse_snapshot(contract, new, region) == snap


def test_a_walloon_card_bills_its_pair_by_impact_band_whatever_the_meter() -> None:
    """Every Walloon fixed and variable card says "Si vous optez pour la
    structure tarifaire incitative ... vos consommations seront facturees
    comme suit : - plages "medium" et "pic": tarif bi-horaire heures pleines ;
    - plage "eco" : tarif bi-horaire heures creuses." A mono entry on Tarif
    Impact was billed the single rate in every band, 19,95 EUR a year short
    on Cosy Fixed's December 2026 card at a flat 3500 kWh."""
    from datetime import datetime

    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh

    cosy = (FIXTURES / "mega_cosy_fixed_w_2026-12.pypdf72.txt").read_text(
        encoding="utf-8"
    )
    flex6 = (FIXTURES / "mega_smart_flex_w.pypdf6.txt").read_text(encoding="utf-8")
    for contract, text, region, stated in (
        ("mega_cosy_fixed", cosy, "wallonia", True),
        ("mega_smart_flex", flex6, "wallonia", True),
        # A page footer splits the sentence ahead of the rule on this one.
        ("mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia", True),
        (
            "mega_pro_smart_fixed",
            fixture_text("mega_pro_smart_fixed_w.pdf"),
            "wallonia",
            True,
        ),
        ("mega_smart_fixed", fixture_text("mega_smart_fixed_b.pdf"), "brussels", False),
        (
            "mega_cosy_flex",
            fixture_text("mega_cosy_flex_v_2026-10.pdf"),
            "flanders",
            False,
        ),
    ):
        energy = parse_snapshot(contract, text, region).energy
        assert isinstance(energy, (FixedRates, VariableRates)), contract
        assert energy.day_night_under_impact is stated, (contract, region)
    # Straight quotes and a line break between every word read the same.
    sentence = cosy.index("plages “medium”")
    end = cosy.index("heures creuses.", sentence)
    respaced = (
        cosy[:sentence]
        + cosy[sentence:end].replace("“", '"').replace("”", '"').replace(" ", "\n")
        + cosy[end:]
    )
    assert respaced != cosy
    energy = parse_snapshot("mega_cosy_fixed", respaced, "wallonia").energy
    assert isinstance(energy, FixedRates)
    assert energy.day_night_under_impact

    energy = parse_snapshot("mega_cosy_fixed", cosy, "wallonia").energy
    brussels = ZoneInfo("Europe/Brussels")
    for hour, rate in ((3, 0.2125), (9, 0.2677), (13, 0.2125), (19, 0.2677)):
        when = datetime(2026, 12, 7, hour, tzinfo=brussels)
        assert energy_eur_per_kwh(
            energy, when, None, "mono", "wallonia", "impact"
        ) == pytest.approx(rate), hour
    # Off Impact the mono meter keeps the single rate.
    when = datetime(2026, 12, 7, 19, tzinfo=brussels)
    assert energy_eur_per_kwh(
        energy, when, None, "mono", "wallonia", "bi_horaire"
    ) == pytest.approx(0.2344)


def test_wrong_region_card_is_rejected() -> None:
    # parse_snapshot applies region-specific DSO and levy overlays, so the
    # sibling-region URL fallback (#42) must never let a mismatched card
    # through. Feeding the Flanders Dynamic card as a Wallonia request is
    # rejected on the "Client résidentiel - <Region>" header, even though
    # both cards name every region in the cross-region Cotisation table.
    with pytest.raises(ExtractorError, match="not the wallonia edition"):
        parse_snapshot("mega_dynamic", fixture_text("mega_dynamic_v.pdf"), "wallonia")
    with pytest.raises(ExtractorError, match="not the flanders edition"):
        parse_snapshot(
            "mega_smart_fixed", fixture_text("mega_smart_fixed_b.pdf"), "flanders"
        )


def test_smart_flex_is_a_variable_contract() -> None:
    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, VariableRates)
    # Mega 'Flex' product values change month to month; just assert the
    # current rate is in a plausible Belgian residential range.
    assert 0.10 <= snap.energy.current <= 0.30


def test_offpeak_impact_parses_three_tier_rates() -> None:
    snap = parse_snapshot(
        "mega_offpeak_impact_var",
        fixture_text("mega_offpeak_impact_w.pdf"),
        "wallonia",
    )
    assert isinstance(snap.energy, ImpactRates)
    # PIC is the most expensive band, ECO the cheapest; enforced by
    # live_check too.
    assert snap.energy.pic > snap.energy.medium > snap.energy.eco
    # The three-tier table on this card is a 12-month forward simulation
    # (0.1011 / 0.1496 / 0.182). The card states the rates it actually bills
    # below it, as "les derniers prix constates ... pour le calcul de votre
    # facture de regularisation", and those are what an entry is charged.
    assert snap.energy.pic == pytest.approx(0.1578)
    assert snap.energy.medium == pytest.approx(0.1295)
    assert snap.energy.eco == pytest.approx(0.0866)
    assert snap.energy.yearly_fixed_fee == pytest.approx(74.2)
    # Formula text captures all three tiers from the footnote.
    assert snap.energy.formula is not None
    assert "Tarif ECO" in snap.energy.formula
    assert "Tarif MEDIUM" in snap.energy.formula
    assert "PIC" in snap.energy.formula


def test_offpeak_impact_exposes_per_band_coefficients() -> None:
    """The Impact card prints an indexation formula per CWaPE band; the
    snapshot must carry the numbers, not just the sentence.

    Card text: ECO Epex*0,8528+0,95, MEDIUM Epex*1,1832+2,2, PIC
    Epex*1,4267+2,8, all in c€/kWh Hors TVA. They are stored on the same
    basis as the resolved band rates beside them, i.e. baked to TVAC
    EUR/kWh, so factor x 1,06 and base x 1,06 / 100.
    """
    snap = parse_snapshot(
        "mega_offpeak_impact_var",
        fixture_text("mega_offpeak_impact_w.pdf"),
        "wallonia",
    )
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.eco_factor == pytest.approx(0.8528 * 1.06)
    assert energy.eco_base == pytest.approx(0.95 * 1.06 / 100.0)
    assert energy.medium_factor == pytest.approx(1.1832 * 1.06)
    assert energy.medium_base == pytest.approx(2.2 * 1.06 / 100.0)
    assert energy.pic_factor == pytest.approx(1.4267 * 1.06)
    assert energy.pic_base == pytest.approx(2.8 * 1.06 / 100.0)
    # Ordering must survive the conversion: PIC is the priciest band.
    # Narrowed explicitly so a silently-None coefficient fails here rather
    # than sliding through as an unorderable comparison.
    assert energy.pic_factor is not None
    assert energy.medium_factor is not None
    assert energy.eco_factor is not None
    assert energy.pic_factor > energy.medium_factor > energy.eco_factor


def test_offpeak_impact_index_is_rlp_weighted_like_the_variable_cards() -> None:
    """The Impact card says the same as the Flex ones: "base sur la moyenne
    des valeurs quart-horaires Day-Ahead EPEX SPOT Belgium, ponderee par le
    RLP". The leg resolved on the plain mean and the profile was never even
    fetched for it, 0,65 to 1,1 c/kWh under Mega's settled MEDIUM band on
    every keyed month from May to September 2026. Cociter's trihoraire BELIX
    is the plain mean and keeps it."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices import snapshot_codec
    from custom_components.be_electricity_prices.cohort_legs import (
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.const import CONF_API_KEY
    from custom_components.be_electricity_prices.providers import cociter
    from custom_components.be_electricity_prices.spot_stats import (
        _energy_is_rlp_indexed,
        _rlp_blend_for,
    )

    snap = parse_snapshot(
        "mega_offpeak_impact_var",
        fixture_text("mega_offpeak_impact_w.pdf"),
        "wallonia",
    )
    energy = snap.energy
    assert isinstance(energy, ImpactRates)
    assert energy.month_indexed is True
    assert energy.rlp_indexed is True
    assert energy.rlp_blend == "columns"
    assert _energy_is_rlp_indexed(energy)
    leg = _month_indexed_leg(
        snap,
        SimpleNamespace(data={CONF_API_KEY: "k"}),  # type: ignore[arg-type]
    )
    assert _energy_is_rlp_indexed(leg)
    assert _rlp_blend_for(leg) == "columns"
    restored = snapshot_codec._snapshot_from_dict(
        snapshot_codec._snapshot_to_dict(
            snap, datetime(2026, 10, 5, tzinfo=UTC), probe_key=None
        )
    )
    assert restored.energy == energy

    trihoraire = cociter.parse_snapshot(
        fixture_text("cociter_vai_2609.pdf"), "cociter_variable_impact", "t", "2026-09"
    ).energy
    assert isinstance(trihoraire, ImpactRates)
    assert trihoraire.month_indexed is True
    assert not _energy_is_rlp_indexed(trihoraire)


def test_offpeak_impact_coefficients_agree_with_the_printed_rates() -> None:
    """Inverting each band's formula must land on ONE index, which is what
    proves the TVAC basis is right.

    On the ex-VAT reading the three bands disagree; on the TVAC reading they
    agree at 8,466 c€/kWh. The exception is PIC, which comes back one unit
    in the card's last printed decimal high (0,1578 printed, 0,1577 implied)
    because Mega rounds each band independently. That is the card's own
    arithmetic, not a parse error, so it is pinned here rather than papered
    over: no single index reproduces all three printed rates exactly.
    """
    energy = parse_snapshot(
        "mega_offpeak_impact_var",
        fixture_text("mega_offpeak_impact_w.pdf"),
        "wallonia",
    ).energy
    assert isinstance(energy, ImpactRates)
    implied = {
        band: (getattr(energy, band) - getattr(energy, f"{band}_base"))
        / getattr(energy, f"{band}_factor")
        for band in ("eco", "medium", "pic")
    }
    assert implied["eco"] == pytest.approx(0.08466, abs=1e-5)
    assert implied["medium"] == pytest.approx(0.08466, abs=1e-5)
    # PIC carries the card's rounding; still the same index to 4 decimals.
    assert implied["pic"] == pytest.approx(0.08466, abs=1e-4)
    assert round(energy.eco_factor * implied["eco"] + energy.eco_base, 4) == 0.0866


def test_impact_coefficients_are_absent_when_the_formula_is_missing() -> None:
    """A card without the formula block must leave every coefficient None
    rather than guess, so a future consumer can tell "not published" from
    "published as zero"."""
    text = fixture_text("mega_offpeak_impact_w.pdf")
    stripped = text.replace("Epex", "XXXX")
    energy = parse_snapshot("mega_offpeak_impact_var", stripped, "wallonia").energy
    assert isinstance(energy, ImpactRates)
    for band in ("eco", "medium", "pic"):
        assert getattr(energy, f"{band}_factor") is None
        assert getattr(energy, f"{band}_base") is None
    # The resolved rates still parse: the coefficients are a bonus, not a
    # dependency, so losing them must not break pricing.
    assert energy.pic == pytest.approx(0.1578)


def test_the_night_circuit_gets_its_fourth_formula() -> None:
    """The variable sentence prints FOUR per-meter formulas and only three
    were matched, so a night circuit on a signing cohort was billed the mono
    pair around the clock: "Compteur mono-horaire : Epex * 1,1095 + 3,6 ...
    Compteur exclusif nuit : Epex * 0,94 + 3,6 c€/kWh", 12 to 14% high on the
    meter that draws the volume.

    Its own key, not an alias of off-peak: the two coincide on this card and
    are separate contractual formulas.
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _variable_band_coefficients,
    )

    bands = _variable_band_coefficients(fixture_text("mega_smart_flex_w.pdf"))
    assert bands["exclusive_night"][0] == pytest.approx(0.94 * 1.06)
    assert bands["exclusive_night"][1] == pytest.approx(3.6 * 1.06 / 100)
    # Distinct from mono, which is what was billed before.
    assert bands["exclusive_night"][0] != pytest.approx(1.1095 * 1.06)

    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.formula_factor_exclusive_night == pytest.approx(0.94 * 1.06)


def test_a_band_formula_missing_its_cent_sign_is_still_read() -> None:
    """The September 2026 Cosy Flex Flanders card prints its off-peak formula
    as "Epex * 0,999 + 3,35 €/kWh", the c dropped, while the three formulas
    around it keep "c€/kWh". The band pattern required the c, so the row held
    a peak formula and no off-peak one, and a bi-hourly entry was billed the
    mono pair every hour for the two years the formula is guaranteed."""
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _variable_band_coefficients,
    )

    # The sentence as the card's text layer gives it, line break included.
    text = (
        "- Selon le type de compteur, la formule tarifaire est la suivante "
        "(HTVA); Compteur mono-horaire : Epex * 1,113 + 3,35 c€/kWh; "
        "Compteur bi-horaire\nheures pleines : Epex * 1,2455 + 3,35 c€/kWh; "
        "Compteur bi-horaire heures creuses : Epex * 0,999 + 3,35 €/kWh; "
        "Compteur exclusif nuit : Epex * 0,999 +\n3,35 c€/kWh. Cette formule "
        "tarifaire est garantie 2 ans. (TVA 6% incluse)"
    )
    bands = _variable_band_coefficients(text)
    assert bands["offpeak"][0] == pytest.approx(0.999 * 1.06)
    # A base of 3,35 EUR/kWh is no tariff: the figure is in cents like its
    # neighbours.
    assert bands["offpeak"][1] == pytest.approx(3.35 * 1.06 / 100)
    assert bands["peak"][0] == pytest.approx(1.2455 * 1.06)


def test_variable_and_impact_injection_carry_the_spp_formula() -> None:
    """Both card kinds state "le prix de rachat de votre energie injectee est
    indexe mensuellement ... pondere par le SPP (publie par Synergrid), sur le
    mois de fourniture ... : Epex SPP * 0,85 - 2,2 c€/kWh". The figure beside
    it is the PREVIOUS month's regularisation, so it is the fallback.

    The formula is quoted in c€/kWh throughout, index included, so the factor
    is used as-is and only the base scales.
    """
    for cid, fixture in (
        ("mega_smart_flex", "mega_smart_flex_w.pdf"),
        ("mega_offpeak_impact_var", "mega_offpeak_impact_w.pdf"),
    ):
        snap = parse_snapshot(cid, fixture_text(fixture), "wallonia")
        inj = snap.injection
        assert inj is not None, cid
        assert inj.factor == pytest.approx(0.85), cid
        assert inj.base == pytest.approx(-0.022), cid
        assert inj.spp_indexed is True, cid


def test_the_fixed_cards_index_no_injection_formula() -> None:
    """A fixed card prints a different sentence under the same heading: the
    credit is "fixe egalement pour une duree d'un an". No formula, no index,
    so the branch must be gated on the kind AND the Epex SPP anchor rather
    than on the shared "Tarif d'injection" label."""
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )
    inj = snap.injection
    assert inj is not None
    assert inj.current == pytest.approx(0.0167)
    assert inj.factor is None
    assert inj.spp_indexed is False


@pytest.mark.parametrize(
    ("contract", "fixture", "region", "fixed"),
    [
        ("mega_smart_fixed", "mega_smart_fixed_w.pdf", "wallonia", True),
        ("mega_smart_fixed", "mega_smart_fixed_v.pdf", "flanders", True),
        ("mega_smart_fixed", "mega_smart_fixed_b.pdf", "brussels", True),
        ("mega_offpeak_fixed", "mega_offpeak_fixed_w.pdf", "wallonia", True),
        ("mega_pro_smart_fixed", "mega_pro_smart_fixed_w.pdf", "wallonia", True),
        ("mega_pro_offpeak_fixed", "mega_pro_offpeak_fixed_v.pdf", "flanders", True),
        ("mega_smart_flex", "mega_smart_flex_w.pdf", "wallonia", False),
        ("mega_dynamic", "mega_dynamic_w.pdf", "wallonia", False),
        ("mega_offpeak_impact_var", "mega_offpeak_impact_w.pdf", "wallonia", False),
    ],
)
def test_a_fixed_card_fixes_its_feed_in_price_for_the_term(
    contract: str, fixture: str, region: str, fixed: bool
) -> None:
    """Every fixed card, and no other, says the feed-in price is fixed with the
    consumption price: "le prix de rachat de votre energie injectee sur le
    reseau sera fixe egalement pour une duree d'un an". A signing cohort keeps
    the figure its own card printed on the strength of that sentence."""
    snap = parse_snapshot(contract, fixture_text(fixture), region)
    assert snap.injection is not None
    assert snap.injection.fixed_for_term is fixed


def test_the_dynamic_anchor_does_not_bind_the_monthly_formula() -> None:
    """Both card generations contain the literal "formule suivante (HTVA)",
    so widening the dynamic anchor to accept "Epex SPP" would let it bind
    this MONTHLY formula and price it at the current slot's spot. The two
    anchors stay separate, and the dynamic card keeps its own per-hour
    Day Ahead formula."""
    snap = parse_snapshot(
        "mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia"
    )
    inj = snap.injection
    assert inj is not None
    assert inj.factor == pytest.approx(1.0)
    assert inj.base == pytest.approx(-0.04)
    assert inj.spp_indexed is False


def test_offpeak_impact_injection_uses_per_tier_column() -> None:
    snap = parse_snapshot(
        "mega_offpeak_impact_var",
        fixture_text("mega_offpeak_impact_w.pdf"),
        "wallonia",
    )
    # The Impact card has no ``Compteur mono-horaire`` anchor, so the table
    # path reads injection as the second number under each Tarif row (0.0292,
    # all three rows equal). That table is the forward simulation though, so
    # the realized sentence wins and the credit is the 0.18 c€/kWh the card
    # says it settles.
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0018)


def test_offpeak_impact_wallonia_dsos_carry_impact_triplet() -> None:
    snap = parse_snapshot(
        "mega_offpeak_impact_var",
        fixture_text("mega_offpeak_impact_w.pdf"),
        "wallonia",
    )
    for dso_key, overlay in snap.dsos.items():
        assert overlay.distribution_pic is not None, dso_key
        assert overlay.distribution_medium is not None, dso_key
        assert overlay.distribution_eco is not None, dso_key
        # Same band ordering invariant as the supplier-side rates.
        assert (
            overlay.distribution_pic
            >= overlay.distribution_medium
            >= overlay.distribution_eco
        ), dso_key


def test_offpeak_impact_contract_is_wallonia_only() -> None:
    from custom_components.be_electricity_prices.const import (
        REGION_BRUSSELS,
        REGION_FLANDERS,
        REGION_WALLONIA,
    )

    contract = next(
        c for c in EXTRACTORS["mega"].contracts if c.id == "mega_offpeak_impact_var"
    )
    assert contract.regions == frozenset({REGION_WALLONIA})
    assert REGION_FLANDERS not in contract.regions
    assert REGION_BRUSSELS not in contract.regions


def test_unknown_contract_raises() -> None:
    async def _run() -> None:
        with pytest.raises(ExtractorError, match="unknown Mega contract"):
            await EXTRACTORS["mega"].fetch(None, "bogus", "wallonia")  # type: ignore[arg-type]

    asyncio.run(_run())


# ---- discover() filters known-unsupported products ----------------------------


async def test_discover_filters_known_unsupported_products() -> None:
    """Mega's listing exposes prepaid topup-card products that this
    integration deliberately does not model. The catalog discovery
    must exclude them so the daily live-check doesn't re-open the
    same issue every day (regression: 2026-05-05)."""
    listing = (
        '<a data-product-element="Smart Fixed" href="x">'
        '<a data-product-element="Prepaid Fixed" href="y">'
        '<a data-product-element="Prepaid Flex" href="z">'
        '<a data-product-element="Hypothetical New" href="w">'
    )
    with patch.object(mega_mod, "_fetch_listing_html", return_value=listing):
        out = await mega_mod.discover(None)  # type: ignore[arg-type]
    assert "Smart Fixed" in out
    assert "Hypothetical New" in out
    assert "Prepaid Fixed" not in out
    assert "Prepaid Flex" not in out


def test_flex_extracts_cohort_coefficients() -> None:
    """The Flex prose formula (HTVA) is parsed into VAT-baked factor / base so a
    signing cohort re-prices against the monthly mean. Mega's Epex is already in
    c€/kWh, so the factor is not scaled by 10 (unlike BELIX / BELPEX cards)."""
    snap = parse_snapshot(
        "mega_smart_flex",
        fixture_text("mega_smart_flex_w.pdf"),
        "wallonia",
        "test://flex",
    )
    assert isinstance(snap.energy, VariableRates)
    # "Compteur mono-horaire : Epex * 1,1095 + 3,6 c€/kWh" (HTVA), TVA 6%:
    # factor 1,1095 * 1.06, base 3,6 * 1.06 / 100.
    assert snap.energy.formula_factor == pytest.approx(1.17607, rel=1e-4)
    assert snap.energy.formula_base == pytest.approx(0.038160, rel=1e-4)


def test_august_2026_flat_excise_replaces_the_tier_table() -> None:
    """On 2026-08-01 the federal scheme folded the separate energy
    contribution into the special excise and flattened it, so Mega's card
    dropped the consumption-tier table for a single "Accise speciale" value
    and deleted the contribution column. Mega renders the flat value with a
    DOT decimal where the tiered rows used commas."""
    from custom_components.be_electricity_prices.providers.mega import (
        _extract_energy_contribution,
        _extract_federal_excise,
    )

    august = "Accise spéciale\n(c€/kWh)\n4.876\n*\n"
    # The reader returns (rate, bands); the flat row is a rate, not a
    # schedule, so it carries no bands.
    assert _extract_federal_excise(august) == (pytest.approx(0.04876), None)
    assert _extract_energy_contribution(august) == 0.0

    july = "Consommation entre\n0 et 3000 kWh\n5,0329\n0,20417\n"
    # A single tier row on its own is likewise a rate rather than a
    # schedule; the four-row table is covered by its own test.
    assert _extract_federal_excise(july) == (pytest.approx(0.050329), None)
    assert _extract_energy_contribution(july) == pytest.approx(0.0020417)


# ---- professional cards ------------------------------------------------------


def test_pro_contracts_are_registered_and_flagged() -> None:
    contracts = {c.id: c for c in EXTRACTORS["mega"].contracts}
    assert contracts["mega_pro_smart_fixed"].professional is True
    assert contracts["mega_smart_fixed"].professional is False
    # Online Flex, Off-peak Flex and Off-peak Impact have no B2B card.
    assert "mega_pro_online_flex" not in contracts
    assert "mega_pro_offpeak_flex" not in contracts
    # Zen Fixed kept its B2B card through the month its residential edition
    # was off the listing; both are registered again.
    assert "mega_pro_zen_fixed" in contracts
    assert "mega_zen_fixed" in contracts
    # The SME pair is business-only: no residential edition exists, and they
    # are the only B2B cards Mega links from its public listing.
    assert contracts["mega_pro_sme_fixed"].professional is True
    assert contracts["mega_pro_sme_flex"].professional is True
    assert "mega_sme_fixed" not in contracts
    assert "mega_sme_flex" not in contracts


def test_pro_pdf_url_is_built_not_scraped() -> None:
    """Mega serves the professional cards from the same CDN but links none
    of them but the SME pair, so the filename is constructed."""
    from custom_components.be_electricity_prices.providers.mega import (
        _CONTRACTS_BY_ID,
        _pro_pdf_url,
    )

    url = _pro_pdf_url(_CONTRACTS_BY_ID["mega_pro_smart_fixed"], "WL", date(2026, 7, 9))
    assert url == (
        "https://my.mega.be/resources/tarif/"
        "Mega-FR-EL-B2B-WL-072026-Smart0107-Fixed.pdf"
    )
    # The flex variant drops the -Fixed suffix, the same way the
    # residential filenames do.
    assert _pro_pdf_url(
        _CONTRACTS_BY_ID["mega_pro_smart_flex"], "VL", date(2026, 8, 1)
    ).endswith("Mega-FR-EL-B2B-VL-082026-Smart0108.pdf")


async def test_pro_lane_has_no_probe() -> None:
    """The built URL only changes at a month boundary, so returning it as
    a freshness key would pin the snapshot for a whole month. The pro lane
    falls back to the time-based TTL instead."""
    assert await mega_mod.probe(AsyncMock(), "mega_pro_smart_fixed", "wallonia") is None


def test_pro_card_is_parsed_ex_vat_with_the_excise_schedule() -> None:
    snap = parse_snapshot(
        "mega_pro_smart_fixed", fixture_text("mega_pro_smart_fixed_w.pdf"), "wallonia"
    )
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    assert snap.taxes.federal_excise_bands == (
        (20_000.0, pytest.approx(0.01421)),
        (50_000.0, pytest.approx(0.01209)),
        (1_000_000.0, pytest.approx(0.01139)),
    )
    # Read off the same tier rows, where the residential card no longer
    # prints it at all.
    assert snap.taxes.energy_contribution == pytest.approx(0.0019261)
    assert {"aieg", "aiesh", "ores", "resa", "rew"} <= set(snap.dsos)


def test_november_2026_pro_card_prints_the_excise_alone() -> None:
    """From 1 November 2026 the energy contribution is 0 on the professional
    cards too, folded into the excise, and each tranche prints one figure."""
    snap = parse_snapshot(
        "mega_pro_smart_fixed",
        fixture_text("mega_pro_smart_fixed_v_2026-11.pdf"),
        "flanders",
    )
    assert snap.taxes.federal_excise_bands == (
        (20_000.0, pytest.approx(0.0111)),
        (50_000.0, pytest.approx(0.009)),
        (1_000_000.0, pytest.approx(0.0083)),
    )
    assert snap.taxes.federal_excise == pytest.approx(0.0111)
    assert snap.taxes.energy_contribution == 0.0


def test_pro_excise_rows_of_two_layouts_are_refused() -> None:
    """A contribution printed on some rows only is a lost column, not the end
    of the levy, so the card is refused rather than billed without it."""
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        _extract_pro_excise_tiers,
    )

    mixed = (
        "Consommation entre 0 et 20.000 kWh\n1.42100\n0.19261\n"
        "Consommation entre 20.000 et 50.000 kWh\n1.20900\n*\n"
    )
    with pytest.raises(ExtractorError, match="mix two layouts"):
        _extract_pro_excise_tiers(mixed)


def test_injection_vat_is_read_off_the_card_not_the_edition() -> None:
    """The two sentences Mega prints do not split the way the edition does.

    Professional FIXED and SMART cards say the feed-in prices are "a majorer
    de la TVA, sauf si vous etes soumis au regime d'exoneration". The
    professional DYNAMIC card says the opposite, "les prix d'injection sont
    exemptes de TVA", exactly like its residential twin, so keying the flag on
    the edition grossed that one card's credit by 21%."""
    pro_dynamic = parse_snapshot(
        "mega_pro_dynamic", fixture_text("mega_pro_dynamic_w.pdf"), "wallonia"
    )
    assert pro_dynamic.injection is not None
    assert pro_dynamic.injection.vat_applies is False

    pro_fixed = parse_snapshot(
        "mega_pro_smart_fixed", fixture_text("mega_pro_smart_fixed_w.pdf"), "wallonia"
    )
    assert pro_fixed.injection is not None
    assert pro_fixed.injection.vat_applies is True

    res = parse_snapshot("mega_dynamic", fixture_text("mega_dynamic_w.pdf"), "wallonia")
    assert res.injection is not None
    assert res.injection.vat_applies is False


def test_injection_vat_falls_back_to_the_edition_without_the_sentence() -> None:
    """A card that prints neither sentence keeps the old assumption rather
    than silently dropping to exempt."""
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _injection_vat_applies,
    )

    assert _injection_vat_applies("no wording here", professional=True) is True
    assert _injection_vat_applies("no wording here", professional=False) is False


def test_pro_regulated_values_are_the_residential_ones_ex_vat() -> None:
    """Both editions carry the same regulated tables; the professional one
    prints them without the 6% VAT the residential one includes."""
    pro = parse_snapshot(
        "mega_pro_smart_fixed", fixture_text("mega_pro_smart_fixed_v.pdf"), "flanders"
    )
    res = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    pro_dso = pro.dsos["fluvius_antwerpen"]
    res_dso = res.dsos["fluvius_antwerpen"]
    assert pro_dso.distribution_single * 1.06 == pytest.approx(
        res_dso.distribution_single, rel=1e-3
    )
    assert pro_dso.data_management_per_year * 1.06 == pytest.approx(
        res_dso.data_management_per_year, rel=1e-3
    )


def test_pro_flanders_bills_the_base_energy_fund() -> None:
    """A business connection pays "Montant de base"; the professional card
    simply omits the reduced row a domiciled household would pay. The value
    used to be hardcoded 0.0, dropping 120,84 EUR/yr."""
    snap = parse_snapshot(
        "mega_pro_smart_fixed", fixture_text("mega_pro_smart_fixed_v.pdf"), "flanders"
    )
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(10.07)


def test_residential_flanders_bills_the_reduced_energy_fund() -> None:
    """A domiciled household pays "Montant réduit", 0.00 on this card, and
    must never fall through to the 10,07 base amount printed above it."""
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    assert snap.taxes.energy_fund_eur_per_month == 0.0


def test_energy_fund_is_flanders_only() -> None:
    """Wallonia and Brussels cards carry no Fonds Energie block at all."""
    for cid, fx, region in (
        ("mega_pro_smart_fixed", "mega_pro_smart_fixed_w.pdf", "wallonia"),
        ("mega_smart_fixed", "mega_smart_fixed_b.pdf", "brussels"),
    ):
        snap = parse_snapshot(cid, fixture_text(fx), region)
        assert snap.taxes.energy_fund_eur_per_month == 0.0


def test_pro_card_region_header_is_still_checked() -> None:
    """The gate now accepts "client professionnel" as well, but must keep
    rejecting the wrong region: a wrong-region card mis-prices silently."""
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    with pytest.raises(ExtractorError, match="not the flanders edition"):
        parse_snapshot("mega_pro_smart_fixed", text, "flanders")


@pytest.mark.parametrize(
    ("printed", "read"),
    [
        # Pro Smart Flex of May 2025, in the three regions.
        (
            "Compteur mono-\nhoraire : 11;42; Jour : 12,62; Nuit : 10,33 "
            ";Exclusif nuit : 10,33; Injection : 0,14.",
            {"mono": 11.42, "peak": 12.62, "offpeak": 10.33, "injection": 0.14},
        ),
        # Cosy Flex of September 2025 in Wallonia.
        (
            "Compteur mono-\nhoraire : 12,14; Jour : 13,64; Nuit : 10,94; "
            "Exclusif nuit : 10,94 ; Injection -0,35 : .",
            {"mono": 12.14, "peak": 13.64, "offpeak": 10.94, "injection": -0.35},
        ),
    ],
)
def test_a_settled_price_with_a_slip_in_its_punctuation_is_read(
    printed: str, read: dict[str, float]
) -> None:
    """The first was read as 11,00, and the second not at all, so August 2025
    kept the 1,51 c€/kWh of its own card for a feed-in that settled at -0,35."""
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _realized_rates,
    )

    rates = _realized_rates(
        "Les derniers prix constatés et utilisés pour le calcul de votre facture "
        f"de régularisation sont les suivants (c€/kWh) : {printed}"
        " Pour plus de renseignements sur la mise à jour de nos tarifs"
    )
    assert rates.pop("exclusive_night") == pytest.approx(read["offpeak"] / 100)
    assert rates == pytest.approx({key: rate / 100 for key, rate in read.items()})


def test_variable_prefers_the_realized_rates_over_the_simulation_table() -> None:
    """A variable card's headline table is a 12-month forward simulation and
    the card says so; the rates it actually bills are printed underneath as
    "les derniers prix constates et utilises pour le calcul de votre facture
    de regularisation".

    Reading the table billed 17,42 c€/kWh where Mega settles 15,30, about
    74 EUR/yr at 3500 kWh, and credited injection at 3,84 where it pays 2,32.
    """
    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.current == pytest.approx(0.153)
    assert snap.energy.peak == pytest.approx(0.1756)
    assert snap.energy.offpeak == pytest.approx(0.1355)
    assert snap.energy.exclusive_night == pytest.approx(0.1355)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0232)


def test_a_negative_realized_injection_keeps_its_sign() -> None:
    """Some months Mega settles injection BELOW zero: every May 2026 card
    prints "Injection : -0.32", a month the customer pays to inject.

    The value regex accepted digits only, so the key went missing and
    _extract_injection fell back to the 12-month simulation table, crediting
    +2,42 c€/kWh against a billed -0,32. Wrong sign, 82 EUR out over 3000 kWh
    injected, and nothing in the parse looked wrong.
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _realized_rates,
    )

    body = (
        "Les derniers prix constates et utilises pour le calcul de votre "
        "facture de regularisation pour le mois de mai sont les suivants "
        "(c€/kWh) : Compteur monohoraire : 12.67; Jour : 13.86; Nuit : 11.86; "
        "Exclusif nuit : 11.86; Injection : -0.32. Pour plus de renseignements"
    )
    rates = _realized_rates(body)
    assert rates["injection"] == pytest.approx(-0.0032)
    # The consumption legs are unaffected by the change.
    assert rates["mono"] == pytest.approx(0.1267)
    assert rates["peak"] == pytest.approx(0.1386)
    assert rates["offpeak"] == pytest.approx(0.1186)
    assert rates["exclusive_night"] == pytest.approx(0.1186)


def test_a_page_break_in_the_realized_sentence_does_not_kill_the_block() -> None:
    """The two block anchors must tolerate a colon between them.

    Where the sentence straddles a page break the extractor splices the page
    footer into it, and that footer is full of colons ("Sources d'energie
    pour :", "votre produit :"). A colon-free gap then failed to match and the
    whole override quietly no-opped for that month, leaving one month of a
    year-to-date walk on the simulation table while its neighbours used the
    realized rates.
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _realized_rates,
    )

    spliced = (
        "Les derniers prix constates et utilises pour le calcul de votre "
        "facture de regularisation pour le mois de juin\n"
        "Sources d'energie pour :\nvotre produit : \n 100% verte\n"
        "la region wallonne (telles qu'approuvees par la CWaPE) : 89,5% verte\n"
        "et 10,5% grise\nPrix du \nmois 07/2026\n - \n"
        "TVA 6% incluse - Publie le 30-06-2026\n 1 / 3\nPower Online SA "
        "sont les suivants (c€/kWh) : Compteur mono-horaire : 17.99; "
        "Jour : 19.8; Nuit : 16.7; Exclusif nuit : 16.7 ; Injection : 3.63."
    )
    rates = _realized_rates(spliced)
    assert rates["mono"] == pytest.approx(0.1799)
    assert rates["peak"] == pytest.approx(0.198)
    assert rates["offpeak"] == pytest.approx(0.167)
    assert rates["injection"] == pytest.approx(0.0363)


def test_a_full_page_footer_between_the_anchors_still_matches() -> None:
    """The real Walloon Smart Flex card published in July 2026, whose footer
    runs to 543 characters.

    The spliced footer is not just a few colons: it carries the energy-mix
    paragraph, the publication line, the page number and the whole company
    address block. On this card it puts 543 characters between the two
    anchors, past the 400 the gap used to allow, so the override no-opped and
    the month was billed on the 12-month forecast, 0,1593 against the 17,99
    c EUR/kWh June actually settled at, 11,5% low.

    One card of the 149 carrying both anchors runs past 400, and it is this
    one; the next longest gap is 190.
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _realized_rates,
    )

    footer = (
        "\nSources d'énergie pour :\nvotre produit : \n 100% verte\n"
        "la région wallonne (telles qu'approuvées par la CWaPE) : 89,5% verte\n"
        "et 10,5% grise\nPrix du \nmois 07/2026\n - \n"
        "TVA 6% incluse - Publié le 30-06-2026\n1\n/\n3\nPower Online SA\n \n| \n"
        "Rue Natalis, 2 - 4020 Liège \n| \nTVA BE0535.615.192 \n| \n"
        "IBAN BE96 3631 2058 6905 \n| \ninfo@mega.be \n| \n04 268\n20 00\n"
        "www.mega.be\n \n2026 (basés sur les dernières valeurs connues des "
        "paramètres de la formule tarifaire de ce produit) "
    )
    spliced = (
        "Les derniers prix constatés et utilisés pour le calcul de votre "
        "facture de régularisation pour le mois de juin"
        + footer
        + "sont les suivants (c€/kWh) : Compteur mono-\nhoraire : 17.99; "
        "Jour : 20.78; Nuit : 15.82; Exclusif nuit : 15.82 ; Injection : 3.63."
    )
    assert len(footer) > 400, "the footer must overrun the old bound"
    rates = _realized_rates(spliced)
    assert rates["mono"] == pytest.approx(0.1799)
    assert rates["peak"] == pytest.approx(0.2078)
    assert rates["offpeak"] == pytest.approx(0.1582)
    assert rates["exclusive_night"] == pytest.approx(0.1582)
    assert rates["injection"] == pytest.approx(0.0363)


def test_variable_index_is_rlp_weighted_when_the_card_says_so() -> None:
    """Mega's formula line names the index "Epex" and nothing more.

    A paragraph of its own says which Epex: "Il est base sur la moyenne des
    valeurs quart-horaires Day-Ahead EPEX SPOT Belgium, ponderee par le RLP
    (publie par Synergrid), sur le mois de fourniture", against "ponderee par
    le SPP" on the injection formula beside it. Resolving the coefficients
    against the plain arithmetic mean billed 2,4 to 7,6 percent under the
    index Mega settles at, about 21 EUR a year at 3500 kWh.
    """
    text = fixture_text("mega_smart_flex_w.pdf")
    energy = parse_snapshot("mega_smart_flex", text, "wallonia", "test://m").energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed is True
    assert energy.rlp_indexed is True

    # Read from the card, not assumed per product: Mega drops the clause on
    # its SME cards, and those keep the plain mean.
    without = text.replace("pondérée par le RLP", "pondérée par le XXX", 1)
    assert without != text, "the clause was not removed"
    plain = parse_snapshot("mega_smart_flex", without, "wallonia", "test://m").energy
    assert isinstance(plain, VariableRates)
    assert plain.month_indexed is True
    assert plain.rlp_indexed is False


def test_the_rlp_index_is_the_columns_blend() -> None:
    """Mega weights every DSO column of the profile alike. Resolved on the
    distinct-curve mean, Eneco's, a keyed Cosy, Online, Off-peak or Smart
    Flex month ran 0,1 to 0,25 c/kWh under what Mega settled it at; the
    columns blend lands within 0,03 c/kWh of it in every month whose card
    kept its coefficients. The SME cards name no RLP and stay plain."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import (
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.const import CONF_API_KEY
    from custom_components.be_electricity_prices.spot_stats import _rlp_blend_for

    snap = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2026-10.pdf"), "flanders"
    )
    assert isinstance(snap.energy, VariableRates)
    assert snap.energy.rlp_indexed is True
    assert snap.energy.rlp_blend == "columns"
    leg = _month_indexed_leg(
        snap,
        SimpleNamespace(data={CONF_API_KEY: "k"}),  # type: ignore[arg-type]
    )
    assert _rlp_blend_for(leg) == "columns"


def test_a_collided_value_token_is_refused_not_truncated() -> None:
    """The June 2026 Flanders cards collide two runs in the text layer.

    "Compteur mono- horaire : 16.76.38" is not a number. With no right-hand
    boundary the pattern took the well-formed prefix 16.76 -- which is the
    Jour value on that same card -- and billed it as mono, giving
    mono == peak while offpeak was 14,20, a combination the card cannot
    print. Refusing the token drops the key; what the caller puts in its
    place is the next test's.
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _realized_rates,
    )

    body = (
        "Les derniers prix constates et utilises pour le calcul de votre "
        "facture de regularisation pour le mois de mai sont les suivants "
        "(c€/kWh) : Compteur mono-\nhoraire : 16.76.38; Jour : 16.76; "
        "Nuit : 14.2; Exclusif nuit : 14.2 ; Injection : 1.4. Pour plus"
    )
    rates = _realized_rates(body)
    assert "mono" not in rates
    # Every well-formed value on the same line still parses, including the
    # one closing the sentence with a period.
    assert rates["peak"] == pytest.approx(0.1676)
    assert rates["offpeak"] == pytest.approx(0.142)
    assert rates["exclusive_night"] == pytest.approx(0.142)
    assert rates["injection"] == pytest.approx(0.014)


def test_fixed_and_dynamic_cards_keep_reading_their_own_tables() -> None:
    """Only variable and Impact cards carry the simulation disclaimer. A
    fixed card's table IS the billed rate, so it must be untouched."""
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _realized_rates,
    )

    assert _realized_rates(fixture_text("mega_smart_fixed_v.pdf")) == {}
    assert _realized_rates(fixture_text("mega_dynamic_w.pdf")) == {}
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1718)


def test_pro_variable_cohort_coefficients_are_not_vat_baked() -> None:
    """A professional card is published Hors TVA and its snapshot carries
    vat_rate 0,21, so the cohort coefficients must stay ex-VAT.

    vat_multiplier falls back to the residential 1,06 when its pattern misses,
    and a pro card never prints "TVA N% incluse", so the shared call baked 6%
    into an ex-VAT formula and inflated a pro entry's whole energy leg.
    """
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _variable_cohort_coefficients,
    )

    text = fixture_text("mega_smart_flex_w.pdf")
    res_factor, res_base = _variable_cohort_coefficients(text, professional=False)
    pro_factor, pro_base = _variable_cohort_coefficients(text, professional=True)
    assert res_factor is not None and pro_factor is not None
    assert res_base is not None and pro_base is not None
    # Same card, same printed formula: the residential read bakes 6%, the
    # professional read does not.
    assert res_factor == pytest.approx(pro_factor * 1.06)
    assert res_base == pytest.approx(pro_base * 1.06)


def test_returned_offpeak_fixed_parses_in_every_region() -> None:
    """Mega pulled Off-peak Fixed in July 2026 and republished it for August,
    in all three regions. It parses on the existing fixed path: the card is an
    ordinary bi-hourly fixed card, so re-adding it needed no parser change."""
    snap = parse_snapshot(
        "mega_offpeak_fixed", fixture_text("mega_offpeak_fixed_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.single == pytest.approx(0.1932)
    assert snap.energy.peak == pytest.approx(0.2350)
    assert snap.energy.offpeak == pytest.approx(0.1610)
    assert snap.energy.yearly_fixed_fee == pytest.approx(74.2)
    # The August flat excise, not the retired tier table.
    assert snap.taxes.federal_excise == pytest.approx(0.04876)
    assert len(snap.dsos) == 5


def test_returned_offpeak_fixed_has_a_professional_edition() -> None:
    """Off-peak Fixed has a B2B card from March to October 2026. It prices
    ex-VAT with the degressive excise schedule and carries the Flemish energy
    fund a business connection pays."""
    snap = parse_snapshot(
        "mega_pro_offpeak_fixed",
        fixture_text("mega_pro_offpeak_fixed_v.pdf"),
        "flanders",
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.taxes.vat_rate == pytest.approx(0.21)
    assert snap.taxes.federal_excise_bands is not None
    assert snap.energy.yearly_fixed_fee == pytest.approx(70.0)
    assert snap.taxes.energy_fund_eur_per_month == pytest.approx(10.07)


def test_returned_offpeak_fixed_builds_its_b2b_url() -> None:
    """The B2B filename grammar for the returned product:
    Offpeak-Bi + 01 + MM + -Fix."""
    from datetime import date

    from custom_components.be_electricity_prices.providers.mega import (
        _CONTRACTS_BY_ID,
        _pro_pdf_url,
    )

    url = _pro_pdf_url(
        _CONTRACTS_BY_ID["mega_pro_offpeak_fixed"], "VL", date(2026, 8, 1)
    )
    assert url.endswith("Mega-FR-EL-B2B-VL-082026-Offpeak-Bi0108-Fix.pdf")


def test_next_month_rolls_the_year() -> None:
    from custom_components.be_electricity_prices.providers.mega import next_month

    assert next_month(date(2026, 6, 1)) == date(2026, 7, 1)
    assert next_month(date(2026, 12, 1)) == date(2027, 1, 1)


async def test_archive_bills_each_month_at_its_own_realized_rate() -> None:
    """A Mega card reports the PREVIOUS month's regularisation figures.

    "Les derniers prix constates ... pour le mois de <month>" on the June card
    names May. On the live path that lag is unavoidable -- June's index does
    not exist yet -- but the archive walk was taking it as June's price, so
    every past month of the year-to-date was billed at the month before it,
    while the figure that actually bills it sat unread on the next card.
    Verified on four consecutive real cards: June was billed 14,24 c€/kWh
    (May's) where Mega settled 16,95.

    Only the energy and injection legs move. The DSO and tax overlays and the
    yearly fee stay the delivery month's, because those really are properties
    of its own card.
    """
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    assert isinstance(snap.energy, VariableRates)
    contract = mega_mod._CONTRACTS_BY_ID["mega_smart_flex"]
    before_fee = snap.energy.yearly_fixed_fee
    before_dsos = dict(snap.dsos)
    before_taxes = snap.taxes

    async def _realized(
        *_a: object, **_k: object
    ) -> tuple[dict[str, float], SupplierSnapshot]:
        return {
            "mono": 0.1799,
            "peak": 0.198,
            "offpeak": 0.167,
            "exclusive_night": 0.167,
            "injection": 0.0363,
        }, snap

    with patch.object(mega_mod, "_realized_rates_for_month", new=_realized):
        out = await mega_mod._apply_realized_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "wallonia",
            "WL",
            date(2026, 6, 1),
            snap,
        )
    assert isinstance(out.energy, VariableRates)
    assert out.energy.current == pytest.approx(0.1799)
    assert out.energy.peak == pytest.approx(0.198)
    assert out.energy.offpeak == pytest.approx(0.167)
    assert out.injection is not None
    assert out.injection.current == pytest.approx(0.0363)
    # Everything that belongs to the delivery month's own card is untouched.
    assert out.energy.yearly_fixed_fee == pytest.approx(before_fee)
    assert out.dsos == before_dsos
    assert out.taxes == before_taxes


async def test_a_band_the_next_card_leaves_unread_is_priced_from_the_others() -> None:
    """The June 2026 Flanders Cosy Flex and Smart Flex cards state May as
    "Compteur mono- horaire : 16.76.38; Jour : 16.76; Nuit : 14.2", and the
    mono token is refused. Keeping the May card's own mono in its place billed
    May at April's settled 13,81 c/kWh, because on the archive path a card's
    own figures are the month before's. Jour and Nuit both solve to one index
    through May's coefficients, and the mono formula at it is 15,38, the
    figure the collided token ends in. The June card printed May's pairs
    unchanged."""
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    card = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2026-10.pdf"), "flanders"
    )
    assert isinstance(card.energy, VariableRates)
    # The May 2026 Flanders card: its sentence names April, and its formulas
    # are "Epex * 1,113 + 3,6 c€/kWh" (mono), "* 1,2455" (jour) and "* 0,999"
    # (nuit), TVAC at 6%.
    may = replace(
        card,
        energy=replace(
            card.energy,
            current=0.1381,
            peak=0.15,
            offpeak=0.1278,
            exclusive_night=0.1278,
            formula_factor=1.17978,
            formula_base=0.03816,
            formula_factor_peak=1.32023,
            formula_base_peak=0.03816,
            formula_factor_offpeak=1.05894,
            formula_base_offpeak=0.03816,
            formula_factor_exclusive_night=1.05894,
            formula_base_exclusive_night=0.03816,
        ),
    )
    june_sentence = cards_mod._realized_rates(
        "Les derniers prix constates et utilises pour le calcul de votre "
        "facture de regularisation pour le mois de mai 2026 sont les suivants "
        "(c€/kWh) : Compteur mono-\nhoraire : 16.76.38; Jour : 16.76; "
        "Nuit : 14.2; Exclusif nuit : 14.2 ; Injection : 1.4. Pour plus"
    )
    assert "mono" not in june_sentence

    async def _realized(
        *_a: object, **_k: object
    ) -> tuple[dict[str, float], SupplierSnapshot]:
        return june_sentence, may

    with patch.object(mega_mod, "_realized_rates_for_month", new=_realized):
        out = await mega_mod._apply_realized_for_month(
            None,  # type: ignore[arg-type]
            mega_mod._CONTRACTS_BY_ID["mega_cosy_flex"],
            "flanders",
            "VL",
            date(2026, 5, 1),
            may,
        )
    assert isinstance(out.energy, VariableRates)
    assert out.energy.current == pytest.approx(0.1538, abs=1e-4)
    assert out.energy.peak == pytest.approx(0.1676)
    assert out.energy.offpeak == pytest.approx(0.142)
    assert out.injection is not None
    assert out.injection.current == pytest.approx(0.014)


async def test_a_settled_month_bills_its_stated_figure_and_a_cohort_its_own_pairs(
    freezer: Any,
) -> None:
    """Mega's figures for a month are the NEXT card's formulas at the month's
    index, and its base moves between the two: Cosy Flex Flanders states
    16,94 c/kWh for July 2026, the August card's 3,445 c base at the month's
    index, where July's own card prints 3,763. Rebuilt on July's pairs, an
    entry holding an ENTSO-E key was billed above the stated figure; both
    entries now bill it. The feed-in is the same: the stated 3,01 c is the
    August card's 0,80 x SPP - 2 at 62,63 EUR/MWh, the 62,65 EBEM and Trevion
    publish for July, where July's own 0,85 gives 3,33.

    A contract signed in July bills July at the stated figures too, keyed or
    not, and locks July's printed pairs for the months after: August at them
    on the index August's stated figures solve to through the September
    card's. October's card stands in for September's: it kept every
    pair."""
    from types import SimpleNamespace

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
        _cohort_injection_from_archived,
        _month_indexed_leg,
    )
    from custom_components.be_electricity_prices.const import CONF_API_KEY
    from custom_components.be_electricity_prices.injection import (
        _historical_injection_rate,
    )
    from custom_components.be_electricity_prices.pricing import (
        MeterType,
        energy_eur_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        InjectionRates,
        SpotMonthlyRates,
    )

    september = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2026-10.pdf"), "flanders"
    )
    assert isinstance(september.energy, VariableRates)
    assert september.injection is not None

    def card(base: float, feed_in_factor: float) -> SupplierSnapshot:
        """The Cosy Flex card of a month printing ``base`` on every meter."""
        assert isinstance(september.energy, VariableRates)
        assert september.injection is not None
        return replace(
            september,
            energy=replace(
                september.energy,
                formula_base=base,
                formula_base_peak=base,
                formula_base_offpeak=base,
                formula_base_exclusive_night=base,
            ),
            injection=replace(september.injection, factor=feed_in_factor),
        )

    july, august = card(0.03763, 0.85), card(0.03445, 0.80)
    stated = {
        date(2026, 7, 1): (
            {
                "mono": 0.1694,
                "peak": 0.1854,
                "offpeak": 0.1556,
                "exclusive_night": 0.1556,
                "injection": 0.0301,
            },
            august,
        ),
        date(2026, 8, 1): (
            {
                "mono": 0.1948,
                "peak": 0.2138,
                "offpeak": 0.1785,
                "exclusive_night": 0.1785,
                "injection": 0.0433,
            },
            september,
        ),
    }

    async def _realized(
        *args: Any, **_k: object
    ) -> tuple[dict[str, float], SupplierSnapshot]:
        return stated[args[-1]]

    settled = {}
    with patch.object(mega_mod, "_realized_rates_for_month", new=_realized):
        for month, printed in ((date(2026, 7, 1), july), (date(2026, 8, 1), august)):
            settled[month] = await mega_mod._apply_realized_for_month(
                None,  # type: ignore[arg-type]
                mega_mod._CONTRACTS_BY_ID["mega_cosy_flex"],
                "flanders",
                "VL",
                month,
                printed,
            )
    july, august = settled[date(2026, 7, 1)], settled[date(2026, 8, 1)]
    keyed = SimpleNamespace(data={CONF_API_KEY: "k"})
    tz = ZoneInfo("Europe/Brussels")
    noon, night = (
        datetime(2026, 7, 14, 12, tzinfo=tz),
        datetime(2026, 7, 14, 23, tzinfo=tz),
    )
    cases: tuple[tuple[datetime, MeterType, float], ...] = (
        (noon, "mono", 0.1694),
        (noon, "bi", 0.1854),
        (night, "bi", 0.1556),
    )

    # The month bills its stated figures, keyed or not.
    energy = july.energy
    assert isinstance(energy, VariableRates) and energy.settled_as_stated
    assert energy.formula_base == pytest.approx(0.03763)
    assert energy.index_realised == pytest.approx((0.1694 - 0.03445) / 1.17978)
    assert _month_indexed_leg(july, keyed) is None  # type: ignore[arg-type]
    for when, meter, figure in cases:
        assert energy_eur_per_kwh(energy, when, None, meter) == pytest.approx(figure)
    feed_in = july.injection
    assert isinstance(feed_in, InjectionRates) and feed_in.factor == pytest.approx(0.85)
    assert feed_in.index_realised == pytest.approx(0.06265, abs=5e-5)
    credit = _historical_injection_rate(feed_in, feed_in.index_realised)
    assert credit == pytest.approx(0.0301)

    # A contract signed in July bills August on July's printed pairs at the
    # index August's stated figures solve to.
    assert isinstance(august.energy, VariableRates)
    index = august.energy.index_realised
    assert index is not None
    assert index == pytest.approx((0.1948 - 0.03551) / 1.17978)
    leg = _cohort_energy_from_archived(july)
    assert isinstance(leg, SpotMonthlyRates)
    leg = replace(leg, index_realised=index)
    assert energy_eur_per_kwh(
        leg, datetime(2026, 8, 12, 12, tzinfo=tz), None, "mono"
    ) == pytest.approx(1.17978 * index + 0.03763)
    cohort_feed_in = _cohort_injection_from_archived(july, august)
    assert cohort_feed_in is not None and not cohort_feed_in.settled_as_stated
    assert cohort_feed_in.factor == pytest.approx(0.85)
    belpex = cohort_feed_in.index_realised
    assert belpex is not None
    assert belpex == pytest.approx((0.0433 + 0.02) / 0.80)
    assert _historical_injection_rate(cohort_feed_in, belpex) == pytest.approx(
        0.85 * belpex - 0.02
    )

    # Through the month splice, for an entry signed in July with a key and
    # one without: July bills the stated figures, August July's pairs.
    from custom_components.be_electricity_prices import cohort
    from custom_components.be_electricity_prices.const import (
        CONF_CONTRACT,
        CONF_SUPPLIER,
        CONF_TARIFF_CARD_DATE,
    )

    freezer.move_to("2026-10-10 12:00:00+02:00")

    async def _month(*args: Any, **_k: object) -> SupplierSnapshot:
        return settled[args[5]]

    signed = {
        CONF_SUPPLIER: "mega",
        CONF_CONTRACT: "mega_cosy_flex",
        CONF_TARIFF_CARD_DATE: "2026-07-01",
    }
    with (
        patch.object(cohort, "_snapshot_for_month", new=_month),
        patch.object(cohort, "month_card", new=_month),
    ):
        for data in (signed | {CONF_API_KEY: "k"}, signed):
            billed = {
                month: await cohort._effective_snapshot_for_month(
                    None,  # type: ignore[arg-type]
                    None,  # type: ignore[arg-type]
                    EXTRACTORS["mega"],
                    "mega_cosy_flex",
                    "flanders",
                    month,
                    september,
                    SimpleNamespace(data=data),  # type: ignore[arg-type]
                )
                for month in settled
            }
            assert billed[date(2026, 7, 1)] == july
            for when, meter, figure in cases:
                assert energy_eur_per_kwh(
                    billed[date(2026, 7, 1)].energy, when, None, meter
                ) == pytest.approx(figure)
            assert billed[date(2026, 8, 1)].injection == cohort_feed_in
            # Both legs off July's card: the settled index needs no key.
            assert billed[date(2026, 8, 1)].energy == leg


async def test_archive_keeps_its_own_rates_when_the_next_card_is_absent() -> None:
    """The newest month has no following card yet, so it keeps the figures it
    has, the best available, but says they can still move. Unflagged, the
    running month's row cached on the 30th turned into a closed month at
    midnight and kept last month's figures for good: a keyless Smart Flex
    September stayed at 0,1943 where Mega settled it at 0,2291."""
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    contract = mega_mod._CONTRACTS_BY_ID["mega_smart_flex"]

    async def _none(*_a: object, **_k: object) -> None:
        return None

    with patch.object(mega_mod, "_realized_rates_for_month", new=_none):
        out = await mega_mod._apply_realized_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "wallonia",
            "WL",
            date(2026, 6, 1),
            snap,
        )
    assert out.provisional
    assert out == replace(snap, provisional=True)


async def test_archive_keeps_its_own_rates_when_the_next_card_states_none() -> None:
    """A following card that is out and names no figure for the month cannot
    be waited on: the month keeps its own card's figures as settled."""
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    contract = mega_mod._CONTRACTS_BY_ID["mega_smart_flex"]

    async def _empty(
        *_a: object, **_k: object
    ) -> tuple[dict[str, float], SupplierSnapshot]:
        return {}, snap

    with patch.object(mega_mod, "_realized_rates_for_month", new=_empty):
        out = await mega_mod._apply_realized_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "wallonia",
            "WL",
            date(2026, 6, 1),
            snap,
        )
    assert out is snap


async def test_the_running_months_next_card_is_not_out(freezer: Any) -> None:
    """For the running month there is no next card to read, and asking for it
    costs no request."""
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    freezer.move_to("2026-09-30 22:00:00+02:00")
    contract = mega_mod._CONTRACTS_BY_ID["mega_pro_smart_flex"]
    with patch.object(
        mega_mod, "_archive_pdf_urls", new=AsyncMock(side_effect=AssertionError)
    ):
        got = await mega_mod._realized_rates_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "wallonia",
            "WL",
            date(2026, 9, 1),
        )
    assert got is None


async def test_a_timeout_on_the_next_card_is_retried_not_filed() -> None:
    """A timeout says nothing about the next card. Read as "not out" it would
    only delay the month; read as "out with no figure" it would file the
    estimate for good. It is raised, so the month cache retries."""
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    contract = mega_mod._CONTRACTS_BY_ID["mega_smart_flex"]

    async def _url(*_a: object, **_k: object) -> list[str]:
        return [f"{_CDN}next.pdf"]

    timeout = ExtractorError("network error fetching next.pdf: TimeoutError")
    with (
        _cdn({"next.pdf": timeout}),
        patch.object(mega_mod, "_archive_pdf_urls", new=_url),
        pytest.raises(ExtractorError, match="network error fetching"),
    ):
        await mega_mod._realized_rates_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "wallonia",
            "WL",
            date(2026, 6, 1),
        )


_SMART_PRO = {
    f"B2B-{code}-{month}2026-Smart01{month}.pdf": (
        FIXTURES / f"archive_text_mega_pro_smart_flex_{region}_2026-{month}.txt"
    ).read_text(encoding="utf-8")
    for region, code, month in (("v", "VL", "09"), ("v", "VL", "10"), ("w", "WL", "10"))
}


async def test_a_card_stating_no_formula_takes_the_index_of_another_region(
    freezer: Any,
) -> None:
    """Flanders' professional Smart Flex cards state the month before's prices
    and print no formula since October 2026, so September settled on prices
    alone and a contract signed earlier, with no key, was billed those rather
    than its own formula. The Walloon card of October states the same month
    and prints one."""
    freezer.move_to("2026-12-27 12:00:00+01:00")
    with _cdn(_SMART_PRO) as cdn:
        snap = await mega_mod.fetch_for_month(
            None,  # type: ignore[arg-type]
            "mega_pro_smart_flex",
            "flanders",
            date(2026, 9, 1),
        )
    assert snap is not None and not snap.provisional
    energy = snap.energy
    assert isinstance(energy, VariableRates) and energy.settled_as_stated
    # Flanders' own prices and formula, and the index 21,02 c is at on
    # Wallonia's "Epex RLP x 1,1095 + 2,75".
    assert energy.current == pytest.approx(0.2107)
    assert energy.formula_factor == pytest.approx(1.113)
    index = energy.index_realised
    assert index is not None
    assert index == pytest.approx((0.2102 - 0.0275) / 1.1095)
    # Its own formula gives its price there, to the 0,01 c the cards round at.
    assert 1.113 * index + 0.0275 == pytest.approx(0.2107, abs=1e-4)
    # One more card read, and no other region's asked for.
    assert cdn.read == [
        "B2B-VL-092026-Smart0109.pdf",
        "B2B-VL-102026-Smart0110.pdf",
        "B2B-WL-102026-Smart0110.pdf",
    ]


async def test_a_month_keeps_its_stated_prices_where_the_other_region_has_no_card(
    freezer: Any,
) -> None:
    """No card of the other region leaves the month as its own cards settle it,
    once the month that card is out in is over: in its first days it may come
    after the region's own. A timeout there says nothing about the card, so
    the month is asked again rather than kept without its index."""
    freezer.move_to("2026-12-27 12:00:00+01:00")
    *flemish, walloon = _SMART_PRO
    cards: dict[str, str | ExtractorError] = {n: _SMART_PRO[n] for n in flemish}
    ask = (None, "mega_pro_smart_flex", "flanders", date(2026, 9, 1))
    with _cdn(cards):
        snap = await mega_mod.fetch_for_month(*ask)  # type: ignore[arg-type]
    assert snap is not None and not snap.provisional
    assert isinstance(snap.energy, VariableRates) and snap.energy.settled_as_stated
    assert snap.energy.current == pytest.approx(0.2107)
    assert snap.energy.index_realised is None
    freezer.move_to("2026-10-01 09:00:00+02:00")
    with _cdn(cards):
        early = await mega_mod.fetch_for_month(*ask)  # type: ignore[arg-type]
    assert early == replace(snap, provisional=True)
    cards[walloon] = ExtractorError("network error fetching a card: TimeoutError")
    with _cdn(cards), pytest.raises(ExtractorError, match="network error fetching"):
        await mega_mod.fetch_for_month(*ask)  # type: ignore[arg-type]


async def test_a_fixed_card_is_never_re_read_from_the_next_month() -> None:
    """Only variable and Impact cards carry the simulation disclaimer; a fixed
    card's table IS its billed rate, so it must not trigger the extra fetch."""
    from custom_components.be_electricity_prices.providers import mega as mega_mod

    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_v.pdf"), "flanders"
    )
    contract = mega_mod._CONTRACTS_BY_ID["mega_smart_fixed"]

    async def _boom(*_a: object, **_k: object) -> dict[str, float]:
        raise AssertionError("a fixed contract must not fetch the next card")

    with patch.object(mega_mod, "_realized_rates_for_month", new=_boom):
        out = await mega_mod._apply_realized_for_month(
            None,  # type: ignore[arg-type]
            contract,
            "flanders",
            "VL",
            date(2026, 6, 1),
            snap,
        )
    assert out is snap


async def test_pro_textless_card_is_not_rolled_back_to_last_month() -> None:
    """Mega's professional fetch falls back a month when the new card has
    not landed yet. A card that downloaded fine with no text layer must not
    take that path.

    Worse here than on Bolt: three of the professional contracts are
    variable and one is dynamic, so last month's card carries last month's
    index. Rolling back silently would bill the wrong rate, not merely a
    stale one, with no Repairs card and no staleness signal to show for it.
    """
    import io
    from unittest.mock import patch

    import pypdf

    from custom_components.be_electricity_prices.providers import _pdf
    from custom_components.be_electricity_prices.providers.base import (
        CardNotReadableError,
    )

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    writer.write(buf)
    textless = buf.getvalue()

    served: list[str] = []

    async def _serve(session: object, url: str, **_kw: object) -> bytes:
        served.append(url)
        return textless

    with (
        patch.object(mega_mod, "_fetch_listing_html", new=AsyncMock(return_value="")),
        patch.object(days_mod, "head_or_raise", new=AsyncMock()),
        patch.object(_pdf, "_fetch_validated_pdf_bytes", _serve),
        pytest.raises(CardNotReadableError),
    ):
        await mega_fetch(
            None,  # type: ignore[arg-type]
            "mega_pro_dynamic",
            "wallonia",
        )
    # It must not have reached for the previous month's card.
    assert len(served) == 1


async def test_pro_transient_error_is_not_rolled_back_to_last_month() -> None:
    """The same fallback caught every failure the fetch helpers classify as
    transient, so one timeout on the current month's card served last
    month's card as this month's, with its index, overlays and taxes, for the
    24 h TTL a probe-less contract gets, no error recorded and no Repairs
    card. Only a card that is not there yet, which answers 404, may take the
    previous month; a transient failure surfaces like everywhere else."""
    first = "B2B-WL-102026-Smart0110-{}.pdf"
    timeout = ExtractorError("network error fetching a card: TimeoutError")
    last = "B2B-WL-092026-Smart0109-Fixed.pdf"
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    early = patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 10, 2)))
    with (
        _cdn({first.format("Fixed"): timeout, last: text}) as cdn,
        early,
        pytest.raises(ExtractorError, match="network error"),
    ):
        await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
    assert cdn.asked == [first.format("Fixed")]
    assert cdn.read == []

    # The control: a card that is not published yet still rolls back a month,
    # early in the month, once this month's is missing under each of its names,
    # to the newest of last month's.
    later = "B2B-WL-092026-Smart0809-Fixed.pdf"
    undated = "B2B-WL-102026-Smart-{}.pdf"
    missing = [n.format(v) for n in (first, undated) for v in ("Fixed", "Fix")]
    with _cdn({last: text, later: text}) as cdn, early:
        snap = await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
        assert cdn.asked[:5] == [*missing, last]
        assert cdn.read == [missing[-1], later]
        assert snap.source_url == _CDN + later

        # The next hour asks for this month's card again, but last month's,
        # superseded and unchanging, is not downloaded a second time.
        cdn.asked.clear()
        cdn.read.clear()
        again = await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
    assert cdn.asked == missing
    assert cdn.read == [missing[-1]]
    assert again.source_url == snap.source_url


def _on(day: date) -> Callable[..., datetime]:
    """A stand-in for dt_util.now pinned to noon on ``day``."""
    from homeassistant.util import dt as dt_util

    def _now(*_a: object, **_k: object) -> datetime:
        return datetime(
            day.year, day.month, day.day, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE
        )

    return _now


def test_pro_pdf_urls_try_both_spellings_of_the_fixed_variant() -> None:
    """Mega moves a product between "-Fixed" and "-Fix": Off-peak has always
    been "-Fix", and the October 2026 pro Zen Fixed card came out as "-Fix"
    while "-Fixed" answered the CDN's HTML stub."""
    from custom_components.be_electricity_prices.providers.mega import (
        _CONTRACTS_BY_ID,
        _pro_pdf_urls,
    )

    month = date(2026, 10, 1)
    assert [
        u.rsplit("/", 1)[-1]
        for u in _pro_pdf_urls(_CONTRACTS_BY_ID["mega_pro_zen_fixed"], "VL", month)
    ] == [
        "Mega-FR-EL-B2B-VL-102026-Zen0110-Fixed.pdf",
        "Mega-FR-EL-B2B-VL-102026-Zen0110-Fix.pdf",
        "Mega-FR-EL-B2B-VL-102026-Zen-Fixed.pdf",
        "Mega-FR-EL-B2B-VL-102026-Zen-Fix.pdf",
    ]
    assert [
        u.rsplit("/", 1)[-1]
        for u in _pro_pdf_urls(_CONTRACTS_BY_ID["mega_pro_offpeak_fixed"], "WL", month)
    ] == [
        "Mega-FR-EL-B2B-WL-102026-Offpeak-Bi0110-Fix.pdf",
        "Mega-FR-EL-B2B-WL-102026-Offpeak-Bi0110-Fixed.pdf",
        "Mega-FR-EL-B2B-WL-102026-Offpeak-Bi-Fix.pdf",
        "Mega-FR-EL-B2B-WL-102026-Offpeak-Bi-Fixed.pdf",
    ]
    assert len(_pro_pdf_urls(_CONTRACTS_BY_ID["mega_pro_smart_flex"], "WL", month)) == 2


@pytest.mark.parametrize(
    ("month", "read"), [("09", "-ND"), ("10", ""), ("11", ""), ("12", "")]
)
async def test_an_sme_contract_is_on_the_card_the_listing_links(
    month: str, read: str
) -> None:
    """Mega files the SME pair in two editions at one price: "-ND", which its
    listing linked in September and the first days of October 2026, and one
    that takes 180 EUR and 1,3 c/kWh off a new contract's first year, which
    it has linked since. Read as "-ND" all along, the discount was missed."""
    from custom_components.be_electricity_prices.providers.mega import (
        _CONTRACTS_BY_ID,
        _pro_pdf_urls,
    )

    first = date(2026, int(month), 1)
    for contract, variant in (
        ("mega_pro_sme_fixed", "-Fixed"),
        ("mega_pro_sme_flex", ""),
    ):
        names = [
            f"B2B-WL-{month}2026-SME01{month}{edition}{variant}.pdf"
            for edition in ("-ND", "")
        ]
        urls = _pro_pdf_urls(_CONTRACTS_BY_ID[contract], "WL", first)
        with _cdn(dict.fromkeys(names, "a card")):
            issued = await days_mod.issued_cards(None, urls, first)  # type: ignore[arg-type]
        assert issued == {
            first: f"{_CDN}B2B-WL-{month}2026-SME01{month}{read}{variant}.pdf"
        }


@pytest.mark.parametrize(
    ("listed", "read"),
    [
        ("B2B-WL-122026-SME0112-Fixed.pdf", "0112"),
        ("B2B-WL-122026-SME0112-ND-Fixed.pdf", "0112-ND"),
        # Another region's says nothing of this one, and no page nothing at all.
        ("B2B-VL-122026-SME0112-ND-Fixed.pdf", "0112"),
        (None, "0112"),
        # A later card of the month, in either edition.
        ("B2B-WL-122026-SME1112-ND-Fixed.pdf", "1112-ND"),
        ("B2B-WL-122026-SME1112-Fixed.pdf", "1112"),
        # And the last of two, another product still on the first one's day.
        ("B2B-WL-122026-SME2012-ND-Fixed.pdf", "2012-ND"),
        ("B2B-WL-122026-SME2012-Fixed.pdf", "2012"),
    ],
)
async def test_this_months_sme_card_is_the_one_the_listing_links(
    listed: str | None, read: str
) -> None:
    """Both editions are filed every month, and which of the two Mega sells is
    its listing's to say, on a card put up during the month as well."""
    text = (FIXTURES / "archive_text_mega_pro_sme_fixed_w_2026-12.txt").read_text(
        encoding="utf-8"
    )
    december = "B2B-WL-122026-SME{}-Fixed.pdf"
    filed = {
        december.format(day + edition): text
        for day in ("0112", "1112", "2012")
        if day[:2] <= read[:2]
        for edition in ("", "-ND")
    }
    now = patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 12, 23)))
    with _cdn(filed, listed, "B2C-WL-122026-Cosy1112.pdf") as cdn, now:
        await mega_fetch(None, "mega_pro_sme_fixed", "wallonia")  # type: ignore[arg-type]
    assert cdn.read == [december.format(read)]


@pytest.mark.parametrize(
    ("contract", "region", "first"),
    [
        ("mega_pro_sme_fixed", "wallonia", date(2026, 9, 1)),
        ("mega_pro_sme_flex", "wallonia", date(2026, 9, 1)),
        ("mega_dynamic", "wallonia", date(2026, 3, 1)),
        ("mega_pro_dynamic", "brussels", date(2025, 8, 1)),
        # On file since April 2022, and misread: the Smart Flex of April 2023,
        # "17 15.68 5.57", prints a new customer's price before the feed-in's.
        ("mega_pro_smart_flex", "flanders", date(2023, 8, 1)),
        ("mega_smart_fixed", "wallonia", date(2023, 8, 1)),
    ],
)
async def test_no_card_is_asked_for_from_before_the_first_one(
    contract: str, region: str, first: date
) -> None:
    """The daily archive run looks for every month of the last year it holds
    no row for, and asked for two to four names in each of them, every day."""
    now = patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 12, 23)))
    before = first - timedelta(days=1)
    with _cdn({}, "B2C-WL-122026-Smart0112-Fixed.pdf") as cdn, now:
        for asked in (
            mega_mod.fetch_for_month(None, contract, region, before.replace(day=1)),  # type: ignore[arg-type]
            mega_mod.fetch_on_day(None, contract, region, before),  # type: ignore[arg-type]
        ):
            assert await asked is None
        assert not cdn.asked and not cdn.read
        await mega_mod.fetch_for_month(None, contract, region, first)  # type: ignore[arg-type]
        assert cdn.asked


def test_an_sme_card_takes_its_discount_off_the_first_year() -> None:
    """ "une reduction de 1,3 c/kWh (HTVA) sur le prix de l'energie [...] et
    d'une reduction de 180 EUR (HTVA) sur la redevance fixe [...] plafonne a
    1480 EUR (HTVA)", and a bonus of 1 c/kWh on the feed-in."""
    text = (FIXTURES / "archive_text_mega_pro_sme_fixed_w_2026-12.txt").read_text(
        encoding="utf-8"
    )
    snap = parse_snapshot("mega_pro_sme_fixed", text, "wallonia")
    assert snap.welcome_credit_eur == pytest.approx(180.0)
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.013)
    assert snap.welcome_credit_cap_eur == pytest.approx(1480.0)
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)


@pytest.mark.freeze_time("2026-12-24 12:00:00+01:00")
@pytest.mark.parametrize(
    "own", ["mega_pro_sme_fixed", "mega_pro_smart_fixed"], ids=["own", "compared"]
)
@pytest.mark.parametrize(
    ("start", "signed", "granted"),
    [
        ("2025-05-10", None, False),
        ("2026-08-20", None, False),
        # Moved over to the pair, dated from the start of its supply.
        ("2025-05-10", "2026-10-01", True),
        ("2026-10-12", None, True),
        ("2026-11-02", "2026-10-28", True),
    ],
)
async def test_an_sme_contract_older_than_the_pair_is_granted_no_discount(
    hass: HomeAssistant, own: str, start: str, signed: str | None, granted: bool
) -> None:
    """Mega filed its first SME cards in September 2026, so a contract begun
    before was not signed on one. With no card of that month to read, the
    current one stood in for it: 180 EUR and 1,3 c/kWh off, 383 EUR including
    VAT at 10.500 kWh, that no card granted."""
    text = (FIXTURES / "archive_text_mega_pro_sme_fixed_w_2026-12.txt").read_text(
        encoding="utf-8"
    )
    december = parse_snapshot("mega_pro_sme_fixed", text, "wallonia")
    dates: dict[str, Any] = {} if signed is None else {"tariff_card_date": signed}
    entry = make_entry(
        supplier="mega", contract=own, contract_start_date=start, **dates
    )

    async def month_card(*args: Any, **_kwargs: Any) -> SupplierSnapshot | None:
        return None if args[5] < date(2026, 9, 1) else december

    with (
        patch.object(cohort, "month_card", month_card),
        patch.object(cohort, "month_card_cached", MagicMock(return_value=True)),
    ):
        card = await cohort.signing_month_snapshot(
            hass,
            None,  # type: ignore[arg-type]
            EXTRACTORS["mega"],
            "mega_pro_sme_fixed",
            "wallonia",
            entry,
            december,
        )
    assert card.welcome_credit_eur == (pytest.approx(180.0) if granted else None)
    assert grants_a_welcome_credit(card) is granted
    assert card.energy == december.energy


def test_the_products_that_came_later_carry_the_month_of_their_first_card() -> None:
    """No name of the CDN's holds an earlier card of these products. The
    others, Dynamic in Flanders among them, were sold before the first cards
    read, August 2023's."""
    everywhere = {
        "mega_online_fixed": date(2025, 1, 1),
        "mega_pro_online_fixed": date(2025, 1, 1),
        "mega_zen_fixed": date(2026, 2, 1),
        "mega_pro_zen_fixed": date(2026, 2, 1),
        "mega_offpeak_fixed": date(2026, 2, 1),
        "mega_pro_offpeak_fixed": date(2026, 2, 1),
        "mega_offpeak_flex": date(2026, 2, 1),
        "mega_pro_sme_fixed": date(2026, 9, 1),
        "mega_pro_sme_flex": date(2026, 9, 1),
    }
    contracts = EXTRACTORS["mega"].contracts
    assert {c.first_read for c in contracts} == {date(2023, 8, 1)}
    known = {
        (c.id, region): first for c in contracts for region, first in c.first_cards
    }
    assert known == {
        **{(c, r): first for c, first in everywhere.items() for r in REGIONS},
        ("mega_offpeak_impact_var", "wallonia"): date(2026, 5, 1),
        ("mega_dynamic", "brussels"): date(2025, 8, 1),
        ("mega_pro_dynamic", "brussels"): date(2025, 8, 1),
        ("mega_dynamic", "wallonia"): date(2026, 3, 1),
        ("mega_pro_dynamic", "wallonia"): date(2026, 3, 1),
    }


@pytest.mark.parametrize(
    ("contract", "region", "start", "signed", "since"),
    [
        ("mega_pro_zen_fixed", "wallonia", "2025-11-03", None, None),
        ("mega_pro_zen_fixed", "wallonia", "2026-02-10", None, "2026-02-10"),
        # Sold for longer than Mega names its cards by the day.
        ("mega_cosy_fixed", "wallonia", "2025-01-15", None, "2025-01-15"),
        # Dynamic was sold in Flanders before the two other regions.
        ("mega_dynamic", "wallonia", "2026-01-15", None, None),
        ("mega_dynamic", "wallonia", "2026-03-01", None, "2026-03-01"),
        ("mega_dynamic", "brussels", "2025-07-15", None, None),
        ("mega_dynamic", "brussels", "2025-08-01", None, "2025-08-01"),
        ("mega_dynamic", "flanders", "2024-05-01", None, "2024-05-01"),
        # Moved over to a card of its own, dated from the start of the supply.
        ("mega_dynamic", "brussels", "2025-06-10", "2025-08-01", "2025-08-01"),
        ("mega_dynamic", "brussels", "2025-06-10", "2026-01-15", "2026-01-01"),
        ("mega_dynamic", "brussels", "2025-08-01", "2025-07-01", None),
        # A year on, the card may be the renewal of the one moved to.
        ("mega_dynamic", "brussels", "2025-06-10", "2026-07-15", "2026-07-01"),
        ("mega_dynamic", "brussels", "2025-06-10", "2026-08-01", None),
        # Renewed on a product that was sold already, if only that month.
        ("mega_dynamic", "flanders", "2024-05-01", "2026-01-15", "2024-05-01"),
        ("mega_dynamic", "brussels", "2025-08-01", "2026-01-15", "2025-08-01"),
        # Or longer than its cards are read.
        ("mega_smart_fixed", "wallonia", "2022-05-01", "2026-03-01", "2022-05-01"),
        ("mega_smart_fixed", "wallonia", "2022-05-01", None, None),
        ("mega_smart_fixed", "wallonia", "2023-08-01", None, "2023-08-01"),
        # Granted to whoever chooses it on the residential cards since then.
        ("mega_smart_fixed", "wallonia", "2022-05-01", "2026-09-30", "2022-05-01"),
        ("mega_smart_fixed", "wallonia", "2022-05-01", "2026-10-15", "2026-10-01"),
        ("mega_dynamic", "brussels", "2025-06-10", "2026-11-01", "2026-11-01"),
        ("mega_pro_smart_fixed", "wallonia", "2022-05-01", "2026-10-15", "2022-05-01"),
        ("mega_smart_fixed", "wallonia", "2026-11-20", "2026-10-15", "2026-11-20"),
        # Off the market on 30 October 2026, its October card the last.
        ("mega_offpeak_fixed", "wallonia", "2025-06-01", "2026-10-15", "2026-10-01"),
        ("mega_offpeak_fixed", "wallonia", "2025-06-01", "2026-11-15", None),
        ("mega_offpeak_fixed", "wallonia", "2026-03-10", "2026-11-15", "2026-03-10"),
    ],
)
def test_a_contract_older_than_its_product_is_credited_from_the_card_it_moved_to(
    contract: str, region: str, start: str, signed: str | None, since: str | None
) -> None:
    """None is due in 2026 on a product first sold that February and paid for
    after a year: a contract that kept the date its supply began took the
    current card's, 756 EUR on pro Zen Fixed at 10.500 kWh. One that typed the
    card it moved to is owed that card's, a year from its month: 79,70 EUR in
    August 2026 on Dynamic's of August 2025. So is any customer who chose a
    residential one since October 2026: 380 EUR a year on Smart Fixed's of
    December in Brussels, at 3.500 kWh."""
    card = make_snapshot(supplier="mega", contract=contract, welcome_credit_eur=100.0)
    dates: dict[str, Any] = {} if signed is None else {"tariff_card_date": signed}
    entry = make_entry(
        supplier="mega",
        contract=contract,
        region=region,
        contract_start_date=start,
        **dates,
    )
    granted = grants_a_welcome_credit(_signed_as(card, entry))
    credited = credited_from(entry) if granted else None
    assert credited == (None if since is None else date.fromisoformat(since))


@pytest.mark.parametrize(
    ("supplier", "contract", "since"),
    [
        ("engie", "engie_easy_fixed", "2022-05-01"),
        # First sold in February 2026: the household moved to it since.
        ("mega", "mega_zen_fixed", "2026-03-01"),
        ("octaplus", "octaplus_boostfix", "2026-03-01"),
    ],
)
def test_every_contract_compared_is_credited_from_one_day(
    supplier: str, contract: str, since: str
) -> None:
    """The comparison page credits a candidate as if signed when the household
    signed its own contract, so the day is read off that one. Read off the
    candidate's, Mega's counted from the card month typed for an Engie supply
    of 2022, 405 EUR for Smart Fixed, and ranked first on it. Counted from the
    start of the supply, nothing was credited beside an own contract that was."""
    entry = make_entry(
        supplier=supplier,
        contract=contract,
        region="wallonia",
        contract_start_date="2022-05-01",
        tariff_card_date="2026-03-01",
    )
    assert credited_from(entry) == date.fromisoformat(since)


async def test_pro_card_under_its_other_spelling_is_this_months() -> None:
    """The renamed card is found for the month it belongs to, instead of the
    previous month's being served in its place all month."""
    renamed = "B2B-WL-102026-Smart0110-Fix.pdf"
    with (
        _cdn({renamed: fixture_text("mega_pro_smart_fixed_w.pdf")}) as cdn,
        patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 10, 12))),
    ):
        snap = await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
    assert snap.source_url == _CDN + renamed
    assert cdn.read == [renamed]


async def test_pro_card_missing_past_the_grace_is_reported_not_rolled_back() -> None:
    """Early in a month a missing professional card is a publication lag and
    last month's stands in. Past the grace it has moved instead, and rolling
    back served September's card for all of October with no error."""
    late = date(2026, 10, mega_mod._PRO_PUBLICATION_GRACE_DAYS + 1)
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    with (
        _cdn({"B2B-WL-092026-Smart0109-Fixed.pdf": text}) as cdn,
        patch.object(mega_mod.dt_util, "now", new=_on(late)),
        pytest.raises(ExtractorError, match="expected a PDF"),
    ):
        await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
    assert all("-102026-" in name for name in cdn.asked + cdn.read)


async def test_a_professional_contract_is_priced_on_the_newest_card() -> None:
    """Mega issues its professional cards again on the days it issues the
    residential ones, and links only the SME pair, so the one of the 1st alone
    was ever read: the professional Smart Fixed of April 2026 stayed at 16,86
    c/kWh to the end of the month, sold at 15,65 from the 22nd."""
    april = "B2B-WL-042026-Smart{}04-Fixed.pdf"
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    for today, day in ((21, "08"), (22, "22"), (30, "22")):
        with (
            _cdn({april.format(d): text for d in ("01", "08", "22")}) as cdn,
            patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 4, today))),
        ):
            snap = await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
        assert snap.source_url == _CDN + april.format(day)
        assert cdn.read == [april.format(day)]
        assert len(cdn.asked) == today


@pytest.mark.parametrize(
    ("listed", "asked"),
    [
        # Another product's reissue: Mega brings them out on the same days.
        ("B2C-BX-042026-Cosy2204.pdf", ["01", "22"]),
        ("B2C-BX-042026-Cosy0104.pdf", ["01"]),
        # The listing has moved on, or gives no day: every day up to today.
        ("B2C-BX-052026-Cosy0105.pdf", [f"{day:02d}" for day in range(1, 25)]),
        ("B2C-BX-042026-Offpeak-Impact-Var.pdf", None),
        (None, None),
    ],
)
async def test_only_the_days_the_listing_shows_are_asked_for(
    listed: str | None, asked: list[str] | None
) -> None:
    """Every professional card asked for on every day so far takes a daily
    run some eight hundred requests by the end of a month, to a site that has
    shut the runners out before."""
    april = "B2B-WL-042026-Smart{}04-Fixed.pdf"
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    now = patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 4, 24)))
    with _cdn({april.format(d): text for d in ("01", "22")}, listed) as cdn, now:
        await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
    every_day = [f"{day:02d}" for day in range(1, 25)]
    assert cdn.asked == [april.format(day) for day in asked or every_day]


async def test_a_listing_that_does_not_load_leaves_the_professional_cards() -> None:
    """They are found by name, so the page is only there to save requests."""
    april = "B2B-WL-042026-Smart{}04-Fixed.pdf"
    text = fixture_text("mega_pro_smart_fixed_w.pdf")
    down = AsyncMock(side_effect=ExtractorError("network error fetching the listing"))
    with (
        _cdn({april.format(d): text for d in ("01", "22")}) as cdn,
        patch.object(mega_mod, "_fetch_listing_html", new=down),
        patch.object(mega_mod.dt_util, "now", new=_on(date(2026, 4, 24))),
    ):
        snap = await mega_fetch(None, "mega_pro_smart_fixed", "wallonia")  # type: ignore[arg-type]
    assert snap.source_url == _CDN + april.format("22")
    assert len(cdn.asked) == 24


def test_the_days_a_listing_shows_are_read_in_step_with_its_length() -> None:
    """A page of the 8 MiB one is read to, made of a card name's opening, held
    Home Assistant up for 6 s on a Raspberry Pi, for each professional
    contract."""
    december = date(2026, 12, 23)
    page = "-122026-" * (1024 * 1024)
    began = time.process_time()
    assert days_mod.days_listed(page, december) is None
    assert time.process_time() - began < 1
    listing = (FIXTURES / "mega_listing.html").read_text()
    assert days_mod.days_listed(listing, date(2026, 4, 25)) == {1, 8, 22}


def test_cap_parses_the_energy_price_ceiling() -> None:
    """Mega Cap is the one product that caps what the commodity can cost:
    "la composante energie facturee est limitee a un plafond de ... vous payez
    le minimum entre les prix variables mensuels et ce plafond", guaranteed a
    year from the start of supply. Nothing parsed it, so the integration
    priced straight through the cap the customer chose the product for."""
    from custom_components.be_electricity_prices.providers._mega_cards import (
        _energy_price_ceiling,
    )

    residential = (
        "La composante energie facturee est limitee a un plafond de : "
        "(c\u20ac/kWh TVAC) Compteur mono-horaire : 49,84; Jour : 55,48; "
        "Nuit : 46,02; Exclusif nuit : 46,02. Vous payez le minimum entre les "
        "prix variables mensuels et ce plafond applique a votre consommation."
    )
    assert _energy_price_ceiling(residential) == {
        "mono": pytest.approx(0.4984),
        "peak": pytest.approx(0.5548),
        "offpeak": pytest.approx(0.4602),
        "exclusive_night": pytest.approx(0.4602),
    }

    # The professional edition prints the same sentence on its own basis.
    professional = residential.replace("TVAC", "HTVA").replace("49,84", "47,02")
    assert _energy_price_ceiling(professional)["mono"] == pytest.approx(0.4702)

    # Every other card prints no such sentence.
    assert _energy_price_ceiling("Carte tarifaire, prix variables mensuels") == {}


def test_the_energy_ceiling_is_applied_per_slot_and_per_meter() -> None:
    """A ceiling is a min(), so it belongs on each slot's own rate. Clamping a
    monthly or annual average instead would let an expensive month shelter
    under a cheap one, which is the opposite of what the guarantee sells."""
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import VariableRates

    when = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
    capped = VariableRates(
        current=0.60,
        peak=0.62,
        offpeak=0.55,
        ceiling_single=0.4984,
        ceiling_peak=0.5548,
        ceiling_offpeak=0.4602,
        ceiling_exclusive_night=0.4602,
    )
    assert energy_eur_per_kwh(
        capped, when, None, meter="mono", region="wallonia"
    ) == pytest.approx(0.4984)
    # The bi-hourly meter takes its own band's ceiling, not the mono one.
    assert energy_eur_per_kwh(
        capped, when, None, meter="bi", region="wallonia"
    ) == pytest.approx(0.4602)

    # Below the cap nothing changes, which is the normal case.
    cheap = VariableRates(current=0.12, ceiling_single=0.4984)
    assert energy_eur_per_kwh(
        cheap, when, None, meter="mono", region="wallonia"
    ) == pytest.approx(0.12)
    # And a card with no ceiling prices exactly as it always did.
    plain = VariableRates(current=0.60)
    assert energy_eur_per_kwh(
        plain, when, None, meter="mono", region="wallonia"
    ) == pytest.approx(0.60)


def test_variable_cohort_carries_a_formula_per_meter() -> None:
    """Mega prints one indexation formula per meter in the same sentence, and
    the bands differ by a fifth: mono "Epex x 1,1095 + 3,6", peak "x 1,3275",
    off-peak "x 0,94". Only the mono one was parsed, so a signing cohort on a
    bi-hourly meter was re-priced onto it for every hour of the month, which
    over-charges its peak hours and under-charges its off-peak ones."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import (
        MeterType,
        energy_eur_per_kwh,
    )

    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    # Parsed on the card's TVAC basis, so each factor carries the 1,06.
    assert energy.formula_factor == pytest.approx(1.1095 * 1.06)
    assert energy.formula_factor_peak == pytest.approx(1.3275 * 1.06)
    assert energy.formula_factor_offpeak == pytest.approx(0.94 * 1.06)

    leg = _cohort_energy_from_archived(snap)
    assert leg is not None
    base = energy.formula_base
    assert base is not None
    spot = 0.10

    def rate(hour: int, meter: MeterType) -> float:
        when = datetime(2026, 3, 5, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        return energy_eur_per_kwh(leg, when, spot, meter=meter, region="wallonia")

    # A mono meter keeps the mono formula whatever the hour.
    assert rate(20, "mono") == pytest.approx(rate(3, "mono"))
    # A bi-hourly one takes its band's own: dearer at peak, cheaper off-peak.
    assert rate(20, "bi") > rate(20, "mono")
    assert rate(3, "bi") < rate(3, "mono")
    assert rate(20, "bi") == pytest.approx(1.3275 * 1.06 * spot + base)
    assert rate(3, "bi") == pytest.approx(0.94 * 1.06 * spot + base)


def test_a_cap_cohort_keeps_its_ceiling() -> None:
    """Mega Cap's contractual ceiling is cohort-scoped: "Le plafond et la
    formule tarifaire sont garantis pour une duree de 1 an a compter du debut
    de la fourniture", "valables pour tout contrat signe en 08/2026".

    Re-pricing a Cap cohort converts VariableRates to SpotMonthlyRates, and
    that kind had no ceiling columns, so the cap was dropped outright - the
    half of the contract that protects the user. It binds today rather than
    hypothetically: the early-2026 cards cap at 16,23 to 16,65 c/kWh mono and
    the index is already above them.
    """
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import energy_eur_per_kwh
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
        VariableRates,
    )

    snap = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    # Give the card a tight cap, as the Jan-Mar Cap cards carry.
    capped = replace(snap, energy=replace(energy, ceiling_single=0.1665))
    leg = _cohort_energy_from_archived(capped)
    assert isinstance(leg, SpotMonthlyRates)
    assert leg.ceiling_single == pytest.approx(0.1665)

    when = datetime(2026, 4, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    # An index high enough that the formula clears the cap.
    rate = energy_eur_per_kwh(leg, when, 0.15, meter="mono", region="wallonia")
    assert rate == pytest.approx(0.1665)
    # And below it the formula still governs.
    low = energy_eur_per_kwh(leg, when, 0.05, meter="mono", region="wallonia")
    assert low < 0.1665


def test_mega_reprices_its_variable_and_impact_cards_on_the_delivery_month() -> None:
    """Mega's cards print a formula AND the rates it settled a NAMED month at.

    "les derniers prix constates et utilises pour le calcul de votre facture de
    regularisation pour le mois de <MONTH>" -- and the month named is the one
    before the card's own: the April card settles March, the May card April.
    Billing that figure bills last month's index, which is the same lag the
    Cociter and Engie cards carry and are re-priced for. The coefficients were
    parsed as the prerequisite for this and the flag was never turned on, so
    _cohort_energy_from_archived answered None and nothing re-priced.

    Pinned by inverting the card's own printed rates: one card prints one
    month's index, so the re-priced leg evaluated at that index has to give
    the rates back.
    """
    from homeassistant.util import dt as dt_util

    from custom_components.be_electricity_prices.cohort_legs import (
        _cohort_energy_from_archived,
    )
    from custom_components.be_electricity_prices.pricing import (
        dso_impact_band,
        energy_eur_per_kwh,
    )
    from custom_components.be_electricity_prices.providers._rates import (
        SpotMonthlyRates,
    )
    from tests import make_snapshot

    variable = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    ).energy
    assert isinstance(variable, VariableRates)
    assert variable.month_indexed is True
    assert variable.formula_factor is not None and variable.formula_base is not None
    index = (variable.current - variable.formula_base) / variable.formula_factor
    leg = _cohort_energy_from_archived(
        make_snapshot(energy=variable, supplier="mega", contract="mega_smart_flex")
    )
    assert isinstance(leg, SpotMonthlyRates)
    when = datetime(2026, 4, 15, 12, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    assert energy_eur_per_kwh(leg, when, index, meter="mono", region="wallonia") == (
        pytest.approx(variable.current)
    )

    impact = parse_snapshot(
        "mega_offpeak_impact_var", fixture_text("mega_offpeak_impact_w.pdf"), "wallonia"
    ).energy
    assert isinstance(impact, ImpactRates)
    assert impact.month_indexed is True
    assert impact.pic_factor is not None and impact.pic_base is not None
    band_index = (impact.pic - impact.pic_base) / impact.pic_factor
    imp_leg = _cohort_energy_from_archived(
        make_snapshot(
            energy=impact, supplier="mega", contract="mega_offpeak_impact_var"
        )
    )
    assert isinstance(imp_leg, SpotMonthlyRates)
    # Each CWaPE band prices off its OWN pair, so check all three: a partial
    # set would silently fall back to the PIC formula for the others.
    for hour, printed in ((19, impact.pic), (9, impact.medium), (3, impact.eco)):
        moment = datetime(2026, 5, 12, hour, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        assert dso_impact_band(moment) in ("pic", "medium", "eco")
        got = energy_eur_per_kwh(
            imp_leg,
            moment,
            band_index,
            meter="mono",
            region="wallonia",
            dso_tariff_mode="impact",
        )
        # Mega rounds each band separately, so the card's own figure can sit
        # one unit in the last decimal off its formula.
        assert got == pytest.approx(printed, abs=1e-4)

    # A FIXED card locks its rate and prints no such sentence, so nothing on
    # it is re-priced.
    fixed = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    ).energy
    assert not getattr(fixed, "month_indexed", False)


def test_every_mega_formula_card_can_collect_a_key() -> None:
    """The registry flag and the parser must agree, or the re-price is
    unreachable: with month_indexed_energy False no flow step ever offers the
    ENTSO-E key, no mean is available, and every path keeps the printed
    figure."""
    for contract in EXTRACTORS["mega"].contracts:
        expected = contract.kind in ("variable", "tou_impact")
        assert contract.month_indexed_energy is expected, contract.id


def test_the_ristourne_is_read_in_all_three_phrasings() -> None:
    """Mega grants a first-year ristourne and states it three ways.

    It is a reduction on the ENERGY PRICE plus a flat cut off the standing
    charge, capped, and granted only "apres douze mois ininterrompus", so it
    is an anniversary credit rather than a daily accrual. None of it was read,
    and the compare page ranked Mega against Frank and EnergyVision as though
    nobody was ever granted one: about 215 EUR on a 3500 kWh Cosy Fixed entry
    paying by direct debit.
    """
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        extract_ristourne,
    )

    # A: a total with the split spelled out beside it.
    a = extract_ristourne(
        "vous beneficiez d'une ristourne (*) composee d'une reduction de 4.929 "
        "c€/kWh (TVA de 6% incluse) sur le prix de l'energie de Online Flex, "
        "pour votre premiere annee de consommation nette d'electricite et "
        "d'une reduction de 42.4 € (TVA de 6% incluse) sur la redevance fixe "
        "de Online Flex (soit une reduction de base de 37.1€ + 5.3€ "
        "supplementaires en cas de paiement par domiciliation bancaire). "
        "Le montant total de la ristourne est plafonne a 848 € (TVA de 6% incluse)."
    )
    assert a["welcome_credit_eur_per_kwh"] == pytest.approx(0.04929)
    assert a["welcome_credit_eur"] == pytest.approx(37.1)
    assert a["welcome_credit_direct_debit_eur"] == pytest.approx(5.3)
    assert a["welcome_credit_cap_eur"] == pytest.approx(848.0)
    # The card agrees with itself: base plus supplement is the printed total.
    base, supplement = a["welcome_credit_eur"], a["welcome_credit_direct_debit_eur"]
    assert base is not None and supplement is not None
    assert base + supplement == pytest.approx(42.4)

    # B: no parenthetical, so the printed figure IS the base. Reading only
    # the split dropped 159 EUR of Cosy Flex's credit.
    b = extract_ristourne(
        "vous beneficiez d'une ristourne (*) composee d'une reduction de 10.388 "
        "c€/kWh (TVA de 6% incluse) sur le prix de l'energie de Cosy Flex, pour "
        "votre premiere annee de consommation nette d'electricite et d'une "
        "reduction de 159 € (TVA de 6% incluse) sur la redevance fixe de Cosy "
        "Flex comme mentionne sur la carte tarifaire. Le montant total de la "
        "ristourne est plafonne a 848 € (TVA de 6% incluse)."
    )
    assert b["welcome_credit_eur_per_kwh"] == pytest.approx(0.10388)
    assert b["welcome_credit_eur"] == pytest.approx(159.0)
    assert b["welcome_credit_direct_debit_eur"] is None

    # C: flat only, comma decimals, and the card states no ceiling.
    c = extract_ristourne(
        "vous beneficiez d'une ristourne (*) de 63,6 € (TVAC) pour votre "
        "premiere annee de souscription a ce produit (soit une reduction de "
        "base de 58,3 € + 5,3 € supplementaires en cas de paiement par "
        "domiciliation bancaire)."
    )
    assert c["welcome_credit_eur"] == pytest.approx(58.3)
    assert c["welcome_credit_direct_debit_eur"] == pytest.approx(5.3)
    assert c["welcome_credit_eur_per_kwh"] is None
    assert c["welcome_credit_cap_eur"] is None

    # A card granting none says so rather than inventing a zero credit.
    none = extract_ristourne("no ristourne on this card")
    assert none["welcome_credit_eur"] is None
    assert none["welcome_credit_eur_per_kwh"] is None


def test_a_ristourne_conditional_on_direct_debit_is_granted_to_nobody_else() -> None:
    """Four cards hang the WHOLE ristourne on the direct debit, not a share.

    "Si vous souscrivez a un nouveau contrat Smart Fixed ET OPTEZ POUR LA
    DOMICILIATION, vous beneficiez d'une ristourne composee de ..." states no
    reduced alternative, so a household paying another way gets none of it.
    The parser read the euros and nothing read the condition, so the whole
    credit was granted to every entry: 428,77 EUR on this card at 3500 kWh,
    and 522,58 on the September Cosy Flex.

    Shape D only. A card printing the supplement is offering the rest a
    SMALLER credit, which the supplement already expresses, and zeroing that
    one would take away a reduction the card grants in writing. Smart Flex is
    that card, from the same family and the same month.
    """
    conditional = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )
    assert conditional.welcome_credit_requires_direct_debit
    assert conditional.welcome_credit_direct_debit_eur is None

    supplemented = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
    )
    assert not supplemented.welcome_credit_requires_direct_debit
    assert supplemented.welcome_credit_direct_debit_eur == pytest.approx(42.4)

    def credited(snapshot: SupplierSnapshot, *, direct_debit: bool) -> float:
        resolved = resolve_direct_debit(snapshot, direct_debit=direct_debit)
        # Answered for this entry either way, so no later reader applies it
        # twice.
        assert not resolved.welcome_credit_requires_direct_debit
        assert resolved.welcome_credit_direct_debit_eur is None
        total = (resolved.welcome_credit_eur or 0.0) + (
            resolved.welcome_credit_eur_per_kwh or 0.0
        ) * 3500.0
        cap = resolved.welcome_credit_cap_eur
        return min(total, cap) if cap is not None else total

    # 143,10 + 0,08162 x 3500, under the 848 ceiling, or nothing at all.
    assert credited(conditional, direct_debit=True) == pytest.approx(428.77)
    assert credited(conditional, direct_debit=False) == pytest.approx(0.0)
    assert (
        resolve_direct_debit(conditional, direct_debit=False).welcome_credit_cap_eur
        is None
    )

    # The supplement card keeps its base: the difference is the supplement,
    # not the offer.
    assert credited(supplemented, direct_debit=True) - credited(
        supplemented, direct_debit=False
    ) == pytest.approx(42.4)
    assert credited(supplemented, direct_debit=False) > 0.0


def test_a_conditional_ristourne_is_read_on_the_cards_that_misspell_it() -> None:
    """ "Si vous soucrivez a un nouveau contrat Cosy Flex et optez pour la
    domiciliation": six months of cards were read as granting it to everyone,
    so a contract of May 2025 paid by transfer was credited 359,34 EUR at
    3500 kWh on its anniversary in 2026."""
    card = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2025-05.pdf"), "flanders"
    )
    assert card.welcome_credit_requires_direct_debit
    other = resolve_direct_debit(card, direct_debit=False)
    assert other.welcome_credit_eur is None
    assert other.welcome_credit_eur_per_kwh is None
    paying = resolve_direct_debit(card, direct_debit=True)
    assert paying.welcome_credit_eur == pytest.approx(121.9)


@pytest.mark.parametrize(
    ("contract", "fixture", "region", "base", "supplement"),
    [
        (
            "mega_smart_fixed",
            "mega_smart_fixed_v_2024-06.pypdf72.txt",
            "flanders",
            106.0,
            10.6,
        ),
        (
            "mega_pro_smart_flex",
            "archive_text_mega_pro_smart_flex_w_2025-01.txt",
            "wallonia",
            30.0,
            10.0,
        ),
    ],
)
def test_the_supplement_worded_as_an_increase_is_read(
    contract: str, fixture: str, region: str, base: float, supplement: float
) -> None:
    """ "Si vos paiements sont effectues par domiciliation bancaire, la
    ristourne sur la redevance fixe sera majoree de 10,6 euros", on every card
    of April 2024 to May 2025 that does not hang the whole ristourne on it."""
    text = (FIXTURES / fixture).read_text(encoding="utf-8")
    card = parse_snapshot(contract, text, region)
    assert card.welcome_credit_eur == pytest.approx(base)
    assert card.welcome_credit_direct_debit_eur == pytest.approx(supplement)
    assert not card.welcome_credit_requires_direct_debit


def test_a_flat_half_for_direct_debit_alone_leaves_the_rest_to_everyone() -> None:
    """ "une reduction de 0,3 c EUR/kWh ... et, si vous optez pour la
    domiciliation, d'une reduction de 40 EUR": pro Cosy Fixed's cards of
    October 2025 to January 2026 print no split, and the 40 EUR were credited
    to every household."""
    text = (FIXTURES / "archive_text_mega_pro_cosy_fixed_w_2025-12.txt").read_text(
        encoding="utf-8"
    )
    card = parse_snapshot("mega_pro_cosy_fixed", text, "wallonia")
    assert not card.welcome_credit_requires_direct_debit
    other = resolve_direct_debit(card, direct_debit=False)
    paying = resolve_direct_debit(card, direct_debit=True)
    assert other.welcome_credit_eur == 0.0
    assert paying.welcome_credit_eur == pytest.approx(40.0)
    for answered in (other, paying):
        assert answered.welcome_credit_eur_per_kwh == pytest.approx(0.003)
        assert answered.welcome_credit_cap_eur == pytest.approx(800.0)


def test_the_ceiling_of_the_first_smart_flex_cards_is_read() -> None:
    """ "Le montant total de la ristourne de bienvenue est plafonne a 371 EUR",
    as the December 2023 and January 2024 cards word it: without the ceiling
    a contract on January's drawing 12.000 kWh was credited 452,62 EUR."""
    card = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_b_2024-01.pdf"), "brussels"
    )
    assert card.welcome_credit_eur == pytest.approx(58.3)
    assert card.welcome_credit_eur_per_kwh == pytest.approx(0.03286)
    assert card.welcome_credit_cap_eur == pytest.approx(371.0)


def test_a_conditional_offer_clears_every_shape_of_the_credit() -> None:
    """The clear listed three amounts and left the share and the volume behind,
    so a card both direct-debit-conditional and percentage-stated would credit
    a household its own terms grant nothing.

    No card is both shapes today. The same gap existed for the per-kWh leg
    until a card turned up that was, which is the reason to close it on the
    shape rather than on the card.
    """
    from dataclasses import replace

    card = replace(
        parse_snapshot(
            "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
        ),
        welcome_credit_pct_of_energy=0.33,
        welcome_credit_kwh=750.0,
    )
    assert card.welcome_credit_requires_direct_debit

    withheld = resolve_direct_debit(card, direct_debit=False)
    assert withheld.welcome_credit_eur is None
    assert withheld.welcome_credit_eur_per_kwh is None
    assert withheld.welcome_credit_cap_eur is None
    assert withheld.welcome_credit_pct_of_energy is None
    assert withheld.welcome_credit_kwh is None

    # And a payer keeps every one of them.
    granted = resolve_direct_debit(card, direct_debit=True)
    assert granted.welcome_credit_pct_of_energy == pytest.approx(0.33)
    assert granted.welcome_credit_kwh == pytest.approx(750.0)


def test_residential_excise_is_read_as_the_schedule_the_card_prints() -> None:
    """Mega's residential cards print the same four tranches Engie's do.

    Only the 0-3.000 row was read, so every kWh was billed at that rate. The
    first two tranches carry the same figure, so a household under 20.000 kWh
    is unaffected; above it the card says 4,81876 and then 4,74668, which is
    about 11 EUR a year at 25.000 kWh and 64 at 50.000.

    Engie's half of this was fixed on the stated ground that Mega's card
    prints the first row by itself. It does not, on 151 archived residential
    cards: that claim came from a check whose pattern could not match a bound
    with a thousands dot, so it only ever saw the first row. The label here
    wraps mid-row exactly as the cards print it.
    """
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        _extract_federal_excise,
    )

    card = (
        "Accise spéciale\nCotisation sur\nl'énergie\n(c€/kWh)\n(c€/kWh)\n"
        "Consommation entre 0 et 3000 kWh\n5.03288\n0.20417\n"
        "Consommation entre 3000 et\n20.000 kWh\n5.03288\n0.20417\n"
        "Consommation entre 20.000 et\n50.000 kWh\n4.81876\n0.20417\n"
        "Consommation entre 50.000 et\n1.000.000 kWh\n4.74668\n0.20417\n"
    )
    rate, bands = _extract_federal_excise(card)
    assert rate == pytest.approx(0.0503288)
    assert bands == (
        (3000.0, pytest.approx(0.0503288)),
        (20000.0, pytest.approx(0.0503288)),
        (50000.0, pytest.approx(0.0481876)),
        (1000000.0, pytest.approx(0.0474668)),
    )

    # The August flattening keeps its single rate and no schedule.
    flat = "Accise spéciale\n(c€/kWh)\n4.876\n"
    assert _extract_federal_excise(flat) == (pytest.approx(0.04876), None)


def test_the_first_year_injection_bonus_is_read() -> None:
    """Since March 2025 every Mega card but Dynamic's prints a first-year bonus
    on the export beside its ristourne: "Si vous injectez de l'energie, en regime de
    commercialisation contrainte, vous pouvez egalement beneficier d'un bonus
    (**) de 1,06 c EUR/kWh (TVA de 6% incluse) ... pour votre injection".
    TVAC on a residential card, HTVA on a professional one, "(*)" on the
    Off-peak cards, and Smart Fixed's of July 2026 word it "visant votre
    injection"."""
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        extract_injection_bonus,
    )

    residential = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )
    assert residential.welcome_credit_injection_eur_per_kwh == pytest.approx(0.0106)
    pro = parse_snapshot(
        "mega_pro_smart_fixed", fixture_text("mega_pro_smart_fixed_v.pdf"), "flanders"
    )
    assert pro.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)
    assert extract_injection_bonus(
        fixture_text("mega_offpeak_fixed_w.pdf")
    ) == pytest.approx(0.0106)
    # The July 2026 pro Smart Fixed wording.
    assert extract_injection_bonus(
        "Si vous injectez de l'energie, en regime de commercialisation "
        "contrainte, et disposez d'une puissance de raccordement inferieure ou "
        "egale a 10 kVa, vous pouvez egalement beneficier d'un bonus (**) de "
        "3,52 c€/kWh (HTVA) sur le prix de l'energie de Smart Fixed pendant 12 "
        "mois a compter du debut de fourniture, tel que mentionne sur la carte "
        "tarifaire, visant votre injection sur le reseau de distribution."
    ) == pytest.approx(0.0352)
    # Dynamic's prints none.
    assert extract_injection_bonus(fixture_text("mega_dynamic_w.pdf")) is None


def test_zen_fixed_credits_its_feed_in_bonus_for_the_whole_contract() -> None:
    """From November 2026 the residential Zen Fixed card says "(**) Le bonus
    est accorde, pendant toute la duree contractuelle, des la premiere facture
    d'acompte" on a contract "a duree determinee de 3 ans", where October's
    said "durant la premiere annee du contrat". The bonus stopped with the
    first year, 15,90 EUR a year short in years two and three at 3000 kWh
    exported."""
    from datetime import timedelta

    from custom_components.be_electricity_prices.month_credit import (
        credit_accrued_before,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _welcome_credit_eur,
        last_credited_day,
    )

    text = (FIXTURES / "mega_zen_fixed_v_2026-12.pypdf72.txt").read_text(
        encoding="utf-8"
    )
    snap = parse_snapshot("mega_zen_fixed", text, "flanders")
    assert snap.welcome_credit_eur == pytest.approx(144.0)
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.0053)
    start = date(2026, 12, 1)

    def year(card: SupplierSnapshot, n: int) -> float:
        first = start + timedelta(days=365 * n)
        return _welcome_credit_eur(
            card,
            start,
            first,
            first + timedelta(days=364),
            10_000.0,
            first_year_injection_kwh=3000.0,
        )

    assert year(snap, 0) == pytest.approx(144.0 + 15.9)
    assert year(snap, 1) == pytest.approx(15.9)
    assert year(snap, 2) == pytest.approx(15.9)
    assert year(snap, 3) == 0.0
    # A calendar year straddling the second and third contract years.
    assert _welcome_credit_eur(
        snap,
        start,
        date(2028, 1, 1),
        date(2028, 12, 31),
        10_000.0,
        first_year_injection_kwh=3000.0,
    ) == pytest.approx(15.9 * 366 / 365)
    # Every gate reaches the term's end, but the direct-debit question, which
    # the bonus does not depend on.
    assert last_credited_day(snap, start) == date(2029, 11, 29)
    assert last_credited_day(snap, start, bonus=False) == date(2027, 11, 30)
    assert credit_accrued_before(snap, start, date(2028, 1, 1), date(2028, 3, 1))
    # The Walloon card's contract has no end, nor has the bonus.
    endless = replace(snap, welcome_credit_injection_years=None)
    assert last_credited_day(endless, start) == date.max
    assert year(endless, 5) == pytest.approx(15.9)
    # Without a bonus the term reaches nothing past the first year.
    plain = replace(snap, welcome_credit_injection_eur_per_kwh=None)
    assert last_credited_day(plain, start) == date(2027, 11, 30)
    assert year(plain, 1) == 0.0


@pytest.mark.parametrize(
    ("opening", "footnote", "years"),
    [
        # Zen Fixed, Flanders and Brussels, from November 2026.
        (
            "Votre contrat de fourniture d'électricité 100% verte à durée "
            "déterminée de 3 ans comprend les présentes conditions tarifaires",
            "(**) Le bonus est accordé, pendant toute la durée contractuelle, "
            "dès la première facture d'acompte, à tout client qui choisit le "
            "produit Zen Fixed.",
            3,
        ),
        # Zen Fixed, Wallonia: a contract with no end.
        (
            "Votre contrat de fourniture d’électricité 100% verte à durée "
            "indéterminée comprend les présentes conditions tarifaires",
            "(**) Le bonus est accordé, pendant toute la durée contractuelle, "
            "dès la première facture d'acompte, à tout client qui choisit le "
            "produit Zen Fixed.",
            None,
        ),
        # Online Fixed: the whole contract is a year.
        (
            "Votre contrat de fourniture d'électricité 100% verte à durée "
            "déterminée de 1 an comprend les présentes conditions tarifaires",
            "(**) Le bonus est accordé, pendant toute la durée contractuelle, "
            "dès la première facture d'acompte, à tout client qui choisit le "
            "produit Online Fixed.",
            1,
        ),
        # Zen Fixed, October 2026.
        (
            "Votre contrat de fourniture d'électricité 100% verte à durée "
            "déterminée de 3 ans comprend les présentes conditions tarifaires",
            "(**) Le bonus est accordé, durant la première année du contrat, "
            "dès la première facture d'acompte, à tout client qui choisit le "
            "produit Zen Fixed.",
            1,
        ),
        # The professional Zen Fixed card.
        (
            "Votre contrat de fourniture d'électricité 100% verte à durée "
            "déterminée de 3 ans comprend les présentes conditions tarifaires",
            "(**) Le bonus vous est uniquement accordé après douze mois "
            "ininterrompus d'injection au tarif Zen Fixed de Mega et est "
            "octroyé sur la première facture de régularisation après cette "
            "période.",
            1,
        ),
        # The whole contract, on a card stating no term.
        (
            "",
            "(**) Le bonus est accordé, pendant toute la durée contractuelle, "
            "dès la première facture d'acompte.",
            1,
        ),
    ],
    ids=["zen", "zen wallonia", "online", "october", "pro", "no term"],
)
def test_the_feed_in_bonus_term_is_read_off_the_card(
    opening: str, footnote: str, years: int | None
) -> None:
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        injection_bonus_years,
    )

    text = f"{opening}\nle formulaire\n{footnote}"
    assert injection_bonus_years(text) == years
    # A line break anywhere in either sentence reads the same.
    assert injection_bonus_years(text.replace(" ", "\n")) == years


def test_the_ristourne_wait_is_read_off_the_card() -> None:
    """ "apres QUATORZE mois ininterrompus" on four of the cards.

    Zen Fixed and pro Zen Fixed said it up to September 2026, Smart Flex and
    pro Smart Flex from May 2025 to June 2026. Paid at a flat 365 days
    regardless, a December signing on Zen Fixed had its 320,65 EUR credited
    to the wrong calendar year.

    Read off the card rather than listed, for the reason the direct-debit
    condition beside it is: the same product has printed each figure in
    different months.
    """
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        ristourne_wait_months,
    )

    assert (
        parse_snapshot(
            "mega_smart_flex", fixture_text("mega_smart_flex_w.pdf"), "wallonia"
        ).welcome_credit_after_months
        == 14
    )
    assert (
        parse_snapshot(
            "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
        ).welcome_credit_after_months
        == 12
    )

    assert (
        ristourne_wait_months(
            "(*) La ristourne vous est uniquement accordee apres quatorze mois "
            "ininterrompus de consommation au tarif Zen Fixed de Mega."
        )
        == 14
    )
    # Cosy Flex and Smart Fixed, March to May 2025, and Smart Flex, Online Flex
    # and Online Fixed in March.
    assert (
        ristourne_wait_months(
            "(*) La ristourne vous est uniquement accordée après treize mois "
            "ininterrompu de consommation au tarif Cosy Flex de Mega"
        )
        == 13
    )
    # A card that says nothing about a wait grants at the year, which is what
    # every card said before these.
    assert ristourne_wait_months("no ristourne footnote here") == 12
    # A word nothing maps to reads the year rather than failing the fetch:
    # the credit is one invoice line and the rest of the card is a year's
    # pricing.
    assert ristourne_wait_months("La ristourne est accordee apres trente mois") == 12


def test_october_2026_ristourne_is_read_and_paid_from_the_first_invoice() -> None:
    """Mega reworded every residential ristourne for October 2026: "ristourne
    (*) comprenant un avantage de 4.77 (TVA de 6 % incluse) sur le prix
    unitaire de l'energie consommee ... et d'une reduction (*) de 20 EUR",
    the bonus "sur le prix unitaire de l'energie injectee", and the payout
    "des la premiere facture d'acompte durant la premiere annee du contrat
    ... au prorata des jours de fourniture". None of the patterns matched, so
    all 30 residential October rows lost the whole credit, and the payout was
    still placed at the anniversary.
    """
    from datetime import date

    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_PRO_RATA,
    )
    from custom_components.be_electricity_prices.welcome_credit import (
        _year_ahead_welcome_credit,
    )

    snap = parse_snapshot(
        "mega_cosy_flex",
        fixture_text("mega_cosy_flex_v_2026-10.pdf"),
        "flanders",
    )
    assert snap.welcome_credit_eur == pytest.approx(20.0)
    # Printed with no unit on this card; the clause after it says per kWh.
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.0477)
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.0053)
    assert snap.welcome_credit_cap_eur is None
    assert snap.welcome_credit_direct_debit_eur is None
    assert snap.welcome_credit_requires_direct_debit is False
    assert snap.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA
    # A fresh signing at 3500 kWh is credited the card's whole first year.
    today = date(2026, 10, 1)
    assert _year_ahead_welcome_credit(
        snap, today, today, 10_000.0, first_year_kwh=3500.0
    ) == pytest.approx(20.0 + 0.0477 * 3500.0)


@pytest.mark.parametrize(
    ("sentence", "per_kwh", "flat"),
    [
        (
            "vous beneficiez d'une ristourne (*) comprenant un avantage de "
            "1.484 c\u20ac/kWh (TVA de 6 % incluse) sur le prix unitaire de "
            "l'energie consommee mentionne sur cette carte tarifaire et d'une "
            "reduction (*) de 145 \u20ac (TVA de 6 % incluse) sur la redevance "
            "fixe mentionnee sur cette carte tarifaire.",
            0.01484,
            145.0,
        ),
        (
            "vous beneficiez d'une ristourne (*) de 5.3 c\u20ac/kWh (TVA de 6 % "
            "incluse) sur le prix unitaire de l'energie consommee.",
            0.053,
            None,
        ),
        (
            "vous beneficiez d'une ristourne (*) de 4.982 (TVA de 6 % incluse) "
            "sur le prix unitaire de l'\u00e9nergie consomm\u00e9e.",
            0.04982,
            None,
        ),
        (
            "vous beneficiez d'une reduction (*) de 32 \u20ac (TVA de 6 % "
            "incluse) sur la redevance fixe mentionnee sur cette carte.",
            None,
            32.0,
        ),
    ],
)
def test_october_2026_ristourne_wordings(
    sentence: str, per_kwh: float | None, flat: float | None
) -> None:
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        extract_ristourne,
    )

    got = extract_ristourne(sentence)
    if per_kwh is None:
        assert got["welcome_credit_eur_per_kwh"] is None
    else:
        assert got["welcome_credit_eur_per_kwh"] == pytest.approx(per_kwh)
    if flat is None:
        assert got["welcome_credit_eur"] is None
    else:
        assert got["welcome_credit_eur"] == pytest.approx(flat)


def test_a_flat_ristourne_in_euros_is_not_read_per_kwh() -> None:
    """The unit may go missing on the October cards, so a bare figure is read
    per kWh only when "sur le prix unitaire de l'energie consommee" follows
    it, never off a figure in euros."""
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        extract_injection_bonus,
        extract_ristourne,
    )

    got = extract_ristourne(
        "vous beneficiez d'une ristourne de 100,7 \u20ac (TVA de 6% incluse) "
        "pour votre premiere annee de souscription a ce produit."
    )
    assert got["welcome_credit_eur_per_kwh"] is None
    assert extract_injection_bonus(
        "un bonus (**) de 0.53 (TVA de 6 % incluse) sur le prix unitaire de "
        "l'\u00e9nergie inject\u00e9e mentionn\u00e9 sur cette carte tarifaire."
    ) == pytest.approx(0.0053)


def test_ristourne_kind_follows_the_card() -> None:
    """Both payouts sit in the archive for the same product, so the kind is
    read per card: the anniversary until September 2026, pro rata from the
    first advance invoice on the October residential cards."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
        WELCOME_CREDIT_PRO_RATA,
    )
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        ristourne_kind,
    )

    assert (
        ristourne_kind(fixture_text("mega_smart_flex_w.pdf"))
        == WELCOME_CREDIT_ANNIVERSARY
    )
    assert (
        ristourne_kind(
            "(*) Cette ristourne est accord\u00e9e durant la premi\u00e8re "
            "ann\u00e9e du contrat a tout client qui choisit le produit "
            "Off-peak.La ristourne est octroy\u00e9e, d\u00e8s la premi\u00e8re "
            "facture d'acompte, au prorata des jours de fourniture d'\u00e9nergie."
        )
        == WELCOME_CREDIT_PRO_RATA
    )


def test_november_2026_flat_ristourne_is_read_and_paid_pro_rata() -> None:
    """The November 2026 residential cards print the flat half as "ristourne
    fixe (*) de 175 EUR" with no "sur la redevance fixe" after it, and Cosy
    Fixed pays it from "la premiere facture d'acompte" in a footnote of its
    own. Neither was read: the credit came out as none, paid at the
    anniversary."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_PRO_RATA,
    )

    text = (FIXTURES / "mega_cosy_fixed_w_2026-12.pypdf72.txt").read_text(
        encoding="utf-8"
    )
    snap = parse_snapshot("mega_cosy_fixed", text, "wallonia")
    assert snap.welcome_credit_eur == pytest.approx(175.0)
    assert snap.welcome_credit_eur_per_kwh is None
    assert snap.welcome_credit_direct_debit_eur is None
    assert snap.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA
    # "le solde eventuel etant accorde lors de la premiere facture de
    # regularisation periodique ou, si celle-ci intervient plus tot, lors de la
    # facture de cloture".
    assert snap.welcome_credit_rest_on_leaving


@pytest.mark.parametrize(
    ("contract", "fixture", "region"),
    [
        # "La ristourne est octroyee au pro rata a partir du premier acompte.
        # Le montant restant vous est accorde au moment de votre premiere
        # facture de regularisation": no word of a contract closed before it.
        ("mega_zen_fixed", "mega_zen_fixed_v_2026-12.pypdf72.txt", "flanders"),
        # "au prorata des jours de fourniture d'energie".
        ("mega_cosy_flex", "mega_cosy_flex_v_2026-10.pypdf72.txt", "flanders"),
    ],
)
def test_a_card_silent_on_the_closing_bill_promises_no_rest(
    contract: str, fixture: str, region: str
) -> None:
    text = (FIXTURES / fixture).read_text(encoding="utf-8")
    snap = parse_snapshot(contract, text, region)
    assert snap.welcome_credit_eur
    assert not snap.welcome_credit_rest_on_leaving


# Each as printed on the October to December 2026 residential cards.
@pytest.mark.parametrize(
    ("sentence", "flat"),
    [
        (
            "vous bénéficiez d'une ristourne (*) de 275 € (TVA "
            "de 6 % incluse) sur la redevance fixe mentionnée sur cette "
            "carte tarifaire.",
            275.0,
        ),
        (
            "vous bénéficiez d'une ristourne fixe (*) de 144 € (TVA de 6 % incluse).",
            144.0,
        ),
        (
            "et d'une réduction fixe (*) de 21,2 € (TVA de 6 % incluse).",
            21.2,
        ),
        (
            "vous bénéficiez d'une réduction (*) fixe de 40 € (TVA de 6 % incluse).",
            40.0,
        ),
    ],
)
def test_late_2026_flat_ristourne_wordings(sentence: str, flat: float) -> None:
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        extract_ristourne,
    )

    got = extract_ristourne(sentence)
    assert got["welcome_credit_eur"] == pytest.approx(flat)
    assert got["welcome_credit_eur_per_kwh"] is None


@pytest.mark.parametrize(
    "footnote",
    [
        "(*) Cette ristourne est accordée durant la première année "
        "du contrat à tout client qui choisit le produit Cosy Fixed. La "
        "réduction sur la redevance fixe est octroyée dès la "
        "première facture d'acompte au prorata des jours de fourniture "
        "d'énergie.",
        "(*) Cette ristourne est accordée une seule fois par contrat à "
        "tout client qui choisit le produit Zen Fixed. La ristourne est "
        "octroyée au pro rata à partir du premier acompte.",
    ],
)
def test_late_2026_ristourne_footnotes_pay_pro_rata(footnote: str) -> None:
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_PRO_RATA,
    )
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        ristourne_kind,
    )

    assert ristourne_kind(footnote) == WELCOME_CREDIT_PRO_RATA


@pytest.mark.parametrize(
    ("contract", "fixture", "base", "supplement"),
    [
        ("mega_dynamic", "mega_dynamic_w.pdf", 79.5, 21.2),
        ("mega_pro_dynamic", "mega_pro_dynamic_w.pdf", 75.0, 20.0),
    ],
)
def test_dynamic_ristourne_is_its_total_less_what_other_payers_lose(
    contract: str, fixture: str, base: float, supplement: float
) -> None:
    """ "vous beneficiez d'une ristourne de 100,7 EUR (TVA de 6% incluse) pour
    votre premiere annee de souscription ... Si vos paiements ne sont pas
    effectues par domiciliation bancaire, la ristourne sur la redevance fixe
    sera diminuee de 21,2 euros (TVAC)". None of the other wordings, so every
    Dynamic card up to September 2026 and every pro Dynamic card was read as
    granting nothing."""
    from custom_components.be_electricity_prices.const import (
        WELCOME_CREDIT_ANNIVERSARY,
    )

    snap = parse_snapshot(contract, fixture_text(fixture), "wallonia")
    assert snap.welcome_credit_eur == pytest.approx(base)
    assert snap.welcome_credit_direct_debit_eur == pytest.approx(supplement)
    assert snap.welcome_credit_eur_per_kwh is None
    assert snap.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY
    assert snap.welcome_credit_after_months == 12
    paying = resolve_direct_debit(snap, direct_debit=True)
    assert paying.welcome_credit_eur == pytest.approx(base + supplement)
    other = resolve_direct_debit(snap, direct_debit=False)
    assert other.welcome_credit_eur == pytest.approx(base)


def test_the_cards_that_price_a_direct_debit_payer_say_so_in_the_registry() -> None:
    """The dependence is parsed off the card; the flow asks off the registry.

    Nineteen Mega cards make the ristourne depend on how the household
    pays, two ways. Fourteen state "soit une reduction de base de 37.1 EUR +
    5.3 EUR supplementaires en cas de paiement par domiciliation bancaire",
    the two Dynamic cards what a household paying another way loses, and
    four grant the whole thing to a direct-debit payer and nobody else
    (pro Cosy Flex has printed each wording in different months, so it is on
    both counts). The amounts reached the snapshot and a schema bump, but no
    Mega contract carried ``direct_debit_discount``, so the flow never asked
    how the household pays, ``_direct_debit`` was always False and
    ``resolve_direct_debit`` had nothing to apply: 42,40 EUR of a 215,18 EUR
    credit on Cosy Fixed, and every euro of Smart Fixed's.

    The registry half has to agree with the card half, which is what this
    pins: every product whose card states either dependence is flagged, and
    no product without one is.
    """
    from custom_components.be_electricity_prices.providers import (
        EXTRACTORS,
        offers_direct_debit,
    )
    from custom_components.be_electricity_prices.providers.mega import (
        _DIRECT_DEBIT_RISTOURNE,
    )

    flagged = {c.id for c in EXTRACTORS["mega"].contracts if c.direct_debit_discount}
    assert flagged == _DIRECT_DEBIT_RISTOURNE
    assert len(flagged) == 19

    # Every id on the list is a real contract, so a rename cannot leave a
    # product silently unflagged.
    known = {c.id for c in EXTRACTORS["mega"].contracts}
    assert known >= _DIRECT_DEBIT_RISTOURNE

    assert offers_direct_debit("mega", "mega_cosy_fixed") is True
    # The four whose whole ristourne hangs on the answer. Smart Fixed was
    # read as needing no question because it prints no supplement, which is
    # true and is not what its card says: it grants the credit only to a
    # direct-debit payer, so the unasked question was worth all of it.
    for conditional in (
        "mega_cosy_flex",
        "mega_smart_fixed",
        "mega_pro_cosy_flex",
        "mega_pro_smart_fixed",
    ):
        assert offers_direct_debit("mega", conditional) is True
    # Dynamic's card takes 21,2 EUR off its ristourne for any other payer.
    assert offers_direct_debit("mega", "mega_dynamic") is True


_B2C_BASE = "https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-"


def test_off_peak_is_withdrawn() -> None:
    """The listing dropped both residential Off-peak products on 30 October
    2026, in every region. The B2B Off-peak Fixed, built by name, had no
    November card in any region, so it went on 1 November."""
    withdrawn = {
        c.id: c.withdrawn
        for c in EXTRACTORS["mega"].contracts
        if c.withdrawn is not None
    }
    assert withdrawn == {
        "mega_offpeak_fixed": date(2026, 10, 30),
        "mega_offpeak_flex": date(2026, 10, 30),
        "mega_pro_offpeak_fixed": date(2026, 11, 1),
    }


@pytest.mark.parametrize(
    ("contract_id", "expected"),
    [
        (
            "mega_offpeak_fixed",
            ["VL-092026-Offpeak-Bi0109-Fix.pdf", "VL-092026-Offpeak-Bi-Fix.pdf"],
        ),
        ("mega_offpeak_flex", ["VL-092026-Offpeak-Bi-Var.pdf"]),
        # Still sold, but off the listing on 1 November 2026. September had
        # two cards of it, and the listing linked "-Fixed".
        (
            "mega_zen_fixed",
            [
                "VL-092026-Zen0109-Fixed.pdf",
                "VL-092026-Zen0109-Fix.pdf",
                "VL-092026-Zen-Fixed.pdf",
                "VL-092026-Zen-Fix.pdf",
            ],
        ),
    ],
)
async def test_an_unlisted_products_past_month_is_built_off_its_last_card(
    contract_id: str, expected: list[str]
) -> None:
    """The listing no longer links it: the October card's name is moved to
    the month asked for, as the listing's link would have been."""
    contract = mega_mod._CONTRACTS_BY_ID[contract_id]
    with patch.object(mega_mod, "_fetch_listing_html", new=AsyncMock(return_value="")):
        urls = await mega_mod._archive_pdf_urls(
            None,  # type: ignore[arg-type]
            contract,
            "VL",
            date(2026, 9, 1),
        )
    assert urls == [_B2C_BASE + name for name in expected]


async def test_a_withdrawn_products_last_month_settles_on_another_card(
    freezer: Any,
) -> None:
    """Off-peak Flex's October 2026 card is its last, so no November card of
    its own stated October's index and the month stayed on September's, the
    single rate 2 cents and the feed-in 3,3 cents under what Mega billed. Its
    other variable cards state that index, and the last card is asked for its
    own month though it is the only name there is."""
    freezer.move_to("2026-12-22 12:00:00+01:00")
    text = (FIXTURES / "archive_text_mega_offpeak_flex_v_2026-10.txt").read_text(
        encoding="utf-8"
    )
    card = _B2C_BASE + "VL-102026-Offpeak-Bi-Var.pdf"
    printed = parse_snapshot("mega_offpeak_flex", text, "flanders", card)
    assert isinstance(printed.energy, VariableRates)
    assert printed.energy.current == pytest.approx(0.2138)
    assert printed.injection is not None
    stated = replace(
        printed,
        contract="mega_smart_flex",
        energy=replace(printed.energy, index_realised=0.18189),
        injection=replace(printed.injection, index_realised=0.1415),
    )
    asked: list[str] = []
    real = mega_mod.fetch_for_month

    async def fetch_for_month(
        session: Any, contract_id: str, region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(contract_id)
        if contract_id == "mega_smart_flex":
            return answers.pop(0)
        return await real(session, contract_id, region, month)

    answers: list[SupplierSnapshot | None] = [stated, None]
    with (
        _cdn({card.removeprefix(_CDN): text}) as cdn,
        patch.object(mega_mod, "fetch_for_month", new=fetch_for_month),
    ):
        args = (None, "mega_offpeak_flex", "flanders", date(2026, 10, 1))
        settled = await real(*args)  # type: ignore[arg-type]
        waiting = await real(*args)  # type: ignore[arg-type]
    assert cdn.read == [card.removeprefix(_CDN)] * 2
    assert asked == ["mega_smart_flex"] * 2
    assert settled is not None and not settled.provisional
    assert isinstance(settled.energy, VariableRates)
    assert settled.energy.current == pytest.approx(0.2342, abs=5e-5)
    assert settled.injection is not None
    assert settled.injection.current == pytest.approx(0.0932, abs=5e-5)
    assert waiting is not None and waiting.provisional


@pytest.mark.parametrize(
    ("moment", "asked"),
    [
        # Its own month: the last card itself.
        ("2026-10-31 12:00:00+01:00", "WL-102026-Offpeak-Bi-Var.pdf"),
        # The month after: a name the CDN answers with its stub.
        ("2026-11-02 12:00:00+01:00", "WL-112026-Offpeak-Bi-Var.pdf"),
    ],
)
async def test_a_withdrawn_product_is_asked_for_this_month_by_name(
    freezer: Any, moment: str, asked: str
) -> None:
    """Off the listing, the fetch asks for this month's card by name. Past
    its last month the CDN answers with the page it serves for a card it
    never published, which reads as a missing card, so the coordinator keeps
    the last one rather than reporting a broken layout."""
    from custom_components.be_electricity_prices.providers._pdf import (
        is_missing_card_error,
    )

    freezer.move_to(moment)
    with _cdn({}) as cdn, pytest.raises(ExtractorError) as err:
        await mega_fetch(None, "mega_offpeak_flex", "wallonia")  # type: ignore[arg-type]
    assert cdn.asked == cdn.read == [f"B2C-{asked}"]
    assert is_missing_card_error(str(err.value))


@pytest.mark.parametrize(
    ("contract_id", "card"),
    [
        ("mega_zen_fixed", "Zen{}11-Fix"),
        ("mega_dynamic", "Dynamic{}11"),
    ],
)
async def test_a_product_still_sold_off_the_listing_is_asked_for_by_name(
    freezer: Any, contract_id: str, card: str
) -> None:
    """Mega's listing left Zen Fixed and Dynamic out on 1 November 2026 while
    Mega sold both and published their cards: this month's newest is asked
    for under the last listed name, moved a month."""
    freezer.move_to("2026-11-18 12:00:00+01:00")
    cards = {f"B2C-VL-112026-{card.format(day)}.pdf": day for day in ("01", "17")}
    with (
        _cdn(cards) as cdn,
        patch.object(
            mega_mod,
            "parse_snapshot",
            return_value=make_snapshot(
                dsos=dict.fromkeys(
                    FLUVIUS_KEYS, DsoOverlay(distribution_single=0.05, transport=0.0)
                )
            ),
        ) as parsed,
    ):
        await mega_fetch(None, contract_id, "flanders")  # type: ignore[arg-type]
    newest = f"B2C-VL-112026-{card.format('17')}.pdf"
    assert cdn.read == [newest]
    assert parsed.call_args.args[1:] == ("17", "flanders", _CDN + newest, None)


async def test_off_peak_impact_is_asked_for_by_name() -> None:
    """Off the listing since January 2027 while Mega's site sells it: its past
    months had no name to be asked for under."""
    contract = mega_mod._CONTRACTS_BY_ID["mega_offpeak_impact_var"]
    assert contract.withdrawn is None
    with patch.object(mega_mod, "fetch_text", AsyncMock(return_value="<html>")):
        urls = await mega_mod._archive_pdf_urls(
            MagicMock(), contract, "WL", date(2026, 11, 1)
        )
    assert urls == [f"{_CDN}B2C-WL-112026-Offpeak-Impact-Var.pdf"]


def _quietly(read: Callable[[str], object]) -> Callable[[str], None]:
    """``read``, whatever it makes of the text: these cards print nothing."""

    def call(text: str) -> None:
        with contextlib.suppress(ExtractorError):
            read(text)

    return call


_JANUARY_NOTE = (
    "- Le prix unitaire de l'énergie indiqué dans cette carte tarifaire comprend un "
    "coût lié aux obligations de certificats verts de 1,118 c€/kWh HTVA. Ce\n"
    "montant est déjà inclus dans le prix de l'énergie et n'est pas facturé en "
    "supplément.\n"
)


def _note(text: str) -> tuple[float, bool]:
    return green_mod.green_cost(text, "Flandre", professional=False)


_FEE_ROW = "Redevance fixe (€/an)\n42.4\n"
_TIERS = "PIC\n1\nMEDIUM\n1\nECO\n1\n"


# Card text and listings a host could serve instead, about 100,000 characters
# each or more where one piece costs little, on which a pattern was tried
# again from every place it could start or split: the cap's sentence over and
# over with no closing bracket, one long word of "limit", formula sentences with no
# formula after them, blanks in the Impact formula, blank lines under every
# label the rows sit beneath, levy and fee headings over and over, digits
# after the data fee, a listing of one product's mentions with no link and a
# card name of month segments that is not a ".pdf". The PV forfait's row is
# matched over the whole card, so it is held to the same: over and over with no
# figure, and before a run of blank lines.
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    ("read", "crafted"),
    [
        pytest.param(
            cards_mod._energy_price_ceiling,
            "limitée à un plafond de (" * 20_000,
            id="cap brackets",
        ),
        pytest.param(cards_mod._energy_price_ceiling, "limit" * 20_000, id="cap word"),
        pytest.param(
            _quietly(
                lambda text: cards_mod._extract_energy(_FEE_ROW + text, "dynamic")
            ),
            "formule\ntarifaire suivante " * 20_000,
            id="formula sentences",
        ),
        pytest.param(
            lambda text: cards_mod._extract_injection(text, "dynamic"),
            "formule suivante (HTVA) " * 20_000,
            id="feed-in sentences",
        ),
        pytest.param(
            _quietly(
                lambda text: cards_mod._extract_energy(
                    _FEE_ROW + _TIERS + text, "tou_impact"
                )
            ),
            "La formule tarifaire est la suivante" + "\xa0" * 100_000,
            id="impact formula",
        ),
        pytest.param(
            lambda text: cards_mod._extract_meter_value(text, "Compteur mono-horaire"),
            "Compteur mono-horaire" + "\n" * 100_000,
            id="meter",
        ),
        pytest.param(
            lambda text: cards_mod._IMPACT_PAIR_RE.search(text),
            "plages" + "\n" * 100_000,
            id="impact pair",
        ),
        pytest.param(
            lambda text: cards_mod._extract_impact_tier(text, "PIC"),
            "PIC" + "\n" * 100_000,
            id="impact tier",
        ),
        pytest.param(
            _quietly(cards_mod._extract_yearly_fee),
            "Redevance fixe (€/an) " + "\n" * 100_000,
            id="yearly fee",
        ),
        pytest.param(
            lambda text: cards_mod._extract_injection(text, "fixed"),
            "Compteur mono-horaire\n1" + "\n" * 100_000,
            id="feed-in row",
        ),
        pytest.param(
            lambda text: green_mod._green_levy_value(text, "Flandre"),
            "Cotisation Verte(c€/kWh)\n" * 10_000,
            id="levy headings",
        ),
        pytest.param(
            _quietly(_note),
            _JANUARY_NOTE.replace("1,118 c€/kWh HTVA", "") * 1_000,
            id="green cost notes",
        ),
        pytest.param(
            _quietly(_note),
            _JANUARY_NOTE.split("1,118")[0] + "1" * 100_000,
            id="green cost digits",
        ),
        pytest.param(
            _quietly(_note), "Power Online SA " * 6_000, id="green cost page footers"
        ),
        pytest.param(
            overlays_mod.feed_in_apart,
            "applicables à l'injection figurent " * 3_000,
            id="feed-in sentences apart",
        ),
        pytest.param(
            overlays_mod.ristourne_kind,
            "ristourne est calculée sur la base de " * 3_000,
            id="ristourne sentences",
        ),
        pytest.param(
            overlays_mod._extract_flanders_dsos,
            "Tarif de gestion des données(€/an)" * 4_000,
            id="data fee headings",
        ),
        pytest.param(
            overlays_mod._extract_flanders_dsos,
            "Tarif de gestion des données(€/an)" + "0" * 100_000,
            id="data fee digits",
        ),
        pytest.param(
            overlays_mod._extract_flanders_dsos,
            "Fluvius Kempen" + "\n" * 100_000,
            id="flemish row",
        ),
        pytest.param(
            overlays_mod._extract_wallonia_dsos,
            "AIEG" + "\n" * 100_000,
            id="walloon row",
        ),
        pytest.param(
            _quietly(overlays_mod._extract_brussels_dsos),
            "Sibelga" + "\n" * 100_000,
            id="brussels row",
        ),
        pytest.param(
            _quietly(overlays_mod._extract_federal_excise),
            "Accise spéciale(c€/kWh)" + "\n" * 100_000,
            id="excise",
        ),
        pytest.param(
            _quietly(overlays_mod._extract_federal_excise),
            "Consommation entre 1 et " + "\n" * 100_000,
            id="excise tiers",
        ),
        pytest.param(
            _quietly(overlays_mod._extract_connection_fee),
            "Redevance de raccordement" + "\n" * 100_000,
            id="connection fee",
        ),
        pytest.param(
            _quietly(
                lambda text: overlays_mod._extract_supplier_prosumer(
                    text, "wallonia", "fixed"
                )
            ),
            "Forfait panneaux solaires (€/kVA par mois) " * 2_400,
            id="pv forfait rows",
        ),
        pytest.param(
            _quietly(
                lambda text: overlays_mod._extract_supplier_prosumer(
                    text, "wallonia", "fixed"
                )
            ),
            "Forfait panneaux solaires (€/kVA par mois)" + "\n" * 100_000,
            id="pv forfait blanks",
        ),
        pytest.param(
            listed_cards,
            'data-product-element="Dynamic" ' * 8_000,
            id="listing",
        ),
        pytest.param(
            lambda name: days_mod.issued_on(
                "https://my.mega.be/a" + name, date(2026, 5, 1)
            ),
            "-000000" * 40_000,
            id="month segments",
        ),
        pytest.param(
            lambda name: days_mod.issued_on(
                f"https://my.mega.be/a-122026-{name}.pdf", date(2026, 5, 1)
            ),
            "12" * 100_000,
            id="days",
        ),
    ],
)
def test_a_crafted_card_is_read_in_time_linear_in_its_length(
    read: Callable[[str], object], crafted: str
) -> None:
    started = time.perf_counter()
    read(crafted)
    assert time.perf_counter() - started < 2.0


_COSY = "mega_cosy_flex_v_2026-10.pdf"


def _cosy(text: str) -> VariableRates:
    energy = parse_snapshot("mega_cosy_flex", text, "flanders").energy
    assert isinstance(energy, VariableRates)
    return energy


@pytest.mark.parametrize("contract", ["mega_dynamic", "mega_pro_dynamic"])
def test_a_day_ahead_stated_in_another_unit_refuses_the_dynamic_formulas(
    contract: str,
) -> None:
    """Both dynamic factors are taken as printed because the card states the
    Day Ahead they multiply in c€/kWh, "(en c€/kWh): 13,951". On a Day Ahead
    stated in EUR/MWh the factor printed for it would be ten times smaller,
    and read as printed it would bill a tenth of the spot's share of the
    price. The consumption formula then fails the card and the feed-in one is
    read as none, the table's figure standing."""
    name = (
        "mega_dynamic_w.pdf" if contract == "mega_dynamic" else "mega_pro_dynamic_w.pdf"
    )
    text = fixture_text(name)
    snap = parse_snapshot(contract, text, "wallonia")
    assert isinstance(snap.energy, DynamicRates)
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(1.0)
    assert text.count("(en c€/kWh)") == 1
    restated = text.replace("(en c€/kWh)", "(en €/MWh)")
    with pytest.raises(ExtractorError, match="dynamic index in €/MWh, not c€/kWh"):
        parse_snapshot(contract, restated, "wallonia")
    leg = cards_mod._extract_injection(restated, "dynamic")
    assert leg is not None
    assert leg.factor is None
    assert leg.base is None
    assert leg.formula is None
    assert leg.current == pytest.approx(snap.injection.current)
    with pytest.raises(ExtractorError, match="dynamic index in no stated unit"):
        parse_snapshot(contract, text.replace("(en c€/kWh)", "c€/kWh"), "wallonia")


@pytest.mark.parametrize(
    ("stated", "field"),
    [
        ("Epex * 1,113 + 3,35 c€/kWh", "formula_base"),
        ("Epex * 1,2455 + 3,35 c€/kWh", "formula_base_peak"),
        ("0,999 +\n3,35 c€/kWh", "formula_base_exclusive_night"),
    ],
)
def test_a_formula_missing_its_cent_sign_is_read_in_cents(
    stated: str, field: str
) -> None:
    """The Cosy Flex cards in Flanders since July 2026 print their off-peak
    formula "Epex * 0,999 + 3,35 €/kWh" between three in c€/kWh. A base of
    3,35 EUR/kWh is no tariff, and the same slip on any formula of the
    sentence is the same misprint: dropping that formula billed a bi-hourly
    meter on the mono pair, and dropping the mono one the month before's
    printed rate."""
    text = fixture_text(_COSY)
    kept = _cosy(text)
    # The card's own "+ 3,35 €/kWh", read in cents.
    assert kept.formula_base_offpeak == pytest.approx(3.35 * 1.06 / 100)
    assert text.count(stated) == 1
    energy = _cosy(text.replace(stated, stated.replace("c€/kWh", "€/kWh")))
    assert energy == kept
    assert getattr(energy, field) == pytest.approx(3.35 * 1.06 / 100)


@pytest.mark.parametrize(
    ("stated", "field"),
    [
        ("Epex * 1,113 + 3,35 c€/kWh", "formula_factor"),
        ("Epex * 1,2455 + 3,35 c€/kWh", "formula_factor_peak"),
        ("Epex * 0,999 + 3,35 €/kWh", "formula_factor_offpeak"),
        ("0,999 +\n3,35 c€/kWh", "formula_factor_exclusive_night"),
    ],
)
def test_a_formula_really_restated_in_euros_is_not_read(
    stated: str, field: str
) -> None:
    """The same base really restated in EUR/kWh prints "0,0335 €/kWh", which
    read in cents would bill a hundredth of it. Mega's bases run from 0,85 to
    3,6 c€/kWh, so a €/kWh figure under 0,5 is read as a formula the card does
    not print: the mono one leaves the card on its printed rates, a band one
    its meter on the mono pair."""
    text = fixture_text(_COSY)
    kept = _cosy(text)
    assert text.count(stated) == 1
    restated = stated.replace("3,35", "0,0335").replace("c€/kWh", "€/kWh")
    energy = _cosy(text.replace(stated, restated))
    assert getattr(energy, field) is None
    assert energy.month_indexed is (field != "formula_factor")
    assert (energy.current, energy.peak, energy.offpeak, energy.exclusive_night) == (
        kept.current,
        kept.peak,
        kept.offpeak,
        kept.exclusive_night,
    )


def test_the_lowest_base_mega_prints_is_read_without_its_cent_sign() -> None:
    """The Off-peak Flex cards print "Epex * 0,999 + 0,85 c€/kWh", the lowest
    base of any card. Printed with the c dropped it is still above the half a
    euro no EUR/kWh formula reaches, and read in cents."""
    text = fixture_text(_COSY)
    stated = "Epex * 0,999 + 3,35 €/kWh"
    assert text.count(stated) == 1
    energy = _cosy(text.replace(stated, "Epex * 0,999 + 0,85 €/kWh"))
    assert energy.formula_base_offpeak == pytest.approx(0.85 * 1.06 / 100)


def test_the_night_formula_needs_its_unit_past_the_page_footer() -> None:
    """On the Smart Flex cards of Flanders for September 2025 and of Wallonia
    for February to June 2026 the page footer falls between the exclusive
    night formula's base and its "c€/kWh". The pattern made that unit
    optional for the layout, which let a formula restated in EUR/MWh be read
    ten times high. It is required now, past the footer or right after the
    base, and a night formula without it is read as none, its meter on the
    mono pair."""
    text = fixture_text("mega_smart_flex_w.pdf")
    kept = parse_snapshot("mega_smart_flex", text, "wallonia").energy
    assert isinstance(kept, VariableRates)
    assert kept.formula_factor_exclusive_night == pytest.approx(0.94 * 1.06)
    assert kept.formula_base_exclusive_night == pytest.approx(3.6 * 1.06 / 100)
    stated = "www.mega.be\n \nc€/kWh. Cette"
    assert text.count(stated) == 1
    energy = parse_snapshot(
        "mega_smart_flex",
        text.replace(stated, stated.replace("c€/kWh", "€/MWh")),
        "wallonia",
    ).energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed
    assert energy.formula_factor_exclusive_night is None
    assert energy.formula_base_exclusive_night is None
    assert energy.formula_factor == pytest.approx(kept.formula_factor)
    assert energy.exclusive_night == kept.exclusive_night

    # The same on a card printing it right after the base.
    text = fixture_text(_COSY)
    energy = _cosy(text.replace("0,999 +\n3,35 c€/kWh", "0,999 +\n33,5 €/MWh"))
    assert energy.formula_factor_exclusive_night is None


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "crafted",
    [
        "exclusif nuit : Epex * 1 + 1 Sources d'énergie " + "x" * 100_000,
        "exclusif nuit : Epex * 1 + 1 " * 10_000,
        "valeur connue du paramètre pour le mois précédent (" * 10_000,
        "est la suivante (en " * 20_000,
    ],
)
def test_a_crafted_statement_is_read_in_time(crafted: str) -> None:
    started = time.perf_counter()
    cards_mod._variable_band_coefficients(crafted)
    cards_mod._INDEX_UNIT_RE.search(crafted)
    assert time.perf_counter() - started < 2.0


def test_a_2027_variable_card_bills_its_formula_past_the_fee() -> None:
    """January 2027's sentence puts the yearly fee before the index, "65€ +
    Epex * 1,1095 + 2,75 c€/kWh", and words the load profile another way. Read
    without them, the year's forecast of 18,42 c€/kWh was billed as a price."""
    text = fixture_text("mega_pro_smart_flex_w_2027-01.pdf")
    snap = parse_snapshot("mega_pro_smart_flex", text, "wallonia")
    energy = snap.energy
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    assert (energy.formula_factor, energy.formula_base) == (1.1095, 0.0275)
    assert (energy.formula_factor_peak, energy.formula_base_peak) == (1.3275, 0.0275)
    assert (energy.formula_factor_offpeak, energy.formula_base_offpeak) == (
        0.94,
        0.0275,
    )
    assert (
        energy.formula_factor_exclusive_night,
        energy.formula_base_exclusive_night,
    ) == (0.94, 0.0275)
    # The table, and the formulas at the one index that gives it.
    table = [energy.current, energy.peak, energy.offpeak]
    assert table == pytest.approx([0.1842, 0.215, 0.1603])
    for rate, factor in zip(table, (1.1095, 1.3275, 0.94), strict=True):
        assert factor * 0.14125 + 0.0275 == pytest.approx(rate, abs=6e-5)
    assert energy.yearly_fixed_fee == 65.0
    # The professional cards still bill the green cost beside.
    assert snap.taxes.wallonia_renewables == pytest.approx(0.02449)
    assert not snap.taxes.renewables_signed


@pytest.mark.parametrize("contract", ["mega_pro_smart_flex", "mega_offpeak_impact_var"])
def test_a_forecast_alone_is_no_price(contract: str) -> None:
    """A variable or Impact card of which neither the formula nor the prices it
    settled a month at are read has only a forecast for twelve months."""
    name = {
        "mega_pro_smart_flex": "mega_pro_smart_flex_w_2027-01.pdf",
        "mega_offpeak_impact_var": "mega_offpeak_impact_w.pdf",
    }[contract]
    text = fixture_text(name)
    parse_snapshot(contract, text, "wallonia")
    unread = text.replace("Epex *", "Index *")
    unread = re.sub(r"derniers\s+prix\s+constat", "derniers prix calcul", unread)
    with pytest.raises(ExtractorError, match="no formula and no settled price"):
        parse_snapshot(contract, unread, "wallonia")


def test_a_2027_dynamic_card_states_its_unit_before_the_formula() -> None:
    """The unit of the Day Ahead moved ahead of the formula, which has the
    yearly fee in it: "80€ + Day Ahead Epex Spot * 1,05 + 0,45 c€/kWh"."""
    text = fixture_text("mega_pro_dynamic_v_2027-01.pdf")
    snap = parse_snapshot("mega_pro_dynamic", text, "flanders")
    assert isinstance(snap.energy, DynamicRates)
    assert (snap.energy.factor, snap.energy.base) == pytest.approx((1.05, 0.0045))
    assert snap.energy.yearly_fixed_fee == 80.0
    assert snap.taxes.flanders_renewables == pytest.approx(0.01466)
    assert snap.welcome_credit_eur == 75.0
    assert snap.welcome_credit_direct_debit_eur == 20.0
    unstated = text.replace("(en c€/kWh): 6.484", "(en €/MWh): 64.84")
    with pytest.raises(ExtractorError, match="dynamic index in €/MWh, not c€/kWh"):
        parse_snapshot("mega_pro_dynamic", unstated, "flanders")


@pytest.mark.parametrize(
    ("linked", "filed"),
    [
        # The listing of 1 January 2027, and the card the CDN held.
        ("VL-012027-Smart1112-Fixed", "VL-012027-Smart0101-Fixed"),
        ("WL-012027-Online0112-Green", "WL-012027-Online0101-Green"),
        ("BX-012027-Cosy1112", "BX-012027-Cosy0101"),
        # Names of their own month stay, whatever the day, and those without one.
        ("VL-122026-Smart1112-Fixed", "VL-122026-Smart1112-Fixed"),
        ("VL-012027-Smart2201-Fixed", "VL-012027-Smart2201-Fixed"),
        ("WL-012027-Offpeak-Impact-Var", "WL-012027-Offpeak-Impact-Var"),
    ],
)
async def test_a_link_with_a_day_of_another_month_is_the_months_first_card(
    linked: str, filed: str
) -> None:
    base = "https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-"
    tag = f'<a data-product-element="Smart Flex" title="x" href="{base}{linked}.pdf">'
    region = linked[:2]
    assert listed_cards(tag) == {("Smart Flex", region): f"{base}{filed}.pdf"}
    with (
        patch.object(mega_mod, "fetch_text", AsyncMock(return_value=tag)),
        patch.object(mega_mod, "is_filed", AsyncMock(return_value=False)),
    ):
        slug = {"VL": "flanders", "WL": "wallonia", "BX": "brussels"}[region]
        key = await mega_mod.probe(MagicMock(), "mega_smart_flex", slug)
    assert key == f"{base}{filed}.pdf"


async def test_december_is_asked_by_its_own_day_on_a_listing_of_january() -> None:
    """Off the link as it stood, December's card was asked for as the one of
    the 11th alone, the day the link kept."""
    base = "https://my.mega.be/resources/tarif/Mega-FR-EL-B2C-VL-"
    tag = f'<a data-product-element="Smart Fixed" href="{base}012027-Smart1112-Fixed.pdf">'
    with patch.object(mega_mod, "fetch_text", AsyncMock(return_value=tag)):
        urls = await mega_mod._archive_pdf_urls(
            MagicMock(),
            mega_mod._CONTRACTS_BY_ID["mega_smart_fixed"],
            "VL",
            date(2026, 12, 1),
        )
    assert urls[0] == f"{base}122026-Smart0112-Fixed.pdf"


_JANUARY = {
    "flanders": "mega_smart_fixed_v_2027-01.pdf",
    "wallonia": "mega_smart_fixed_w_2027-01.pdf",
}


@pytest.mark.parametrize(
    ("region", "printed", "beside"),
    [
        # Its note names 1,118 c€/kWh of certificates and no cogeneration,
        # which the professional row of the month puts at 1,466 with them.
        ("flanders", (0.2515, 0.2662, 0.2399, 0.2399), 0.0),
        ("wallonia", (0.237, 0.2665, 0.2181, 0.2181), 0.03081 * 1.06),
    ],
)
def test_january_2027_green_cost_in_the_price_is_paid_once(
    region: str, printed: tuple[float, ...], beside: float
) -> None:
    """The residential cards print no "Cotisation Verte" row any more: "Le prix
    unitaire de l'énergie indiqué dans cette carte tarifaire comprend un coût lié
    aux obligations de certificats verts de 3,081 c€/kWh HTVA". The two add up
    to the price printed, VAT included."""
    snap = parse_snapshot("mega_smart_fixed", fixture_text(_JANUARY[region]), region)
    energy, taxes = snap.energy, snap.taxes
    assert isinstance(energy, FixedRates)
    green = {
        "flanders": taxes.flanders_renewables,
        "wallonia": taxes.wallonia_renewables,
        "brussels": taxes.brussels_renewables,
    }
    assert green.pop(region) == pytest.approx(beside, abs=1e-9)
    assert set(green.values()) == {0.0}
    assert taxes.renewables_signed is (region == "wallonia")
    assert taxes.renewables_in_energy is (region == "flanders")
    prices = (energy.single, energy.peak, energy.offpeak, energy.exclusive_night)
    for price, whole in zip(prices, printed, strict=True):
        assert price is not None
        assert price + beside == pytest.approx(whole, abs=1e-9)
    assert energy.yearly_fixed_fee == 110.0
    assert snap.valid_until == date(2027, 1, 31)


@pytest.mark.parametrize(
    ("contract", "fixture", "region", "printed", "factors", "base", "named"),
    [
        (
            "mega_smart_flex",
            "mega_smart_flex_w_2027-01.pdf",
            "wallonia",
            (0.2435, 0.2762, 0.2181, 0.2181),
            (1.1095, 1.3275, 0.94, 0.94),
            0.047,
            0.02599,
        ),
        (
            "mega_online_flex",
            "mega_online_flex_bx_2027-01.pdf",
            "brussels",
            (0.2034, 0.2196, 0.1868, 0.1868),
            (1.082, 1.19, 0.971, 0.971),
            0.016,
            0.02304,
        ),
        (
            "mega_smart_flex",
            "mega_smart_flex_v_2027-01.pdf",
            "flanders",
            (0.2175, 0.2374, 0.2005, 0.2005),
            (1.113, 1.2455, 0.999, 0.999),
            0.0335,
            # What the table holds over the formulas: the 1,100 of the note and
            # the cogeneration, 1,466 on the professional card of the month.
            0.01459,
        ),
    ],
)
def test_january_2027_formulas_leave_the_green_cost_out(
    contract: str,
    fixture: str,
    region: str,
    printed: tuple[float, ...],
    factors: tuple[float, ...],
    base: float,
    named: float,
) -> None:
    """ "66,04€ + Epex * 1,1095 + 4,7 c€/kWh": the table is the formulas at
    141,25 EUR/MWh plus the green cost."""
    snap = parse_snapshot(contract, fixture_text(fixture), region)
    energy, taxes = snap.energy, snap.taxes
    assert isinstance(energy, VariableRates)
    assert energy.month_indexed and energy.rlp_indexed
    green = (
        taxes.flanders_renewables
        + taxes.wallonia_renewables
        + taxes.brussels_renewables
    )
    whole = region == "flanders"
    assert (taxes.renewables_in_energy, taxes.renewables_signed) == (whole, not whole)
    assert green == pytest.approx(0.0 if whole else named * 1.06)
    rates = (energy.current, energy.peak, energy.offpeak, energy.exclusive_night)
    read = (
        (energy.formula_factor, energy.formula_base),
        (energy.formula_factor_peak, energy.formula_base_peak),
        (energy.formula_factor_offpeak, energy.formula_base_offpeak),
        (energy.formula_factor_exclusive_night, energy.formula_base_exclusive_night),
    )
    billed = base + named if whole else base
    for rate, whole_rate, factor, pair in zip(
        rates, printed, factors, read, strict=True
    ):
        assert rate is not None
        assert pair[0] is not None
        assert pair[1] is not None
        assert rate + green == pytest.approx(whole_rate, abs=1e-9)
        assert pair[0] == pytest.approx(factor * 1.06)
        assert pair[1] == pytest.approx(billed * 1.06, abs=1e-5)
        assert pair[0] * 0.14125 + pair[1] + green == pytest.approx(
            whole_rate, abs=2e-4
        )
    assert snap.injection is None


def test_january_2027_network_and_levies_are_the_ones_printed() -> None:
    """Antwerp's rows are Fluvius's 2027 sheet and RESA's the CWaPE's grid, at
    6% VAT."""
    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text(_JANUARY["flanders"]), "flanders"
    )
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    antwerp = snap.dsos["fluvius_antwerpen"]
    assert antwerp.capacity_eur_per_kw_year == pytest.approx(57.0969)
    assert antwerp.distribution_single == pytest.approx(0.056805)
    assert antwerp.distribution_exclusive_night == pytest.approx(0.054007)
    assert antwerp.data_management_per_year == pytest.approx(19.59)
    assert antwerp.prosumer_eur_per_kva_year == pytest.approx(56.43)
    assert snap.taxes.federal_excise == pytest.approx(0.041552)
    assert snap.taxes.energy_fund_eur_per_month == 0.0

    snap = parse_snapshot(
        "mega_smart_fixed", fixture_text(_JANUARY["wallonia"]), "wallonia"
    )
    assert set(snap.dsos) == {"aieg", "aiesh", "ores", "resa", "rew"}
    resa = snap.dsos["resa"]
    assert resa.distribution_single == pytest.approx(0.127)
    assert resa.distribution_peak == pytest.approx(0.139)
    assert resa.distribution_offpeak == pytest.approx(0.0843)
    assert resa.prosumer_eur_per_kva_year == pytest.approx(86.7)
    assert snap.taxes.federal_excise == pytest.approx(0.041552)
    assert snap.taxes.region_connection_fee == pytest.approx(0.00075)


@pytest.mark.parametrize("region", ["flanders", "wallonia"])
def test_january_2027_ristourne_fee_and_feed_in(region: str) -> None:
    """The ristourne is 9,54 c€/kWh "calculée sur la base de la consommation
    indiquée lors de la souscription", the fee is owed "au prorata du nombre de
    jours de fourniture effective, jusqu'à la date de prise d'effet de la
    résiliation", and the feed-in is on a card of its own."""
    from custom_components.be_electricity_prices.const import WELCOME_CREDIT_PRO_RATA

    snap = parse_snapshot("mega_smart_fixed", fixture_text(_JANUARY[region]), region)
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.0954)
    assert snap.welcome_credit_eur is None
    assert snap.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA
    assert snap.minimum_fee is None
    assert snap.supplier_prosumer_eur_per_kva_year == pytest.approx(9.7 * 12)
    assert snap.injection is None


def test_january_2027_cosy_grants_its_reduction_on_the_fee() -> None:
    """ "une ristourne (*) comprenant un avantage de 6.89 c€/kWh ... et d'une
    réduction sur la redevance fixe (*) de 91 €", a word order no earlier card
    has: the 91 EUR were dropped."""
    from custom_components.be_electricity_prices.const import WELCOME_CREDIT_PRO_RATA

    text = fixture_text("mega_cosy_flex_v_2027-01.pdf")
    snap = parse_snapshot("mega_cosy_flex", text, "flanders")
    assert snap.welcome_credit_eur_per_kwh == pytest.approx(0.0689)
    assert snap.welcome_credit_eur == pytest.approx(91.0)
    assert snap.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA


@pytest.mark.timeout(60)
@pytest.mark.parametrize("filler", ["1", ".", "1 ", "65€ + "])
def test_a_crafted_run_of_figures_is_read_in_time_linear_in_its_length(
    filler: str,
) -> None:
    """The fee that may stand before the index was looked for at every digit of
    a run: 8000 of them took 1,9 s, in the event loop."""
    text = fixture_text("mega_cosy_flex_v_2027-01.pdf")
    real = parse_snapshot("mega_cosy_flex", text, "flanders")
    started = time.perf_counter()
    snap = parse_snapshot("mega_cosy_flex", text + "\n" + filler * 50_000, "flanders")
    assert time.perf_counter() - started < 2.0
    assert snap.energy == real.energy


def test_a_card_with_no_feed_in_price_that_names_no_other_card_is_refused() -> None:
    text = fixture_text(_JANUARY["flanders"])
    spoiled = text.replace("d'injection correspondante", "correspondante")
    assert spoiled != text
    with pytest.raises(ExtractorError, match="feed-in price not found"):
        parse_snapshot("mega_smart_fixed", spoiled, "flanders")


def test_a_green_cost_stated_neither_way_or_both_ways_is_refused() -> None:
    text = fixture_text(_JANUARY["flanders"])
    lost = text.replace("obligations de certificats verts", "obligations")
    assert lost != text
    with pytest.raises(ExtractorError, match="green-energy cost not found"):
        parse_snapshot("mega_smart_fixed", lost, "flanders")
    row = "\nCotisation Verte (c€/kWh)\nFlandre 1.554\n"
    with pytest.raises(ExtractorError, match="green-energy cost stated twice"):
        parse_snapshot("mega_smart_fixed", text + row, "flanders")


def test_a_note_broken_by_a_page_footer_is_read() -> None:
    """The footer of the card itself, put in the middle of the sentence, where
    the October 2026 Cosy Flex card has it in its green cost row."""
    text = fixture_text(_JANUARY["wallonia"])
    footer = re.search(
        r"Sources d.énergie pour.*?\nwww\.mega\.be", text, re.DOTALL | re.IGNORECASE
    )
    assert footer is not None
    words = "obligations de certificats verts de"
    broken = text.replace(words, f"obligations\n{footer[0]}\n de certificats verts de")
    assert broken != text
    assert parse_snapshot("mega_smart_fixed", broken, "wallonia") == parse_snapshot(
        "mega_smart_fixed", text, "wallonia"
    )


@pytest.mark.parametrize(
    ("signed_on", "now", "price", "cost"),
    [
        # Signed on a card billing the cost beside: its own price, and the
        # cost of the month it is billed in. Its feed-in stays its own too.
        ("2026-04-10", "2027-01-20", None, 0.03081 * 1.06),
        # Signed on January's: the price printed there, cost included.
        ("2027-01-10", "2027-03-20", 0.237 - 0.03081 * 1.06, 0.03081 * 1.06),
    ],
)
async def test_the_green_cost_is_paid_once_whichever_card_signed(
    hass: HomeAssistant,
    freezer: Any,
    signed_on: str,
    now: str,
    price: float | None,
    cost: float,
) -> None:
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    freezer.move_to(f"{now} 12:00:00+01:00")
    january = parse_snapshot(
        "mega_smart_fixed", fixture_text(_JANUARY["wallonia"]), "wallonia"
    )
    older = parse_snapshot(
        "mega_smart_fixed", fixture_text("mega_smart_fixed_w.pdf"), "wallonia"
    )
    assert older.taxes.renewables_signed is False
    assert isinstance(older.energy, FixedRates)
    if price is None:
        signed, billed_on, price = older, january, older.energy.single
    else:
        assert isinstance(january.energy, FixedRates)
        # A later card at other figures.
        signed = january
        billed_on = replace(
            january,
            energy=replace(january.energy, single=0.3),
            taxes=replace(january.taxes, wallonia_renewables=0.05),
        )
    entry = make_entry(
        supplier="mega",
        contract="mega_smart_fixed",
        region="wallonia",
        dso="ores",
        contract_start_date=signed_on,
    )
    with patch.object(cohort, "month_card", AsyncMock(return_value=signed)):
        legs = await _cohort_legs(
            hass,
            MagicMock(),
            EXTRACTORS["mega"],
            "mega_smart_fixed",
            "wallonia",
            entry,
            billed_on,
        )
    billed = legs.splice(billed_on)
    assert isinstance(billed.energy, FixedRates)
    assert billed.energy.single == pytest.approx(price)
    assert billed.taxes.wallonia_renewables == pytest.approx(cost)
    assert billed.injection == signed.injection


@pytest.mark.parametrize("signed_on", ["2026-10-10", "2027-01-10"])
async def test_a_flemish_price_holding_the_green_cost_is_paid_once(
    hass: HomeAssistant, freezer: Any, signed_on: str
) -> None:
    """A contract of 2026 keeps its own formula and pays the last cost a card
    printed beside. One signed in January pays the price as printed."""
    from custom_components.be_electricity_prices.cohort import _cohort_legs

    january = parse_snapshot(
        "mega_cosy_flex", fixture_text("mega_cosy_flex_v_2027-01.pdf"), "flanders"
    )
    older = parse_snapshot("mega_cosy_flex", fixture_text(_COSY), "flanders")
    assert older.taxes.flanders_renewables == pytest.approx(0.01554)
    freezer.move_to("2027-01-20 12:00:00+01:00")
    entry = make_entry(
        supplier="mega",
        contract="mega_cosy_flex",
        region="flanders",
        dso="fluvius_antwerpen",
        contract_start_date=signed_on,
        keyless_spots=True,
    )

    async def card(*args: Any, **kwargs: Any) -> SupplierSnapshot:
        month = next(a for a in args if isinstance(a, date))
        return january if month.year == 2027 else older

    with (
        patch.object(cohort, "month_card", card),
        patch.object(cohort_green, "month_card", card),
    ):
        legs = await _cohort_legs(
            hass,
            MagicMock(),
            EXTRACTORS["mega"],
            "mega_cosy_flex",
            "flanders",
            entry,
            january,
        )
    billed = legs.splice(january)
    signed = older if signed_on.startswith("2026") else january
    assert isinstance(billed.energy, SpotMonthlyRates)
    assert isinstance(signed.energy, VariableRates)
    assert (billed.energy.factor, billed.energy.base) == (
        signed.energy.formula_factor,
        signed.energy.formula_base,
    )
    assert billed.taxes.flanders_renewables == signed.taxes.flanders_renewables


@pytest.mark.parametrize(
    ("contract", "fixture", "region", "old", "new"),
    [
        # A formula without the cost in the one and with it in the others.
        (
            "mega_smart_flex",
            "mega_smart_flex_w_2027-01.pdf",
            "wallonia",
            "Epex * 1,3275 + 4,7",
            "Epex * 1,3275 + 7,299",
        ),
        # The note of another card than the one the table is of.
        (
            "mega_smart_flex",
            "mega_smart_flex_v_2027-01.pdf",
            "flanders",
            "verts de 1,100",
            "verts de 2,599",
        ),
        # One formula lost leaves the others unproven.
        (
            "mega_online_flex",
            "mega_online_flex_bx_2027-01.pdf",
            "brussels",
            "+ Epex * 1,19 +",
            "+ Index * 1,19 +",
        ),
        # A price stated for a month settled, which may hold the cost or not.
        (
            "mega_smart_flex",
            "mega_smart_flex_w_2027-01.pdf",
            "wallonia",
            "- Le prix de l'électricité est variable et calculé mensuellement.",
            "Les derniers prix constatés et utilisés pour le calcul de votre facture "
            "de régularisation sont les suivants (c€/kWh) : Compteur mono-horaire : "
            "24.35 ; Jour : 27.62 ; Nuit : 21.81. Pour plus de renseignements",
        ),
    ],
)
def test_a_card_not_showing_what_its_formula_leaves_out_is_refused(
    contract: str, fixture: str, region: str, old: str, new: str
) -> None:
    text = fixture_text(fixture)
    assert text.count(old) == 1
    with pytest.raises(ExtractorError, match="what its formula leaves out"):
        parse_snapshot(contract, text.replace(old, new), region)


def test_a_dynamic_card_holding_the_green_cost_is_refused() -> None:
    """Its table stands at a forecast it does not state, so whether its one
    formula holds the cost cannot be told. None was out in January 2027."""
    text = fixture_text("mega_dynamic_w.pdf")
    head = "Cotisation Verte (c€/kWh)"
    assert text.count(head) == 1
    with pytest.raises(ExtractorError, match="what its formula leaves out"):
        parse_snapshot(
            "mega_dynamic", text.replace(head, "") + "\n" + _JANUARY_NOTE, "wallonia"
        )
