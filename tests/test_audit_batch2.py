"""Audit batch 2 (secrets, deploy, the update path)."""
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _db(path: Path, rev: str, note: str = "") -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num TEXT)")
    con.execute("INSERT INTO alembic_version VALUES (?)", (rev,))
    con.execute("CREATE TABLE note (t TEXT)")
    con.execute("INSERT INTO note VALUES (?)", (note,))
    con.commit()
    con.close()


def _note(path: Path) -> str:
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT t FROM note").fetchone()[0]
    finally:
        con.close()


# ------------------------------------------------------------------ D3: a copy before migrating, put back after a failed update

def test_the_database_is_copied_before_a_migration_and_only_then(tmp_path):
    from app import premigrate as pm
    known = {"0001", "0002"}
    assert pm.prepare(tmp_path, known, "0002") == "none"                         # no database yet
    _db(tmp_path / pm.DB_NAME, "0002")
    assert pm.prepare(tmp_path, known, "0002") == "none"                         # already at head
    (tmp_path / pm.DB_NAME).unlink()
    _db(tmp_path / pm.DB_NAME, "0001", "before")
    for i in range(5):
        assert pm.prepare(tmp_path, known, "0002", now=1_800_000_000 + i) == "backup"
    copies = sorted((tmp_path / "backups").glob("pre-migrate-0001-*.db"))
    assert len(copies) == pm.KEEP and _note(copies[-1]) == "before"              # the newest few are kept
    assert copies[-1].stat().st_mode & 0o007 == 0


def test_an_older_image_gets_its_database_back_only_right_after_a_failed_update(tmp_path):
    from app import premigrate as pm
    old_image = {"0001"}
    _db(tmp_path / pm.DB_NAME, "0001", "before")
    assert pm.prepare(tmp_path, {"0001", "0002"}, "0002", now=1_800_000_000) == "backup"   # the update starts
    (tmp_path / pm.DB_NAME).unlink()
    _db(tmp_path / pm.DB_NAME, "0002", "after")                                   # ...and migrates
    copy = next((tmp_path / "backups").glob("pre-migrate-*.db"))
    os.utime(copy, (1_800_000_000, 1_800_000_000))
    # days later: nothing is put back by itself, the newer database stays as it is
    assert pm.prepare(tmp_path, old_image, "0001", now=1_800_000_000 + 86_400) == "unknown"
    assert _note(tmp_path / pm.DB_NAME) == "after"
    # minutes later (the rollback of a failed update): the copy is in use again, the newer one kept aside
    assert pm.prepare(tmp_path, old_image, "0001", now=1_800_000_000 + 240) == "restored"
    assert _note(tmp_path / pm.DB_NAME) == "before" and pm.db_revision(tmp_path / pm.DB_NAME) == "0001"
    aside = list((tmp_path / "backups").glob("failed-update-*.db"))
    assert len(aside) == 1 and _note(aside[0]) == "after"


def test_the_pre_migration_step_never_stops_the_start(tmp_path, monkeypatch, capsys):
    from app import premigrate as pm
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(ROOT)
    (tmp_path / pm.DB_NAME).write_bytes(b"not a database")
    assert pm.main() == 0
    monkeypatch.setattr(pm, "prepare", lambda *a, **k: 1 / 0)
    assert pm.main() == 0 and "skipped" in capsys.readouterr().out
    entry = (ROOT / "docker" / "entrypoint.sh").read_text()
    assert entry.index("python -m app.premigrate || true") < entry.index("alembic upgrade head")


# ------------------------------------------------------------------ D4, D12: backups

def test_a_backup_is_checked_and_not_readable_by_everyone(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import backup
    monkeypatch.setattr(get_settings(), "config_dir", tmp_path)
    _db(tmp_path / "conserve-mass.db", "0001", "x")
    made = Path(backup.run_backup())
    assert _note(made) == "x" and made.stat().st_mode & 0o007 == 0

    real = sqlite3.connect

    class Bad(sqlite3.Connection):
        def execute(self, sql, *a):
            if "quick_check" in sql:
                return super().execute("SELECT 'row 3 missing from index'")
            return super().execute(sql, *a)
    made.unlink()
    monkeypatch.setattr(backup.sqlite3, "connect", lambda p: real(p, factory=Bad) if "backups" in str(p) else real(p))
    with pytest.raises(RuntimeError):
        backup.run_backup()
    assert list((tmp_path / "backups").glob("*.db")) == []                        # a bad copy isn't kept


# ------------------------------------------------------------------ D5: a short secret

def test_a_short_secret_keeps_the_public_pages_off(monkeypatch):
    from app.config import Settings
    full = dict(orchard_client_id="a", orchard_client_secret="b", orchard_base_url="https://o.example.test",
                link_client_id="a", link_client_secret="b", link_base_url="https://l.example.test")
    short = Settings(session_secret="hunter2", **full)
    assert short.secret_weak and not short.orchard_ready and not short.link_ready
    long = Settings(session_secret="x" * 32, **full)
    assert not long.secret_weak and long.orchard_ready and long.link_ready
    unset = Settings(session_secret="", **full)                                   # a random key per run: fine
    assert not unset.secret_weak and unset.orchard_ready and unset.link_ready


# ------------------------------------------------------------------ D11

def test_github_is_asked_again_on_request_only_now_and_then(monkeypatch):
    from app.services import version
    monkeypatch.setattr(version, "_forced_at", None)
    assert version.may_force() is True and version.may_force() is False
    monkeypatch.setattr(version, "_forced_at", version.utcnow() - version.FORCE_EVERY)
    assert version.may_force() is True


# ------------------------------------------------------------------ D1, D2, D6, D7, D9: the scripts and the build

def _watcher(appdata: Path, src: Path):
    env = dict(os.environ, CMASS_APPDATA_DIR=str(appdata), CMASS_SRC_DIR=str(src))
    return subprocess.run(["bash", str(ROOT / "unraid" / "update-watcher.sh")], env=env, capture_output=True, text=True)


def test_the_host_watcher_never_writes_through_a_planted_link(tmp_path):
    appdata, src = tmp_path / "appdata", tmp_path / "src"
    appdata.mkdir()
    src.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("precious")
    victim.chmod(0o600)
    for name in ("updater-heartbeat", "update-status", "update-last.log", "update-requested"):
        (appdata / name).symlink_to(victim)
    assert _watcher(appdata, src).returncode == 0
    assert victim.read_text() == "precious" and victim.stat().st_mode & 0o777 == 0o600
    hb = appdata / "updater-heartbeat"
    assert not hb.is_symlink() and hb.read_text().strip() == "watcher=2"
    assert not (appdata / "update-requested").exists()                            # a linked request is dropped, not run
    assert (src / ".watcher").stat().st_mode & 0o777 == 0o700
    # a real request runs update.sh from the script folder and reports through plain files
    (src / "update.sh").write_text('echo "ran with: $*"; exit 3\n')
    (appdata / "update-requested").write_text("by=Boss\ntag=1.2.3; rm -rf /\n")
    _watcher(appdata, src)
    assert victim.read_text() == "precious"
    assert (appdata / "update-last.log").read_text().strip() == "ran with:"        # a tag that isn't a tag is dropped
    assert "result=failed" in (appdata / "update-status").read_text() and not (appdata / "update-status").is_symlink()


def test_the_scripts_and_the_build_keep_their_guards():
    for script in ("update.sh", "unraid/update-watcher.sh"):
        assert subprocess.run(["bash", "-n", str(ROOT / script)]).returncode == 0
    up = (ROOT / "update.sh").read_text()
    assert "conserve-mass/$sha" in up and "/$BRANCH" not in up                    # scripts come from the image's commit
    assert "docker image prune -f --filter" in up
    docker = (ROOT / "Dockerfile").read_text()
    assert "forwarded-allow-ips=*" not in docker and "FORWARDED_ALLOW_IPS=127.0.0.1," in docker
    import yaml
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "docker.yml").read_text())
    assert ci["permissions"] == {"contents": "read"} and "permissions" not in ci["jobs"]["test"]
    assert ci["jobs"]["image"]["permissions"] == {"contents": "write", "packages": "write"}
    assert ci["concurrency"]["group"].startswith("build-image-")
