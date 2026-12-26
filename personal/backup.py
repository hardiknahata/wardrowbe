"""Back up the Wardrowbe database and photos to iCloud Drive, and prove each backup restores.

Usage:
    python backup.py run               back up now (replaces today's file)
    python backup.py run --if-needed   back up only if today's file is missing (used by the schedule)
    python backup.py verify FILE       check that a backup file can be restored
    python backup.py restore FILE      load a backup into a new, empty install (see RECOVERY.md)
"""

import argparse
import logging
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import IO

DOCKER = "/Applications/Docker.app/Contents/Resources/bin/docker"
DEST = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/Wardrowbe Backups"
DB_CONTAINER = "wardrobe-db"
PHOTO_VOLUME = "wardrowbe_wardrobe_data"
PG_IMAGE = "postgres:15-alpine"
KEEP = 14
WARN_AFTER_DAYS = 2
NAME = re.compile(r"^wardrowbe-(\d{4}-\d{2}-\d{2})\.tar$")

# Lists every photo the database refers to, including any *_path column added by later versions.
PHOTO_PATHS_SQL = """
SELECT string_agg(format('SELECT %I FROM %I WHERE %I IS NOT NULL', column_name, table_name, column_name), ' UNION ')
FROM information_schema.columns
WHERE table_schema = 'public' AND column_name LIKE '%\\_path' AND data_type IN ('character varying', 'text')
"""

log = logging.getLogger("wardrowbe-backup")


class BackupError(Exception):
    """A backup could not be made, or could not be restored."""


@dataclass(frozen=True)
class Contents:
    """What a restored backup turned out to contain."""

    items: int
    photo_files: int
    missing_photos: int


def docker(*args: str, timeout: int, stdin: IO[bytes] | None = None, stdout: IO[bytes] | None = None) -> str:
    """Run a docker command and return its output, or raise BackupError saying what went wrong."""
    try:
        done = subprocess.run(
            [DOCKER, *args],
            stdin=stdin or subprocess.DEVNULL,
            stdout=stdout or subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError as e:
        raise BackupError(f"Docker was not found at {DOCKER}") from e
    except subprocess.TimeoutExpired as e:
        raise BackupError(f"docker {args[0]} took longer than {timeout}s") from e
    if done.returncode != 0:
        output = done.stderr.decode(errors="replace").strip()
        errors = [line for line in output.splitlines() if "error" in line.lower()]
        raise BackupError(f"docker {args[0]} failed: {' / '.join(errors)[:400] or output[-400:]}")
    return (done.stdout or b"").decode(errors="replace").strip()


def create_archive(folder: Path) -> Path:
    """Copy the live database and photos into one tar file. Only reads from the app."""
    docker("volume", "inspect", PHOTO_VOLUME, timeout=30)  # "docker run -v" would silently create a missing volume
    # Database first: a photo added in between is then an extra file, not a missing one.
    with (folder / "db.dump").open("wb") as out:
        docker("exec", DB_CONTAINER, "sh", "-c", 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"', timeout=600, stdout=out)
    with (folder / "photos.tar").open("wb") as out:
        docker("run", "--rm", "--network", "none", "-v", f"{PHOTO_VOLUME}:/photos:ro", PG_IMAGE,
               "tar", "-C", "/photos", "-cf", "-", ".", timeout=1800, stdout=out)
    archive = folder / "backup.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(folder / "db.dump", "db.dump")
        tar.add(folder / "photos.tar", "photos.tar")
    return archive


def verify_archive(archive: Path) -> Contents:
    """Restore a backup into a throwaway database and check its photos against it."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            with tarfile.open(archive) as tar:
                tar.extractall(tmp, filter="data")
            with tarfile.open(Path(tmp, "photos.tar")) as tar:
                files = {m.name.removeprefix("./") for m in tar if m.isfile()}
            dump = Path(tmp, "db.dump").open("rb")
        except (tarfile.TarError, OSError) as e:
            raise BackupError(f"{archive.name} is damaged or incomplete: {e}") from e
        with dump:
            items, wanted = _restore_and_read(dump)
    missing = wanted - files
    if wanted and missing == wanted:
        raise BackupError(f"{archive.name} has none of the {len(wanted)} photos its database refers to")
    return Contents(items=items, photo_files=len(files), missing_photos=len(missing))


def restore_backup(archive: Path) -> Contents:
    """Check a backup, then load it into the app. Refuses if the app's database already has tables."""
    contents = verify_archive(archive)
    docker("volume", "inspect", PHOTO_VOLUME, timeout=30)
    tables = docker("exec", DB_CONTAINER, "sh", "-c",
                    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc '
                    "\"SELECT count(*) FROM pg_tables WHERE schemaname = 'public'\"", timeout=60)
    if int(tables) != 0:
        raise BackupError("the app's database is not empty, so nothing was changed")
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(archive) as tar:
            tar.extractall(tmp, filter="data")
        # Photos first and the database last, in one transaction: a failed restore can then simply be run again.
        with Path(tmp, "photos.tar").open("rb") as photos:
            docker("run", "--rm", "-i", "--network", "none", "-v", f"{PHOTO_VOLUME}:/photos", PG_IMAGE,
                   "tar", "-C", "/photos", "-xf", "-", timeout=1800, stdin=photos)
        with Path(tmp, "db.dump").open("rb") as dump:
            docker("exec", "-i", DB_CONTAINER, "sh", "-c",
                   'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges --single-transaction',
                   timeout=600, stdin=dump)
    return contents


def _restore_and_read(dump: IO[bytes]) -> tuple[int, set[str]]:
    """Load a dump into a temporary, offline Postgres and return its item count and photo paths."""
    box = docker("run", "-d", "--rm", "--network", "none", "--tmpfs", "/var/lib/postgresql/data",
                 "-e", "POSTGRES_HOST_AUTH_METHOD=trust", PG_IMAGE, timeout=120)
    client = ("-h", "127.0.0.1", "-U", "postgres", "-d", "postgres")

    def query(sql: str) -> str:
        return docker("exec", box, "psql", *client, "-v", "ON_ERROR_STOP=1", "-Atc", sql, timeout=60)

    try:
        _wait_until_ready(box)
        docker("exec", "-i", box, "pg_restore", *client, "--no-owner", "--no-privileges", "--exit-on-error",
               timeout=600, stdin=dump)
        items = int(query("SELECT count(*) FROM clothing_items"))
        return items, set(query(query(PHOTO_PATHS_SQL)).splitlines())
    finally:
        docker("rm", "-f", box, timeout=60)


def _wait_until_ready(box: str) -> None:
    """Wait for the temporary Postgres. It answers on 127.0.0.1 only once it has finished starting."""
    deadline = time.monotonic() + 60
    while True:
        try:
            docker("exec", box, "pg_isready", "-h", "127.0.0.1", timeout=10)
            return
        except BackupError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def list_backups(dest: Path) -> list[Path]:
    """Return the backup files in a folder, oldest first, ignoring everything else."""
    return sorted(p for p in dest.iterdir() if NAME.match(p.name)) if dest.is_dir() else []


def prune(dest: Path, keep: int = KEEP) -> list[Path]:
    """Delete all but the newest backups and return the deleted ones."""
    old = list_backups(dest)[:-keep]
    for path in old:
        path.unlink()
    return old


def run_backup(dest: Path, today: date) -> tuple[Path, Contents]:
    """Make today's backup, check it, and only then put it in place and remove old ones."""
    docker("info", timeout=30)
    dest.mkdir(parents=True, exist_ok=True)
    final = dest / f"wardrowbe-{today.isoformat()}.tar"
    partial = dest / f".{final.name}.partial"
    with tempfile.TemporaryDirectory() as tmp:
        archive = create_archive(Path(tmp))
        contents = verify_archive(archive)
        try:
            with archive.open("rb") as src, open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
                while chunk := src.read(1 << 20):
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.replace(partial, final)
        finally:
            partial.unlink(missing_ok=True)
    prune(dest)
    return final, contents


def is_overdue(dest: Path, today: date) -> bool:
    """Tell whether the newest backup is missing or too old."""
    backups = list_backups(dest)
    return not backups or date.fromisoformat(NAME.match(backups[-1].name)[1]) < today - timedelta(days=WARN_AFTER_DAYS)


def notify(message: str) -> None:
    """Show a macOS notification; log it if that fails."""
    script = 'on run argv\ndisplay notification (item 1 of argv) with title "Wardrowbe backup"\nend run'
    try:
        subprocess.run(["/usr/bin/osascript", "-e", script, message], check=True, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        log.error("Could not show a notification: %s", e)


def main(argv: list[str] | None = None) -> int:
    """Run the chosen command and return the process exit code."""
    parser = argparse.ArgumentParser(description="Back up Wardrowbe")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run").add_argument("--if-needed", action="store_true")
    commands.add_parser("verify").add_argument("file", type=Path)
    commands.add_parser("restore").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    today = date.today()
    try:
        if args.command == "verify":
            path, contents = args.file, verify_archive(args.file)
        elif args.command == "restore":
            path, contents = args.file, restore_backup(args.file)
        elif args.if_needed and (DEST / f"wardrowbe-{today.isoformat()}.tar").exists():
            return 0
        else:
            path, contents = run_backup(DEST, today)
    except (BackupError, OSError) as e:
        log.error("%s failed: %s", "Backup" if args.command == "run" else args.command.capitalize(), e)
        if args.command == "run" and is_overdue(DEST, today):
            notify("No recent backup of your wardrobe. Is Docker Desktop running?")
        return 1
    log.info("OK %s: %d items, %d photo files, %.1f MB, restore checked", path.name, contents.items,
             contents.photo_files, path.stat().st_size / 1e6)
    if contents.missing_photos:
        log.warning("%d photos listed in the database do not exist in the app's storage", contents.missing_photos)
    return 0


if __name__ == "__main__":
    sys.exit(main())
