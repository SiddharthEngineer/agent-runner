"""Tests for qc.py: the loop state and CLI, and unattended staging with stub `make`, `git` and `curl` on PATH."""

import json
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import qc  # noqa: E402


def status(capsys) -> dict:
    capsys.readouterr()
    assert qc.main(["status", "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def test_open_writes_loop_0600(tmp_path, capsys):
    assert qc.main(["open", "--repo", "engineerfamily", "--rounds", "2"]) == 0
    path = tmp_path / "state" / "qc" / "loop.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loop = status(capsys)
    assert loop["repo"] == "engineerfamily" and loop["rounds"] == 2 and loop["round"] == 0
    assert loop["batch"] is None and loop["history"] == [] and loop["closed"] is None
    assert "qc: opened a loop for engineerfamily" in (tmp_path / "state" / "runs.log").read_text()


def test_open_defaults_and_limits(capsys):
    assert qc.main(["open", "--repo", "engineerfamily", "--rounds", "6"]) == 2
    assert qc.main(["open", "--repo", "Bad Name"]) == 2
    assert qc.main(["open", "--repo", "engineerfamily"]) == 0
    assert status(capsys)["rounds"] == 3


def test_second_open_refused(capsys):
    assert qc.main(["open", "--repo", "engineerfamily"]) == 0
    assert qc.main(["open", "--repo", "engineerfamily"]) == 1
    assert "already open" in capsys.readouterr().err


def test_close_then_reopen_keeps_old_loop(tmp_path, capsys):
    assert qc.main(["close"]) == 1  # nothing open
    assert qc.main(["open", "--repo", "engineerfamily"]) == 0
    assert qc.main(["close", "--why", "done for today"]) == 0
    loop = status(capsys)
    assert loop["closed"]["why"] == "done for today"
    assert qc.main(["close"]) == 1
    assert qc.main(["open", "--repo", "engineerfamily", "--rounds", "1"]) == 0
    assert status(capsys)["closed"] is None
    assert len(list((tmp_path / "state" / "qc").glob("loop-*.json"))) == 1


def test_status_text(capsys):
    assert qc.main(["status"]) == 0
    assert "No QC loop" in capsys.readouterr().out
    qc.main(["open", "--repo", "engineerfamily"])
    capsys.readouterr()
    assert qc.main(["status"]) == 0
    assert "round 0 of 3" in capsys.readouterr().out
