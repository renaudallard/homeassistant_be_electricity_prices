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

"""The fix flow behind the stale-card Repairs card: fetch the card again."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .coordinator import BePricesCoordinator
from .markdown_text import escape_markdown


class RetryFetchFlow(RepairsFlow):
    """Ask the entry's coordinator to fetch its card again, now."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is None:
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=(
                    None if issue is None else issue.translation_placeholders
                ),
            )
        asked, coordinator = None, self._coordinator()
        while coordinator is not None and coordinator is not asked:
            asked = coordinator
            await asked.async_force_refresh(wait=True)
            # Settings saved meanwhile ended that fetch, and the setup they
            # brought may stand on the stored card: asked again once Home
            # Assistant, which holds this lock throughout, is done with it.
            async with asked.entry.setup_lock:
                pass
            coordinator = self._coordinator()
        if coordinator is None:
            # The entry is not loaded (its setup is being retried, or it was
            # disabled), so there is nothing to fetch with. Finishing would
            # delete the Repairs card with the tariff card still out of date.
            return self.async_abort(reason="not_loaded")
        if coordinator._snapshot is None or coordinator._snapshot_overdue():
            # Finishing the flow would delete the Repairs card although
            # nothing was fixed; aborted, it stays.
            # Whether the fetch worked is told by what the refresh saw, not
            # by last_error, which is the error of whatever step of the tick
            # failed last, the day-ahead or the excise law after the fetch
            # too, nor by the card's stamp, which a card the archive stands
            # in after a failed fetch moves.
            if coordinator._snapshot is not None and coordinator._card_fetched:
                # The fetch worked, so the card is fresh and still overdue by
                # its period: the supplier has published none since.
                return self.async_abort(
                    reason="supplier_late",
                    description_placeholders={
                        "supplier": coordinator._issue_names()["supplier"]
                    },
                )
            # The reason is markdown, and the error quotes what the
            # supplier's server answered.
            return self.async_abort(
                reason="still_stale",
                description_placeholders={
                    "last_error": escape_markdown(coordinator._last_error or "unknown")
                },
            )
        return self.async_create_entry(data={})

    def _coordinator(self) -> BePricesCoordinator | None:
        """The entry's coordinator as it stands, None while it has none."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        coordinator = getattr(entry, "runtime_data", None)
        return coordinator if isinstance(coordinator, BePricesCoordinator) else None


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """The fix flow of a Repairs card this integration marked fixable."""
    return RetryFetchFlow(str((data or {}).get("entry_id", "")))
