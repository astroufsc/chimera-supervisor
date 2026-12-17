# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

import pytest

from chimera_supervisor.cli.supervisor import main

GOOD = """
checklist:
  park_telescope:
    responses:
      - action: telescope
        do: park
"""

# the 1.x format: a list of items with numeric modes
OLD_FORMAT = """
checklist:
  - name: ParkTelescope
    check: []
    responses:
      - {type: TelescopeAction, mode: 1}
"""


def test_validate_accepts_a_checklist(tmp_path, capsys):
    (tmp_path / "good.yaml").write_text(GOOD)
    assert main(["validate", str(tmp_path)]) == 0
    assert "OK" in capsys.readouterr().out


def test_validate_fails_the_old_format(tmp_path, capsys):
    path = tmp_path / "old.yaml"
    path.write_text(OLD_FORMAT)
    assert main(["validate", str(path)]) == 1
    assert "FAIL" in capsys.readouterr().out


def test_there_is_no_migrate_command(tmp_path):
    path = tmp_path / "old.yaml"
    path.write_text(OLD_FORMAT)
    with pytest.raises(SystemExit):
        main(["migrate", str(path)])
