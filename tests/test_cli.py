# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

from chimera_supervisor.cli import supervisor as cli


def test_validate_counts_the_safety_items(tmp_path, capsys):
    path = tmp_path / "close.yaml"
    path.write_text(
        """
close_on_rain:
  safety: true
  conditions:
    - condition: rain
  responses:
    - action: dome
      do: close_slit
park:
  responses:
    - action: telescope
      do: park
"""
    )
    assert cli.main(["validate", str(path)]) == 0
    assert "2 item(s), 1 safety" in capsys.readouterr().out
