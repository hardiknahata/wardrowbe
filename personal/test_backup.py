"""Tests for backup.py. The real ones need the app running; they only read from it."""

import io
import subprocess
import tarfile
import uuid
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest

import backup

DAY = date(2026, 1, 31)


def live(sql: str) -> str:
    """Query the app's database, or the empty install's while that fixture is in use."""
    return backup.docker("exec", backup.DB_CONTAINER, "sh", "-c", f'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "{sql}"', timeout=30)


def make_tar(path: Path, members: dict[str, bytes]) -> Path:
    """Write a small tar file from names and contents."""
    with tarfile.open(path, "w") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


@pytest.fixture
def empty_install(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point backup.py at a throwaway, empty database and photo volume instead of the app's."""
    name = f"wardrowbe-restore-test-{uuid.uuid4().hex[:8]}"
    try:
        backup.docker("volume", "create", name, timeout=30)
        backup.docker("run", "-d", "--name", name, "--network", "none", "--tmpfs", "/var/lib/postgresql/data",
                      "-e", "POSTGRES_USER=wardrobe", "-e", "POSTGRES_DB=wardrobe",
                      "-e", "POSTGRES_HOST_AUTH_METHOD=trust", backup.PG_IMAGE, timeout=120)
        backup._wait_until_ready(name)
        monkeypatch.setattr(backup, "DB_CONTAINER", name)
        monkeypatch.setattr(backup, "PHOTO_VOLUME", name)
        yield
    finally:
        subprocess.run([backup.DOCKER, "rm", "-f", name], capture_output=True, timeout=60)
        backup.docker("volume", "rm", name, timeout=60)


def snapshot(folder: Path) -> tuple[dict[str, str], dict[str, tuple[int, bytes]]]:
    """Return every table's row count and content hash, and every photo's owner and bytes."""
    tables = live("select tablename from pg_tables where schemaname = 'public' order by 1").splitlines()
    rows = {t: live(f"select count(*) || ' ' || coalesce(md5(string_agg(t::text, '|' order by t::text)), '') from {t} t")
            for t in tables}
    out = folder / "snapshot.tar"
    with out.open("wb") as f:
        backup.docker("run", "--rm", "--network", "none", "-v", f"{backup.PHOTO_VOLUME}:/p:ro", backup.PG_IMAGE,
                      "tar", "-C", "/p", "-cf", "-", ".", timeout=60, stdout=f)
    with tarfile.open(out) as tar:
        return rows, {m.name: (m.uid, tar.extractfile(m).read() if m.isfile() else b"") for m in tar}


@pytest.fixture
def real_backup(tmp_path: Path) -> tuple[Path, tuple]:
    """A backup of the running app, with a snapshot of the app to compare against."""
    (tmp_path / "backups").mkdir()
    return backup.run_backup(tmp_path / "backups", DAY)[0], snapshot(tmp_path)


def test_restore_recreates_every_row_and_photo_then_refuses_to_run_again(
    real_backup: tuple[Path, tuple], empty_install: None, tmp_path: Path
) -> None:
    """A new install ends up identical to the app, and an install with data is never overwritten."""
    path, original = real_backup
    assert backup.main(["restore", str(path)]) == 0
    restored = snapshot(tmp_path)
    assert restored == original
    assert "clothing_items" in restored[0] and "alembic_version" in restored[0]

    with pytest.raises(backup.BackupError, match="not empty, so nothing was changed"):
        backup.restore_backup(path)
    assert snapshot(tmp_path) == original


def test_restore_that_fails_midway_leaves_no_tables_and_can_be_repeated(
    real_backup: tuple[Path, tuple], empty_install: None, tmp_path: Path
) -> None:
    """A database error part-way must not leave a half-filled install behind."""
    path, original = real_backup
    live("create view wardrobe_blocker as select 1; alter view wardrobe_blocker rename to outfits")
    with pytest.raises(backup.BackupError, match="already exists"):
        backup.restore_backup(path)
    assert live("select count(*) from pg_tables where schemaname = 'public'") == "0"
    live("drop view outfits")
    backup.restore_backup(path)
    assert snapshot(tmp_path) == original


def test_restore_of_a_damaged_file_changes_nothing(empty_install: None, tmp_path: Path) -> None:
    """The file is checked before the install is touched."""
    bad = tmp_path / "bad.tar"
    bad.write_bytes(b"not a tar file" * 1000)
    before = snapshot(tmp_path)
    assert backup.main(["restore", str(bad)]) == 1
    assert snapshot(tmp_path) == before == ({}, before[1])


def test_real_backup_restores_with_every_item_and_identical_photos(tmp_path: Path) -> None:
    """Back up the running app, restore it, and compare it with the live data."""
    path, contents = backup.run_backup(tmp_path, DAY)

    assert [p.name for p in tmp_path.iterdir()] == ["wardrowbe-2026-01-31.tar"]
    assert path.stat().st_mode & 0o777 == 0o600
    assert contents.items == int(live("select count(*) from clothing_items"))
    assert contents.missing_photos == 0

    (tmp_path / "x").mkdir()
    with tarfile.open(path) as tar:
        tar.extractall(tmp_path / "x", filter="data")
    with tarfile.open(tmp_path / "x/photos.tar") as tar:
        saved = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
    assert len(saved) == contents.photo_files
    for name, data in saved.items():
        original = subprocess.run([backup.DOCKER, "exec", "wardrobe-backend", "cat", f"/data/wardrobe/{name}"],
                                  capture_output=True, check=True, timeout=30).stdout
        assert data == original


def test_dump_that_cannot_be_restored_is_rejected_and_cleaned_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A readable file with a broken database inside must not count as a backup."""
    photos = make_tar(tmp_path / "p.tar", {"./a.jpg": b"x"}).read_bytes()
    bad = make_tar(tmp_path / "bad.tar", {"db.dump": b"not a database", "photos.tar": photos})
    real_docker, started = backup.docker, []

    def spy(*args: str, **kwargs: object) -> str:
        """Call docker for real, noting the containers it starts."""
        output = real_docker(*args, **kwargs)
        if args[:2] == ("run", "-d"):
            started.append(output)
        return output

    monkeypatch.setattr(backup, "docker", spy)
    with pytest.raises(backup.BackupError, match="pg_restore: error"):
        backup.verify_archive(bad)
    assert len(started) == 1
    assert started[0] not in real_docker("ps", "-aq", "--no-trunc", timeout=30).splitlines()


def test_truncated_file_is_rejected(tmp_path: Path) -> None:
    """A half-copied backup is reported as damaged."""
    whole = make_tar(tmp_path / "w.tar", {"db.dump": b"x" * 50_000, "photos.tar": b"y" * 50_000}).read_bytes()
    cut = tmp_path / "cut.tar"
    cut.write_bytes(whole[:30_000])
    with pytest.raises(backup.BackupError, match="damaged or incomplete"):
        backup.verify_archive(cut)


def test_backup_without_its_photos_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A database that refers to photos must come with photos."""
    empty = make_tar(tmp_path / "p.tar", {}).read_bytes()
    archive = make_tar(tmp_path / "b.tar", {"db.dump": b"", "photos.tar": empty})
    monkeypatch.setattr(backup, "_restore_and_read", lambda dump: (1, {"u/a.jpg"}))
    with pytest.raises(backup.BackupError, match="none of the 1 photos"):
        backup.verify_archive(archive)


def test_failed_run_keeps_the_existing_backup_and_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If Docker is missing, exit with an error, keep old files and notify when overdue."""
    old = tmp_path / "wardrowbe-2026-01-01.tar"
    old.write_bytes(b"good")
    warnings: list[str] = []
    monkeypatch.setattr(backup, "DOCKER", "/nonexistent/docker")
    monkeypatch.setattr(backup, "DEST", tmp_path)
    monkeypatch.setattr(backup, "notify", warnings.append)
    assert backup.main(["run"]) == 1
    assert [p.name for p in tmp_path.iterdir()] == [old.name] and old.read_bytes() == b"good"
    assert len(warnings) == 1


def test_prune_keeps_newest_14_and_leaves_other_files_alone(tmp_path: Path) -> None:
    """Only files named like backups are ever deleted."""
    for day in range(1, 18):
        (tmp_path / f"wardrowbe-2026-01-{day:02}.tar").touch()
    (tmp_path / "holiday.tar").touch()
    assert [p.name for p in backup.prune(tmp_path)] == [f"wardrowbe-2026-01-{d:02}.tar" for d in (1, 2, 3)]
    assert len(backup.list_backups(tmp_path)) == 14 and (tmp_path / "holiday.tar").exists()


def test_if_needed_does_nothing_when_today_is_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hourly check must not repeat a finished backup."""
    (tmp_path / f"wardrowbe-{date.today().isoformat()}.tar").touch()
    monkeypatch.setattr(backup, "DEST", tmp_path)
    monkeypatch.setattr(backup, "run_backup", lambda *a: pytest.fail("should not run"))
    assert backup.main(["run", "--if-needed"]) == 0
