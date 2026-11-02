from __future__ import annotations

import argparse
import dataclasses
import fcntl
import logging
import os
import sys
import time

from .config import load_settings
from .engine import Engine
from .web import Dashboard

log = logging.getLogger(__name__)


def setup_logging(debug: bool, log_path: str) -> None:
    from logging.handlers import RotatingFileHandler
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        handlers.append(RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=5,
                                            encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lizard — Delta crypto paper-trading platform")
    parser.add_argument("--once", action="store_true", help="run a single pass and exit")
    parser.add_argument("--check", action="store_true", help="test Delta connectivity and exit")
    parser.add_argument("--reset", action="store_true",
                        help="FULL WIPE: delete trades, wallet, positions, orders and learning, then exit")
    parser.add_argument("--reset-learning", action="store_true",
                        help="start a fresh learning epoch (keep positions/orders/wallet/audit trades) and exit")
    parser.add_argument("--start-run", nargs="?", const=10, type=int, metavar="DAYS",
                        help="start a pre-registered forward run (default 10 days): fresh learning "
                             "epoch plus a fixed, durable pass/fail record, then exit")
    parser.add_argument("--rebase-baseline", action="store_true",
                        help="reset the catastrophic-drawdown peak to current equity and exit")
    parser.add_argument("--backup", action="store_true",
                        help="create a consistent disaster-recovery backup now and exit")
    parser.add_argument("--backup-dir", default=None,
                        help="override backup destination (default ~/TradingBackups/Lizard)")
    parser.add_argument("--restore", metavar="ARCHIVE", default=None,
                        help="restore a backup archive (daemon must be stopped) and exit")
    parser.add_argument("--interval", type=int, default=None, help="loop interval in seconds")
    parser.add_argument("--port", type=int, default=None, help="dashboard port (default 4002)")
    parser.add_argument("--no-web", action="store_true", help="disable the local dashboard")
    parser.add_argument("--live", action="store_true",
                        help="arm Delta's live write endpoints (orders/positions/transfers)")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    args = parser.parse_args(argv)

    settings = load_settings()
    if args.live and not settings.live_trading:
        settings = dataclasses.replace(settings, live_trading=True)
    setup_logging(args.debug, settings.log_path)

    # Backup/restore do not construct the engine: they must never touch live
    # trading state, and the engine's recover_state() writes to the journal.
    if args.backup:
        from . import backup
        result = backup.create_backup(settings.db_path, args.backup_dir or settings.backup_dir)
        if result.get("ok"):
            backup.apply_retention(args.backup_dir or settings.backup_dir,
                                   settings.backup_daily_keep, settings.backup_weekly_keep,
                                   settings.backup_monthly_keep)
        print(result)
        return 0 if result.get("ok") else 1

    if args.restore:
        from . import backup
        result = backup.restore_backup(args.restore, settings.db_path)
        print(result)
        return 0 if result.get("ok") else 1

    # --check is a read-only connectivity probe: construct the engine without
    # recovering/mutating the journal so it is safe to run beside a live daemon.
    if args.check:
        # Read-only store: the probe must not migrate/backfill/compact beside a
        # running daemon, and must not create a database that does not exist.
        engine = Engine(settings, recover=False, read_only_store=True)
        result = engine.connection_test()
        print(result)
        engine.close()
        return 0 if result["public"] else 1

    # Single authoritative engine per machine: an exclusive advisory lock on a
    # file next to the database. flock is released automatically when the
    # process dies, so a crash can never leave a stale lock that blocks restart.
    # The lock is taken BEFORE the engine is constructed, because Engine.__init__
    # opens the DB, runs migrations and recovers/rolls back in-flight journal
    # rows; two instances must never do that concurrently.
    lock_path = f"{settings.db_path}.lock"
    lock_handle = open(lock_path, "a")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Only the holder writes the pid, and without truncating first so a
        # refused second instance cannot clobber it.
        lock_handle.seek(0)
        lock_handle.truncate()
        lock_handle.write(str(os.getpid()))
        lock_handle.flush()
    except OSError:
        log.error("another Lizard engine already holds %s — refusing to start a second "
                  "trading instance", lock_path)
        lock_handle.close()
        return 1

    # Reset commands must work even when the journal contains a duplicate or
    # otherwise unrecoverable row: they operate on the store, not the broker.
    engine = Engine(settings, recover=not (args.reset or args.reset_learning))

    if args.reset:
        if engine._has_unmanaged_exposure():
            log.error("refusing --reset: live/uncertain exposure exists — close or "
                      "reconcile owned positions first")
            engine.close()
            return 1
        engine.store.reset()
        log.info("FULL WIPE: trades, wallet, positions and orders deleted")
        engine.close()
        return 0

    if args.reset_learning:
        info = engine.reset_learning()
        print(info)
        engine.close()
        return 0

    if args.start_run:
        info = engine.start_run(args.start_run)
        print(info)
        engine.close()
        return 0

    if args.rebase_baseline:
        info = engine.rebase_risk_baseline()
        print(info)
        engine.close()
        return 0

    if not settings.api_key or "your" in settings.api_key.lower():
        log.warning("Delta API key not set — signed read endpoints will fail. Public data still works.")

    if settings.live_trading:
        log.warning("LIVE TRADING ENABLED — Delta write endpoints (orders/positions/transfers) are armed")
    else:
        log.info("live trading disabled — Delta write endpoints are locked (paper-safe)")

    interval = args.interval or settings.loop_seconds
    port = args.port or settings.port
    dashboard = Dashboard(port, engine)
    if not args.no_web:
        try:
            dashboard.start()
        except OSError as exc:
            log.error("cannot bind dashboard port %d (%s) — another lizard instance is likely "
                      "already running on http://127.0.0.1:%d", port, exc, port)
            engine.close()
            return 1
        log.info("Dashboard on http://127.0.0.1:%d (localhost only)", port)

    engine.start_feed()

    try:
        if args.once:
            engine.run_pass()
            dashboard.update(engine.snapshot())
            log.info("equity=%.2f realized=%.2f open=%d", engine.broker.equity, engine.broker.realized, len(engine.broker.positions))
            return 0
        log.info("Lizard running (interval=%ds)", interval)
        while True:
            engine.drain_actions()
            try:
                engine.run_pass()
            except Exception as exc:  # noqa: BLE001
                log.error("pass failed: %s", exc)
            dashboard.update(engine.snapshot())
            time.sleep(interval)
    except KeyboardInterrupt:
        log.info("stopped by user")
        return 0
    finally:
        dashboard.stop()
        engine.close()


if __name__ == "__main__":
    sys.exit(main())
