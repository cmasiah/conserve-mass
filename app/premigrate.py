"""Run by the entrypoint just before `alembic upgrade head`.

An update that changes the database can't simply be undone by starting the older image
again: the older image doesn't know the newer database and refuses to start. So:

  * before a migration, the database is copied to backups/pre-migrate-<revision>-<time>.db;
  * when an image starts on a database newer than itself and such a copy was made in the last
    half hour (an update that just failed and was rolled back), that copy is put back. The
    newer database is kept beside it as backups/failed-update-<time>.db, never deleted.

Nothing here may stop the app from starting: every problem is printed and left to Alembic.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

DB_NAME = "conserve-mass.db"
PREFIX = "pre-migrate-"
STAMP = "%Y%m%d-%H%M%S"
KEEP = 3                      # pre-migrate copies kept
RESTORE_WITHIN = 30 * 60      # seconds: only a copy this fresh is put back by itself


def db_revision(db: Path) -> str | None:
    if not db.is_file():
        return None
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _copy(src: Path, dest: Path) -> None:
    """An online copy (what is still in the write-ahead log comes along)."""
    a, b = sqlite3.connect(src), sqlite3.connect(dest)
    try:
        with b:
            a.backup(b)
    finally:
        b.close()
        a.close()
    dest.chmod(dest.stat().st_mode & ~0o007)


def _revision_of(copy: Path) -> str:
    return copy.name[len(PREFIX):-len("-00000000-000000.db")]


def prepare(config_dir: Path, revisions: set[str], head: str, now: float | None = None) -> str:
    """What was done: "none", "backup", "restored" or "unknown" (a newer database and no
    fresh copy to go back to)."""
    now = time.time() if now is None else now
    db, backups = config_dir / DB_NAME, config_dir / "backups"
    rev = db_revision(db)
    if rev is None or rev == head:
        return "none"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now).strftime(STAMP)
    copies = sorted((p for p in backups.glob(f"{PREFIX}*.db") if p.is_file() and not p.is_symlink()),
                    key=lambda p: p.stat().st_mtime)
    if rev in revisions:
        _copy(db, backups / f"{PREFIX}{rev}-{stamp}.db")
        for old in copies[:max(0, len(copies) + 1 - KEEP)]:
            old.unlink(missing_ok=True)
        print(f"[conserve-mass] database copied before migrating from {rev}")
        return "backup"
    fresh = [p for p in copies if _revision_of(p) in revisions and now - p.stat().st_mtime <= RESTORE_WITHIN]
    if not fresh:
        print(f"[conserve-mass] the database is from a newer version ({rev}) than this image and there is no "
              "copy from the last half hour to go back to. Start the newer image again, or step the database "
              "back with it first (alembic downgrade).")
        return "unknown"
    aside = backups / f"failed-update-{stamp}.db"
    _copy(db, aside)
    for tail in ("", "-wal", "-shm"):
        Path(str(db) + tail).unlink(missing_ok=True)
    _copy(fresh[-1], db)
    print(f"[conserve-mass] rolled back: the database from before the update ({fresh[-1].name}) is in use again; "
          f"the newer one is kept as backups/{aside.name}")
    return "restored"


def main() -> int:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        script = ScriptDirectory.from_config(Config("alembic.ini"))
        revisions = {r.revision for r in script.walk_revisions()}
        prepare(Path(os.environ.get("CONFIG_DIR", "/config")), revisions, script.get_current_head())
    except Exception as e:  # noqa: BLE001 — never in the way of starting
        print(f"[conserve-mass] pre-migration step skipped: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
