---
name: engineerfamily-plan
description: Draft or revise an Agent Runner implementation plan for an Engineer Family repository, including dependencies, owner prerequisites, acceptance checks, and browser QC.
---

# Plan work for Agent Runner

Read the target repo’s `AGENTS.md`, `agents/runner.toml`, deployment docs when relevant, and a recent completed plan. In the Agent Runner checkout, read “Queue from anywhere” in `README.md` for the intake contract and `agents/PORTABLE-RUNNER.md` for shared setup sources. Plan against the intended base branch even when planning remotely.

1. Agree on the observable end state, scope, affected repos, and any unresolved decisions that would change the plan. Resolve questions from current code and runbooks before asking the owner.
2. Draft `agents/plans/<slug>.md` using the repo’s format. Include the initial status, `**Risk:** low` or `**Risk:** review`, `**Queue:** no`, and at least one unattended task. Each task states the work, relevant files or interfaces, and how to verify the result. Use separate plans and intake dependencies when a cross-repo change needs a defined merge order.
   Record `**Landing:** direct` or `**Landing:** pr`, the allowed files, and the validation command using the target repo's landing policy. Recheck the actual diff and run validation before a direct fast-forward push. Use a PR if the scope or risk grows. Small standalone docs edits can use those same checks without a plan.
3. Identify owner setup with a deadline and a safe readiness check. Distinguish what must be ready before implementation from what must be ready before browser QC. Specify test-account roles, fixture names, and permission checks without recording identities, credentials, or machine-local values.
4. Define acceptance evidence for code review and, when needed, browser QC. Include the preprod target, how to identify the exact deployed commits, the browser steps and expected observations, and the teardown or rollback condition.
5. Check the plan against the runner’s intake format and size budget. Use the documented `**Queue:** yes` syntax only when the owner has authorized queueing. The runner reads approved plans from the configured base branch.

Treat repository runbooks as the source for setup facts. Put durable corrections there so the next planner can discover them from any host.
