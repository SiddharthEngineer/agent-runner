"""Portable desktop scheduler for the VPS runner and optional browser worker."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


HERE = Path(__file__).resolve().parent
DEFAULT_RUNNER = "$HOME/.local/bin/agent-runner"
DEFAULT_UNIT = "agent-runner-desktop-tick"
DISPATCH = """set -eu
unit=__UNIT__
if [ "$(loginctl show-user "$(id -un)" --property=Linger --value)" != yes ]; then
    echo "VPS worker requires systemd user lingering so it survives SSH logout" >&2
    exit 1
fi
if systemctl --user --quiet is-active "$unit.service"; then
    echo "VPS runner tick already active"
    exit 0
fi
if systemd-run --user --quiet --collect --unit="$unit" --setenv=AGENT_RUNNER_SOURCE=desktop \
    __RUNNER__ run; then
    echo "VPS runner tick dispatched"
elif systemctl --user --quiet is-active "$unit.service"; then
    echo "VPS runner tick already active"
else
    exit 1
fi
"""
REMOTE_STATUS = r"""unit=__UNIT__
printf 'linger: %s\n' "$(loginctl show-user "$(id -un)" --property=Linger --value)"
printf 'tick unit: %s\n' "$(systemctl --user is-active "$unit.service" 2>/dev/null || true)"
__RUNNER__ version 2>&1 | sed 's/^/runner: /'
__RUNNER__ qc status 2>&1
__RUNNER__ browser-jobs status 2>&1 | sed 's/^/browser jobs: /'
"""
REMOTE_VERSION = "__RUNNER__ version\n"
RELEASE_TAG = re.compile(r"v\d+\.\d+\.\d+")
# serve() asks main() to start the updated checkout once the lock is released.
RESTART = "restart"


def remote_script(template, runner=DEFAULT_RUNNER, unit=DEFAULT_UNIT):
    """Render a VPS script; the runner path and unit are validated by argparse."""
    return template.replace("__UNIT__", unit).replace("__RUNNER__", f'"{runner}"')


def state_dir():
    return Path(os.environ.get("AGENT_RUNNER_DESKTOP_STATE") or
                Path.home() / ".local/state/agent-runner-desktop")


@contextmanager
def local_lock(state):
    """Hold the same advisory lock for the life of the coordinator process."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "coordinator.lock").open("a+b", buffering=0) as lock:
        if lock.seek(0, os.SEEK_END) == 0:
            lock.write(b"0")
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
        else:
            yield True


def running(state):
    with local_lock(state) as acquired:
        return not acquired


def ssh_script(host, script, **options):
    # Bytes, not text mode: on Windows text mode would send CRLF line endings to the remote shell.
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "sh -s"],
        input=script.encode(), timeout=30, check=False, **options,
    )


def remote_version(host, runner=DEFAULT_RUNNER):
    """The release tag installed on the VPS, or None unless it is exactly vX.Y.Z."""
    result = ssh_script(host, remote_script(REMOTE_VERSION, runner),
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    version = (result.stdout or b"").decode(errors="replace").strip()
    return version if result.returncode == 0 and RELEASE_TAG.fullmatch(version) else None


def git(repo, *argv, timeout=60):
    # Scoped to this checkout only: its code is already the code running here.
    return subprocess.run(
        ["git", "-c", f"safe.directory={Path(repo).as_posix()}", "-C", str(repo), *argv],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        timeout=timeout, check=False, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def commit_of(repo, ref):
    result = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return result.stdout.strip() if result.returncode == 0 else None


def last_line(result):
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


def follow_release(repo, version):
    """Fast-forward main in `repo` to release `version`; never reset, stash or force.

    Returns (updated, result). Anything git refuses leaves the checkout as it was.
    """
    head = commit_of(repo, "HEAD")
    tag = f"refs/tags/{version}"
    if head and head == commit_of(repo, tag):
        return False, f"up to date at {version}"
    # No +: a local tag that differs from origin's is refused, not overwritten.
    fetch = git(repo, "fetch", "--quiet", "--no-tags", "origin", f"{tag}:{tag}", timeout=120)
    if fetch.returncode:
        return False, f"fetch {version} failed: {last_line(fetch)}"
    target = commit_of(repo, tag)
    if head == target:
        return False, f"up to date at {version}"
    branch = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    if branch != "main":
        return False, f"not updating to {version}: checkout is on {branch or 'a detached HEAD'}, not main"
    if git(repo, "merge-base", "--is-ancestor", "HEAD", target).returncode:
        return False, f"not updating to {version}: HEAD is not an ancestor of it"
    merge = git(repo, "merge", "--ff-only", "--quiet", target)
    if merge.returncode:
        return False, f"fast-forward to {version} refused: {last_line(merge)}"
    return True, f"updated to {version}"


def check_update(args, state, repo=HERE):
    """Follow the VPS release; record and log the result. True when the checkout moved."""
    updated = False
    try:
        version = remote_version(args.ssh_host, args.remote_runner)
        if version is None:
            result = "VPS runner version unavailable or not a vX.Y.Z tag"
        else:
            updated, result = follow_release(repo, version)
    except (OSError, subprocess.TimeoutExpired) as exc:
        result = f"check failed: {exc}"
    record_update(state, result)
    return updated


def record_update(state, result):
    path = state / "update.json"
    try:
        previous = json.loads(path.read_text(encoding="utf-8")).get("result")
    except (OSError, ValueError, AttributeError):
        previous = None
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps({
        "checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "result": result,
    }), encoding="utf-8")
    pending.replace(path)
    if result != previous:
        print(f"auto-update: {result}", file=sys.stderr, flush=True)


def tick(host, runner=DEFAULT_RUNNER, unit=DEFAULT_UNIT):
    return ssh_script(host, remote_script(DISPATCH, runner, unit)).returncode


def record_status(state, dispatch, browser):
    path = state / "status.json"
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps({
        "last_tick": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "vps_dispatch": dispatch,
        "browser_worker": browser,
    }), encoding="utf-8")
    pending.replace(path)


def serve(args, state):
    # Retry briefly: a restarting coordinator or a `start` probe may hold the lock for a moment.
    for _ in range(10):
        with local_lock(state) as acquired:
            if acquired:
                return serve_locked(args, state)
        time.sleep(0.2)
    print("Desktop coordinator already running", file=sys.stderr)
    return 1


def serve_locked(args, state):
    stop = state / "stop"
    stop.unlink(missing_ok=True)
    (state / "status.json").unlink(missing_ok=True)
    browser = None
    next_tick = 0
    try:
        while not stop.exists():
            now = time.monotonic()
            if now >= next_tick:
                dispatch = "failed"
                try:
                    if tick(args.ssh_host, args.remote_runner, args.unit) == 0:
                        dispatch = "accepted or already active"
                    else:
                        print("VPS dispatch failed; will retry", file=sys.stderr, flush=True)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    print(f"VPS dispatch failed; will retry: {exc}", file=sys.stderr, flush=True)
                # Restart only between browser jobs, so a claimed job is never cut short.
                if (args.auto_update and (browser is None or browser.poll() is not None)
                        and check_update(args, state)):
                    return RESTART
                browser_status = "disabled"
                if args.browser_command_file:
                    previous = browser.poll() if browser is not None else 0
                    browser_status = "running" if previous is None else f"last exit {previous}"
                if args.browser_command_file and (browser is None or browser.poll() is not None):
                    browser = subprocess.Popen([
                        sys.executable, str(HERE / "browser_worker.py"), "tick",
                        "--host", args.ssh_host, "--worker", args.browser_worker,
                        "--command-file", str(args.browser_command_file.resolve()),
                        "--remote-runner", args.remote_runner,
                    ])
                    if previous == 0:
                        browser_status = "tick launched"
                record_status(state, dispatch, browser_status)
                next_tick = now + args.interval
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        # Let a claimed browser job finish and submit its result during a graceful stop.
        if browser is not None:
            browser.wait()
    return 0


def run_serve(args, state):
    """Serve; after an auto-update, hand over to a fresh detached `serve` of the new code."""
    while True:
        code = serve(args, state)
        if code != RESTART:
            return code
        # serve() has released the lock, so the new process can take it; the lock rules out two.
        if launch(args, state):
            print("auto-update: restarted on the updated checkout", file=sys.stderr, flush=True)
            return 0
        # Keep dispatching with the code already loaded rather than leave no coordinator.
        args.auto_update = False
        record_update(state, "updated, but the new coordinator did not start; "
                             "running the previous code with auto-update off until restarted")


def launch(args, state):
    """Start a detached `serve` and wait until it holds the lock."""
    command = [sys.executable, str(Path(__file__).resolve()), "serve", "--ssh-host",
               args.ssh_host, "--interval", str(args.interval),
               "--remote-runner", args.remote_runner, "--unit", args.unit]
    if args.browser_command_file:
        command += ["--browser-command-file", str(args.browser_command_file.resolve()),
                    "--browser-worker", args.browser_worker]
    if not args.auto_update:
        command.append("--no-auto-update")
    options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    with (state / "coordinator.log").open("ab") as stream:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stream,
                                 stderr=subprocess.STDOUT, **options)
    for _ in range(50):
        if running(state):
            return True
        if child.poll() is not None:
            return False
        time.sleep(0.1)
    return False


def start(args, state):
    if running(state):
        print("Desktop coordinator already running")
        return 0
    log = state / "coordinator.log"
    if launch(args, state):
        print(f"Desktop coordinator running. Log: {log}")
        return 0
    print(f"Desktop coordinator did not start. See {log}", file=sys.stderr)
    return 1


def ssh_host(value):
    if not re.fullmatch(r"(?:[\w.-]+@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
        raise argparse.ArgumentTypeError("use an SSH host alias or [user@]hostname")
    return value


def remote_runner(value):
    if value != DEFAULT_RUNNER and not re.fullmatch(r"/[\w./-]+", value):
        raise argparse.ArgumentTypeError("use an absolute path on the VPS")
    return value


def unit_name(value):
    if not re.fullmatch(r"agent-runner-[a-z0-9-]{1,40}", value):
        raise argparse.ArgumentTypeError("unit names start with agent-runner-")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "serve", "tick", "status"):
        command = commands.add_parser(name)
        command.add_argument("--ssh-host", default="vps", type=ssh_host)
        # A rehearsal can point at a temporary runner checkout and its own unit.
        command.add_argument("--remote-runner", default=DEFAULT_RUNNER, type=remote_runner)
        command.add_argument("--unit", default=DEFAULT_UNIT, type=unit_name)
        if name == "status":
            command.add_argument("--remote", action="store_true",
                                 help="also show the VPS tick unit, QC batch and browser claim")
        elif name != "tick":
            # Match the VPS cron cadence: each tick polls GitHub for every registered repo.
            command.add_argument("--interval", default=300, type=int)
            command.add_argument("--browser-command-file", type=Path)
            command.add_argument("--browser-worker", default=os.environ.get("COMPUTERNAME")
                                 or os.environ.get("HOSTNAME") or "desktop")
            command.add_argument("--no-auto-update", dest="auto_update", action="store_false",
                                 help="do not fast-forward this checkout to the VPS release")
    commands.add_parser("stop")
    args = parser.parse_args(argv)
    state = state_dir()
    try:
        if args.command == "tick":
            return tick(args.ssh_host, args.remote_runner, args.unit)
        if args.command == "status":
            active = running(state)
            print("running" if active else "stopped")
            receipt = state / "status.json"
            if active and receipt.is_file():
                print(receipt.read_text(encoding="utf-8"))
            update = state / "update.json"
            if update.is_file():
                print(f"auto-update: {update.read_text(encoding='utf-8')}")
            if args.remote:
                sys.stdout.flush()
                ssh_script(args.ssh_host, remote_script(REMOTE_STATUS, args.remote_runner, args.unit))
            return 0 if active else 1
        if args.command == "stop":
            if running(state):
                (state / "stop").touch(mode=0o600)
                print("Desktop coordinator stop requested")
            else:
                print("Desktop coordinator already stopped")
            return 0
        # A configured worker on this host starts with the plain `start` command.
        if args.browser_command_file is None and (state / "browser-command.json").is_file():
            args.browser_command_file = state / "browser-command.json"
        if args.interval < 5:
            parser.error("--interval must be at least 5 seconds")
        if args.browser_command_file and not args.browser_command_file.is_file():
            parser.error("--browser-command-file must exist")
        if args.command == "serve":
            return run_serve(args, state)
        return start(args, state)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Desktop coordinator: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
