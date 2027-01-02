"""The feed-in cards Mega files apart since January 2027."""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.be_electricity_prices.const import (
    WELCOME_CREDIT_ANNIVERSARY,
    WELCOME_CREDIT_PRO_RATA,
)
from custom_components.be_electricity_prices.providers import (
    _mega_days,
    _mega_feed_in,
    mega,
)
from custom_components.be_electricity_prices.providers._mega_days import (
    days_listed,
    issued_on,
    listed_cards,
    with_undated,
)
from custom_components.be_electricity_prices.providers._pdf import (
    is_transient_fetch_error,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from custom_components.be_electricity_prices.providers.mega import parse_snapshot

from . import fixture_text

_BASE = "https://my.mega.be/resources/tarif/Mega-FR-EL-"
_CARD = f"{_BASE}B2C-WL-012027-Smart0101.pdf"
_BESIDE = f"{_BASE}B2C-WL-012027-Smart0101_Inj.pdf"


def _read(contract: str, card: str, region: str) -> SupplierSnapshot:
    return parse_snapshot(
        contract,
        fixture_text(f"{card}.pdf"),
        region,
        beside=fixture_text(f"{card}_inj.pdf"),
    )


@pytest.mark.parametrize(
    ("contract", "card", "region", "price", "formula", "bonus", "years", "vat"),
    [
        (
            "mega_smart_fixed",
            "mega_smart_fixed_v_2027-01",
            "flanders",
            *(0.0369, None, 0.005, 1, False),
        ),
        (
            "mega_online_fixed",
            "mega_online_fixed_v_2027-01",
            "flanders",
            *(0.0369, None, 0.005, 1, False),
        ),
        (
            "mega_smart_flex",
            "mega_smart_flex_w_2027-01",
            "wallonia",
            *(0.0437, (0.8, -0.02), 0.005, None, False),
        ),
        (
            "mega_cosy_flex",
            "mega_cosy_flex_v_2027-01",
            "flanders",
            *(0.0437, (0.8, -0.02), 0.005, 1, False),
        ),
        (
            "mega_pro_smart_flex",
            "mega_pro_smart_flex_w_2027-01",
            "wallonia",
            *(0.0437, (0.8, -0.02), 0.01, 1, True),
        ),
        (
            "mega_pro_dynamic",
            "mega_pro_dynamic_v_2027-01",
            "flanders",
            *(None, (1.0, -0.012), None, 1, False),
        ),
    ],
)
def test_the_price_formula_and_bonus_are_the_ones_printed(
    contract: str,
    card: str,
    region: str,
    price: float | None,
    formula: tuple[float, float] | None,
    bonus: float | None,
    years: int | None,
    vat: bool,
) -> None:
    snap = _read(contract, card, region)
    injection = snap.injection
    assert injection is not None
    assert injection.current == (None if price is None else pytest.approx(price))
    assert (injection.factor, injection.base) == (
        (None, None) if formula is None else pytest.approx(formula)
    )
    assert injection.vat_applies is vat
    assert injection.fixed_for_term is (formula is None)
    # "Epex * 0,80 – 2" is of the solar mean, which another sentence says.
    assert injection.spp_indexed is (formula is not None and formula[0] == 0.8)
    assert not injection.month_indexed
    assert snap.welcome_credit_injection_eur_per_kwh == (
        None if bonus is None else pytest.approx(bonus)
    )
    assert snap.welcome_credit_injection_years == years


def test_a_three_year_bonus_runs_three_years() -> None:
    from custom_components.be_electricity_prices.providers._mega_overlays import (
        extract_injection_bonus,
        injection_bonus_years,
    )

    text = fixture_text("mega_zen_fixed_v_2027-01_inj.pdf")
    assert extract_injection_bonus(text) == pytest.approx(0.005)
    assert injection_bonus_years(text) == 3


def test_the_rest_of_the_card_is_read_as_without_it() -> None:
    """The feed-in card changes the feed-in, its bonus and how a bonus alone is
    paid, and nothing else."""
    from dataclasses import fields

    alone = parse_snapshot(
        "mega_smart_flex", fixture_text("mega_smart_flex_w_2027-01.pdf"), "wallonia"
    )
    both = _read("mega_smart_flex", "mega_smart_flex_w_2027-01", "wallonia")
    assert alone.injection is None
    assert {
        f.name for f in fields(both) if getattr(both, f.name) != getattr(alone, f.name)
    } == {
        "injection",
        "welcome_credit_injection_eur_per_kwh",
        "welcome_credit_injection_years",
    }


def test_a_bonus_without_a_ristourne_is_paid_as_its_own_card_says() -> None:
    """Online Fixed's card of January 2027 grants no ristourne, whose timing the
    bonus follows on the others. It was credited at the anniversary."""
    snap = _read("mega_online_fixed", "mega_online_fixed_v_2027-01", "flanders")
    assert snap.welcome_credit_eur is snap.welcome_credit_eur_per_kwh is None
    assert snap.welcome_credit_kind == WELCOME_CREDIT_PRO_RATA
    later = parse_snapshot(
        "mega_online_fixed",
        fixture_text("mega_online_fixed_v_2027-01.pdf"),
        "flanders",
        beside=fixture_text("mega_online_fixed_v_2027-01_inj.pdf").replace(
            "dès la première facture d'acompte", "après douze mois"
        ),
    )
    assert later.welcome_credit_kind == WELCOME_CREDIT_ANNIVERSARY


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("Client résidentiel - Wallonie", "Client résidentiel - Flandre", "edition"),
        (r"mois\s+01/2027", "mois 12/2026", "valid until 2026-12-31"),
        (r"mois\s+01/2027", "", "no month on the feed-in card"),
        ("Tarif nuit", "Tarif soir", "every register"),
    ],
)
def test_a_card_that_does_not_go_with_it_is_refused(
    old: str, new: str, error: str
) -> None:
    beside = fixture_text("mega_smart_flex_w_2027-01_inj.pdf")
    changed, count = re.subn(old, new, beside)
    assert count
    with pytest.raises(ExtractorError, match=error) as refused:
        parse_snapshot(
            "mega_smart_flex",
            fixture_text("mega_smart_flex_w_2027-01.pdf"),
            "wallonia",
            beside=changed,
        )
    # Only two months that differ heal by themselves. The others are a layout
    # to report, and were asked again every hour.
    assert is_transient_fetch_error(str(refused.value)) == ("until" in error)


def test_an_energy_card_without_its_month_is_a_layout_to_report() -> None:
    card = fixture_text("mega_smart_flex_w_2027-01.pdf")
    beside = fixture_text("mega_smart_flex_w_2027-01_inj.pdf")
    changed, count = re.subn(r"mois\s+01/2027", "mois de janvier 2027", card)
    assert count
    with pytest.raises(ExtractorError, match="no month on the energy card") as refused:
        parse_snapshot("mega_smart_flex", changed, "wallonia", beside=beside)
    assert not is_transient_fetch_error(str(refused.value))


@pytest.mark.parametrize(
    ("printed", "asked_again"), [("mois 12/2026", True), ("mois", False)]
)
async def test_a_closed_month_is_asked_again_only_for_cards_out_of_step(
    printed: str, asked_again: bool, freezer: Any
) -> None:
    freezer.move_to("2027-02-10 12:00:00+01:00")
    changed, count = re.subn(
        r"mois\s+01/2027", printed, fixture_text("mega_smart_flex_w_2027-01_inj.pdf")
    )
    assert count
    a, b, c, d, e = _cdn(_CARD, _BESIDE, month="02")
    beside = patch.object(
        _mega_feed_in, "fetch_pdf_text", AsyncMock(return_value=changed)
    )
    month = (MagicMock(), "mega_smart_flex", "wallonia", date(2027, 1, 1))
    with a, b, c, d, e, beside:
        if asked_again:
            with pytest.raises(ExtractorError, match="cards out of step"):
                await mega.fetch_for_month(*month)
        else:
            assert await mega.fetch_for_month(*month) is None


@pytest.mark.parametrize("again", ["the energy card", "the feed-in card"])
def test_one_of_the_two_issued_again_still_goes_with_the_other(again: str) -> None:
    """Mega's cards of April 2026 issued again say "(V2 avril 2026)", which is
    their label and no other month."""
    card = fixture_text("mega_smart_fixed_v_2027-01.pdf")
    beside = fixture_text("mega_smart_fixed_v_2027-01_inj.pdf")
    version = "\n(V2 janvier 2027)\n"
    if again == "the energy card":
        card += version
    else:
        beside += version
    snap = parse_snapshot("mega_smart_fixed", card, "flanders", beside=beside)
    assert snap.injection is not None
    assert snap.injection.current == pytest.approx(0.0369)


def test_registers_paid_apart_are_refused() -> None:
    """One credit is kept for every register."""
    beside = fixture_text("mega_smart_fixed_v_2027-01_inj.pdf")
    spoiled = beside[::-1].replace("96.3", "91.3", 1)[::-1]
    assert spoiled != beside
    with pytest.raises(ExtractorError, match="every register"):
        parse_snapshot(
            "mega_smart_fixed",
            fixture_text("mega_smart_fixed_v_2027-01.pdf"),
            "flanders",
            beside=spoiled,
        )


def _listing(*cards: tuple[str, str]) -> str:
    return "".join(
        f'<a data-product-element="{product}" href="{url}">' for product, url in cards
    )


def test_the_two_links_of_a_product_are_told_apart() -> None:
    """Whichever comes first: read as the energy card, the feed-in one would
    fail every price of the product."""
    for cards in (
        [("Smart Flex", _CARD), ("Smart Flex", _BESIDE)],
        [("Smart Flex", _BESIDE), ("Smart Flex", _CARD)],
    ):
        listing = _listing(*cards)
        assert listed_cards(listing) == {("Smart Flex", "WL"): _CARD}
        assert listed_cards(listing, feed_in=True) == {("Smart Flex", "WL"): _BESIDE}


def test_a_feed_in_card_s_name_is_moved_to_another_day() -> None:
    assert issued_on(_BESIDE, date(2027, 2, 6)) == (
        f"{_BASE}B2C-WL-022027-Smart0602_Inj.pdf"
    )
    assert with_undated([_BESIDE])[1] == f"{_BASE}B2C-WL-012027-Smart_Inj.pdf"
    listing = _listing(("Smart Flex", _BESIDE.replace("0101", "0601")))
    assert days_listed(listing, date(2027, 1, 1)) == {6}


def _filing(*urls: str) -> Any:
    """What the CDN answers for each name asked, and the names asked."""
    asked: list[str] = []

    async def filed(_session: object, url: str) -> bool:
        asked.append(url)
        return url in urls

    return asked, patch.object(_mega_days, "is_filed", filed)


async def _fetch_feed_in(until: date, *urls: str) -> tuple[str | None, list[str]]:
    asked, filing = _filing(*urls)
    fetched = AsyncMock(side_effect=lambda _session, url: url)
    text = fixture_text("mega_smart_flex_w_2027-01.pdf")
    with filing, patch.object(_mega_feed_in, "fetch_pdf_text", fetched):
        found = await _mega_feed_in.fetch_feed_in(MagicMock(), text, _CARD, until)
    return found, asked


async def test_the_feed_in_card_in_force_is_found_on_its_own_days() -> None:
    """Either card may come out again without the other."""
    reissued = _BESIDE.replace("0101", "0601")
    on = date(2027, 1, 5)
    assert (await _fetch_feed_in(on, _BESIDE, reissued))[0] == _BESIDE
    on = date(2027, 1, 31)
    assert (await _fetch_feed_in(on, _BESIDE, reissued))[0] == reissued


async def test_a_feed_in_card_not_up_yet_is_none() -> None:
    found, asked = await _fetch_feed_in(date(2027, 1, 2))
    assert found is None
    assert asked == [_BESIDE, _BESIDE.replace("0101", "0201")]


async def test_a_feed_in_card_first_out_on_a_later_day_is_found() -> None:
    late = _BESIDE.replace("0101", "0601")
    assert (await _fetch_feed_in(date(2027, 1, 5), late))[0] is None
    assert (await _fetch_feed_in(date(2027, 1, 20), late))[0] == late


async def test_a_card_printing_its_price_asks_for_no_other() -> None:
    asked, filing = _filing()
    with filing:
        found = await _mega_feed_in.fetch_feed_in(
            MagicMock(), fixture_text("mega_smart_flex_w.pdf"), _CARD, date(2026, 7, 1)
        )
    assert (found, asked) == (None, [])


@pytest.mark.parametrize("fails", ["the look", "the card"])
async def test_a_failure_to_read_it_is_no_missing_card(fails: str) -> None:
    """Taken for one not out yet, the snapshot would be kept without a feed-in
    for a day, and a closed month's for good."""
    error = ExtractorError("HTTP 503 fetching the card")
    filed = AsyncMock(
        side_effect=error if fails == "the look" else None, return_value=True
    )
    with (
        patch.object(_mega_days, "is_filed", filed),
        patch.object(_mega_feed_in, "fetch_pdf_text", AsyncMock(side_effect=error)),
        pytest.raises(ExtractorError, match="503"),
    ):
        await _mega_feed_in.fetch_feed_in(
            MagicMock(),
            fixture_text("mega_smart_flex_w_2027-01.pdf"),
            _CARD,
            date(2027, 1, 1),
        )


def _cdn(*filed: str, month: str = "01") -> Any:
    """Mega's site holding Smart Flex's cards of January 2027 ``filed``, the
    listing linking those of ``month``."""
    texts = {
        _CARD: fixture_text("mega_smart_flex_w_2027-01.pdf"),
        _BESIDE: fixture_text("mega_smart_flex_w_2027-01_inj.pdf"),
    }

    async def text(_session: object, url: str) -> str:
        if url not in texts:
            raise ExtractorError(f"expected a PDF, got a web page, at {url}")
        return texts[url]

    async def is_filed(_session: object, url: str) -> bool:
        return url in filed

    linked = [
        ("Smart Flex", url.replace("012027-Smart0101", f"{month}2027-Smart01{month}"))
        for url in (_CARD, _BESIDE)
    ]
    listing = _listing(*linked)
    return (
        patch.object(mega, "_fetch_listing_html", AsyncMock(return_value=listing)),
        patch.object(mega, "fetch_pdf_text", text),
        patch.object(_mega_feed_in, "fetch_pdf_text", text),
        patch.object(_mega_days, "is_filed", is_filed),
        patch.object(mega, "is_filed", is_filed),
    )


@pytest.mark.parametrize("path", ["today", "the month", "the day"])
async def test_every_way_to_a_card_brings_its_feed_in(path: str, freezer: Any) -> None:
    freezer.move_to(
        "2027-02-10 12:00:00+01:00"
        if path == "the month"
        else "2027-01-20 12:00:00+01:00"
    )
    session = MagicMock()
    later = _CARD.replace("0101", "0601")
    a, b, c, d, e = _cdn(
        *(_CARD, _BESIDE, *([later] if path == "the day" else [])),
        month="02" if path == "the month" else "01",
    )
    with a, b, c, d, e:
        snap: SupplierSnapshot | None
        if path == "today":
            snap = await mega.fetch(session, "mega_smart_flex", "wallonia")
        elif path == "the month":
            snap = await mega.fetch_for_month(
                session, "mega_smart_flex", "wallonia", date(2027, 1, 1)
            )
        else:
            snap = await mega.fetch_on_day(
                session, "mega_smart_flex", "wallonia", date(2027, 1, 3)
            )
    assert snap is not None and snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.8)
    assert snap.source_url == _CARD


async def test_a_feed_in_card_issued_again_alone_is_read_on_its_own_days(
    freezer: Any,
) -> None:
    """A contract signed on the 3rd keeps the feed-in sold that day, not the one
    of the 6th, though the energy card did not change."""
    freezer.move_to("2027-01-20 12:00:00+01:00")
    again = _BESIDE.replace("0101", "0601")
    a, b, c, d, e = _cdn(_CARD, _BESIDE, again)
    with a, b, c, d, e:
        snap = await mega.fetch_on_day(
            MagicMock(), "mega_smart_flex", "wallonia", date(2027, 1, 3)
        )
    assert snap is not None and snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.8)
    assert snap.publication_label == "2027-01-01 to 2027-01-05"


_PRO = f"{_BASE}B2B-WL-012027-Smart0101.pdf"
_PRO_BESIDE = f"{_BASE}B2B-WL-012027-Smart0101_Inj.pdf"
_PRO_BEFORE = f"{_BASE}B2B-WL-122026-Smart0112.pdf"


def _pro_cdn(reads: dict[str, str | ExtractorError], *filed: str) -> Any:
    """Mega's site for the professional Smart Flex, which no listing links."""

    async def text(_session: object, url: str) -> str:
        found = reads.get(url, ExtractorError("expected a PDF, got a web page"))
        if isinstance(found, ExtractorError):
            raise found
        return found

    async def is_filed(_session: object, url: str) -> bool:
        return url in filed

    return (
        patch.object(mega, "_fetch_listing_html", AsyncMock(return_value="")),
        patch.object(mega, "fetch_pdf_text", text),
        patch.object(_mega_feed_in, "fetch_pdf_text", text),
        patch.object(_mega_days, "is_filed", is_filed),
    )


async def test_a_professional_contract_gets_its_feed_in(freezer: Any) -> None:
    freezer.move_to("2027-01-03 12:00:00+01:00")
    reads: dict[str, str | ExtractorError] = {
        _PRO: fixture_text("mega_pro_smart_flex_w_2027-01.pdf"),
        _PRO_BESIDE: fixture_text("mega_pro_smart_flex_w_2027-01_inj.pdf"),
    }
    a, b, c, d = _pro_cdn(reads, _PRO, _PRO_BESIDE)
    with a, b, c, d:
        snap = await mega.fetch(MagicMock(), "mega_pro_smart_flex", "wallonia")
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.8)
    assert snap.welcome_credit_injection_eur_per_kwh == pytest.approx(0.01)


@pytest.mark.parametrize(
    "error", ["expected a PDF, got a web page", "PDF parse failed", "HTTP 503"]
)
async def test_a_failed_feed_in_card_brings_no_older_card_back(
    error: str, freezer: Any
) -> None:
    """Early in a month a professional card not out yet is last month's. One that
    was read was replaced by it when its feed-in card failed."""
    freezer.move_to("2027-01-03 12:00:00+01:00")
    january = fixture_text("mega_pro_smart_flex_w_2027-01.pdf")
    reads: dict[str, str | ExtractorError] = {
        _PRO: january,
        _PRO_BESIDE: ExtractorError(error),
        _PRO_BEFORE: january,
    }
    a, b, c, d = _pro_cdn(reads, _PRO, _PRO_BESIDE, _PRO_BEFORE)
    with a, b, c, d, pytest.raises(ExtractorError, match=error):
        await mega.fetch(MagicMock(), "mega_pro_smart_flex", "wallonia")


async def test_last_month_s_card_keeps_its_own_feed_in(freezer: Any) -> None:
    """Held with the card for the days the fallback lasts, not read each hour."""
    freezer.move_to("2027-02-02 12:00:00+01:00")
    reads: dict[str, str | ExtractorError] = {
        _PRO: fixture_text("mega_pro_smart_flex_w_2027-01.pdf"),
        _PRO_BESIDE: fixture_text("mega_pro_smart_flex_w_2027-01_inj.pdf"),
    }
    a, b, c, d = _pro_cdn(reads, _PRO, _PRO_BESIDE)
    with a, b, c, d:
        for _ in range(2):
            snap = await mega.fetch(MagicMock(), "mega_pro_smart_flex", "wallonia")
            assert snap.source_url == _PRO
            assert snap.injection is not None
            assert snap.injection.factor == pytest.approx(0.8)
            reads.pop(_PRO_BESIDE, None)


@pytest.mark.parametrize(
    "now",
    [
        # February has begun and the listing still links January's cards.
        "2027-02-01 06:00:00+01:00",
        # December has not ended and it links them already.
        "2026-12-31 20:00:00+01:00",
    ],
)
async def test_a_listing_of_another_month_keeps_its_pair(
    now: str, freezer: Any
) -> None:
    """The feed-in card was looked for in today's month, beside the energy card
    of the listing's: none, or another month's, which failed the fetch."""
    freezer.move_to(now)
    february = _BESIDE.replace("012027-Smart0101", "022027-Smart0102")
    a, b, c, _, e = _cdn(_CARD, _BESIDE, february)
    asked, filing = _filing(_CARD, _BESIDE, february)
    with a, b, c, filing, e:
        snap = await mega.fetch(MagicMock(), "mega_smart_flex", "wallonia")
    # No other day, since the listing shows the 1st alone.
    assert asked == [_BESIDE]
    assert snap.source_url == _CARD
    assert snap.injection is not None
    assert snap.injection.factor == pytest.approx(0.8)


async def test_a_signing_day_asks_under_the_spelling_mega_files(freezer: Any) -> None:
    """Zen Fixed's professional card is asked for as "-Fixed" first and filed as
    "-Fix": its feed-in card was looked for under the first."""
    freezer.move_to("2027-02-10 12:00:00+01:00")
    card = f"{_BASE}B2B-VL-012027-Zen0101-Fix.pdf"
    beside = f"{_BASE}B2B-VL-012027-Zen0101-Fix_Inj.pdf"
    again = beside.replace("0101", "1001")
    asked, filing = _filing(card, beside, again)
    with (
        filing,
        patch.object(mega, "fetch_pdf_text", AsyncMock(side_effect=lambda _s, u: u)),
        patch.object(mega, "parse_snapshot") as parse,
        patch.object(mega, "archive_validity_check", side_effect=lambda s, *_, **__: s),
        patch.object(mega, "replace", side_effect=lambda s, **_: s),
    ):
        await mega.fetch_on_day(
            MagicMock(), "mega_pro_zen_fixed", "flanders", date(2027, 1, 3)
        )
    assert parse.call_args.args[1:] == (card, "flanders", card, beside)
    assert not [url for url in asked if url.endswith("-Fixed_Inj.pdf")]


async def test_a_contract_older_than_the_first_feed_in_card_gets_that_one(
    freezer: Any,
) -> None:
    freezer.move_to("2027-01-20 12:00:00+01:00")
    late, later = (_BESIDE.replace("0101", day) for day in ("0501", "1201"))
    a, b, c, d, e = _cdn(_CARD, late, later)
    read: list[str] = []

    async def text(_session: object, url: str) -> str:
        read.append(url)
        return fixture_text(
            f"mega_smart_flex_w_2027-01{'_inj' if '_Inj' in url else ''}.pdf"
        )

    with a, b, c, d, e, patch.object(mega, "fetch_pdf_text", text):
        snap = await mega.fetch_on_day(
            MagicMock(), "mega_smart_flex", "wallonia", date(2027, 1, 3)
        )
    assert read == [_CARD, late]
    assert snap is not None and snap.injection is not None


async def test_the_freshness_key_changes_when_the_feed_in_card_comes_up() -> None:
    """The listing links it before the CDN holds it, so its link alone would
    keep a card read without a feed-in until the next month."""
    keys = []
    for filed in ((_CARD,), (_CARD, _BESIDE)):
        a, b, c, d, e = _cdn(*filed)
        with a, b, c, d, e:
            keys.append(await mega.probe(MagicMock(), "mega_smart_flex", "wallonia"))
    assert keys == [_CARD, f"{_CARD} {_BESIDE}"]


async def test_a_key_that_cannot_be_told_is_none() -> None:
    a, b, c, d, _ = _cdn()
    lost = AsyncMock(side_effect=ExtractorError("HTTP 503"))
    with a, b, c, d, patch.object(mega, "is_filed", lost):
        assert await mega.probe(MagicMock(), "mega_smart_flex", "wallonia") is None
