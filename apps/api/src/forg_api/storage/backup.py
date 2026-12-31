"""Copies FORG's database while it is in use, checks the copies, and restores one.

    python -m forg_api.storage.backup create
    python -m forg_api.storage.backup list
    python -m forg_api.storage.backup verify <file>
    python -m forg_api.storage.backup restore <file> --stopped

A copy holds everything that the database holds: accounts, plans, and GitHub tokens, which
stay encrypted with FORG_CREDENTIAL_KEY. That key and the repository snapshots are not in it.
``restore`` needs the API to be stopped, and keeps the database that it replaces.
"""

import argparse
import asyncio
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys

from forg_api.core.config import Settings, get_settings
from forg_api.storage.database import CURRENT_SCHEMA_VERSION

logger = logging.getLogger(__name__)

EVERY = timedelta(days=1)
CHECK_SECONDS = 3_600.0
_NAME = re.compile(r"forg-(\d{8}T\d{12})Z\.db")


class BackupError(RuntimeError):
    pass


def folder(settings: Settings) -> Path:
    if settings.backup_directory:
        return Path(settings.backup_directory)
    return Path(settings.database_path).absolute().parent / "backups"


def backups(directory: Path) -> list[Path]:
    """FORG's own copies, the oldest first. Nothing else in the folder is ever touched."""
    if not directory.is_dir():
        return []
    return sorted(
        item for item in directory.iterdir()
        if _NAME.fullmatch(item.name) and item.is_file() and not item.is_symlink()
    )


def taken_at(backup: Path) -> datetime:
    match = _NAME.fullmatch(backup.name)
    if match is None:
        raise BackupError("This is not one of FORG's backups.")
    return datetime.strptime(match[1], "%Y%m%dT%H%M%S%f").replace(tzinfo=timezone.utc)


def _open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=10)


def verify(path: Path) -> dict[str, int]:
    """Check that a file is a whole FORG database, and count what is in it."""
    if not path.is_file():
        raise BackupError("There is no such file.")
    try:
        with closing(_open(path)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise BackupError("The database is damaged.")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise BackupError("The database has records that refer to missing ones.")
            version = connection.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
            if not version:
                raise BackupError("This is not a database of FORG.")
            if version > CURRENT_SCHEMA_VERSION:
                raise BackupError("The database is from a newer version of FORG.")
            counts = {
                table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("users", "tasks", "repositories", "audit_events")
            }
    except sqlite3.Error as error:
        raise BackupError("The database cannot be read, or is not one of FORG's.") from error
    return {"schema": version, **counts}


def _copy(source: Path, target: Path) -> None:
    """Copy a database, also while others write to it, readable only by its owner."""
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(_open(source)) as original, closing(sqlite3.connect(target)) as copy:
        original.backup(copy)
    with target.open("rb") as file:
        os.fsync(file.fileno())


def create(database: Path, directory: Path, keep: int) -> Path:
    """Make and check a copy. Older ones are removed only after that has worked."""
    if not database.is_file():
        raise BackupError("There is no database to copy.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"forg-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}Z.db"
    partial = target.with_suffix(".partial")
    try:
        _copy(database, partial)
        verify(partial)
        os.replace(partial, target)
    except sqlite3.Error as error:
        raise BackupError("The database could not be copied.") from error
    finally:
        partial.unlink(missing_ok=True)
    for old in backups(directory)[:-keep]:
        old.unlink(missing_ok=True)
    return target


def restore(backup: Path, database: Path) -> Path | None:
    """Put a checked copy in place of the database. Returns where the earlier one is now."""
    verify(backup)
    partial = database.with_name(f"{database.name}.restoring")
    partial.unlink(missing_ok=True)
    try:
        _copy(backup, partial)
        verify(partial)
        kept = None
        if database.exists():
            # Fails while another process is writing. It cannot notice one that is idle.
            with closing(sqlite3.connect(database, timeout=1)) as connection:
                connection.execute("BEGIN EXCLUSIVE")
                connection.rollback()
            now = datetime.now(timezone.utc)
            kept = database.with_name(f"{database.name}.replaced-{now:%Y%m%dT%H%M%S%f}Z")
            os.link(database, kept)
        os.replace(partial, database)
    except sqlite3.Error as error:
        raise BackupError("The database is in use. Stop the API first.") from error
    finally:
        partial.unlink(missing_ok=True)
    return kept


def create_if_due(settings: Settings) -> Path | None:
    directory = folder(settings)
    known = backups(directory)
    if known and datetime.now(timezone.utc) - taken_at(known[-1]) < EVERY:
        return None
    return create(Path(settings.database_path), directory, settings.backup_keep)


async def run_forever(settings: Settings) -> None:
    """Make a copy every day, if FORG_BACKUP_DIRECTORY is set."""
    while settings.backup_directory:
        try:
            await asyncio.to_thread(create_if_due, settings)
        except Exception as error:
            logger.error("The daily backup failed (%s).", type(error).__name__)
        await asyncio.sleep(CHECK_SECONDS)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m forg_api.storage.backup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("verify").add_argument("file", type=Path)
    restoring = commands.add_parser("restore")
    restoring.add_argument("file", type=Path)
    restoring.add_argument(
        "--stopped", action="store_true", required=True, help="confirm that the API is stopped"
    )
    options = parser.parse_args(argv)
    settings = get_settings()
    database = Path(settings.database_path)
    try:
        if options.command == "create":
            made = create(database, folder(settings), settings.backup_keep)
            print(f"{made}  {verify(made)}")
        elif options.command == "list":
            for item in backups(folder(settings)):
                print(f"{item}  {item.stat().st_size} bytes")
        elif options.command == "verify":
            print(verify(options.file))
        else:
            kept = restore(options.file, database)
            print(f"Restored {verify(database)}")
            if kept is not None:
                print(f"The earlier database is {kept}")
            print(
                "Changes since the backup are gone, including suspensions, withdrawn consent, "
                "and disconnected GitHub accounts. Check these before you start the API."
            )
    except (BackupError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
