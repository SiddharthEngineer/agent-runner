# Plan: QC loop, part 1: unattended preprod batch staging
**Status:** ✅ Done 2026-12-07
**Risk:** review (the runner starts and stops preprod without the owner at a terminal)
**Queue:** no

## Goal
The runner can stage an Engineer Family release batch on preprod and tear it down without an interactive terminal, so an
implement → browser QC → fix loop can run without the owner staging each round. The owner opens a loop with a round
limit (`agent-runner qc open --rounds 3`). The runner (part 2) stages each new batch while the loop is open. Every staged
batch has a hard expiry and is torn down automatically. Prod is untouched: staging only ever runs `preprod-deploy` and
`preprod-down`.

## Context
- `scripts/browser-qc-session.sh` (whole file, 45 lines): today's interactive staging. It takes `browser-qc.lock`
  (`flock`), runs `make -C <site> preprod-deploy ref=<tag> pinned=1`, prints each checkout's `HEAD` from
  `/srv/<name>-preprod`, then waits up to two hours and runs `preprod-down` on exit. Reuse the same lock file, so the
  interactive and unattended paths can't overlap.
- engineerfamily `Makefile:208-225`: `preprod-deploy ref=<tag|branch>` floats the children at their newest tags;
  `pinned=1` uses the tag's `components.toml` pins. `preprod-down` stops the stack.
- engineerfamily `agents/runner.toml` `[preprod]`: `health` URLs (6 tries, 10 s apart, as in `preprod.sh`); there's no
  `seed` key yet. The Wishlists demo seed is `make -C /srv/engineerfamily-preprod preprod-wishlists-seed member=<email>`.
- `config.py`: `agents/runner.toml` loader and prod guard. Every command run here must pass the prod guard.
- `buildqueue.py:76-80, 201-220`: item statuses (`queued`, `running`, `awaiting-review`, `blocked`, `done`, `cancelled`).
- `agent-runner:28-40`: CLI dispatch. Add `qc` to the python list.
- Gotcha: the seed needs the dev test account's address. It's machine-local, so read it from
  `~/.config/agent-runner/repos/engineerfamily.env` (`QC_SEED_MEMBER`). Never put it in a plan, log line or issue.

## Tasks
### Task 1: `qc.py` loop state and CLI
**Runs:** unattended
**Files:** qc.py (new), agent-runner (modify), tests/test_qc.py (new)
**What:** State in `$STATE/qc/loop.json`, written with 0600 permissions:
`{"repo": "engineerfamily", "rounds": 3, "round": 0, "opened": iso, "batch": null | {"tag", "commits": {name: sha}, "staged": iso, "expires": iso, "issue": url|null}, "history": [{"round", "tag", "verdict", "issue"}], "closed": null | {"at", "why"}}`.
Commands:
- `open --repo R --rounds N` (1-5, default 3). Refuses if a loop is already open.
- `close [--why TEXT]`: tears down any staged batch first.
- `status [--json]`.
- `stage <tag>`: Task 2.
- `teardown [--why TEXT]`.
Only `open` and `close` are the owner's; the runner calls the rest. Log each change to `runs.log` with a `qc:` prefix.
**Validate:** `uv run --with pytest pytest tests/test_qc.py -q` covers open, refuse a second open, close, status JSON
and file mode 0600, all in a temp `AGENT_RUNNER_STATE` → passes.
**Status:** ✅ 2026-12-07 c470f9a

### Task 2: unattended `stage` and `teardown`
**Runs:** unattended
**Files:** qc.py (modify), scripts/browser-qc-session.sh (modify), tests/test_qc.py (modify)
**What:**
- `stage <tag>`:
  - Accepts only `vX.Y.Z` tags that exist on the site repo's `origin`.
  - Takes `browser-qc.lock` with a non-blocking `flock` (exit 4 if it's held), so an owner's interactive session always wins.
  - Runs `make -C <site> preprod-deploy ref=<tag>` with children floating (see Decisions).
  - Runs `seed` from `[qc]` in the repo's runner.toml when set, with `{member}` filled from `QC_SEED_MEMBER`.
  - Runs the `[preprod] health` checks, recording each `/srv/<name>-preprod` `HEAD` and `expires = now + [qc] ttl_minutes` (default 120).
  - On any failure it runs `preprod-down` and exits non-zero with the failing step.
- `teardown` runs `preprod-down`, clears `batch` and releases the lock.

`browser-qc-session.sh` must refuse to start while `loop.json` has a staged batch, and say so.
**Validate:** tests stub `make` and `git` on `PATH`:
- `stage` runs deploy, seed and health in order;
- a failing health check tears down;
- a held lock gives exit 4;
- `teardown` clears the batch.

`bash -n scripts/browser-qc-session.sh` passes.
**Status:** ✅ 2026-12-07 9f8cb2b

### Task 3: docs and the engineerfamily config keys
**Runs:** unattended
**Files:** README.md (modify), AGENTS.md (modify)
**What:**
- In README "Browser QC for a release batch", add "Unattended loop": `agent-runner qc open|close|status`, what the runner stages, the expiry, and the `[qc]` keys (`seed`, `ttl_minutes`).
- List the owner steps: `QC_SEED_MEMBER` in `repos/engineerfamily.env`, a `[qc]` section in engineerfamily's runner.toml, and enabling `[intake]` in engineerfamily and xmas-gifts so QC fix plans queue themselves.
- Add a `qc.py` row to the AGENTS.md map.
**Validate:** `scripts/validate.sh` passes.
**Status:** ✅ 2026-12-07 a253628

## Validation
- `scripts/validate.sh` passes.
- In a temp `HOME`/`AGENT_RUNNER_STATE` with stub `make`: `agent-runner qc open --repo engineerfamily --rounds 3 && agent-runner qc stage v1.7.6 && agent-runner qc status --json` shows round 0, the batch with commits and an `expires` two hours ahead. `agent-runner qc close` → the stub logged `preprod-down`.

## Human test steps
1. Install the release. In `~/.config/agent-runner/repos/engineerfamily.env`, add `QC_SEED_MEMBER=<dev test account>`.
2. `agent-runner qc open --repo engineerfamily --rounds 1`, then `agent-runner qc stage <newest tag>`: preprod comes up
   and `agent-runner qc status` lists the commits and an expiry.
3. `~/src/agent-runner/scripts/browser-qc-session.sh <tag>` refuses while that batch is staged.
4. `agent-runner qc close`: preprod goes down (`curl -sI https://preprod.engineerfamily.net/healthz` stops answering 200).

## Decisions
1. The owner approved agent-run preprod staging on 2026-12-07 (recorded in AGENTS.md here and in engineerfamily). It stays opt-in per loop (`qc open`), so staging happens only while the owner has a loop open.
2. Rounds stage children floating at their newest tags, so a child fix needs no pins PR every round. The report lists the
   child commits, and the owner checks `make prod-changes v=<tag>` matches before releasing (Wishlists' pin `hold` still applies).
3. Unattended staging shares `browser-qc.lock` with the interactive script, so they can never both drive preprod.
4. The seed member's address lives only in the machine-local repos env file.
