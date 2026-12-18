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

"""The refresh button: any user may press it, so it fetches at most once a
quarter of an hour, as the gas integration's does."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.be_electricity_prices import snapshot_store
from custom_components.be_electricity_prices.button import RefreshButton
from custom_components.be_electricity_prices.const import PLATFORMS
from custom_components.be_electricity_prices.coordinator import (
    MIN_FETCH_INTERVAL,
    BePricesCoordinator,
)
from tests import make_entry


async def test_a_press_within_a_quarter_hour_of_a_fetch_is_refused(
    hass: HomeAssistant,
) -> None:
    """Each press forces a full fetch, so pressing in a loop would fetch in
    a loop: a press within MIN_FETCH_INTERVAL of the last full tick is
    refused and says when the button can fetch again; one after it fetches."""
    entry = make_entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    forced = MagicMock()
    coordinator.async_refetch_card = forced  # type: ignore[method-assign]
    button = RefreshButton(coordinator)
    assert button.unique_id == f"{entry.entry_id}_refresh"
    assert button.available

    coordinator._last_fetch_at = hass.loop.time() - 60
    with pytest.raises(ServiceValidationError) as refused:
        await button.async_press()
    assert refused.value.translation_key == "refresh_pressed_recently"
    assert set(refused.value.translation_placeholders or {}) == {"last", "next"}
    forced.assert_not_called()

    coordinator._last_fetch_at = (
        hass.loop.time() - MIN_FETCH_INTERVAL.total_seconds() - 1
    )
    await button.async_press()
    forced.assert_called_once_with()


async def test_the_first_press_after_setup_fetches(hass: HomeAssistant) -> None:
    """No tick has run, so nothing holds the press."""
    entry = make_entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    coordinator.async_refetch_card = MagicMock()  # type: ignore[method-assign]
    assert coordinator.fetch_held_for() == timedelta(0)
    await RefreshButton(coordinator).async_press()
    coordinator.async_refetch_card.assert_called_once_with()


async def test_a_press_fetches_the_card_alone_and_holds_the_next(
    hass: HomeAssistant,
) -> None:
    """The press forces the card's fetch and nothing the refresh action
    drops besides: the month cards and the day-ahead prices stay. It counts
    as a fetch from the press, so a second press before the tick has begun
    is held too."""
    entry = make_entry()
    entry.add_to_hass(hass)
    coordinator = BePricesCoordinator(hass, entry)
    asked = AsyncMock()
    coordinator.async_request_refresh_after_tick = asked  # type: ignore[method-assign]
    spots = coordinator._spot_cache
    supplier, contract, region = coordinator._shared_key()
    months = snapshot_store._monthly_snapshots(hass)
    august = (supplier, contract, region, "2026-08")
    months[august] = None
    button = RefreshButton(coordinator)
    await button.async_press()
    await hass.async_block_till_done()
    assert coordinator._force_refresh
    assert coordinator._spot_cache is spots
    assert august in months
    asked.assert_awaited_once_with()
    with pytest.raises(ServiceValidationError):
        await button.async_press()
    assert "button" in PLATFORMS
