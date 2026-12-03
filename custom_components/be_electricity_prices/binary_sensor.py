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

"""Binary sensor platform for the Belgian Electricity Prices integration."""

from __future__ import annotations

from datetime import date, timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .coordinator import (
    BePricesCoordinator,
    supplier_device_info,
)
from .coordinator_data import CoordinatorData
from .providers._validity import card_valid_until


def _has_tomorrow(data: CoordinatorData) -> bool:
    """Whether the integration knows tomorrow's *actually-billable* rates.

    Two gates, both required:

      1. The price table has at least one hour with tomorrow's local
         date. For dynamic contracts this only happens after ENTSO-E
         publishes the next-day curve; for fixed/variable/TOU contracts
         the coordinator forward-fills 48 hours so this is always true.
      2. The supplier snapshot's published validity period covers
         tomorrow. For monthly variable cards (Eneco, Mega...) the
         month-end rollover invalidates the previously-extrapolated
         "tomorrow" hours: the supplier hasn't published the new
         month's rates yet, so we shouldn't claim they're available.
         A card stating no validity end is dated by the month its title
         names (``card_valid_until``); only one naming neither is
         trusted on the price table alone. A dynamic card passes past
         its end until it goes stale: its tomorrow is the day-ahead
         curve on its own formula.

    The second gate is ``_card_covers_tomorrow``, which also gates the
    ``tomorrow`` arrays on the price sensors.
    """
    if not data.hourly or not _card_covers_tomorrow(data, data.energy_follows_spot):
        return False
    tomorrow = _tomorrow_date(data)
    return any(dt_util.as_local(h).date() == tomorrow for h in data.hourly)


def _tomorrow_date(data: CoordinatorData) -> date:
    """Tomorrow's local date, as the price table can answer for it.

    A table forward-filled off the card starts at the local midnight of the
    tick that built it and covers that day and the next. The slot push at
    00:00:00 reads it before the midnight rebuild, which lands 15 to 59
    seconds later and after the recorder, and in between it holds yesterday
    and today: read off the clock, tomorrow_prices_available went off and
    the tomorrow sensors unknown every night until the rebuild turned them
    back on. Until then such a table answers for the tomorrow it was built
    for. A table on the day-ahead curve is read off the clock: the new
    tomorrow's curve is not out before midday, and the rebuild finds none.
    """
    today = dt_util.now().date()
    if data.hourly and not data.energy_follows_spot:
        built = dt_util.as_local(min(data.hourly)).date()
        if built == today - timedelta(days=1):
            return today
    return today + timedelta(days=1)


def _card_covers_tomorrow(data: CoordinatorData, follows_spot: bool) -> bool:
    """Whether the card in hand is still good tomorrow, or cannot be dated.

    A withdrawn product's card is good for as long as the entry stays on it:
    no other will come, and today is priced off it past its date too.

    So is a leg priced per slot on the day-ahead price (``follows_spot``),
    until the card goes stale. Tomorrow's spot is what moves that price, and
    from midnight the same card prices today until the next one is read, so
    refusing it only hid until midnight what the table shows from then on
    (issue #146). A flat, variable or monthly rate for a month whose card is
    not out is not known at all (issue #108).
    """
    if data.card_is_final:
        return True
    valid_until = card_valid_until(data.snapshot_valid_until, data.snapshot_publication)
    if valid_until is None or dt_util.now().date() < valid_until:
        return True
    return follows_spot and not data.snapshot_stale


_DESCRIPTION = BinarySensorEntityDescription(
    key="tomorrow_prices_available",
    translation_key="tomorrow_prices_available",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create binary sensors for one config entry."""
    coordinator: BePricesCoordinator = entry.runtime_data
    entities = [TomorrowPricesAvailable(coordinator)]
    coordinator.intended_unique_ids["binary_sensor"] = {
        e.unique_id for e in entities if e.unique_id
    }
    async_add_entities(entities)


class TomorrowPricesAvailable(
    CoordinatorEntity[BePricesCoordinator], BinarySensorEntity
):
    """ON once the price table holds at least one hour with tomorrow's local date."""

    _attr_has_entity_name = True
    entity_description = _DESCRIPTION

    def __init__(self, coordinator: BePricesCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_tomorrow_prices_available"
        self._attr_device_info = supplier_device_info(coordinator)

    @property
    def is_on(self) -> bool:
        return _has_tomorrow(self.coordinator.data)
