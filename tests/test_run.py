"""Tests for run.sh (the manager) across repos. The runner is copied to a temp dir with health.py, inbox.py and
preprod.sh stubbed; claude, gh and docker are stubs on PATH. Never the real state, config or GitHub."""

import json
import os
from datetime import datetime, timezone
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

TOML = """
[repo]
name = "{name}"
github = "o/{name}"
base = "{base}"
merge = "{merge}"
[validate]
fast = "true"
full = "test ! -f .broken"
[gate]
high_risk = ["danger/*"]
doc_or_test = ["*.md", "agents/*"]
{preprod}"""

STUB_LOGGER = "#!/usr/bin/env bash\nargs=\"$*\"\necho \"{name} ${{args//$'\\n'/ }}\" >> \"$STUB_LOG\"\n{extra}"


PY_STUB = """import os, sys
open(os.environ["STUB_LOG"], "a").write("{name} " + " ".join(a.replace("\\n", " ") for a in sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("{exit_env}", "0")))
"""


def write_stub(path: Path, name: str, extra: str = "") -> None:
    path.write_text(STUB_LOGGER.format(name=name, extra=extra))
    path.chmod(0o755)


def write_py_stub(path: Path, name: str, exit_env: str = "STUB_NO_EXIT") -> None:
    """A stub for a script run as `python3 <path>`: logs its argv, exits with $exit_env (default 0)."""
    path.write_text(PY_STUB.format(name=name, exit_env=exit_env))


@pytest.fixture
def runner(tmp_path):
    home, state, log = tmp_path / "home", tmp_path / "state", tmp_path / "stub.log"
    home.mkdir()
    code = tmp_path / "runner"
    shutil.copytree(ROOT, code, ignore=shutil.ignore_patterns(".git", "tests", "agents", "__pycache__", ".pytest_cache"))
    write_py_stub(code / "inbox.py", "inbox")
    stub = (code / "inbox.py").read_text()  # `notify` prints the new issue's URL, as inbox.py does
    (code / "inbox.py").write_text(stub.replace("sys.exit(", 'sys.argv[1] == "notify" and print("https://github.com/o/inbox/issues/5")\nsys.exit('))
    write_stub(code / "preprod.sh", "preprod", '[ "$1" = release ] && exit "${STUB_RELEASE_EXIT:-0}"\nexit 0\n')
    write_py_stub(code / "health.py", "health", "STUB_HEALTH_EXIT")
    # versions.py: the real functions (prstatus.py imports them), but running it only logs and exits $STUB_VERSIONS_EXIT.
    real = (code / "versions.py").read_text()
    main = 'if __name__ == "__main__":\n    sys.exit(main(sys.argv[1:]))\n'
    assert real.endswith(main)
    (code / "versions.py").write_text(real.removesuffix(main) + 'if __name__ == "__main__":\n'
                                      + "".join("    " + line + "\n" for line in
                                                PY_STUB.format(name="versions", exit_env="STUB_VERSIONS_EXIT").splitlines()))
    bin_dir = home / ".local/bin"  # run.sh resets PATH, with $HOME/.local/bin first
    bin_dir.mkdir(parents=True)
    # claude: writes $STUB_RESULT (default ready, PR 9) to the result file (or with $STUB_LIMIT, prints a usage-limit
    # message instead) and prints a result line (session id, turns, tokens, cost); the resolver writes $STUB_RESOLVE.
    write_stub(bin_dir / "claude", "claude",
               'if [[ "$*" == *", preprod stage"* ]]; then\n'
               '  ls "$(dirname "$(echo "$*" | grep -o -- "--mcp-config [^ ]*" | cut -d" " -f2)")" >> "$STUB_LOG.mcpdir"\n'
               '  echo "${PREPROD_NETRC:-}" >> "$STUB_LOG.netrc"\n'
               '  cat "$(echo "$*" | grep -o -- "--settings [^ ]*" | cut -d" " -f2)" >> "$STUB_LOG.settings"\n'
               '  [ -n "${STUB_PREPROD:-}" ] && printf "%s" "$STUB_PREPROD" > "$AGENT_RESULT_FILE"\n'
               'elif [[ "$*" == *"You are the validator"* ]]; then\n'
               '  [ -n "${STUB_REVIEW:-}" ] && printf "%s" "$STUB_REVIEW" > "$AGENT_RESULT_FILE"\n'
               'elif [[ "$*" == *"You are the resolver"* ]]; then\n'
               '  echo "$*" >> "$STUB_LOG.resolve"\n'
               '  [ -n "${STUB_RESOLVE_LIMIT:-}" ] && echo "Claude usage limit reached"\n'
               '  [ -n "${STUB_RESOLVE:-}" ] && printf "%s" "$STUB_RESOLVE" > "$AGENT_RESULT_FILE"\n'
               '  [ -n "${STUB_RESOLVE_BREAK:-}" ] && touch .broken\n'
               'else\n'
               '  git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1 && echo merging >> "$STUB_LOG.merge"\n'
               '  ready=\'{"status": "ready", "pr": 9}\'\n'
               '  if [ -n "${STUB_LIMIT:-}" ]; then echo "Claude usage limit reached"\n'
               '  else printf "%s" "${STUB_RESULT:-$ready}" > "$AGENT_RESULT_FILE"; fi\n'
               'fi\n'
               'echo \'{"type": "result", "session_id": "s1", "num_turns": 12, "total_cost_usd": 1.234, "usage": {"input_tokens": 5,'
               ' "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80, "output_tokens": 40}}\'\n')
    # GitHub reports the exact PR head from the fixture repo; commit CI can pass, fail, be missing, or deny access.
    write_stub(bin_dir / "gh", "gh",
               'if [[ "$*" == "api graphql"* ]]; then\n'
               '  [ "${STUB_CHECKS:-}" = red ] && { printf "FAILURE\\t1\\n"; exit 0; }\n'
               '  [ "${STUB_CHECKS:-}" = none ] && exit 0\n'
               '  [ "${STUB_CHECKS:-}" = denied ] && { echo "Resource not accessible"; exit 1; }\n'
               '  printf "SUCCESS\\t1\\n"\n'
               '  [ -n "${STUB_MOVE_AFTER_CI:-}" ] && touch "$STUB_LOG.moved"\n'
               'elif [[ "$*" == "pr view"*mergeable* ]]; then\n'
               '  n=$(( $(cat "$STUB_LOG.mergeable" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STUB_LOG.mergeable"\n'
               '  set -- ${STUB_MERGEABLE:-MERGEABLE}; [ "$n" -gt $# ] && n=$#; echo "${!n}"\n'
               'elif [[ "$*" == "pr view"*headRefOid* ]]; then\n'
               '  for arg in "$@"; do [[ "$arg" == o/* ]] && name=${arg#o/}; done\n'
               '  origin="$HOME/../$name.git"\n'
               '  sha=$(git -C "$origin" rev-parse --verify refs/heads/agent/x 2>/dev/null || git -C "$origin" rev-parse refs/pull/9/head)\n'
               '  sha=${STUB_HEAD-$sha}\n'
               '  [ ! -f "$STUB_LOG.moved" ] || sha=0000000000000000000000000000000000000000\n'
               '  if [[ "$*" == *isCrossRepository* ]]; then\n'
               '    base=$(git -C "$origin" symbolic-ref --short HEAD)\n'
               '    printf "%s\\tagent/x\\t%s\\t%s\\n" "$sha" "$base" "${STUB_FORK:-false}"\n'
               '  else echo "$sha"; fi\n'
               'elif [[ "$*" == "pr view"*headRefName* ]]; then\n'
               '  echo agent/x\n'
               'elif [[ "$*" == "pr view"*state,comments* ]]; then\n'
               '  printf \'{"state": "OPEN", "comments": %s}\\n\' "${STUB_COMMENTS:-[]}"\n'
               'elif [[ "$*" == "pr merge"* ]]; then\n'
               '  exit "${STUB_MERGE_EXIT:-0}"\n'
               'elif [[ "$*" == "pr view"*body,state* ]]; then\n'
               '  echo \'{"body": "## Human test steps\\n1. a\\n2. b\\n", "state": "OPEN"}\'\n'
               'elif [[ "$*" == "pr view"*viewerDidAuthor* ]]; then\n'
               '  echo https://github.com/o/x/pull/9#issuecomment-1\n'
               'elif [[ "$*" == "pr edit"*--body-file* ]]; then\n'
               '  cat "${@: -1}" >> "$STUB_LOG.body"\n'
               'elif [[ "$*" == "pr view"*state* ]]; then\n'
               '  echo "${STUB_PR_STATE:-OPEN}"\n'
               'elif [[ "$*" == "run list"* ]]; then\n'
               '  for id in ${STUB_RUNS:-}; do echo "$id"; done\n'
               'elif [[ "$*" == "run watch"* ]]; then\n'
               '  for id in ${STUB_RUNS_RED:-}; do [ "$3" = "$id" ] && exit 1; done\n'
               'fi\n'
               'exit 0\n')
    write_stub(bin_dir / "docker", "docker")

    def git(*args) -> str:
        return subprocess.run(["git", *map(str, args)], check=True, capture_output=True, text=True).stdout.strip()

    def register(name: str, base: str = "main", merge: str = "merge", deploy: str | None = "true",
                 plan: str | None = "low", mcp: bool = False, release: bool = False, intake: bool = False,
                 plans: dict[str, str] | None = None) -> None:
        origin, clone = tmp_path / f"{name}.git", tmp_path / f"{name}-clone"
        work = tmp_path / f"{name}-work"
        git("init", "-q", "-b", base, work)
        (work / "agents/plans").mkdir(parents=True)
        health = 'health = [{ url = "https://preprod.example/", status = 200 }]\n'
        preprod = f'[preprod]\ndeploy = "{deploy}"\n{health}' if deploy else ""
        (work / "agents/runner.toml").write_text(TOML.format(name=name, base=base, merge=merge, preprod=preprod)
                                                 + ("[release]\n" if release else "")
                                                 + ("[intake]\nenabled = true\n" if intake else ""))
        if plan:
            (work / "agents/plans/x.md").write_text(f"# Plan: x\n**Risk:** {plan}\n")
        for slug, text in (plans or {}).items():
            (work / f"agents/plans/{slug}.md").write_text(text)
        (work / "README.md").write_text("x\n")
        if mcp:
            (work / "agents/mcp.json").write_text('{"mcpServers": {}}\n')
        git("-C", work, "add", "-A")
        git("-C", work, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
        git("clone", "-q", "--bare", work, origin)
        git("-C", origin, "update-ref", "refs/pull/9/head", "HEAD")  # PR #9's head, for the validator's checkout
        git("clone", "-q", origin, clone)
        repos = home / ".config/agent-runner/repos"
        repos.mkdir(parents=True, exist_ok=True)
        (repos / f"{name}.env").write_text(f"AGENT_REPO={clone}\n")

    def queue(*args) -> subprocess.CompletedProcess:
        return subprocess.run(["python3", code / "buildqueue.py", *args], env=env(), capture_output=True, text=True)

    def env(**extra) -> dict:
        e = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "STRELITZIA_", "PREPROD_"))}
        e["AGENT_CI_WAIT"] = "0"
        e["AGENT_LEGACY_PREPROD"] = "1"
        e.update(HOME=str(home), AGENT_RUNNER_STATE=str(state), STUB_LOG=str(log), AGENT_MAX_SESSION_USAGE="0",
                 AGENT_INBOX_REPO="o/inbox", AGENT_MERGEABLE_POLL="0", AGENT_CI_SETTLE="0",
                 GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e", PATH=f"{bin_dir}:{os.environ['PATH']}", **extra)
        return e

    def run(**extra) -> subprocess.CompletedProcess:
        out = subprocess.run(["bash", code / "run.sh"], env=env(**extra), capture_output=True, text=True,
                             cwd=tmp_path)
        run.out = out
        return out

    def pr_branch(name: str, conflict: bool) -> None:
        """PR #9's branch agent/x on origin edits README.md; then main edits README.md too (conflict) or another file."""
        origin, work = tmp_path / f"{name}.git", tmp_path / f"{name}-work"
        commit = ["-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam"]
        git("-C", work, "checkout", "-qb", "agent/x")
        (work / "README.md").write_text("pr\n")
        git("-C", work, *commit, "pr")
        git("-C", work, "checkout", "-q", "main")
        if conflict:
            (work / "README.md").write_text("main\n")
        else:
            (work / "agents/plans/x.md").write_text("# Plan: x\n**Risk:** low\nmore\n")
        git("-C", work, *commit, "main moves on")
        git("-C", work, "push", "-q", origin, "agent/x", "main")
        git("-C", origin, "update-ref", "refs/pull/9/head", "refs/heads/agent/x")

    run.register, run.queue, run.pr_branch, run.git = register, queue, pr_branch, git
    run.calls = lambda: log.read_text().splitlines() if log.exists() else []
    run.runs_log = lambda: (state / "runs.log").read_text() if (state / "runs.log").exists() else ""
    def head(name):
        origin = tmp_path / f"{name}.git"
        try:
            return git("-C", origin, "rev-parse", "--verify", "refs/heads/agent/x")
        except subprocess.CalledProcessError:
            return git("-C", origin, "rev-parse", "refs/pull/9/head")

    run.head = head
    run.status = lambda key: queue("get", key, "status").stdout.strip()
    run.state, run.code = state, code
    return run


def claude_calls(run):
    return [c for c in run.calls() if c.startswith("claude ")]


def test_dry_run_logs_and_stops(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(AGENT_DRY_RUN="1")
    log = runner.runs_log()
    assert f"would run claude for engineerfamily/x in {runner.state}/worktrees/engineerfamily/x" in log
    assert claude_calls(runner) == [] and not any(c.startswith(("gh ", "inbox poll", "preprod", "versions"))
                                                  for c in runner.calls())
    assert "would poll the inbox, sync versions and tick preprod" in log
    assert "dry run: would tick the QC loop" in log
    assert runner.status("engineerfamily/x") == "queued"
    assert not (runner.state / "worktrees/engineerfamily/x").exists()


def test_dry_run_nothing_due(runner):
    runner(AGENT_DRY_RUN="1")
    assert "dry run: nothing due" in runner.runs_log()


def test_unreadable_queue_is_logged_not_nothing_due(runner):
    runner.state.mkdir(parents=True, exist_ok=True)
    item = {"plan": "agents/plans/x.md", "status": "queued", "not_before": "2026-10-01T00:00:00+00:00", "attempts": 0, "notes": []}
    (runner.state / "queue.json").write_text(json.dumps({"paused_until": None, "items": {"x": item}}))
    out = runner(AGENT_DRY_RUN="1")
    assert out.returncode == 1 and "migrate first" in out.stderr
    log = runner.runs_log()
    assert "queue unreadable, no runs" in log and "nothing due" not in log


QUEUED_PLAN = ("# Plan: p\n**Status:** ❌ Not started\n**Risk:** low\n**Queue:** yes\n\n## Tasks\n"
               "### Task 1: t\n**Runs:** unattended\n**Files:** README.md (modify)\n**Status:** ❌\n")


def test_tick_queues_an_opted_in_plan(runner):
    runner.register("engineerfamily", intake=True, plans={"p": QUEUED_PLAN})
    runner()
    assert "intake: queued engineerfamily/p" in runner.runs_log()
    items = json.loads((runner.state / "queue.json").read_text())["items"]
    assert items["engineerfamily/p"]["source"] == "intake"


def test_dry_run_tick_logs_intake_and_writes_nothing(runner):
    runner.register("engineerfamily", intake=True, plans={"p": QUEUED_PLAN})
    runner(AGENT_DRY_RUN="1")
    assert "intake: queued engineerfamily/p" in runner.runs_log()
    assert not (runner.state / "queue.json").exists()


def test_tick_without_intake_queues_nothing(runner):
    runner.register("engineerfamily", plans={"p": QUEUED_PLAN})
    runner()
    assert "intake:" not in runner.runs_log() and runner.status("engineerfamily/p") == ""


def test_plan_missing_on_base_blocks(runner):
    runner.register("engineerfamily", plan=None)
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    assert runner.status("engineerfamily/x") == "blocked"
    assert "agents/plans/x.md is not on origin/main" in runner.runs_log()
    assert claude_calls(runner) == []


def test_prod_command_in_config_blocks(runner):
    runner.register("engineerfamily", deploy="make deploy-prod")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    assert runner.status("engineerfamily/x") == "blocked"
    assert claude_calls(runner) == []
    assert any(c.startswith("inbox notify") and "runner.toml refused" in c for c in runner.calls())


def test_low_engineerfamily_merges_with_merge_commit(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    calls = runner.calls()
    assert f"gh pr merge 9 --repo o/engineerfamily --merge --delete-branch --match-head-commit {runner.head('engineerfamily')}" in calls, calls
    [claude] = claude_calls(runner)
    assert "/implement agents/plans/x.md --unattended" in claude
    assert runner.status("engineerfamily/x") == "done"
    assert not (runner.state / "worktrees/engineerfamily/x").exists()


def test_operator_qc_sends_low_tier_pr_to_review(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(AGENT_LEGACY_PREPROD="")
    assert runner.status("engineerfamily/x") == "awaiting-review"
    assert not any(c.startswith(("preprod ", "gh pr merge ")) for c in runner.calls())


def test_runner_creates_private_logs_and_configs(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    files = [runner.state / "runs.log", runner.state / "configs/engineerfamily.toml",
             *list((runner.state / "logs").glob("*.log"))]
    assert len(files) == 3
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in files)


def test_merge_without_a_readable_head_is_refused(runner):
    """Fail closed: no head SHA to pin the merge to, no merge."""
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(STUB_HEAD="")
    assert not any(c.startswith("gh pr merge") for c in runner.calls())
    assert "PR does not match the validated branch, base or commit" in runner.queue("get", "engineerfamily/x", "last_result").stdout
    assert runner.status("engineerfamily/x") != "done"


def test_changed_pr_after_commit_ci_is_not_merged(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(STUB_MOVE_AFTER_CI="1")
    assert any("sha=" + runner.head("engineerfamily") in c for c in runner.calls() if c.startswith("gh api graphql"))
    assert not any(c.startswith("gh pr merge") for c in runner.calls())
    assert runner.status("engineerfamily/x") == "awaiting-review"


def test_unrecognized_gate_result_cannot_merge(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    (runner.code / "gate.py").write_text("print('{\"tier\": \"unexpected\"}')\n")
    runner(AGENT_RESOLVE="0")
    assert runner.status("engineerfamily/x") == "blocked"
    assert not any(c.startswith("gh pr merge") for c in runner.calls())


def test_runner_rejects_a_fork_even_when_the_sha_matches(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(STUB_FORK="true")
    assert not any(c.startswith("gh pr merge") for c in runner.calls())


@pytest.mark.parametrize("env, why", [
    ({"STUB_CHECKS": "red"}, "CI is red or timed out"),
    ({"STUB_CHECKS": "none"}, "no CI checks on this repo"),
    ({"STUB_MERGE_EXIT": "1"}, "gh pr merge failed"),
])
def test_low_not_merged_blocks_with_notice(runner, env, why):
    runner.register("agent-runner", merge="squash", deploy=None)  # no [preprod], like agent-runner itself
    runner.queue("add", "x", "--repo", "agent-runner")
    runner(AGENT_RESOLVE="0", **env)
    calls = runner.calls()
    assert runner.status("agent-runner/x") == "blocked", runner.runs_log() + runner.out.stderr
    assert "gh pr edit 9 --repo o/agent-runner --add-label ci-failed" in calls
    assert not any("awaiting-preprod" in c for c in calls)
    [notice] = [c for c in calls if c.startswith("inbox notify")]
    assert why in notice and "https://github.com/o/agent-runner/pull/9" in notice
    if "STUB_MERGE_EXIT" not in env:
        assert not any(c.startswith("gh pr merge") for c in calls)
    assert why in json.loads(runner.queue("get", "agent-runner/x", "last_result").stdout)["summary"]


@pytest.mark.parametrize("lock, deploy, released", [
    (None, "true", True),
    ("engineerfamily\t9\tabc\t2026-10-19T00:00:00Z\n", "true", True),  # this PR's own lock
    ("strelitzia\t5\tabc\t2026-10-19T00:00:00Z\n", "true", False),  # another PR holds preprod
    (None, None, False),  # no [preprod]
])
def test_low_merge_puts_preprod_on_the_base(runner, lock, deploy, released):
    runner.register("engineerfamily", deploy=deploy)
    runner.queue("add", "x", "--repo", "engineerfamily")
    if lock:
        runner.state.mkdir(parents=True, exist_ok=True)
        (runner.state / "preprod.lock").write_text(lock)
    runner()
    assert runner.status("engineerfamily/x") == "done", runner.runs_log() + runner.out.stderr
    assert ("preprod release engineerfamily" in runner.calls()) is released
    if deploy:
        assert ("preprod redeployed on engineerfamily's main" if released else "preprod is held by strelitzia#5") in runner.runs_log()


@pytest.mark.parametrize("release", [True, False])
def test_release_repo_is_tagged_before_the_preprod_redeploy(runner, release):
    runner.register("engineerfamily", release=release)
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    calls = runner.calls()
    syncs = [i for i, c in enumerate(calls) if c == "versions sync engineerfamily"]
    assert len(syncs) == (2 if release else 1)  # every tick, after the inbox poll; and after the merge with [release]
    assert calls.index("inbox poll") < syncs[0] < calls.index("preprod tick")
    if release:
        assert syncs[1] == calls.index("preprod release engineerfamily") - 1


def test_versions_sync_failure_notifies_once_per_cause(runner):
    runner.register("engineerfamily")
    notices = lambda: [c for c in runner.calls() if c.startswith("inbox notify") and "versions sync for" in c]
    runner(STUB_VERSIONS_EXIT="3")
    runner(STUB_VERSIONS_EXIT="3")
    assert len(notices()) == 1 and "versions sync for engineerfamily waits for a promote" in notices()[0]
    runner(STUB_VERSIONS_EXIT="4")  # not set up for releases: quiet, and the cause is cleared
    assert len(notices()) == 1 and runner.runs_log().count("versions engineerfamily: exit 3") == 1  # logged once too
    runner(STUB_VERSIONS_EXIT="1")
    runner(STUB_VERSIONS_EXIT="1")
    assert len(notices()) == 1  # a failure (usually a GitHub 5xx) waits for 3 in a row
    runner(STUB_VERSIONS_EXIT="1")
    assert len(notices()) == 2 and "versions sync for engineerfamily failed 3 times in a row" in notices()[1]
    runner(STUB_VERSIONS_EXIT="1")
    assert len(notices()) == 2  # same cause: no repeat
    assert runner.out.returncode == 0


def test_transient_versions_sync_failures_stay_quiet(runner):
    runner.register("engineerfamily")
    notices = lambda: [c for c in runner.calls() if c.startswith("inbox notify") and "versions sync for" in c]
    for _ in range(3):  # fail, fail, recover: the streak resets
        runner(STUB_VERSIONS_EXIT="1")
        runner(STUB_VERSIONS_EXIT="1")
        runner(STUB_VERSIONS_EXIT="0")
    assert notices() == []
    assert "failure 2 in a row" in runner.runs_log()


def test_failed_preprod_redeploy_notifies(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(STUB_RELEASE_EXIT="1")
    assert runner.status("engineerfamily/x") == "done"
    assert any(c.startswith("inbox notify") and "preprod redeploy failed after PR #9" in c for c in runner.calls())


@pytest.mark.parametrize("env, why", [
    ({"STUB_RUNS": "1 2"}, None),
    ({"STUB_RUNS": "1 2", "STUB_RUNS_RED": "2"}, "CI is red or timed out"),
    ({"AGENT_CI_WAIT": "0"}, "no CI checks on this repo"),
])
def test_ci_falls_back_to_actions_runs(runner, env, why):
    runner.register("agent-runner", merge="squash", deploy=None)
    runner.queue("add", "x", "--repo", "agent-runner")
    runner(AGENT_RESOLVE="0", STUB_CHECKS="denied", **env)
    calls = runner.calls()
    assert f"gh run list --repo o/agent-runner --commit {runner.head('agent-runner')} --json databaseId -q .[].databaseId" in calls
    merged = f"gh pr merge 9 --repo o/agent-runner --squash --delete-branch --match-head-commit {runner.head('agent-runner')}" in calls
    if why is None:
        assert merged and runner.status("agent-runner/x") == "done", runner.runs_log() + runner.out.stderr
        assert {"gh run watch 1 --repo o/agent-runner --exit-status", "gh run watch 2 --repo o/agent-runner --exit-status"} <= set(calls)
    else:
        assert not merged and runner.status("agent-runner/x") == "blocked"
        [notice] = [c for c in calls if c.startswith("inbox notify")]
        assert why in notice


def test_conflicting_pr_whose_base_merges_cleanly_is_pushed_and_merged(runner, tmp_path):
    runner.register("agent-runner", merge="squash", deploy=None)
    runner.pr_branch("agent-runner", conflict=False)
    runner.queue("add", "x", "--repo", "agent-runner")
    runner(STUB_MERGEABLE="CONFLICTING MERGEABLE")
    assert runner.status("agent-runner/x") == "done", runner.runs_log() + runner.out.stderr
    assert "agent-runner/x: merged main into PR #9 (clean), CI re-runs" in runner.runs_log()
    origin = tmp_path / "agent-runner.git"
    assert runner.git("-C", origin, "merge-base", "--is-ancestor", "main", "agent/x") == ""  # main is in the PR now
    assert f"gh pr merge 9 --repo o/agent-runner --squash --delete-branch --match-head-commit {runner.head('agent-runner')}" in runner.calls()
    assert not any(c.startswith("inbox notify") and "merged PR #9" not in c for c in runner.calls())
    assert runner.queue("get", "agent-runner/x", "conflict").returncode == 1
    assert not (runner.state / "worktrees/agent-runner/sync-9").exists()


def test_real_conflict_gets_conflict_rounds_then_blocks(runner, tmp_path):
    runner.register("agent-runner", merge="squash", deploy=None)
    runner.pr_branch("agent-runner", conflict=True)
    key = "agent-runner/x"
    runner.queue("add", "x", "--repo", "agent-runner")
    get = lambda field: runner.queue("get", key, field).stdout.strip()
    runner(AGENT_RESOLVE="0", STUB_MERGEABLE="CONFLICTING")
    assert runner.status(key) == "queued", runner.runs_log() + runner.out.stderr
    assert (get("conflict"), get("conflict_rounds"), get("attempts")) == ("1", "1", "0")
    assert "Conflict (" in get("notes") and "PR #9 conflicts with main in README.md" in get("notes")
    calls = runner.calls()
    assert not any("ci-failed" in c for c in calls) and not any(c.startswith("gh pr merge") for c in calls)
    assert not any(c.startswith("inbox notify") for c in calls)
    assert "agent-runner/x: PR #9 conflicts with main in README.md" in runner.runs_log()
    assert not (runner.state / "worktrees/agent-runner/sync-9").exists()
    # Round 1: the runner started the merge, Claude gets the conflict prompt (not /implement).
    runner(AGENT_RESOLVE="0", STUB_MERGEABLE="CONFLICTING")
    prompt = claude_calls(runner)[-1]
    assert "PR #9 for agents/plans/x.md conflicts with origin/main" in prompt and "conflict markers: README.md" in prompt
    assert "/implement agents/plans" not in prompt
    assert (Path(str(runner.state)).parent / "stub.log.merge").read_text() == "merging\n"
    assert runner.status(key) == "queued" and get("conflict_rounds") == "2" and get("attempts") == "0"
    # Round 2 also ends in a conflict: over the cap, blocked with a conflict notice.
    runner(AGENT_RESOLVE="0", STUB_MERGEABLE="CONFLICTING")
    assert runner.status(key) == "blocked"
    assert runner.queue("get", key, "conflict").returncode == 1
    [notice] = [c for c in runner.calls() if c.startswith("inbox notify")]
    assert "conflicts with main in README.md" in notice and "no CI checks" not in notice
    assert not any("ci-failed" in c for c in runner.calls())


def test_conflict_round_with_a_clean_merge_skips_claude(runner):
    runner.register("agent-runner", merge="squash", deploy=None)
    runner.pr_branch("agent-runner", conflict=False)
    key = "agent-runner/x"
    runner.queue("add", "x", "--repo", "agent-runner")
    runner.queue("set", key, "pr=9")
    runner.queue("requeue", key, "--conflict", "--note", "PR #9 conflicts with main in README.md")
    runner()
    assert claude_calls(runner) == []
    assert "conflict round: merged main into PR #9 (clean), no Claude run" in runner.runs_log()
    assert runner.status(key) == "done", runner.runs_log() + runner.out.stderr


def test_conflict_round_without_a_result_stays_a_conflict_round(runner):
    runner.register("agent-runner", merge="squash", deploy=None)
    runner.pr_branch("agent-runner", conflict=True)
    key = "agent-runner/x"
    runner.queue("add", "x", "--repo", "agent-runner")
    runner.queue("set", key, "pr=9")
    runner.queue("requeue", key, "--conflict", "--note", "PR #9 conflicts with main in README.md")
    runner(STUB_RESULT=" ")  # Claude writes no usable result: a failed attempt
    assert runner.status(key) == "queued", runner.runs_log() + runner.out.stderr
    assert runner.queue("get", key, "conflict").stdout.strip() == "1"
    runner(STUB_MERGEABLE="CONFLICTING")
    assert all("conflicts with origin/main" in c for c in claude_calls(runner))
    assert len(claude_calls(runner)) == 2


def test_no_checks_on_a_conflicting_pr_says_conflict(runner):
    runner.register("agent-runner", merge="squash", deploy=None)
    runner.queue("add", "x", "--repo", "agent-runner")
    # UNKNOWN through the ready path's and merge_pr's polls; CONFLICTING once "no checks reported" re-checks.
    runner(STUB_CHECKS="none", STUB_MERGEABLE=" ".join(["UNKNOWN"] * 12 + ["CONFLICTING"]))
    assert runner.status("agent-runner/x") == "queued", runner.runs_log() + runner.out.stderr
    notes = runner.queue("get", "agent-runner/x", "notes").stdout
    assert "PR #9 conflicts with main" in notes and "no CI checks" not in notes
    assert "no CI checks" not in runner.runs_log()
    assert not any("ci-failed" in c for c in runner.calls())


def test_preprod_approve_on_a_conflicting_pr_releases_and_requeues(runner):
    key = on_preprod(runner)
    runner.pr_branch("engineerfamily", conflict=True)
    mark_preprod(runner, key)
    runner(STUB_PREPROD=preprod_verdict("approve"), STUB_MERGEABLE="CONFLICTING")
    calls = runner.calls()
    assert "preprod release engineerfamily" in calls
    assert not any(c.startswith("gh pr merge") for c in calls)
    assert runner.status(key) == "queued" and runner.queue("get", key, "conflict").stdout.strip() == "1"
    assert runner.queue("get", key, "preprod_verdict").returncode == 1


def test_strelitzia_rebases(runner):
    runner.register("strelitzia", base="trunk", merge="rebase")
    runner.queue("add", "strelitzia/x")
    runner()
    assert f"gh pr merge 9 --repo o/strelitzia --rebase --delete-branch --match-head-commit {runner.head('strelitzia')}" in runner.calls(), runner.runs_log() + runner.out.stderr


def test_review_tier_waits_for_the_validator(runner):
    runner.register("engineerfamily", plan="review")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    calls = runner.calls()
    assert not any(c.startswith("gh pr merge") for c in calls)
    assert runner.status("engineerfamily/x") == "awaiting-review"


def test_settings_fall_back_to_scripts_agent(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    [claude] = claude_calls(runner)
    assert f"--settings {runner.state}/worktrees/engineerfamily/x/scripts/agent/settings.json" in claude


def test_mcp_config_only_when_the_repo_has_one(runner):
    runner.register("agent-runner")
    runner.queue("add", "x", "--repo", "agent-runner")
    runner()
    [claude] = claude_calls(runner)
    assert "--mcp-config" not in claude, runner.runs_log()
    assert runner.status("agent-runner/x") == "done"


def test_mcp_config_from_agents(runner, tmp_path):
    runner.register("engineerfamily", mcp=True)
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner()
    [claude] = claude_calls(runner)
    assert f"--mcp-config {runner.state}/worktrees/engineerfamily/x/agents/mcp.json" in claude


def test_health_gate_stops_runs_not_upkeep(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    runner(STUB_HEALTH_EXIT="1")
    assert claude_calls(runner) == []
    assert "inbox poll" in runner.calls() and "preprod tick" in runner.calls()
    assert "disk critical, no runs" in runner.runs_log()
    assert runner.status("engineerfamily/x") == "queued"


def awaiting_review(runner, name="engineerfamily", attempts=1, fix_rounds=0, **register):
    runner.register(name, plan="review", **register)
    key = f"{name}/x"
    runner.queue("add", key)
    runner.queue("set", key, "status=awaiting-review", "pr=9", f"attempts={attempts}",
                 *([f"fix_rounds={fix_rounds}"] if fix_rounds else []))
    return key


def verdict(v: str, summary: str = "s") -> str:
    return json.dumps({"verdict": v, "summary": summary, "findings": ["a.py:1: bug"]})


def test_review_dry_run(runner):
    key = awaiting_review(runner)
    runner(AGENT_DRY_RUN="1")
    assert f"would run validator (review) for {key} PR #9" in runner.runs_log()
    assert claude_calls(runner) == []


def test_review_approve_with_preprod_waits_for_preprod(runner):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=verdict("approve"))
    [claude] = claude_calls(runner)
    assert "You are the validator for o/engineerfamily PR #9" in claude
    settings = Path(claude.split("--settings ")[1].split()[0])
    assert settings == runner.state / "configs/engineerfamily.validate.json"
    assert json.loads(settings.read_text()) == json.loads((runner.code / "settings/validate.json").read_text())
    assert "--permission-mode dontAsk" in claude
    assert runner.status(key) == "awaiting-preprod"
    costs = [line.split(" ", 1)[1] for line in runner.runs_log().splitlines() if " cost " in line]
    assert costs == [f"cost {key} review claude-opus-5-5 turns=12 in=5 cache_read=900 cache_write=80 out=40 session=s1 total_usd=1.2340 usd=1.23"]
    assert not any(c.startswith("gh pr merge") for c in runner.calls())
    assert not (runner.state / "worktrees/engineerfamily/review-9").exists()


def move_plan_on_pr_head(tmp_path, name="engineerfamily"):
    """PR #9's head moves the plan to agents/plans/done/, as /implement does when a plan is finished."""
    work, origin = tmp_path / f"{name}-work", tmp_path / f"{name}.git"
    git = ["git", "-C", str(work), "-c", "user.email=t@e", "-c", "user.name=t"]
    (work / "agents/plans/done").mkdir()
    subprocess.run([*git, "mv", "agents/plans/x.md", "agents/plans/done/x.md"], check=True)
    subprocess.run([*git, "commit", "-qm", "done"], check=True)
    subprocess.run([*git, "push", "-q", str(origin), "HEAD:refs/pull/9/head"], check=True)


WIDE = {"permissions": {"allow": ["Bash(*)", "Read(**)"], "deny": []}}


def commit_validator_settings(tmp_path, ref: str, settings: dict, name="engineerfamily"):
    """Commit agents/settings/validate.json on the work repo's main and push it to <ref> on origin."""
    work, origin = tmp_path / f"{name}-work", tmp_path / f"{name}.git"
    git = ["git", "-C", str(work), "-c", "user.email=t@e", "-c", "user.name=t"]
    (work / "agents/settings").mkdir(parents=True, exist_ok=True)
    (work / "agents/settings/validate.json").write_text(json.dumps(settings))
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "validator settings"], check=True)
    subprocess.run([*git, "push", "-qf", str(origin), f"HEAD:{ref}"], check=True)


def review_settings(runner, claude: str) -> dict:
    return json.loads(Path(claude.split("--settings ")[1].split()[0]).read_text())


def test_review_ignores_validator_settings_from_the_pr(runner, tmp_path):
    """A PR that widens agents/settings/validate.json must not widen the run that reviews it."""
    awaiting_review(runner)
    commit_validator_settings(tmp_path, "refs/pull/9/head", WIDE)
    runner(STUB_REVIEW=verdict("approve"))
    [claude] = claude_calls(runner)
    used = review_settings(runner, claude)
    assert "Bash(*)" not in used["permissions"]["allow"]
    assert used == json.loads((runner.code / "settings/validate.json").read_text())


def test_review_uses_validator_settings_from_the_base(runner, tmp_path):
    awaiting_review(runner)
    base = {"permissions": {"allow": ["Bash(base-marker:*)"], "deny": ["Edit(./**)"]}}
    commit_validator_settings(tmp_path, "refs/heads/main", base)  # merged on the base: trusted
    commit_validator_settings(tmp_path, "refs/pull/9/head", WIDE)  # the PR's own change: not trusted
    runner(STUB_REVIEW=verdict("approve"))
    [claude] = claude_calls(runner)
    assert review_settings(runner, claude) == base


def test_review_falls_back_when_base_settings_are_not_json(runner, tmp_path):
    awaiting_review(runner)
    work = tmp_path / "engineerfamily-work"
    (work / "agents/settings").mkdir(parents=True)
    (work / "agents/settings/validate.json").write_text("{not json")
    git = ["git", "-C", str(work), "-c", "user.email=t@e", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "broken"], check=True)
    subprocess.run([*git, "push", "-q", str(tmp_path / "engineerfamily.git"), "HEAD:refs/heads/main"], check=True)
    runner(STUB_REVIEW=verdict("approve"))
    [claude] = claude_calls(runner)
    assert review_settings(runner, claude) == json.loads((runner.code / "settings/validate.json").read_text())


def test_review_prompt_points_at_the_plan_in_place(runner):
    awaiting_review(runner)
    runner(STUB_REVIEW=verdict("approve"))
    [claude] = claude_calls(runner)
    assert "The plan the PR implements: agents/plans/x.md " in claude


def test_review_prompt_finds_a_plan_moved_to_done(runner, tmp_path):
    awaiting_review(runner)
    move_plan_on_pr_head(tmp_path)
    runner(STUB_REVIEW=verdict("approve"))
    [claude] = claude_calls(runner)
    assert "The plan the PR implements: agents/plans/done/x.md " in claude


def test_preprod_prompt_finds_a_plan_moved_to_done(runner, tmp_path):
    on_preprod(runner)
    move_plan_on_pr_head(tmp_path)
    mark_preprod(runner, "engineerfamily/x")
    runner(STUB_PREPROD=preprod_verdict("approve"))
    [claude] = claude_calls(runner)
    assert "The plan: agents/plans/done/x.md " in claude


def test_review_approve_without_preprod_merges(runner):
    key = awaiting_review(runner, name="agent-runner", merge="squash", deploy=None)
    runner(STUB_REVIEW=verdict("approve"))
    assert f"gh pr merge 9 --repo o/agent-runner --squash --delete-branch --match-head-commit {runner.head('agent-runner')}" in runner.calls()
    assert runner.status(key) == "done"


def test_operator_qc_merges_reviewed_head_without_touching_preprod(runner):
    key = awaiting_review(runner)
    runner(AGENT_LEGACY_PREPROD="", STUB_REVIEW=verdict("approve"))
    assert any(c.startswith("gh pr merge ") and f"--match-head-commit {runner.head('engineerfamily')}" in c
               for c in runner.calls())
    assert runner.status(key) == "done"
    assert not any(c.startswith("preprod ") for c in runner.calls())


@pytest.mark.parametrize("old_status", ["awaiting-preprod", "on-preprod"])
def test_operator_qc_returns_legacy_pending_items_to_review(runner, old_status):
    key = awaiting_review(runner)
    runner.queue("set", key, f"status={old_status}", "review_verdict=approve",
                 f"reviewed_sha={runner.head('engineerfamily')}")
    runner(AGENT_LEGACY_PREPROD="")
    assert runner.status(key) == "awaiting-review"
    assert runner.queue("get", key, "reviewed_sha").returncode == 1
    assert not any(c.startswith(("preprod ", "gh pr merge ")) for c in runner.calls())


def test_review_changes_requeues_with_note(runner):
    key = awaiting_review(runner, attempts=2)  # a fix round needs no attempt left
    runner(STUB_REVIEW=verdict("changes", "fix the bug"))
    assert runner.status(key) == "queued"
    assert runner.queue("get", key, "resume").stdout.strip() == "1"
    assert runner.queue("get", key, "attempts").stdout.strip() == "2"
    assert runner.queue("get", key, "fix_rounds").stdout.strip() == "1"
    notes = runner.queue("get", key, "notes").stdout
    assert "Review validator, round 1/3" in notes and "fix the bug" in notes and "a.py:1: bug" in notes


def test_review_changes_after_three_rounds_blocks(runner):
    key = awaiting_review(runner, fix_rounds=3)
    runner(AGENT_RESOLVE="0", STUB_REVIEW=verdict("changes"))
    assert runner.status(key) == "blocked"
    assert runner.queue("get", key, "attempts").stdout.strip() == "1"
    assert any(c.startswith("inbox notify") and "still asks for changes after 3 rounds" in c for c in runner.calls())


def test_review_changes_with_the_same_unresolved_findings_blocks(runner):
    key = awaiting_review(runner)
    stuck = json.dumps({"verdict": "changes", "summary": "s", "findings": [], "unresolved": ["a.py:1: bug"]})
    runner(AGENT_RESOLVE="0", STUB_REVIEW=stuck)
    assert runner.status(key) == "queued"
    runner.queue("set", key, "status=awaiting-review")
    runner(AGENT_RESOLVE="0", STUB_REVIEW=stuck)
    assert runner.status(key) == "blocked"
    [note] = [c for c in runner.calls() if c.startswith("inbox notify")]
    assert "the same findings came back unfixed" in note and "a.py:1: bug" in note


def test_usage_limit_on_a_fix_run_keeps_attempts_and_the_round(runner):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=verdict("changes", "fix the bug"))
    runner.queue("set", key, "session_id=abc")
    runner(STUB_LIMIT="1")
    assert runner.status(key) == "queued"
    assert runner.queue("get", key, "attempts").stdout.strip() == "1"
    assert runner.queue("get", key, "fix_pending").stdout.strip() == "1"
    assert runner.queue("get", key, "resume").stdout.strip() == "1"


def test_review_changes_with_a_bad_unresolved_field_still_requeues(runner):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=json.dumps({"verdict": "changes", "summary": "s", "findings": [], "unresolved": {"a": 1}}))
    assert runner.status(key) == "queued"
    assert runner.queue("get", key, "fix_rounds").stdout.strip() == "1"


def test_resume_after_changes_is_a_fix_round(runner):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=verdict("changes", "fix the bug"))
    runner.queue("set", key, "session_id=abc")
    runner()
    implementer = [c for c in claude_calls(runner) if "--resume abc" in c]
    assert implementer, claude_calls(runner)
    assert "A validator asked for changes (round 1 of 3)" in implementer[0] and "fix the bug" in implementer[0]
    assert "The user answered" not in implementer[0] and "Continue the plan" not in implementer[0]
    assert runner.queue("get", key, "attempts").stdout.strip() == "1"


def test_fix_comment_on_awaiting_preprod_requeues_and_resumes(runner, tmp_path):
    key = awaiting_review(runner)
    runner.queue("set", key, "status=awaiting-preprod", "session_id=abc")
    (runner.state / "configs").mkdir(parents=True, exist_ok=True)  # load_item writes it on a real tick
    shutil.copy(tmp_path / "engineerfamily-work/agents/runner.toml", runner.state / "configs/engineerfamily.toml")
    fix = [{"body": "/fix sort the Users table by email", "createdAt": "2099-01-01T00:00:00Z", "viewerDidAuthor": True}]
    runner(STUB_COMMENTS=json.dumps(fix))
    assert "engineerfamily/x: /fix on o/engineerfamily#9, re-queued from awaiting-preprod" in runner.runs_log()
    assert any(c.startswith("gh pr comment 9 --repo o/engineerfamily --body Queued:") for c in runner.calls())
    implementer = [c for c in claude_calls(runner) if "--resume abc" in c]
    assert implementer, claude_calls(runner)
    assert "The user asked for this change on the PR: sort the Users table by email" in implementer[0]
    assert "The user answered" not in implementer[0]
    assert runner.queue("get", key, "attempts").stdout.strip() == "1"
    assert runner.queue("get", key, "fix_rounds").returncode == 1


def test_review_after_a_user_fix_is_a_scoped_rereview_of_the_ask(runner, tmp_path):
    key = awaiting_review(runner)
    runner.queue("set", key, f"reviewed_sha={pr_head_sha(tmp_path)}")
    runner.queue("requeue", key, "--fix", "--stage", "user", "--note", "sort by email")
    runner.queue("set", key, "status=awaiting-review")
    push_pr_head(tmp_path)
    runner(STUB_REVIEW=verdict("approve"))
    rereview = [c for c in claude_calls(runner) if "You are the validator" in c][0]
    assert "--model claude-sonnet-5-5" in rereview and "Re-review (the user\'s /fix comment)" in rereview
    assert "sort by email" in rereview
    assert "validator (re-review, the user's /fix comment, sonnet) start for PR #9" in runner.runs_log()


def test_rereview_of_a_round_with_a_user_ask_checks_both(runner, tmp_path):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=verdict("changes", "fix the bug"))
    runner.queue("requeue", key, "--fix", "--stage", "user", "--note", "sort by email")
    runner.queue("set", key, "status=awaiting-review")
    push_pr_head(tmp_path)
    runner(STUB_REVIEW=verdict("approve"))
    rereview = [c for c in claude_calls(runner) if "You are the validator" in c][-1]
    assert "Re-review (round 1 of 3)" in rereview
    assert "a.py:1: bug" in rereview and "The user asked on the PR: sort by email" in rereview


def push_pr_head(tmp_path, amend=False, name="engineerfamily"):
    """A new head for PR #9: a fix commit on top (the implementer's fix round), or with amend, a rewritten one (a force-push)."""
    work, origin = tmp_path / f"{name}-work", tmp_path / f"{name}.git"
    git = ["git", "-C", str(work), "-c", "user.email=t@e", "-c", "user.name=t"]
    (work / "fix.py").write_text("rewritten fix\n" if amend else "fixed\n")
    subprocess.run([*git, "add", "fix.py"], check=True)
    subprocess.run([*git, "commit", "-q", *(["--amend", "--no-edit"] if amend else ["-m", "fix"])], check=True)
    subprocess.run([*git, "push", "-qf", str(origin), "HEAD:refs/pull/9/head"], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def pr_head_sha(tmp_path, name="engineerfamily"):
    return subprocess.run(["git", "-C", str(tmp_path / f"{name}.git"), "rev-parse", "refs/pull/9/head"], check=True,
                          capture_output=True, text=True).stdout.strip()


def test_first_review_is_opus_with_the_full_prompt(runner, tmp_path):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=verdict("changes"))
    [claude] = claude_calls(runner)
    assert "--model claude-opus-5-5" in claude and "Run the `/code-review` skill" in claude and "Re-review" not in claude
    assert "validator (review, opus) start for PR #9" in runner.runs_log()
    assert runner.queue("get", key, "reviewed_sha").stdout.strip() == pr_head_sha(tmp_path)


def test_review_after_a_fix_is_a_scoped_sonnet_rereview(runner, tmp_path):
    key = awaiting_review(runner)
    reviewed = pr_head_sha(tmp_path)
    runner(STUB_REVIEW=verdict("changes", "fix the bug"))
    push_pr_head(tmp_path)
    runner.queue("set", key, "status=awaiting-review")
    runner(STUB_REVIEW=json.dumps({"verdict": "approve", "summary": "s", "findings": [], "unresolved": []}))
    rereview = claude_calls(runner)[-1]
    assert "--model claude-sonnet-5-5" in rereview and "Re-review (round 1 of 3)" in rereview
    assert f"git diff {reviewed}..HEAD" in rereview and "a.py:1: bug" in rereview and "/code-review` skill" not in rereview
    assert "validator (re-review, round 1/3, sonnet) start for PR #9" in runner.runs_log()
    assert runner.status(key) == "awaiting-preprod"


def test_rereview_model_can_be_overridden(runner, tmp_path):
    key = awaiting_review(runner)
    runner(STUB_REVIEW=verdict("changes"))
    push_pr_head(tmp_path)
    runner.queue("set", key, "status=awaiting-review")
    runner(STUB_REVIEW=verdict("approve"), AGENT_REREVIEW_MODEL="claude-haiku-5-5")
    assert "--model claude-haiku-5-5" in claude_calls(runner)[-1]
    assert "validator (re-review, round 1/3, haiku)" in runner.runs_log()


def test_review_after_preprod_changes_rereviews_the_failed_steps(runner, tmp_path):
    key = on_preprod(runner, fix_rounds=0)
    deployed = pr_head_sha(tmp_path)
    runner(STUB_PREPROD=preprod_verdict("changes", failed=["3. the page is blank"]))
    assert runner.queue("get", key, "reviewed_sha").stdout.strip() == deployed
    push_pr_head(tmp_path)
    runner.queue("set", key, "status=awaiting-review")
    runner(STUB_REVIEW=verdict("approve"))
    rereview = claude_calls(runner)[-1]
    assert "--model claude-sonnet-5-5" in rereview and "Re-review (round 1 of 3)" in rereview
    assert f"git diff {deployed}..HEAD" in rereview and "3. the page is blank" in rereview


def test_review_after_a_force_push_falls_back_to_opus(runner, tmp_path):
    key = awaiting_review(runner)
    push_pr_head(tmp_path)  # Give the PR its own commit so amending it keeps a shared base.
    runner(STUB_REVIEW=verdict("changes"))
    push_pr_head(tmp_path, amend=True)
    runner.queue("set", key, "status=awaiting-review")
    runner(STUB_REVIEW=verdict("approve"))
    review = claude_calls(runner)[-1]
    assert "--model claude-opus-5-5" in review and "Re-review" not in review
    assert runner.runs_log().count("validator (review, opus) start") == 2


def test_review_without_a_verdict_keeps_the_reviewed_sha(runner, tmp_path):
    key = awaiting_review(runner)
    reviewed = pr_head_sha(tmp_path)
    runner(STUB_REVIEW=verdict("changes"))
    push_pr_head(tmp_path)
    runner.queue("set", key, "status=awaiting-review")
    runner()  # no result file
    assert runner.queue("get", key, "reviewed_sha").stdout.strip() == reviewed


def test_review_missing_result_twice_blocks(runner):
    key = awaiting_review(runner)
    runner(AGENT_RESOLVE="0")
    assert runner.status(key) == "awaiting-review"
    runner(AGENT_RESOLVE="0")
    assert runner.status(key) == "blocked"
    assert any(c.startswith("inbox notify") and "validator failed 2 times" in c for c in runner.calls())


def on_preprod(runner, **fields):
    runner.register("engineerfamily", plan="review")
    key = "engineerfamily/x"
    runner.queue("add", key)
    mark_preprod(runner, key)
    if fields:
        runner.queue("set", key, *[f"{k}={v}" for k, v in fields.items()])
    return key


def mark_preprod(runner, key):
    sha = runner.head("engineerfamily")
    runner.queue("set", key, "status=on-preprod", "pr=9", "attempts=1", f"reviewed_sha={sha}", "review_verdict=approve")
    (runner.state / "preprod.lock").write_text(f"engineerfamily\t9\t{sha}\t2026-10-19T00:00:00Z\n")


def preprod_verdict(v: str, **extra) -> str:
    return json.dumps({"verdict": v, "passed": ["1"], "failed": extra.get("failed", []),
                       "left_for_you": extra.get("left", []), "summary": "s"})


def test_preprod_ignores_validator_settings_from_the_pr(runner, tmp_path):
    on_preprod(runner)
    commit_validator_settings(tmp_path, "refs/pull/9/head", WIDE)
    mark_preprod(runner, "engineerfamily/x")
    runner(STUB_PREPROD=preprod_verdict("approve"))
    used = json.loads((tmp_path / "stub.log.settings").read_text())
    assert "Bash(*)" not in used["permissions"]["allow"]
    assert {"mcp__playwright", "Bash(curl:*)", "Bash(gh pr comment:*)"} <= set(used["permissions"]["allow"])
    assert "Edit(./**)" in used["permissions"]["deny"]


def test_preprod_dry_run(runner):
    key = on_preprod(runner)
    runner(AGENT_DRY_RUN="1")
    assert f"would run validator (preprod) for {key} PR #9 signed_in=false" in runner.runs_log()


def test_preprod_stage_runs_once_and_cleans_up(runner, tmp_path):
    key = on_preprod(runner)
    runner(STUB_PREPROD=preprod_verdict("approve", left=["2. sign in with your own account"]))
    [claude] = claude_calls(runner)
    assert "--model claude-sonnet-5-5" in claude and "--mcp-config" in claude
    assert "Signed in as the dev test account: false" in claude
    seen = (tmp_path / "stub.log.mcpdir").read_text().split()
    assert {"mcp.json", "mcp.playwright.json", "settings.json"} <= set(seen)
    assert "--settings" in claude
    mcp_dir = claude.split("--mcp-config ")[1].split()[0]
    assert not Path(mcp_dir).exists()  # the temp config (basic-auth password) is gone
    assert runner.queue("get", key, "preprod_verdict").stdout.strip() == "approve"
    runner()  # already has a verdict: no second validator run
    assert len(claude_calls(runner)) == 1


def test_preprod_stage_gets_a_readable_netrc_and_can_comment(runner, tmp_path):
    key = on_preprod(runner)
    netrc = tmp_path / "home/.config/agent-runner/preprod.netrc"  # under the dir the validator may not read
    netrc.write_text("machine preprod.example login u password p\n")
    with open(tmp_path / "home/.config/agent-runner/repos/engineerfamily.env", "a") as f:
        f.write(f"PREPROD_NETRC={netrc}\n")
    runner(STUB_PREPROD=preprod_verdict("approve"))
    [seen] = (tmp_path / "stub.log.netrc").read_text().split()
    assert seen.endswith("/preprod.netrc") and seen != str(netrc), seen  # a private copy, not the config file
    assert not Path(seen).exists()  # removed with the temp dir
    assert "preprod.netrc" in (tmp_path / "stub.log.mcpdir").read_text().split()
    allow = json.loads((tmp_path / "stub.log.settings").read_text())["permissions"]["allow"]
    assert {"Bash(curl:*)", "Bash(gh pr comment:*)", "mcp__playwright"} <= set(allow)


def test_preprod_approve_merges_releases_notifies(runner):
    key = on_preprod(runner)
    runner(STUB_PREPROD=preprod_verdict("approve", left=["2. check the email"]))
    calls = [c for c in runner.calls() if c.startswith(("gh pr merge", "preprod release", "inbox notify"))]
    assert calls[0] == f"gh pr merge 9 --repo o/engineerfamily --merge --delete-branch --match-head-commit {runner.head('engineerfamily')}"
    assert calls[1] == "preprod release engineerfamily"
    assert calls[2].startswith("inbox notify") and "merged; 1 steps left for you" in calls[2] and "check the email" in calls[2]
    assert runner.status(key) == "done"


def test_preprod_returns_to_review_when_pr_head_changed(runner, tmp_path):
    key = on_preprod(runner)
    push_pr_head(tmp_path)
    runner(STUB_PREPROD=preprod_verdict("approve"))
    assert runner.status(key) == "awaiting-review"
    assert not claude_calls(runner)
    assert not any(c.startswith("gh pr merge") for c in runner.calls())


def test_preprod_changes_stays_and_requeues(runner):
    key = on_preprod(runner)
    runner(STUB_PREPROD=preprod_verdict("changes", failed=["3. the page is blank"]))
    calls = runner.calls()
    assert not any(c.startswith("preprod release") for c in calls)  # the PR stays on preprod for the user to look at
    assert not any(c.startswith("gh pr merge") for c in calls)
    assert runner.status(key) == "queued"
    notes = runner.queue("get", key, "notes").stdout
    assert "the page is blank" in notes and "Preprod validator, round 1/3" in notes
    assert runner.queue("get", key, "attempts").stdout.strip() == "1"
    assert runner.queue("get", key, "preprod_verdict").returncode == 1  # cleared for the next round


def test_preprod_changes_out_of_rounds_stays_and_notifies(runner):
    key = on_preprod(runner, attempts=2, fix_rounds=3)
    runner(AGENT_RESOLVE="0", STUB_PREPROD=preprod_verdict("changes", failed=["3. the page is blank"]))
    calls = runner.calls()
    assert not any(c.startswith("preprod release") for c in calls)
    assert runner.status(key) == "blocked"
    [note] = [c for c in calls if c.startswith("inbox notify")]
    assert "still asks for changes after 3 rounds" in note and "agent-runner preprod release engineerfamily" in note


def test_preprod_blocked_keeps_the_lock_and_notifies(runner):
    key = on_preprod(runner)
    runner(AGENT_RESOLVE="0", STUB_PREPROD=preprod_verdict("blocked"))
    calls = runner.calls()
    assert not any(c.startswith("preprod release") for c in calls)
    assert runner.status(key) == "blocked"
    [note] = [c for c in calls if c.startswith("inbox notify")]
    assert "preprod validator blocked on PR #9" in note
    assert "It stays on preprod (https://" in note and "agent-runner preprod release engineerfamily" in note


@pytest.mark.parametrize("stage", ["awaiting-review", "on-preprod"])
@pytest.mark.parametrize("state, status", [("MERGED", "done"), ("CLOSED", "cancelled")])
def test_pr_merged_or_closed_by_hand(runner, stage, state, status):
    key = awaiting_review(runner)
    runner.queue("set", key, f"status={stage}")
    runner.state.mkdir(parents=True, exist_ok=True)
    (runner.state / "preprod.lock").write_text("engineerfamily\t9\tabc\t2026-10-19T00:00:00Z\n")  # this PR holds preprod
    runner(STUB_PR_STATE=state, STUB_REVIEW=verdict("approve"), STUB_PREPROD=preprod_verdict("approve"))
    assert runner.status(key) == status, runner.runs_log() + runner.out.stderr
    assert claude_calls(runner) == []
    assert not any(c.startswith("gh pr merge") for c in runner.calls())
    assert "preprod release engineerfamily" in runner.calls()
    summary = json.loads(runner.queue("get", key, "last_result").stdout)["summary"]
    assert summary == f"PR #9 {state.lower()} by hand"


def resolve_reply(action, cls, summary="s", diagnosis="") -> str:
    return json.dumps({"action": action, "class": cls, "summary": summary, "diagnosis": diagnosis, "pr": 9})


BLOCKED = '{"status": "blocked", "pr": 9, "summary": "CI flaked"}'  # a failed attempt; the second one blocks the item


def out_of_attempts(runner, **env) -> str:
    """engineerfamily/x's last implementer attempt ends blocked: the item is held for the resolver."""
    runner.register("engineerfamily")
    key = "engineerfamily/x"
    runner.queue("add", key)
    runner.queue("set", key, "attempts=1")  # this run is the last attempt
    runner(STUB_RESULT=BLOCKED, **env)
    return key


def notices(runner) -> list[str]:
    return [c for c in runner.calls() if c.startswith("inbox notify")]


def resolver_calls(runner) -> list[str]:
    return [c for c in claude_calls(runner) if "You are the resolver" in c]


def test_implementer_out_of_attempts_is_held_for_the_resolver(runner):
    key = out_of_attempts(runner)
    assert runner.status(key) == "awaiting-resolve", runner.runs_log() + runner.out.stderr
    assert notices(runner) == [] and resolver_calls(runner) == []
    get = lambda field: runner.queue("get", key, field).stdout.strip()
    assert (get("block_stage"), get("block_title")) == ("implement", "blocked after 2 attempt(s)")
    assert f"{key}: held for the resolver (blocked after 2 attempt(s))" in runner.runs_log()


def test_resolver_fixed_on_a_low_item_merges(runner):
    key = out_of_attempts(runner)
    runner(STUB_RESOLVE=resolve_reply("fixed", "code-problem", "fixed the test"))
    assert runner.status(key) == "done", runner.runs_log() + runner.out.stderr
    [resolver] = resolver_calls(runner)
    assert "--model claude-opus-5-5" in resolver and "--max-turns 120" in resolver
    assert "--permission-mode auto --permission-prompts none" in resolver
    assert "Item: engineerfamily/x" in resolver and "Stopped at stage: implement" in resolver and "pull/9" in resolver
    assert f"gh pr merge 9 --repo o/engineerfamily --merge --delete-branch --match-head-commit {runner.head('engineerfamily')}" in runner.calls()
    [notice] = notices(runner)
    assert "merged PR #9" in notice
    log = runner.runs_log()
    assert f"{key}: resolver start for PR #9" in log and f"{key}: resolver fixed (code-problem): fixed the test" in log
    assert runner.queue("get", key, "resolve_tried").stdout.strip() == "1"
    assert not (runner.state / "worktrees/engineerfamily/x").exists()


def test_resolver_fixed_on_a_review_item_goes_back_to_the_validator(runner):
    key = awaiting_review(runner)
    runner.pr_branch("engineerfamily", conflict=False)  # agent/x on origin, for the resolver's worktree
    runner(STUB_REVIEW=verdict("blocked", "cannot check out"))
    assert runner.status(key) == "awaiting-resolve" and notices(runner) == []
    runner(STUB_RESOLVE=resolve_reply("fixed", "code-problem"))
    assert runner.status(key) == "awaiting-review", runner.runs_log() + runner.out.stderr
    assert "Stopped at stage: review" in resolver_calls(runner)[0]
    assert runner.queue("get", key, "review_verdict").returncode == 1
    assert not any(c.startswith("gh pr merge") for c in runner.calls()) and notices(runner) == []


def test_resolver_requeue_gives_fresh_attempts(runner):
    key = out_of_attempts(runner)
    runner(STUB_RESOLVE=resolve_reply("requeue", "transient", "CI flaked, try again"))
    assert runner.status(key) == "queued", runner.runs_log()
    assert runner.queue("get", key, "attempts").stdout.strip() == "0"
    assert "CI flaked, try again" in runner.queue("get", key, "notes").stdout
    assert notices(runner) == []


def test_resolver_requeue_of_a_review_block_goes_back_to_the_validator(runner):
    key = awaiting_review(runner)
    runner.pr_branch("engineerfamily", conflict=False)
    runner()
    runner()  # the validator wrote no verdict twice: held for the resolver
    assert runner.status(key) == "awaiting-resolve", runner.runs_log()
    runner(STUB_RESOLVE=resolve_reply("requeue", "transient"))
    assert runner.status(key) == "awaiting-review", runner.runs_log()
    assert runner.queue("get", key, "review_attempts").returncode == 1
    assert runner.queue("get", key, "attempts").stdout.strip() == "1" and notices(runner) == []


def test_resolver_give_up_blocks_with_one_notice_and_the_diagnosis(runner):
    key = out_of_attempts(runner)
    runner(STUB_RESOLVE=resolve_reply("give-up", "plan-problem", diagnosis="Task 2 contradicts Task 1"))
    assert runner.status(key) == "blocked"
    [notice] = notices(runner)
    assert "blocked after 2 attempt(s)" in notice and "Task 2 contradicts Task 1" in notice
    assert "Resolver (tried once, class `plan-problem`)" in notice and ".resolve.log" in notice


def test_resolver_without_a_result_blocks(runner):
    key = out_of_attempts(runner)
    runner()
    assert runner.status(key) == "blocked"
    [notice] = notices(runner)
    assert "The resolver wrote no result" in notice


def test_resolver_fixed_but_validation_fails_blocks(runner):
    key = out_of_attempts(runner)
    runner(STUB_RESOLVE=resolve_reply("fixed", "code-problem"), STUB_RESOLVE_BREAK="1")
    assert runner.status(key) == "blocked", runner.runs_log()
    assert not any(c.startswith("gh pr merge") for c in runner.calls())
    [notice] = notices(runner)
    assert "The resolver said fixed, but `test ! -f .broken` fails" in notice


def test_second_block_of_the_same_item_notifies_without_a_resolver_run(runner):
    key = out_of_attempts(runner)
    runner(STUB_RESOLVE=resolve_reply("requeue", "transient"))
    runner.queue("set", key, "attempts=1")
    runner(STUB_RESULT=BLOCKED, STUB_RESOLVE=resolve_reply("requeue", "transient"))
    assert runner.status(key) == "blocked"
    assert len(resolver_calls(runner)) == 1
    [notice] = notices(runner)
    assert "blocked after 2 attempt(s)" in notice


@pytest.mark.parametrize("off", [{"AGENT_RESOLVE": "0"}, {"AGENT_TRIAGE": "0"}])
def test_resolver_turned_off_blocks_at_once(runner, off):
    key = out_of_attempts(runner, **off)
    assert runner.status(key) == "blocked"
    assert "blocked after 2 attempt(s)" in notices(runner)[0]
    assert resolver_calls(runner) == []


def test_resolver_skipped_without_a_pr(runner):
    runner.register("engineerfamily")
    key = "engineerfamily/x"
    runner.queue("add", key)
    runner.queue("set", key, "status=awaiting-resolve", "block_stage=implement", "block_title=blocked after 2 attempt(s)",
                 "block_body=Log: x")
    runner()
    assert runner.status(key) == "blocked" and resolver_calls(runner) == []
    [notice] = notices(runner)
    assert "blocked after 2 attempt(s)" in notice and "Resolver (tried once" not in notice


@pytest.mark.parametrize("setup, env, stage, title", [
    ("review", {"STUB_REVIEW": json.dumps({"verdict": "changes", "summary": "s", "findings": []})}, "review",
     "still asks for changes after 3 rounds"),
    ("preprod", {"STUB_PREPROD": json.dumps({"verdict": "blocked", "summary": "s"})}, "preprod", "preprod validator blocked"),
    ("low", {"STUB_CHECKS": "red"}, "merge", "PR #9 not merged: CI is red"),
])
def test_block_paths_are_held_for_the_resolver(runner, setup, env, stage, title):
    if setup == "review":
        key = awaiting_review(runner, fix_rounds=3)
    elif setup == "preprod":
        key = on_preprod(runner)
    else:
        runner.register("engineerfamily", deploy=None)
        key = "engineerfamily/x"
        runner.queue("add", key)
    runner(**env)
    assert runner.status(key) == "awaiting-resolve", runner.runs_log() + runner.out.stderr
    assert notices(runner) == []
    assert runner.queue("get", key, "block_stage").stdout.strip() == stage
    assert title in runner.queue("get", key, "block_title").stdout


def test_resolver_dry_run_changes_nothing(runner):
    key = out_of_attempts(runner)
    runner(AGENT_DRY_RUN="1")
    assert f"dry run: would run the resolver for {key}" in runner.runs_log()
    assert runner.status(key) == "awaiting-resolve" and resolver_calls(runner) == []
    assert runner.queue("get", key, "resolve_tried").returncode == 1


def test_resolver_usage_limit_gives_the_try_back(runner):
    key = out_of_attempts(runner)
    runner(STUB_RESOLVE_LIMIT="1")
    assert runner.status(key) == "awaiting-resolve", runner.runs_log()
    assert runner.queue("get", key, "resolve_tried").returncode == 1
    assert "usage limit hit" in runner.runs_log() and notices(runner) == []


def usage_stub(runner, code: int, out: str, then: tuple[int, str] | None = None) -> None:
    """usage.py check: prints `out` and exits `code`; with `then`, only the first call does, and later calls use `then`.
    Other subcommands (`cost`) print nothing."""
    later = then or (code, out)
    (runner.code / "usage.py").write_text(
        "import os, sys\nsys.argv[1] == 'check' or sys.exit(0)\n"
        "f = os.environ['STUB_LOG'] + '.usage'\nn = os.path.exists(f)\nopen(f, 'a').write('x')\n"
        f"code, out = {later!r} if n else {(code, out)!r}\nprint(out)\nsys.exit(code)\n")


def paused_hours(runner) -> float:
    until = json.loads((runner.state / "queue.json").read_text())["paused_until"]
    return (datetime.fromisoformat(until) - datetime.now(timezone.utc)).total_seconds() / 3600


@pytest.mark.parametrize(("code", "out", "hours", "says"), [
    (10, "weekly cap: 95% ≥ 90%\n30.5", 30.5, "usage limit hit, weekly cap: 95% ≥ 90%; queue paused 30.5h"),
    (11, "usage unknown: probe failed", 5, "usage limit hit, queue paused 5h (usage gate: usage unknown: probe failed)"),
])
def test_usage_limit_exit_pauses_for_the_gate(runner, code, out, hours, says):
    runner.register("engineerfamily")
    key = "engineerfamily/x"
    runner.queue("add", key)
    usage_stub(runner, 0, "usage ok", then=(code, out))  # the implementer starts; the limit exit asks again
    runner(STUB_LIMIT="1")
    assert runner.status(key) == "queued", runner.runs_log()
    assert paused_hours(runner) == pytest.approx(hours, abs=0.05)
    assert says in runner.runs_log()


def test_usage_gate_refusal_logs_rule_and_hours(runner):
    runner.register("engineerfamily")
    key = "engineerfamily/x"
    runner.queue("add", key)
    usage_stub(runner, 10, "weekly pacing: 52% > 46% allowed\n7.25")
    runner()
    assert not claude_calls(runner)
    assert f"{key}: not started, weekly pacing: 52% > 46% allowed; queue paused 7.25h" in runner.runs_log()
    assert paused_hours(runner) == pytest.approx(7.25, abs=0.05)


def test_fresh_attempts_requeue_clears_stage_counters(runner):
    key = on_preprod(runner, preprod_verdict="changes", preprod_attempts=1, review_attempts=1, resume=1)
    runner.queue("set", key, "status=blocked", "attempts=2")
    assert runner.queue("requeue", key, "--note", "flaky", "--fresh-attempts").stdout.strip() == "queued"
    assert runner.queue("get", key, "attempts").stdout.strip() == "0"
    for field in ("resume", "review_attempts", "preprod_verdict", "preprod_attempts"):
        assert runner.queue("get", key, field).returncode == 1, field


def body_edits(runner, tmp_path):
    edits = [c for c in runner.calls() if c.startswith("gh pr edit 9") and "--body-file" in c]
    body = (tmp_path / "stub.log.body").read_text() if (tmp_path / "stub.log.body").exists() else ""
    return edits, body


def test_review_changes_records_fields_and_edits_the_pr_body_once(runner, tmp_path):
    key = awaiting_review(runner, attempts=1)
    runner(STUB_REVIEW=verdict("changes", "Task 3 permissions are too wide. More."))
    get = lambda field: runner.queue("get", key, field).stdout.strip()
    assert (get("review_verdict"), get("review_summary"), get("rerun")) == ("changes", "Task 3 permissions are too wide. More.", "review")
    edits, body = body_edits(runner, tmp_path)
    assert len(edits) == 1, runner.calls()
    assert "**Runner status:** 🔁 Validator review: asked for changes (Task 3 permissions are too wide); " \
           "implementer re-run queued, fix round 1/3" in body
    assert body.rstrip().endswith("## Human test steps\n1. a\n2. b")


def test_preprod_approve_records_fields_and_edits_the_pr_body_once(runner, tmp_path):
    key = on_preprod(runner, review_verdict="approve", tier="review")
    runner(STUB_PREPROD=preprod_verdict("approve", left=["2. check the email"]))
    get = lambda field: runner.queue("get", key, field).stdout.strip()
    assert get("preprod_comment") == "https://github.com/o/x/pull/9#issuecomment-1"
    assert get("left_count") == "1" and get("left_issue") == "https://github.com/o/inbox/issues/5"
    assert get("merged_at").startswith("20")
    edits, body = body_edits(runner, tmp_path)
    assert len(edits) == 1, runner.calls()
    assert "**Runner status:** ✅ Merged; 1 steps left for you (https://github.com/o/inbox/issues/5)" in body
    assert "4. ✅ Second validator runs the Human test steps on preprod and posts a checklist: passed " \
           "(https://github.com/o/x/pull/9#issuecomment-1)" in body
    assert get("pr_status_final") == "1"


def test_blocked_notice_url_is_recorded(runner):
    key = awaiting_review(runner, fix_rounds=3)
    runner(AGENT_RESOLVE="0", STUB_REVIEW=verdict("changes"))
    assert runner.status(key) == "blocked"
    assert runner.queue("get", key, "notice").stdout.strip() == "https://github.com/o/inbox/issues/5"
    assert runner.queue("get", key, "issue").returncode == 1  # the agent-question field is left alone


def test_dry_run_syncs_without_editing(runner):
    awaiting_review(runner)
    runner(AGENT_DRY_RUN="1")
    assert not any(c.startswith("gh pr edit") for c in runner.calls())


def test_desktop_dispatch_owner_leaves_the_vps_timer_only_expiry(runner):
    runner.register("engineerfamily")
    runner.queue("add", "x", "--repo", "engineerfamily")
    out = runner(AGENT_RUNNER_DISPATCH="desktop")
    assert out.returncode == 0
    # The fixture's inbox.py stub logs when qc.py imports it, so this is the one `qc.py expire` run.
    assert runner.calls() == ["inbox expire"]
    assert runner.status("engineerfamily/x") == "queued"


def test_desktop_tick_is_refused_while_the_vps_dispatches(runner):
    out = runner(AGENT_RUNNER_SOURCE="desktop")
    assert out.returncode == 1
    assert "desktop dispatch refused: VPS dispatch still selected" in runner.runs_log()


def test_desktop_tick_runs_the_normal_tick_when_the_desktop_dispatches(runner):
    runner(AGENT_RUNNER_SOURCE="desktop", AGENT_RUNNER_DISPATCH="desktop", AGENT_DRY_RUN="1")
    assert "dry run: nothing due" in runner.runs_log()
