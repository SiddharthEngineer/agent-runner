#!/usr/bin/env python3
"""Claim a preprod batch and run one browser adapter on this machine."""

import argparse
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys


VERDICTS = ("approve", "changes", "blocked")
HOST_RE = re.compile(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
WORKER_RE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}")
DEFAULT_RUNNER = "$HOME/.local/bin/agent-runner"
RUNNER_RE = re.compile(r"/[\w./-]+")


class WorkerError(Exception):
    pass


def run_json(argv, *, payload=None, timeout, label):
    data = "" if payload is None else json.dumps(payload)
    try:
        result = subprocess.run(argv, input=data, capture_output=True, encoding="utf-8",
                                errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise WorkerError(f"{label} failed to start or timed out") from None
    if result.returncode:
        # The subprocess might echo credentials, fixture data or a browser transcript.
        raise WorkerError(f"{label} returned exit code {result.returncode}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise WorkerError(f"{label} did not return JSON") from None


def remote(host, *args, payload=None, runner=DEFAULT_RUNNER):
    command = f'"{runner}" browser-jobs ' + shlex.join(args)
    return run_json(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                     host, command], payload=payload, timeout=30, label=f"browser jobs {args[0]}")


def command_from_file(path):
    try:
        argv = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise WorkerError("could not read browser adapter command file") from None
    if not isinstance(argv, list) or not argv or not all(
        isinstance(arg, str) and arg and "\x00" not in arg for arg in argv
    ):
        raise WorkerError("browser adapter command file must contain a nonempty JSON argv array")
    return argv


def claim_batch(host, worker, ttl, runner=DEFAULT_RUNNER):
    """The claim ({lease, batch}) for the staged batch, or None if there is nothing to claim."""
    claim = remote(host, "claim", "--worker", worker, "--ttl-seconds", str(ttl), runner=runner)
    if claim is None:
        return None
    if not isinstance(claim, dict) or not isinstance(claim.get("lease"), str):
        raise WorkerError("runner returned an invalid browser claim")
    batch = claim.get("batch")
    if not isinstance(batch, dict) or not all(batch.get(field) for field in ("tag", "commits", "issue")):
        raise WorkerError("runner returned an incomplete browser batch")
    return claim


def submit_result(host, worker, lease, result, runner=DEFAULT_RUNNER):
    if not isinstance(result, dict) or result.get("verdict") not in VERDICTS:
        raise WorkerError("browser result has an invalid verdict")
    report = result.get("report")
    if not isinstance(report, str) or not report.lstrip().startswith("## Browser QC:"):
        raise WorkerError("browser result has an invalid QC report")
    remote(host, "submit", "--worker", worker, "--lease", lease,
           payload={"verdict": result["verdict"], "report": report}, runner=runner)
    print("Browser QC report submitted.")


def tick(host, worker, argv, timeout, runner=DEFAULT_RUNNER):
    claim = claim_batch(host, worker, timeout + 60, runner)
    if claim is None:
        return
    result = run_json(argv, payload=claim["batch"], timeout=timeout, label="browser adapter")
    submit_result(host, worker, claim["lease"], result, runner)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(required=True, dest="action")
    worker = subparsers.add_parser("tick", help="claim and run at most one ready batch")
    worker.add_argument("--command-file", required=True, type=Path)
    worker.add_argument("--timeout", type=int, default=900, help="browser adapter timeout in seconds")
    # claim + submit: an interactive session (e.g. the Claude desktop app's built-in browser) does the QC in between.
    take = subparsers.add_parser("claim", help="claim the staged batch; print {lease, batch} or null")
    take.add_argument("--ttl-seconds", type=int, default=3600)
    send = subparsers.add_parser("submit", help="submit a {verdict, report} JSON file for a claim")
    send.add_argument("--lease", required=True)
    send.add_argument("--result-file", required=True, type=Path)
    for sub in (worker, take, send):
        sub.add_argument("--host", default="vps")
        sub.add_argument("--worker", required=True, help="stable unique ID of this desktop worker")
        sub.add_argument("--remote-runner", default=DEFAULT_RUNNER,
                         help="agent-runner on the VPS (an absolute path for a rehearsal checkout)")
    args = parser.parse_args(argv)
    if not HOST_RE.fullmatch(args.host):
        parser.error("--host must be an SSH host alias or user@host")
    if not WORKER_RE.fullmatch(args.worker):
        parser.error("--worker must be a valid worker ID")
    if args.remote_runner != DEFAULT_RUNNER and not RUNNER_RE.fullmatch(args.remote_runner):
        parser.error("--remote-runner must be an absolute path")
    if args.action == "tick" and not 1 <= args.timeout <= 1740:
        parser.error("--timeout must be between 1 and 1740 seconds")
    if args.action == "claim" and not 60 <= args.ttl_seconds <= 7200:
        parser.error("--ttl-seconds must be between 60 and 7200")
    if args.action == "submit" and not re.fullmatch(r"[0-9a-f]{16,128}", args.lease):
        parser.error("--lease must be the hex lease from claim")
    try:
        if args.action == "claim":
            print(json.dumps(claim_batch(args.host, args.worker, args.ttl_seconds, args.remote_runner)))
        elif args.action == "submit":
            try:
                result = json.loads(args.result_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise WorkerError("could not read the result file") from None
            submit_result(args.host, args.worker, args.lease, result, args.remote_runner)
        else:
            tick(args.host, args.worker, command_from_file(args.command_file), args.timeout,
                 args.remote_runner)
    except WorkerError as exc:
        print(f"browser worker: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
