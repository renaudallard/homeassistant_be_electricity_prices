"""The Home Assistant test helpers, from whichever harness is installed.

Home Assistant ships its own harness, pytest-homeassistant, from 2026.11 on,
and pytest-homeassistant-custom-component stops at 2026.10. The suite runs on
the release hacs.json names and on a current one, so the tests take the
helpers from here rather than from either package.
"""

from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.be_electricity_prices.const import DOMAIN

try:
    from pytest_homeassistant.common import (
        CLIENT_ID,
        MockConfigEntry,
        MockEntityPlatform,
        async_fire_time_changed,
    )
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
        do_adhoc_statistics,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        CLIENT_ID,
        MockConfigEntry,
        MockEntityPlatform,
        async_fire_time_changed,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
        do_adhoc_statistics,
    )

__all__ = [
    "CLIENT_ID",
    "MockConfigEntry",
    "MockEntityPlatform",
    "async_fire_time_changed",
    "async_wait_recording_done",
    "do_adhoc_statistics",
    "open_repair",
]


async def open_repair(hass: HomeAssistant, issue_id: str) -> tuple[Any, Any]:
    """Start the fix flow of one of our Repairs cards, as the frontend does:
    the flow manager and the form it answers with.

    The manager sits in hass.data under a shape that changed in 2026.12, and
    the card is named in ``data`` on the oldest release and in ``context`` on
    a current one, where ``data`` alone is deprecated. Both are given."""
    from homeassistant.components.repairs import repairs_flow_manager

    manager: Any = repairs_flow_manager(hass)
    card = {"issue_id": issue_id}
    return manager, await manager.async_init(DOMAIN, context=dict(card), data=card)
