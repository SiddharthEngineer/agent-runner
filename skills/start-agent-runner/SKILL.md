---
name: start-agent-runner
description: Start the configured Agent Runner coordinator when the owner asks, including from a phone-connected Claude Code or Codex session, and verify its status.
---

# Start Agent Runner

Run on the owner-selected coordinator host. The Engineer Family default is the Windows PC with SSH access to `vps`. Confirm the host before starting. A phone-connected chat executes on the host it is connected to.

Use the coordinator command from the installed or approved checkout and pass the configured VPS SSH alias. On Windows, run `scripts\coordinator.cmd start` from the runner checkout (it resolves `uv` and Python 3.12). On hosts with the runner CLI, use `agent-runner coordinator start --ssh-host vps`. Browser QC is not part of the coordinator: on Windows it is the Claude desktop app's scheduled task that claims a staged batch and tests it in the built-in browser (`agents/PORTABLE-RUNNER.md`, Browser worker). Verify with `coordinator status --remote`, which adds the VPS tick unit, installed runner version, QC batch and browser claim. `coordinator stop` stops dispatch and lets a claimed browser job finish; it never stops a running VPS job. The coordinator fast-forwards its `main` checkout to the release installed on the VPS and restarts itself; `status` shows the last update check. Do not update, reset or switch the checkout by hand to start it, and leave the owner's uncommitted edits alone.

Report the coordinator host, observed process status, and browser readiness only if the runner or browser worker reported it. If this checkout does not implement the coordinator command, or the desktop session or SSH connection is unavailable, report the blocker. A deployment or a VPS fallback requires a separate request.
