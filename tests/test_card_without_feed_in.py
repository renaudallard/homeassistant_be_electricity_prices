"""A card that gives no feed-in price is refused.

From January 2027 the feed-in is on a card or a sheet of its own, and the price
of the supply card holds the green cost printed beside it. Read by the rules of
before, it would bill that cost twice and credit a household feeding in nothing.
Refused, the card held before keeps pricing. OCTA+'s own tests hold its cards to
it.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from custom_components.be_electricity_prices.providers import (
    bolt,
    ecopower,
    eneco,
    engie,
)
from custom_components.be_electricity_prices.providers.base import (
    ExtractorError,
    SupplierSnapshot,
)
from tests import fixture_text


@pytest.mark.parametrize(
    ("read", "text", "heading"),
    [
        pytest.param(
            lambda text: bolt.parse_snapshot("bolt_fix", text, "wallonia"),
            lambda: fixture_text("bolt_fix.pdf", layout=True),
            "Injection",
            id="bolt",
        ),
        pytest.param(
            lambda text: ecopower.parse_snapshot(text, "u", "april 2026"),
            lambda: fixture_text("ecopower_burgerstroom_apr.pdf", layout=True),
            "erugleververgoeding",
            id="ecopower",
        ),
        pytest.param(
            lambda text: eneco.parse_snapshot(text, "power_dynamic", "u", "wallonia"),
            lambda: fixture_text("eneco_dyn.pdf"),
            "AFNAME EN INJECTIE",
            id="eneco",
        ),
        pytest.param(
            lambda text: engie.parse_snapshot("engie_easy_fixed", {"wallonia": text}),
            lambda: fixture_text("engie_easy_fixed_w_2026-11.pdf"),
            "Injection(3)",
            id="engie",
        ),
    ],
)
def test_a_card_without_its_feed_in_block_is_refused(
    read: Callable[[str], SupplierSnapshot], text: Callable[[], str], heading: str
) -> None:
    card = text()
    injection = read(card).injection
    assert injection is not None
    assert injection.current is not None or injection.factor is not None
    with pytest.raises(ExtractorError, match="feed-in"):
        read(card.replace(heading, ""))


def test_an_eneco_card_whose_feed_in_block_holds_no_price_is_refused() -> None:
    """The heading alone, "AFNAME EN INJECTIE", with neither a monthly price nor
    a formula under it."""
    card = fixture_text("eneco_dyn.pdf")
    head, _heading, _block = card.partition("AFNAME EN INJECTIE")
    with pytest.raises(ExtractorError, match="feed-in price not found"):
        eneco.parse_snapshot(
            f"{head}AFNAME EN INJECTIE\n", "power_dynamic", "u", "wallonia"
        )
