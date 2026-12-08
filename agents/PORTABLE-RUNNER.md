# Portable runner operations

Windows is the default coordinator and browser host. A Mac can coordinate or run browser QC once it has a working test profile. The VPS runs implementation and independent code review in isolated worktrees, provides Docker, and owns preprod deployment and teardown.

Only one coordinator dispatches at a time. The VPS retains authoritative job and deployment state. SSH disconnection must leave any accepted build recoverable by job identifier. VPS-only operation can process implementation and review while browser-required work waits for a browser worker. Preprod expiry and teardown belong on the VPS so they can run independently of the desktop.

## Planning knowledge

| Question | Source |
| --- | --- |
| What behavior and scope were approved? | The plan under `agents/plans/` in the owning repo |
| How is the repo built, tested, and deployed? | The repo’s `AGENTS.md`, `agents/runner.toml`, and deployment runbook |
| Which checks and test roles should QC use? | The plan’s acceptance steps and the browser QC skill |
| What version actually ran? | The runner’s stage receipt and resulting QC report |
| What is blocking a transition now? | Runner status and any linked owner question |

Version plans, decisions, runbooks, and shared skills in Git. Keep credentials, machine-local paths, browser profiles, and private logs on the hosts that use them. Keep job attempts, leases, exact batches, and verdicts in the VPS runner store. GitHub issues and PRs carry owner questions, review evidence, and concise handoff summaries.

## Shared instructions

Use each repo’s `AGENTS.md` as the shared source. A minimal `CLAUDE.md` containing `@AGENTS.md` is compatible with the existing Engineer Family, Xmas Gifts, and Wordle convention. Use repo-specific instructions only for repo behavior, and put workflow instructions in shared skills.

The canonical skill folders are under the runner’s `skills/`. Install or reference the same Git revision in both providers’ supported skill locations. When copying a skill, keep the runner checkout available for the skill’s referenced runbooks. Check that each role launches in the intended repo and can resolve its guidance and skill revision from both CLIs. Provider-specific tool permissions belong in launcher settings, and merge or deployment rules belong in the runner.

## Pilot

### Compatibility bridge

The portable coordinator dispatches the existing VPS tick as a fixed transient
systemd user unit. The unit and the runner's existing lock prevent duplicate
execution of a tick. The queue and deployed batch still use the VPS runner's
existing files. SQLite on the VPS holds browser claims, with at most one
unexpired claim per issue. This bridge does not elect a leader across desktops.
Start one coordinator for the pilot.

On Windows, run `scripts\coordinator.cmd start` from the runner checkout (it
runs `coordinator.py` with Python 3.12 through `uv`). On Unix, the installed
CLI exposes the same command as `agent-runner coordinator start`. Use `status`
and `stop` through the same entry point; `status --remote` also prints the
VPS tick unit, installed runner, QC batch and browser claim. The coordinator
dispatches every 300 seconds by default (`--interval`), the cron cadence.
Its state directory is `~/.local/state/agent-runner-desktop`
(`AGENT_RUNNER_DESKTOP_STATE`). A rehearsal can point the dispatch at a
temporary VPS checkout and its own unit with
`--remote-runner /abs/path/agent-runner --unit agent-runner-<name>`.

The coordinator follows the release installed on the VPS, not plain `main`.
After each dispatch it reads `agent-runner version` on the VPS (accepted only
as `vX.Y.Z`). If the checkout is not at that tag, it fetches the tag from
`origin` and runs `git merge --ff-only <tag>`. This happens only on `main`,
only when HEAD is an ancestor of the tag, and never while a browser job runs.
It never resets, stashes or forces, so local commits, another branch, a
rolled-back VPS release, or a local edit to a file the release changes leave
the checkout and running code unchanged. Uncommitted edits to other files are
kept. After an update, it releases its lock, starts a detached `serve` of the
new code the same way `start` does, and exits. If the new process does not
take the lock, the old one keeps dispatching with auto-update off. `status`
shows the last check (`update.json` in the state directory), and the log gets
one line per new result. Turn it off with `start --no-auto-update`.

### Browser worker

Browser QC with Claude runs in the Claude desktop app's built-in browser. The
three QC Google accounts are signed in there, and a headless `claude -p` cannot
reach it. A desktop-app scheduled task (every 15 minutes) is the worker:

1. `browser_worker.py claim --worker <id>` (`scripts\browser-worker.cmd` on
   Windows) prints `null`, or `{lease, batch}` for the staged batch. The lease
   lasts `--ttl-seconds` (default 3600), never past the batch's expiry.
2. The session runs [engineerfamily-browser-qc](../skills/engineerfamily-browser-qc/SKILL.md)
   on exactly that batch in its own built-in browser tab. For `changes` it
   pushes the fix plans first. It never posts on or closes the issue itself.
3. It writes `{"verdict", "report"}` to a file and runs `browser_worker.py
   submit --worker <id> --lease <lease> --result-file <file>`. The VPS posts the
   report once as a trusted identity and closes the issue; a retry is a no-op.

If the browser, an account or a fixture is unavailable, the verdict is
`blocked`, never `approve`. A claim that is never submitted expires and the
batch can be claimed again; a batch nobody submits is torn down at expiry.

Codex can use the same claim and submit steps from `codex exec` with its own
in-app browser. For a headless adapter instead, `coordinator start
--browser-command-file PATH` (or a `browser-command.json` in the state
directory) runs `browser_worker.py tick`: it passes the batch as JSON on stdin
to the JSON argv in PATH and expects `{verdict, report}` back.
`browser_adapter.py` is such an adapter for `claude -p` with an explicit MCP
browser config. It is not the default, because that browser has no signed-in
QC accounts.

Before the live pilot, verify the installed VPS release supports
`browser-jobs` and the service identity is trusted to post QC reports. The VPS
user systemd manager needs lingering for dispatch that survives SSH logout.
The pilot dry run must use an isolated queue, inbox and preprod stubs.

After the pilot, the owner can set `AGENT_RUNNER_DISPATCH=desktop` in the VPS
runner environment. The existing VPS timer then checks expiry instead of
dispatching builds. Expiry uses the QC state lock independently of the build
lock. Restore `AGENT_RUNNER_DISPATCH=vps` and stop the desktop
coordinator to return dispatch to the VPS.

Start with a preprod-only candidate that has implementation, independent review, and browser acceptance checks. Confirm the test roles before staging, the exact reviewed head before merge, and the full deployed manifest before QC. Disconnect the coordinator during a dispatched VPS job, then reconnect and inspect the existing job. Verify a single attempt, a browser claim for the correct batch, and VPS teardown. Move dispatch ownership only after those checks pass.

During the pilot, inspect `agent-runner browser-jobs status` on the VPS to
distinguish a published batch from one a worker has claimed. The claim expires
if the desktop disappears. A retry of the same submission can locate its
existing GitHub comment before attempting to close the issue again.

After the pilot, migrate implementation attempts and dependencies to the VPS
ledger before introducing multi-host coordinator leases. For Codex
implementation, use a separate edit worker and let the runner own GitHub
publication and merge decisions. Validate workspace and Docker access for that
worker before enabling provider selection. Keep the current Claude path
available for fallback.
