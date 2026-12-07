"""backups.py against temp dirs and an in-memory tar stream; never contacts a VPS."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
from pathlib import Path
import sys
import tarfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backups  # noqa: E402

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def make_set(root: Path, name: str, corrupt: bool = False) -> Path:
    d = root / name
    d.mkdir(parents=True)
    files = {"wishlists.dump": b"dump-" + name.encode(), "roles.sql": b"CREATE ROLE x;\n"}
    for f, data in files.items():
        (d / f).write_bytes(data)
    sums = "".join(f"{hashlib.sha256(data).hexdigest()}  {f}\n" for f, data in files.items())
    (d / "SHA256SUMS").write_text(sums, encoding="utf-8")
    if corrupt:
        (d / "wishlists.dump").write_bytes(b"truncated")
    return d


@pytest.fixture
def vps(tmp_path, monkeypatch):
    """A fake VPS backup dir; calls counts SSH round trips."""
    remote = tmp_path / "vps"
    remote.mkdir()
    calls = []

    def remote_sets(host):
        calls.append(("ls", host))
        return sorted(p.name for p in remote.iterdir())

    @contextmanager
    def tar_stream(host, name):
        calls.append(("tar", name))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            tar.add(remote / name, arcname=name)
        buf.seek(0)
        yield buf

    monkeypatch.setattr(backups, "remote_sets", remote_sets)
    monkeypatch.setattr(backups, "tar_stream", tar_stream)
    return remote, calls


def test_first_pull_copies_newest_and_verifies(tmp_path, vps):
    remote, calls = vps
    make_set(remote, "2026-12-18_0330Z")
    make_set(remote, "2026-12-19_0330Z")
    dest = tmp_path / "D"
    assert backups.pull("vps", dest, NOW) == "pulled 2026-12-19_0330Z"
    assert backups.local_sets(dest) == ["2026-12-19_0330Z"]
    assert (dest / "2026-12-19_0330Z" / "wishlists.dump").read_bytes() == b"dump-2026-12-19_0330Z"
    assert not list(dest.glob(".partial-*"))


def test_fresh_local_set_skips_the_vps(tmp_path, vps):
    remote, calls = vps
    dest = tmp_path / "D"
    make_set(dest, "2026-12-15_0330Z")  # 5 days old
    assert backups.pull("vps", dest, NOW).startswith("fresh")
    assert calls == []


def test_week_old_set_pulls_again_and_prunes_past_eight_weeks(tmp_path, vps):
    remote, calls = vps
    make_set(remote, "2026-12-20_0330Z")
    dest = tmp_path / "D"
    for name in ("2026-10-01_0330Z", "2026-10-30_0330Z", "2026-12-13_0330Z"):
        make_set(dest, name)
    out = backups.pull("vps", dest, NOW)
    assert out == "pulled 2026-12-20_0330Z; pruned 2026-10-01_0330Z"
    assert backups.local_sets(dest) == ["2026-10-30_0330Z", "2026-12-13_0330Z", "2026-12-20_0330Z"]


def test_never_prunes_the_newest_set(tmp_path, vps):
    remote, calls = vps
    dest = tmp_path / "D"
    make_set(dest, "2026-09-01_0330Z")  # the PC was off for months; the VPS has nothing newer
    make_set(remote, "2026-09-01_0330Z")
    out = backups.pull("vps", dest, NOW)
    assert out.startswith("no newer VPS set than 2026-09-01_0330Z; warning:")
    assert backups.local_sets(dest) == ["2026-09-01_0330Z"]


def test_checks_the_vps_at_most_hourly_while_due(tmp_path, vps):
    remote, calls = vps
    dest = tmp_path / "D"
    assert backups.pull("vps", dest, NOW) == "due, but vps has no backup sets"
    assert backups.pull("vps", dest, NOW) == "due; checked the VPS within the hour"
    assert calls == [("ls", "vps")]
    make_set(remote, "2026-12-20_0330Z")
    assert backups.pull("vps", dest, NOW, force=True) == "pulled 2026-12-20_0330Z"


def test_stale_vps_set_warns(tmp_path, vps):
    remote, calls = vps
    make_set(remote, "2026-12-10_0330Z")
    out = backups.pull("vps", tmp_path / "D", NOW)
    assert out.startswith("pulled 2026-12-10_0330Z; warning: newest VPS set")


def test_checksum_mismatch_keeps_nothing(tmp_path, vps):
    remote, calls = vps
    make_set(remote, "2026-12-20_0330Z", corrupt=True)
    dest = tmp_path / "D"
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        backups.pull("vps", dest, NOW)
    assert backups.local_sets(dest) == []
    assert not list(dest.glob(".partial-*"))


def test_rejects_entries_outside_the_set(tmp_path, monkeypatch):
    @contextmanager
    def tar_stream(host, name):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo("elsewhere/evil.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        buf.seek(0)
        yield buf

    monkeypatch.setattr(backups, "tar_stream", tar_stream)
    with pytest.raises(RuntimeError, match="unexpected entry"):
        backups.fetch("vps", "2026-12-20_0330Z", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_status_reports_next_due(tmp_path):
    dest = tmp_path / "D"
    assert backups.status(dest, NOW).startswith("no sets")
    make_set(dest, "2026-12-15_0330Z")
    assert backups.status(dest, NOW).endswith("next pull due 2026-12-22 03:30 UTC")
