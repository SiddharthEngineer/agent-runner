"""Test coordinator process boundaries without contacting a VPS."""

from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coordinator  # noqa: E402


def test_tick_dispatches_one_detached_unit(monkeypatch):
    def run(argv, **kwargs):
        assert argv == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                        "test-vps", "sh -s"]
        assert "systemd-run --user" in kwargs["input"].decode()
        assert "agent-runner-desktop-tick" in kwargs["input"].decode()
        assert "$HOME/.local/bin/agent-runner" in kwargs["input"].decode()
        assert kwargs["timeout"] == 30
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(coordinator.subprocess, "run", run)
    assert coordinator.main(["tick", "--ssh-host", "test-vps"]) == 7


def test_stop_signals_running_coordinator_without_killing_vps_job(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_DESKTOP_STATE", str(tmp_path))
    with coordinator.local_lock(tmp_path) as acquired:
        assert acquired
        result = subprocess.run(
            [coordinator.sys.executable, str(Path(coordinator.__file__)), "stop"],
            capture_output=True, check=True,
        )
        assert b"stop requested" in result.stdout
        assert (tmp_path / "stop").is_file()
    assert not coordinator.running(tmp_path)


def test_rehearsal_runner_and_unit_are_rendered_and_validated(monkeypatch):
    seen = {}

    def run(argv, **kwargs):
        seen["script"] = kwargs["input"].decode()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(coordinator.subprocess, "run", run)
    assert coordinator.main(["tick", "--ssh-host", "test-vps", "--remote-runner",
                             "/tmp/ar-rehearsal/agent-runner", "--unit", "agent-runner-rehearsal"]) == 0
    assert 'unit=agent-runner-rehearsal' in seen["script"]
    assert '"/tmp/ar-rehearsal/agent-runner" run' in seen["script"]
    for bad in (["--remote-runner", "relative/agent-runner"], ["--remote-runner", "/tmp/x;rm"],
                ["--unit", "other-unit"]):
        try:
            coordinator.main(["tick", *bad])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(bad)


def test_status_remote_reports_vps_state(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_RUNNER_DESKTOP_STATE", str(tmp_path))
    scripts = []
    monkeypatch.setattr(coordinator.subprocess, "run",
                        lambda argv, **kw: scripts.append(kw["input"].decode()) or SimpleNamespace(returncode=0))
    assert coordinator.main(["status", "--remote", "--ssh-host", "test-vps"]) == 1
    assert "stopped" in capsys.readouterr().out
    assert "browser-jobs status" in scripts[0] and "qc status" in scripts[0]


def test_start_uses_the_configured_browser_command_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_DESKTOP_STATE", str(tmp_path))
    (tmp_path / "browser-command.json").write_text('["adapter"]', encoding="utf-8")
    seen = {}
    monkeypatch.setattr(coordinator, "start", lambda args, state: seen.setdefault("file", args.browser_command_file) and 0)
    assert coordinator.main(["start", "--ssh-host", "test-vps"]) == 0
    assert seen["file"] == tmp_path / "browser-command.json"


def test_remote_scripts_are_sent_as_lf_bytes(monkeypatch):
    seen = {}
    monkeypatch.setattr(coordinator.subprocess, "run",
                        lambda argv, **kw: seen.update(kw) or SimpleNamespace(returncode=0))
    coordinator.tick("test-vps")
    assert isinstance(seen["input"], bytes) and b"\r" not in seen["input"]
    assert "text" not in seen and "encoding" not in seen
