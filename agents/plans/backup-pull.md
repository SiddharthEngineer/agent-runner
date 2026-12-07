# Plan: Weekly desktop copy of the engineerfamily DB backups
**Status:** 🔄 In progress
**Risk:** review (copies prod data to the owner's PC; new module)
**Depends on:** engineerfamily E18 (`scripts/backup-db.sh`, the VPS's nightly sets)

## Goal
The owner's Windows PC keeps an off-box copy of engineerfamily's prod database dumps: about one set a week in
`D:\engineerfamily-backups`, 8 weeks kept, pulled by agent-runner whenever it runs on that PC (not on the MacBook).
Weeks with the PC off are skipped; the next run catches up.

## Context
- engineerfamily `scripts/backup-db.sh`: sets are `~/backups/engineerfamily-db/<YYYY-MM-DD_HHMMZ>/` with `*.dump`,
  `roles.sql`, `SHA256SUMS`; the VPS keeps 3.
- `coordinator.py` (the desktop loop, still uncommitted work in progress when this was written) is where the PC runs agent-runner.

## Tasks
### Task 1: `backups.py` and tests
**Runs:** unattended
**Files:** backups.py (new), tests/test_backups.py (new), README.md, AGENTS.md, agents/ROADMAP.md (modify)
**What:** `pull(host, dest, now, force) -> str` (tar over one SSH connection, `tarfile` `filter="data"`, entries must
stay inside the set, verify SHA256SUMS before the rename, prune > 8 weeks but never the newest, hourly retry marker),
`status(dest)`; CLI `pull --dest`, `status --dest`.
**Validate:** `uv run --no-project --with pytest pytest -q tests/test_backups.py` → all pass; a real `pull` to D: prints `pulled <set>`.
**Status:** ✅ (2026-12-07)

### Task 2: Run it from the desktop coordinator
**Runs:** interactive (the coordinator is uncommitted work; the owner picks how it lands)
**Files:** coordinator.py, tests/test_coordinator.py, skills/start-agent-runner/SKILL.md (modify)
**What:** `--backup-dir PATH` on `start`/`serve`; each tick, if set and no pull is running, start
`backups.py pull --dest PATH --ssh-host <host>` as a child (like the browser worker) and record its last line as
`db_backup` in `status.json`. The skill passes `--backup-dir D:\engineerfamily-backups` on the Windows PC only.
**Validate:** coordinator test: with `--backup-dir` a tick launches one pull; without it none.
**Status:** ❌

## Validation
- `scripts/validate.sh` passes.
- `backups.py status --dest D:\engineerfamily-backups` names the newest set and the next due date.

## Human test steps (preprod)
None (no site change).

## Decisions
1. The PC pulls; the VPS never pushes to the PC (no inbound access to the desktop).
2. Weekly spacing is measured from the newest local set's own timestamp, so no state file decides it.
3. The newest local set is never pruned, so a PC off for months still has its last copy.
