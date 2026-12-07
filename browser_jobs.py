"""VPS-side leases for desktop browser QC workers."""

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import subprocess
import sys
from datetime import timedelta

import config
import inbox
import qc


def connect():
    path = qc.qc_dir() / "browser.sqlite3"
    # The QC directory restricts access to the ledger and SQLite journal.
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS claims (
        issue TEXT PRIMARY KEY, worker TEXT NOT NULL, lease TEXT NOT NULL,
        expires TEXT NOT NULL, submitted INTEGER NOT NULL DEFAULT 0
    )""")
    return db


def active_batch():
    loop = qc.load()
    batch = loop and not loop.get("closed") and loop.get("batch")
    if not batch or not batch.get("issue") or qc.now() >= qc.parse_iso(batch["expires"]):
        return None
    prefix = f"https://github.com/{inbox.repo()}/issues/"
    if not batch["issue"].startswith(prefix) or not batch["issue"][len(prefix):].isdigit():
        raise ValueError("batch issue is outside the configured inbox")
    return {**batch, "repo": loop["repo"], "round": loop["round"], "rounds": loop["rounds"]}


def issue_info(issue):
    return json.loads(inbox.gh("issue", "view", qc.issue_number(issue), "--repo", inbox.repo(),
                               "--json", "state,comments"))


def claim(db, worker, ttl):
    batch = active_batch()
    if not batch:
        return None
    issue = batch["issue"]
    previous = db.execute("SELECT expires, submitted FROM claims WHERE issue=?", (issue,)).fetchone()
    now = qc.now()
    if previous and (previous[1] or qc.parse_iso(previous[0]) > now):
        return None
    if issue_info(issue)["state"] != "OPEN":
        return None
    expires = min(qc.parse_iso(batch["expires"]), now + timedelta(seconds=ttl))
    lease = secrets.token_hex(24)
    db.execute("INSERT OR REPLACE INTO claims VALUES (?, ?, ?, ?, 0)",
               (issue, worker, lease, qc.iso(expires)))
    return {"lease": lease, "batch": batch}


def status(db):
    batch = active_batch()
    if not batch:
        return None
    row = db.execute("SELECT worker, expires, submitted FROM claims WHERE issue=?",
                     (batch["issue"],)).fetchone()
    receipt = None
    if row:
        worker, expires, submitted = row
        state = "submitted" if submitted else "claimed" if qc.parse_iso(expires) > qc.now() else "expired"
        receipt = {"worker": worker, "expires": expires, "state": state}
    return {"batch": batch, "claim": receipt}


def submit(db, worker, lease, payload):
    batch = active_batch()
    if not batch:
        raise ValueError("batch is no longer active")
    issue = batch["issue"]
    row = db.execute("SELECT expires, submitted FROM claims WHERE issue=? AND worker=? AND lease=?",
                     (issue, worker, lease)).fetchone()
    if not row:
        raise ValueError("browser lease does not match the active batch")
    if row[1]:
        return
    if qc.now() >= qc.parse_iso(row[0]):
        raise ValueError("browser lease has expired")
    if not isinstance(payload, dict):
        raise ValueError("browser result must be an object")
    report, verdict = payload.get("report"), payload.get("verdict")
    heading = f"{qc.REPORT} {batch['tag']} (round {batch['round']} of {batch['rounds']})"
    if not isinstance(report, str) or not report.strip() or report.strip().splitlines()[0] != heading:
        raise ValueError("browser report header does not match the staged batch")
    matches = qc.VERDICT_RE.findall(report)
    if len(matches) != 1 or matches[0].lower() != verdict:
        raise ValueError("browser report verdict does not match the result")
    if inbox.by_agent(report):
        raise ValueError("browser report contains a reserved marker")
    # Use the service identity only if the existing consumer will trust its receipt.
    login = inbox.gh("api", "user", "--jq", ".login").lower()
    if login not in inbox.trusted_authors():
        raise ValueError("VPS GitHub identity is not trusted to post a browser verdict")
    receipt = hashlib.sha256(lease.encode()).hexdigest()[:24]
    marker = f"<!-- qc-receipt:{receipt} -->"
    info = issue_info(issue)
    posted = any(marker in c.get("body", "") and
                 (c.get("author") or {}).get("login", "").lower() == login
                 for c in info["comments"])
    if info["state"] != "OPEN" and not posted:
        raise ValueError("QC issue was already closed")
    issue_args = (qc.issue_number(issue), "--repo", inbox.repo())
    if not posted:
        report = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[address redacted]", report)
        cleaned = inbox.public_text(report)
        if not qc.VERDICT_RE.search(cleaned):
            raise ValueError("browser verdict must appear near the top of the report")
        inbox.gh("issue", "comment", *issue_args, "--body", f"{cleaned}\n\n{marker}")
    if info["state"] == "OPEN":
        inbox.gh("issue", "close", *issue_args)
    db.execute("UPDATE claims SET submitted=1 WHERE issue=?", (issue,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    take = commands.add_parser("claim")
    take.add_argument("--worker", required=True)
    take.add_argument("--ttl-seconds", type=int, required=True)
    send = commands.add_parser("submit")
    send.add_argument("--worker", required=True)
    send.add_argument("--lease", required=True)
    commands.add_parser("status")
    args = parser.parse_args()
    config.load_env()
    try:
        inbox.repo()
        if args.command != "status" and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", args.worker):
            raise ValueError("invalid worker identifier")
        if args.command == "claim" and not 1 <= args.ttl_seconds <= 7200:
            raise ValueError("claim TTL must be between 1 and 7200 seconds")
        payload = None
        if args.command == "submit":
            raw = sys.stdin.read(32769)
            if len(raw) > 32768:
                raise ValueError("browser result exceeds 32 KiB")
            payload = json.loads(raw)
        with qc.state_lock(), qc.preprod_lock(), connect() as db:
            if args.command == "claim":
                result = claim(db, args.worker, args.ttl_seconds)
            elif args.command == "submit":
                submit(db, args.worker, args.lease, payload)
                result = {"accepted": True}
            else:
                result = status(db)
        print(json.dumps(result))
    except (ValueError, qc.Fail, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        # GitHub or JSON errors can contain raw input. Keep those out of diagnostics.
        message = str(exc) if type(exc) in (ValueError, qc.Fail) else type(exc).__name__
        print(f"browser-jobs: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
