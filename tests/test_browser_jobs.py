import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser_jobs as jobs  # noqa: E402


@pytest.fixture
def ready(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_RUNNER_STATE", str(tmp_path))
    monkeypatch.setenv("AGENT_INBOX_REPO", "owner/inbox")
    monkeypatch.delenv("AGENT_INBOX_TRUSTED_AUTHORS", raising=False)
    batch = {"tag": "v1.2.3", "issue": "https://github.com/owner/inbox/issues/42",
             "commits": {"site": "123"}, "expires": jobs.qc.iso(jobs.qc.now() + timedelta(hours=1))}
    monkeypatch.setattr(jobs.qc, "load", lambda: {"repo": "site", "round": 1, "rounds": 3, "batch": batch})
    info = {"state": "OPEN", "comments": []}
    calls = []

    def gh(*args):
        calls.append(args)
        if args[0] == "api":
            return "owner"
        if args[1] == "view":
            return jobs.json.dumps(info)
        if args[1] == "comment":
            info["comments"].append({"author": {"login": "owner"}, "body": args[-1]})
        if args[1] == "close":
            info["state"] = "CLOSED"

    monkeypatch.setattr(jobs.inbox, "gh", gh)
    return calls, info


def test_claim_and_submit_once(ready):
    calls, info = ready
    with jobs.connect() as db:
        result = jobs.claim(db, "pc", 300)
        assert result["batch"]["commits"] == {"site": "123"}
        assert jobs.status(db)["claim"]["state"] == "claimed"
        assert "lease" not in jobs.status(db)["claim"]
        assert jobs.claim(db, "mac", 300) is None
        payload = {"verdict": "approve",
                   "report": "## Browser QC: v1.2.3 (round 1 of 3)\n**Verdict:** approve\nqc@example.com"}
        with pytest.raises(ValueError, match="does not match"):
            jobs.submit(db, "mac", result["lease"], payload)
        jobs.submit(db, "pc", result["lease"], payload)
        jobs.submit(db, "pc", result["lease"], payload)
        assert jobs.status(db)["claim"]["state"] == "submitted"
        assert jobs.claim(db, "mac", 300) is None
    assert info["state"] == "CLOSED"
    assert sum(call[:2] == ("issue", "comment") for call in calls) == 1
    assert "qc@example.com" not in info["comments"][0]["body"]


def test_expired_lease_can_be_replaced(ready):
    with jobs.connect() as db:
        first = jobs.claim(db, "pc", 300)
        db.execute("UPDATE claims SET expires=?", (jobs.qc.iso(jobs.qc.now() - timedelta(seconds=1)),))
        second = jobs.claim(db, "mac", 300)
        assert second["lease"] != first["lease"]


def test_retry_after_comment_does_not_duplicate_report(ready, monkeypatch):
    calls, info = ready
    original = jobs.inbox.gh

    def fail_close(*args):
        if args[:2] == ("issue", "close"):
            raise OSError("transient")
        return original(*args)

    with jobs.connect() as db:
        claim = jobs.claim(db, "pc", 300)
    payload = {"verdict": "blocked",
               "report": "## Browser QC: v1.2.3 (round 1 of 3)\n**Verdict:** blocked"}
    monkeypatch.setattr(jobs.inbox, "gh", fail_close)
    with pytest.raises(OSError), db:
        jobs.submit(db, "pc", claim["lease"], payload)
    assert info["state"] == "OPEN"
    monkeypatch.setattr(jobs.inbox, "gh", original)
    with db:
        jobs.submit(db, "pc", claim["lease"], payload)
    assert info["state"] == "CLOSED"
    assert sum(call[:2] == ("issue", "comment") for call in calls) == 1
