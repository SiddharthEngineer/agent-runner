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
(`AGENT_RUNNER_DESKTOP_STATE`). A `browser-command.json` there enables the
browser worker without passing `--browser-command-file`. A rehearsal can
point the dispatch at a temporary VPS checkout and its own unit with
`--remote-runner /abs/path/agent-runner --unit agent-runner-<name>`. With
`--browser-command-file PATH`, the desktop starts a worker that passes the
exact batch as JSON on stdin to the local adapter. Configure PATH as a JSON
array of arguments. The adapter returns a JSON object with `verdict` and
`report`. For a changes verdict it must publish the approved fix plans before
returning the report. Test the adapter in the signed-in desktop session before
enabling the worker.

The included Claude Code adapter is `browser_adapter.py`. Set the command file
to invoke it with `--workspace`, `--mcp-config`, and `--role-settings` using
absolute paths. The MCP configuration selects a local browser with an isolated
test profile. Role settings supply browser permissions and, when enabled,
permission to publish small QC fix plans to the opted-in repo. Keep both files
outside Git. The existing VPS implementation tick still runs Claude Code.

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
