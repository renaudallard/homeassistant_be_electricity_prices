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

"""The setup steps that ask what only some cards price.

Each asks one question of the household, only where the card picked prices
the answer, and forgets a stored answer where it does not. Split out of
``flow_wizard``, whose chain reaches them after the meter step.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigFlowResult

from .const import CONF_CONTRACT, CONF_DIRECT_DEBIT, CONF_SUPPLIER
from .flow_schemas import _direct_debit_schema
from .providers import offers_direct_debit


class _CardAnswersMixin:
    """The direct-debit step of ``_WizardStepsMixin``."""

    _data: dict[str, Any]

    if TYPE_CHECKING:

        def async_show_form(self, **kwargs: Any) -> ConfigFlowResult: ...
        async def _after_meter(self) -> ConfigFlowResult: ...

    async def _ask_direct_debit(self) -> ConfigFlowResult:
        """Only a card that prices a direct-debit payer differently.

        Every other card charges the same standing charge however the invoice
        is settled, so asking would be a box whose answer changes nothing.
        """
        if not offers_direct_debit(
            self._data.get(CONF_SUPPLIER), self._data.get(CONF_CONTRACT)
        ):
            # The box was not asked, so an answer stored against a previous
            # contract has to go: on a card that grants no reduction it is
            # inert, and it would come back into force the day the user
            # switched to one that does.
            self._data.pop(CONF_DIRECT_DEBIT, None)
            return await self._after_meter()
        return await self.async_step_direct_debit()

    async def async_step_direct_debit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self._after_meter()
        return self.async_show_form(
            step_id="direct_debit", data_schema=_direct_debit_schema(self._data)
        )
