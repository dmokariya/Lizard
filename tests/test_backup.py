import dataclasses
import fcntl
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone

from lizard import backup
from lizard.config import load_settings
from lizard.engine import Engine
from lizard.paper import Fill
from lizard.store import Store


def _seed_db(path: str) -> Store:
    s = Store(path)
    s.set_meta("learning_epoch", "2026-01-01T00:00:00+00:00")
    s.wallet_deposit(500.0, "test")
    s.record_candidates([{
        "at": datetime.now(timezone.utc).isoformat(), "strategy": "MomentumRider",
        "symbol": "BTCUSD", "side": "long", "entry_ref": 100.0, "accepted": 1,
        "families": json.dumps(["price"])}])
    s.save_edge_state("MomentumRider", {"state": "PROMISING", "samples": 40,
                                        "expectancy": 0.001, "profit_factor": 1.2,
                                        "max_drawdown": 0.1, "oos_expectancy": 0.001,
                                        "active_days": 6, "reason": "test"}, 0.5)
    now = datetime.now(timezone.utc).isoformat()
    s.record_trade(Fill(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                        entry_price=100.0, exit_price=105.0, stop_price=95.0,
                        target_price=110.0, pnl=5.0, reason="target",
                        opened_at=now, closed_at=now, client_id="c1"), regime="trend")
    return s


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "lizard.db")
        self.store = _seed_db(self.db)
        self.dest = os.path.join(self.tmp, "backups")
        self.env = os.path.join(self.tmp, ".env")
        with open(self.env, "w") as f:
            f.write("DELTA_API_KEY=super-secret\nLIZARD_FILL_MODE=taker\n# comment\n")

    def tearDown(self):
        self.store.close()

    def test_backup_creates_valid_archive_and_manifest(self):
        res = backup.create_backup(self.db, self.dest, env_path=self.env,
                                   launchd_path=os.path.join(self.tmp, "none.plist"))
        self.assertTrue(res["ok"], res.get("error"))
        self.assertTrue(os.path.exists(res["archive"]))
        self.assertEqual(res["integrity"], "ok")
        self.assertEqual(res["counts"]["trades"], 1)
        self.assertEqual(res["learning_epoch"], "2026-01-01T00:00:00+00:00")
        # no temp leftovers
        self.assertEqual([f for f in os.listdir(self.dest) if f.startswith(".tmp")], [])
        with zipfile.ZipFile(res["archive"]) as z:
            self.assertIsNone(z.testzip())
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual(manifest["app"], "Lizard")
            self.assertIn("lizard.db", manifest["included_files"])

    def test_secrets_excluded_from_archive(self):
        res = backup.create_backup(self.db, self.dest, env_path=self.env,
                                   launchd_path=os.path.join(self.tmp, "none.plist"))
        self.assertIn("DELTA_API_KEY", res["excluded_secret_keys"])
        with zipfile.ZipFile(res["archive"]) as z:
            env = z.read("env.nonsecret").decode()
        self.assertNotIn("super-secret", env)
        self.assertIn("LIZARD_FILL_MODE=taker", env)
        self.assertIn("<REDACTED", env)

    def test_restore_recovers_state_into_fresh_location(self):
        res = backup.create_backup(self.db, self.dest, env_path=self.env,
                                   launchd_path=os.path.join(self.tmp, "none.plist"))
        target = os.path.join(self.tmp, "fresh", "lizard.db")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        restored = backup.restore_backup(res["archive"], target)
        self.assertTrue(restored["ok"], restored.get("error"))
        conn = sqlite3.connect(target)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT state FROM edge_states ORDER BY id DESC LIMIT 1").fetchone()[0],
                "PROMISING")
            self.assertEqual(
                conn.execute("SELECT value FROM meta WHERE key='learning_epoch'").fetchone()[0],
                "2026-01-01T00:00:00+00:00")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM wallet").fetchone()[0], 1)
        finally:
            conn.close()

    def test_restore_refuses_while_locked(self):
        res = backup.create_backup(self.db, self.dest, env_path=self.env,
                                   launchd_path=os.path.join(self.tmp, "none.plist"))
        holder = open(f"{self.db}.lock", "a")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            blocked = backup.restore_backup(res["archive"], self.db)
            self.assertFalse(blocked["ok"])
            self.assertIn("running", blocked["error"])
        finally:
            holder.close()

    def test_failed_validation_keeps_previous_backups(self):
        good = backup.create_backup(self.db, self.dest, env_path=self.env,
                                    launchd_path=os.path.join(self.tmp, "none.plist"))
        self.assertTrue(good["ok"])
        original = backup.verify_sqlite
        backup.verify_sqlite = lambda path: (False, "synthetic failure")
        try:
            bad = backup.create_backup(self.db, self.dest, env_path=self.env,
                                       launchd_path=os.path.join(self.tmp, "none.plist"))
        finally:
            backup.verify_sqlite = original
        self.assertFalse(bad["ok"])
        archives = [f for f in os.listdir(self.dest) if f.endswith(".zip")]
        self.assertEqual(len(archives), 1)  # only the earlier good one remains

    def test_retention_keeps_bounded_history(self):
        dest = os.path.join(self.tmp, "ret")
        os.makedirs(dest)
        base = datetime(2026, 1, 1, 3, 0, 0)
        for i in range(120):
            ts = base + timedelta(days=i)
            name = f"lizard-backup-{ts.strftime('%Y-%m-%d-%H%M%S')}.zip"
            open(os.path.join(dest, name), "w").close()
        backup.apply_retention(dest, daily=7, weekly=4, monthly=6)
        remaining = sorted(os.listdir(dest))
        # newest is retained
        newest = f"lizard-backup-{(base + timedelta(days=119)).strftime('%Y-%m-%d-%H%M%S')}.zip"
        self.assertIn(newest, remaining)
        self.assertLessEqual(len(remaining), 7 + 4 + 6)


class EngineBackupTests(unittest.TestCase):
    def test_maybe_backup_once_per_day_and_never_raises(self):
        tmp = tempfile.mkdtemp()
        s = dataclasses.replace(load_settings(), db_path=os.path.join(tmp, "lizard.db"),
                                feed_enabled=False, backup_enabled=True,
                                backup_dir=os.path.join(tmp, "bk"), backup_hour=0)
        e = Engine(s)
        try:
            e._maybe_backup()
            files = [f for f in os.listdir(s.backup_dir) if f.endswith(".zip")]
            self.assertEqual(len(files), 1)
            self.assertEqual(e.store.get_meta("backup_daily_at"),
                             datetime.now().date().isoformat())
            # second call same day is a no-op
            e._maybe_backup()
            self.assertEqual(len([f for f in os.listdir(s.backup_dir) if f.endswith(".zip")]), 1)

            # a failure must not raise
            from lizard import backup as backup_mod
            original = backup_mod.create_backup

            def boom(*a, **k):
                raise RuntimeError("boom")

            backup_mod.create_backup = boom
            try:
                e.store.set_meta("backup_daily_at", "")
                e._last_backup_attempt = 0.0
                e._maybe_backup()  # must not raise
            finally:
                backup_mod.create_backup = original
        finally:
            e.close()


if __name__ == "__main__":
    unittest.main()
