from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# Bounded retention for the high-churn audit tables. Trades/positions are kept
# forever (wallet + audit), but lifecycle events and per-strategy evidence
# appraisals are capped so long-running operation cannot grow the DB unbounded.
_ORDER_EVENT_LIMIT = 50000
_EDGE_STATE_HISTORY_LIMIT = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    exit_price REAL NOT NULL,
    pnl REAL NOT NULL,
    reason TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    regime TEXT,
    timeframe TEXT,
    entry_fee REAL NOT NULL DEFAULT 0,
    exit_fee REAL NOT NULL DEFAULT 0,
    slippage_cost REAL NOT NULL DEFAULT 0,
    spread_cost REAL NOT NULL DEFAULT 0,
    funding REAL NOT NULL DEFAULT 0,
    gross_pnl REAL NOT NULL DEFAULT 0,
    notional REAL NOT NULL DEFAULT 0,
    initial_risk REAL NOT NULL DEFAULT 0,
    mfe REAL NOT NULL DEFAULT 0,
    mae REAL NOT NULL DEFAULT 0,
    return_pct REAL NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'EDGE',
    execution_model TEXT,
    learning_eligible INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades(strategy);
CREATE TABLE IF NOT EXISTS positions (
    client_id TEXT PRIMARY KEY,
    venue TEXT NOT NULL DEFAULT 'paper',
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    entry_price REAL NOT NULL,
    entry_ref REAL NOT NULL DEFAULT 0,
    stop_price REAL NOT NULL DEFAULT 0,
    target_price REAL NOT NULL DEFAULT 0,
    contract_value REAL NOT NULL DEFAULT 1,
    notional REAL NOT NULL DEFAULT 0,
    entry_fee REAL NOT NULL DEFAULT 0,
    half_spread REAL NOT NULL DEFAULT 0,
    funding_rate REAL NOT NULL DEFAULT 0,
    entry_slippage REAL NOT NULL DEFAULT 0,
    opened_at TEXT,
    reason TEXT,
    regime TEXT,
    timeframe TEXT,
    state TEXT NOT NULL,
    exchange_order_id TEXT,
    exit_order_id TEXT,
    exit_client_id TEXT,
    exit_ref REAL NOT NULL DEFAULT 0,
    exit_price REAL NOT NULL DEFAULT 0,
    exit_fee REAL NOT NULL DEFAULT 0,
    exit_reason TEXT,
    pnl REAL,
    closed_at TEXT,
    updated_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'EDGE',
    execution_model TEXT,
    learning_eligible INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_positions_state ON positions(state);
CREATE TABLE IF NOT EXISTS order_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL,
    at TEXT NOT NULL,
    state TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_order_events_client ON order_events(client_id);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS wallet (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    amount REAL NOT NULL,
    note TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS backtest (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    params TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS book_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    best_bid REAL NOT NULL DEFAULT 0,
    best_ask REAL NOT NULL DEFAULT 0,
    bid_size REAL NOT NULL DEFAULT 0,
    ask_size REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_book_symbol_at ON book_snapshots(symbol, at);
CREATE TABLE IF NOT EXISTS funnel (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    counts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rejected_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    strategy TEXT,
    symbol TEXT,
    side TEXT,
    entry_ref REAL NOT NULL DEFAULT 0,
    stop_price REAL NOT NULL DEFAULT 0,
    target_price REAL NOT NULL DEFAULT 0,
    qty INTEGER NOT NULL DEFAULT 0,
    notional REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    detail TEXT,
    regime TEXT
);
CREATE INDEX IF NOT EXISTS idx_rejected_reason ON rejected_signals(reason);
CREATE INDEX IF NOT EXISTS idx_rejected_at ON rejected_signals(at);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    execution_model TEXT,
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    regime TEXT,
    entry_ref REAL NOT NULL DEFAULT 0,
    stop_price REAL NOT NULL DEFAULT 0,
    target_price REAL NOT NULL DEFAULT 0,
    qty INTEGER NOT NULL DEFAULT 0,
    notional REAL NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'EDGE',
    accepted INTEGER NOT NULL DEFAULT 0,
    reject_reason TEXT,
    reward_risk REAL NOT NULL DEFAULT 0,
    risk_frac REAL NOT NULL DEFAULT 0,
    cost_frac REAL NOT NULL DEFAULT 0,
    funding_rate REAL NOT NULL DEFAULT 0,
    funding_z REAL,
    rel_ret REAL,
    rel_rank REAL,
    mkt_rel_ret REAL,
    abs_mom REAL,
    trend_sign REAL,
    btc_dir REAL,
    ob_imbalance REAL,
    spread_bps REAL,
    turnover_usd REAL,
    atr_pct REAL,
    vol_dir REAL,
    sweep_state REAL,
    families_aligned INTEGER NOT NULL DEFAULT 0,
    families_present INTEGER NOT NULL DEFAULT 0,
    families TEXT,
    mr_dislocation INTEGER NOT NULL DEFAULT 0,
    cont_dislocation INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolution_status TEXT,
    fwd_15m REAL,
    fwd_30m REAL,
    fwd_1h REAL,
    fwd_4h REAL,
    mfe_pct REAL,
    mae_pct REAL,
    hyp_net REAL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_candidates_resolved ON candidates(resolved, at);
CREATE INDEX IF NOT EXISTS idx_candidates_strategy ON candidates(strategy);
CREATE TABLE IF NOT EXISTS edge_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    execution_model TEXT,
    strategy TEXT NOT NULL,
    state TEXT NOT NULL,
    prior_state TEXT,
    multiplier REAL NOT NULL DEFAULT 1,
    samples INTEGER NOT NULL DEFAULT 0,
    active_days INTEGER NOT NULL DEFAULT 0,
    expectancy REAL NOT NULL DEFAULT 0,
    profit_factor REAL,
    drawdown REAL NOT NULL DEFAULT 0,
    oos_expectancy REAL NOT NULL DEFAULT 0,
    reason TEXT,
    evidence TEXT
);
CREATE INDEX IF NOT EXISTS idx_edge_states_strategy ON edge_states(strategy, id);
CREATE TABLE IF NOT EXISTS hypotheses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    statement TEXT NOT NULL,
    prediction TEXT,
    test TEXT,
    status TEXT NOT NULL DEFAULT 'registered',
    registered_at TEXT NOT NULL,
    resolved_at TEXT,
    verdict TEXT,
    detail TEXT
);
"""

_CANDIDATE_FIELDS: tuple[str, ...] = (
    "execution_spec", "at", "execution_model", "strategy", "symbol", "side", "regime", "entry_ref", "stop_price",
    "target_price", "qty", "notional", "kind", "accepted", "reject_reason",
    "reward_risk", "risk_frac", "cost_frac", "funding_rate", "funding_z",
    "rel_ret", "rel_rank", "mkt_rel_ret", "abs_mom", "trend_sign", "btc_dir",
    "ob_imbalance", "spread_bps", "turnover_usd", "atr_pct", "vol_dir",
    "sweep_state", "families_aligned", "families_present", "families",
    "mr_dislocation", "cont_dislocation",
)

# Columns added after the initial schema; existing databases are migrated in
# place so old trades keep working (missing values default to 0).
_COST_COLUMNS: dict[str, str] = {
    "funding_source": "TEXT NOT NULL DEFAULT 'legacy_unknown'",
    "timestamp_source": "TEXT NOT NULL DEFAULT 'legacy_unknown'",
    "regime": "TEXT",
    "timeframe": "TEXT",
    "entry_fee": "REAL NOT NULL DEFAULT 0",
    "exit_fee": "REAL NOT NULL DEFAULT 0",
    "slippage_cost": "REAL NOT NULL DEFAULT 0",
    "spread_cost": "REAL NOT NULL DEFAULT 0",
    "funding": "REAL NOT NULL DEFAULT 0",
    "gross_pnl": "REAL NOT NULL DEFAULT 0",
    "notional": "REAL NOT NULL DEFAULT 0",
    "initial_risk": "REAL NOT NULL DEFAULT 0",
    "mfe": "REAL NOT NULL DEFAULT 0",
    "mae": "REAL NOT NULL DEFAULT 0",
    "return_pct": "REAL NOT NULL DEFAULT 0",
    # A trade is only usable for learning when it carries a complete, verified
    # entry/exit, costs and strategy provenance. Anything else is written with
    # verified=0 and excluded from every aggregate.
    "verified": "INTEGER NOT NULL DEFAULT 1",
    "client_id": "TEXT",
    # EDGE = strategy signal, LEARNING = unproven strategy, EXPLORATION =
    # RandomScout / epsilon coin-flip. `execution_model` records whether the
    # fill was exchange-verified or a labeled paper simulation.
    "kind": "TEXT NOT NULL DEFAULT 'EDGE'",
    "execution_model": "TEXT",
    "learning_eligible": "INTEGER NOT NULL DEFAULT 1",
}

# positions columns added after the journal shipped. Keep every column that has
# ever been added here so older databases migrate in place.
_POSITION_MIGRATIONS: dict[str, str] = {
    "original_qty": 'INTEGER NOT NULL DEFAULT 0',
    "requested_qty": 'INTEGER NOT NULL DEFAULT 0',
    "filled_qty": 'INTEGER NOT NULL DEFAULT 0',
    "entry_pending": 'INTEGER NOT NULL DEFAULT 0',
    "original_notional": 'REAL NOT NULL DEFAULT 0',
    "partial_exit_value": 'REAL NOT NULL DEFAULT 0',
    "funding_cost": 'REAL NOT NULL DEFAULT 0',
    "funding_source": "TEXT NOT NULL DEFAULT 'estimate'",
    "timestamp_source": "TEXT NOT NULL DEFAULT 'observation'",
    "best_price": 'REAL',
    "worst_price": 'REAL',
    "mfe": 'REAL NOT NULL DEFAULT 0',
    "mae": 'REAL NOT NULL DEFAULT 0',
    "last_exit_scan_ts": 'REAL NOT NULL DEFAULT 0',
    "trail_trigger_r": 'REAL',
    "trail_distance_r": 'REAL',
    "stop_order_id": "TEXT",
    "stop_client_id": "TEXT",
    "stop_order_price": 'REAL NOT NULL DEFAULT 0',
    "stop_protected_qty": 'INTEGER NOT NULL DEFAULT 0',
    "stop_error": "TEXT",

    "exit_client_id": "TEXT",
    "kind": "TEXT NOT NULL DEFAULT 'EDGE'",
    "execution_model": "TEXT",
    "learning_eligible": "INTEGER NOT NULL DEFAULT 1",
    "partial_exit_pnl": "REAL NOT NULL DEFAULT 0",
    "timeframe": "TEXT",
}

# Order of the durable positions journal columns. Kept explicit so the journal
# is readable in SQLite and stable across restarts.
_POSITION_FIELDS: tuple[str, ...] = (
    "client_id", "venue", "strategy", "symbol", "side", "qty", "entry_price",
    "entry_ref", "stop_price", "target_price", "contract_value", "notional",
    "entry_fee", "half_spread", "funding_rate", "entry_slippage", "opened_at",
    "reason", "regime", "timeframe", "state", "exchange_order_id", "exit_order_id",
    "exit_client_id", "exit_ref", "exit_price", "exit_fee", "exit_reason",
    "pnl", "closed_at", "updated_at", "kind", "execution_model", "learning_eligible",
    "partial_exit_pnl",
    "original_qty",
    "requested_qty",
    "filled_qty",
    "entry_pending",
    "original_notional",
    "partial_exit_value",
    "funding_cost",
    "funding_source",
    "timestamp_source",
    "best_price",
    "worst_price",
    "mfe",
    "mae",
    "last_exit_scan_ts",
    "trail_trigger_r",
    "trail_distance_r",
    "stop_order_id",
    "stop_client_id",
    "stop_order_price",
    "stop_protected_qty",
    "stop_error",
)

_UNVERIFIED_STRATEGIES = {"live", "external", "", None}


def verify_fill(fill) -> bool:
    """True only for a complete trade with real provenance: positive finite qty
    and entry/exit prices, two parseable timestamps that do not go backwards,
    and a named strategy. Partial, mirrored or unparseable records must never
    reach the learner."""
    try:
        if not _finite_positive(getattr(fill, "qty", 0)):
            return False
        if not _finite_positive(getattr(fill, "entry_price", 0)):
            return False
        if not _finite_positive(getattr(fill, "exit_price", 0)):
            return False
        pnl = float(getattr(fill, "pnl", 0) or 0)
        if not math.isfinite(pnl):
            return False
        opened, closed = getattr(fill, "opened_at", None), getattr(fill, "closed_at", None)
        if not opened or not closed:
            return False
        opened_at, closed_at = _timestamp(opened), _timestamp(closed)
        if opened_at is None or closed_at is None or opened_at > closed_at:
            return False
        return getattr(fill, "strategy", None) not in _UNVERIFIED_STRATEGIES
    except (TypeError, ValueError):
        return False


def _timestamp(value) -> datetime | None:
    """Parse a stored timestamp, or None when it is not a usable date.

    Every epoch comparison goes through this, so a malformed value can only be
    excluded from learning rather than sorted ahead of it.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _finite_positive(value) -> bool:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def local_day_start(now: datetime, offset_hours: float) -> tuple[datetime, str]:
    """UTC instant of the current local midnight and the local calendar date.

    `offset_hours` is the local UTC offset (5.5 for IST). Local midnight in UTC
    is local-midnight *minus* the offset, not UTC midnight plus it.
    """
    local = now.astimezone(timezone.utc) + timedelta(hours=offset_hours)
    midnight_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight_local - timedelta(hours=offset_hours)
    return start, midnight_local.date().isoformat()


class Store:
    def __init__(self, db_path: str, execution_model: str | None = None,
                 day_offset_hours: float = 0.0, read_only: bool = False) -> None:
        self.execution_model = execution_model
        self.day_offset_hours = float(day_offset_hours or 0.0)
        self.read_only = bool(read_only)
        self._epoch: str | None = None
        self._has_candidate_model = True
        self._has_edge_model = True
        self._lock = threading.Lock()
        if self.read_only:
            # A probe must not create, migrate, backfill or compact anything.
            if Path(db_path).exists():
                self.conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                                            check_same_thread=False)
                self.conn.row_factory = sqlite3.Row
                try:
                    row = self.conn.execute(
                        "SELECT value FROM meta WHERE key='learning_epoch'").fetchone()
                    self._epoch = (row["value"] if row else None)
                except sqlite3.Error:
                    self._epoch = None
                # A read-only probe cannot migrate an old schema, so detect the
                # model columns and fall back to unfiltered reads if absent.
                try:
                    ccols = {r["name"] for r in self.conn.execute(
                        "PRAGMA table_info(candidates)").fetchall()}
                    ecols = {r["name"] for r in self.conn.execute(
                        "PRAGMA table_info(edge_states)").fetchall()}
                    self._has_candidate_model = "execution_model" in ccols
                    self._has_edge_model = "execution_model" in ecols
                except sqlite3.Error:
                    pass
                return
            # Missing file: use an in-memory schema so read-only callers still
            # get a usable (empty) store without touching disk.
            self.conn = sqlite3.connect(":memory:", check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.executescript(_SCHEMA)
            self._epoch = None
            return

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # WAL + NORMAL sync keeps the lifecycle journal consistent across an
        # application crash (only an OS/power loss can drop the last commits, and
        # the DB stays valid). FULL fsyncs every commit, which is much slower
        # under the per-pass write load.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # Bound the WAL file: without a size limit a checkpoint advances the
        # write position but never shrinks the -wal file, so it grows to the
        # high-water mark and stays there.
        self.conn.execute("PRAGMA journal_size_limit=33554432")
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
        row = self.conn.execute("SELECT value FROM meta WHERE key='learning_epoch'").fetchone()
        self._epoch = (row["value"] if row else None)
        self._fix_funding_scale()
        self._backfill_learning_eligibility()
        self._ensure_learning_model()
        self._compact_candidate_specs()

    def _compact_candidate_specs(self) -> None:
        """One-time: rewrite candidate execution specs that embedded the whole
        Settings object (~3.7 KB each, ~89 MB in a day of data) down to the six
        fields the forward scorer actually reads, plus provenance. Idempotent via
        a meta flag; VACUUMs once to reclaim the freed pages."""
        if self.read_only:
            return
        if self.get_meta("candidate_spec_compacted") == "1":
            return
        keep = ("version", "model", "timeframe")
        slim_keys = ("exit_resolution", "max_holding_hours", "funding_holding_hours",
                     "funding_interval_hours", "trail_trigger_r", "trail_distance_r")
        rows = self.conn.execute(
            "SELECT id, execution_spec FROM candidates"
            " WHERE execution_spec LIKE '%\"settings\"%'").fetchall()
        changed = 0
        for r in rows:
            try:
                spec = json.loads(r["execution_spec"])
            except (TypeError, ValueError):
                continue
            settings = spec.get("settings") if isinstance(spec, dict) else None
            if not isinstance(settings, dict):
                continue
            slim = {k: spec[k] for k in keep if k in spec}
            for k in slim_keys:
                if k in settings:
                    slim[k] = settings[k]
            self.conn.execute("UPDATE candidates SET execution_spec = ? WHERE id = ?",
                              (json.dumps(slim), r["id"]))
            changed += 1
        self.set_meta("candidate_spec_compacted", "1")
        self.conn.commit()
        if changed:
            log.warning("compacted %d legacy candidate execution specs", changed)
            try:
                self.conn.execute("VACUUM")
            except Exception as exc:  # noqa: BLE001
                log.debug("post-compaction VACUUM skipped: %s", exc)

    def _ensure_learning_model(self) -> None:
        """Pin the evidence model the current learning run accumulates under.

        Learning reads only trades tagged with `execution_model`, so changing
        FILL_MODE (taker <-> maker) silently restarts every strategy from zero
        while the old rows stay orphaned. Pinning the model lets the engine
        detect and warn on that instead of losing a run without noticing."""
        if self.read_only:
            return
        if self.get_meta("learning_model") is None:
            self.set_meta("learning_model", self.execution_model or "unknown")

    def _fix_funding_scale(self) -> None:
        """One-time correction for trades recorded before the funding unit fix.

        Paper funding was applied as if `funding_rate` were a fraction, but Delta
        quotes it as a percent, overstating every funding leg by 100x. Rewriting
        funding = funding/100 shifts pnl by +0.99*old_funding (pnl includes
        -funding), keeping fees/execution untouched. Idempotent via a meta flag.
        """
        if self.read_only:
            return
        if self.conn.execute("SELECT 1 FROM meta WHERE key='funding_scale_fixed'").fetchone():
            return
        cur = self.conn.execute(
            "UPDATE trades SET pnl = pnl + 0.99 * funding, funding = funding * 0.01"
            " WHERE funding != 0"
        )
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('funding_scale_fixed', '1')"
            " ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        self.conn.commit()
        if cur.rowcount:
            log.warning("funding unit fix applied to %d trades (100x overstatement corrected)",
                        cur.rowcount)

    def _backfill_learning_eligibility(self) -> None:
        """Keep the explicit flag consistent with the epoch: a position opened
        before the epoch is pre-epoch (audit only), one opened at/after it is
        eligible. Idempotent, so it also upgrades databases that predate the
        flag."""
        if self.read_only or not self._epoch:
            return
        with self._lock:
            # Only trades opened AND closed at/after the epoch are eligible;
            # anything older or unparseable stays audit-only (wallet still
            # counts it).
            self.conn.execute(
                "UPDATE positions SET learning_eligible ="
                " CASE WHEN julianday(opened_at) >= julianday(?) THEN 1 ELSE 0 END",
                (self._epoch,),
            )
            self.conn.execute(
                "UPDATE trades SET learning_eligible ="
                " CASE WHEN julianday(opened_at) >= julianday(?)"
                "       AND julianday(closed_at) >= julianday(?)"
                "       AND julianday(closed_at) >= julianday(opened_at) THEN 1 ELSE 0 END",
                (self._epoch, self._epoch),
            )
            self.conn.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        for name, ddl in _COST_COLUMNS.items():
            if name not in cols:
                self.conn.execute(f"ALTER TABLE trades ADD COLUMN {name} {ddl}")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_regime ON trades(regime)")
        ccols = {r["name"] for r in self.conn.execute("PRAGMA table_info(candidates)").fetchall()}
        if "execution_spec" not in ccols:
            self.conn.execute("ALTER TABLE candidates ADD COLUMN execution_spec TEXT")
        if "resolution_status" not in ccols:
            self.conn.execute("ALTER TABLE candidates ADD COLUMN resolution_status TEXT")
        if "execution_model" not in ccols:
            self.conn.execute("ALTER TABLE candidates ADD COLUMN execution_model TEXT")
        ecols = {r["name"] for r in self.conn.execute("PRAGMA table_info(edge_states)").fetchall()}
        if "execution_model" not in ecols:
            self.conn.execute("ALTER TABLE edge_states ADD COLUMN execution_model TEXT")
        pcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(positions)").fetchall()}
        for name, ddl in _POSITION_MIGRATIONS.items():
            if name not in pcols:
                self.conn.execute(f"ALTER TABLE positions ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ---- learning epoch ----
    #
    # Historical trades are kept as an audit record, but a learning epoch lets a
    # fresh forward-learning run ignore everything closed before it. Only
    # trade-derived learning/performance aggregates respect the epoch; wallet
    # balance, open positions, orders, lifecycle journal and safety state never
    # do, so operational accounting is unaffected.

    def learning_epoch(self) -> str | None:
        return self._epoch

    def _local_day_sql(self, column: str = "closed_at") -> str:
        """SQL expression for the configured local calendar date."""
        return f"date({column}, '{self.day_offset_hours:+g} hours')"

    def local_day(self, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        return local_day_start(now, self.day_offset_hours)[1]

    def learning_model(self) -> str | None:
        """The evidence model pinned for the current learning run."""
        return self.get_meta("learning_model")

    def model_drift(self) -> str | None:
        """Return the pinned model when the live evidence model differs from the
        one this learning run started on (its evidence would restart from zero),
        else None. Read-only: never mutates state, so it is safe to poll."""
        pinned = self.learning_model()
        current = self.execution_model or "unknown"
        if pinned and pinned != current:
            return pinned
        return None

    def learning_sample(self, execution_model: str | None = None) -> dict:
        """Size of the post-epoch sample every learning decision rests on, so
        the dashboard can show whether a strategy has any evidence at all."""
        where, params = self._learning_clause(execution_model=execution_model)
        try:
            with self._lock:
                row = self.conn.execute(
                    f"SELECT COUNT(*) AS trades,"
                    f" COUNT(DISTINCT {self._local_day_sql()}) AS days,"
                    f" COUNT(DISTINCT strategy) AS strategies"
                    f" FROM trades WHERE {where}", params
                ).fetchone()
            return {"trades": row["trades"] or 0, "days": row["days"] or 0,
                    "strategies": row["strategies"] or 0, "epoch": self._epoch}
        except Exception as exc:  # noqa: BLE001
            log.error("learning sample read failed: %s", exc)
            return {"trades": 0, "days": 0, "strategies": 0, "epoch": self._epoch,
                    "error": str(exc)}

    def _learning_clause(self, extra: str | None = None,
                         execution_model: str | None = None) -> tuple[str, list]:
        """WHERE fragment for learning/performance aggregates.

        `execution_model` overrides the store's own model, so the go-live gate
        can read the paper evidence that justified arming live capital even once
        the live run is accumulating rows under a different model.

        A trade counts towards the current learning run only when it is verified,
        marked learning-eligible, both timestamps parse as real dates with
        opened <= closed, and both opened *and* closed at or after the epoch.
        Pre-epoch positions are marked ineligible at reset, but the timestamp
        guard is what keeps a malformed value such as 'xyz' from sorting above
        the epoch textually and silently entering the sample.

        Epsilon exploration (random coin-flip entries attributed to the owning
        strategy) is isolated here so every epoch-summary view matches what the
        strategy/regime learners see; the RandomScout baseline stays visible.
        """
        clauses = ["verified = 1", "learning_eligible = 1",
                   "(kind != 'EXPLORATION' OR strategy = 'RandomScout')"]
        params: list = []
        model = execution_model if execution_model is not None else self.execution_model
        if model:
            clauses.append("execution_model = ?")
            params.append(model)
        if extra:
            clauses.append(extra)
        clauses.append("julianday(opened_at) IS NOT NULL")
        clauses.append("julianday(closed_at) IS NOT NULL")
        clauses.append("julianday(opened_at) <= julianday(closed_at)")
        if self._epoch:
            clauses.append("julianday(opened_at) >= julianday(?)")
            params.append(self._epoch)
            clauses.append("julianday(closed_at) >= julianday(?)")
            params.append(self._epoch)
        return " AND ".join(clauses), params

    def _realized_clause(self, execution_model: str | None = None, extra: str | None = None,
                         since_epoch: bool = False) -> tuple[str, list]:
        """WHERE fragment for actual cash PnL, as opposed to the learning sample.

        Counts complete, verified trades on one execution model including
        exploration fills and pre-epoch closes, because those are still real
        money. `since_epoch` optionally bounds it to the current learning run so
        the day-reset buckets start at the reset. This is deliberately *not*
        `_learning_clause`, which is the evidence sample (excludes exploration
        and ineligible rows) and must never be presented as PnL.
        """
        model = execution_model if execution_model is not None else self.execution_model
        clauses = ["verified = 1"]
        params: list = []
        if model:
            clauses.append("execution_model = ?")
            params.append(model)
        if extra:
            clauses.append(extra)
        clauses.append("julianday(opened_at) IS NOT NULL")
        clauses.append("julianday(closed_at) IS NOT NULL")
        clauses.append("julianday(opened_at) <= julianday(closed_at)")
        if since_epoch and self._epoch:
            clauses.append("julianday(opened_at) >= julianday(?)")
            params.append(self._epoch)
            clauses.append("julianday(closed_at) >= julianday(?)")
            params.append(self._epoch)
        return " AND ".join(clauses), params

    def reset_learning(self, epoch: str | None = None) -> dict:
        """Start a new learning epoch: drop every trade-derived learning input and
        cached learning aggregate, and mark every position already open as
        learning-ineligible (managed normally, full P&L kept, but excluded from
        the new run). Preserves trades (audit), open positions, the
        order/lifecycle journal, wallet/account state and safety state."""
        at = epoch or datetime.now(timezone.utc).isoformat()
        with self._lock:
            trades = self.conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
            positions = self.conn.execute("SELECT COUNT(*) AS n FROM positions").fetchone()["n"]
            self.conn.execute("DELETE FROM backtest")
            self.conn.execute("DELETE FROM funnel")
            self.conn.execute("DELETE FROM rejected_signals")
            self.conn.execute("DELETE FROM candidates")
            self.conn.execute("DELETE FROM edge_states")
            self.conn.execute("DELETE FROM meta WHERE key IN ('funnel_lifetime', 'walk_forward_latest')")
            # Do the flag updates atomically under the same lock as the epoch:
            # a position opened at/after the new epoch stays eligible, anything
            # already open is pre-epoch. Trades older than the epoch stay audit.
            self.conn.execute(
                "UPDATE positions SET learning_eligible ="
                " CASE WHEN julianday(opened_at) >= julianday(?) THEN 1 ELSE 0 END",
                (at,),
            )
            self.conn.execute(
                "UPDATE trades SET learning_eligible ="
                " CASE WHEN julianday(opened_at) >= julianday(?)"
                "      AND julianday(closed_at) >= julianday(?)"
                " THEN 1 ELSE 0 END",
                (at, at),
            )
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('learning_epoch', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (at,),
            )
            # A new run legitimately starts under whatever model is live now.
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('learning_model', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.execution_model or "unknown",),
            )
            self.conn.commit()
            self._epoch = at
        log.warning("learning epoch reset to %s (%d audit trades kept, %d open positions marked pre-epoch)",
                    at, trades, positions)
        return {"epoch": at, "trades_retained": trades,
                "positions_preserved": positions, "positions_marked_pre_epoch": positions}

    def record_trade(self, fill, regime: str | None = None, verified: bool = True,
                     delete_position: str | None = None, timeframe: str | None = None) -> None:
        """Archive a closed trade. `verified` is forced False unless the fill is
        complete (positive qty and entry/exit) and carries real strategy
        provenance, so learning can never be poisoned by a partial record.

        When `delete_position` (the client id) is given, the position row is
        deleted in the SAME transaction, so a crash can never leave a recorded
        close next to a still-open position (which would re-close on restart and
        double-count the trade)."""
        verified = bool(verified) and verify_fill(fill)
        with self._lock:
            client_id = getattr(fill, "client_id", None)
            if client_id and verified:
                dup = self.conn.execute(
                    "SELECT 1 FROM trades WHERE client_id = ? LIMIT 1", (client_id,)
                ).fetchone()
                if dup:
                    # Idempotent archive: a replayed confirmed close must never
                    # double-count learning/wallet totals. The original row is
                    # the authoritative record.
                    log.warning("duplicate close for client_id %s ignored", client_id)
                    if delete_position:
                        self.conn.execute("DELETE FROM positions WHERE client_id = ?", (delete_position,))
                        self.conn.commit()
                    return
            self.conn.execute(
                "INSERT INTO trades (strategy, symbol, side, qty, entry_price, exit_price, pnl, reason,"
                " opened_at, closed_at, regime, timeframe, entry_fee, exit_fee, slippage_cost, spread_cost, funding, gross_pnl,"
                " notional, initial_risk, mfe, mae, return_pct, verified, client_id, kind, execution_model, learning_eligible, funding_source, timestamp_source)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fill.strategy,
                    fill.symbol,
                    fill.side,
                    fill.qty,
                    fill.entry_price,
                    fill.exit_price,
                    fill.pnl,
                    fill.reason,
                    fill.opened_at,
                    fill.closed_at,
                    regime,
                    timeframe or getattr(fill, "timeframe", None),
                    getattr(fill, "entry_fee", 0.0),
                    getattr(fill, "exit_fee", 0.0),
                    getattr(fill, "slippage_cost", 0.0),
                    getattr(fill, "spread_cost", 0.0),
                    getattr(fill, "funding", 0.0),
                    getattr(fill, "gross_pnl", 0.0),
                    getattr(fill, "notional", 0.0),
                    getattr(fill, "initial_risk", 0.0),
                    getattr(fill, "mfe", 0.0),
                    getattr(fill, "mae", 0.0),
                    getattr(fill, "return_pct", 0.0),
                    1 if verified else 0,
                    getattr(fill, "client_id", None),
                    getattr(fill, "kind", "EDGE") or "EDGE",
                    getattr(fill, "execution_model", None),
                    1 if getattr(fill, "learning_eligible", True) else 0,
                    getattr(fill, "funding_source", "estimate"),
                    getattr(fill, "timestamp_source", "observation"),
                ),
            )
            if delete_position:
                self.conn.execute("DELETE FROM positions WHERE client_id = ?", (delete_position,))
            self.conn.commit()

    # ---- durable position / order lifecycle journal ----

    def save_position(self, pos) -> None:
        cols = _POSITION_FIELDS
        values = [getattr(pos, f, None) for f in cols]
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "client_id")
        with self._lock:
            self.conn.execute(
                f"INSERT INTO positions ({','.join(cols)}) VALUES ({placeholders})"
                f" ON CONFLICT(client_id) DO UPDATE SET {updates}",
                values,
            )
            self.conn.commit()

    def save_positions(self, positions) -> None:
        """Upsert many journal rows in one transaction (one fsync per pass)."""
        rows = [tuple(getattr(p, f, None) for f in _POSITION_FIELDS) for p in positions]
        if not rows:
            return
        cols = _POSITION_FIELDS
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "client_id")
        placeholders = ",".join("?" for _ in cols)
        with self._lock:
            self.conn.executemany(
                f"INSERT INTO positions ({','.join(cols)}) VALUES ({placeholders})"
                f" ON CONFLICT(client_id) DO UPDATE SET {updates}",
                rows,
            )
            self.conn.commit()

    def load_positions(self, states: tuple[str, ...] | None = None) -> list[dict]:
        with self._lock:
            if states:
                marks = ",".join("?" for _ in states)
                rows = self.conn.execute(
                    f"SELECT * FROM positions WHERE state IN ({marks}) ORDER BY opened_at",
                    states,
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM positions ORDER BY opened_at").fetchall()
        return [dict(r) for r in rows]

    def delete_position(self, client_id: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM positions WHERE client_id = ?", (client_id,))
            self.conn.commit()

    def position_states(self) -> dict[str, str]:
        with self._lock:
            rows = self.conn.execute("SELECT client_id, state FROM positions").fetchall()
        return {r["client_id"]: r["state"] for r in rows}

    def log_event(self, client_id: str, state: str, detail: str = "",
                  limit: int = _ORDER_EVENT_LIMIT) -> None:
        at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                "INSERT INTO order_events (client_id, at, state, detail) VALUES (?,?,?,?)",
                (client_id, at, state, detail),
            )
            if limit > 0:
                # Delete by id range using the primary-key index (O(limit)) rather
                # than a NOT IN scan of the whole table on every insert.
                row = self.conn.execute(
                    "SELECT id FROM order_events ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (limit,),
                ).fetchone()
                if row:
                    self.conn.execute("DELETE FROM order_events WHERE id <= ?", (row["id"],))
            self.conn.commit()

    def order_events(self, client_id: str | None = None, limit: int = 200) -> list[dict]:
        with self._lock:
            if client_id:
                rows = self.conn.execute(
                    "SELECT * FROM order_events WHERE client_id = ? ORDER BY id DESC LIMIT ?",
                    (client_id, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM order_events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self.conn.commit()

    def _trade_filter(self, strategy: str | None, reason: str | None, q: str | None):
        clauses: list[str] = []
        params: list = []
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        if reason:
            clauses.append("reason = ?")
            params.append(reason)
        if q:
            clauses.append("(symbol LIKE ? OR strategy LIKE ? OR reason LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def list_trades(
        self,
        limit: int = 100,
        offset: int = 0,
        strategy: str | None = None,
        reason: str | None = None,
        q: str | None = None,
    ) -> list[dict]:
        where, params = self._trade_filter(strategy, reason, q)
        with self._lock:
            rows = self.conn.execute(
                "SELECT *, (julianday(closed_at) - julianday(opened_at)) * 86400.0 AS holding_seconds,"
                " CASE WHEN initial_risk > 0 THEN pnl / initial_risk END AS r_multiple,"
                " CASE WHEN notional > 0 THEN mfe / notional * 100.0 END AS mfe_pct,"
                " CASE WHEN notional > 0 THEN mae / notional * 100.0 END AS mae_pct"
                f" FROM trades{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_trades(
        self,
        strategy: str | None = None,
        reason: str | None = None,
        q: str | None = None,
    ) -> int:
        where, params = self._trade_filter(strategy, reason, q)
        with self._lock:
            row = self.conn.execute(f"SELECT COUNT(*) AS n FROM trades{where}", params).fetchone()
        return int(row["n"]) if row else 0

    def distinct(self, column: str) -> list[str]:
        if column not in ("strategy", "reason"):
            raise ValueError(f"unsupported column: {column}")
        with self._lock:
            rows = self.conn.execute(
                f"SELECT DISTINCT {column} AS v FROM trades WHERE {column} IS NOT NULL ORDER BY v"
            ).fetchall()
        return [r["v"] for r in rows]

    def exit_summary(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT reason,
                       COUNT(*) AS trades,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(pnl) AS pnl,
                       AVG(pnl) AS avg_pnl,
                       AVG((julianday(closed_at) - julianday(opened_at)) * 86400.0) AS avg_holding_seconds,
                       COALESCE(AVG(mfe), 0.0) AS avg_mfe,
                       COALESCE(AVG(mae), 0.0) AS avg_mae,
                       COALESCE(SUM(CASE WHEN mfe > 0 THEN pnl ELSE 0 END)
                                / NULLIF(SUM(CASE WHEN mfe > 0 THEN mfe ELSE 0 END), 0), 0.0) AS avg_capture
                FROM trades GROUP BY reason ORDER BY trades DESC
                """
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            trades = r["trades"] or 0
            wins = r["wins"] or 0
            out.append({
                "reason": r["reason"] or "unknown",
                "trades": trades,
                "wins": wins,
                "win_rate": (wins / trades) if trades else 0.0,
                "pnl": r["pnl"] or 0.0,
                "avg_pnl": r["avg_pnl"] or 0.0,
                "avg_holding_seconds": r["avg_holding_seconds"] or 0.0,
                "avg_mfe": r["avg_mfe"] or 0.0,
                "avg_mae": r["avg_mae"] or 0.0,
                "avg_capture": r["avg_capture"] or 0.0,
            })
        return out

    @staticmethod
    def _consecutive_days(calendar_days):
        """Length of the current trailing streak of calendar days.

        A gap resets the streak: promotion must rest on recent consecutive
        evidence, not on the longest run that ever happened.
        """
        dates = sorted(datetime.fromisoformat(day).date() for day in (calendar_days or "").split(",") if day)
        if not dates:
            return 0
        streak = 1
        for day, previous in zip(reversed(dates[1:]), reversed(dates[:-1])):
            if (day - previous).days != 1:
                break
            streak += 1
        return streak

    def strategy_stats(self, execution_model: str | None = None) -> dict[str, dict]:
        where, params = self._learning_clause(
            "(kind != 'EXPLORATION' OR strategy = 'RandomScout')",
            execution_model=execution_model)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT strategy,
                       COUNT(*) AS trades,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losses,
                       SUM(pnl) AS gross_pnl,
                       SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) AS gross_win,
                       SUM(CASE WHEN pnl < 0 THEN pnl ELSE 0 END) AS gross_loss,
                       COUNT(DISTINCT {day}) AS active_days,
                       GROUP_CONCAT(DISTINCT {day}) AS calendar_days,
                       COALESCE((julianday(MAX(closed_at)) - julianday(MIN(closed_at))), 0.0) AS span_days,
                       MIN(closed_at) AS first_at,
                       MAX(closed_at) AS last_at,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_before_cost,
                       COALESCE(SUM(entry_fee + exit_fee), 0.0) AS fees,
                       COALESCE(SUM(slippage_cost + spread_cost), 0.0) AS execution_cost,
                       COALESCE(SUM(funding), 0.0) AS funding,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0) AS total_cost,
                       COALESCE(AVG(mfe), 0.0) AS avg_mfe,
                       COALESCE(AVG(mae), 0.0) AS avg_mae,
                       COALESCE(AVG(return_pct), 0.0) AS avg_return_pct,
                       COALESCE(AVG(notional), 0.0) AS avg_notional,
                       COALESCE(MIN(pnl), 0.0) AS worst_trade,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 AND pnl > 0
                                         THEN pnl / initial_risk ELSE 0 END), 0.0) AS r_gross_win,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 AND pnl < 0
                                         THEN pnl / initial_risk ELSE 0 END), 0.0) AS r_gross_loss,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 THEN 1 ELSE 0 END), 0) AS r_trades,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 AND pnl > 0 THEN 1 ELSE 0 END), 0) AS r_wins,
                       COALESCE(SUM(CASE WHEN return_pct > 0 THEN return_pct ELSE 0 END), 0.0) AS roi_gross_win,
                       COALESCE(SUM(CASE WHEN return_pct < 0 THEN return_pct ELSE 0 END), 0.0) AS roi_gross_loss,
                       COALESCE(SUM(CASE WHEN mfe > 0 THEN pnl ELSE 0 END)
                                / NULLIF(SUM(CASE WHEN mfe > 0 THEN mfe ELSE 0 END), 0), 0.0) AS avg_capture
                FROM trades WHERE {where}
                GROUP BY strategy
                """.replace("{day}", self._local_day_sql()).replace("{where}", where), params
            ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            trades = r["trades"]
            gross_loss = r["gross_loss"] or 0.0
            gross_win = r["gross_win"] or 0.0
            r_trades = r["r_trades"] or 0
            r_gross_win = r["r_gross_win"] or 0.0
            r_gross_loss = r["r_gross_loss"] or 0.0
            roi_gross_win = r["roi_gross_win"] or 0.0
            roi_gross_loss = r["roi_gross_loss"] or 0.0
            out[r["strategy"]] = {
                "trades": trades,
                "wins": r["wins"] or 0,
                "losses": r["losses"] or 0,
                "gross_pnl": r["gross_pnl"] or 0.0,
                "gross_win": gross_win,
                "gross_loss": gross_loss,
                "win_rate": (r["wins"] / trades) if trades else 0.0,
                "expectancy": (r["gross_pnl"] / trades) if trades else 0.0,
                # Fractional net return per trade (same units as the forward
                # candidate `expectancy`), so the evidence state machine never
                # compares dollars against a fraction.
                "return_expectancy": ((r["gross_pnl"] / trades) / r["avg_notional"]
                                      if trades and (r["avg_notional"] or 0) > 0 else 0.0),
                "profit_factor": (gross_win / abs(gross_loss)) if gross_loss < 0 else float("inf"),
                "active_days": r["active_days"] or 0,
                "consecutive_days": self._consecutive_days(r["calendar_days"]),
                "span_days": r["span_days"] or 0.0,
                "first_at": r["first_at"],
                "last_at": r["last_at"],
                "gross_before_cost": r["gross_before_cost"] or 0.0,
                "fees": r["fees"] or 0.0,
                "execution_cost": r["execution_cost"] or 0.0,
                "funding": r["funding"] or 0.0,
                "total_cost": r["total_cost"] or 0.0,
                "avg_mfe": r["avg_mfe"] or 0.0,
                "avg_mae": r["avg_mae"] or 0.0,
                "avg_return_pct": r["avg_return_pct"] or 0.0,
                "avg_notional": r["avg_notional"] or 0.0,
                "worst_trade": r["worst_trade"] or 0.0,
                "r_trades": r_trades,
                "avg_r": ((r_gross_win + r_gross_loss) / r_trades) if r_trades else None,
                "r_profit_factor": (r_gross_win / abs(r_gross_loss)) if r_gross_loss < 0
                                   else (float("inf") if r_trades else None),
                "r_win_rate": (r["r_wins"] / r_trades) if r_trades else 0.0,
                "roi_profit_factor": (roi_gross_win / abs(roi_gross_loss))
                                     if roi_gross_loss < 0 else float("inf"),
                "avg_capture": r["avg_capture"] or 0.0,
            }
        return out

    def regime_stats(self, execution_model: str | None = None) -> dict[tuple[str, str], dict]:
        """Per-(strategy, regime) aggregates for regime-strategy learning."""
        where, params = self._learning_clause(
            "regime IS NOT NULL AND (kind != 'EXPLORATION' OR strategy = 'RandomScout')",
            execution_model=execution_model)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT strategy, regime,
                       COUNT(*) AS trades,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) AS gross_win,
                       SUM(CASE WHEN pnl < 0 THEN pnl ELSE 0 END) AS gross_loss,
                       SUM(pnl) AS gross_pnl,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_before_cost,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0) AS total_cost,
                       COALESCE(AVG(notional), 0.0) AS avg_notional,
                       COUNT(DISTINCT {day}) AS active_days,
                       GROUP_CONCAT(DISTINCT {day}) AS calendar_days,
                       COALESCE((julianday(MAX(closed_at)) - julianday(MIN(closed_at))), 0.0) AS span_days,
                       MAX(closed_at) AS last_at,
                       COALESCE(AVG(mfe), 0.0) AS avg_mfe,
                       COALESCE(AVG(mae), 0.0) AS avg_mae,
                       COALESCE(AVG(return_pct), 0.0) AS avg_return_pct,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 AND pnl > 0
                                         THEN pnl / initial_risk ELSE 0 END), 0.0) AS r_gross_win,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 AND pnl < 0
                                         THEN pnl / initial_risk ELSE 0 END), 0.0) AS r_gross_loss,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 THEN 1 ELSE 0 END), 0) AS r_trades,
                       COALESCE(SUM(CASE WHEN initial_risk > 0 AND pnl > 0 THEN 1 ELSE 0 END), 0) AS r_wins,
                       COALESCE(SUM(CASE WHEN return_pct > 0 THEN return_pct ELSE 0 END), 0.0) AS roi_gross_win,
                       COALESCE(SUM(CASE WHEN return_pct < 0 THEN return_pct ELSE 0 END), 0.0) AS roi_gross_loss,
                       COALESCE(SUM(CASE WHEN mfe > 0 THEN pnl ELSE 0 END)
                                / NULLIF(SUM(CASE WHEN mfe > 0 THEN mfe ELSE 0 END), 0), 0.0) AS avg_capture
                FROM trades WHERE {where}
                GROUP BY strategy, regime
                """.replace("{day}", self._local_day_sql()).replace("{where}", where), params
            ).fetchall()
        out: dict[tuple[str, str], dict] = {}
        for r in rows:
            regime = r["regime"] or "unknown"
            trades = r["trades"] or 0
            wins = r["wins"] or 0
            gross_win = r["gross_win"] or 0.0
            gross_loss = r["gross_loss"] or 0.0
            gross_pnl = r["gross_pnl"] or 0.0
            r_trades = r["r_trades"] or 0
            r_gross_win = r["r_gross_win"] or 0.0
            r_gross_loss = r["r_gross_loss"] or 0.0
            roi_gross_win = r["roi_gross_win"] or 0.0
            roi_gross_loss = r["roi_gross_loss"] or 0.0
            out[(r["strategy"], regime)] = {
                "strategy": r["strategy"],
                "regime": regime,
                "trades": trades,
                "wins": wins,
                "win_rate": (wins / trades) if trades else 0.0,
                "gross_pnl": gross_pnl,
                "gross_before_cost": r["gross_before_cost"] or 0.0,
                "total_cost": r["total_cost"] or 0.0,
                "avg_notional": r["avg_notional"] or 0.0,
                "expectancy": (gross_pnl / trades) if trades else 0.0,
                "profit_factor": (abs(gross_win) / abs(gross_loss)) if gross_loss < 0 else float("inf"),
                "active_days": r["active_days"] or 0,
                "consecutive_days": self._consecutive_days(r["calendar_days"]),
                "span_days": r["span_days"] or 0.0,
                "last_at": r["last_at"],
                "avg_mfe": r["avg_mfe"] or 0.0,
                "avg_mae": r["avg_mae"] or 0.0,
                "avg_return_pct": r["avg_return_pct"] or 0.0,
                "r_trades": r_trades,
                "avg_r": ((r_gross_win + r_gross_loss) / r_trades) if r_trades else None,
                "r_profit_factor": (r_gross_win / abs(r_gross_loss)) if r_gross_loss < 0
                                   else (float("inf") if r_trades else None),
                "r_win_rate": (r["r_wins"] / r_trades) if r_trades else 0.0,
                "roi_profit_factor": (roi_gross_win / abs(roi_gross_loss))
                                     if roi_gross_loss < 0 else float("inf"),
                "avg_capture": r["avg_capture"] or 0.0,
            }
        return out

    def timeframe_stats(self) -> dict[tuple[str, str], dict]:
        """Per-(strategy, timeframe) aggregates so learning can tell whether a
        strategy's edge actually lives on the bar size it fired on. Only trades
        stamped with a timeframe contribute."""
        where, params = self._learning_clause(
            "timeframe IS NOT NULL AND (kind != 'EXPLORATION' OR strategy = 'RandomScout')")
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT strategy, timeframe,
                       COUNT(*) AS trades,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) AS gross_win,
                       SUM(CASE WHEN pnl < 0 THEN pnl ELSE 0 END) AS gross_loss,
                       SUM(pnl) AS gross_pnl,
                       COUNT(DISTINCT {day}) AS active_days,
                       GROUP_CONCAT(DISTINCT {day}) AS calendar_days,
                       COALESCE((julianday(MAX(closed_at)) - julianday(MIN(closed_at))), 0.0) AS span_days,
                       COALESCE(AVG(mfe), 0.0) AS avg_mfe,
                       COALESCE(AVG(mae), 0.0) AS avg_mae,
                       COALESCE(AVG(return_pct), 0.0) AS avg_return_pct,
                       COALESCE(SUM(CASE WHEN mfe > 0 THEN pnl ELSE 0 END)
                                / NULLIF(SUM(CASE WHEN mfe > 0 THEN mfe ELSE 0 END), 0), 0.0) AS avg_capture
                FROM trades WHERE {where}
                GROUP BY strategy, timeframe
                """.replace("{day}", self._local_day_sql()).replace("{where}", where), params
            ).fetchall()
        out: dict[tuple[str, str], dict] = {}
        for r in rows:
            timeframe = r["timeframe"] or "unknown"
            trades = r["trades"] or 0
            wins = r["wins"] or 0
            gross_win = r["gross_win"] or 0.0
            gross_loss = r["gross_loss"] or 0.0
            gross_pnl = r["gross_pnl"] or 0.0
            out[(r["strategy"], timeframe)] = {
                "strategy": r["strategy"],
                "timeframe": timeframe,
                "trades": trades,
                "wins": wins,
                "win_rate": (wins / trades) if trades else 0.0,
                "gross_pnl": gross_pnl,
                "expectancy": (gross_pnl / trades) if trades else 0.0,
                "profit_factor": (abs(gross_win) / abs(gross_loss)) if gross_loss < 0 else float("inf"),
                "active_days": r["active_days"] or 0,
                "consecutive_days": self._consecutive_days(r["calendar_days"]),
                "span_days": r["span_days"] or 0.0,
                "avg_mfe": r["avg_mfe"] or 0.0,
                "avg_mae": r["avg_mae"] or 0.0,
                "avg_return_pct": r["avg_return_pct"] or 0.0,
                "avg_capture": r["avg_capture"] or 0.0,
            }
        return out

    def pnl_breakdown(self, day_offset_hours: float | None = None) -> dict:
        """PnL split into 'today' vs 'old' (prior local days) with fees separated.

        'Today' is trades closed since the local-midnight boundary; 'old' is
        everything before it. Each bucket carries its aggregate PnL/fees plus the
        winning and losing trade lists. This is cash PnL: exploration and
        pre-epoch trades are included (the since-reset split is separate).
        """
        offset = self.day_offset_hours if day_offset_hours is None else day_offset_hours
        now = datetime.now(timezone.utc)
        start, local_day = local_day_start(now, offset)
        boundary = start.isoformat()

        def agg(cond: str, params: tuple) -> dict:
            r = self.conn.execute(
                f"""
                SELECT COUNT(*) AS trades,
                       COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0) AS wins,
                       COALESCE(SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END), 0) AS losses,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_pnl,
                       COALESCE(SUM(entry_fee), 0.0) AS entry_fees,
                       COALESCE(SUM(exit_fee), 0.0) AS exit_fees,
                       COALESCE(SUM(entry_fee + exit_fee), 0.0) AS fees,
                       COALESCE(SUM(slippage_cost), 0.0) AS slippage,
                       COALESCE(SUM(spread_cost), 0.0) AS spread,
                       COALESCE(SUM(slippage_cost + spread_cost), 0.0) AS execution_cost,
                       COALESCE(SUM(funding), 0.0) AS funding,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0) AS total_cost,
                       COALESCE(SUM(pnl), 0.0) AS net_pnl
                FROM trades WHERE {cond}
                """,
                params,
            ).fetchone()
            return dict(r)

        def lists(cond: str, order: str, params: tuple, limit: int = 200) -> list[dict]:
            rows = self.conn.execute(
                f"SELECT * FROM trades WHERE {cond} ORDER BY {order} LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [dict(r) for r in rows]

        def bucket(base: dict, cond: str, params: tuple) -> dict:
            base["winners"] = lists(f"{cond} AND pnl > 0", "pnl DESC", params)
            base["losers"] = lists(f"{cond} AND pnl <= 0", "pnl ASC", params)
            base["win_rate"] = (base["wins"] / base["trades"]) if base["trades"] else 0.0
            return base

        base_where, base_params = self._realized_clause()
        with self._lock:
            today_cond = f"{base_where} AND julianday(closed_at) >= julianday(?)"
            old_cond = f"{base_where} AND julianday(closed_at) < julianday(?)"
            today_params = tuple(base_params) + (boundary,)
            old_params = tuple(base_params) + (boundary,)
            today_b = bucket(agg(today_cond, today_params), today_cond, today_params)
            old_b = bucket(agg(old_cond, old_params), old_cond, old_params)

        sums = ("trades", "wins", "losses", "gross_pnl", "entry_fees", "exit_fees", "fees",
                "slippage", "spread", "execution_cost", "funding", "total_cost", "net_pnl")
        all_b = {k: today_b[k] + old_b[k] for k in sums}
        all_b["win_rate"] = (all_b["wins"] / all_b["trades"]) if all_b["trades"] else 0.0

        return {"day": local_day, "boundary": boundary,
                "today": today_b, "old": old_b, "all": all_b,
                "since_reset": self.realized_cash_summary(since_epoch=True)}

    def today_summary(self, day_offset_hours: float | None = None) -> dict:
        """Cheap aggregate for the Overview 'today' card (no trade lists)."""
        offset = self.day_offset_hours if day_offset_hours is None else day_offset_hours
        now = datetime.now(timezone.utc)
        start, local_day = local_day_start(now, offset)
        where, base_params = self._realized_clause()
        params = tuple(base_params) + (start.isoformat(),)
        with self._lock:
            r = self.conn.execute(
                f"""
                SELECT COUNT(*) AS trades,
                       COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0) AS wins,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_pnl,
                       COALESCE(SUM(pnl), 0.0) AS net_pnl,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0) AS total_cost
                FROM trades WHERE {where} AND julianday(closed_at) >= julianday(?)
                """,
                params,
            ).fetchone()
        trades = r["trades"] or 0
        wins = r["wins"] or 0
        return {
            "day": local_day,
            "trades": trades,
            "wins": wins,
            "gross_pnl": r["gross_pnl"] or 0.0,
            "net_pnl": r["net_pnl"] or 0.0,
            "total_cost": r["total_cost"] or 0.0,
            "win_rate": (wins / trades) if trades else 0.0,
        }

    def day_summary(self, day: str) -> dict:
        """Realized, learning-eligible aggregate for one UTC date (YYYY-MM-DD),
        used for the close-of-day evidence line."""
        where, base = self._learning_clause(f"{self._local_day_sql()} = ?")
        params = [day, *base]
        with self._lock:
            r = self.conn.execute(
                f"""
                SELECT COUNT(*) AS trades,
                       COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0) AS wins,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_pnl,
                       COALESCE(SUM(pnl), 0.0) AS net_pnl,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0)
                           AS total_cost
                FROM trades WHERE {where}
                """, params
            ).fetchone()
        trades = r["trades"] or 0
        wins = r["wins"] or 0
        return {"day": day, "trades": trades, "wins": wins,
                "gross_pnl": r["gross_pnl"] or 0.0, "net_pnl": r["net_pnl"] or 0.0,
                "total_cost": r["total_cost"] or 0.0,
                "win_rate": (wins / trades) if trades else 0.0}

    def excursion_summary(self) -> dict:
        """Aggregate MFE/MAE and return-on-invested-capital across closed trades."""
        where, params = self._learning_clause()
        with self._lock:
            r = self.conn.execute(
                f"""
                SELECT COUNT(*) AS trades,
                       COALESCE(AVG(mfe), 0.0) AS avg_mfe,
                       COALESCE(MAX(mfe), 0.0) AS best_mfe,
                       COALESCE(AVG(mae), 0.0) AS avg_mae,
                       COALESCE(MAX(mae), 0.0) AS worst_mae,
                       COALESCE(SUM(mfe), 0.0) AS sum_mfe,
                       COALESCE(SUM(mae), 0.0) AS sum_mae,
                       COALESCE(AVG(return_pct), 0.0) AS avg_return_pct,
                       COALESCE(MAX(return_pct), 0.0) AS best_return_pct,
                       COALESCE(MIN(return_pct), 0.0) AS worst_return_pct,
                       COALESCE(SUM(mfe), 0.0) AS total_mfe,
                       COALESCE(SUM(mae), 0.0) AS total_mae,
                       COALESCE(SUM(CASE WHEN mfe > 0 THEN pnl ELSE 0 END) / NULLIF(SUM(mfe), 0), 0.0) AS capture_ratio,
                       COALESCE(SUM(CASE WHEN mfe > 0 THEN pnl ELSE 0 END)
                                / NULLIF(SUM(CASE WHEN mfe > 0 THEN mfe ELSE 0 END), 0), 0.0) AS avg_capture
                FROM trades WHERE {where}
                """, params
            ).fetchone()
        out = {
            "trades": r["trades"] or 0,
            "avg_mfe": r["avg_mfe"] or 0.0,
            "best_mfe": r["best_mfe"] or 0.0,
            "avg_mae": r["avg_mae"] or 0.0,
            "worst_mae": r["worst_mae"] or 0.0,
            "avg_return_pct": r["avg_return_pct"] or 0.0,
            "best_return_pct": r["best_return_pct"] or 0.0,
            "worst_return_pct": r["worst_return_pct"] or 0.0,
            "capture_ratio": r["capture_ratio"] or 0.0,
            "avg_capture": r["avg_capture"] or 0.0,
        }
        out["mfe_mae_ratio"] = (out["avg_mfe"] / out["avg_mae"]) if out["avg_mae"] else 0.0
        return out

    def exit_reason_counts(self) -> dict:
        """Closed-trade count per exit reason (stop / target / trail / time)."""
        where, params = self._learning_clause()
        with self._lock:
            rows = self.conn.execute(
                f"SELECT reason, COUNT(*) AS n FROM trades WHERE {where} GROUP BY reason",
                params,
            ).fetchall()
        return {r["reason"]: r["n"] for r in rows}

    def cost_summary(self) -> dict:
        """Aggregate trading costs across closed trades in the current epoch."""
        where, params = self._learning_clause()
        with self._lock:
            r = self.conn.execute(
                f"""
                SELECT COUNT(*) AS trades,
                       COALESCE(SUM(entry_fee), 0.0) AS entry_fees,
                       COALESCE(SUM(exit_fee), 0.0) AS exit_fees,
                       COALESCE(SUM(entry_fee + exit_fee), 0.0) AS fees,
                       COALESCE(SUM(slippage_cost), 0.0) AS slippage_cost,
                       COALESCE(SUM(spread_cost), 0.0) AS spread_cost,
                       COALESCE(SUM(slippage_cost + spread_cost), 0.0) AS execution_cost,
                       COALESCE(SUM(funding), 0.0) AS funding,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0) AS total_cost,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_pnl,
                       COALESCE(SUM(pnl), 0.0) AS net_pnl
                FROM trades WHERE {where}
                """, params
            ).fetchone()
        trades = r["trades"] or 0
        out = {
            "trades": trades,
            "entry_fees": r["entry_fees"] or 0.0,
            "exit_fees": r["exit_fees"] or 0.0,
            "fees": r["fees"] or 0.0,
            "slippage_cost": r["slippage_cost"] or 0.0,
            "spread_cost": r["spread_cost"] or 0.0,
            "execution_cost": r["execution_cost"] or 0.0,
            "funding": r["funding"] or 0.0,
            "total_cost": r["total_cost"] or 0.0,
            "gross_pnl": r["gross_pnl"] or 0.0,
            "net_pnl": r["net_pnl"] or 0.0,
        }
        out["avg_cost_per_trade"] = (out["total_cost"] / trades) if trades else 0.0
        return out

    def reset(self) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM trades")
            self.conn.execute("DELETE FROM wallet")
            self.conn.execute("DELETE FROM positions")
            self.conn.execute("DELETE FROM order_events")
            self.conn.execute("DELETE FROM meta")
            self.conn.execute("DELETE FROM funnel")
            self.conn.execute("DELETE FROM rejected_signals")
            self.conn.execute("DELETE FROM candidates")
            self.conn.execute("DELETE FROM edge_states")
            self.conn.execute("DELETE FROM backtest")
            self.conn.execute("DELETE FROM hypotheses")
            self.conn.execute("DELETE FROM book_snapshots")
            self.conn.commit()
            self._epoch = None

    def wallet_deposit(self, amount: float, note: str = "") -> dict:
        at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                "INSERT INTO wallet (kind, amount, note, at) VALUES (?,?,?,?)",
                ("deposit", amount, note, at),
            )
            self.conn.commit()
        return {"kind": "deposit", "amount": amount, "note": note, "at": at}

    def wallet_withdraw(self, amount: float, note: str = "") -> dict:
        at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                "INSERT INTO wallet (kind, amount, note, at) VALUES (?,?,?,?)",
                ("withdraw", amount, note, at),
            )
            self.conn.commit()
        return {"kind": "withdraw", "amount": amount, "note": note, "at": at}

    def wallet_transactions(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM wallet ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def realized_pnl(self, execution_model: str | None = None,
                     since_epoch: bool = False) -> float:
        """Realized cash PnL for one execution model (defaults to the store's
        own model). This is the wallet truth the balance is rebuilt from, so it
        includes exploration and pre-epoch trades. `since_epoch` bounds it to the
        current learning run, matching the Day-0 card."""
        where, params = self._realized_clause(execution_model=execution_model,
                                              since_epoch=since_epoch)
        with self._lock:
            row = self.conn.execute(
                f"SELECT COALESCE(SUM(pnl), 0.0) AS v FROM trades WHERE {where}", params
            ).fetchone()
        return float(row["v"] or 0.0)

    def account_realized_pnl(self) -> float:
        """Cash PnL of the paper account across every simulation model.

        The wallet is one account: switching FILL_MODE between taker and maker
        must not change its balance. Legacy rows with NULL metadata were paper
        fills and are included; rows stamped `exchange` belong to the live venue
        and are deliberately excluded from the paper wallet.
        """
        clauses = ["verified = 1",
                   "COALESCE(execution_model, '') != 'exchange'",
                   "julianday(opened_at) IS NOT NULL",
                   "julianday(closed_at) IS NOT NULL",
                   "julianday(opened_at) <= julianday(closed_at)"]
        with self._lock:
            row = self.conn.execute(
                f"SELECT COALESCE(SUM(pnl), 0.0) AS v FROM trades WHERE {' AND '.join(clauses)}"
            ).fetchone()
        return float(row["v"] or 0.0)

    def realized_cash_summary(self, execution_model: str | None = None,
                              since_epoch: bool = False) -> dict:
        """Cash gross/cost/net over the same rows `realized_pnl` sums, so a card
        value and its breakdown always reconcile (both include exploration)."""
        where, params = self._realized_clause(execution_model=execution_model,
                                              since_epoch=since_epoch)
        with self._lock:
            r = self.conn.execute(
                f"""
                SELECT COUNT(*) AS trades,
                       COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0) AS wins,
                       COALESCE(SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END), 0) AS losses,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_pnl,
                       COALESCE(SUM(entry_fee), 0.0) AS entry_fees,
                       COALESCE(SUM(exit_fee), 0.0) AS exit_fees,
                       COALESCE(SUM(entry_fee + exit_fee), 0.0) AS fees,
                       COALESCE(SUM(slippage_cost), 0.0) AS slippage,
                       COALESCE(SUM(spread_cost), 0.0) AS spread,
                       COALESCE(SUM(slippage_cost + spread_cost), 0.0) AS execution_cost,
                       COALESCE(SUM(funding), 0.0) AS funding,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0) AS total_cost,
                       COALESCE(SUM(pnl), 0.0) AS net_pnl
                FROM trades WHERE {where}
                """, params
            ).fetchone()
        trades = r["trades"] or 0
        wins = r["wins"] or 0
        return {
            "trades": trades,
            "wins": wins,
            "losses": r["losses"] or 0,
            "win_rate": (wins / trades) if trades else 0.0,
            "gross_pnl": r["gross_pnl"] or 0.0,
            "entry_fees": r["entry_fees"] or 0.0,
            "exit_fees": r["exit_fees"] or 0.0,
            "fees": r["fees"] or 0.0,
            "slippage": r["slippage"] or 0.0,
            "spread": r["spread"] or 0.0,
            "execution_cost": r["execution_cost"] or 0.0,
            "funding": r["funding"] or 0.0,
            "total_cost": r["total_cost"] or 0.0,
            "net_pnl": r["net_pnl"] or 0.0,
        }

    def run_ledger(self, since_at: str, execution_model: str | None = None) -> dict:
        """Cash ledger for trades opened at/after `since_at`, split by strategy
        and timeframe. This is the pre-registered run's scorecard: gross, every
        cost component and net reconcile exactly, and exploration is included
        because it is still real money."""
        model = execution_model if execution_model is not None else self.execution_model
        clauses = ["verified = 1",
                   "julianday(opened_at) IS NOT NULL",
                   "julianday(closed_at) IS NOT NULL",
                   "julianday(opened_at) <= julianday(closed_at)",
                   "julianday(opened_at) >= julianday(?)"]
        params: list = [since_at]
        if model:
            clauses.append("execution_model = ?")
            params.append(model)
        where = " AND ".join(clauses)

        def _rows(group_expr: str) -> list:
            return self.conn.execute(
                f"""
                SELECT {group_expr} AS k,
                       COUNT(*) AS trades,
                       COALESCE(SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END), 0) AS wins,
                       COALESCE(SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END), 0) AS losses,
                       COALESCE(SUM(gross_pnl), 0.0) AS gross_pnl,
                       COALESCE(SUM(entry_fee), 0.0) AS entry_fees,
                       COALESCE(SUM(exit_fee), 0.0) AS exit_fees,
                       COALESCE(SUM(entry_fee + exit_fee), 0.0) AS fees,
                       COALESCE(SUM(slippage_cost), 0.0) AS slippage,
                       COALESCE(SUM(spread_cost), 0.0) AS spread,
                       COALESCE(SUM(slippage_cost + spread_cost), 0.0) AS execution_cost,
                       COALESCE(SUM(funding), 0.0) AS funding,
                       COALESCE(SUM(entry_fee + exit_fee + slippage_cost + spread_cost + funding), 0.0)
                           AS total_cost,
                       COALESCE(SUM(pnl), 0.0) AS net_pnl,
                       COALESCE(AVG(notional), 0.0) AS avg_notional
                FROM trades WHERE {where}
                GROUP BY k
                """, params).fetchall()

        def _entry(row) -> dict:
            n = row["trades"] or 0
            d = {key: (row[key] or 0.0) for key in (
                "gross_pnl", "entry_fees", "exit_fees", "fees", "slippage", "spread",
                "execution_cost", "funding", "total_cost", "net_pnl", "avg_notional")}
            d.update({
                "trades": n,
                "wins": row["wins"] or 0,
                "losses": row["losses"] or 0,
                "win_rate": (row["wins"] / n) if n else 0.0,
                "expectancy": (d["net_pnl"] / n) if n else 0.0,
                "gross_per_cost": (d["gross_pnl"] / d["total_cost"]) if d["total_cost"] else None,
            })
            return d

        with self._lock:
            overall_rows = _rows("'ALL'")
            strategy_rows = _rows("strategy")
            timeframe_rows = _rows("COALESCE(timeframe, '?')")

        overall = _entry(overall_rows[0]) if overall_rows else _entry({
            key: 0 for key in ("trades", "wins", "losses", "gross_pnl", "entry_fees",
                               "exit_fees", "fees", "slippage", "spread", "execution_cost",
                               "funding", "total_cost", "net_pnl", "avg_notional")})
        by_strategy = [{**_entry(r), "strategy": r["k"]} for r in strategy_rows]
        by_strategy.sort(key=lambda x: x["net_pnl"], reverse=True)
        by_timeframe = [{**_entry(r), "timeframe": r["k"]} for r in timeframe_rows]
        by_timeframe.sort(key=lambda x: x["net_pnl"], reverse=True)
        return {"overall": overall, "by_strategy": by_strategy, "by_timeframe": by_timeframe}

    def wallet_summary(self, starting_equity: float, execution_model: str | None = None) -> dict:
        with self._lock:
            r = self.conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN kind='deposit' THEN amount ELSE 0 END), 0.0) AS dep,"
                " COALESCE(SUM(CASE WHEN kind='withdraw' THEN amount ELSE 0 END), 0.0) AS wd"
                " FROM wallet"
            ).fetchone()
        deposits = float(r["dep"] or 0.0)
        withdrawals = float(r["wd"] or 0.0)
        net = deposits - withdrawals
        realized_account = self.account_realized_pnl()
        realized_model = (self.realized_pnl(execution_model)
                          if execution_model is not None else realized_account)
        return {
            "deposits": deposits,
            "withdrawals": withdrawals,
            "net_deposits": net,
            "realized_pnl": realized_account,
            "realized_pnl_model": realized_model,
            "balance": starting_equity + net + realized_account,
        }

    def save_backtest(self, result: dict, params: dict) -> None:

        with self._lock:
            self.conn.execute(
                "INSERT INTO backtest (at, params, result) VALUES (?,?,?)",
                (result.get("at") or datetime.now(timezone.utc).isoformat(),
                 json.dumps(params), json.dumps(result)),
            )
            self.conn.commit()

    def backtest_latest(self) -> dict | None:

        try:
            with self._lock:
                row = self.conn.execute("SELECT * FROM backtest ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        try:
            result = json.loads(row["result"])
        except (TypeError, ValueError):
            return None
        result["params"] = json.loads(row["params"])
        return result

    def record_book_snapshots(self, at: str, rows: list[dict], limit: int = 0) -> None:
        """Archive top-of-book snapshots (for future microstructure backtests).
        `limit` (>0) bounds the table by keeping the most recent rows so
        continuous local operation cannot grow the database without bound."""
        if not rows:
            return
        with self._lock:
            self.conn.executemany(
                "INSERT INTO book_snapshots (at, symbol, best_bid, best_ask, bid_size, ask_size)"
                " VALUES (?,?,?,?,?,?)",
                [(at, r["symbol"], r.get("best_bid", 0.0), r.get("best_ask", 0.0),
                  r.get("bid_size", 0.0), r.get("ask_size", 0.0)) for r in rows],
            )
            self._prune_by_id("book_snapshots", limit)
            self.conn.commit()

    def book_snapshots(self, symbol: str | None = None, limit: int = 1000) -> list[dict]:
        with self._lock:
            if symbol:
                rows = self.conn.execute(
                    "SELECT * FROM book_snapshots WHERE symbol = ? ORDER BY id DESC LIMIT ?",
                    (symbol, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM book_snapshots ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def book_spread_stats(self, max_snapshots: int = 5000) -> dict:
        """Measured quoted spread (bps) from the top-of-book archive, overall and
        per symbol. Used to check whether the configured spread/slippage the sim
        charges is optimistic versus what the market actually quoted."""
        rows = self.book_snapshots(limit=max_snapshots)
        acc: dict[str, list[float]] = {}
        for r in rows:
            bid = float(r.get("best_bid") or 0.0)
            ask = float(r.get("best_ask") or 0.0)
            if bid <= 0 or ask <= bid:
                continue
            mid = (bid + ask) / 2.0
            a = acc.setdefault(r["symbol"], [0.0, 0.0])
            a[0] += (ask - bid) / mid * 10_000.0
            a[1] += 1.0
        symbols = {s: {"snapshots": int(v[1]), "spread_bps": round(v[0] / v[1], 2)}
                   for s, v in acc.items() if v[1]}
        total_n = sum(int(v[1]) for v in acc.values())
        total_v = sum(v[0] for v in acc.values())
        return {"snapshots": total_n, "spread_bps": round(total_v / total_n, 2) if total_n else 0.0,
                "symbols": symbols}

    # ---- opportunity funnel + rejected-signal evidence ----

    def record_funnel(self, counts: dict, limit: int = 500) -> None:

        with self._lock:
            self.conn.execute(
                "INSERT INTO funnel (at, counts) VALUES (?,?)",
                (datetime.now(timezone.utc).isoformat(), json.dumps(counts)),
            )
            self._prune_by_id("funnel", limit)
            self.conn.commit()

    def funnel_history(self, limit: int = 50) -> list[dict]:

        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM funnel ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                counts = json.loads(r["counts"])
            except (TypeError, ValueError):
                counts = {}
            out.append({"at": r["at"], "counts": counts})
        return out

    def record_rejection(self, *, strategy: str, symbol: str, side: str, entry_ref: float,
                         stop_price: float, target_price: float, qty: int = 0,
                         notional: float = 0.0, reason: str, detail: str = "",
                         regime: str | None = None, limit: int = 5000) -> None:
        if reason == "no_signal":
            return  # too numerous to be useful; counted in the funnel only
        with self._lock:
            self.conn.execute(
                "INSERT INTO rejected_signals (at, strategy, symbol, side, entry_ref, stop_price,"
                " target_price, qty, notional, reason, detail, regime) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), strategy, symbol, side, entry_ref,
                 stop_price, target_price, qty, notional, reason, detail, regime),
            )
            self._prune_by_id("rejected_signals", limit)
            self.conn.commit()

    def rejections(self, limit: int = 200, reason: str | None = None) -> list[dict]:
        with self._lock:
            if reason:
                rows = self.conn.execute(
                    "SELECT * FROM rejected_signals WHERE reason = ? ORDER BY id DESC LIMIT ?",
                    (reason, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM rejected_signals ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    def rejection_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT reason, COUNT(*) AS n FROM rejected_signals GROUP BY reason ORDER BY n DESC"
            ).fetchall()
        return {r["reason"]: r["n"] for r in rows}

    # ---- contextual edge dataset + evidence state machine ----

    def record_candidates(self, rows: list[dict], limit: int = 20000) -> None:
        """Persist decision-time context for evaluated candidates (taken and
        rejected). Forward outcomes stay null until resolved."""
        if not rows:
            return
        cols = "(" + ",".join(_CANDIDATE_FIELDS) + ")"
        placeholders = ",".join("?" for _ in _CANDIDATE_FIELDS)
        int_fields = {"qty", "accepted", "families_aligned", "families_present",
                      "mr_dislocation", "cont_dislocation"}
        text_fields = {"at", "strategy", "symbol", "side", "kind"}
        # A feature that was genuinely unavailable at decision time must persist
        # as NULL, not as a synthetic 0.0 that would look like a real neutral
        # reading. Only columns declared NOT NULL may receive a default.
        nullable = {"execution_spec", "execution_model", "regime", "reject_reason", "families",
                    "funding_z", "rel_ret",
                    "rel_rank", "mkt_rel_ret", "abs_mom", "trend_sign", "btc_dir",
                    "ob_imbalance", "spread_bps", "turnover_usd", "atr_pct",
                    "vol_dir", "sweep_state"}

        def value(field: str, row: dict):
            v = row.get(field)
            if field == "accepted":
                return 1 if v else 0
            if field == "execution_model":
                # Always stamp provenance. Store-level callers/tests that do not
                # pass a model belong to this store's own model.
                return v or self.execution_model
            if v is None:
                if field in nullable:
                    return None
                return "" if field in text_fields else (0 if field in int_fields else 0.0)
            return v

        values = [tuple(value(f, r) for f in _CANDIDATE_FIELDS) for r in rows]
        with self._lock:
            self.conn.executemany(f"INSERT INTO candidates {cols} VALUES ({placeholders})", values)
            self._prune_by_id("candidates", limit)
            self.conn.commit()

    def pending_candidates(self, horizon_seconds: float, lookup_seconds: float,
                           limit: int = 200, execution_model: str | None = None) -> list[dict]:
        clauses = ["resolved = 0",
                   "julianday(at) IS NOT NULL",
                   "julianday(at) <= julianday(?)",
                   "julianday(at) >= julianday(?)"]
        params: list = [self._iso(-horizon_seconds), self._iso(-lookup_seconds)]
        if execution_model is not None and self._has_candidate_model:
            clauses.append("execution_model = ?")
            params.append(execution_model)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM candidates WHERE {' AND '.join(clauses)}"
                f" ORDER BY at LIMIT ?", (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def expire_candidates(self, cutoff_iso: str) -> int:
        """Retire pending candidates older than the resolver's lookback.

        Once a candidate falls outside `pending_candidates`' window it can never
        be scored again, but it stays in the oldest-first queue forever: it
        inflates `pending`, blocks new evidence from reaching the resolver, and
        leaves the dashboard claiming the backlog is resolution-lag rather than
        dead rows. Legacy rows with no execution model are marked `legacy`;
        everything else is marked `expired`. Neither carries a forward outcome.
        """
        if self.read_only:
            return 0
        with self._lock:
            cur = self.conn.execute(
                "UPDATE candidates SET resolved = 1,"
                " resolution_status = CASE WHEN execution_model IS NULL"
                "   THEN 'legacy' ELSE 'expired' END,"
                " resolved_at = ?"
                " WHERE resolved = 0 AND julianday(at) < julianday(?)",
                (self._iso(0), cutoff_iso),
            )
            self.conn.commit()
            return cur.rowcount

    def resolve_candidates(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        with self._lock:
            self.conn.executemany(
                "UPDATE candidates SET resolved = 1, resolution_status = 'resolved',"
                " fwd_15m = ?, fwd_30m = ?, fwd_1h = ?,"
                " fwd_4h = ?, mfe_pct = ?, mae_pct = ?, hyp_net = ?, resolved_at = ?"
                " WHERE id = ?",
                [(r.get("fwd_15m"), r.get("fwd_30m"), r.get("fwd_1h"), r.get("fwd_4h"),
                  r.get("mfe_pct"), r.get("mae_pct"), r.get("hyp_net"),
                  self._iso(0), r["id"]) for r in rows],
            )
            self.conn.commit()
        return len(rows)

    def retire_candidates(self, ids: list[int], status: str) -> int:
        """Close out candidates that can never be scored under the current model
        (e.g. legacy rows with no execution spec), so they do not sit pending
        forever. They carry no forward outcome and are excluded from statistics."""
        if not ids:
            return 0
        with self._lock:
            self.conn.executemany(
                "UPDATE candidates SET resolved = 1, resolution_status = ?, resolved_at = ?"
                " WHERE id = ?",
                [(status, self._iso(0), cid) for cid in ids],
            )
            self.conn.commit()
        return len(ids)

    def candidate_rows(self, resolved: bool = True, strategy: str | None = None,
                       limit: int = 5000, exclude_exploration: bool = False,
                       execution_model: str | None = None) -> list[dict]:
        clauses = ["resolved = 1"] if resolved else ["resolved = 0"]
        params: list = []
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        if execution_model is not None and self._has_candidate_model:
            clauses.append("execution_model = ?")
            params.append(execution_model)
        if exclude_exploration:
            # Epsilon exploration is random coin-flip entries attributed to the
            # owning strategy; it must not enter the strategy's edge evidence,
            # exactly as it is isolated from `strategy_stats`/`regime_stats`.
            clauses.append("(kind != 'EXPLORATION' OR strategy = 'RandomScout')")
        where = " WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM candidates{where} ORDER BY id DESC LIMIT ?", (*params, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def candidate_summary(self, execution_model: str | None = None) -> dict:
        use_model = execution_model is not None and self._has_candidate_model
        where = "" if not use_model else " WHERE execution_model = ?"
        model_clause = "" if not use_model else " AND execution_model = ?"
        params: tuple = () if not use_model else (execution_model,)
        with self._lock:
            total = self.conn.execute(
                f"SELECT COUNT(*) AS n FROM candidates{where}", params).fetchone()["n"]
            resolved = self.conn.execute(
                f"SELECT COUNT(*) AS n FROM candidates WHERE resolved = 1{model_clause}",
                params).fetchone()["n"]
            scored = self.conn.execute(
                "SELECT COUNT(*) AS n FROM candidates"
                f" WHERE resolved = 1 AND resolution_status = 'resolved'{model_clause}",
                params).fetchone()["n"]
            expired = self.conn.execute(
                "SELECT COUNT(*) AS n FROM candidates"
                f" WHERE resolved = 1 AND resolution_status = 'expired'{model_clause}",
                params).fetchone()["n"]
            accepted = self.conn.execute(
                f"SELECT COUNT(*) AS n FROM candidates WHERE accepted = 1{model_clause}",
                params).fetchone()["n"]
            oldest = self.conn.execute(
                f"SELECT MIN(at) AS v FROM candidates WHERE resolved = 0{model_clause}",
                params).fetchone()["v"]
            newest = self.conn.execute(
                "SELECT MAX(at) AS v FROM candidates"
                f" WHERE resolved = 1 AND resolution_status = 'resolved'{model_clause}",
                params).fetchone()["v"]
            legacy = self.conn.execute(
                "SELECT COUNT(*) AS n FROM candidates WHERE execution_model IS NULL"
            ).fetchone()["n"] if self._has_candidate_model else 0
        return {"candidates": total, "resolved": resolved, "scored": scored,
                "expired": expired, "accepted": accepted,
                "pending": total - resolved, "oldest_pending_at": oldest,
                "newest_resolved_at": newest, "legacy": legacy}

    def save_edge_state(self, strategy: str, result: dict, multiplier: float,
                        execution_model: str | None = None,
                        limit: int = _EDGE_STATE_HISTORY_LIMIT) -> None:
        if self.read_only:
            return
        model = execution_model if execution_model is not None else self.execution_model
        with self._lock:
            params: tuple[str, ...]
            if model is None:
                where, params = "execution_model IS NULL", (strategy,)
            else:
                where, params = "execution_model = ?", (strategy, model)
            row = self.conn.execute(
                f"SELECT state FROM edge_states WHERE strategy = ? AND {where}"
                " ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()
            prior = row["state"] if row else None
            self.conn.execute(
                "INSERT INTO edge_states (at, execution_model, strategy, state, prior_state,"
                " multiplier, samples, active_days, expectancy, profit_factor, drawdown,"
                " oos_expectancy, reason, evidence)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self._iso(0), model, strategy, result.get("state"), prior, multiplier,
                 int(result.get("samples") or 0), int(result.get("active_days") or 0),
                 float(result.get("expectancy") or 0.0), result.get("profit_factor"),
                 float(result.get("max_drawdown") or 0.0), float(result.get("oos_expectancy") or 0.0),
                 result.get("reason"), json.dumps(result)),
            )
            if limit > 0:
                self.conn.execute(
                    "DELETE FROM edge_states WHERE strategy = ? AND id NOT IN"
                    " (SELECT id FROM edge_states WHERE strategy = ? ORDER BY id DESC LIMIT ?)",
                    (strategy, strategy, limit),
                )
            self.conn.commit()

    def edge_states(self, execution_model: str | None = None) -> dict[str, dict]:
        if execution_model is None or not self._has_edge_model:
            clause = "1=1"
            params: tuple = ()
        else:
            clause = "execution_model = ?"
            params = (execution_model, execution_model)
        try:
            with self._lock:
                rows = self.conn.execute(
                    f"SELECT * FROM edge_states WHERE {clause} AND id IN"
                    f" (SELECT MAX(id) FROM edge_states WHERE {clause} GROUP BY strategy)",
                    params,
                ).fetchall()
        except sqlite3.Error:
            return {}
        out: dict[str, dict] = {}
        for r in rows:
            try:
                evidence = json.loads(r["evidence"]) if r["evidence"] else {}
            except (TypeError, ValueError):
                evidence = {}
            evidence.update({
                "state": r["state"], "prior_state": r["prior_state"],
                "multiplier": r["multiplier"], "at": r["at"], "reason": r["reason"],
            })
            out[r["strategy"]] = evidence
        return out

    def edge_state_history(self, strategy: str | None = None, limit: int = 200,
                           execution_model: str | None = None) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        if execution_model is not None and self._has_edge_model:
            clauses.append("execution_model = ?")
            params.append(execution_model)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM edge_states{where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def register_hypothesis(self, name: str, statement: str, prediction: str = "",
                            test: str = "") -> dict:
        """Pre-register a research claim. Idempotent and non-destructive: an
        existing registration is never overwritten, so a hypothesis cannot be
        quietly reworded after its result is seen (the point of registering)."""
        if self.read_only:
            return {"name": name, "statement": statement, "prediction": prediction,
                    "test": test, "status": "registered", "registered_at": None,
                    "resolved_at": None, "verdict": None, "detail": None}
        with self._lock:
            row = self.conn.execute("SELECT * FROM hypotheses WHERE name = ?", (name,)).fetchone()
            if row is not None:
                return dict(row)
            self.conn.execute(
                "INSERT INTO hypotheses (name, statement, prediction, test, status, registered_at)"
                " VALUES (?,?,?,?, 'registered', ?)",
                (name, statement, prediction, test, datetime.now(timezone.utc).isoformat()),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM hypotheses WHERE name = ?", (name,)).fetchone()
        return dict(row)

    def record_hypothesis(self, name: str, status: str, verdict: str = "",
                          detail: str = "") -> dict | None:
        if self.read_only:
            return None
        with self._lock:
            self.conn.execute(
                "UPDATE hypotheses SET status = ?, verdict = ?, detail = ?, resolved_at = ?"
                " WHERE name = ?",
                (status, verdict, detail, datetime.now(timezone.utc).isoformat(), name),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM hypotheses WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def hypotheses(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM hypotheses ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def hypothesis(self, name: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM hypotheses WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def _iso(self, offset_seconds: float) -> str:
        return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()

    def _prune_by_id(self, table: str, limit: int, extra_where: str = "",
                     extra_params: tuple = ()) -> None:
        """Bound a table by id using the primary-key index.

        `DELETE ... NOT IN (SELECT ... LIMIT n)` scans the whole table on every
        write; selecting one cursor id and deleting below it is O(limit).
        """
        if limit <= 0:
            return
        row = self.conn.execute(
            f"SELECT id FROM {table}{extra_where} ORDER BY id DESC LIMIT 1 OFFSET ?",
            (*extra_params, limit),
        ).fetchone()
        if row:
            self.conn.execute(
                f"DELETE FROM {table} WHERE id <= ?"
                + (f" AND {extra_where.lstrip(' WHERE')}" if extra_where else ""),
                (row["id"], *extra_params),
            )

    def db_health(self) -> dict:
        """Cheap SQLite health probe for the dashboard/health endpoint."""
        try:
            with self._lock:
                self.conn.execute("SELECT 1").fetchone()
                trades = self.conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
                positions = self.conn.execute("SELECT COUNT(*) AS n FROM positions").fetchone()["n"]
            return {"ok": True, "trades": trades, "open_positions": positions, "error": None}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "trades": 0, "open_positions": 0, "error": str(exc)}
