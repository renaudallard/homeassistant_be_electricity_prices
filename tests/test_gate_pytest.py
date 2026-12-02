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

"""scripts/gate_pytest.sh, run against stand-ins for the installer and the
interpreter."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "gate_pytest.sh"


def _floor_installs(root: Path, version: str) -> int:
    """Run the gate's pytest step in ``root`` with an interpreter reporting
    ``version``, and return how many times it has installed the floor."""
    subprocess.run(
        ["bash", str(SCRIPT), str(root / "python"), str(root / "floor"), "-q"],
        cwd=root,
        env={**os.environ, "VERSION": version},
        check=True,
        capture_output=True,
    )
    return (root / "installs").read_text().count("floor")


def test_the_floor_is_installed_again_when_the_pins_or_the_interpreter_move(
    tmp_path: Path,
) -> None:
    """The floor is resolved under the constraints of the Home Assistant in
    the venv and put ahead of it, but was installed again only when the
    manifest moved: a pin or an interpreter that moved left it shadowing the
    venv with what was resolved on its first day."""
    (tmp_path / "custom_components" / "x").mkdir(parents=True)
    (tmp_path / "custom_components" / "x" / "manifest.json").write_text("{}\n")
    (tmp_path / "requirements-dev.txt").write_text("homeassistant==2026.2.3\n")
    (tmp_path / "installs").write_text("")
    (tmp_path / "scripts").mkdir()
    installer = tmp_path / "scripts" / "install_requirements.sh"
    installer.write_text(
        '#!/bin/sh\necho "$1" >> installs\n[ "$1" = floor ] && mkdir -p "$5"\nexit 0\n'
    )
    python = tmp_path / "python"
    python.write_text('#!/bin/sh\n[ "$1" = -VV ] && echo "Python $VERSION"\nexit 0\n')
    for stub in (installer, python):
        stub.chmod(0o755)

    assert _floor_installs(tmp_path, "3.13.5") == 1
    assert _floor_installs(tmp_path, "3.13.5") == 1
    (tmp_path / "requirements-dev.txt").write_text("homeassistant==2026.11.3\n")
    assert _floor_installs(tmp_path, "3.13.5") == 2
    assert _floor_installs(tmp_path, "3.14.1") == 3
    (tmp_path / "custom_components" / "x" / "manifest.json").write_text('{"a": 1}\n')
    assert _floor_installs(tmp_path, "3.14.1") == 4
