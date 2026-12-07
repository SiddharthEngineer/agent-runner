"""The desktop worker dispatches only claimed batches and keeps adapter output private."""

import json
import subprocess
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser_adapter
import browser_worker


def test_claim_and_submit(monkeypatch, tmp_path):
    command_file = tmp_path / "adapter.json"
    command_file.write_text(json.dumps(["adapter with spaces.exe", "--run"]))
    batch = {"tag": "v1.2.3", "commits": {"site": "abc"}, "issue": "https://example.com/issues/1"}
    report = "## Browser QC: v1.2.3\n**Verdict:** approve"
    result = {"verdict": "approve", "report": report}
    calls = []
    replies = iter([{"lease": "abc123", "batch": batch}, result, None])

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(next(replies)), "")

    monkeypatch.setattr(browser_worker.subprocess, "run", run)
    assert browser_worker.main(["tick", "--worker", "desktop-1", "--command-file",
                               str(command_file), "--timeout", "42"]) == 0
    claim, adapter, submit = calls
    assert claim[0][-1].endswith("claim --worker desktop-1 --ttl-seconds 102")
    assert adapter[0] == ["adapter with spaces.exe", "--run"]
    assert json.loads(adapter[1]["input"]) == batch
    assert adapter[1]["timeout"] == 42
    assert submit[0][-1].endswith("submit --worker desktop-1 --lease abc123")
    assert json.loads(submit[1]["input"]) == result


def test_no_claim_does_not_launch_adapter(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "null", "")

    monkeypatch.setattr(browser_worker.subprocess, "run", run)
    browser_worker.tick("vps", "desktop", ["adapter"], 900)
    assert len(calls) == 1


def test_adapter_failure_is_not_published(monkeypatch, tmp_path, capsys):
    command_file = tmp_path / "adapter.json"
    command_file.write_text(json.dumps(["adapter"]))
    batch = {"tag": "v1.2.3", "commits": {"site": "abc"}, "issue": "https://example.com/issues/1"}
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"lease": "secret", "batch": batch}), "")
        return subprocess.CompletedProcess(argv, 9, "sensitive detail", "sensitive detail")

    monkeypatch.setattr(browser_worker.subprocess, "run", run)
    assert browser_worker.main(["tick", "--worker", "desktop", "--command-file", str(command_file)]) == 1
    assert len(calls) == 2
    error = capsys.readouterr().err
    assert "exit code 9" in error
    assert "sensitive detail" not in error


def test_claude_adapter_requires_receipt_before_changes():
    result = {
        "verdict": "changes",
        "report": "## Browser QC: v1.2.3\n**Verdict:** changes",
        "fix_plan_commits": [],
    }

    def response():
        return subprocess.CompletedProcess(["claude"], 0, json.dumps({"structured_output": result}), "")

    with pytest.raises(ValueError, match="published fix-plan receipt"):
        browser_adapter.parse_result(response())
    url = "https://github.com/example/site/commit/" + "0" * 40
    result["fix_plan_commits"].append(url)
    result["report"] += "\nPlans: " + url
    assert browser_adapter.parse_result(response()) == result


def test_claude_adapter_rejects_unmerged_plan_receipt(monkeypatch):
    replies = iter(["main", "diverged"])
    monkeypatch.setattr(browser_adapter, "gh_text", lambda *args, **kwargs: next(replies))
    with pytest.raises(ValueError, match="absent from the default branch"):
        browser_adapter.check_fix_commits(["https://github.com/example/site/commit/" + "0" * 40], 100)


def test_rehearsal_runner_is_used_for_claims(monkeypatch, tmp_path):
    command_file = tmp_path / "adapter.json"
    command_file.write_text(json.dumps(["adapter"]))
    calls = []
    monkeypatch.setattr(browser_worker.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "null", ""))
    assert browser_worker.main(["tick", "--worker", "w", "--command-file", str(command_file),
                               "--remote-runner", "/tmp/ar-rehearsal/bin/agent-runner"]) == 0
    assert calls[0][-1].startswith('"/tmp/ar-rehearsal/bin/agent-runner" browser-jobs claim')
    try:
        browser_worker.main(["tick", "--worker", "w", "--command-file", str(command_file),
                             "--remote-runner", "/tmp/x; reboot"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("unsafe runner path accepted")




def test_interactive_claim_then_submit(monkeypatch, tmp_path, capsys):
    """The desktop app's built-in browser session claims, does QC itself, then submits."""
    batch = {"tag": "v1.2.3", "commits": {"site": "abc"}, "issue": "https://example.com/issues/1"}
    replies = iter([{"lease": "ab12" * 6, "batch": batch}, {"accepted": True}])
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(next(replies)), "")

    monkeypatch.setattr(browser_worker.subprocess, "run", run)
    assert browser_worker.main(["claim", "--worker", "desktop-app"]) == 0
    assert json.loads(capsys.readouterr().out)["batch"] == batch
    assert calls[0][0][-1].endswith("claim --worker desktop-app --ttl-seconds 3600")
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"verdict": "blocked", "report": "## Browser QC: v1.2.3\n**Verdict:** blocked"}))
    assert browser_worker.main(["submit", "--worker", "desktop-app", "--lease", "ab12" * 6,
                               "--result-file", str(result)]) == 0
    assert calls[1][0][-1].endswith("submit --worker desktop-app --lease " + "ab12" * 6)
    result.write_text(json.dumps({"verdict": "approved", "report": "x"}))
    assert browser_worker.main(["submit", "--worker", "desktop-app", "--lease", "ab12" * 6,
                               "--result-file", str(result)]) == 1
    assert len(calls) == 2
