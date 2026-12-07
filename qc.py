#!/usr/bin/env python3
"""The unattended browser-QC loop: a round-limited loop the owner opens, and the release batch the runner stages on preprod.

Usage:
  qc.py open --repo R [--rounds N]   open a loop (1-5 rounds, default 3); refused while one is open (the owner's)
  qc.py close [--why TEXT]           tear down any staged batch, then close the loop (the owner's)
  qc.py status [--json]              the loop, its staged batch and its history
  qc.py stage <tag>                  stage release batch <tag> on preprod (the runner's)
  qc.py teardown [--why TEXT]        take the staged batch off preprod (the runner's)

State is `$AGENT_RUNNER_STATE/qc/loop.json` (0600). Each change gets a `qc:` line in runs.log. Staging only ever runs the
site's `preprod-deploy` and `preprod-down` (plan qc-loop-1-stage), in the site's dev clone (AGENT_REPO in
~/.config/agent-runner/repos/<repo>.env). `stage` and `teardown` hold `browser-qc.lock` while they change preprod, as
scripts/browser-qc-session.sh does for its whole session, and that script refuses while a batch is staged here, so the
two never both drive preprod. Exit codes: 0 ok, 1 failed or refused, 2 usage, 4 the lock is held (an interactive
session is running). Standard library only.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

MAX_ROUNDS = 5
LOCKED = 4
TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
CHECKOUTS = ("engineerfamily", "Strelitzia", "Wordle", "xmas-gifts")  # /srv/<name>-preprod, as browser-qc-session.sh
SRV = Path("/srv")
HEALTH_TRIES, HEALTH_DELAY = 6, 10  # as preprod.sh's health_check


class Fail(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def qc_dir() -> Path:
    path = config.state_dir() / "qc"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def loop_path() -> Path:
    return qc_dir() / "loop.json"


def load() -> dict | None:
    """The loop, open or closed, or None if there has never been one."""
    path = loop_path()
    return json.loads(path.read_text()) if path.is_file() else None


def save(loop: dict) -> None:
    """Write loop.json atomically with 0600 permissions."""
    path = loop_path()
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(loop, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def open_loop() -> dict:
    loop = load()
    if loop is None or loop.get("closed"):
        raise Fail("no QC loop is open (the owner opens one: agent-runner qc open --repo R)")
    return loop


def log(msg: str) -> None:
    """A `qc:` line in runs.log, and the same on stdout."""
    path = config.state_dir() / "runs.log"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(f"{iso(now())} qc: {msg}\n")
    print(f"qc: {msg}")


def stage_log() -> Path:
    """Deploy and seed output (docker build logs, and the seed member) goes here, not to runs.log."""
    path = qc_dir() / "stage.log"
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    return path


@contextmanager
def preprod_lock():
    """`browser-qc.lock`, non-blocking: an owner's interactive session always wins."""
    fd = os.open(config.state_dir() / "browser-qc.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Fail("a browser QC session holds browser-qc.lock; preprod is left alone", LOCKED) from None
    try:
        yield
    finally:
        os.close(fd)


def site_dir(name: str) -> Path:
    path = config.repo_env(name).get("AGENT_REPO")
    if not path or not Path(path).is_dir():
        raise Fail(f"{name}: no AGENT_REPO clone in ~/.config/agent-runner/repos/{name}.env")
    return Path(path)


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)


def site_config(name: str, path: Path) -> config.RunnerConfig:
    """The site's runner.toml from origin/<base> (as versions.open_repo), through config.py's prod guard."""
    git(path, "fetch", "-q", "--tags", "origin")
    head = git(path, "rev-parse", "--abbrev-ref", "origin/HEAD").stdout.strip() \
        or f"origin/{config.repo_env(name).get('AGENT_BASE') or 'main'}"
    text = git(path, "show", f"{head}:agents/runner.toml")
    if text.returncode != 0:
        raise Fail(f"{name}: no agents/runner.toml on {head}")
    with tempfile.NamedTemporaryFile("w", suffix=".toml") as f:
        f.write(text.stdout)
        f.flush()
        try:
            return config.load(Path(f.name))
        except config.ConfigError as exc:
            raise Fail(f"{name}: runner.toml refused: {exc}") from exc


class StepFailed(Exception):
    pass


def run_step(cmd: list[str]) -> None:
    with stage_log().open("a") as out:
        if subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT).returncode != 0:
            raise StepFailed(f"exit non-zero (see {stage_log()})")


def make(path: Path, *args: str) -> None:
    run_step(["make", "-C", str(path), *args])


def health(cfg: config.RunnerConfig, env: dict[str, str]) -> None:
    """Every [preprod] health URL, as preprod.sh's health_check: 6 tries 10 s apart, with the repo's netrc."""
    if cfg.preprod is None:
        return
    netrc = env.get(cfg.preprod.netrc_env)
    for check in cfg.preprod.health:
        for attempt in range(1, HEALTH_TRIES + 1):
            out = subprocess.run(["curl", "-sS", "--max-time", "20", *(["--netrc-file", netrc] if netrc else []),
                                  "-w", "\n%{http_code}", check.url], capture_output=True, text=True)
            body, _, code = (out.stdout + out.stderr).rpartition("\n")
            if check.json_ok:
                if code == "200" and re.search(r'"ok"\s*:\s*true', body):
                    break
            elif code == str(check.status or 200):
                break
            if attempt == HEALTH_TRIES:
                raise StepFailed(f"{check.url} returned {code}")
            time.sleep(HEALTH_DELAY)


def commits() -> dict[str, str]:
    found = {}
    for name in CHECKOUTS:
        out = git(SRV / f"{name}-preprod", "rev-parse", "HEAD")
        if out.returncode != 0:
            raise StepFailed(f"no HEAD in {SRV / f'{name}-preprod'}")
        found[name] = out.stdout.strip()
    return found


def cmd_stage(tag: str) -> int:
    if not TAG_RE.match(tag):
        raise Fail(f"stage takes a vX.Y.Z tag, not {tag!r}", 2)
    loop = open_loop()
    name = loop["repo"]
    path = site_dir(name)
    cfg = site_config(name, path)
    if git(path, "ls-remote", "--exit-code", "--tags", "origin", f"refs/tags/{tag}").returncode != 0:
        raise Fail(f"{tag} is not a tag on {name}'s origin")
    env = config.repo_env(name)
    qc_cfg = cfg.qc or config.Qc()
    seed = None
    if qc_cfg.seed:
        member = env.get("QC_SEED_MEMBER")
        if not member and "{member}" in qc_cfg.seed:
            raise Fail(f"[qc] seed needs QC_SEED_MEMBER in ~/.config/agent-runner/repos/{name}.env")
        seed = qc_cfg.seed.replace("{member}", shlex.quote(member or ""))
    with preprod_lock():
        loop = open_loop()  # again, under the lock
        if loop.get("batch"):
            raise Fail(f"{loop['batch']['tag']} is already staged; tear it down first")
        log(f"staging {tag} on preprod for {name}")
        step = "deploy"
        try:
            make(path, "preprod-deploy", f"ref={tag}")  # children float at their newest tags (plan Decision 2)
            if seed:
                step = "seed"
                run_step(["bash", "-c", seed])
            step = "health"
            health(cfg, env)
            step = "commits"
            found = commits()
        except StepFailed as exc:
            down = "preprod is down"
            try:
                make(path, "preprod-down")
            except StepFailed:
                down = f"preprod-down failed too: run make -C {path} preprod-down"
            log(f"staging {tag} failed at {step}: {exc}; {down}")
            raise Fail(f"stage failed at {step}") from exc
        staged = now()
        loop["batch"] = {"tag": tag, "commits": found, "staged": iso(staged),
                         "expires": iso(staged + timedelta(minutes=qc_cfg.ttl_minutes)), "issue": None}
        save(loop)
    log(f"staged {tag} on preprod until {loop['batch']['expires']}")
    return 0


def cmd_open(repo: str, rounds: int) -> int:
    if not config.NAME_RE.match(repo):
        raise Fail(f"bad repo name: {repo}", 2)
    if not 1 <= rounds <= MAX_ROUNDS:
        raise Fail(f"--rounds must be 1-{MAX_ROUNDS}", 2)
    old = load()
    if old is not None and not old.get("closed"):
        raise Fail(f"a QC loop for {old['repo']} is already open (since {old['opened']}); close it first")
    if old is not None:  # keep the closed loop's record
        os.replace(loop_path(), qc_dir() / f"loop-{old['opened'].replace(':', '')}.json")
    save({"repo": repo, "rounds": rounds, "round": 0, "opened": iso(now()), "batch": None, "history": [],
          "closed": None})
    log(f"opened a loop for {repo}, {rounds} round(s)")
    return 0


def cmd_teardown(why: str | None) -> int:
    loop = open_loop()
    if loop.get("batch") is None:
        print("qc: nothing staged")
        return 0
    path = site_dir(loop["repo"])
    with preprod_lock():
        loop = open_loop()
        batch = loop.get("batch")
        if batch is None:
            print("qc: nothing staged")
            return 0
        try:
            make(path, "preprod-down")
        except StepFailed as exc:
            log(f"teardown of {batch['tag']} failed: {exc}; it stays staged")
            raise Fail(f"preprod-down failed: run make -C {path} preprod-down, then qc teardown again") from exc
        loop["batch"] = None
        save(loop)
    log(f"tore down {batch['tag']}" + (f": {why}" if why else ""))
    return 0


def cmd_close(why: str | None) -> int:
    loop = open_loop()
    if loop.get("batch"):
        cmd_teardown(why or "loop closed")
        loop = load()
    loop["closed"] = {"at": iso(now()), "why": why or "closed by the owner"}
    save(loop)
    log(f"closed the {loop['repo']} loop: {loop['closed']['why']}")
    return 0


def cmd_status(as_json: bool) -> int:
    loop = load()
    if as_json:
        print(json.dumps(loop, indent=2))
        return 0
    if loop is None:
        print("No QC loop yet.")
        return 0
    state = f"closed {loop['closed']['at']} ({loop['closed']['why']})" if loop.get("closed") else "open"
    print(f"QC loop for {loop['repo']}: {state}; round {loop['round']} of {loop['rounds']}, opened {loop['opened']}")
    batch = loop.get("batch")
    if batch:
        print(f"Staged: {batch['tag']} at {batch['staged']}, expires {batch['expires']}")
        for name, sha in batch.get("commits", {}).items():
            print(f"  {name} {sha}")
        if batch.get("issue"):
            print(f"  issue {batch['issue']}")
    else:
        print("Nothing staged.")
    for h in loop.get("history", []):
        print(f"Round {h['round']}: {h['tag']} {h['verdict']}" + (f" {h['issue']}" if h.get("issue") else ""))
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="qc.py", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    o.add_argument("--repo", required=True)
    o.add_argument("--rounds", type=int, default=3)
    c = sub.add_parser("close")
    c.add_argument("--why")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    st = sub.add_parser("stage")
    st.add_argument("tag")
    t = sub.add_parser("teardown")
    t.add_argument("--why")
    args = p.parse_args(argv)
    try:
        if args.cmd == "open":
            return cmd_open(args.repo, args.rounds)
        if args.cmd == "close":
            return cmd_close(args.why)
        if args.cmd == "status":
            return cmd_status(args.json)
        if args.cmd == "stage":
            return cmd_stage(args.tag)
        return cmd_teardown(args.why)
    except Fail as exc:
        print(f"qc: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
