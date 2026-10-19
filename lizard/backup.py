"""Local disaster-recovery backup for Lizard's non-secret persistent state.

GitHub protects the source code; this protects the runtime state that lives in
SQLite (trades, positions, order journal, candidates/evidence, edge states,
wallet, learning epoch, meta). The only persistent state outside SQLite is the
secrets in `.env` (never backed up here) and regenerable caches/logs.

Design constraints: a consistent snapshot via SQLite's own backup API (safe
while the daemon runs), validated before it is published, atomic rename so a
failed attempt never destroys the last good backup, and bounded retention.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .config import ROOT

FORMAT_VERSION = 1
ARCHIVE_RE = re.compile(r"^lizard-backup-(\d{4})-(\d{2})-(\d{2})-(\d{6})\.zip$")
REQUIRED_TABLES = ("trades", "positions", "order_events", "meta", "wallet",
                   "candidates", "edge_states")
SECRET_KEY_RE = re.compile(r"(secret|token|password|passwd|api[_-]?key|private[_-]?key|proxy)", re.I)


def default_backup_dir() -> str:
    return str(Path.home() / "TradingBackups" / "Lizard")


def _git_sha() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT),
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or None if out.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def _redacted_env(env_path: str) -> tuple[str, list[str]]:
    """Non-secret `.env` lines plus the names of the secret lines excluded."""
    try:
        raw = Path(env_path).read_text()
    except OSError:
        return "", []
    kept: list[str] = []
    excluded: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            if stripped:
                kept.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if SECRET_KEY_RE.search(key):
            excluded.append(key)
            kept.append(f"# {key}=<REDACTED — restore separately>")
        else:
            kept.append(line)
    return "\n".join(kept) + "\n", excluded


def snapshot_sqlite(src_path: str, out_path: str) -> None:
    """Transactionally consistent standalone copy via SQLite's backup API."""
    src = sqlite3.connect(src_path)
    try:
        dst = sqlite3.connect(out_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def verify_sqlite(path: str) -> tuple[bool, str]:
    """Open the file, run integrity_check, and confirm the important tables."""
    try:
        conn = sqlite3.connect(path)
    except sqlite3.Error as exc:
        return False, f"cannot open: {exc}"
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        integrity = (result[0] if result else "unknown")
        if str(integrity).lower() != "ok":
            return False, f"integrity_check={integrity}"
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        missing = [t for t in REQUIRED_TABLES if t not in tables]
        if missing:
            return False, f"missing tables: {','.join(missing)}"
        return True, "ok"
    except sqlite3.Error as exc:
        return False, f"query failed: {exc}"
    finally:
        conn.close()


def _acquire_db_lock(db_path: str):
    """Take and RETURN the exclusive instance lock (or None when the daemon
    holds it). The caller must keep the handle open for as long as it needs the
    lock and close it to release; a check-then-release gap would let a daemon
    start against files being replaced."""
    lock_path = f"{db_path}.lock"
    handle = open(lock_path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        return None


def _db_lock_free(db_path: str) -> bool:
    """True when no live engine holds the instance lock for this database."""
    handle = _acquire_db_lock(db_path)
    if handle is None:
        return False
    handle.close()
    return True


def create_backup(db_path: str, dest_dir: str | None = None, *,
                  env_path: str | None = None, now: datetime | None = None,
                  launchd_path: str | None = None) -> dict:
    """Create a validated, self-contained backup archive. Never raises; returns
    {"ok": bool, ...}. On any failure the previous backups are untouched."""
    dest = Path(dest_dir or default_backup_dir())
    now = now or datetime.now()
    stamp = now.strftime("%Y-%m-%d-%H%M%S")
    final = dest / f"lizard-backup-{stamp}.zip"
    tmp_zip = dest / f".tmp-lizard-backup-{stamp}.zip"
    tmp_db = dest / f".tmp-lizard-{stamp}.db"
    try:
        if not os.path.exists(db_path):
            return {"ok": False, "error": f"database not found: {db_path}"}
        dest.mkdir(parents=True, exist_ok=True)

        snapshot_sqlite(db_path, str(tmp_db))
        ok, detail = verify_sqlite(str(tmp_db))
        if not ok:
            return {"ok": False, "error": f"snapshot validation failed: {detail}"}

        env_text, excluded_secrets = _redacted_env(env_path or str(ROOT / ".env"))

        conn = sqlite3.connect(str(tmp_db))
        try:
            tables = sorted(r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
            counts = {}
            for t in ("trades", "positions", "order_events", "candidates", "edge_states"):
                try:
                    counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                except sqlite3.Error:
                    counts[t] = None
            row = conn.execute("SELECT value FROM meta WHERE key='learning_epoch'").fetchone()
            epoch = row[0] if row else None
        finally:
            conn.close()

        included = ["lizard.db", "manifest.json"]
        if env_text:
            included.append("env.nonsecret")
        launch = launchd_path or str(Path.home() / "Library" / "LaunchAgents" / "com.lizard.agent.plist")
        include_launchd = os.path.exists(launch)
        if include_launchd:
            included.append("launchd/com.lizard.agent.plist")

        manifest = {
            "app": "Lizard",
            "format_version": FORMAT_VERSION,
            "timestamp": now.astimezone(timezone.utc).isoformat(),
            "git_sha": _git_sha(),
            "database": "lizard.db",
            "integrity": "ok",
            "tables": tables,
            "learning_epoch": epoch,
            "counts": counts,
            "included_files": included,
            "excluded_secret_keys": sorted(excluded_secrets),
        }

        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(str(tmp_db), "lizard.db")
            if env_text:
                z.writestr("env.nonsecret", env_text)
            if include_launchd:
                try:
                    z.write(launch, "launchd/com.lizard.agent.plist")
                except OSError:
                    included_files = manifest.get("included_files")
                    if isinstance(included_files, list):
                        included_files.remove("launchd/com.lizard.agent.plist")
            z.writestr("manifest.json", json.dumps(manifest, indent=2))

        # Validate the finished archive before publishing it.
        with zipfile.ZipFile(tmp_zip) as z:
            if z.testzip() is not None:
                return {"ok": False, "error": "archive failed integrity test"}
            if "manifest.json" not in z.namelist() or "lizard.db" not in z.namelist():
                return {"ok": False, "error": "archive missing required entries"}

        os.replace(tmp_zip, final)
        manifest["archive"] = str(final)
        manifest["bytes"] = os.path.getsize(final)
        return {"ok": True, **manifest}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    finally:
        for leftover in (tmp_zip, tmp_db):
            try:
                os.remove(leftover)
            except OSError:
                pass


def _parse_stamp(name: str) -> datetime | None:
    m = ARCHIVE_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def apply_retention(dest_dir: str, daily: int = 7, weekly: int = 4,
                    monthly: int = 6) -> list[str]:
    """Keep the newest `daily`, then the newest per ISO week up to `weekly`, then
    the newest per month up to `monthly`; delete the rest. The newest backup is
    never deleted. Returns the deleted filenames."""
    dest = Path(dest_dir)
    if not dest.is_dir():
        return []
    entries = []
    for name in os.listdir(dest):
        dt = _parse_stamp(name)
        if dt is not None:
            entries.append((name, dt))
    entries.sort(key=lambda e: e[1], reverse=True)
    keep = {name for name, _ in entries[:max(1, daily)]}
    seen_weeks: set[tuple[int, int]] = set()
    added = 0
    if weekly > 0:
        for name, dt in entries:
            if name in keep:
                continue
            week = dt.isocalendar()[:2]
            if week in seen_weeks:
                continue
            seen_weeks.add(week)
            keep.add(name)
            added += 1
            if added >= weekly:
                break
    seen_months: set[tuple[int, int]] = set()
    added = 0
    if monthly > 0:
        for name, dt in entries:
            if name in keep:
                continue
            month = (dt.year, dt.month)
            if month in seen_months:
                continue
            seen_months.add(month)
            keep.add(name)
            added += 1
            if added >= monthly:
                break
    deleted = []
    for name, _ in entries:
        if name not in keep:
            try:
                os.remove(dest / name)
                deleted.append(name)
            except OSError:
                pass
    return deleted


def restore_backup(archive: str, db_path: str, *, now: datetime | None = None) -> dict:
    """Restore the SQLite snapshot from an archive to `db_path`. Refuses while a
    live engine holds the instance lock. The existing database and its WAL/SHM
    are preserved alongside as `.bak-<stamp>` before replacement. Does not touch
    the broker: normal reconciliation remains authoritative after restart."""
    if not os.path.exists(archive):
        return {"ok": False, "error": f"archive not found: {archive}"}
    lock = _acquire_db_lock(db_path)
    if lock is None:
        return {"ok": False, "error": "Lizard is running (instance lock held) — stop the daemon first"}
    tmp_db = f"{db_path}.restore.tmp"
    try:
        with zipfile.ZipFile(archive) as z:
            names = z.namelist()
            if "manifest.json" not in names or "lizard.db" not in names:
                return {"ok": False, "error": "archive missing manifest.json or lizard.db"}
            manifest = json.loads(z.read("manifest.json"))
            with z.open("lizard.db") as src, open(tmp_db, "wb") as out:
                shutil.copyfileobj(src, out)

        ok, detail = verify_sqlite(tmp_db)
        if not ok:
            return {"ok": False, "error": f"backup database invalid: {detail}"}

        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        preserved = []
        for suffix in ("", "-wal", "-shm"):
            existing = f"{db_path}{suffix}"
            if os.path.exists(existing):
                target = f"{db_path}.bak-{stamp}{suffix}"
                os.replace(existing, target)
                preserved.append(target)
        os.replace(tmp_db, db_path)
        return {"ok": True, "database": db_path, "manifest": manifest,
                "preserved": preserved}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    finally:
        try:
            os.remove(tmp_db)
        except OSError:
            pass
        # Release the instance lock only after every file operation is done.
        lock.close()
