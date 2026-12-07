#!/usr/bin/env python3
"""The unattended browser-QC loop: a round-limited loop the owner opens, and the release batch the runner stages on preprod.

Usage:
  qc.py open --repo R [--rounds N]   open a loop (1-5 rounds, default 3); refused while one is open (the owner's)
  qc.py close [--why TEXT]           tear down any staged batch, then close the loop (the owner's)
  qc.py status [--json]              the loop, its staged batch and its history
  qc.py stage <tag>                  stage release batch <tag> on preprod (the runner's)
  qc.py teardown [--why TEXT]        take the staged batch off preprod (the runner's)

State is `$AGENT_RUNNER_STATE/qc/loop.json` (0600). Each change gets a `qc:` line in runs.log. Staging only ever runs the
site's `preprod-deploy` and `preprod-down` (plan qc-loop-1-stage). Exit codes: 0 ok, 1 failed or refused, 2 usage.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

MAX_ROUNDS = 5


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
    batch = loop.get("batch")
    if batch is None:
        print("qc: nothing staged")
        return 0
    loop["batch"] = None
    save(loop)
    log(f"tore down {batch['tag']}" + (f": {why}" if why else ""))
    return 0


def cmd_stage(tag: str) -> int:
    raise Fail("stage: not implemented yet")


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
