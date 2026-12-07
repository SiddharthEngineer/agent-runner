---
name: engineerfamily-browser-qc
description: Run interactive browser QC for an Engineer Family preprod release batch from a laptop or desktop, then report whether the exact tested batch is ready for production.
---

# Engineer Family browser QC

Use the local browser tools in Claude or Codex and an isolated browser profile signed into preprod with the dev test account. Keep sign-in interactive. The browser target is `https://preprod.engineerfamily.net/`. Use synthetic data and keep identity details, cookies and private fixtures out of evidence.

1. Get the Engineer Family release tag, deployed site and component commit IDs, and the set of included PRs. For child changes, the release tag must include the intended production pins in `components.toml`. From the VPS workspace, preview with `make -C ~/src/engineerfamily prod-changes v=<tag>`. Stage the candidate on the VPS with `~/src/agent-runner/scripts/browser-qc-session.sh <tag>` in an interactive terminal. Keep that session open during QC. If the owner already staged it, get the session's tag and commit list from them. Never substitute newer refs during the run.
2. Read the included PRs and their plans. Collect the Human test steps and any browser checks deferred by code review. See which flows overlap and can share setup. Exercise the changed flows, relevant sign-in and permission boundaries with available test accounts, and shared navigation where changes touch it. Record every step as passed, failed or blocked, with a reproducible observation and a PR or plan reference. Use screenshots only when they help explain a visual finding.
3. Confirm the preprod session still represents the staged batch when recording the verdict. If the deployment changed, rerun against the intended batch. If a browser tool, account, fixture or required step is unavailable, mark the affected checks blocked. Never infer a browser pass from HTTP or code review.
4. End the VPS session when testing finishes so preprod goes down. The local browser agent reports the tested tag, commit IDs, PRs and verdict. An owner-requested run with all required checks passing is production approval for that exact batch. The owner ships it from the VPS with `make -C ~/src/engineerfamily prod-release v=<tested-tag>`. A failed or blocked batch needs a fix or missing evidence before release. If changes create a new candidate tag, test that candidate before approving it.
