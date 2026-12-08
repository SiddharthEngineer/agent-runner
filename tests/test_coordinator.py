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


def git(repo, *argv):
    return subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo, name, text):
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"edit {name}")
    return git(repo, "rev-parse", "HEAD")


def release_repos(tmp_path, monkeypatch):
    """An origin with v0.1.0 and v0.1.1 on main, and a checkout of main at v0.1.0."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key, value in (("NAME", "Test"), ("EMAIL", "test@example.invalid")):
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", value)
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", value)
    origin, work, checkout = tmp_path / "origin.git", tmp_path / "work", tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    git(work, "remote", "add", "origin", str(origin))
    commit(work, "coordinator.py", "v1\n")
    commit(work, "SKILL.md", "skill\n")
    git(work, "tag", "-a", "-m", "v0.1.0", "v0.1.0")
    git(work, "push", "-q", "origin", "main", "v0.1.0")
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    released = commit(work, "coordinator.py", "v2\n")
    git(work, "tag", "-a", "-m", "v0.1.1", "v0.1.1")
    git(work, "push", "-q", "origin", "main", "v0.1.1")
    return work, checkout, released


def test_follow_release_fast_forwards_main_and_keeps_unrelated_edits(tmp_path, monkeypatch):
    work, checkout, released = release_repos(tmp_path, monkeypatch)
    (checkout / "SKILL.md").write_text("owner edit\n", encoding="utf-8")
    (checkout / "notes.txt").write_text("untracked\n", encoding="utf-8")
    assert coordinator.follow_release(checkout, "v0.1.1") == (True, "updated to v0.1.1")
    assert git(checkout, "rev-parse", "HEAD") == released
    assert git(checkout, "symbolic-ref", "--short", "HEAD") == "main"
    assert (checkout / "SKILL.md").read_text(encoding="utf-8") == "owner edit\n"
    assert (checkout / "notes.txt").is_file()
    assert coordinator.follow_release(checkout, "v0.1.1") == (False, "up to date at v0.1.1")


def test_follow_release_never_forces(tmp_path, monkeypatch):
    work, checkout, released = release_repos(tmp_path, monkeypatch)
    start = git(checkout, "rev-parse", "HEAD")

    # A local edit to a file the release changes: git refuses and the edit survives.
    (checkout / "coordinator.py").write_text("local\n", encoding="utf-8")
    updated, result = coordinator.follow_release(checkout, "v0.1.1")
    assert not updated and result.startswith("fast-forward to v0.1.1 refused")
    assert (checkout / "coordinator.py").read_text(encoding="utf-8") == "local\n"
    assert git(checkout, "rev-parse", "HEAD") == start
    git(checkout, "checkout", "-q", "--", "coordinator.py")

    # A tag that does not exist on origin.
    updated, result = coordinator.follow_release(checkout, "v9.9.9")
    assert not updated and result.startswith("fetch v9.9.9 failed")

    # Another branch.
    git(checkout, "checkout", "-q", "-b", "experiment")
    assert coordinator.follow_release(checkout, "v0.1.1") == (
        False, "not updating to v0.1.1: checkout is on experiment, not main")
    git(checkout, "checkout", "-q", "main")

    # Local commits on main: not an ancestor of the release, so no merge commit or reset.
    local = commit(checkout, "local.txt", "local\n")
    assert coordinator.follow_release(checkout, "v0.1.1") == (
        False, "not updating to v0.1.1: HEAD is not an ancestor of it")
    assert git(checkout, "rev-parse", "HEAD") == local

    # A rolled-back VPS release (older than HEAD) is never a reset either.
    git(checkout, "reset", "-q", "--hard", released)
    assert coordinator.follow_release(checkout, "v0.1.0") == (
        False, "not updating to v0.1.0: HEAD is not an ancestor of it")
    assert git(checkout, "rev-parse", "HEAD") == released


def test_remote_version_accepts_only_release_tags(monkeypatch):
    replies = iter([(0, b"v0.2.18\n"), (0, b"v0.2.18-3-gabc\n"), (0, b"v0.2.18; rm\n"),
                    (255, b"v0.2.18\n"), (0, b"")])
    scripts = []

    def run(argv, **kwargs):
        scripts.append(kwargs["input"].decode())
        code, out = next(replies)
        return SimpleNamespace(returncode=code, stdout=out)

    monkeypatch.setattr(coordinator.subprocess, "run", run)
    assert coordinator.remote_version("test-vps") == "v0.2.18"
    for _ in range(4):
        assert coordinator.remote_version("test-vps") is None
    assert scripts[0] == '"$HOME/.local/bin/agent-runner" version\n'


def serve_fakes(tmp_path, monkeypatch, ticks=1, updates=(), launched=True):
    """Fake the VPS and git; the coordinator stops itself after `ticks` dispatches."""
    monkeypatch.setenv("AGENT_RUNNER_DESKTOP_STATE", str(tmp_path))
    monkeypatch.setattr(coordinator.time, "sleep", lambda seconds: None)
    seen = {"ticks": 0, "checks": [], "launches": []}

    def tick(*args):
        seen["ticks"] += 1
        if seen["ticks"] >= ticks:
            (tmp_path / "stop").touch()
        return 0

    def follow(repo, version):
        seen["checks"].append((repo, version))
        return updates.pop(0) if updates else (False, f"up to date at {version}")

    def launch(args, state):
        # The old coordinator must have released its lock before starting the new one.
        seen["launches"].append(coordinator.running(state))
        return launched

    monkeypatch.setattr(coordinator, "tick", tick)
    monkeypatch.setattr(coordinator, "remote_version", lambda host, runner: "v1.2.3")
    monkeypatch.setattr(coordinator, "follow_release", follow)
    monkeypatch.setattr(coordinator, "launch", launch)
    return seen


def test_serve_restarts_after_an_update(tmp_path, monkeypatch):
    seen = serve_fakes(tmp_path, monkeypatch, ticks=5, updates=[(True, "updated to v1.2.3")])
    assert coordinator.main(["serve", "--ssh-host", "test-vps", "--interval", "5"]) == 0
    assert seen["ticks"] == 1 and seen["launches"] == [False]
    assert seen["checks"] == [(coordinator.HERE, "v1.2.3")]
    assert '"result": "updated to v1.2.3"' in (tmp_path / "update.json").read_text(encoding="utf-8")
    assert not coordinator.running(tmp_path)


def test_serve_keeps_running_when_the_restart_fails(tmp_path, monkeypatch, capsys):
    seen = serve_fakes(tmp_path, monkeypatch, ticks=2, updates=[(True, "updated to v1.2.3")],
                       launched=False)
    assert coordinator.main(["serve", "--ssh-host", "test-vps", "--interval", "5"]) == 0
    assert seen["ticks"] == 2 and len(seen["checks"]) == 1
    assert "auto-update off" in (tmp_path / "update.json").read_text(encoding="utf-8")
    assert coordinator.main(["status"]) == 1
    assert "auto-update off" in capsys.readouterr().out


def test_serve_without_auto_update_never_checks(tmp_path, monkeypatch):
    seen = serve_fakes(tmp_path, monkeypatch)
    monkeypatch.setattr(coordinator, "remote_version",
                        lambda *a: (_ for _ in ()).throw(AssertionError("checked")))
    assert coordinator.main(["serve", "--ssh-host", "test-vps", "--no-auto-update"]) == 0
    assert seen["ticks"] == 1 and not (tmp_path / "update.json").exists()


def test_serve_logs_a_check_result_once(tmp_path, monkeypatch, capsys):
    seen = serve_fakes(tmp_path, monkeypatch, ticks=3)
    monkeypatch.setattr(coordinator, "remote_version", lambda host, runner: None)
    assert coordinator.main(["serve", "--ssh-host", "test-vps", "--interval", "5"]) == 0
    assert capsys.readouterr().err.count("auto-update: VPS runner version unavailable") == 1
    assert not seen["checks"]


def test_launch_passes_the_flags_to_the_new_coordinator(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_DESKTOP_STATE", str(tmp_path))
    commands = []

    class Child:
        def __init__(self, command, **kwargs):
            commands.append(command)

        def poll(self):
            return 1

    monkeypatch.setattr(coordinator.subprocess, "Popen", Child)
    assert coordinator.main(["start", "--ssh-host", "test-vps", "--no-auto-update"]) == 1
    assert commands[0][2:5] == ["serve", "--ssh-host", "test-vps"]
    assert commands[0][-1] == "--no-auto-update"
    assert coordinator.main(["start", "--ssh-host", "test-vps"]) == 1
    assert "--no-auto-update" not in commands[1]
