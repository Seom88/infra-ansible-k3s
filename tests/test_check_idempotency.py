"""Offline tests for the idempotency recap parser.

No managed node, no Ansible run: these tests feed captured PLAY RECAP output to
scripts/check_idempotency.py and assert the summary and exit status.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS_DIR))

import check_idempotency as idem  # noqa: E402

CLEAN_RECAP = """\
PLAY RECAP *********************************************************************
k3s-01                     : ok=46   changed=0    unreachable=0    failed=0    skipped=25   rescued=0    ignored=0
"""

DRIFT_RECAP = """\
PLAY RECAP *********************************************************************
k3s-01                     : ok=44   changed=2    unreachable=0    failed=0    skipped=27   rescued=0    ignored=0
"""

MULTI_PLAY_RECAP = """\
PLAY RECAP *********************************************************************
k3s-01                     : ok=10   changed=1    unreachable=0    failed=0    skipped=2    rescued=0    ignored=0

PLAY RECAP *********************************************************************
k3s-01                     : ok=20   changed=0    unreachable=0    failed=0    skipped=3    rescued=0    ignored=0
desktop-01                 : ok=5    changed=2    unreachable=0    failed=0    skipped=1    rescued=0    ignored=0
"""


def write_log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "ansible.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_parse_recap_sums_clean_run():
    recap = idem.parse_recap(CLEAN_RECAP)

    assert recap.host_lines == 1
    assert recap.changed == 0
    assert recap.failed == 0
    assert recap.unreachable == 0
    assert recap.ok == 46


def test_parse_recap_sums_every_play_and_host():
    recap = idem.parse_recap(MULTI_PLAY_RECAP)

    assert recap.host_lines == 3
    assert recap.changed == 3
    assert recap.ok == 35


def test_clean_run_is_ok_in_warn_mode(tmp_path, capsys):
    log = write_log(tmp_path, CLEAN_RECAP)

    assert idem.main([str(log)]) == 0
    output = capsys.readouterr().out
    assert "changed=0" in output
    assert "::warning" not in output
    assert "::error" not in output


def test_drift_is_a_warning_in_warn_mode(tmp_path, capsys):
    log = write_log(tmp_path, DRIFT_RECAP)

    assert idem.main([str(log)]) == 0
    output = capsys.readouterr().out
    assert "changed=2" in output
    assert "::warning" in output
    assert "::error" not in output


def test_drift_fails_in_strict_mode(tmp_path, capsys):
    log = write_log(tmp_path, DRIFT_RECAP)

    assert idem.main([str(log), "--strict"]) == 1
    output = capsys.readouterr().out
    assert "changed=2" in output
    assert "::error" in output


def test_strict_env_variable_is_honoured(tmp_path, capsys, monkeypatch):
    log = write_log(tmp_path, DRIFT_RECAP)
    monkeypatch.setenv("IDEMPOTENCY_STRICT", "true")

    assert idem.main([str(log)]) == 1
    assert "::error" in capsys.readouterr().out


def test_clean_run_passes_in_strict_mode(tmp_path, capsys):
    log = write_log(tmp_path, CLEAN_RECAP)

    assert idem.main([str(log), "--strict"]) == 0
    assert "::error" not in capsys.readouterr().out


FAILED_RECAP = """\
PLAY RECAP *********************************************************************
k3s-01                     : ok=44   changed=0    unreachable=0    failed=1    skipped=25   rescued=0    ignored=0
"""

UNREACHABLE_RECAP = """\
PLAY RECAP *********************************************************************
k3s-01                     : ok=0    changed=0    unreachable=1    failed=0    skipped=0   rescued=0    ignored=0
"""


def test_failed_run_fails_in_strict_mode_even_without_drift(tmp_path, capsys):
    log = write_log(tmp_path, FAILED_RECAP)

    assert idem.main([str(log), "--strict"]) == 1
    output = capsys.readouterr().out
    assert "failed=1" in output
    assert "::error" in output


def test_unreachable_run_fails_in_strict_mode_even_without_drift(tmp_path, capsys):
    log = write_log(tmp_path, UNREACHABLE_RECAP)

    assert idem.main([str(log), "--strict"]) == 1
    output = capsys.readouterr().out
    assert "unreachable=1" in output
    assert "::error" in output


def test_failed_run_is_a_warning_in_warn_mode(tmp_path, capsys):
    log = write_log(tmp_path, FAILED_RECAP)

    assert idem.main([str(log)]) == 0
    output = capsys.readouterr().out
    assert "::warning" in output
    assert "::error" not in output


def test_missing_recap_is_an_error(tmp_path, capsys):
    log = write_log(tmp_path, "fatal: [k3s-01]: UNREACHABLE! ...\n")

    assert idem.main([str(log)]) == 2
    assert "No PLAY RECAP" in capsys.readouterr().out


def test_empty_log_is_an_error(tmp_path, capsys):
    log = write_log(tmp_path, "")

    assert idem.main([str(log)]) == 2
    assert "No PLAY RECAP" in capsys.readouterr().out


def test_missing_log_file_is_an_error(tmp_path, capsys):
    missing = tmp_path / "does-not-exist.log"

    assert idem.main([str(missing)]) == 2
    assert "::error" in capsys.readouterr().out


@pytest.mark.parametrize(
    "value, expected",
    [("true", True), ("TRUE", True), ("1", True), ("yes", True), ("false", False), ("", False), (None, False)],
)
def test_strict_enabled_spellings(value, expected):
    assert idem.strict_enabled(value) is expected
