from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path

log = logging.getLogger(__name__)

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
    closed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades(strategy);
"""


class Store:
    def __init__(self, db_path: str) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def record_trade(self, fill) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO trades (strategy, symbol, side, qty, entry_price, exit_price, pnl, reason, opened_at, closed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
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
                ),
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
                "SELECT *, (julianday(closed_at) - julianday(opened_at)) * 86400.0 AS holding_seconds"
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
                       AVG((julianday(closed_at) - julianday(opened_at)) * 86400.0) AS avg_holding_seconds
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
            })
        return out

    def strategy_stats(self) -> dict[str, dict]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT strategy,
                       COUNT(*) AS trades,
                       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) AS losses,
                       SUM(pnl) AS gross_pnl,
                       SUM(CASE WHEN pnl > 0 THEN pnl ELSE 0 END) AS gross_win,
                       SUM(CASE WHEN pnl < 0 THEN pnl ELSE 0 END) AS gross_loss
                FROM trades GROUP BY strategy
                """
            ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            trades = r["trades"]
            gross_loss = r["gross_loss"] or 0.0
            gross_win = r["gross_win"] or 0.0
            out[r["strategy"]] = {
                "trades": trades,
                "wins": r["wins"] or 0,
                "losses": r["losses"] or 0,
                "gross_pnl": r["gross_pnl"] or 0.0,
                "gross_win": gross_win,
                "gross_loss": gross_loss,
                "win_rate": (r["wins"] / trades) if trades else 0.0,
                "expectancy": (r["gross_pnl"] / trades) if trades else 0.0,
                "profit_factor": (gross_win / abs(gross_loss)) if gross_loss < 0 else float("inf"),
            }
        return out

    def reset(self) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM trades")
            self.conn.commit()
