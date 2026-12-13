"""Nightly online SQLite backup into /config/backups (safe while the app is running)."""
import logging
import sqlite3
from datetime import datetime, timedelta

from app.config import get_settings

log = logging.getLogger(__name__)


def run_backup() -> str:
    s = get_settings()
    s.backup_dir.mkdir(parents=True, exist_ok=True)
    src_path = s.config_dir / "conserve-mass.db"
    dest_path = s.backup_dir / f"conserve-mass-{datetime.now():%Y%m%d-%H%M%S}.db"

    src = sqlite3.connect(src_path)
    dest = sqlite3.connect(dest_path)
    try:
        with dest:
            src.backup(dest)
        ok = dest.execute("PRAGMA quick_check").fetchone()
    finally:
        dest.close()
        src.close()
    if not ok or ok[0] != "ok":             # a copy that can't be read back is worse than none
        dest_path.unlink(missing_ok=True)
        raise RuntimeError(f"Backup failed its check ({ok[0] if ok else 'no answer'}); nothing was kept")
    dest_path.chmod(dest_path.stat().st_mode & ~0o007)      # tokens are in there: not for every user of the machine

    cutoff = datetime.now() - timedelta(days=s.backup_keep_days)
    for old in s.backup_dir.glob("conserve-mass-*.db"):
        if datetime.fromtimestamp(old.stat().st_mtime) < cutoff:
            old.unlink(missing_ok=True)
    log.info("Database backed up to %s", dest_path)
    return str(dest_path)
