# Plan: QC loop, part 2: rounds, the `qc-ready` handoff and teardown
**Status:** ✅ Done 2026-12-07
**Risk:** review (new tick stage that starts preprod and opens issues)
**Depends on:** qc-loop-1-stage
**Queue:** no

## Goal
While a QC loop is open, each runner tick moves it forward with no chat between agents. GitHub carries the handoff:
1. When the loop's repos have no build work left in flight and there's a tag newer than the last tested one, the runner
   stages that tag and opens a `qc-ready` inbox issue.
2. A browser QC agent on the owner's PC (Codex or Claude, polling on a schedule) runs
   [engineerfamily-browser-qc](../../../skills/engineerfamily-browser-qc/SKILL.md) in loop mode. It posts the report on that
   issue, closes it, and pushes fix plans with `**Queue:** yes`.
3. The runner tears preprod down, records the verdict, and builds the fix plans through intake as usual. The next tag starts the next round.

The loop ends on `approve`, after the last round, or on expiry. Either way the owner gets one notice with the outcome.

## Context
- `run.sh:134-155`: tick upkeep (inbox poll and sweep, intake scan, `/fix` scan, `versions_sync`). Add `qc.py tick` after
  `versions_sync`, so a tag made this tick can be staged in the same tick. Skip it in a dry run except for logging.
- `inbox.py:137-170`: `open_issue(title, body, label, project)` and `cmd_notify`. `qc-ready` issues use the same helper
  with the label `qc-ready`.
- `inbox.py:75-98`: `trusted_authors()` and `answer_comments()`. A verdict counts only in a comment by a trusted author.
- `versions.py:204-240`: how the newest `vX.Y.Z` tag on `origin` is read; reuse its helpers, don't re-implement them.
- `buildqueue.py:76-80`: statuses. "In flight" means any item of the loop's repos (the site and the repos named in its
  `components.toml`) that is `queued`, `running` or `awaiting-review`.
- `qc.py` (part 1): `loop.json`, `stage`, `teardown`.

## Tasks
### Task 1: `qc.py tick`
**Runs:** unattended
**Files:** qc.py (modify), tests/test_qc.py (modify)
**What:** `tick()` does at most one action per call:
1. No open loop: nothing to do.
2. A staged batch past `expires`: tear down, record verdict `expired`, and notify.
3. A staged batch whose issue is closed: read the last trusted comment that starts with `## Browser QC:`, parse its
   `**Verdict:**`, tear down and append it to `history`.
   - `approve` closes the loop: notify "<tag> approved by browser QC; release with `make prod-release v=<tag>` after its go-live steps".
   - `changes` or `blocked` with rounds left: wait.
   - On the last round: close the loop and notify, listing open findings.
   - Closed with no report: verdict `blocked`.
4. No batch, nothing in flight, and the newest site tag (or a child's newest tag) is newer than the last tested batch:
   increment `round`, `stage` it, and open the `qc-ready` issue.

The issue body contains the tag, commit IDs, the PRs merged since the last tested tag (`git log --merges`), `round N of M`,
expiry and the skill path. It contains no addresses.

`blocked` from staging (a held lock or a failed health check) notifies once and retries next tick without using a round.
**Validate:** `pytest tests/test_qc.py -q` covers every branch above, with `gh`, `git` and `make` stubbed and a fake
clock → passes.
**Status:** ✅ 2026-12-07 (e0e3b1e)

### Task 2: wire it into the tick
**Runs:** unattended
**Files:** run.sh (modify), tests/test_run.py (modify)
**What:** after the `versions_sync` loop in `run.sh` upkeep, add
`[ -n "${AGENT_INBOX_REPO:-}" ] && python3 "$HERE/qc.py" tick >> "$STATE/runs.log" 2>&1 || true`.
In a dry run, log `dry run: would tick the QC loop` instead.
**Validate:** the `tests/test_run.py` dry-run test sees the new log line → passes.
**Status:** ✅ 2026-12-07 (725402d)

### Task 3: PC-side setup docs
**Runs:** unattended
**Files:** README.md (modify)
**What:** under "Unattended loop", explain how to run the QC agent on the PC:
- One scheduled job, every 15 minutes, that does nothing unless there's an open `qc-ready` issue in the inbox repo:
  `gh issue list --repo <inbox> --label qc-ready --state open --json number`.
- If there is one, it starts the agent with the skill and the issue URL. For Codex that's `codex exec` from Windows Task
  Scheduler, with the skill in `~/.agents/skills/`. For Claude it's a scheduled task in the desktop app.
- The browser profile stays signed in to preprod as the dev test account, plus a second test account for join flows.
- The agent never gets VPS access.

Also explain cost: each round starts fresh from the skill, the issue and the PRs, not from earlier chat history.
**Validate:** `scripts/validate.sh` passes.
**Status:** ✅ 2026-12-07 (390cf46)

## Validation
- `scripts/validate.sh` passes.
- With stubs, in a temp state dir: open a loop with 2 rounds → `tick` stages the newest tag and opens an issue → close the
  issue with a `changes` report → `tick` tears down → a new tag → `tick` stages round 2 → `approve` → `tick` closes the
  loop and sends one notice.

## Human test steps
1. Install the release. Enable `[intake]` in engineerfamily and xmas-gifts (part 1 docs), then `agent-runner qc open --repo engineerfamily --rounds 3`.
2. On the next tick, a `qc-ready` issue appears with the newest tag and commits, and preprod is up.
3. Run the QC agent on the PC against the issue. It posts the report and closes the issue. Within a tick preprod goes
   down, and `agent-runner qc status` shows the verdict.
4. For `changes`, the fix plans appear in the queue (intake), build, merge and tag, and the next tick opens round 2.

## Decisions
1. GitHub issues carry the handoff: both providers can read them, they're the inbox already, and a report costs about 2k tokens where a chat history costs 100k+.
2. The QC agent closes the issue to hand back. The runner trusts only a trusted author's report comment, as with inbox answers.
3. One action per tick keeps each step visible in `runs.log` and easy to stop with `qc close`.
4. Rounds count only batches that were actually staged, so infrastructure trouble doesn't use up the owner's rounds.
5. Prod release stays the owner's: the loop ends in a notice, never a deploy.

## Notes (implementation)
- PRs in the `qc-ready` issue come from `git log --first-parent --format=%s <last tested tag>..<tag>`, keeping subjects
  that name `#N`, instead of `git log --merges`: the sites squash-merge, so `--merges` would list nothing.
- Children are the `repo = "Owner/Name"` entries of `components.toml`, as runner repo names (`Name` lower-cased). A child
  without a registered clone still counts for "in flight" but has no newest tag.
- An expired batch closes the loop (Goal: the loop ends on expiry); the owner opens a new one.
- User `/fix` (2026-12-07): seed stdout and stderr are discarded (part 1 sent them to `qc/stage.log`, where `make`
  echoed the member); a failed seed logs only a generic line. `test_seed_output_reaches_no_log` guards it.
