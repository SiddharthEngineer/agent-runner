"""Tests for qc.py: the loop state and CLI, and unattended staging with stub `make`, `git` and `curl` on PATH."""

import fcntl
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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


TOML = """
[repo]
name = "engineerfamily"
github = "o/engineerfamily"
base = "main"
merge = "squash"
[validate]
fast = "v"
full = "v --full"
[gate]
high_risk = ["x"]
doc_or_test = ["*.md"]
[preprod]
deploy = "make preprod-deploy ref={branch}"
[[preprod.health]]
url = "https://preprod.example.test/healthz"
[qc]
seed = "echo seed {member} >> \\"$STUB_LOG\\""
"""

# Each stub logs its call to $STUB_LOG. `git` answers the clone's fetch/show/ls-remote/log (tags from $STUB_TAGS/<dir>)
# and the /srv checkouts' HEAD. `gh` logs `gh <cmd> <sub>` and keeps each call's full arguments in $STUB_GH.
STUBS = {
    "make": """#!/usr/bin/env bash
echo "make $*" >> "$STUB_LOG"
case " $* " in *" ${MAKE_FAIL:-none} "*) exit 1 ;; esac
""",
    "git": """#!/usr/bin/env bash
dir=.
[ "$1" = -C ] && { dir=$2; shift 2; }
echo "git $*" >> "$STUB_LOG"
case $1 in
    fetch) ;;
    rev-parse) if [ "$2" = --abbrev-ref ]; then echo origin/main; else echo "sha-$(basename "$dir")"; fi ;;
    show) case $2 in
              *:components.toml) [ -n "${STUB_COMPONENTS:-}" ] && cat "$STUB_COMPONENTS" || exit 1 ;;
              *) cat "$STUB_TOML" ;;
          esac ;;
    ls-remote) tags=$STUB_TAGS/$(basename "$dir"); last=${!#}
               if [ "$2" = --exit-code ]; then grep -qx "${last#refs/tags/}" "$tags" 2>/dev/null
               elif [ -f "$tags" ]; then sed 's|^|0000\trefs/tags/|' "$tags"; fi ;;
    log) printf 'Fix the join page (#12)\nchore without a PR\n' ;;
    *) exit 1 ;;
esac
""",
    "gh": """#!/usr/bin/env bash
echo "gh $1 $2" >> "$STUB_LOG"
printf '%s\\0' "$@" >> "$STUB_GH"; printf '\\036' >> "$STUB_GH"  # one record per call: bodies span lines
[ "$1 $2" = "${GH_FAIL:-none}" ] && exit 1
case "$1 $2" in
    "issue create") n=$(( $(cat "$STUB_N" 2>/dev/null || echo 40) + 1 )); echo $n > "$STUB_N"
                    echo "https://github.com/o/inbox/issues/$n" ;;
    "issue view") cat "$STUB_ISSUE" ;;
esac
""",
    "curl": """#!/usr/bin/env bash
echo "curl ${!#}" >> "$STUB_LOG"
printf 'ok\\n%s' "${CURL_CODE:-200}"
""",
}


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A temp HOME with repos/engineerfamily.env, the stubs first on PATH, and an open loop. Returns the stub log."""
    home = tmp_path / "home"
    clone = tmp_path / "engineerfamily"
    clone.mkdir()
    repos = home / ".config" / "agent-runner" / "repos"
    repos.mkdir(parents=True)
    (repos / "engineerfamily.env").write_text(f"AGENT_REPO={clone}\nQC_SEED_MEMBER=dev@example.test\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "runner.toml").write_text(TOML)
    log = tmp_path / "stub.log"
    log.touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("STUB_TOML", str(tmp_path / "runner.toml"))
    tags = tmp_path / "tags"
    tags.mkdir()
    (tags / "engineerfamily").write_text("v1.7.5\nv1.7.6\n")
    monkeypatch.setenv("STUB_TAGS", str(tags))
    monkeypatch.setenv("STUB_GH", str(tmp_path / "gh.calls"))
    monkeypatch.setenv("STUB_N", str(tmp_path / "gh.n"))
    monkeypatch.setenv("STUB_ISSUE", str(tmp_path / "issue.json"))
    monkeypatch.setenv("AGENT_INBOX_REPO", "o/inbox")
    monkeypatch.setenv("AGENT_INBOX_TRUSTED_AUTHORS", "owner")
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    components = tmp_path / "default-components.toml"
    components.write_text("")
    monkeypatch.setenv("STUB_COMPONENTS", str(components))
    monkeypatch.setattr(qc, "HEALTH_DELAY", 0)
    assert qc.main(["open", "--repo", "engineerfamily"]) == 0
    return log


def calls(log: Path) -> list[str]:
    return [line for line in log.read_text().splitlines() if not line.startswith("git ")]


def test_stage_runs_deploy_seed_health_in_order(site, tmp_path, capsys):
    assert qc.main(["stage", "v1.7.6"]) == 0
    assert calls(site) == [
        f"make -C {tmp_path / 'engineerfamily'} preprod-deploy ref=v1.7.6 pinned=1",
        "seed dev@example.test",
        "curl https://preprod.example.test/healthz",
    ]
    batch = status(capsys)["batch"]
    assert batch["tag"] == "v1.7.6" and batch["issue"] is None
    assert batch["commits"] == {n: f"sha-{n}-preprod" for n in qc.CHECKOUTS}
    expires = datetime.fromisoformat(batch["expires"].replace("Z", "+00:00"))
    assert abs(expires - datetime.now(timezone.utc) - timedelta(minutes=120)) < timedelta(minutes=1)
    assert "dev@example.test" not in (tmp_path / "state" / "runs.log").read_text()
    assert qc.main(["stage", "v1.7.6"]) == 1  # one batch at a time


def test_stage_refuses_bad_or_unknown_tags(site):
    assert qc.main(["stage", "main"]) == 2
    assert qc.main(["stage", "v9.9.9"]) == 1
    assert calls(site) == []


@pytest.mark.parametrize("fail", [False, True])
def test_seed_output_reaches_no_log(site, tmp_path, capsys, fail):
    """make echoes the expanded member and the seed script can print it: neither stream may reach a log."""
    member = "synthetic.member@example.invalid"
    (tmp_path / "home" / ".config" / "agent-runner" / "repos" / "engineerfamily.env").write_text(
        f"AGENT_REPO={tmp_path / 'engineerfamily'}\nQC_SEED_MEMBER={member}\n")
    seed = "echo seed member={member}; echo seed member={member} >&2" + ("; exit 3" if fail else "")
    old = TOML.split("seed = ", 1)[1].splitlines()[0]
    (tmp_path / "runner.toml").write_text(TOML.replace(old, f'"{seed}"'))
    assert qc.main(["stage", "v1.7.6"]) == (1 if fail else 0)
    out = capsys.readouterr()
    logs = [tmp_path / "state" / "runs.log", tmp_path / "state" / "qc" / "stage.log"]
    for text in [out.out, out.err, *(f.read_text() for f in logs if f.exists())]:
        assert member not in text and "seed member" not in text
    if fail:
        assert "failed at seed: exit non-zero (seed output is discarded)" in logs[0].read_text()


def test_stage_needs_seed_member(site, tmp_path):
    (tmp_path / "home" / ".config" / "agent-runner" / "repos" / "engineerfamily.env").write_text(
        f"AGENT_REPO={tmp_path / 'engineerfamily'}\n")
    assert qc.main(["stage", "v1.7.6"]) == 1
    assert calls(site) == []


def test_failing_health_tears_down(site, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CURL_CODE", "502")
    assert qc.main(["stage", "v1.7.6"]) == 1
    made = [c for c in calls(site) if c.startswith("make")]
    assert made[-1].endswith("preprod-down") and calls(site).count("curl https://preprod.example.test/healthz") == 6
    assert status(capsys)["batch"] is None
    assert "failed at health" in (tmp_path / "state" / "runs.log").read_text()


def test_failing_deploy_tears_down(site, monkeypatch):
    monkeypatch.setenv("MAKE_FAIL", "preprod-deploy")
    assert qc.main(["stage", "v1.7.6"]) == 1
    assert calls(site)[-1].endswith("preprod-down") and not any(c.startswith("seed") for c in calls(site))


def test_held_lock_exits_4(site, tmp_path):
    fd = os.open(tmp_path / "state" / "browser-qc.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert qc.main(["stage", "v1.7.6"]) == 4
    finally:
        os.close(fd)
    assert calls(site) == []


def test_teardown_clears_batch(site, capsys):
    assert qc.main(["stage", "v1.7.6"]) == 0
    assert qc.main(["teardown", "--why", "round done"]) == 0
    assert calls(site)[-1].endswith("preprod-down")
    assert status(capsys)["batch"] is None
    assert qc.main(["teardown"]) == 0  # nothing staged: no preprod-down
    assert sum(c.endswith("preprod-down") for c in calls(site)) == 1


def test_failed_teardown_keeps_batch(site, monkeypatch, capsys):
    assert qc.main(["stage", "v1.7.6"]) == 0
    monkeypatch.setenv("MAKE_FAIL", "preprod-down")
    assert qc.main(["close"]) == 1
    loop = status(capsys)
    assert loop["batch"]["tag"] == "v1.7.6" and loop["closed"] is None


def test_cli_open_stage_status_close(site, tmp_path):
    """The plan's Validation run, through the agent-runner CLI."""
    qc.main(["close"])
    cli = [str(ROOT / "agent-runner"), "qc"]
    run = lambda *a: subprocess.run([*cli, *a], capture_output=True, text=True)  # noqa: E731
    assert run("open", "--repo", "engineerfamily", "--rounds", "3").returncode == 0
    assert run("stage", "v1.7.6").returncode == 0
    loop = json.loads(run("status", "--json").stdout)
    assert loop["round"] == 0 and loop["batch"]["commits"]["engineerfamily"] == "sha-engineerfamily-preprod"
    assert run("close").returncode == 0
    assert calls(site)[-1].endswith("preprod-down")


def test_interactive_session_refuses_while_staged(site, tmp_path):
    assert qc.main(["stage", "v1.7.6"]) == 0
    # The script finds the site at ../../engineerfamily and wants a terminal on stdin; `script` gives it one.
    copy = tmp_path / "agent-runner" / "scripts" / "browser-qc-session.sh"
    copy.parent.mkdir(parents=True)
    copy.write_text((ROOT / "scripts" / "browser-qc-session.sh").read_text())
    copy.chmod(0o755)
    out = subprocess.run(["script", "-qec", f"{copy} v1.7.6", "/dev/null"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert out.returncode == 1 and "staged on preprod" in out.stdout
    assert sum(c.startswith("make") for c in calls(site)) == 1


# --- tick (plan qc-loop-2-rounds) ---

def reopen(rounds: int) -> None:
    assert qc.main(["close"]) == 0
    assert qc.main(["open", "--repo", "engineerfamily", "--rounds", str(rounds)]) == 0


def gh_calls(tmp_path) -> list[list[str]]:
    path = tmp_path / "gh.calls"
    return [call.split("\0")[:-1] for call in path.read_text().split("\x1e")[:-1]] if path.exists() else []


def created(tmp_path, label: str) -> list[list[str]]:
    return [c for c in gh_calls(tmp_path) if c[:2] == ["issue", "create"] and label in c]


def arg(call: list[str], flag: str) -> str:
    return call[call.index(flag) + 1]


def report(tmp_path, verdict: str | None, author: str = "owner", state: str = "CLOSED", findings: str = "") -> None:
    comments = []
    if verdict is not None:
        loop = json.loads((tmp_path / "state" / "qc" / "loop.json").read_text())
        batch = loop["batch"]
        body = (f"## Browser QC: {batch['tag']} (round {batch['round']} of {loop['rounds']})\n**Verdict:** {verdict}\n**Batch:** …\n\n"
                f"**Findings:** {findings}\n**Left for you:** nothing")
        comments.append({"author": {"login": author}, "body": body})
    (tmp_path / "issue.json").write_text(json.dumps({"state": state, "comments": comments}))


def tick() -> int:
    return qc.main(["tick"])


def made(site) -> list[str]:
    return [c for c in calls(site) if c.startswith("make")]


def test_tick_without_open_loop_does_nothing(site, tmp_path):
    assert qc.main(["close"]) == 0
    site.write_text("")
    assert tick() == 0
    assert calls(site) == []
    (tmp_path / "state" / "qc" / "loop.json").unlink()
    assert tick() == 0 and calls(site) == []


def test_tick_rounds_changes_then_approve(site, tmp_path, capsys):
    """The plan's Validation run: two rounds, `changes` then `approve`, one notice at the end."""
    reopen(2)
    assert tick() == 0
    loop = status(capsys)
    assert loop["round"] == 1 and loop["batch"]["tag"] == "v1.7.6"
    assert made(site) == [f"make -C {tmp_path / 'engineerfamily'} preprod-deploy ref=v1.7.6 pinned=1"]
    [ready] = created(tmp_path, "qc-ready")
    body = arg(ready, "--body")
    assert "v1.7.6" in arg(ready, "--title") and "round 1 of 2" in body
    assert "sha-Strelitzia-preprod" in body and "Fix the join page (#12)" in body and "chore without a PR" in body
    assert loop["batch"]["expires"] in body and "engineerfamily-browser-qc/SKILL.md" in body
    assert "preprod.example.test" not in body and "dev@example.test" not in body
    assert loop["batch"]["issue"] == "https://github.com/o/inbox/issues/41"

    report(tmp_path, None, state="OPEN")
    assert tick() == 0  # QC still running
    assert len(made(site)) == 1

    report(tmp_path, "changes", findings="join button 403, /join, blocks release, app/join.py")
    assert tick() == 0
    loop = status(capsys)
    assert made(site)[-1].endswith("preprod-down") and loop["batch"] is None and loop["closed"] is None
    assert loop["history"][0]["verdict"] == "changes" and "join button 403" in loop["history"][0]["findings"]

    assert tick() == 0  # no newer tag: wait
    assert len(made(site)) == 2 and status(capsys)["round"] == 1

    (tmp_path / "tags" / "engineerfamily").write_text("v1.7.5\nv1.7.6\nv1.7.7\n")
    assert tick() == 0
    loop = status(capsys)
    assert loop["round"] == 2 and loop["batch"]["tag"] == "v1.7.7"
    assert "round 2 of 2" in arg(created(tmp_path, "qc-ready")[-1], "--body")

    report(tmp_path, "approve")
    assert tick() == 0
    loop = status(capsys)
    assert loop["closed"]["why"] == "v1.7.7 approved"
    assert [h["verdict"] for h in loop["history"]] == ["changes", "approve"]
    [notice] = created(tmp_path, "agent-notice")
    assert "make prod-release v=v1.7.7" in arg(notice, "--body")
    assert tick() == 0 and len(made(site)) == 4  # closed: nothing more


def test_last_round_closes_with_findings(site, tmp_path, capsys):
    reopen(1)
    assert tick() == 0
    report(tmp_path, "changes", findings="join button 403, /join, blocks release")
    assert tick() == 0
    loop = status(capsys)
    assert loop["closed"]["why"].startswith("last round") and loop["batch"] is None
    [notice] = created(tmp_path, "agent-notice")
    assert "join button 403" in arg(notice, "--body") and "changes" in arg(notice, "--title")


def test_closed_without_trusted_report_is_blocked(site, tmp_path, capsys):
    reopen(2)
    assert tick() == 0
    report(tmp_path, "approve", author="stranger")
    assert tick() == 0
    loop = status(capsys)
    assert loop["history"][0]["verdict"] == "blocked" and loop["closed"] is None
    assert created(tmp_path, "agent-notice") == []


def test_expired_batch_tears_down_and_closes(site, tmp_path, monkeypatch, capsys):
    reopen(2)
    assert tick() == 0
    report(tmp_path, None, state="OPEN")
    later = datetime.now(timezone.utc) + timedelta(hours=3)
    monkeypatch.setattr(qc, "now", lambda: later)
    assert tick() == 0
    loop = status(capsys)
    assert made(site)[-1].endswith("preprod-down") and loop["history"][0]["verdict"] == "expired"
    assert loop["closed"]["why"] == "v1.7.6 expired"
    assert any(c[:2] == ["issue", "close"] and "41" in c for c in gh_calls(tmp_path))
    assert len(created(tmp_path, "agent-notice")) == 1


def test_in_flight_work_waits(site, tmp_path, monkeypatch, capsys):
    components = tmp_path / "components.toml"
    components.write_text('[wishlists]\nrepo = "o/xmas-gifts"\ntag = "v0.2.11"\n')
    monkeypatch.setenv("STUB_COMPONENTS", str(components))
    queue = {"paused_until": None, "items": {"xmas-gifts/fix": {"repo": "xmas-gifts", "status": "awaiting-review"},
                                             "wordle/x": {"repo": "wordle", "status": "running"}}}
    (tmp_path / "state" / "queue.json").write_text(json.dumps(queue))
    assert tick() == 0
    assert made(site) == [] and status(capsys)["round"] == 0
    queue["items"]["xmas-gifts/fix"]["status"] = "done"
    (tmp_path / "state" / "queue.json").write_text(json.dumps(queue))
    assert tick() == 0  # a repo outside the loop doesn't hold it up
    assert status(capsys)["round"] == 1


def test_blocked_staging_notifies_once_and_keeps_rounds(site, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CURL_CODE", "502")
    assert tick() == 1
    assert tick() == 1
    loop = status(capsys)
    assert loop["round"] == 0 and loop["batch"] is None and loop["stage_failed"] == "v1.7.6"
    [notice] = created(tmp_path, "agent-notice")
    assert "staging v1.7.6 failed" in arg(notice, "--title")
    monkeypatch.setenv("CURL_CODE", "200")
    assert tick() == 0
    loop = status(capsys)
    assert loop["round"] == 1 and "stage_failed" not in loop and len(created(tmp_path, "qc-ready")) == 1


def test_held_lock_blocks_without_a_round(site, tmp_path, capsys):
    fd = os.open(tmp_path / "state" / "browser-qc.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert tick() == 4
    finally:
        os.close(fd)
    assert made(site) == [] and status(capsys)["round"] == 0
    assert len(created(tmp_path, "agent-notice")) == 1


def test_newer_child_tag_waits_for_a_new_site_pin(site, tmp_path, monkeypatch, capsys):
    components = tmp_path / "components.toml"
    components.write_text('[strelitzia]\nrepo = "o/Strelitzia"\ntag = "v1.2.11"\n')
    monkeypatch.setenv("STUB_COMPONENTS", str(components))
    clone = tmp_path / "strelitzia"
    clone.mkdir()
    (tmp_path / "home" / ".config" / "agent-runner" / "repos" / "strelitzia.env").write_text(f"AGENT_REPO={clone}\n")
    (tmp_path / "tags" / "strelitzia").write_text("v1.2.12\n")
    reopen(3)
    assert tick() == 0
    report(tmp_path, "changes")
    assert tick() == 0
    assert tick() == 0  # nothing newer
    assert status(capsys)["round"] == 1
    (tmp_path / "tags" / "strelitzia").write_text("v1.2.12\nv1.2.13\n")
    assert tick() == 0
    loop = status(capsys)
    assert loop["round"] == 1 and loop["batch"] is None
    (tmp_path / "tags" / "engineerfamily").write_text("v1.7.6\nv1.7.7\n")
    components.write_text('[strelitzia]\nrepo = "o/Strelitzia"\ntag = "v1.2.13"\n')
    assert tick() == 0
    loop = status(capsys)
    assert loop["round"] == 2 and loop["batch"]["tag"] == "v1.7.7"
    assert loop["batch"]["children"] == {"strelitzia": "v1.2.13"}
    assert "strelitzia: Fix the join page (#12)" in arg(created(tmp_path, "qc-ready")[-1], "--body")


def test_failed_issue_is_opened_next_tick(site, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GH_FAIL", "issue create")
    assert tick() == 1
    loop = status(capsys)
    assert loop["round"] == 1 and loop["batch"]["issue"] is None
    monkeypatch.delenv("GH_FAIL")
    assert tick() == 0
    assert status(capsys)["batch"]["issue"].endswith("/41") and len(made(site)) == 1


def test_expire_ignores_a_live_batch_and_never_stages(site, tmp_path, monkeypatch, capsys):
    """`qc expire` (the VPS timer during desktop dispatch) only tears down a batch past its expiry."""
    monkeypatch.setattr(qc, "cmd_tick", lambda: pytest.fail("expire must not tick"))
    assert qc.cmd_expire() == 0
