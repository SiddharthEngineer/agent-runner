#!/usr/bin/env python3
"""The unattended browser-QC loop: a round-limited loop the owner opens, and the release batch the runner stages on preprod.

Usage:
  qc.py open --repo R [--rounds N]   open a loop (1-5 rounds, default 3); refused while one is open (the owner's)
  qc.py close [--why TEXT]           tear down any staged batch, then close the loop (the owner's)
  qc.py status [--json]              the loop, its staged batch and its history
  qc.py stage <tag>                  stage release batch <tag> on preprod (the runner's)
  qc.py teardown [--why TEXT]        take the staged batch off preprod (the runner's)
  qc.py tick                         move an open loop on by at most one step (run.sh, every tick; plan qc-loop-2-rounds)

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
import tomllib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402
import inbox  # noqa: E402
import versions  # noqa: E402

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


@contextmanager
def state_lock():
    """Serialize loop transitions separately from the potentially long build lock."""
    fd = os.open(qc_dir() / "loop.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load() -> dict | None:
    """The loop, open or closed, or None if there has never been one."""
    path = loop_path()
    return json.loads(path.read_text()) if path.is_file() else None


def save(loop: dict) -> None:
    write_record(loop_path(), loop)


def write_record(path: Path, data: dict) -> None:
    """Write a QC record atomically with 0600 permissions."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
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
    """Deploy output (docker build logs) goes here, not to runs.log. Seed output goes nowhere (run_step)."""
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


def fetched_head(name: str, path: Path) -> str:
    """Fetch the clone (tags too) and return its origin/<base> (as versions.open_repo)."""
    git(path, "fetch", "-q", "--tags", "origin")
    return git(path, "rev-parse", "--abbrev-ref", "origin/HEAD").stdout.strip() \
        or f"origin/{config.repo_env(name).get('AGENT_BASE') or 'main'}"


def site_config(name: str, path: Path) -> config.RunnerConfig:
    """The site's runner.toml from origin/<base> (as versions.open_repo), through config.py's prod guard."""
    head = fetched_head(name, path)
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


def run_step(cmd: list[str], discard: bool = False) -> None:
    """Run one staging step. With <discard>, its output reaches no log: the seed's make echoes the member and its
    script can print it, and addresses and local env values never go in a log. Its failure stays generic."""
    if discard:
        if subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            raise StepFailed("exit non-zero (seed output is discarded)")
        return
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
            make(path, "preprod-deploy", f"ref={tag}", "pinned=1")
            if seed:
                step = "seed"
                run_step(["bash", "-c", seed], discard=True)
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
                         "expires": iso(staged + timedelta(minutes=qc_cfg.ttl_minutes)), "issue": None, "pinned": True}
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


# --- tick: the loop's rounds (plan qc-loop-2-rounds) ---

IN_FLIGHT = ("queued", "running", "awaiting-review")
SKILL = "skills/engineerfamily-browser-qc/SKILL.md in SiddharthEngineer/agent-runner"
REPORT = "## Browser QC:"
VERDICT_RE = re.compile(r"\*\*Verdict:\*\*\s*`?(approve|changes|blocked)\b", re.I)
MAX_FINDINGS = 1500


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def remote_tags(path: Path) -> list[str]:
    """The vX.Y.Z tags on the clone's origin, oldest version first."""
    out = git(path, "ls-remote", "--tags", "--refs", "origin", "v*")
    if out.returncode != 0:
        raise Fail(f"git ls-remote failed in {path}")
    return versions.tag_sort([line.rpartition("refs/tags/")[2] for line in out.stdout.splitlines()])


def child_names(path: Path, head: str) -> list[str]:
    """The runner repo names of the site's components (`repo = "Owner/Name"` in components.toml, lower-cased)."""
    text = git(path, "show", f"{head}:components.toml")
    if text.returncode != 0:
        return []
    try:
        data = tomllib.loads(text.stdout)
    except tomllib.TOMLDecodeError:
        log(f"components.toml on {head} doesn't parse; children are left out")
        return []
    return sorted({str(t["repo"]).rpartition("/")[2].lower() for t in data.values()
                   if isinstance(t, dict) and t.get("repo")})


def child_clone(name: str) -> Path | None:
    path = config.repo_env(name).get("AGENT_REPO") if config.NAME_RE.match(name) else None
    return Path(path) if path and Path(path).is_dir() else None


def in_flight(repos: set[str]) -> list[str]:
    """Queue items of <repos> still being built or reviewed. Read directly: buildqueue fixes its state dir on import."""
    path = config.state_dir() / "queue.json"
    items = json.loads(path.read_text()).get("items", {}) if path.is_file() else {}
    return sorted(key for key, it in items.items()
                  if (it.get("repo") or "").lower() in repos and it.get("status") in IN_FLIGHT)


def newer(tag: str | None, old: str | None) -> bool:
    return bool(tag) and (old is None or versions.version(tag) > versions.version(old))


def merged(path: Path, since: str | None, tag: str) -> list[str]:
    """PR and direct commit subjects on the first-parent line up to the tag."""
    rng = [f"{since}..{tag}"] if since else ["-n", "20", tag]
    out = git(path, "log", "--first-parent", "--format=%h %s", *rng)
    return out.stdout.splitlines() if out.returncode == 0 else []


def notify(loop: dict, title: str, body: str) -> None:
    """An agent-notice issue labelled with the site. A failed notice is logged; it never fails the tick."""
    try:
        _, url = inbox.open_issue(f"[qc {loop['repo']}] {title}", body, "agent-notice", loop["repo"])
        log(f"notice: {title} ({url})")
    except (subprocess.CalledProcessError, OSError) as exc:
        log(f"notice failed ({title}): {exc}")


def issue_number(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[1]


def ready_body(loop: dict, batch: dict) -> str:
    kids = batch.get("children") or {}
    lines = [f"Browser QC for **{loop['repo']} {batch['tag']}**, round {batch['round']} of {loop['rounds']}.", "",
             "**Commits on preprod:**", *(f"- {n} `{sha}`" for n, sha in batch.get("commits", {}).items())]
    if kids:
        lines += ["", "**Child pins:** " + ", ".join(f"{n} {t}" for n, t in kids.items())]
    lines += ["", "**Changes since the last tested tag:**"]
    prs = batch.get("prs") or {}
    lines += [f"- {n}: {s}" for n, subjects in prs.items() for s in subjects] or ["- none found"]
    lines += ["", f"**Expires:** {batch['expires']}; the runner tears preprod down then.", "",
              f"Run {SKILL} in loop mode. Post the `{REPORT} {batch['tag']} (round {batch['round']} of "
              f"{loop['rounds']})` report here, then close this issue. Push fix plans with `**Queue:** yes`."]
    return "\n".join(lines)


def open_ready(loop: dict, batch: dict) -> int:
    try:
        _, url = inbox.open_issue(f"[qc {loop['repo']}] {batch['tag']}: round {batch['round']} of {loop['rounds']}",
                                  ready_body(loop, batch), "qc-ready", loop["repo"])
    except (subprocess.CalledProcessError, OSError) as exc:
        log(f"opening the qc-ready issue for {batch['tag']} failed ({exc}); the next tick tries again")
        return 1
    loop = open_loop()
    loop["batch"]["issue"] = url
    save(loop)
    log(f"round {batch['round']} of {loop['rounds']}: {batch['tag']} is ready for browser QC: {url}")
    return 0


def read_report(comments: list, tag: str, round_number: int) -> tuple[str, str]:
    """(verdict, findings) from the last trusted `## Browser QC:` comment; no report is `blocked`."""
    replies, _ = inbox.answer_comments(comments, inbox.trusted_authors())
    reports = [body for body in replies if body.lstrip().startswith(REPORT)]
    if not reports:
        return "blocked", "No `## Browser QC:` report by a trusted author on the issue."
    report = reports[-1].lstrip()
    heading = report.splitlines()[0].strip()
    if not re.fullmatch(rf"{REPORT} {re.escape(tag)} \(round {round_number} of [1-9][0-9]*\)", heading):
        return "blocked", f"Browser QC report does not match {tag} round {round_number}."
    m = VERDICT_RE.search(report)
    found, keep = [], False
    for line in report.splitlines():
        if line.startswith("**Findings:**"):
            keep = True
            line = line[len("**Findings:**"):]
        elif keep and line.startswith("**"):
            break
        if keep and line.strip():
            found.append(line.strip())
    findings = "\n".join(found)
    if len(findings) > MAX_FINDINGS:
        findings = findings[:MAX_FINDINGS] + " …[cut; see the issue]"
    return (m[1].lower() if m else "blocked"), findings


def verify_release(tag: str) -> None:
    """Require approved browser evidence for the site tag and every pinned commit."""
    if not TAG_RE.fullmatch(tag):
        raise Fail("verify-release requires a version tag")
    receipt = qc_dir() / f"approved-{tag}.json"
    if not receipt.is_file():
        raise Fail(f"no approved browser QC receipt for {tag}")
    approval = json.loads(receipt.read_text())
    site = site_dir("engineerfamily")
    manifest = git(site, "show", f"refs/tags/{tag}:components.toml")
    if manifest.returncode:
        raise Fail(f"cannot read component pins for {tag}")
    pins = [("engineerfamily", "origin", tag)]
    for component in tomllib.loads(manifest.stdout).values():
        repo = component["repo"]
        pins.append((repo.rsplit("/", 1)[-1], f"https://github.com/{repo}.git", component["tag"]))
    expected = {}
    for name, remote, pin in pins:
        ref = f"refs/tags/{pin}"
        result = git(site, "ls-remote", "--exit-code", remote, ref, f"{ref}^{{}}")
        refs = dict(line.split()[::-1] for line in result.stdout.splitlines())
        sha = refs.get(f"{ref}^{{}}", refs.get(ref))
        if result.returncode or not sha:
            raise Fail(f"cannot resolve {name} {pin} on its origin")
        expected[name.lower()] = sha
    tested = {name.lower(): sha for name, sha in approval["commits"].items()}
    if expected != tested:
        raise Fail(f"approved browser QC commits do not match {tag} and its pins")


def finish(loop: dict, batch: dict, verdict: str, findings: str) -> None:
    """Record the torn-down batch's verdict, then close the loop with one notice, or wait for the next tag."""
    loop = open_loop()
    loop["history"].append({"round": batch["round"], "tag": batch["tag"], "verdict": verdict,
                            "issue": batch.get("issue"), "children": batch.get("children") or {},
                            "findings": findings, "at": iso(now())})
    tag, link = batch["tag"], f"\n\nQC issue: {batch['issue']}" if batch.get("issue") else ""
    if verdict == "approve":
        if batch.get("commits") and batch.get("pinned") and loop["repo"] == "engineerfamily":
            write_record(qc_dir() / f"approved-{tag}.json", {"commits": batch["commits"], "issue": batch.get("issue")})
        why, title = f"{tag} approved", f"{tag} approved by browser QC"
        body = (f"{tag} approved by browser QC; release with `make prod-release v={tag}` after its go-live steps."
                + link)
    elif verdict == "expired":
        why, title = f"{tag} expired", f"{tag}: browser QC expired"
        body = (f"Nobody closed the qc-ready issue for {tag} before {batch['expires']}, so preprod is down and the "
                f"loop is closed. Open a new one with `agent-runner qc open --repo {loop['repo']}`." + link)
    elif batch["round"] >= loop["rounds"]:
        why, title = f"last round: {tag} {verdict}", f"{tag}: {verdict} after the last round"
        body = (f"Round {batch['round']} of {loop['rounds']} ended with `{verdict}`, so the loop is closed.\n\n"
                f"**Open findings:**\n{findings or 'none listed'}" + link)
    else:
        save(loop)
        log(f"round {batch['round']}: {tag} {verdict}; waiting for a newer tag")
        return
    loop["closed"] = {"at": iso(now()), "why": why}
    save(loop)
    log(f"closed the {loop['repo']} loop: {why}")
    notify(loop, title, body)


def tick_batch(loop: dict, batch: dict) -> int:
    batch.setdefault("round", loop["round"])  # a batch staged by hand with `qc stage`
    state, comments = "OPEN", []
    if batch.get("issue"):
        try:
            data = json.loads(inbox.gh("issue", "view", issue_number(batch["issue"]), "--repo", inbox.repo(),
                                       "--json", "state,comments"))
            state, comments = data.get("state", "OPEN"), data.get("comments") or []
        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            log(f"reading {batch['issue']} failed: {exc}")
    tag = batch["tag"]
    if state == "CLOSED":
        verdict, findings = read_report(comments, tag, batch["round"])
        cmd_teardown(f"browser QC verdict {verdict}")
        finish(loop, batch, verdict, findings)
        return 0
    if now() >= parse_iso(batch["expires"]):
        cmd_teardown(f"{tag} expired")
        if batch.get("issue"):
            try:
                inbox.gh("issue", "comment", issue_number(batch["issue"]), "--repo", inbox.repo(), "--body",
                         f"{tag} expired at {batch['expires']}; preprod is down.\n\n{inbox.MARKER}")
                inbox.gh("issue", "close", issue_number(batch["issue"]), "--repo", inbox.repo())
            except (subprocess.CalledProcessError, OSError) as exc:
                log(f"closing {batch['issue']} failed: {exc}")
        finish(loop, batch, "expired", "")
        return 0
    if not batch.get("issue"):
        return open_ready(loop, batch)  # staged, but opening its issue failed last tick
    return 0


def tick_next(loop: dict) -> int:
    """Stage the newest site tag if it is newer than the last tested batch and nothing is in flight."""
    if loop["round"] >= loop["rounds"]:
        return 0
    name = loop["repo"]
    path = site_dir(name)
    head = fetched_head(name, path)
    kids = child_names(path, head)
    busy = in_flight({name.lower(), *kids})
    if busy:
        return 0
    site_tags = remote_tags(path)
    if not site_tags:
        return 0
    tag = site_tags[-1]
    clones = {k: c for k in kids if (c := child_clone(k)) is not None}
    manifest = git(path, "show", f"refs/tags/{tag}:components.toml")
    if manifest.returncode:
        raise Fail(f"{tag} has no components.toml")
    child_tags = {component["repo"].rpartition("/")[2].lower(): component["tag"]
                  for component in tomllib.loads(manifest.stdout).values()}
    for clone in clones.values():
        git(clone, "fetch", "-q", "--tags", "origin")
    last = loop["history"][-1] if loop["history"] else None
    old_kids = (last or {}).get("children") or {}
    if last and not newer(tag, last["tag"]):
        return 0
    try:
        cmd_stage(tag)
    except Fail as exc:
        loop = open_loop()
        if loop.get("stage_failed") != tag:
            loop["stage_failed"] = tag
            save(loop)
            notify(loop, f"staging {tag} failed",
                   f"Staging {tag} on preprod for browser QC failed: {exc}. The runner tries again every tick, and "
                   "no round is used until it stages (see runs.log and qc/stage.log on the VPS).")
        log(f"staging {tag} blocked ({exc}); trying again next tick")
        return exc.code
    prev = [t for t in site_tags if versions.version(t) < versions.version(tag)]
    prs = {name: merged(path, last["tag"] if last else (prev[-1] if prev else None), tag)}
    for k, t in child_tags.items():
        since = old_kids.get(k)
        if since != t and k in clones:
            prs[k] = merged(clones[k], since, t)
    loop = open_loop()
    loop.pop("stage_failed", None)
    loop["round"] += 1
    loop["batch"].update(round=loop["round"], children=child_tags, prs=prs)
    save(loop)
    return open_ready(loop, loop["batch"])


def cmd_tick() -> int:
    """At most one step: expire or read back the staged batch, or stage the next one (plan qc-loop-2-rounds)."""
    loop = load()
    if loop is None or loop.get("closed"):
        return 0
    batch = loop.get("batch")
    return tick_batch(loop, batch) if batch else tick_next(loop)


def cmd_expire() -> int:
    """Service an expired batch without staging or dispatching other work."""
    loop = load()
    batch = loop and not loop.get("closed") and loop.get("batch")
    if batch and now() >= parse_iso(batch["expires"]):
        return tick_batch(loop, batch)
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
    if len(argv) == 2 and argv[0] == "--verify-release":
        try:
            verify_release(argv[1])
        except (Fail, OSError, ValueError, KeyError) as exc:
            print(f"qc: {exc}", file=sys.stderr)
            return 1
        return 0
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
    sub.add_parser("tick")
    sub.add_parser("expire")
    args = p.parse_args(argv)
    try:
        if args.cmd == "status":
            return cmd_status(args.json)
        if args.cmd in ("tick", "expire"):
            config.load_env()
        with state_lock():
            if args.cmd == "open":
                return cmd_open(args.repo, args.rounds)
            if args.cmd == "close":
                return cmd_close(args.why)
            if args.cmd == "stage":
                return cmd_stage(args.tag)
            if args.cmd == "tick":
                return cmd_tick()
            if args.cmd == "expire":
                return cmd_expire()
            return cmd_teardown(args.why)
    except Fail as exc:
        print(f"qc: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
