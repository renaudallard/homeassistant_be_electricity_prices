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

"""The Store the integration keeps its re-derivable files in.

Split out of ``snapshot_codec``, which turns cards into rows and back: this is
about the file they and the held costs and load profiles are written to.
"""

from __future__ import annotations

import logging
from typing import Any, override

from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

_LOGGER = logging.getLogger(__name__)


class _MigratingStore(Store[dict[str, Any]]):
    """Store subclass that drops blobs written under an older version.

    Every field in the persisted snapshot is re-derivable from a fresh
    extractor fetch, so wiping the cache on a major-version mismatch is
    safe, and without a migrator HA's Store raises NotImplementedError out of
    ``async_load``, which fails the entry's setup. Returning an empty dict
    from ``_async_migrate_func`` makes ``async_load`` return ``{}`` and the
    coordinator re-fetches on its first refresh. The held costs and the
    Synergrid profiles use it too: both are rebuilt by the next refresh.
    """

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,  # HA signature.
        old_data: dict[str, Any],  # dropped wholesale.
    ) -> dict[str, Any]:
        if old_major_version < self.version:
            return {}
        return old_data

    @override
    async def async_load(self) -> dict[str, Any] | None:
        """``async_load``, with a dropped blob empty even when the disk refuses.

        The load writes the emptied blob back, and from 2027.1 a write that
        fails is raised out of it, which failed the entry's setup. The old
        blob stays on disk and is dropped again at the next start.
        """
        try:
            return await super().async_load()
        except WriteError as err:
            _LOGGER.error("Error writing %s: %s", self.key, err)
            return {}

    async def async_wait_written(self) -> None:
        """Return once a write already on its way has ended. For a caller that
        comes before the writing task is cancelled: that frees the lock while
        the executor goes on writing."""
        async with self._write_lock:
            pass

    # Whether the last async_save_checked failed to reach the disk.
    _write_failed: bool

    async def async_save_checked(self, data: dict[str, Any]) -> bool:
        """``async_save``, saying whether the data was written.

        Up to 2026.12 HA's Store logs a failed write (a full or read-only
        disk, a value the encoder refuses) and returns as if it had succeeded.
        A caller that remembers what it wrote so it can skip an identical save
        would then never try that write again. From 2027.1 it raises instead,
        and a cache that cannot be written must not fail the tick: logged here
        as HA did before. A ``.storage`` folder that cannot be made is a bare
        OSError on every version.
        """
        self._write_failed = False
        try:
            await self.async_save(data)
        except (OSError, SerializationError, WriteError) as err:
            _LOGGER.error("Error writing %s: %s", self.key, err)
            return False
        return not self._write_failed

    @override
    async def _async_write_data(self, data: dict[str, Any]) -> None:
        try:
            await super()._async_write_data(data)
        except Exception:
            self._write_failed = True
            raise
