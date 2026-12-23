"""A live card whose network table lacks an area, at the four suppliers
that adopted it as it stood."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.be_electricity_prices.providers import (
    engie,
    luminus,
    mega,
    totalenergies,
)
from custom_components.be_electricity_prices.providers.base import (
    ShortNetworkTableError,
)
from tests import fixture_text


@pytest.mark.parametrize(
    ("module", "contract_id", "fixture"),
    [
        (mega, "mega_dynamic", "mega_dynamic_w_2026-05.pdf"),
        (engie, "engie_easy_fixed", "engie_easy_fixed_w_2026-11.pdf"),
        (luminus, "luminus_comfy", "luminus_comfy_w.pdf"),
    ],
)
async def test_a_live_card_short_of_an_area_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    contract_id: str,
    fixture: str,
) -> None:
    """Every Walloon card of Mega's in March and April 2025 printed nothing
    for the Régie de Wavre. Adopted as it stood, such a card left an entry on
    that area failing every tick, and the last good card gone from the cache.
    The error carries the card, which the card archive keeps for its month."""
    text = fixture_text(fixture)
    assert "AIEG" in text
    short = text.replace("AIEG", "A.I.E.G.")
    monkeypatch.setattr(module, "fetch_pdf_text", AsyncMock(return_value=short))
    monkeypatch.setattr(
        mega, "_resolve_pdf_url", lambda *_a: "https://my.mega.be/card.pdf"
    )
    monkeypatch.setattr(mega, "_fetch_listing_html", AsyncMock(return_value=""))
    with pytest.raises(ShortNetworkTableError, match=r"\['aieg'\]") as err:
        await module.fetch(None, contract_id, "wallonia")
    assert "aieg" not in err.value.card.dsos
    assert "ores" in err.value.card.dsos


async def test_a_short_totalenergies_card_is_refused_with_its_feed_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its feed-in is a card of its own, fetched after the tariff card. The
    archive files the card the error carries and no later run replaces it, so
    one refused before that credited nothing to a feed-in home for the month."""

    async def read(_session: object, url: str, **_kw: object) -> str:
        if "INJECTION_" in url:
            return fixture_text(
                "totalenergies_injection_mycomfort_smart_w_2026-12.pdf", layout=True
            )
        text = fixture_text(
            "totalenergies_mycomfort_smart_w_2026-12_nl.pdf", layout=True
        )
        return text.replace("AIEG", "A.I.E.G.")

    monkeypatch.setattr(totalenergies, "fetch_pdf_text_layout", read)
    with pytest.raises(ShortNetworkTableError, match=r"\['aieg'\]") as err:
        await totalenergies.fetch(
            None,  # type: ignore[arg-type]
            "totalenergies_mycomfort_smart",
            "wallonia",
        )
    card = err.value.card
    assert "aieg" not in card.dsos and "ores" in card.dsos
    assert card.injection is not None
