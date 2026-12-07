#!/usr/bin/env python3
"""Off-box copy of the VPS's nightly engineerfamily database backups, kept on a desktop drive (opt-in, one host).

Usage: python3 backups.py pull --dest DIR [--ssh-host vps] [--force]
       python3 backups.py status --dest DIR

The VPS keeps its 3 newest nightly sets in ~/backups/engineerfamily-db/<YYYY-MM-DD_HHMMZ>/ (engineerfamily
`scripts/backup-db.sh`). `pull` copies the newest of them to DIR when DIR's newest set is at least a week old
(INTERVAL), checks it against its SHA256SUMS, then deletes sets older than 8 weeks (KEEP), never the newest. It is
cheap to call often: with a fresh local set it does not connect, and it asks the VPS at most hourly (RETRY) unless
--force. A desktop that is off simply copies nothing; the next call after a week catches up. Only the host given
--dest does this, so the coordinator on other hosts never pulls. Standard library only.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time

REMOTE = "backups/engineerfamily-db"  # relative to the SSH user's home on the VPS
SET_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4}Z$")
INTERVAL = timedelta(days=7)
KEEP = timedelta(weeks=8)
STALE = timedelta(hours=48)  # the VPS's newest set should never be older than this
RETRY = 3600  # seconds between VPS checks while a pull is due
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def stamp(name: str) -> datetime | None:
    if not SET_RE.match(name):
        return None
    return datetime.strptime(name, "%Y-%m-%d_%H%MZ").replace(tzinfo=timezone.utc)


def local_sets(dest: Path) -> list[str]:
    if not dest.is_dir():
        return []
    return sorted(p.name for p in dest.iterdir() if p.is_dir() and stamp(p.name))


def remote_sets(host: str) -> list[str]:
    out = subprocess.run(SSH + [host, f"ls -1 {REMOTE}"], capture_output=True, text=True,
                         timeout=60, check=True).stdout
    return sorted(n for n in out.split() if stamp(n))


@contextmanager
def tar_stream(host: str, name: str):
    """The set as a tar stream from the VPS (one SSH connection; no scp path quirks on Windows)."""
    proc = subprocess.Popen(SSH + [host, f"tar -C {REMOTE} -cf - {name}"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        yield proc.stdout
        proc.stdout.read()
        if proc.wait(timeout=600) != 0:
            raise RuntimeError(f"tar on {host} failed: {proc.stderr.read().decode(errors='replace').strip()}")
    finally:
        if proc.poll() is None:
            proc.kill()


def verify(set_dir: Path) -> None:
    sums = set_dir / "SHA256SUMS"
    lines = [line.split(None, 1) for line in sums.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not any(name.strip().lstrip("*").endswith(".dump") for _, name in lines):
        raise RuntimeError(f"{sums} lists no dumps")
    for digest, name in lines:
        path = set_dir / name.strip().lstrip("*")
        if path.parent != set_dir or not path.is_file():
            raise RuntimeError(f"{set_dir.name}: missing {name.strip()}")
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"{set_dir.name}: checksum mismatch for {path.name}")


def fetch(host: str, name: str, dest: Path) -> Path:
    if not SET_RE.match(name):
        raise ValueError(f"bad set name {name!r}")
    partial = dest / f".partial-{name}"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    try:
        with tar_stream(host, name) as stream, tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                parts = Path(member.name).parts
                if not member.isreg() and not member.isdir() or parts[:1] != (name,) or ".." in parts:
                    raise RuntimeError(f"unexpected entry in the set: {member.name}")
                tar.extract(member, partial, filter="data")
        verify(partial / name)
        (partial / name).rename(dest / name)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return dest / name


def prune(dest: Path, now: datetime) -> list[str]:
    sets = local_sets(dest)
    old = [n for n in sets[:-1] if now - stamp(n) > KEEP]
    for name in old:
        shutil.rmtree(dest / name)
    return old


def pull(host: str, dest: Path, now: datetime | None = None, force: bool = False) -> str:
    """One line saying what happened; raises on a failed copy (the next call retries)."""
    now = now or datetime.now(timezone.utc)
    dest.mkdir(parents=True, exist_ok=True)
    sets = local_sets(dest)
    if sets and not force and now - stamp(sets[-1]) < INTERVAL:
        return f"fresh: newest local set {sets[-1]}"
    marker = dest / ".last-check"
    if not force and marker.exists() and time.time() - marker.stat().st_mtime < RETRY:
        return "due; checked the VPS within the hour"
    marker.touch()
    remote = remote_sets(host)
    if not remote:
        return f"due, but {host} has no backup sets"
    newest = remote[-1]
    notes = []
    if now - stamp(newest) > STALE:
        notes.append(f"warning: newest VPS set {newest} is over 48h old (is the backup timer running?)")
    if newest in sets:
        msg = f"no newer VPS set than {newest}"
    else:
        fetch(host, newest, dest)
        msg = f"pulled {newest}"
    pruned = prune(dest, now)
    if pruned:
        notes.append(f"pruned {', '.join(pruned)}")
    return "; ".join([msg] + notes)


def status(dest: Path, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    sets = local_sets(dest)
    if not sets:
        return f"no sets in {dest}; next pull copies one"
    due = stamp(sets[-1]) + INTERVAL
    when = "now" if due <= now else due.strftime("%Y-%m-%d %H:%M UTC")
    return f"{len(sets)} sets in {dest}, newest {sets[-1]}, oldest {sets[0]}; next pull due {when}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("pull")
    p.add_argument("--dest", type=Path, required=True)
    p.add_argument("--ssh-host", default="vps")
    p.add_argument("--force", action="store_true", help="pull now, even if the local set is fresh")
    s = commands.add_parser("status")
    s.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            print(status(args.dest))
        else:
            print(pull(args.ssh_host, args.dest, force=args.force))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"backups: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
