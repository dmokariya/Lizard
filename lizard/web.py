from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from .delta_client import ENDPOINTS
from .engine import Engine
from .strategies import STRATEGIES

_LOG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+(\w+)\s+(\S+)\s+(.*)$")
_LEVEL_FILTERS = {
    "error": {"ERROR", "CRITICAL"},
    "warning": {"WARNING", "ERROR", "CRITICAL"},
    "info": {"INFO", "WARNING", "ERROR", "CRITICAL"},
}


def _json_safe(obj):
    """Replace non-finite floats with null so json.dumps emits valid JSON.

    Python's json module serialises inf/nan as bare `Infinity`/`NaN`, which
    browsers reject; a single infinity in the snapshot silently killed every
    poll because fetch().json() threw before renderOverview ran.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def origin_allowed(headers, fallback_host: str = "") -> bool:
    """True when a POST is same-origin (or non-browser).

    The dashboard mutates trading state and has no auth; a browser on any site
    can otherwise POST to 127.0.0.1:4002. Requests without Origin/Referer
    (curl, scripts) are still allowed.
    """
    host = (headers.get("Host") or fallback_host or "").strip()
    for header in ("Origin", "Referer"):
        value = (headers.get(header) or "").strip()
        if not value:
            continue
        try:
            netloc = urlparse(value).netloc
        except ValueError:
            return False
        if netloc and netloc != host:
            return False
    content_type = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if content_type and content_type != "application/json":
        return False
    return True


def _tail_lines(path: str, max_bytes: int = 262144) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return data.splitlines()


def _read_logs(path: str, level: str = "all", limit: int = 500) -> list[dict]:
    entries: list[dict] = []
    for line in _tail_lines(path):
        m = _LOG_RE.match(line)
        if m:
            entries.append({
                "time": m.group(1),
                "level": m.group(2),
                "logger": m.group(3),
                "message": m.group(4),
            })
        elif entries:
            entries[-1]["message"] += "\n" + line
        else:
            entries.append({"time": "", "level": "", "logger": "", "message": line})
    want = _LEVEL_FILTERS.get((level or "all").lower())
    if want:
        entries = [e for e in entries if e["level"].upper() in want]
    return entries[-limit:]


class Dashboard:
    def __init__(self, port: int, engine: Engine) -> None:
        self.port = port
        self.engine = engine
        self._snapshot: dict = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def update(self, snapshot: dict) -> None:
        with self._lock:
            self._snapshot = snapshot

    def _get(self) -> dict:
        with self._lock:
            return self._snapshot

    @property
    def log_path(self) -> str:
        return getattr(self.engine.s, "log_path", "")

    def _trades_payload(self, qs: dict) -> dict:
        def _int(name: str, default: int) -> int:
            try:
                return max(0, int(qs.get(name, [default])[0]))
            except (TypeError, ValueError):
                return default

        limit = min(_int("limit", 100), 1000) or 100
        offset = _int("offset", 0)
        strategy = (qs.get("strategy", [""])[0] or "").strip() or None
        reason = (qs.get("reason", [""])[0] or "").strip() or None
        query = (qs.get("q", [""])[0] or "").strip() or None
        store = self.engine.store
        return {
            "total": store.count_trades(strategy, reason, query),
            "limit": limit,
            "offset": offset,
            "strategies": store.distinct("strategy"),
            "reasons": store.distinct("reason"),
            "trades": store.list_trades(limit, offset, strategy, reason, query),
        }

    def _exits_payload(self) -> dict:
        return {
            "summary": self.engine.store.exit_summary(),
            "costs": self.engine.store.cost_summary(),
            "trades": self.engine.store.list_trades(limit=500),
        }

    def _pnl_payload(self) -> dict:
        out = self.engine.store.pnl_breakdown(self.engine.s.pnl_day_offset_hours)
        # Lifetime truth is the whole paper account, not one execution model.
        out["lifetime"] = {"net_pnl": round(self.engine.store.account_realized_pnl(), 2)}
        out["learning_epoch"] = self.engine.store.learning_epoch()
        out["execution_model"] = self.engine.execution_model
        return out

    def _learning_payload(self) -> dict:
        strategies = [s for s in self.engine.strategy_view() if s["state"] in ("learning", "probation")]
        return {
            "min_sample_size": self.engine.s.min_sample_size,
            "promotion_days": self.engine.s.promotion_days,
            "promotion_basis": self.engine.s.promotion_basis,
            "regime": self.engine._regime,
            "timeframes": list(self.engine.s.timeframes),
            "bench_strategies": list(self.engine.s.bench_strategies),
            "regime_stats": {f"{k[0]}||{k[1]}": v for k, v in self.engine._regime_stats.items()},
            "timeframe_stats": {f"{k[0]}||{k[1]}": v for k, v in self.engine._timeframe_stats.items()},
            "timeframe_weights": {f"{k[0]}||{k[1]}": v for k, v in self.engine._tf_weights.items()},
            "strategies": strategies,
        }

    def _decisions_payload(self) -> dict:
        return {"regime": self.engine._regime,
                "learning_epoch": self.engine.store.learning_epoch(),
                "strategies": self.engine.strategy_view()}

    def _delta_payload(self, qs: dict | None = None) -> dict:
        force = bool((qs or {}).get("refresh", ["0"])[0] not in ("0", "", "false"))
        self.engine.desk.refresh(force=force)
        return self.engine.desk.snapshot()

    def _feed_payload(self) -> dict:
        return self.engine.feed.snapshot()

    def _backtest_payload(self) -> dict:
        return {"running": self.engine._backtest_running,
                "error": self.engine._backtest_error,
                "backtest": self.engine.backtest_latest()}

    def _hypotheses_payload(self) -> dict:
        return {"hypotheses": self.engine.hypotheses_view()}

    def _lab_payload(self) -> dict:
        return {"running": self.engine._lab_running, "error": self.engine._lab_error,
                "lab": self.engine.lab_latest(), "hypotheses": self.engine.hypotheses_view()}

    def _sweep_payload(self) -> dict:
        path = Path(self.engine.s.db_path).resolve().parent / ".sweep_cache" / "sweep_results.json"
        try:
            entries = json.loads(path.read_text())
        except (OSError, ValueError):
            return {"ok": False, "entries": []}
        return {"ok": True, "entries": entries}

    def _health_payload(self) -> dict:
        return self.engine.health()

    def _funnel_payload(self) -> dict:
        return {
            "current": dict(self.engine._funnel),
            "lifetime": dict(self.engine._funnel_lifetime),
            "recent": self.engine.store.funnel_history(50),
            "rejections": self.engine.store.rejection_counts(),
        }

    def _rejections_payload(self, qs: dict) -> dict:
        try:
            limit = max(1, min(int(qs.get("limit", [200])[0]), 1000))
        except (TypeError, ValueError):
            limit = 200
        reason = (qs.get("reason", [""])[0] or "").strip() or None
        return {
            "reasons": self.engine.store.rejection_counts(),
            "rows": self.engine.store.rejections(limit=limit, reason=reason),
        }

    def _maker_payload(self) -> dict:
        # Non-blocking: the heavy book/candle measurement runs on a background
        # thread and this returns the cached value (or a warming marker).
        return self.engine.maker_view_cached()

    def _edges_payload(self) -> dict:
        view = self.engine.edge_view()
        return {**view,
                "history": self.engine.store.edge_state_history(
                    limit=100, execution_model=self.engine.execution_model),
                "execution_model": self.engine.execution_model}

    def _candidates_payload(self, qs: dict) -> dict:
        store = self.engine.store
        try:
            limit = max(1, min(int(qs.get("limit", [100])[0]), 500))
        except (TypeError, ValueError):
            limit = 100
        strategy = (qs.get("strategy", [""])[0] or "").strip() or None
        resolved = (qs.get("resolved", ["1"])[0] or "1").lower() not in ("0", "false", "no")
        rows = store.candidate_rows(resolved=resolved, strategy=strategy, limit=limit,
                                    exclude_exploration=True,
                                    execution_model=store.execution_model)
        keys = ("at", "strategy", "symbol", "side", "regime", "kind", "accepted",
                "reject_reason", "entry_ref", "stop_price", "target_price", "hyp_net",
                "fwd_15m", "fwd_30m", "fwd_1h", "fwd_4h", "mfe_pct", "mae_pct", "rel_rank",
                "trend_sign", "funding_z", "ob_imbalance", "spread_bps", "atr_pct", "vol_dir",
                "sweep_state", "families_aligned", "families_present", "resolved",
                "resolution_status")
        return {"summary": store.candidate_summary(store.execution_model),
                "resolved": resolved, "limit": limit,
                "strategies": list(STRATEGIES.keys()),
                "rows": [{k: r.get(k) for k in keys} for r in rows]}

    def _lifecycle_payload(self, qs: dict) -> dict:
        client_id = (qs.get("client_id", [""])[0] or "").strip()
        if not client_id:
            return {"events": []}
        return {"client_id": client_id,
                "events": self.engine.store.order_events(client_id, limit=50)}

    def _walk_forward_payload(self) -> dict:
        return {"running": self.engine._wfo_running,
                "error": self.engine._wfo_error,
                "walk_forward": self.engine.walk_forward_latest()}

    def _delta_call(self, payload: dict) -> dict:
        key = str(payload.get("key") or "").strip()
        if not key:
            return {"ok": False, "error": "missing key"}
        ep = ENDPOINTS.get(key)
        if ep is None:
            return {"ok": False, "error": f"unknown endpoint: {key}"}
        path_params = payload.get("path_params") or None
        query = payload.get("query") or None
        body = payload.get("body") or None
        try:
            if ep.write:
                data = self.engine.delta_write(key, path_params=path_params, query=query, body=body)
            else:
                data = self.engine.delta_read(key, path_params=path_params, query=query)
            return {"ok": True, "write": ep.write, "data": data}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def _logs_payload(self, qs: dict) -> dict:
        level = (qs.get("level", ["all"])[0] or "all").lower()
        try:
            limit = max(1, min(int(qs.get("limit", [500])[0]), 5000))
        except (TypeError, ValueError):
            limit = 500
        return {
            "level": level,
            "path": self.log_path,
            "entries": _read_logs(self.log_path, level, limit),
        }

    def start(self) -> None:
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            def _json(self, obj, status: int = 200) -> None:
                body = json.dumps(_json_safe(obj)).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/healthz":
                    # Lock-free liveness probe: heavy background research (lab /
                    # walk-forward) can stall /api/health, which made the health
                    # watchdog restart the whole engine mid-run. This touches no
                    # engine state so it answers whenever the process is alive.
                    # `build` lets a stale open tab self-reload after a deploy.
                    self._json({"ok": True, "build": _BUILD})
                elif parsed.path == "/api/snapshot":
                    self._json(dashboard._get())
                elif parsed.path == "/api/trades":
                    self._json(dashboard._trades_payload(qs))
                elif parsed.path == "/api/exits":
                    self._json(dashboard._exits_payload())
                elif parsed.path == "/api/pnl":
                    self._json(dashboard._pnl_payload())
                elif parsed.path == "/api/wallet":
                    self._json(dashboard.engine.wallet_view())
                elif parsed.path == "/api/learning":
                    self._json(dashboard._learning_payload())
                elif parsed.path == "/api/decisions":
                    self._json(dashboard._decisions_payload())
                elif parsed.path == "/api/delta":
                    self._json(dashboard._delta_payload(qs))
                elif parsed.path == "/api/feed":
                    self._json(dashboard._feed_payload())
                elif parsed.path == "/api/backtest":
                    self._json(dashboard._backtest_payload())
                elif parsed.path == "/api/hypotheses":
                    self._json(dashboard._hypotheses_payload())
                elif parsed.path == "/api/lab":
                    self._json(dashboard._lab_payload())
                elif parsed.path == "/api/sweep":
                    self._json(dashboard._sweep_payload())
                elif parsed.path == "/api/health":
                    self._json(dashboard._health_payload())
                elif parsed.path == "/api/funnel":
                    self._json(dashboard._funnel_payload())
                elif parsed.path == "/api/rejections":
                    self._json(dashboard._rejections_payload(qs))
                elif parsed.path == "/api/maker":
                    self._json(dashboard._maker_payload())
                elif parsed.path == "/api/edges":
                    self._json(dashboard._edges_payload())
                elif parsed.path == "/api/walk_forward":
                    self._json(dashboard._walk_forward_payload())
                elif parsed.path == "/api/actions":
                    self._json({"actions": dashboard.engine.actions_view()})
                elif parsed.path == "/api/candidates":
                    self._json(dashboard._candidates_payload(qs))
                elif parsed.path == "/api/lifecycle":
                    self._json(dashboard._lifecycle_payload(qs))
                elif parsed.path == "/api/logs":
                    self._json(dashboard._logs_payload(qs))
                else:
                    trading = "true" if dashboard._get().get("trading", True) else "false"
                    body = (_PAGE.replace("__FAVICON__", _FAVICON_URI)
                            .replace("__LOGOMARK__", _LOGO_SVG)
                            .replace("__TRADING__", trading)
                            .replace("__BUILD__", _BUILD).encode())
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def _body(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    return {}
                if length <= 0:
                    return {}
                try:
                    obj = json.loads(self.rfile.read(length).decode("utf-8"))
                    return obj if isinstance(obj, dict) else {}
                except Exception:  # noqa: BLE001
                    return {}

            def do_POST(self) -> None:  # noqa: N802
                port = getattr(self.server, "server_port", dashboard.port)
                if not origin_allowed(self.headers, f"127.0.0.1:{port}"):
                    self._json({"ok": False, "error": "cross-origin request refused"}, 403)
                    return
                if self.path == "/api/delta/call":
                    self._json(dashboard._delta_call(self._body()))
                elif self.path == "/api/start":
                    self._json({"ok": True, **dashboard.engine.queue_action("start")})
                elif self.path == "/api/stop":
                    self._json({"ok": True, **dashboard.engine.queue_action("stop")})
                elif self.path == "/api/flatten":
                    self._json({"ok": True, **dashboard.engine.queue_action("flatten")})
                elif self.path == "/api/reset":
                    self._json({"ok": True, **dashboard.engine.queue_action("reset")})
                elif self.path == "/api/reset_learning":
                    self._json({"ok": True, **dashboard.engine.queue_action("reset_learning")})
                elif self.path == "/api/run/start":
                    body = self._body()
                    try:
                        days = int(body.get("days") or 10)
                    except (TypeError, ValueError):
                        days = 10
                    self._json({"ok": True, **dashboard.engine.queue_action(
                        "start_run", days=days)})
                elif self.path == "/api/rebase_baseline":
                    self._json({"ok": True, **dashboard.engine.queue_action("rebase_baseline")})
                elif self.path == "/api/backtest":
                    if dashboard.engine._backtest_running:
                        self._json({"ok": False, "error": "backtest already running"})
                    else:
                        threading.Thread(target=dashboard.engine.run_backtest, daemon=True).start()
                        self._json({"ok": True, "started": True})
                elif self.path == "/api/walk_forward":
                    if dashboard.engine._wfo_running:
                        self._json({"ok": False, "error": "walk-forward already running"})
                    else:
                        threading.Thread(target=dashboard.engine.run_walk_forward, daemon=True).start()
                        self._json({"ok": True, "started": True})
                elif self.path == "/api/lab":
                    if dashboard.engine._lab_running:
                        self._json({"ok": False, "error": "lab already running"})
                    else:
                        threading.Thread(target=dashboard.engine.run_lab, daemon=True).start()
                        self._json({"ok": True, "started": True})
                elif self.path in ("/api/wallet/deposit", "/api/wallet/withdraw"):
                    body = self._body()
                    try:
                        amount = float(body.get("amount") or 0)
                    except (TypeError, ValueError):
                        amount = 0.0
                    note = str(body.get("note") or "")
                    kind = "deposit" if self.path.endswith("/deposit") else "withdraw"
                    self._json({"ok": True, **dashboard.engine.queue_action(
                        kind, amount=amount, note=note)})
                else:
                    self._json({"ok": False, "error": "not found"}, 404)

            def log_message(self, *args) -> None:  # noqa: A003
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server = None


_LOGO_SVG = (
    '<svg viewBox="0 0 48 48" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<g fill="#34d399">'
    '<path d="M24 38c.6 2.4-.4 4.6-2.7 5.6-2 .9-4.3-.3-4.7-2.3-.4-1.9.9-3.5 2.8-3.6 1.6-.1 2.6 1 2.2 2.4z"/>'
    '<ellipse cx="24" cy="25.5" rx="9" ry="12"/>'
    '<ellipse cx="24" cy="12.5" rx="8" ry="7"/>'
    '</g>'
    '<g fill="none" stroke="#34d399" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M17 22l-8 2.5-1.6 3.6"/>'
    '<path d="M31 22l8 2.5 1.6 3.6"/>'
    '<path d="M17.5 29.5l-6.5 6-1 3.6"/>'
    '<path d="M30.5 29.5l6.5 6 1 3.6"/>'
    '</g>'
    '<g fill="#0a0e14">'
    '<circle cx="20.3" cy="10.8" r="1.8"/>'
    '<circle cx="27.7" cy="10.8" r="1.8"/>'
    '</g>'
    '</svg>'
)
_FAVICON_URI = "data:image/svg+xml," + quote(_LOGO_SVG)

_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lizard — Crypto Trading Terminal</title>
<link rel="icon" type="image/svg+xml" href="__FAVICON__">
<style>
:root{
  --bg:#0a0e14; --panel:#11161f; --panel2:#0d121b; --border:#1f2937; --border2:#2a3542;
  --text:#e6edf3; --muted:#8b98a9; --accent:#3b82f6; --green:#34d399; --red:#f87171;
  --amber:#fbbf24; --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--mono);font-size:14px}
a{color:var(--accent)}
.topbar{display:flex;align-items:center;gap:16px;padding:14px 22px;border-bottom:1px solid var(--border);background:linear-gradient(180deg,#0d121b,#0a0e14);position:sticky;top:0;z-index:10}
.logo{display:flex;align-items:center;gap:9px;font-size:17px;font-weight:700;letter-spacing:.3px}
.logomark{display:flex;width:24px;height:24px}
.logomark svg{width:100%;height:100%}
.status{margin-left:auto;display:flex;align-items:center;gap:12px}
.pill{display:inline-flex;align-items:center;gap:7px;padding:5px 12px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--border2)}
.pill .led{width:8px;height:8px;border-radius:50%}
.pill.running{color:var(--green);border-color:#123b2b}.pill.running .led{background:var(--green);box-shadow:0 0 8px var(--green)}
.pill.stopped{color:var(--red);border-color:#3b1212}.pill.stopped .led{background:var(--red);box-shadow:0 0 8px var(--red)}
.pill.warn{color:var(--amber);border-color:#3a2f10}.pill.warn .led{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.btn{padding:8px 16px;border-radius:8px;border:1px solid var(--border2);background:var(--panel);color:var(--text);cursor:pointer;font-family:var(--mono);font-size:13px;font-weight:600}
.btn:hover{border-color:var(--accent)}
.btn.start{background:#0f2f22;border-color:#123b2b;color:var(--green)}
.btn.start:hover{background:#123a2a}
.btn.stop{background:#331015;border-color:#4b1a1a;color:var(--red)}
.btn.stop:hover{background:#401318}
.btn:disabled{opacity:.45;cursor:not-allowed}
.tabs{display:flex;gap:6px;padding:10px 22px;border-bottom:1px solid var(--border);background:var(--panel2);flex-wrap:wrap}
.tab{padding:7px 14px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--muted);cursor:pointer;font-family:var(--mono);font-size:13px;font-weight:600}
.tab:hover{color:var(--text);border-color:var(--border2)}
.tab.active{background:var(--panel);border-color:var(--border2);color:var(--text)}
.wrap{padding:22px;max-width:1400px;margin:0 auto}
.view{display:none}
.view.active{display:block}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:22px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.card .label{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.5px;margin-bottom:7px}
.card .val{font-size:22px;font-weight:700}
.card .val.warn{color:var(--amber)}
.card .sub{color:var(--muted);font-size:11px;margin-top:4px}
.card.clickable{cursor:pointer}
.card.clickable:hover{border-color:var(--accent)}
.qpanel{margin-top:-10px}
.qrow{padding:12px 18px;border-bottom:1px solid var(--border)}
.qrow:last-child{border-bottom:none}
.qrow .qlabel{font-weight:700;font-size:13px}
.qrow .qdetail{color:var(--muted);font-size:12px;margin-top:4px;white-space:pre-wrap}
.pos{color:var(--green)} .neg{color:var(--red)}
.section{background:var(--panel);border:1px solid var(--border);border-radius:12px;margin-bottom:18px;overflow:hidden}
.section-head{display:flex;align-items:center;gap:10px;padding:13px 18px;border-bottom:1px solid var(--border);font-weight:700;font-size:13px;letter-spacing:.3px}
.section-head .count{margin-left:auto;color:var(--muted);font-weight:500;font-size:12px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:9px 14px;border-bottom:1px solid var(--border);font-size:13px;white-space:nowrap}
th{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.5px;background:var(--panel2)}
tbody tr:hover{background:#141b26}
.num{text-align:right;font-variant-numeric:tabular-nums}
td.num{font-variant-numeric:tabular-nums}
.side-l{color:var(--green)} .side-s{color:var(--red)}
.badge{display:inline-block;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700}
.badge.learning{background:#1e3a5f;color:#7ab8ff}
.badge.active{background:#0f3a24;color:#4ade80}
.badge.disabled{background:#3a1518;color:#f87171}
.badge.probation{background:#3a2f10;color:#fbbf24}
.badge.benched{background:#3a1518;color:#f87171}
.badge.baseline{background:#1b2430;color:#8b98a9}
.badge.unknown{background:#1b2430;color:#8b98a9}
.rb{display:inline-block;padding:2px 8px;border-radius:6px;font-size:11px;font-weight:700}
.rb.stop{background:#3a1518;color:#f87171}
.rb.target{background:#0f3a24;color:#4ade80}
.rb.time{background:#3a2f10;color:#fbbf24}
.rb.trail{background:#16283a;color:#7ab8ff}
.rb.liquidation{background:#4b1a1a;color:#fca5a5}
.rb.other{background:#1b2430;color:#8b98a9}
.reason{color:var(--muted);font-size:12px}
.empty{color:var(--muted);text-align:center;padding:26px}
.bar{height:6px;border-radius:3px;background:#1b2430;overflow:hidden;min-width:70px}
.bar>div{height:100%}
.controls{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:14px 18px;border-bottom:1px solid var(--border)}
.select,.input{background:var(--panel2);border:1px solid var(--border2);color:var(--text);border-radius:8px;padding:8px 10px;font-family:var(--mono);font-size:13px}
.input{min-width:220px}
.pager{display:flex;gap:10px;align-items:center;justify-content:flex-end;padding:12px 18px;color:var(--muted);font-size:12px}
.log{font-size:12px;max-height:70vh;overflow:auto;background:#070a0f}
.logline{padding:5px 14px;border-bottom:1px solid #10151d;white-space:pre-wrap;word-break:break-word;line-height:1.5}
.logline .lt{color:var(--muted)}
.logline .ll{font-weight:700;color:var(--muted)}
.logline.INFO .ll{color:var(--accent)}
.logline.WARNING .ll{color:var(--amber)}
.logline.ERROR .ll,.logline.CRITICAL .ll{color:var(--red)}
.logline .lg{color:#5b6b7d}
.logline .lm{color:var(--text)}
.logpath{color:var(--muted);font-size:11px}
</style>
</head>
<body>
<div class="topbar">
  <div class="logo"><span class="logomark">__LOGOMARK__</span>LIZARD</div>
  <span class="pill stopped" id="statusPill"><span class="led"></span><span id="statusText">…</span></span>
  <div class="status">
    <button class="btn start" id="btnStart" onclick="control('start')" disabled>&#9654; Start Trading</button>
    <button class="btn stop" id="btnStop" onclick="control('stop')" disabled title="Stop new entries only — open positions keep being managed and protected">&#9632; Stop Entries</button>
    <button class="btn stop" id="btnFlatten" onclick="control('flatten')" disabled title="Close every open position, cancel resting entries, then halt">&#9888; Flatten &amp; Halt</button>
  </div>
</div>

<nav class="tabs">
  <button class="tab active" data-view="overview">Overview</button>
  <button class="tab" data-view="pnl">PnL</button>
  <button class="tab" data-view="oldtrades">Closed Trades</button>
  <button class="tab" data-view="exits">Exits</button>
  <button class="tab" data-view="learning">Learning</button>
  <button class="tab" data-view="decisions">Decisions</button>
  <button class="tab" data-view="edges">Edge Scorecard</button>
  <button class="tab" data-view="notrade">Why No Trade?</button>
  <button class="tab" data-view="backtest">Backtest</button>
  <button class="tab" data-view="walkforward">Walk-Forward</button>
  <button class="tab" data-view="delta">Delta API</button>
  <button class="tab" data-view="feed">Live Feed</button>
  <button class="tab" data-view="logs">Logs</button>
  <button class="tab" data-view="errors">Errors</button>
</nav>

<div class="wrap">
  <section id="view-overview" class="view active">
    <div class="cards">
      <div class="card"><div class="label">Total Equity</div><div class="val" id="c_equity">—</div><div class="sub" id="c_equitySub">—</div></div>
      <div class="card"><div class="label">Day 0 Realized (net)</div><div class="val" id="c_realized">—</div><div class="sub" id="c_realizedSub">since learning reset · cash (incl. exploration) · gross — − costs —</div></div>
      <div class="card"><div class="label">Unrealized PnL</div><div class="val" id="c_unrealized">—</div><div class="sub" title="Unrealized is mark vs the actual fill price; realized gross uses the signal reference price">mark vs fill</div></div>
      <div class="card"><div class="label">Today PnL (net)</div><div class="val" id="c_today">—</div><div class="sub" id="c_todaySub">closed since UTC midnight · cash (incl. exploration)</div></div>
      <div class="card"><div class="label">Open Positions</div><div class="val" id="c_open">—</div><div class="sub" id="c_openSub">—</div></div>
      <div class="card"><div class="label">Day 0 Trades</div><div class="val" id="c_trades">—</div><div class="sub" id="c_winrate">—</div></div>
      <div class="card"><div class="label">Regime</div><div class="val" id="c_regime">—</div><div class="sub" id="c_regimeSub">drives allocation</div></div>
      <div class="card"><div class="label">Book Leverage</div><div class="val" id="c_lev">—</div><div class="sub" id="c_levSub">gross exposure</div></div>
      <div class="card"><div class="label">Entry Skips</div><div class="val" id="c_skips">—</div><div class="sub" id="c_skipsSub">cooldown / width gate</div></div>
      <div class="card clickable" id="c_questionsCard" onclick="toggleQuestions()"><div class="label">Open Questions</div><div class="val" id="c_questions">—</div><div class="sub" id="c_questionsSub">no open questions</div></div>
    </div>

    <div class="section qpanel" id="questionsPanel" style="display:none">
      <div class="section-head">Open Questions <span class="count">what the engine wants a human to look at</span></div>
      <div id="questionsBody"></div>
    </div>

    <div class="section">
      <div class="section-head">Trading Health <span class="count" id="healthWhen"></span></div>
      <div class="cards" id="healthCards"></div>
      <div class="controls" style="border-top:1px solid var(--border)">
        <span class="logpath">Decision funnel (this scan):</span>
        <span id="funnelInline" class="reason"></span>
        <button class="btn" style="margin-left:auto" onclick="resetLearning()">Reset Learning (keep positions)</button>
        <button class="btn" onclick="rebaseBaseline()" title="Resets the catastrophic-drawdown peak to current equity (loosens a safety gate)">Rebase Risk Peak</button>
        <span class="logpath" id="lrMsg"></span>
      </div>
    </div>

    <div class="section">
      <div class="section-head">Operator Actions <span class="count" id="actCount">most recent 25</span></div>
      <div class="controls"><span class="logpath">Start/stop, resets, rebases and wallet moves are queued and applied by the engine thread between passes — the status below is the engine's own record, not an optimistic guess.</span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>#</th><th>At</th><th>Action</th><th>Status</th><th>Detail</th></tr></thead>
        <tbody id="actBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">Wallet <span class="count" id="walletCount"></span></div>
      <div class="cards">
        <div class="card"><div class="label">Wallet Balance</div><div class="val" id="w_balance">—</div><div class="sub" id="w_balanceSub">—</div></div>
        <div class="card"><div class="label">Total Deposited</div><div class="val pos" id="w_deposits">—</div><div class="sub">into wallet</div></div>
        <div class="card"><div class="label">Total Withdrawn</div><div class="val neg" id="w_withdrawals">—</div><div class="sub">out of wallet</div></div>
        <div class="card"><div class="label">Lifetime Realized PnL</div><div class="val" id="w_pnl">—</div><div class="sub">all closed trades (wallet truth)</div></div>
      </div>
      <div class="controls">
        <input class="input" id="w_amount" type="number" step="0.01" min="0" placeholder="Amount (USD)">
        <button class="btn" onclick="walletTx('deposit')">Deposit</button>
        <button class="btn" onclick="walletTx('withdraw')">Withdraw</button>
        <span class="logpath" id="w_msg"></span>
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>At</th><th>Kind</th><th class="num">Amount</th><th>Note</th></tr></thead>
        <tbody id="walletBody"></tbody>
      </table></div>
    </div>

    <div class="section" id="liveSection" style="display:none">
      <div class="section-head">Live Reconciliation — broker mirrors provider <span class="count" id="liveStatus"></span></div>
      <div class="cards" id="liveCards"></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Symbol</th><th>Side</th><th class="num">Size</th><th class="num">Entry</th><th class="num">Unrealised PnL</th></tr></thead>
        <tbody id="liveBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">Open Positions <span class="count" id="posCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Symbol</th><th>Strategy</th><th>State</th><th>Kind</th><th>Side</th><th class="num">Qty</th><th class="num">Notional</th><th class="num">Lev</th><th class="num">Entry</th><th class="num">Mark</th><th class="num">Stop</th><th class="num">Target</th><th class="num">UPL</th><th class="num">Risk</th><th class="num">ROI / R</th><th class="num">MFE / MAE</th><th class="num">Hold</th><th class="num">To S/T</th><th>Exch Stop</th><th>Reason</th></tr></thead>
        <tbody id="posBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">In-flight Orders &amp; Lifecycle <span class="count" id="pendingCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Symbol</th><th>Strategy</th><th>State</th><th>Client ID</th><th class="num">Qty</th><th>Venue</th><th>Reason</th><th>Lifecycle</th></tr></thead>
        <tbody id="pendingBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">Strategies &amp; Learning Decisions <span class="count" id="stratCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th>Endpoint</th><th>State</th><th>Weight</th><th class="num">ATR Stop</th><th class="num">Open</th><th class="num">Trades</th><th class="num">Days</th><th class="num">Wins</th><th class="num">Win %</th><th class="num">R / Trade</th><th class="num">ROI / Trade</th><th class="num">Expectancy</th><th class="num">Profit Factor</th><th class="num">Net PnL</th><th class="num">Costs</th><th>Decision</th></tr></thead>
        <tbody id="stratBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">Costs &amp; Fees <span class="count" id="costCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Component</th><th class="num">Total</th><th class="num">Avg / Trade</th><th class="num">% of Gross</th></tr></thead>
        <tbody id="costBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">Pre-registered Run — the current 10-day test <span class="count" id="runWhen"></span></div>
      <div class="cards" id="runCards"></div>
      <div class="controls">
        <button class="btn start" id="btnRun" onclick="startRun()">Start 10-day run</button>
        <span class="reason" id="runMsg">resets the learning epoch; wallet, open positions and audit trades are kept</span>
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th class="num">Trades</th><th class="num">Gross</th><th class="num">Fees</th><th class="num">Exec cost</th><th class="num">Funding</th><th class="num">Net</th><th class="num">Net/Trade</th><th class="num">Gross/Cost</th></tr></thead>
        <tbody id="runBody"></tbody>
      </table></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Timeframe</th><th class="num">Trades</th><th class="num">Gross</th><th class="num">Costs</th><th class="num">Net</th><th class="num">Net/Trade</th></tr></thead>
        <tbody id="runTfBody"></tbody>
      </table></div>
      <div class="section-head">Pre-registered pass/fail criteria <span class="count" id="runVerdict"></span></div>
      <div style="padding:10px 18px" id="runCriteria"></div>
    </div>

    <div class="section">
      <div class="section-head">Trade Excursions &amp; Return <span class="count" id="excCount"></span></div>
      <div class="cards" id="excCards"></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th class="num">Trades</th><th class="num">Avg MFE</th><th class="num">Avg MAE</th><th class="num">MFE/MAE</th><th class="num">Avg Capture</th><th class="num">Avg ROI %</th><th class="num">Avg Invested</th></tr></thead>
        <tbody id="excBody"></tbody>
      </table></div>
    </div>

    <div class="section">
      <div class="section-head">Recent Trade History — lifetime <span class="count" id="tradeCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Closed</th><th>Strategy</th><th>Kind</th><th>Symbol</th><th>Side</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">Exit</th><th class="num">Invested</th><th class="num">Gross</th><th class="num">Fees</th><th class="num">Costs</th><th class="num">Funding</th><th class="num">Net PnL</th><th class="num">R</th><th class="num">MFE $ / %</th><th class="num">MAE $ / %</th><th class="num">ROI %</th><th class="num">Hold</th><th>Reason</th></tr></thead>
        <tbody id="tradeBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-pnl" class="view">
    <div class="cards" id="pnlCards"></div>
    <div class="section">
      <div class="section-head">Today vs Epoch (Day 0) — PnL &amp; charges <span class="count" id="pnlDay"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Component</th><th class="num">Today</th><th class="num">Epoch (Day 0)</th></tr></thead>
        <tbody id="pnlCompare"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Today — Winning Trades <span class="count" id="pnlTodayW"></span></div>
      <div style="overflow-x:auto"><table>
        <thead id="pnlTodayWHead"></thead>
        <tbody id="pnlTodayWBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Today — Losing Trades <span class="count" id="pnlTodayL"></span></div>
      <div style="overflow-x:auto"><table>
        <thead id="pnlTodayLHead"></thead>
        <tbody id="pnlTodayLBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Earlier in epoch — Winning Trades <span class="count" id="pnlOldW"></span></div>
      <div style="overflow-x:auto"><table>
        <thead id="pnlOldWHead"></thead>
        <tbody id="pnlOldWBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Earlier in epoch — Losing Trades <span class="count" id="pnlOldL"></span></div>
      <div style="overflow-x:auto"><table>
        <thead id="pnlOldLHead"></thead>
        <tbody id="pnlOldLBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-oldtrades" class="view">
    <div class="section">
      <div class="section-head">Closed Trades — lifetime history (all epochs, incl. exploration) <span class="count" id="otCount"></span></div>
      <div class="controls">
        <select class="select" id="otStrategy"></select>
        <select class="select" id="otReason"></select>
        <input class="input" id="otSearch" placeholder="Search symbol / strategy / reason">
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Closed</th><th>Opened</th><th>Strategy</th><th>Symbol</th><th>Side</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">Exit</th><th class="num">Invested</th><th class="num">Gross</th><th class="num">Fees</th><th class="num">Costs</th><th class="num">Funding</th><th class="num">Net PnL</th><th class="num">R</th><th class="num">MFE $ / %</th><th class="num">MAE $ / %</th><th class="num">ROI %</th><th class="num">Hold</th><th>Reason</th><th>Life</th></tr></thead>
        <tbody id="otBody"></tbody>
      </table></div>
      <div class="pager">
        <button class="btn" id="otPrev">&#8592; Prev</button>
        <span id="otPage"></span>
        <button class="btn" id="otNext">Next &#8594;</button>
      </div>
    </div>
    <div class="section">
      <div class="section-head">Order lifecycle <span class="count" id="lifeCount"></span></div>
      <div id="lifeBox"><div class="empty">Click a Life button to load an archived order's journal trail</div></div>
    </div>
  </section>

  <section id="view-exits" class="view">
    <div class="cards" id="exSummary"></div>
    <div class="section">
      <div class="section-head">Exit Events <span class="count" id="exCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Closed</th><th>Symbol</th><th>Strategy</th><th>Side</th><th class="num">Entry</th><th class="num">Exit</th><th class="num">Invested</th><th class="num">Gross</th><th class="num">Fees</th><th class="num">Costs</th><th class="num">Funding</th><th class="num">Net PnL</th><th class="num">R</th><th class="num">MFE $ / %</th><th class="num">MAE $ / %</th><th class="num">ROI %</th><th class="num">Held</th><th>Exit</th></tr></thead>
        <tbody id="exBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-learning" class="view">
    <div class="section">
      <div class="section-head">Learning — strategies accumulating evidence <span class="count" id="lnCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th>Endpoint</th><th>State</th><th>Progress</th><th class="num">Trades</th><th class="num">Days</th><th class="num">Wins</th><th class="num">Win %</th><th class="num">R / Trade</th><th class="num">ROI / Trade</th><th class="num">Net PnL</th><th>Decision</th></tr></thead>
        <tbody id="lnBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Per-regime evidence — allocation for <span id="lnRegime" class="count"></span></div>
      <div class="controls"><span class="logpath" id="lnBench"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th>Regime</th><th class="num">Trades</th><th class="num">Days</th><th class="num">Wins</th><th class="num">Win %</th><th class="num">R / Trade</th><th class="num">ROI / Trade</th><th class="num">Expectancy</th><th class="num">Profit Factor</th><th class="num">Capture</th></tr></thead>
        <tbody id="lnRegimeBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Per-timeframe evidence — the bar size each strategy fired on <span class="count" id="lnTfCount"></span></div>
      <div class="controls"><span class="logpath" id="lnTfNote"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th>Timeframe</th><th class="num">Trades</th><th class="num">Days</th><th class="num">Wins</th><th class="num">Win %</th><th class="num">Expectancy</th><th class="num">Profit Factor</th><th class="num">Capture</th><th>Risk</th></tr></thead>
        <tbody id="lnTfBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-decisions" class="view">
    <div class="section">
      <div class="section-head">Decisions — allocation per strategy <span class="count" id="dcCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th>Endpoint</th><th>State</th><th>Weight</th><th class="num">ATR Stop</th><th class="num">Open</th><th class="num">Trades</th><th class="num">Days</th><th class="num">Win %</th><th class="num">R / Trade</th><th class="num">ROI / Trade</th><th class="num">Expectancy</th><th class="num">Profit Factor</th><th class="num">Net PnL</th><th class="num">Costs</th><th>Decision</th></tr></thead>
        <tbody id="dcBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-edges" class="view">
    <div class="section">
      <div class="section-head">Edge Scorecard — dislocation evidence <span class="count" id="egCount"></span></div>
      <div class="controls"><span class="logpath" id="egMeta"></span></div>
      <div class="cards" id="egCards"></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th>Family</th><th>State</th><th class="num">Cap</th><th class="num">Samples</th><th class="num">Days</th><th class="num">Expectancy</th><th class="num">PF</th><th class="num">Win %</th><th class="num">Max DD</th><th class="num">OOS Exp</th><th class="num">Stability</th><th class="num">MFE</th><th class="num">MAE</th><th class="num">Avg Cost</th><th>Evidence</th></tr></thead>
        <tbody id="egBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Conditional expectancy by context <span class="count" id="egCondCount"></span></div>
      <div class="controls"><span class="logpath">Dimension collapsed (never crossed). Only buckets with an adequate sample are shown; forward outcomes after realistic costs, independent of whether the trade was taken.</span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Dimension</th><th>Bucket</th><th class="num">n</th><th class="num">Expectancy</th><th class="num">PF</th><th class="num">Win %</th><th class="num">Days</th><th class="num">Max DD</th><th class="num">Avg Cost</th></tr></thead>
        <tbody id="egCondBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Independent-family lift <span class="count" id="egFamCount"></span></div>
      <div class="controls"><span class="logpath">Does adding an independent evidence family improve forward expectancy? Aligned vs unaligned candidates; price-derived indicators are one family, not many.</span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Family</th><th class="num">Aligned n</th><th class="num">Aligned Exp</th><th class="num">Unaligned n</th><th class="num">Unaligned Exp</th><th class="num">Lift</th></tr></thead>
        <tbody id="egFamBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Evidence state transitions <span class="count" id="egHistCount"></span></div>
      <div class="controls"><span class="logpath">Every automatic promotion, demotion, suspension and allocation change is persisted with the evidence that caused it.</span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>At</th><th>Strategy</th><th>Prior</th><th>State</th><th class="num">Cap</th><th class="num">n</th><th class="num">Exp</th><th class="num">PF</th><th class="num">DD</th><th class="num">OOS</th><th>Reason</th></tr></thead>
        <tbody id="egHistBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Recorded candidate evidence <span class="count" id="candCount"></span></div>
      <div class="controls">
        <select class="select" id="candStrategy"></select>
        <select class="select" id="candResolved">
          <option value="1" selected>Resolved (forward-scored)</option>
          <option value="0">Unresolved (awaiting horizon)</option>
        </select>
        <button class="btn" onclick="loadCandidates()">Load</button>
        <span class="logpath" id="candMeta">Every evaluated signal (taken and rejected), with decision-time context and the forward outcome. This is the dataset the edge state is derived from.</span>
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>At</th><th>Strategy</th><th>Symbol</th><th>Side</th><th>Kind</th><th class="num">Entry</th><th class="num">Stop</th><th class="num">Target</th><th class="num">Hyp net</th><th class="num">Fwd 1h</th><th class="num">Fwd 4h</th><th class="num">MFE</th><th class="num">MAE</th><th class="num">Rel</th><th class="num">Trend</th><th class="num">Funding z</th><th class="num">OBI</th><th>Fam</th><th>Status</th></tr></thead>
        <tbody id="candBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-notrade" class="view">
    <div class="section">
      <div class="section-head">Why No Trade? — opportunity funnel <span class="count" id="fnCount"></span></div>
      <div class="cards" id="fnCards"></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Stage</th><th class="num">This scan</th><th class="num">Lifetime</th><th>Meaning</th></tr></thead>
        <tbody id="fnBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Rejected signals by reason <span class="count" id="rjReasons"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Reason</th><th class="num">Count</th></tr></thead>
        <tbody id="rjReasonBody"></tbody>
      </table></div>
      <div class="controls">
        <span class="logpath">Recent rejected signals (recorded, never traded):</span>
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>At</th><th>Strategy</th><th>Symbol</th><th>Side</th><th class="num">Entry</th><th class="num">Stop</th><th class="num">Target</th><th class="num">Qty</th><th class="num">Notional</th><th>Regime</th><th>Reason</th><th>Detail</th></tr></thead>
        <tbody id="rjBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Maker execution evidence <span class="count" id="mkCount"></span></div>
      <div class="controls">
        <button class="btn" onclick="loadMaker()">Measure from book archive</button>
        <span class="logpath">Descriptive only — paper maker fills use the configured conservative prior.</span>
      </div>
      <div class="cards" id="mkCards"></div>
    </div>
  </section>

  <section id="view-backtest" class="view">
    <div class="section">
      <div class="section-head">Backtest — walk-forward replay <span class="count" id="btStatus"></span></div>
        <div class="controls">
          <button class="btn" id="btnBacktest" onclick="runBacktest()">Run Backtest</button>
          <span class="logpath" id="btMeta">Replays every candle strategy over recent history using the same signal + exit + cost logic as live. FundingFarmer replays funding history; OrderFlow is excluded (needs a live order book) and is validated only by the live Edge Scorecard.</span>
        </div>
      <div class="cards" id="btCards"></div>
      <div class="controls"><span class="logpath">Fixed notional per synthetic trade; ignores live sizing, leverage caps, learning weights and epsilon — a raw signal-quality probe, not a P&amp;L forecast.</span></div>
    </div>
    <div class="section">
      <div class="section-head">Per-strategy (whole window) <span class="count" id="btCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Strategy</th><th class="num">Trades</th><th class="num">Win %</th><th class="num">Expectancy</th><th class="num">Profit Factor</th><th class="num">OOS Exp</th><th class="num">OOS PF</th><th class="num">Avg Capture</th><th class="num">Avg MFE</th><th class="num">Avg MAE</th><th>TF mix</th><th>Exit mix</th><th class="num">W/L</th><th class="num">Gross</th><th class="num">Net (maker)</th><th class="num">Net (taker)</th></tr></thead>
        <tbody id="btBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Walk-forward (real data, chronological folds) <span class="count" id="wfoCount"></span></div>
      <div class="controls"><span class="logpath" id="wfoMeta">Each fold is a separate time segment scored independently; a real edge must persist across folds and beat the random-entry null. Strategies carry no fitted parameters, so no train/test leakage.</span></div>
      <div style="overflow-x:auto"><table>
        <thead id="wfoHead"></thead>
        <tbody id="wfoBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Per-regime <span class="count" id="btRegimeNote"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Regime</th><th>Strategy</th><th class="num">Trades</th><th class="num">Win %</th><th class="num">Profit Factor</th><th class="num">Expectancy</th></tr></thead>
        <tbody id="btRegimeBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Pre-registered research hypotheses <span class="count" id="hyCount"></span></div>
      <div class="controls"><span class="logpath">Claims are registered before testing and cannot be reworded afterward; verdicts are written back once a test resolves. This is the discipline that keeps edge discovery honest.</span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Hypothesis</th><th>Statement</th><th>Prediction</th><th>Test</th><th>Status</th><th>Verdict</th></tr></thead>
        <tbody id="hyBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Edge lab — hypotheses over cached history <span class="count" id="labCount"></span></div>
      <div class="controls">
        <button class="btn" id="btnLab" onclick="runLab()">Run edge lab</button>
        <span class="logpath" id="labMeta">Loads cached history, runs the taker and (optionally measured) maker books plus a seeded random-entry null, applies the deflated-Sharpe penalty, and records verdicts. Heavy — runs on the engine in the background.</span>
      </div>
      <div class="cards" id="labCards"></div>
    </div>
    <div class="section">
      <div class="section-head" style="cursor:pointer" onclick="toggleSweep()">Parameter sweep results <span class="count" id="swCount">click to load</span></div>
      <div id="sweepWrap" style="display:none">
        <div class="pager" style="justify-content:flex-start">Offline harness <code>uv run python -m lizard.sweep</code>; maker positives are optimistic — read alongside cost and W/L.</div>
        <div style="overflow-x:auto"><table>
          <thead><tr><th>Variant</th><th class="num">Trades</th><th class="num">Net</th><th class="num">Gross</th><th class="num">Cost</th><th class="num">Win %</th><th class="num">Expectancy</th><th class="num">W/L</th><th>Exit mix</th></tr></thead>
          <tbody id="swBody"></tbody>
        </table></div>
      </div>
    </div>
  </section>

  <section id="view-walkforward" class="view">
    <div class="section">
      <div class="section-head">Walk-Forward Dashboard — real history, chronological folds <span class="count" id="wfStatus"></span></div>
      <div class="controls">
        <button class="btn" id="btnWfo" onclick="runWalkForward()">Run Walk-Forward</button>
        <span class="logpath" id="wfMeta">Splits fetched history into contiguous folds scored independently and compared against a random-entry null. Parameters are never fitted, so no train/test leakage. OrderFlow is excluded (needs a live order book).</span>
      </div>
      <div class="cards" id="wfCards"></div>
    </div>
    <div class="section">
      <div class="section-head">Strategy ranking (pooled over folds) <span class="count" id="wfRankCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead id="wfRankHead"></thead>
        <tbody id="wfRankBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Per-fold net expectancy (fold = time segment, does the edge persist?) <span class="count" id="wfFoldCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead id="wfFoldHead"></thead>
        <tbody id="wfFoldBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Random-entry null control <span class="count" id="wfNullCount"></span></div>
      <div class="controls"><span class="logpath">A strategy is only interesting if its pooled expectancy exceeds the best random-entry draw with the same stops, targets and regime gates.</span></div>
      <div style="overflow-x:auto"><table>
        <thead id="wfNullHead"></thead>
        <tbody id="wfNullBody"></tbody>
      </table></div>
    </div>
  </section>

  <section id="view-delta" class="view">
    <div class="cards" id="dlCards"></div>
    <div class="section">
      <div class="section-head">Wired Delta data <span class="count" id="dlDataAt"></span></div>
      <div class="controls">
        <button class="btn" onclick="refreshDelta()">Refresh now</button>
        <span class="logpath">Live read endpoints auto-refresh in the background.</span>
      </div>
      <div id="dlSections"></div>
    </div>
    <div class="section">
      <div class="section-head">Delta API — every documented endpoint <span class="count" id="dlCount"></span></div>
      <div class="controls">
        <input class="input" id="dlFilter" placeholder="Filter endpoints...">
        <select class="select" id="dlCategory"></select>
      </div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Method</th><th>Endpoint</th><th>Auth</th><th>Category</th><th>Description</th><th></th></tr></thead>
        <tbody id="dlBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Response <span class="count" id="dlResKey"></span></div>
      <div class="log" id="dlResult"><div class="empty">Call an endpoint to see its response</div></div>
    </div>
  </section>

  <section id="view-feed" class="view">
    <div class="cards" id="fdCards"></div>
    <div class="controls"><span class="logpath">Observability only — the engine trades off REST candles/tickers; these WebSocket streams are shown for inspection and are not consumed by any strategy.</span></div>
    <div class="section">
      <div class="section-head">WebSocket channels <span class="count" id="fdChanCount"></span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Channel</th><th>Active</th><th>Access</th><th>Symbols</th><th class="num">Latest</th><th>Description</th></tr></thead>
        <tbody id="fdChanBody"></tbody>
      </table></div>
    </div>
    <div class="section">
      <div class="section-head">Latest by channel <span class="count" id="fdLatestCount"></span></div>
      <div id="fdLatest"><div class="empty">No messages yet</div></div>
    </div>
    <div class="section">
      <div class="section-head">Live stream <span class="count" id="fdRecentCount"></span></div>
      <div class="log" id="fdRecent"><div class="empty">No messages yet</div></div>
    </div>
  </section>

  <section id="view-logs" class="view">
    <div class="section">
      <div class="section-head">Logs <span class="count" id="lgCount"></span></div>
      <div class="controls"><span class="logpath" id="lgPath"></span></div>
      <div class="log" id="lgBody"></div>
    </div>
  </section>

  <section id="view-errors" class="view">
    <div class="section">
      <div class="section-head">Errors <span class="count" id="erCount"></span></div>
      <div class="controls"><span class="logpath" id="erPath"></span></div>
      <div class="log" id="erBody"></div>
    </div>
  </section>
</div>

<script>
const fmt = (n) => (n==null||isNaN(n)) ? '—' : Number(n).toLocaleString('en-US',{maximumFractionDigits:2});
const fmtInt = (n) => (n==null||isNaN(n)) ? '—' : Number(n).toLocaleString('en-US');
const pnl = (n) => n==null?'—':(n>=0?'+':'')+Number(n).toLocaleString('en-US',{maximumFractionDigits:2});
const cls = (n) => n>0?'pos':(n<0?'neg':'');
const lcBadge = (s) => ({OPEN:'active',FILLED:'active',CLOSED:'disabled',REJECTED:'disabled',SUBMITTED:'learning',ACKNOWLEDGED:'learning',INTENT:'probation',EXIT_SUBMITTED:'probation',UNKNOWN:'benched'}[s]||'learning');
const strategyName = (name) => esc(name) + (name==='RandomScout' ? ' <span class="badge baseline" title="random baseline control (not a graded strategy)">baseline</span>' : '');
const KIND_CLASS = {EDGE:'active',LEARNING:'learning',EXPLORATION:'probation'};
const kindBadge = (k, strategy) => {
  if(strategy==='RandomScout') return '<span class="badge baseline" title="random baseline control (not a graded strategy)">baseline</span>';
  const label = k || '—';
  const klass = KIND_CLASS[k] || 'unknown';
  return '<span class="badge '+klass+'" title="trade purpose (how a fill is used), not the research edge state">'+esc(label)+'</span>';
};
const esc = (s) => String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const dt = (s) => s ? String(s).replace('T',' ').slice(0,19) : '—';
const dur = (sec) => {
  if(sec==null||isNaN(sec)) return '—';
  sec=Math.round(sec);
  const h=Math.floor(sec/3600), m=Math.floor((sec%3600)/60), s=sec%60;
  if(h) return h+'h '+m+'m';
  if(m) return m+'m '+s+'s';
  return s+'s';
};
const reasonBadge = (r) => {
  const k = (r==='stop'||r==='target'||r==='time'||r==='liquidation'||r==='trail') ? r : 'other';
  return '<span class="rb '+k+'">'+esc(r||'—')+'</span>';
};
const feesOf = (t) => (t.entry_fee||0)+(t.exit_fee||0);
const execOf = (t) => (t.slippage_cost||0)+(t.spread_cost||0);
const costCells = (t) => `<td class="num">${pnl(t.gross_pnl)}</td>`+
  `<td class="num">${fmt(feesOf(t))}</td><td class="num">${fmt(execOf(t))}</td>`+
  `<td class="num ${cls(-t.funding)}" title="source ${t.funding_source||'—'} · time ${t.timestamp_source||'—'}">${fmt(t.funding)}</td>`;
const rOf = (t) => (t.initial_risk>0 ? t.pnl/t.initial_risk : null);
const excursionCells = (t) => {
  const r=rOf(t);
  return `<td class="num" title="net PnL / initial risk">${r==null?'—':fmt(r)+'R'}</td>`+
    `<td class="num pos" title="MFE in currency and % of deployed notional">$${fmt(t.mfe)} (${fmt(t.mfe_pct)}%)</td>`+
    `<td class="num neg" title="MAE in currency and % of deployed notional">$${fmt(t.mae)} (${fmt(t.mae_pct)}%)</td>`+
    `<td class="num ${cls(t.return_pct)}">${fmt(t.return_pct)}%</td>`;
};

const INITIAL_TRADING=__TRADING__;
const BUILD='__BUILD__';
let currentView='overview';
let questionsOpen=false;
let lastRenderKey=null;
let tradeOffset=0;
const tradeLimit=100;
const tradeFilters={strategy:'',reason:'',q:''};
let tradeTotal=0;

function setRunning(r, venue, derisked){
  const pill=document.getElementById('statusPill');
  pill.className='pill '+(!r?'stopped':(derisked?'warn':'running'));
  document.getElementById('statusText').textContent =
    (venue?venue+' · ':'')+(r?(derisked?'TRADING ON · ENTRIES PAUSED':'TRADING ON'):'TRADING OFF');
  document.getElementById('btnStart').disabled = r;
  document.getElementById('btnStop').disabled = !r;
  const bf=document.getElementById('btnFlatten');
  if(bf) bf.disabled = !(r || (window.__openPositions||0)>0);
}

function setOffline(){
  const pill=document.getElementById('statusPill');
  pill.className='pill warn';
  document.getElementById('statusText').textContent='NO DATA';
}

async function pollAction(kind, msgEl){
  for(let i=0;i<30;i++){
    await new Promise(r=>setTimeout(r,1500));
    let a={}; try{ a=await (await fetch('/api/actions')).json(); }catch(e){ continue; }
    const act=(a.actions||[]).find(x=>x.kind===kind);
    if(act && act.status!=='queued'){
      if(msgEl) msgEl.textContent = act.status==='applied' ? (kind+' applied') : ('error: '+(act.error||''));
      poll();
      return act;
    }
  }
  if(msgEl) msgEl.textContent = kind+' still queued (applies on the next engine pass)';
  return null;
}

async function control(action){
  if(action==='reset' && !confirm('FULL WIPE: delete trades, wallet, positions and orders? This is not the learning reset.')) return;
  if(action==='flatten' && !confirm('FLATTEN & HALT: close every open position, cancel resting entry orders, and stop new entries?\n\nLive exits are submitted as reduce-only market orders and confirmed from exchange fills. The dashboard will show what actually landed.')) return;
  let d={};
  try{ d=await (await fetch('/api/'+action,{method:'POST'})).json(); }catch(e){ return; }
  // The engine applies actions on its own thread; reflect the queued status
  // truthfully and let the next snapshot report the real trading state.
  if(d && d.status==='queued'){ await pollAction(action, null); }
  poll();
}

async function resetLearning(){
  if(!confirm('Start a fresh learning epoch? Open positions, orders, wallet and safety state are kept; historical trades remain as audit but stop feeding learning.')) return;
  const msg=document.getElementById('lrMsg');
  let d={};
  try{ d=await (await fetch('/api/reset_learning',{method:'POST'})).json(); }catch(e){ if(msg) msg.textContent='failed'; return; }
  if(msg) msg.textContent='queued (#'+(d.id||'?')+') — applying on the next engine pass';
  const act=await pollAction('reset_learning', msg);
  if(act && act.status==='applied' && msg){
    const r=act.result||{};
    msg.textContent='epoch '+(String(r.epoch||'').slice(0,19))+' · kept '+(r.trades_retained||0)+' audit trades, '+(r.positions_preserved||0)+' positions';
  }
}

async function startRun(){
  if(!confirm('Start the pre-registered 10-day run? This resets the learning epoch (wallet, open positions and audit trades are kept) and fixes the pass/fail rule now.')) return;
  const msg=document.getElementById('runMsg');
  let d={};
  try{ d=await (await fetch('/api/run/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({days:10})})).json(); }catch(e){ if(msg) msg.textContent='failed'; return; }
  if(msg) msg.textContent='queued (#'+(d.id||'?')+') — applying on the next engine pass';
  const act=await pollAction('start_run', msg);
  if(act && act.status==='applied' && msg){
    const r=act.result||{};
    msg.textContent='run started '+String(r.started_at||'').slice(0,19)+' · '+(r.days||10)+' days · epoch '+String(r.epoch||'').slice(0,19);
  }
  poll();
}

async function rebaseBaseline(){
  if(!confirm('Rebase the catastrophic-drawdown peak to current equity? This loosens a safety gate and lets trading resume.')) return;
  const msg=document.getElementById('lrMsg');
  let d={};
  try{ d=await (await fetch('/api/rebase_baseline',{method:'POST'})).json(); }catch(e){ if(msg) msg.textContent='failed'; return; }
  if(msg) msg.textContent='queued (#'+(d.id||'?')+') — applying on the next engine pass';
  const act=await pollAction('rebase_baseline', msg);
  if(act && act.status==='applied' && msg){
    const r=act.result||{};
    msg.textContent='risk peak '+fmt(r.peak_before)+' -> '+fmt(r.peak_after);
  }
}

function showView(name){
  currentView=name;
  document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('active', b.dataset.view===name));
  document.querySelectorAll('.view').forEach(v=>v.classList.toggle('active', v.id==='view-'+name));
  if(name==='oldtrades') loadTrades(true);
  else if(name==='pnl') loadPnL();
  else if(name==='exits') loadExits();
  else if(name==='learning') loadLearning();
  else if(name==='decisions') loadDecisions();
  else if(name==='edges') loadEdges();
  else if(name==='notrade'){ loadFunnel(); loadRejections(); }
  else if(name==='backtest') loadBacktest();
  else if(name==='walkforward') loadWalkForward();
  else if(name==='delta') loadDelta();
  else if(name==='feed') loadFeed();
  else if(name==='logs') loadLogs('all');
  else if(name==='errors') loadLogs('error');
}

async function poll(){
  let d={};
  try{ const r=await fetch('/api/snapshot'); d=await r.json(); }catch(e){ setOffline(); return; }
  setRunning(!!d.trading, d.venue, !!((d.health||{}).derisked));
  if(currentView==='overview'){
    // Only rebuild the (large) overview DOM when engine state actually changed;
    // the 3s tick then costs a JSON parse, not a full table re-render.
    const key=[d.last_pass_at,d.trading,d.open_positions,d.total_equity,d.realized,d.unrealized,
               (d.positions||[]).length,(d.trades||[]).length,(d.questions||[]).length].join('|');
    if(key!==lastRenderKey){ lastRenderKey=key; renderOverview(d); }
  }
  else if(currentView==='notrade'){ loadFunnel(); loadRejections(); }
}

function renderWallet(w){
  if(!document.getElementById('w_balance')) return;
  document.getElementById('w_balance').textContent='$'+fmt(w.balance);
  document.getElementById('w_balanceSub').textContent=(w.live?'LIVE · provider ':'starting $'+fmt(w.starting_equity)+' · net deposits $')+fmt(w.net_deposits);
  document.getElementById('w_deposits').textContent='$'+fmt(w.deposits);
  document.getElementById('w_withdrawals').textContent='$'+fmt(w.withdrawals);
  document.getElementById('w_pnl').textContent='$'+pnl(w.realized_pnl);
  document.getElementById('w_pnl').className='val '+cls(w.realized_pnl);
  const rows=(w.transactions||[]).map(t=>`<tr>
    <td class="reason">${dt(t.at)}</td>
    <td>${esc(t.kind)}</td>
    <td class="num ${t.kind==='deposit'?'pos':'neg'}">${t.kind==='deposit'?'+':'−'}${fmt(t.amount)}</td>
    <td class="reason">${esc(t.note||'')}</td></tr>`).join('');
  document.getElementById('walletBody').innerHTML=rows||'<tr><td colspan="4" class="empty">No transactions</td></tr>';
  document.getElementById('walletCount').textContent=(w.transactions||[]).length+' transactions';
}

function renderLive(rc, livePositions){
  const sec=document.getElementById('liveSection');
  if(!sec) return;
  if(!rc || !rc.enabled){ sec.style.display='none'; return; }
  sec.style.display='block';
  document.getElementById('liveStatus').textContent = rc.ok
    ? ('OK · $'+fmt(rc.balance)+' · '+rc.positions+' positions')
    : ('ERROR: '+(rc.error||'unknown'));
  const drift = rc.drift;
  const cards=[
    ['Live Balance', rc.balance!=null?'$'+fmt(rc.balance):'—', 'provider (source of truth)', cls(rc.balance==null?0:(rc.drift||0))],
    ['Paper Balance', '$'+fmt(rc.paper_balance), 'pre-reconcile', ''],
    ['Drift', drift!=null?('$'+pnl(drift)):'—', 'paper − live', cls(drift==null?0:-drift)],
    ['Live Positions', fmtInt(rc.positions), 'on the exchange', ''],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div>`+
    `<div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  document.getElementById('liveCards').innerHTML=cards;
  const rows=(livePositions||[]).map(p=>`<tr>
    <td>${esc(p.symbol)}</td>
    <td class="${p.side==='long'?'side-l':'side-s'}">${esc(p.side)}</td>
    <td class="num">${fmt(p.size)}</td><td class="num">${fmt(p.entry_price)}</td>
    <td class="num ${cls(p.unrealised_pnl)}">${pnl(p.unrealised_pnl)}</td></tr>`).join('');
  document.getElementById('liveBody').innerHTML=rows||'<tr><td colspan="5" class="empty">No live positions</td></tr>';
}

async function walletTx(kind){
  const amt=parseFloat(document.getElementById('w_amount').value);
  const msg=document.getElementById('w_msg');
  if(!amt||amt<=0){ msg.textContent='enter a positive amount'; return; }
  let d={};
  try{ d=await (await fetch('/api/wallet/'+kind,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({amount:amt})})).json(); }catch(e){ return; }
  msg.textContent='queued (#'+(d.id||'?')+') — applying on the next engine pass';
  const act=await pollAction(kind, msg);
  if(act && act.status==='applied'){ const r=act.result||{}; msg.textContent=kind+' applied — balance $'+fmt(r.balance); poll(); }
  else if(act && act.status==='error'){ msg.textContent='error: '+(act.error||'failed'); }
}

function renderActions(acts){
  const body=document.getElementById('actBody');
  if(!body) return;
  const kb=(s)=>s==='applied'?'active':(s==='error'?'disabled':(s==='queued'?'learning':''));
  const rows=(acts||[]).map(a=>{
    const detail=a.status==='error'?(a.error||''):(a.result?JSON.stringify(a.result):'');
    return `<tr><td class="num">${a.id}</td><td class="reason">${dt(a.at)}</td><td>${esc(a.kind)}</td>`+
      `<td><span class="badge ${kb(a.status)}">${esc(a.status)}</span></td><td class="reason">${esc(detail)}</td></tr>`;
  }).join('');
  body.innerHTML=rows||'<tr><td colspan="5" class="empty">No operator actions yet</td></tr>';
}

function renderQuestions(qs){
  const body=document.getElementById('questionsBody');
  if(!body) return;
  body.innerHTML=(qs||[]).map(q=>`<div class="qrow"><div class="qlabel">${esc(q.label)}</div>`+
    `<div class="qdetail">${esc(q.detail||'')}</div></div>`).join('')
    ||'<div class="qrow qdetail">No open questions — everything looks nominal.</div>';
}

function toggleQuestions(){
  questionsOpen=!questionsOpen;
  const panel=document.getElementById('questionsPanel');
  if(panel) panel.style.display=questionsOpen?'block':'none';
}

function renderHealth(h, fn, d){
  const box=document.getElementById('healthCards');
  if(!box) return;
  const feed=((h.feed||{}).status||{});
  const pub=(feed.public||{}), priv=(feed.private||{});
  const dk=(h.delta||{});
  const db=(h.db||{});
  const age=h.data_age_seconds;
  const ageTxt = age==null?'never':(age<60?Math.round(age)+'s':(age/60).toFixed(1)+'m');
  const dataState = (h.trading && age!=null && age<180)?'pos':'neg';
  const venue = h.venue||'PAPER';
  const pre=(h.live_preflight||{});
  const preReady=!!pre.ready;
  const conflicts=h.reconcile_conflicts||{};
  const conflictN=Object.keys(conflicts).length;
  const conflictDetail=Object.keys(conflicts).map(k=>k+': '+conflicts[k]).join(' | ');
  const extPos=h.external_positions||[];
  const unknownDetail=h.unknown_detail||[];
  const sample=h.learning_sample||{};
  const prot=h.protection||{};
  const hb=h.heartbeat||{};
  const protRows=prot.positions||{};
  const protGaps=Object.entries(protRows).filter(([s,v])=>!['protected','pending_entry','exit_pending','submitting'].includes(v.status));
  const hbDetail=hb.enabled
    ? ((hb.armed?'ARMED':'idle')+' · '+((hb.pending_symbols||[]).join(', ')||'no resting entry orders')+
       (hb.error?' · '+hb.error:''))
    : 'disabled — no order-cancelling deadman';
  const cards=[
    ['Mode', venue, h.live_trading?'LIVE capital at risk':'paper simulated', h.live_trading?'neg':''],
    ['Trading', h.trading?'ON':'OFF', h.trading?'scanning for opportunities':'entries halted', h.trading?'pos':'neg'],
    ['LIVE READY', h.live_trading?(preReady?'YES':'NO'):'n/a',
      h.live_trading?(preReady?'all live preflight checks pass':esc((pre.reasons||[]).join('; ')))
        :'paper venue — live preflight not applicable',
      h.live_trading?(preReady?'pos':'neg'):''],
    ['Market data', age!=null?(ageTxt+' ago'):'never', dataState==='pos'?'last scan is fresh':'stale or no scan yet', dataState],
    ['WebSocket feed', pub.connected?'connected':(h.feed&&h.feed.enabled?'down':'disabled'), pub.error||(priv.authenticated?'private authed':'public only'), pub.connected?'pos':'neg'],
    ['Delta auth', dk.live_trading?((priv.authenticated?'signed OK':'unauthenticated')):(dk.at?'read-only':'not connected'), dk.at?('last '+dt(dk.at)):'no API reads yet', (priv.authenticated||!h.live_trading)?'':'neg'],
    ['Database', db.ok?'OK':'ERROR', (db.trades||0)+' trades · '+(db.open_positions||0)+' open rows', db.ok?'pos':'neg'],
    ['Last scan', h.last_pass_at?dt(h.last_pass_at):'never', 'universe '+(h.universe||0)+' symbols', ''],
    ['Reconcile', h.live_trading?(h.reconcile_ok?'OK':'PENDING'):'n/a (paper)',
      h.live_trading?((h.last_reconcile_at?dt(h.last_reconcile_at):'never')+' · '+conflictN+' conflict · '+extPos.length+' external')
        :(h.last_reconcile_at?dt(h.last_reconcile_at):'local state is authoritative'), conflictN?'neg':''],
    ['Exchange stops', !h.live_trading?'n/a (paper)':(prot.enabled?(protGaps.length?'GAPS':'ARMED'):'off'),
      !h.live_trading?'local paper exits'
        :(prot.enabled
            ? ((protGaps.length?protGaps.map(([s,v])=>s+': '+(v.error||v.status)).join(' | '):'resting reduce-only stop on every filled position')+
               ' · trigger '+(prot.trigger_method||'mark_price'))
            :'protective stops disabled — positions are managed only while Lizard is online'),
      !h.live_trading?'':(prot.enabled?(protGaps.length?'neg':'pos'):'warn')],
    ['Entry deadman', !h.live_trading?'n/a (paper)':(hb.enabled?(hb.armed?'ARMED':'idle'):'off'),
      !h.live_trading?'no live orders':hbDetail,
      !h.live_trading?'':(hb.error?'neg':(hb.armed?'pos':''))],
    ['Conflicts', conflictN?String(conflictN):'0',
      conflictN?conflictDetail:'journal and exchange book agree', conflictN?'neg':'pos'],
    ['External exposure', String(extPos.length),
      extPos.length?('unowned: '+extPos.map(p=>p.symbol+' '+p.side+' '+fmt(p.size)).join(', ')):'no unowned exchange positions',
      extPos.length?'warn':'pos'],
    ['Exit management', (h.exit_management||{}).at?dt(h.exit_management.at):'never',
      JSON.stringify((h.exit_management||{}).errors||{}), Object.keys((h.exit_management||{}).errors||{}).length?'neg':'pos'],
    ['Pending exposure', '$'+fmt(h.reserved_notional), 'reserved until the order is proved filled or rejected', ''],
    ['Open / pending', (h.open_positions||0)+' / '+(h.pending_orders||0),
      (h.unknown_orders||0)+' unresolved · venue '+venue, (h.unknown_orders?'neg':'')],
    ['Unresolved', String(h.unknown_orders||0),
      (h.unknown_orders?unknownDetail.map(p=>p.symbol+': '+(p.reason||'')).join(' | ')
        :'no unresolved order transitions'), (h.unknown_orders?'neg':'pos')],
    ['Cooldowns', String((h.cooldowns||[]).length),
      (h.cooldowns||[]).map(c=>c.strategy+':'+c.symbol).slice(0,4).join(', ')||'no active re-entry cooldowns',
      (h.cooldowns||[]).length?'warn':'pos'],
    ['Broker', h.broker_last_error?'ERROR':'ok', h.broker_last_error||'no broker errors',
      h.broker_last_error?'neg':'pos'],
    ['Isolated journal', String((h.isolated_positions||[]).length),
      (h.isolated_positions||[]).map(p=>p.symbol+' '+p.venue+'/'+(p.execution_model||'unknown')).join(' | ')||'no foreign model positions', (h.isolated_positions||[]).length?'warn':'pos'],
    ['Learning evidence', h.evidence_model||'unknown',
      h.model_drift
        ? ('CHANGED since the run started ('+esc(h.learning_model||'?')+') — learning restarted from zero. Restore FILL_MODE or reset learning.')
        : 'only this execution model contributes to learning and paper PnL',
      h.model_drift?'neg':''],
    ['Learning model (pinned)', h.learning_model||'unknown',
      'the execution model this learning run accumulates under; changing FILL_MODE resets it', ''],
    ['Exploration rate', Math.round((h.explore_epsilon||0)*100)+'%',
      'of unproven strategies\' entries are coin-flips excluded from their own sample', ''],
    ['Learning epoch', h.learning_epoch?dt(h.learning_epoch):'none',
      (h.learning_epoch?'trades before this are audit only':'all history feeds learning')+
      ' · '+(sample.trades||0)+' trade(s)/'+(sample.days||0)+' day(s) in sample', ''],
    ['Equity', '$'+fmt(h.total_equity), 'cash $'+fmt(h.equity)+' · peak $'+fmt(h.peak_equity), ''],
    ['Risk headroom', '$'+fmt(h.drawdown_headroom),
      h.catastrophic_breach?('BREACH: '+esc(h.catastrophic_reason||''))
        :(h.derisked?('new entries paused — '+esc(h.soft_drawdown_reason||'soft drawdown'))
          :'before catastrophic halt'),
      h.catastrophic_breach?'neg':(h.derisked?'warn':'pos')],
    ['Execution model', (d.venue==='LIVE'?'live market orders':esc((d.execution_model||'')+' (paper)')),
      (d.venue==='LIVE')
        ? 'exchange market orders'
        : (d.execution_model==='taker')
          ? 'crosses the spread like live market orders — the truthful book'
          : 'theoretical maker: fill p='+fmt(d.maker_fill_prob)+' · adverse '+fmt(d.maker_adverse_selection_bps)+'bps — upper bound, not edge',
      d.venue==='LIVE'?'pos':(d.execution_model==='taker'?'pos':'warn')],
    ['Exploration (live)', d.exploration_live_enabled?'ENABLED':'disabled',
      d.exploration_live_enabled?'random entries would receive live capital'
        :'live random entries blocked; paper exploration still runs',
      d.exploration_live_enabled?'warn':''],
    ['Go-live gate', (h.go_live&&h.go_live.enforced)?(h.go_live.ready?'READY':'BLOCKED'):'off',
      (h.go_live&&h.go_live.enforced)
        ? (h.go_live.ready
            ? ('active: '+((h.go_live.active_strategies||[]).join(', ')||'—'))
            : ('unmet: '+(Object.entries(h.go_live.criteria||{}).filter(x=>!x[1]).map(x=>esc(x[0])).join(', ')||'—')))
        : 'live entries are not gated by evidence',
      (h.go_live&&h.go_live.enforced)?(h.go_live.ready?'pos':'neg'):''],
    ['Spread calibration', 'cfg '+fmt((h.slippage_calibration||{}).configured_spread_bps)+'bps',
      ((h.slippage_calibration||{}).measured_snapshots)
        ? ('measured '+fmt(h.slippage_calibration.measured_spread_bps)+'bps over '+
           fmtInt(h.slippage_calibration.measured_snapshots)+' quotes'+
           (h.slippage_calibration.optimistic?' — sim spread is optimistic':''))
        : 'no book archive yet',
      (h.slippage_calibration||{}).optimistic?'neg':''],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div>`+
    `<div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  box.innerHTML=cards;
  const w=document.getElementById('healthWhen');
  if(w) w.textContent = h.last_pass_at?('last scan '+dt(h.last_pass_at)):'no successful scan yet';
  const inline=document.getElementById('funnelInline');
  if(inline&&fn){
    inline.textContent=['universe','valid_data','signals','eligible','intents','filled','closed']
      .map(k=>k.replace('_',' ')+' '+(fn[k]||0)).join('  ·  ')+
      '  ·  rejected: '+['regime_rejected','cooldown_rejected','cost_rejected','risk_rejected','preflight_rejected','symbol_conflict','not_selected','capacity_rejected']
      .map(k=>(fn[k]||0)).reduce((a,b)=>a+b,0);
  }
}

function renderRun(r){
  const when=document.getElementById('runWhen');
  if(!r || !r.started){
    when.textContent='not started';
    document.getElementById('runCards').innerHTML=
      '<div class="card"><div class="label">Run</div><div class="val">—</div><div class="sub">Start a pre-registered 10-day run to judge this book</div></div>';
    document.getElementById('runBody').innerHTML='<tr><td colspan="9" class="empty">No run started</td></tr>';
    document.getElementById('runTfBody').innerHTML='<tr><td colspan="6" class="empty">No run started</td></tr>';
    document.getElementById('runCriteria').innerHTML='';
    document.getElementById('runVerdict').textContent='';
    return;
  }
  const o=r.overall||{}, c=r.criteria||{};
  when.textContent='day '+Math.min(r.days,(r.elapsed_days||0)).toFixed(1)+' / '+r.days+(r.complete?' · complete':'');
  const checks=r.checks||{};
  const cards=[
    ['Run Net PnL','$'+pnl(o.net_pnl),'gross $'+pnl(o.gross_pnl)+' − costs $'+fmt(o.total_cost),cls(o.net_pnl)],
    ['Gross / Cost',(r.gross_cost_ratio==null?'—':r.gross_cost_ratio.toFixed(2)+'×'),'must clear '+c.min_gross_cost_ratio+'×',(r.gross_cost_ratio!=null&&r.gross_cost_ratio>=c.min_gross_cost_ratio)?'pos':'neg'],
    ['Trades',fmtInt(o.trades||0),'win '+(100*(o.win_rate||0)).toFixed(1)+'% · epoch '+String(r.epoch||'').slice(0,10),''],
    ['Run Drawdown',(100*(r.drawdown_pct||0)).toFixed(1)+'%','start $'+fmt(r.start_equity)+' → run $'+fmt(r.equity)+' · account $'+fmt(r.account_equity),cls(-(r.drawdown_pct||0))],
    ['Days Left',(r.complete?'0':r.remaining_days)+'',r.complete?'window elapsed':'of '+r.days,''],
    ['Verdict',r.passed?'PASS':'IN PROGRESS',Object.values(checks).filter(Boolean).length+'/'+Object.keys(checks).length+' checks',r.passed?'pos':''],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div><div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  document.getElementById('runCards').innerHTML=cards;
  const rows=(r.by_strategy||[]).map(s=>`<tr><td>${esc(s.strategy)}</td><td class="num">${s.trades}</td>`+
    `<td class="num ${cls(s.gross_pnl)}">${pnl(s.gross_pnl)}</td>`+
    `<td class="num">${fmt(s.fees)}</td><td class="num">${fmt(s.execution_cost)}</td>`+
    `<td class="num">${fmt(s.funding)}</td><td class="num ${cls(s.net_pnl)}">${pnl(s.net_pnl)}</td>`+
    `<td class="num ${cls(s.expectancy)}">${pnl(s.expectancy)}</td>`+
    `<td class="num">${s.gross_per_cost==null?'—':s.gross_per_cost.toFixed(2)+'×'}</td></tr>`).join('');
  document.getElementById('runBody').innerHTML=rows||'<tr><td colspan="9" class="empty">No trades in this run yet</td></tr>';
  const tf=(r.by_timeframe||[]).map(s=>`<tr><td>${esc(s.timeframe)}</td><td class="num">${s.trades}</td>`+
    `<td class="num ${cls(s.gross_pnl)}">${pnl(s.gross_pnl)}</td><td class="num">${fmt(s.total_cost)}</td>`+
    `<td class="num ${cls(s.net_pnl)}">${pnl(s.net_pnl)}</td><td class="num ${cls(s.expectancy)}">${pnl(s.expectancy)}</td></tr>`).join('');
  document.getElementById('runTfBody').innerHTML=tf||'<tr><td colspan="6" class="empty">No trades in this run yet</td></tr>';
  const labels={min_trades:'≥ '+c.min_trades+' trades',positive_net:'net > $'+fmt(c.min_net_pnl),
    gross_covers_cost:'gross/cost ≥ '+c.min_gross_cost_ratio+'×',within_drawdown:'drawdown ≤ '+(100*c.max_drawdown_pct).toFixed(0)+'%',
    validating_strategy:'≥ '+c.min_validating_strategies+' validating strategy'};
  document.getElementById('runCriteria').innerHTML=Object.entries(checks).map(([k,v])=>
    `<span class="badge ${v?'active':'benched'}" style="margin-right:8px">${v?'PASS':'FAIL'} · ${esc(labels[k]||k)}</span>`).join('')+
    `<div class="reason" style="margin-top:8px">commit ${esc((r.config||{}).commit||'—')} · fingerprint ${esc((r.config||{}).fingerprint||'—')} · started ${esc(String(r.started_at||'').slice(0,19))}</div>`;
  document.getElementById('runVerdict').textContent=r.complete?(r.passed?'PASS — criteria met':'FAIL — criteria not met'):'in progress';
}

function renderOverview(d){
  renderRun(d.run||{});
  renderHealth(d.health||{}, d.funnel||{}, d);
  document.getElementById('c_equity').textContent='$'+fmt(d.total_equity);
  document.getElementById('c_equitySub').textContent='base $'+fmt(d.equity);
  renderWallet(d.wallet||{});
  renderLive(d.reconcile||{}, d.live_positions||[]);
  const c=d.realized_cash||{};
  document.getElementById('c_realized').textContent='$'+pnl(d.realized);
  document.getElementById('c_realized').className='val '+cls(d.realized);
  document.getElementById('c_realizedSub').textContent='since learning reset · gross $'+pnl(c.gross_pnl)+' − costs $'+fmt(c.total_cost);
  document.getElementById('c_unrealized').textContent='$'+pnl(d.unrealized);
  document.getElementById('c_unrealized').className='val '+cls(d.unrealized);
  const td=d.pnl_day||{};
  document.getElementById('c_today').textContent='$'+pnl(td.net_pnl);
  document.getElementById('c_today').className='val '+cls(td.net_pnl);
  document.getElementById('c_todaySub').textContent=fmtInt(td.trades||0)+' closed · '+((td.win_rate||0)*100).toFixed(0)+'% win · costs $'+fmt(td.total_cost);
  const opos=d.positions||[];
  const longs=opos.filter(p=>p.side==='long').length;
  document.getElementById('c_open').textContent=d.open_positions;
  document.getElementById('c_openSub').textContent=longs+' long · '+(opos.length-longs)+' short · '+(d.universe||[]).length+' symbols';
  document.getElementById('c_trades').textContent=d.total_trades;
  document.getElementById('c_winrate').textContent='learning-eligible · '+fmtInt(d.total_wins||0)+'/'+fmtInt(d.total_trades||0)+' wins ('+(d.total_win_rate*100).toFixed(1)+'%)';
  const rg=(d.regime||'neutral');
  document.getElementById('c_regime').textContent=rg.charAt(0).toUpperCase()+rg.slice(1);
  document.getElementById('c_regime').className='val '+(rg==='trend'?'pos':rg==='mean_reversion'?'warn':'');
  document.getElementById('c_regimeSub').textContent='confidence '+((d.regime_confidence||0)*100).toFixed(0)+'% · drives allocation';
  document.getElementById('c_lev').textContent=(d.book_leverage||0).toFixed(2)+'x / '+(d.max_total_leverage||0)+'x';
  const rl=d.risk_limits||{};
  document.getElementById('c_levSub').textContent='gross $'+fmt(d.gross_exposure)+' · '+((d.notional_frac||0)*100).toFixed(0)+'%/pos'+
    ((rl.max_symbol_notional_frac!=null)?(' · caps '+((rl.max_symbol_notional_frac*100).toFixed(0))+'%/sym, '+((rl.max_drawdown_from_peak_pct*100).toFixed(0))+'% DD'):'');
  const sk=d.skips||{};
  document.getElementById('c_skips').textContent=fmtInt(sk.cooldown||0)+' cd · '+fmtInt(sk.width||0)+' wd · '+fmtInt(sk.risk||0)+' rk';
  document.getElementById('c_skipsSub').textContent='blocked re-entry '+((d.reentry_cooldown_min||0))+'min · risk ≥ '+((d.min_risk_cost_mult||0)).toFixed(1)+'× round-trip cost';
  const qs=d.questions||[];
  document.getElementById('c_questions').textContent=qs.length;
  document.getElementById('c_questionsSub').textContent=qs.length?('click to view '+qs.length+' item'+(qs.length>1?'s':'')):'no open questions';
  renderQuestions(qs);
  renderActions(d.actions);
  const cg=Math.abs(c.gross_pnl)||0;
  const costRows=`<tr><td class="reason">Gross PnL (pre-cost)</td>`+
    `<td class="num ${cls(c.gross_pnl)}">${pnl(c.gross_pnl)}</td><td class="num">—</td><td class="num">—</td></tr>`+
    [
      ['Entry fees', c.entry_fees],['Exit fees', c.exit_fees],['Slippage', c.slippage_cost],
      ['Spread', c.spread_cost],['Funding', c.funding],
    ].map(([label,val])=>`<tr><td>${label}</td><td class="num">${fmt(val)}</td>`+
      `<td class="num">${fmt(c.trades?val/c.trades:0)}</td>`+
      `<td class="num">${cg?(Math.abs(val)/cg*100).toFixed(1)+'%':'—'}</td></tr>`).join('')+
    `<tr><td class="reason">Total cost (−)</td><td class="num neg">${fmt(c.total_cost)}</td>`+
    `<td class="num">${fmt(c.trades?c.total_cost/c.trades:0)}</td>`+
    `<td class="num">${cg?(c.total_cost/cg*100).toFixed(1)+'%':'—'}</td></tr>`+
    `<tr><td class="reason">Net PnL (= gross − cost)</td>`+
    `<td class="num ${cls(c.net_pnl)}">${pnl(c.net_pnl)}</td><td class="num">—</td><td class="num">—</td></tr>`;
  document.getElementById('costBody').innerHTML=costRows;
  document.getElementById('costCount').textContent=fmtInt(c.trades||0)+' trades (epoch)';

  const x=d.excursions||{};
  const excCards=[
    ['Avg MFE', '$'+fmt(x.avg_mfe), 'best $'+fmt(x.best_mfe), 'pos'],
    ['Avg MAE', '$'+fmt(x.avg_mae), 'worst $'+fmt(x.worst_mae), 'neg'],
    ['MFE / MAE', (x.mfe_mae_ratio?x.mfe_mae_ratio.toFixed(2):'—'), 'reward vs heat', ''],
    ['Avg ROI %', fmt(x.avg_return_pct)+'%', 'per invested notional', cls(x.avg_return_pct)],
    ['Avg Capture', ((x.avg_capture||0)*100).toFixed(1)+'%', 'net kept of MFE', cls(x.avg_capture)],
    ['Best ROI %', fmt(x.best_return_pct)+'%', 'single trade', 'pos'],
    ['Worst ROI %', fmt(x.worst_return_pct)+'%', 'single trade', 'neg'],
  ].map(([label,val,sub,k])=>`<div class="card"><div class="label">${esc(label)}</div>`+
    `<div class="val ${k}">${val}</div><div class="sub">${esc(sub)}</div></div>`).join('');
  document.getElementById('excCards').innerHTML=excCards;
  const excRows=(d.strategies||[]).map(s=>{
    const ratio=(s.avg_mae? (s.avg_mfe/s.avg_mae):0);
    return `<tr><td>${esc(s.name)}</td><td class="num">${s.trades}</td>`+
      `<td class="num pos">${fmt(s.avg_mfe)}</td><td class="num neg">${fmt(s.avg_mae)}</td>`+
      `<td class="num">${ratio?ratio.toFixed(2):'—'}</td>`+
      `<td class="num ${cls(s.avg_capture)}">${((s.avg_capture||0)*100).toFixed(1)}%</td>`+
      `<td class="num ${cls(s.avg_return_pct)}">${fmt(s.avg_return_pct)}%</td>`+
      `<td class="num">${fmt(s.avg_notional)}</td></tr>`;
  }).join('');
  document.getElementById('excBody').innerHTML=excRows||'<tr><td colspan="8" class="empty">No trades yet</td></tr>';
  document.getElementById('excCount').textContent=fmtInt(x.trades||0)+' trades (epoch)';

  const ps=(d.positions||[]).map(p=>`<tr>
    <td>${esc(p.symbol)}</td><td>${esc(p.strategy)}</td>
    <td><span class="badge ${lcBadge(p.state)}">${esc(p.state||'OPEN')}</span></td>
    <td>${kindBadge(p.kind, p.strategy)}${p.learning_eligible===false?' <span class="badge benched" title="already open at the learning reset; excluded from learning">pre-epoch</span>':''}</td>
    <td class="${p.side==='long'?'side-l':'side-s'}">${esc(p.side)}</td>
    <td class="num" title="original ${p.original_qty||p.qty} · filled ${p.filled_qty||p.qty}">${fmtInt(p.filled_qty||p.qty)}${p.entry_pending?' <span class="badge probation" title="entry remainder still resting">pending</span>':''}</td><td class="num">${fmt(p.notional)}</td>
    <td class="num">${(d.equity?(p.notional/d.equity):0).toFixed(2)}x</td>
    <td class="num" title="fill source: funding ${p.funding_source||'—'} · time ${p.timestamp_source||'—'}">${fmt(p.entry)}</td><td class="num">${fmt(p.mark)}</td>
    <td class="num">${fmt(p.stop)}</td><td class="num">${fmt(p.target)}</td>
    <td class="num ${cls(p.upl)}">${pnl(p.upl)}</td>
    <td class="num" title="initial risk from entry to stop · ${fmt(p.stop_distance_pct)}% stop distance · ${fmt(p.risk_pct_equity)}% of equity">$${fmt(p.initial_risk)}</td>
    <td class="num ${cls(p.roi_pct)}" title="UPL / current deployed notional · R = UPL / initial risk">${pnl(p.roi_pct)}% · ${p.r_now==null?'—':pnl(p.r_now)+'R'}</td>
    <td class="num" title="MFE / MAE in currency and % of deployed capital">$${fmt(p.mfe)} (${fmt(p.mfe_pct)}%) · $${fmt(p.mae)} (${fmt(p.mae_pct)}%)</td>
    <td class="num">${dur(p.hold_seconds)}</td>
    <td class="num" title="distance from mark to stop / target">${fmt(p.to_stop_pct)}% / ${fmt(p.to_target_pct)}%</td>
    <td class="reason" title="${esc(p.stop_order_id||p.stop_error||'')}">${p.exchange_stop?('armored @ '+fmt(p.stop_order_price)):(p.stop_error?'<span class="badge probation">error</span>':'—')}</td>
    <td class="reason">${esc(p.reason)}</td></tr>`).join('');
  document.getElementById('posBody').innerHTML=ps||'<tr><td colspan="20" class="empty">No open positions</td></tr>';
  document.getElementById('posCount').textContent=(d.positions||[]).length+' open · one position per symbol';
  const bf=document.getElementById('btnFlatten');
  if(bf) bf.disabled = !((d.positions||[]).length || d.trading);

  const pend=(d.pending_orders||[]).map(p=>{
    const trail=(p.lifecycle||[]).map(e=>esc(e.state)).join(' → ');
    return `<tr><td>${esc(p.symbol)}</td><td>${esc(p.strategy)}</td>`+
      `<td><span class="badge ${lcBadge(p.state)}">${esc(p.state)}</span></td>`+
      `<td class="reason">${esc(p.client_id||'')}</td><td class="num">${fmtInt(p.qty)}</td>`+
      `<td>${esc(p.venue||'paper')}</td><td class="reason">${esc(p.reason||'')}</td><td class="reason">${trail}</td></tr>`;
  }).join('');
  document.getElementById('pendingBody').innerHTML=pend||'<tr><td colspan="8" class="empty">No in-flight orders</td></tr>';
  document.getElementById('pendingCount').textContent=(d.pending_orders||[]).length+' in flight';

  const ss=(d.strategies||[]).map(s=>`<tr>
    <td>${strategyName(s.name)}</td>
    <td class="reason">${esc((s.endpoints||[]).join(', '))}</td>
    <td><span class="badge ${s.benched?'benched':s.state}">${s.benched?'benched':s.state}</span></td>
    <td>${s.weight}</td><td class="num" title="${s.tuned?'self-tuned from capture':'base'} · trail trigger ${s.trail_trigger_r}R / distance ${s.trail_distance_r}R (0 = off)">${s.atr_stop_mult}${s.tuned?'*':''}</td><td class="num">${s.open_positions||0}/${s.max_open||0}</td><td class="num">${s.trades}</td><td class="num">${s.days||0}/${s.required_days||0}</td><td class="num">${s.wins}</td>
    <td class="num">${(s.win_rate*100).toFixed(1)}%</td>
    <td class="num" title="net R per trade · ${s.r_trades||0} R-stamped trades · promotion basis ${esc(s.promotion_basis||'r')}">${s.avg_r==null?'—':fmt(s.avg_r)}R</td>
    <td class="num ${cls(s.avg_return_pct)}">${fmt(s.avg_return_pct)}%</td>
    <td class="num">${s.expectancy}</td><td class="num">${s.profit_factor==null?'∞':s.profit_factor}</td>
    <td class="num ${cls(s.gross_pnl)}">${pnl(s.gross_pnl)}</td>
    <td class="num neg">${fmt(s.total_cost)}</td>
    <td class="reason">${esc(s.reason)}${s.edge_state&&s.edge_state!=='UNPROVEN'?' · edge '+esc(s.edge_state):''}</td></tr>`).join('');
  document.getElementById('stratBody').innerHTML=ss;
  document.getElementById('stratCount').textContent=(d.strategies||[]).length+' strategies';

  const ts=(d.trades||[]).map(t=>`<tr>
    <td class="reason">${dt(t.closed_at)}</td>
    <td>${esc(t.strategy)}</td>
    <td>${kindBadge(t.kind, t.strategy)}${t.learning_eligible===0||t.learning_eligible===false?' <span class="badge benched" title="closed before the learning epoch; audit only">pre-epoch</span>':''}${t.verified===0?' <span class="badge disabled" title="incomplete record — excluded from learning">unverified</span>':''}</td>
    <td>${esc(t.symbol)}</td>
    <td class="${t.side==='long'?'side-l':'side-s'}">${esc(t.side)}</td>
    <td class="num">${fmtInt(t.qty)}</td><td class="num">${fmt(t.entry_price)}</td><td class="num">${fmt(t.exit_price)}</td><td class="num">${fmt(t.notional)}</td>
    ${costCells(t)}
    <td class="num ${cls(t.pnl)}">${pnl(t.pnl)}</td>${excursionCells(t)}<td class="num">${dur(t.holding_seconds)}</td><td>${reasonBadge(t.reason)}</td></tr>`).join('');
  document.getElementById('tradeBody').innerHTML=ts||'<tr><td colspan="20" class="empty">No closed trades yet</td></tr>';
  document.getElementById('tradeCount').textContent=(d.trades||[]).length+' recent';
}

function fillSelect(id, items, selected, placeholder){
  const el=document.getElementById(id);
  if(!el) return;
  const cur=selected||'';
  el.innerHTML='<option value="">'+esc(placeholder)+'</option>'+items.map(v=>`<option value="${esc(v)}"${v===cur?' selected':''}>${esc(v)}</option>`).join('');
}

async function loadTrades(reset){
  if(reset) tradeOffset=0;
  const p=new URLSearchParams({limit:tradeLimit,offset:tradeOffset});
  if(tradeFilters.strategy) p.set('strategy',tradeFilters.strategy);
  if(tradeFilters.reason) p.set('reason',tradeFilters.reason);
  if(tradeFilters.q) p.set('q',tradeFilters.q);
  let d={};
  try{ d=await (await fetch('/api/trades?'+p.toString())).json(); }catch(e){ return; }
  tradeTotal=d.total||0;
  fillSelect('otStrategy', d.strategies||[], tradeFilters.strategy, 'All strategies');
  fillSelect('otReason', d.reasons||[], tradeFilters.reason, 'All exits');
  const rows=(d.trades||[]).map(t=>`<tr>
    <td class="reason">${dt(t.closed_at)}</td>
    <td class="reason">${dt(t.opened_at)}</td>
    <td>${esc(t.strategy)}</td><td>${esc(t.symbol)}</td>
    <td class="${t.side==='long'?'side-l':'side-s'}">${esc(t.side)}</td>
    <td class="num">${fmtInt(t.qty)}</td><td class="num">${fmt(t.entry_price)}</td><td class="num">${fmt(t.exit_price)}</td><td class="num">${fmt(t.notional)}</td>
    ${costCells(t)}
    <td class="num ${cls(t.pnl)}">${pnl(t.pnl)}</td>${excursionCells(t)}<td class="num">${dur(t.holding_seconds)}</td><td>${reasonBadge(t.reason)}</td>
    <td><button class="btn" style="padding:2px 8px" onclick="showLife('${esc(t.client_id||'')}')">Life</button></td></tr>`).join('');
  document.getElementById('otBody').innerHTML=rows||'<tr><td colspan="21" class="empty">No trades match</td></tr>';
  document.getElementById('otCount').textContent=tradeTotal+' trades';
  const from=tradeTotal?tradeOffset+1:0, to=Math.min(tradeOffset+tradeLimit,tradeTotal);
  document.getElementById('otPage').textContent=from+'–'+to+' of '+tradeTotal;
  document.getElementById('otPrev').disabled=tradeOffset<=0;
  document.getElementById('otNext').disabled=to>=tradeTotal;
}

async function showLife(cid){
  const box=document.getElementById('lifeBox'); const cnt=document.getElementById('lifeCount');
  if(!cid){ box.innerHTML='<div class="empty">This trade has no client id recorded</div>'; return; }
  box.innerHTML='<div class="empty">Loading…</div>';
  let d={}; try{ d=await (await fetch('/api/lifecycle?client_id='+encodeURIComponent(cid))).json(); }catch(e){ box.innerHTML='<div class="empty">failed</div>'; return; }
  const ev=d.events||[];
  box.innerHTML='<div class="controls"><span class="logpath">'+esc(cid)+'</span></div>'+
    (ev.map(e=>`<div class="logline"><span class="lt">${esc(e.at||'')}</span> <span class="ll">${esc(e.state||'')}</span> <span class="lm">${esc(e.detail||'')}</span></div>`).join('')||'<div class="empty">no events recorded</div>');
  if(cnt) cnt.textContent=ev.length+' events';
}

async function loadExits(){
  let d={};
  try{ d=await (await fetch('/api/exits')).json(); }catch(e){ return; }
  const c=d.costs||{};
  const costCards=[
    ['Fees', c.fees], ['Execution (slip+spread)', c.execution_cost],
    ['Funding', c.funding], ['Total cost', c.total_cost],
  ].map(([label,val])=>`<div class="card"><div class="label">${esc(label)}</div>
    <div class="val neg">$${fmt(val)}</div>
    <div class="sub">${fmtInt(c.trades||0)} trades · avg $${fmt(c.trades?val/c.trades:0)}</div></div>`).join('');
  const cards=(d.summary||[]).map(s=>`<div class="card">
    <div class="label">${esc(s.reason)} exit</div>
    <div class="val ${cls(s.pnl)}">${pnl(s.pnl)}</div>
    <div class="sub">${s.trades} trades · ${(s.win_rate*100).toFixed(0)}% win · avg ${pnl(s.avg_pnl)}</div>
    <div class="sub">avg MFE $${fmt(s.avg_mfe)} · MAE $${fmt(s.avg_mae)} · capture ${((s.avg_capture||0)*100).toFixed(0)}%</div>
    <div class="sub">avg hold ${dur(s.avg_holding_seconds)}</div></div>`).join('');
  document.getElementById('exSummary').innerHTML=costCards+cards;
  const rows=(d.trades||[]).map(t=>`<tr>
    <td class="reason">${dt(t.closed_at)}</td>
    <td>${esc(t.symbol)}</td><td>${esc(t.strategy)}</td>
    <td class="${t.side==='long'?'side-l':'side-s'}">${esc(t.side)}</td>
    <td class="num">${fmt(t.entry_price)}</td><td class="num">${fmt(t.exit_price)}</td><td class="num">${fmt(t.notional)}</td>
    ${costCells(t)}
    <td class="num ${cls(t.pnl)}">${pnl(t.pnl)}</td>${excursionCells(t)}
    <td class="num reason">${dur(t.holding_seconds)}</td>
    <td>${reasonBadge(t.reason)}</td></tr>`).join('');
  document.getElementById('exBody').innerHTML=rows||'<tr><td colspan="18" class="empty">No exit events yet</td></tr>';
  document.getElementById('exCount').textContent=(d.trades||[]).length+' exits';
}

const pnlRow=(t)=>`<tr>
    <td class="reason">${dt(t.closed_at)}</td>
    <td>${esc(t.strategy)}</td><td>${esc(t.symbol)}</td>
    <td class="${t.side==='long'?'side-l':'side-s'}">${esc(t.side)}</td>
    <td class="num">${fmtInt(t.qty)}</td>
    <td class="num">${fmt(t.entry_price)}</td><td class="num">${fmt(t.exit_price)}</td>
    <td class="num">${fmt(t.notional)}</td>
    <td class="num ${cls(t.gross_pnl)}">${pnl(t.gross_pnl)}</td>
    <td class="num">${fmt(t.entry_fee)}</td><td class="num">${fmt(t.exit_fee)}</td>
    <td class="num">${fmt(t.slippage_cost)}</td><td class="num">${fmt(t.spread_cost)}</td>
    <td class="num ${cls(-t.funding)}">${fmt(t.funding)}</td>
    <td class="num ${cls(t.pnl)}">${pnl(t.pnl)}</td>
    <td class="num ${cls(t.return_pct)}">${fmt(t.return_pct)}%</td></tr>`;

async function loadPnL(){
  let d={};
  try{ d=await (await fetch('/api/pnl')).json(); }catch(e){ return; }
  const T=d.today||{}, O=d.old||{}, A=d.all||{}, L=d.lifetime||{};
  const S=d.since_reset||{};
  const cards=[
    ['Today Net PnL', '$'+pnl(T.net_pnl), fmtInt(T.trades)+' trades · '+((T.win_rate||0)*100).toFixed(1)+'% win · cash (incl. exploration)', cls(T.net_pnl)],
    ['Today Gross PnL', '$'+pnl(T.gross_pnl), 'before charges', cls(T.gross_pnl)],
    ['Today Total Charges', '$'+fmt(T.total_cost), 'fees $'+fmt(T.fees)+' · exec $'+fmt(T.execution_cost)+' · funding $'+fmt(T.funding), 'neg'],
    ['Since-Reset Net PnL', '$'+pnl(S.net_pnl), fmtInt(S.trades)+' cash trades since the learning reset · '+((S.trades?S.net_pnl/S.trades:0).toFixed(2))+' avg', cls(S.net_pnl)],
    ['Since-Reset Gross PnL', '$'+pnl(S.gross_pnl), 'before charges', cls(S.gross_pnl)],
    ['Since-Reset Charges', '$'+fmt(S.total_cost), 'model '+esc(d.execution_model||'—'), 'neg'],
    ['Lifetime Net PnL', '$'+pnl(L.net_pnl), 'all paper models (account truth)', cls(L.net_pnl)],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div>`+
    `<div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  document.getElementById('pnlCards').innerHTML=cards;
  document.getElementById('pnlDay').textContent='day '+esc(d.day)+' · local boundary '+esc((d.boundary||'').slice(11,16))+
    ' UTC · learning epoch '+(d.learning_epoch?esc(String(d.learning_epoch).slice(0,10)):'none');

  const cmp=[
    ['Gross PnL (pre-cost)', pnl(T.gross_pnl), pnl(S.gross_pnl), cls(T.gross_pnl), cls(S.gross_pnl)],
    ['Entry fees −', fmt(T.entry_fees), fmt(S.entry_fees), 'neg', 'neg'],
    ['Exit fees −', fmt(T.exit_fees), fmt(S.exit_fees), 'neg', 'neg'],
    ['Slippage −', fmt(T.slippage), fmt(S.slippage), 'neg', 'neg'],
    ['Spread −', fmt(T.spread), fmt(S.spread), 'neg', 'neg'],
    ['Funding ±', fmt(T.funding), fmt(S.funding), cls(-T.funding), cls(-S.funding)],
    ['Total charges −', fmt(T.total_cost), fmt(S.total_cost), 'neg', 'neg'],
    ['Net PnL (= gross − charges)', pnl(T.net_pnl), pnl(S.net_pnl), cls(T.net_pnl), cls(S.net_pnl)],
  ].map(([l,t,a,kt,ka])=>`<tr><td class="reason">${l}</td>`+
    `<td class="num ${kt}">${t}</td><td class="num ${ka}">${a}</td></tr>`).join('');
  document.getElementById('pnlCompare').innerHTML=cmp;

  const hd=`<tr><th>Closed</th><th>Strategy</th><th>Symbol</th><th>Side</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">Exit</th><th class="num">Invested</th><th class="num">Gross</th><th class="num">Entry Fee</th><th class="num">Exit Fee</th><th class="num">Slippage</th><th class="num">Spread</th><th class="num">Funding</th><th class="num">Net PnL</th><th class="num">ROI %</th></tr>`;
  ['pnlTodayWHead','pnlTodayLHead','pnlOldWHead','pnlOldLHead'].forEach(id=>document.getElementById(id).innerHTML=hd);
  const empty='<tr><td colspan="16" class="empty">No trades</td></tr>';
  document.getElementById('pnlTodayWBody').innerHTML=(T.winners||[]).map(pnlRow).join('')||empty;
  document.getElementById('pnlTodayLBody').innerHTML=(T.losers||[]).map(pnlRow).join('')||empty;
  document.getElementById('pnlOldWBody').innerHTML=(O.winners||[]).map(pnlRow).join('')||empty;
  document.getElementById('pnlOldLBody').innerHTML=(O.losers||[]).map(pnlRow).join('')||empty;
  document.getElementById('pnlTodayW').textContent=(T.wins||0)+' winning';
  document.getElementById('pnlTodayL').textContent=(T.losses||0)+' losing';
  document.getElementById('pnlOldW').textContent=(O.wins||0)+' winning';
  document.getElementById('pnlOldL').textContent=(O.losses||0)+' losing';
}

async function loadLearning(){
  let d={};
  try{ d=await (await fetch('/api/learning')).json(); }catch(e){ return; }
  const list=d.strategies||[];
  const rows=list.map(s=>{
    const need=s.min_sample_size||1;
    const needDays=s.required_days||1;
    const pct=Math.min(100,((s.learning_trades||0)/need)*100);
    const pctDays=Math.min(100,((s.learning_days||0)/needDays)*100);
    const ep=(s.endpoints||[]).join(', ');
    return `<tr>
      <td>${strategyName(s.name)}</td>
      <td class="reason">${esc(ep)} · ${esc(s.learning_regime)} · ${esc(s.evidence_model)}</td>
      <td><span class="badge ${s.benched?'benched':s.state}">${s.benched?'benched':s.state}</span></td>
      <td style="min-width:170px"><div class="bar"><div style="width:${pct}%;background:var(--amber)"></div></div>
        <div class="bar" style="margin-top:4px"><div style="width:${pctDays}%;background:var(--accent)"></div></div></td>
      <td class="num">${s.learning_trades||0}/${need}</td>
      <td class="num">${s.learning_days||0}/${needDays}</td>
      <td class="num">${s.wins}</td>
      <td class="num">${(s.win_rate*100).toFixed(1)}%</td>
      <td class="num" title="net R per trade · ${s.r_trades||0} R-stamped trades">${s.avg_r==null?'—':fmt(s.avg_r)}R</td>
      <td class="num ${cls(s.avg_return_pct)}">${fmt(s.avg_return_pct)}%</td>
      <td class="num ${cls(s.gross_pnl)}">${pnl(s.gross_pnl)}</td>
      <td class="reason">${esc(s.reason)}</td></tr>`;
  }).join('');
  document.getElementById('lnBody').innerHTML=rows||'<tr><td colspan="12" class="empty">No strategies are learning right now</td></tr>';
  document.getElementById('lnCount').textContent=list.length+' learning';
  document.getElementById('lnRegime').textContent=esc(d.regime||'—')+' · promotion basis '+(d.promotion_basis||'r');
  const bench=d.bench_strategies||[];
  document.getElementById('lnBench').textContent='Null-prior bench: '+(bench.length?bench.join(', '):'none — every non-baseline strategy may open new positions');
  const rs=d.regime_stats||{};
  const rrows=Object.keys(rs).sort().map(k=>{
    const [name,reg]=k.split('||');
    const v=rs[k];
    return `<tr><td>${esc(name)}</td><td><span class="badge learning">${esc(reg)}</span></td>`+
      `<td class="num">${v.trades||0}</td><td class="num">${v.consecutive_days||0}</td><td class="num">${v.wins||0}</td>`+
      `<td class="num">${((v.win_rate||0)*100).toFixed(1)}%</td>`+
      `<td class="num" title="${v.r_trades||0} R-stamped trades">${v.avg_r==null?'—':fmt(v.avg_r)}R</td>`+
      `<td class="num ${cls(v.avg_return_pct)}">${fmt(v.avg_return_pct)}%</td>`+
      `<td class="num ${cls(v.expectancy)}">${pnl(v.expectancy)}</td>`+
      `<td class="num ${v.profit_factor>1?'pos':(v.profit_factor<1?'neg':'')}">${v.profit_factor==null?'∞':Number(v.profit_factor).toFixed(2)}</td>`+
      `<td class="num ${cls(v.avg_capture)}">${((v.avg_capture||0)*100).toFixed(1)}%</td></tr>`;
  }).join('');
  document.getElementById('lnRegimeBody').innerHTML=rrows||'<tr><td colspan="11" class="empty">No regime-specific evidence yet</td></tr>';
  const ts=d.timeframe_stats||{};
  const tfw=d.timeframe_weights||{};
  const tkeys=Object.keys(ts).sort();
  const trows=tkeys.map(k=>{
    const [name,tf]=k.split('||');
    const v=ts[k];
    const mult=tfw[k];
    const throttled=mult!=null && mult<1;
    return `<tr><td>${strategyName(name)}</td><td><span class="badge learning">${esc(tf)}</span></td>`+
      `<td class="num">${v.trades||0}</td><td class="num">${v.consecutive_days||0}</td><td class="num">${v.wins||0}</td>`+
      `<td class="num">${((v.win_rate||0)*100).toFixed(1)}%</td>`+
      `<td class="num ${cls(v.expectancy)}">${pnl(v.expectancy)}</td>`+
      `<td class="num ${v.profit_factor>1?'pos':(v.profit_factor<1?'neg':'')}">${v.profit_factor==null?'∞':Number(v.profit_factor).toFixed(2)}</td>`+
      `<td class="num ${cls(v.avg_capture)}">${((v.avg_capture||0)*100).toFixed(1)}%</td>`+
      `<td>${throttled?'<span class="badge probation" title="throttled: this bar size is losing on its own sample">×'+mult+'</span>':'full'}</td></tr>`;
  }).join('');
  document.getElementById('lnTfBody').innerHTML=trows||'<tr><td colspan="10" class="empty">No timeframe-stamped evidence yet</td></tr>';
  document.getElementById('lnTfCount').textContent=tkeys.length+' buckets';
  document.getElementById('lnTfNote').textContent='Active bar sizes: '+((d.timeframes||[]).join(', ')||'—')+'. A losing bar size is throttled toward exploration weight; the strategy-level gate still promotes or demotes.';
}

async function loadDecisions(){
  let d={};
  try{ d=await (await fetch('/api/decisions')).json(); }catch(e){ return; }
  const list=d.strategies||[];
  const rows=list.map(s=>`<tr>
    <td>${strategyName(s.name)}</td>
    <td class="reason">${esc((s.endpoints||[]).join(', '))}</td>
    <td><span class="badge ${s.benched?'benched':s.state}">${s.benched?'benched':s.state}</span></td>
    <td>${s.weight}</td><td class="num" title="${s.tuned?'self-tuned from capture':'base'} · trail trigger ${s.trail_trigger_r}R / distance ${s.trail_distance_r}R (0 = off)">${s.atr_stop_mult}${s.tuned?'*':''}</td><td class="num">${s.open_positions||0}/${s.max_open||0}</td><td class="num">${s.trades}</td><td class="num">${s.days||0}/${s.required_days||0}</td>
    <td class="num">${(s.win_rate*100).toFixed(1)}%</td>
    <td class="num" title="net R per trade · ${s.r_trades||0} R-stamped trades · promotion basis ${esc(s.promotion_basis||'r')}">${s.avg_r==null?'—':fmt(s.avg_r)}R</td>
    <td class="num ${cls(s.avg_return_pct)}">${fmt(s.avg_return_pct)}%</td>
    <td class="num">${s.expectancy}</td><td class="num">${s.profit_factor==null?'∞':s.profit_factor}</td>
    <td class="num ${cls(s.gross_pnl)}">${pnl(s.gross_pnl)}</td>
    <td class="num neg">${fmt(s.total_cost)}</td>
    <td class="reason">${esc(s.reason)}${s.edge_state?' · edge '+esc(s.edge_state):''}</td></tr>`).join('');
  document.getElementById('dcBody').innerHTML=rows||'<tr><td colspan="16" class="empty">No strategies</td></tr>';
  document.getElementById('dcCount').textContent=list.length+' decisions · state for current regime: '+esc(d.regime||'—');
}

const EDGE_BADGE={EDGE:'active',VALIDATING:'learning',PROMISING:'probation',UNPROVEN:'learning',DEGRADED:'benched',REJECTED:'disabled'};
function edgeBadge(s){return '<span class="badge '+(EDGE_BADGE[s]||'learning')+'" title="research evidence state from forward outcomes (distinct from a trade\'s kind)">'+esc(s||'—')+'</span>';}
let candLoaded=false;
async function loadCandidates(){
  const resolved=document.getElementById('candResolved').value;
  const strategy=document.getElementById('candStrategy').value;
  const p=new URLSearchParams({resolved:resolved, limit:'200'});
  if(strategy) p.set('strategy',strategy);
  let d={}; try{ d=await (await fetch('/api/candidates?'+p.toString())).json(); }catch(e){ return; }
  if(!candLoaded){ fillSelect('candStrategy', d.strategies||[], strategy, 'All strategies'); candLoaded=true; }
  const sm=d.summary||{};
  document.getElementById('candCount').textContent=fmtInt((d.rows||[]).length)+' shown · '+
    fmtInt(sm.resolved||0)+'/'+fmtInt(sm.candidates||0)+' resolved · '+fmtInt(sm.accepted||0)+' taken';
  const pc=(v)=>v==null?'—':(Number(v)*100).toFixed(3)+'%';
  document.getElementById('candBody').innerHTML=(d.rows||[]).map(r=>{
    const st=r.resolution_status||(r.resolved?'resolved':'pending');
    const stc=st==='resolved'?'active':((st==='legacy'||st==='unsupported')?'disabled':'learning');
    return `<tr>
      <td class="reason">${dt(r.at)}</td><td>${esc(r.strategy)}</td><td>${esc(r.symbol)}</td>
      <td class="${r.side==='long'?'side-l':'side-s'}">${esc(r.side)}</td>
      <td>${kindBadge(r.kind, r.strategy)}</td>
      <td class="num">${fmt(r.entry_ref)}</td><td class="num">${fmt(r.stop_price)}</td><td class="num">${fmt(r.target_price)}</td>
      <td class="num ${cls(r.hyp_net)}">${pc(r.hyp_net)}</td>
      <td class="num ${cls(r.fwd_1h)}">${pc(r.fwd_1h)}</td><td class="num ${cls(r.fwd_4h)}">${pc(r.fwd_4h)}</td>
      <td class="num pos">${pc(r.mfe_pct)}</td><td class="num neg">${pc(r.mae_pct)}</td>
      <td class="num">${r.rel_rank==null?'—':Number(r.rel_rank).toFixed(2)}</td>
      <td class="num">${r.trend_sign==null?'—':Math.round(r.trend_sign)}</td>
      <td class="num">${r.funding_z==null?'—':Number(r.funding_z).toFixed(2)}</td>
      <td class="num">${r.ob_imbalance==null?'—':Number(r.ob_imbalance).toFixed(2)}</td>
      <td class="num">${r.families_aligned||0}/${r.families_present||0}</td>
      <td><span class="badge ${stc}">${esc(st)}</span></td></tr>`;
  }).join('')||'<tr><td colspan="19" class="empty">No candidates recorded yet</td></tr>';
}
async function loadEdges(){
  let d={};
  try{ d=await (await fetch('/api/edges')).json(); }catch(e){ return; }
  const list=d.strategies||[];
  const sm=d.summary||{};
  const counts={};
  list.forEach(s=>{counts[s.state]=(counts[s.state]||0)+1;});
  document.getElementById('egMeta').textContent='model '+esc(d.execution_model||'—')+' · min sample '+fmtInt(d.min_sample||0)+' resolutions over '+fmtInt(d.min_days||0)+' active days · regime '+esc(d.regime||'—')+' · newest scored '+dt(sm.newest_resolved_at)+' · forward outcomes at 15m/30m/1h/4h after costs, independent of acceptance';
  const cards=[
    ['Candidates recorded',fmtInt(sm.candidates||0),'taken + rejected', ''],
    ['Forward scored',fmtInt(sm.scored||0),'horizon outcomes measured', (sm.scored?'pos':'')],
    ['Expired unscored',fmtInt(sm.expired||0),'past lookup window, excluded from edge stats', (sm.expired?'warn':'')],
    ['Pending resolution',fmtInt(sm.pending||0),'oldest '+dt(sm.oldest_pending_at), (sm.pending?'warn':'')],
    ['Legacy (no model)',fmtInt(sm.legacy||0),'old rows excluded from this model',(sm.legacy?'warn':'')],
    ['Accepted',fmtInt(sm.accepted||0),'became trades',''],
    ['Validated edge',fmtInt(counts.EDGE||0),'survives OOS + costs',(counts.EDGE?'pos':'')],
    ['Promising',fmtInt(counts.PROMISING||0),'forward-positive, unconfirmed',''],
    ['Rejected',fmtInt(counts.REJECTED||0),'adequate sample, no edge',''],
  ].map(([l,v,sub,k])=>`<div class="card"><div class="label">${esc(l)}</div><div class="val ${k}">${v}</div><div class="sub">${esc(sub)}</div></div>`).join('');
  document.getElementById('egCards').innerHTML=cards;
  document.getElementById('egCount').textContent=list.length+' strategies · '+(counts.EDGE||0)+' edge';
  document.getElementById('egBody').innerHTML=list.map(s=>`<tr>
    <td>${esc(s.strategy)}</td>
    <td class="reason">${esc(s.family||'')}</td>
    <td>${edgeBadge(s.state)}</td>
    <td class="num">${s.multiplier==null?'—':s.multiplier}</td>
    <td class="num">${fmtInt(s.samples||0)}</td>
    <td class="num">${fmtInt(s.active_days||0)}</td>
    <td class="num ${cls(s.expectancy)}">${pnl((s.expectancy||0)*100)}%</td>
    <td class="num ${s.profit_factor>1?'pos':(s.profit_factor<1?'neg':'')}">${s.profit_factor==null?'∞':s.profit_factor}</td>
    <td class="num">${((s.win_rate||0)*100).toFixed(1)}%</td>
    <td class="num neg">${((s.max_drawdown||0)*100).toFixed(1)}%</td>
    <td class="num ${cls(s.oos_expectancy)}">${pnl((s.oos_expectancy||0)*100)}%</td>
    <td class="num">${s.stability==null?'—':((s.stability||0)*100).toFixed(0)+'%'}</td>
    <td class="num pos">${fmt((s.avg_mfe||0)*100)}%</td>
    <td class="num neg">${fmt((s.avg_mae||0)*100)}%</td>
    <td class="num neg">${fmt((s.avg_cost||0)*100)}%</td>
    <td class="reason" title="adequate:${s.data_adequate} · disposition:${esc(s.disposition||'')} · oos_n:${fmtInt(s.oos_samples||0)} · realized_exp:${s.realized_expectancy==null?'—':(s.realized_expectancy*100).toFixed(3)+'% ('+pnl(s.realized_expectancy_usd)+'/trade)'} · stressed_exp:${s.stressed_expectancy==null?'—':(s.stressed_expectancy*100).toFixed(3)+'%'}">${esc(s.reason||'')}</td></tr>`).join('')
    ||'<tr><td colspan="16" class="empty">No strategies</td></tr>';
  const cond=d.conditional||[];
  document.getElementById('egCondBody').innerHTML=cond.map(c=>`<tr>
    <td>${esc(c.dimension)}</td><td>${esc(c.bucket)}</td>
    <td class="num">${fmtInt(c.n)}</td>
    <td class="num ${cls(c.expectancy)}">${pnl((c.expectancy||0)*100)}%</td>
    <td class="num ${c.profit_factor>1?'pos':(c.profit_factor<1?'neg':'')}">${c.profit_factor==null?'∞':c.profit_factor}</td>
    <td class="num">${((c.win_rate||0)*100).toFixed(1)}%</td>
    <td class="num">${fmtInt(c.active_days||0)}</td>
    <td class="num neg">${((c.max_drawdown||0)*100).toFixed(1)}%</td>
    <td class="num neg">${fmt((c.avg_cost||0)*100)}%</td></tr>`).join('')
    ||'<tr><td colspan="9" class="empty">No context bucket has an adequate sample yet</td></tr>';
  document.getElementById('egCondCount').textContent=cond.length+' buckets';
  const fam=d.family_lift||[];
  document.getElementById('egFamBody').innerHTML=fam.map(f=>`<tr>
    <td>${esc(f.label||f.family)}</td>
    <td class="num">${fmtInt(f.aligned_n)}</td>
    <td class="num ${cls(f.aligned_expectancy)}">${pnl((f.aligned_expectancy||0)*100)}%</td>
    <td class="num">${fmtInt(f.unaligned_n)}</td>
    <td class="num ${cls(f.unaligned_expectancy)}">${pnl((f.unaligned_expectancy||0)*100)}%</td>
    <td class="num ${cls(f.lift)}">${pnl((f.lift||0)*100)}%</td></tr>`).join('')
    ||'<tr><td colspan="6" class="empty">Not enough aligned/unaligned samples per family yet</td></tr>';
  document.getElementById('egFamCount').textContent=fam.length+' families with evidence';
  const hist=d.history||[];
  document.getElementById('egHistBody').innerHTML=hist.map(h=>`<tr>
    <td class="reason">${dt(h.at)}</td><td>${esc(h.strategy)}</td>
    <td>${edgeBadge(h.prior_state||'—')}</td><td>${edgeBadge(h.state)}</td>
    <td class="num">${h.multiplier==null?'—':Number(h.multiplier).toFixed(2)}</td>
    <td class="num">${fmtInt(h.samples||0)}</td>
    <td class="num ${cls(h.expectancy)}">${pnl((h.expectancy||0)*100)}%</td>
    <td class="num">${h.profit_factor==null?'—':h.profit_factor}</td>
    <td class="num neg">${((h.drawdown||0)*100).toFixed(1)}%</td>
    <td class="num ${cls(h.oos_expectancy)}">${pnl((h.oos_expectancy||0)*100)}%</td>
    <td class="reason">${esc(h.reason||'')}</td></tr>`).join('')
    ||'<tr><td colspan="11" class="empty">No state transitions recorded yet</td></tr>';
  document.getElementById('egHistCount').textContent=hist.length+' transitions';
  loadCandidates();
}

const FUNNEL_MEANING={
  universe:'Liquid perpetuals discovered', valid_data:'Symbols with usable candles',
  strategy_evaluations:'Strategy x symbol x timeframe generate() calls',
  signals:'Real strategy signals produced', no_signal:'Evaluated, no signal',
  evaluation_error:'Strategy generate() raised — see logs',
  regime_rejected:'Suppressed outside its regime', cooldown_rejected:'Signal blocked by re-entry cooldown',
  cost_rejected:'Stop too tight vs round-trip cost', risk_rejected:'Per-trade risk/position cap',
  edge_cost_rejected:'Strategy edge does not clear its cost multiple',
  edge_cost_probe:'Strategy edge gate re-probing at the exploration weight',
  go_live_blocked:'Live entries blocked by the go-live evidence gate',
  preflight_rejected:'Live readiness gate blocked the entry',
  symbol_conflict:'Signal on a symbol already held', not_selected:'Lost symbol selection to another strategy',
  capacity_rejected:'Book capacity / leverage full',
  duplicate_rejected:'Pending order already on the symbol', exploration_rejected:'Exploration disabled on live',
  eligible:'Cleared every filter, ready to trade', intents:'Durable INTENT rows written',
  submitted:'Sent to broker', acknowledged:'Broker accepted the order',
  filled:'Confirmed fill', rejected:'Broker rejected', submission_uncertain:'Submission outcome unknown — reconciling',
  unknown_pending:'Awaiting reconciliation',
  closed:'Position exited and archived'};
async function loadFunnel(){
  let d={};
  try{ d=await (await fetch('/api/funnel')).json(); }catch(e){ return; }
  const cur=d.current||{}, life=d.lifetime||{};
  const order=['universe_raw','universe_operational','universe_above_turnover','universe','valid_data','strategy_evaluations','signals','eligible','intents','submitted','acknowledged','filled','closed',
    'no_signal','evaluation_error','regime_rejected','cooldown_rejected','cost_rejected','edge_cost_rejected','go_live_blocked','risk_rejected','preflight_rejected','symbol_conflict','not_selected','capacity_rejected','duplicate_rejected','exploration_rejected','rejected','submission_uncertain','unknown_pending'];
  const rows=order.map(k=>`<tr><td>${esc(k.replace(/_/g,' '))}</td>`+
    `<td class="num">${fmtInt(cur[k]||0)}</td><td class="num">${fmtInt(life[k]||0)}</td>`+
    `<td class="reason">${esc(FUNNEL_MEANING[k]||'')}</td></tr>`).join('');
  document.getElementById('fnBody').innerHTML=rows||'<tr><td colspan="4" class="empty">No scans yet</td></tr>';
  document.getElementById('fnCount').textContent='latest '+(d.recent||[]).length+' scans stored';
  const cards=[
    ['Universe',fmtInt(cur.universe||0),'liquid symbols',''],
    ['Signals',fmtInt(cur.signals||0),'strategy signals this scan',''],
    ['Eligible',fmtInt(cur.eligible||0),'cleared all filters','pos'],
    ['Intents',fmtInt(cur.intents||0),'orders attempted',''],
    ['Filled',fmtInt(cur.filled||0),'confirmed fills','pos'],
    ['Closed',fmtInt(cur.closed||0),'exits archived',''],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div><div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  document.getElementById('fnCards').innerHTML=cards;
}
async function loadRejections(){
  let d={};
  try{ d=await (await fetch('/api/rejections')).json(); }catch(e){ return; }
  const reasons=d.reasons||{};
  document.getElementById('rjReasonBody').innerHTML=Object.keys(reasons).map(k=>
    `<tr><td>${esc(k.replace(/_/g,' '))}</td><td class="num">${fmtInt(reasons[k])}</td></tr>`).join('')
    ||'<tr><td colspan="2" class="empty">No rejections recorded</td></tr>';
  document.getElementById('rjReasons').textContent=Object.values(reasons).reduce((a,b)=>a+b,0)+' recorded';
  const rows=(d.rows||[]).map(r=>`<tr>
    <td class="reason">${dt(r.at)}</td><td>${esc(r.strategy||'')}</td><td>${esc(r.symbol||'')}</td>
    <td class="${r.side==='long'?'side-l':'side-s'}">${esc(r.side||'')}</td>
    <td class="num">${fmt(r.entry_ref)}</td><td class="num">${fmt(r.stop_price)}</td><td class="num">${fmt(r.target_price)}</td>
    <td class="num">${fmtInt(r.qty||0)}</td><td class="num">${fmt(r.notional||0)}</td>
    <td class="reason">${esc(r.regime||'')}</td><td>${esc((r.reason||'').replace(/_/g,' '))}</td>
    <td class="reason">${esc(r.detail||'')}</td></tr>`).join('');
  document.getElementById('rjBody').innerHTML=rows||'<tr><td colspan="12" class="empty">No rejected signals recorded</td></tr>';
}
let mkLoaded=false;
async function loadMaker(){
  const cards=document.getElementById('mkCards');
  cards.innerHTML='<div class="card"><div class="label">Measuring…</div><div class="val">…</div></div>';
  let d={};
  try{ d=await (await fetch('/api/maker')).json(); }catch(e){ cards.innerHTML=''; return; }
  if(!d.ok){ cards.innerHTML=`<div class="card"><div class="label">Maker evidence</div><div class="val neg">unavailable</div><div class="sub">${esc(d.error||'')}</div></div>`; return; }
  const cal=d.calibration||{};
  const mo=(cal.markout&&cal.markout.ok)?cal.adverse_selection_bps:null;
  cards.innerHTML=[
    ['Passive buy fill %',((d.buy_fill_prob||0)*100).toFixed(1)+'%','quotes traded through within 3 bars',''],
    ['Passive sell fill %',((d.sell_fill_prob||0)*100).toFixed(1)+'%','quotes traded through within 3 bars',''],
    ['Run-past (3-bar)',fmt(d.run_past_bps)+' bps','avg excursion through the quote - NOT adverse selection',''],
    ['Adverse selection', mo==null?'-':fmt(mo)+' bps', mo==null?'no markout yet (measuring)':'markout: avg move against a filled quote', mo==null?'warn':''],
    ['Snapshots',fmtInt(d.snapshots||0),(d.resolution||'')+' archive window',''],
    ['Measured vs prior', ((d.buy_fill_prob||0)*100).toFixed(1)+'% vs '+((((d.configured||{}).fill_prob)||0)*100).toFixed(0)+'%',
      'measured passive-buy fill vs configured maker_fill_prob — fills still use the prior','warn'],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div><div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('')
   +`<div class="card" style="grid-column:1/-1"><div class="label">Note</div><div class="sub">${esc(d.note||'')}</div></div>`;
  if(Object.keys(cal).length){
    const cf=(cal.fill_prob||0)*100, pri=((cal.configured_fill_prob)||0)*100;
    cards.innerHTML+=`<div class="card" style="grid-column:1/-1"><div class="label">Calibration used by the maker book</div>`+
      `<div class="val ${cal.ok?'pos':'warn'}">${cf.toFixed(1)}% fill · ${fmt(cal.adverse_selection_bps||0)} bps adverse</div>`+
      `<div class="sub">source ${esc(cal.source||'')} (adverse: ${esc(cal.adverse_selection_source||'')}) · configured prior ${pri.toFixed(0)}% / ${fmt(cal.configured_adverse_selection_bps||0)} bps</div></div>`;
  }
  mkLoaded=true;
  document.getElementById('mkCount').textContent=fmtInt(d.snapshots||0)+' snapshots · '+(Object.keys(d.symbols||{}).length)+' symbols';
}

let btPoll=null;
function btRow(s,takerNet){
  const pf=s.profit_factor==null||s.profit_factor===Infinity?'∞':Number(s.profit_factor).toFixed(2);
  const oosPf=s.oos_profit_factor==null?'—':Number(s.oos_profit_factor).toFixed(2);
  const r=s.reasons||{};
  const mix=`stop ${r.stop||0} · trail ${r.trail||0} · target ${r.target||0} · time ${r.time||0}`;
  const tfm=s.timeframes?Object.entries(s.timeframes).filter(([,v])=>v.trades>0).map(([tf,v])=>esc(tf)+' '+v.trades).join(' · '):'';
  const wl=s.win_loss_ratio==null?'—':Number(s.win_loss_ratio).toFixed(2);
  return `<tr><td>${esc(s.name)}</td><td class="num">${fmtInt(s.trades)}</td>`+
    `<td class="num">${(s.win_rate*100).toFixed(1)}%</td>`+
    `<td class="num ${cls(s.expectancy)}">${fmt(s.expectancy)}</td>`+
    `<td class="num ${s.profit_factor>1?'pos':(s.profit_factor<1?'neg':'')}">${pf}</td>`+
    `<td class="num ${s.oos_expectancy==null?'':cls(s.oos_expectancy)}">${s.oos_expectancy==null?'—':fmt(s.oos_expectancy)}</td>`+
    `<td class="num ${s.oos_profit_factor==null?'':(s.oos_profit_factor>1?'pos':(s.oos_profit_factor<1?'neg':''))}">${oosPf}</td>`+
    `<td class="num ${cls(s.avg_capture)}">${(s.avg_capture*100).toFixed(1)}%</td>`+
    `<td class="num pos">${fmt(s.avg_mfe)}</td><td class="num neg">${fmt(s.avg_mae)}</td>`+
    `<td class="reason">${tfm||'—'}</td>`+
    `<td class="reason">${mix}</td>`+
    `<td class="num ${(s.win_loss_ratio||0)>=1?'pos':'neg'}">${wl}</td>`+
    `<td class="num ${cls(s.gross_pnl)}">${fmt(s.gross_pnl)}</td>`+
    `<td class="num ${cls(s.net_pnl)}">${fmt(s.net_pnl)}</td>`+
    `<td class="num ${takerNet==null?'':cls(takerNet)}">${takerNet==null?'—':fmt(takerNet)}</td></tr>`;
}
function renderBacktest(d){
  const bt=d.backtest;
  const st=document.getElementById('btStatus');
  const btn=document.getElementById('btnBacktest');
  if(d.running){
    st.textContent='running…';
    btn.disabled=true;
  }else{
    st.textContent=bt?('as of '+dt(bt.at)):'no run yet';
    btn.disabled=false;
  }
  if(!bt){
    document.getElementById('btMeta').textContent='No backtest run yet — click "Run Backtest" to replay recent history.';
    document.getElementById('btCards').innerHTML='';
    document.getElementById('btBody').innerHTML='<tr><td colspan="16" class="empty">No backtest yet</td></tr>';
    document.getElementById('btCount').textContent='';
    document.getElementById('btRegimeBody').innerHTML='<tr><td colspan="5" class="empty">No backtest yet</td></tr>';
    document.getElementById('btRegimeNote').textContent='';
    renderWalkForward(null);
    return;
  }
  document.getElementById('btMeta').textContent=fmtInt(bt.symbols)+' symbols · '+bt.days+'d window · '+bt.resolution+' bars · ref '+esc(bt.regime_ref);
  const strats=bt.strategies||{};
  const taker=bt.taker||{};
  const cc=bt.cost_compare||{};
  const order=Object.entries(strats).sort((a,b)=>b[1].net_pnl-a[1].net_pnl);
  const total=order.reduce((a,[,s])=>a+s.trades,0);
  const cards=[
    ['Symbols', fmtInt(bt.symbols), 'universe size', ''],
    ['Window', bt.days+'d', bt.resolution+' bars', ''],
    ['Synthetic trades', fmtInt(total), 'across all strategies', ''],
    ['Best net', order.length?('$'+fmt(order[0][1].net_pnl)):'—', order.length?esc(order[0][0]):'', 'pos'],
    ['Net (taker)', cc.taker_net==null?'—':('$'+fmt(cc.taker_net)),
     cc.maker_net==null?'realistic fills':'maker $'+fmt(cc.maker_net)+' is optimistic', cls(cc.taker_net)],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div><div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  document.getElementById('btCards').innerHTML=cards;
  document.getElementById('btBody').innerHTML=order.map(([name,s])=>btRow({name,...s}, taker[name]?taker[name].net_pnl:null)).join('')||'<tr><td colspan="16" class="empty">No trades</td></tr>';
  document.getElementById('btCount').textContent=Object.keys(strats).length+' strategies';
  const regs=bt.regimes||{};
  const regRows=[];
  for(const reg of Object.keys(regs)){
    for(const [name,s] of Object.entries(regs[reg])){
      if(!s.trades) continue;
      const pf=s.profit_factor==null||s.profit_factor===Infinity?'∞':Number(s.profit_factor).toFixed(2);
      regRows.push(`<tr><td><span class="badge ${esc(reg)}">${esc(reg)}</span></td><td>${esc(name)}</td>`+
        `<td class="num">${fmtInt(s.trades)}</td><td class="num">${(s.win_rate*100).toFixed(1)}%</td>`+
        `<td class="num ${s.profit_factor>1?'pos':(s.profit_factor<1?'neg':'')}">${pf}</td>`+
        `<td class="num ${cls(s.expectancy)}">${fmt(s.expectancy)}</td></tr>`);
    }
  }
  document.getElementById('btRegimeBody').innerHTML=regRows.join('')||'<tr><td colspan="5" class="empty">No per-regime trades</td></tr>';
  document.getElementById('btRegimeNote').textContent='trend · mean_reversion · neutral';
  renderWalkForward(bt.walk_forward);
}
function renderWalkForward(w){
  const head=document.getElementById('wfoHead');
  const body=document.getElementById('wfoBody');
  if(!w){
    head.innerHTML='';
    body.innerHTML='<tr><td class="empty">No walk-forward run yet</td></tr>';
    document.getElementById('wfoCount').textContent='';
    return;
  }
  const folds=w.folds||0;
  let h='<tr><th>Strategy</th><th class="num">Trades</th><th class="num">Exp</th><th class="num">PF</th>';
  for(let i=0;i<folds;i++) h+='<th class="num">F'+(i+1)+' exp</th>';
  h+='<th class="num">Consistency</th><th class="num">Null exp</th><th class="num">Null best</th><th>Beats null?</th><th class="num" title="Deflated Sharpe: probability the Sharpe is real after correcting for how many strategies were tried">DSR</th></tr>';
  head.innerHTML=h;
  const strats=w.strategies||{};
  const names=Object.keys(strats).sort((a,b)=>strats[b].expectancy-strats[a].expectancy);
  body.innerHTML=names.map(n=>{
    const s=strats[n];
    const pf=s.profit_factor==null?'∞':Number(s.profit_factor).toFixed(2);
    let cells='';
    for(let i=0;i<folds;i++){
      const f=(s.per_fold||[])[i]||{};
      cells+='<td class="num '+cls(f.expectancy)+'" title="'+fmtInt(f.trades)+' trades">'+(f.trades?fmt(f.expectancy):'—')+'</td>';
    }
    const bn=s.beats_null;
    const badge=bn==null?'—':('<span class="badge '+(bn?'active':'benched')+'">'+(bn?'YES':'no')+'</span>');
    return '<tr><td>'+esc(n)+'</td><td class="num">'+fmtInt(s.trades)+'</td>'+
      '<td class="num '+cls(s.expectancy)+'">'+fmt(s.expectancy)+'</td>'+
      '<td class="num '+(s.profit_factor>1?'pos':(s.profit_factor<1?'neg':''))+'">'+pf+'</td>'+
      cells+
      '<td class="num">'+((s.fold_consistency||0)*100).toFixed(0)+'% ('+(s.active_folds||0)+'/'+folds+')</td>'+
      '<td class="num">'+(s.null_expectancy==null?'—':fmt(s.null_expectancy))+'</td>'+
      '<td class="num">'+(s.null_best==null?'—':fmt(s.null_best))+'</td>'+
      '<td>'+badge+'</td>'+
      '<td class="num '+((s.multiple_testing&&s.multiple_testing.deflated_sharpe>=0.95)?'pos':(s.multiple_testing&&s.multiple_testing.deflated_sharpe<0.5?'neg':''))+'">'+
      (s.multiple_testing?Number(s.multiple_testing.deflated_sharpe).toFixed(2):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="99" class="empty">No strategies</td></tr>';
  const mt=w.multiple_testing||{};
  document.getElementById('wfoCount').textContent=folds+' folds · '+(w.days||'?')+'d '+esc(w.resolution||'')+' · '+esc(w.fill_mode||'')+' fills · '+fmtInt(w.null_seeds||0)+' null seed(s)'+
    (mt.n_trials?(' · '+fmtInt(mt.n_trials)+' trials, best DSR '+(mt.best_deflated_sharpe==null?'—':Number(mt.best_deflated_sharpe).toFixed(2))):'');
}

let wfPoll=null;
function renderWalkForwardTab(d){
  const w=d.walk_forward;
  const st=document.getElementById('wfStatus');
  const btn=document.getElementById('btnWfo');
  if(d.running){ st.textContent='running…'; btn.disabled=true; }
  else { st.textContent=w?('as of '+dt(w.at)):'no run yet'; btn.disabled=false; }
  if(!w){
    document.getElementById('wfMeta').textContent='No walk-forward run yet — click "Run Walk-Forward" (real history, folds + null control).';
    document.getElementById('wfCards').innerHTML='';
    for(const id of ['wfRankBody','wfFoldBody','wfNullBody']) document.getElementById(id).innerHTML='<tr><td class="empty">No walk-forward yet</td></tr>';
    for(const id of ['wfRankHead','wfFoldHead','wfNullHead']) document.getElementById(id).innerHTML='';
    document.getElementById('wfRankCount').textContent='';
    document.getElementById('wfFoldCount').textContent='';
    document.getElementById('wfNullCount').textContent='';
    return;
  }
  document.getElementById('wfMeta').textContent=fmtInt(w.symbols)+' symbols · '+w.days+'d window · '+w.resolution+' bars · '+w.folds+' folds · '+esc(w.fill_mode||'')+' fills · '+fmtInt(w.null_seeds||0)+' null seed(s)';
  const strats=w.strategies||{};
  const names=Object.keys(strats);
  const ranked=names.slice().sort((a,b)=>strats[b].expectancy-strats[a].expectancy);
  const beat=names.filter(n=>strats[n].beats_null).length;
  const positive=names.filter(n=>strats[n].expectancy>0).length;
  const best=ranked.length?ranked[0]:null;
  document.getElementById('wfCards').innerHTML=[
    ['Symbols', fmtInt(w.symbols), 'universe in this run', ''],
    ['Window', w.days+'d', w.resolution+' bars · '+w.folds+' folds', ''],
    ['Positive strategies', fmtInt(positive)+'/'+fmtInt(names.length), 'pooled expectancy > 0', positive?'pos':'neg'],
    ['Beat random null', fmtInt(beat)+'/'+fmtInt(names.length), 'pooled > best coin-flip draw', beat?'pos':'neg'],
    ['Best', best?esc(best):'—', best?('exp '+fmt(strats[best].expectancy)):'', 'pos'],
  ].map(([l,v,s,k])=>`<div class="card"><div class="label">${esc(l)}</div><div class="val ${k}">${v}</div><div class="sub">${esc(s)}</div></div>`).join('');
  document.getElementById('wfRankCount').textContent=names.length+' strategies';
  document.getElementById('wfRankHead').innerHTML='<tr><th>Strategy</th><th class="num">Trades</th><th class="num">Exp</th><th class="num">PF</th><th class="num">Win %</th><th class="num">Consistency</th><th class="num">Null exp</th><th class="num">Null best</th><th>Beats null?</th></tr>';
  document.getElementById('wfRankBody').innerHTML=ranked.map(n=>{
    const s=strats[n];
    const bn=s.beats_null;
    const badge=bn==null?'—':('<span class="badge '+(bn?'active':'benched')+'">'+(bn?'YES':'no')+'</span>');
    return '<tr><td>'+esc(n)+'</td><td class="num">'+fmtInt(s.trades)+'</td>'+
      '<td class="num '+cls(s.expectancy)+'">'+fmt(s.expectancy)+'</td>'+
      '<td class="num '+(s.profit_factor>1?'pos':(s.profit_factor<1?'neg':''))+'">'+(s.profit_factor==null?'∞':Number(s.profit_factor).toFixed(2))+'</td>'+
      '<td class="num">'+((s.win_rate||0)*100).toFixed(1)+'%</td>'+
      '<td class="num">'+((s.fold_consistency||0)*100).toFixed(0)+'% ('+(s.active_folds||0)+'/'+(w.folds||0)+')</td>'+
      '<td class="num">'+(s.null_expectancy==null?'—':fmt(s.null_expectancy))+'</td>'+
      '<td class="num">'+(s.null_best==null?'—':fmt(s.null_best))+'</td><td>'+badge+'</td></tr>';
  }).join('')||'<tr><td colspan="9" class="empty">No strategies</td></tr>';
  document.getElementById('wfFoldCount').textContent=(w.folds||0)+' folds';
  let fh='<tr><th>Strategy</th>';
  for(let i=0;i<(w.folds||0);i++) fh+='<th class="num">Fold '+(i+1)+'</th>';
  fh+='<th class="num">All</th></tr>';
  document.getElementById('wfFoldHead').innerHTML=fh;
  document.getElementById('wfFoldBody').innerHTML=ranked.map(n=>{
    const s=strats[n];
    let cells='';
    for(let i=0;i<(w.folds||0);i++){
      const f=(s.per_fold||[])[i]||{};
      cells+='<td class="num '+cls(f.expectancy)+'" title="'+fmtInt(f.trades)+' trades">'+(f.trades?fmt(f.expectancy):'—')+'</td>';
    }
    return '<tr><td>'+esc(n)+'</td>'+cells+'<td class="num '+cls(s.expectancy)+'">'+fmt(s.expectancy)+'</td></tr>';
  }).join('')||'<tr><td colspan="99" class="empty">No strategies</td></tr>';
  document.getElementById('wfNullCount').textContent=fmtInt(names.length)+' strategies';
  document.getElementById('wfNullHead').innerHTML='<tr><th>Strategy</th><th class="num">Real exp</th><th class="num">Null mean</th><th class="num">Null best</th><th class="num">Lift vs null</th><th>Verdict</th></tr>';
  document.getElementById('wfNullBody').innerHTML=ranked.map(n=>{
    const s=strats[n];
    const lift=(s.null_best==null)?null:(s.expectancy-s.null_best);
    const bn=s.beats_null;
    const badge=bn==null?'—':('<span class="badge '+(bn?'active':'benched')+'">'+(bn?'beats null':'no edge')+'</span>');
    return '<tr><td>'+esc(n)+'</td><td class="num '+cls(s.expectancy)+'">'+fmt(s.expectancy)+'</td>'+
      '<td class="num">'+(s.null_expectancy==null?'—':fmt(s.null_expectancy))+'</td>'+
      '<td class="num">'+(s.null_best==null?'—':fmt(s.null_best))+'</td>'+
      '<td class="num '+cls(lift)+'">'+(lift==null?'—':fmt(lift))+'</td><td>'+badge+'</td></tr>';
  }).join('')||'<tr><td colspan="6" class="empty">No strategies</td></tr>';
}
async function loadWalkForward(){
  let d={};
  try{ d=await (await fetch('/api/walk_forward')).json(); }catch(e){ return; }
  renderWalkForwardTab(d);
  if(d.running && !wfPoll){ wfPoll=setInterval(loadWalkForward,3000); }
  else if(!d.running && wfPoll){ clearInterval(wfPoll); wfPoll=null; }
}
async function runWalkForward(){
  document.getElementById('btnWfo').disabled=true;
  document.getElementById('wfStatus').textContent='starting…';
  try{ await fetch('/api/walk_forward',{method:'POST'}); }catch(e){}
  loadWalkForward();
}
async function loadBacktest(){
  let d={};
  try{ d=await (await fetch('/api/backtest')).json(); }catch(e){ return; }
  renderBacktest(d);
  loadHypotheses();
  loadLab();
  if(d.running && !btPoll){ btPoll=setInterval(loadBacktest,3000); }
  else if(!d.running && btPoll){ clearInterval(btPoll); btPoll=null; }
}
async function loadHypotheses(){
  let d={}; try{ d=await (await fetch('/api/hypotheses')).json(); }catch(e){ return; }
  const list=d.hypotheses||[];
  document.getElementById('hyBody').innerHTML=list.map(h=>`<tr>
    <td>${esc(h.name)}</td><td class="reason">${esc(h.statement)}</td>
    <td class="reason">${esc(h.prediction||'—')}</td><td class="reason">${esc(h.test||'—')}</td>
    <td><span class="badge ${h.status==='supported'?'active':(h.status==='rejected'?'benched':'learning')}">${esc(h.status)}</span></td>
    <td class="reason">${esc(h.verdict||'—')}</td></tr>`).join('')
    ||'<tr><td colspan="6" class="empty">No hypotheses registered</td></tr>';
  document.getElementById('hyCount').textContent=list.length+' registered';
}
async function loadLab(){
  let d={}; try{ d=await (await fetch('/api/lab')).json(); }catch(e){ return; }
  const btn=document.getElementById('btnLab');
  if(btn) btn.disabled=!!d.running;
  const l=d.lab||{};
  const res=l.results||{};
  const cards=Object.entries(res).map(([k,v])=>`<div class="card"><div class="label">${esc(k)}</div>`+
    `<div class="val ${v[0]==='supported'?'pos':'neg'}">${esc(v[0])}</div><div class="sub">${esc(v[1]||'')}</div></div>`).join('');
  const mt=l.multiple_testing||{};
  const extra=l.at?`<div class="card"><div class="label">Best deflated Sharpe</div>`+
    `<div class="val">${mt.best_deflated_sharpe==null?'—':Number(mt.best_deflated_sharpe).toFixed(2)}</div>`+
    `<div class="sub">${fmtInt(mt.n_trials||0)} trials · ${fmtInt(l.days||0)}d · ${esc((l.timeframes||[]).join(','))}</div></div>`:'';
  const cal=l.maker_calibration;
  const calCards=cal?`<div class="card"><div class="label">Maker calibration</div>`+
    `<div class="val ${cal.ok?'':'warn'}">${cal.ok?((cal.fill_prob||0)*100).toFixed(1)+'%':'prior'}</div>`+
    `<div class="sub">fill prob · ${esc(cal.source||'')} · vs prior ${((cal.configured_fill_prob||0)*100).toFixed(0)}%</div></div>`+
    `<div class="card"><div class="label">Maker adverse selection</div>`+
    `<div class="val ${((cal.adverse_selection_bps||0)>0.5)?'warn':''}">${fmt(cal.adverse_selection_bps||0)} bps</div>`+
    `<div class="sub">${esc(cal.adverse_selection_source||'')} · vs prior ${fmt(cal.configured_adverse_selection_bps||0)} bps</div></div>`+
    (cal.markout&&cal.markout.ok?`<div class="card"><div class="label">Markout</div>`+
      `<div class="val">${fmt(cal.markout.adverse_selection_bps||0)} bps</div>`+
      `<div class="sub">post-fill drift at ${esc(cal.markout.resolution||'')} · ${(cal.markout.horizons_min||[]).join(',')}m horizons</div></div>`:''):'';
  const errCard=d.error?`<div class="card" style="grid-column:1/-1"><div class="label">Last lab run failed</div>`+
    `<div class="val neg">error</div><div class="sub">${esc(d.error)}</div></div>`:'';
  document.getElementById('labCards').innerHTML=(errCard+cards+extra+calCards)||
    '<div class="card"><div class="label">Edge lab</div><div class="val">no run yet</div><div class="sub">click Run edge lab</div></div>';
  document.getElementById('labCount').textContent=d.error?('failed '+dt(l.at||'')):(l.at?('as of '+dt(l.at)):'not run');
}
async function runLab(){
  document.getElementById('btnLab').disabled=true;
  document.getElementById('labMeta').textContent='running… (heavy; runs on the engine)';
  try{ await fetch('/api/lab',{method:'POST'}); }catch(e){}
  loadLab();
}
async function runBacktest(){
  document.getElementById('btnBacktest').disabled=true;
  document.getElementById('btStatus').textContent='starting…';
  try{ await fetch('/api/backtest',{method:'POST'}); }catch(e){}
  loadBacktest();
}
let sweepLoaded=false;
function toggleSweep(){
  const wrap=document.getElementById('sweepWrap');
  const show=wrap.style.display==='none';
  wrap.style.display=show?'block':'none';
  if(show && !sweepLoaded) loadSweep();
}
async function loadSweep(){
  let d={};
  try{ d=await (await fetch('/api/sweep')).json(); }catch(e){ return; }
  sweepLoaded=true;
  const rows=d.entries||[];
  document.getElementById('swCount').textContent=d.ok?(rows.length+' variants'):'no sweep cache';
  document.getElementById('swBody').innerHTML=rows.map(x=>{
    const t=x.total||{}, dg=x.diag||{}, m=dg.reasons||{};
    return `<tr><td>${esc(x.label||'')}</td><td class="num">${fmtInt(t.trades||0)}</td>`+
      `<td class="num ${cls(t.net_pnl)}">${fmt(t.net_pnl)}</td>`+
      `<td class="num ${cls(t.gross_pnl)}">${fmt(t.gross_pnl)}</td>`+
      `<td class="num">${fmt(t.total_cost)}</td>`+
      `<td class="num">${((t.win_rate||0)*100).toFixed(1)}%</td>`+
      `<td class="num ${cls(t.expectancy)}">${fmt(t.expectancy)}</td>`+
      `<td class="num">${dg.win_loss_ratio==null?'—':Number(dg.win_loss_ratio).toFixed(2)}</td>`+
      `<td class="reason">stop ${m.stop||0} · trail ${m.trail||0} · target ${m.target||0} · time ${m.time||0}</td></tr>`;
  }).join('')||'<tr><td colspan="9" class="empty">No sweep results — run uv run python -m lizard.sweep</td></tr>';
}

async function loadLogs(level){
  const isErr=level==='error';
  let d={};
  try{ d=await (await fetch('/api/logs?level='+level+'&limit=500')).json(); }catch(e){ return; }
  const entries=d.entries||[];
  const rows=entries.map(e=>`<div class="logline ${esc(e.level)}"><span class="lt">${esc(e.time)}</span> <span class="ll">${esc(e.level)}</span> <span class="lg">${esc(e.logger)}</span> <span class="lm">${esc(e.message)}</span></div>`).join('');
  document.getElementById(isErr?'erBody':'lgBody').innerHTML=rows||'<div class="empty">'+(isErr?'No errors logged':'No log entries')+'</div>';
  document.getElementById(isErr?'erCount':'lgCount').textContent=entries.length+' entries';
  document.getElementById(isErr?'erPath':'lgPath').textContent=d.path||'';
}

let deltaCache=null;
let deltaFilter='';
let deltaCategory='';
const deltaSectionOrder=['wallet_balances','positions','orders','fills','order_history','wallet_transactions','trading_preferences','subaccounts','subaccount_transfer_history','rate_limit_quota','assets','indices','stats','products','settlement_prices'];

function fmtVal(v){
  if(v==null) return '';
  if(typeof v==='object') return JSON.stringify(v);
  return String(v);
}
function cell(s){
  s=String(s);
  const short=s.length>80?s.slice(0,80)+'…':s;
  return '<span title="'+esc(s)+'">'+esc(short)+'</span>';
}
function renderData(data,cap){
  cap=cap||25;
  if(data==null) return '<div class="empty">null</div>';
  if(typeof data==='string') return '<div class="log"><div class="logline"><span class="lm">'+esc(data.slice(0,20000))+'</span></div></div>';
  if(Array.isArray(data)){
    if(!data.length) return '<div class="empty">empty list</div>';
    if(typeof data[0]!=='object'||data[0]===null) return '<div class="logline">'+esc(data.join(', '))+'</div>';
    let cols=[...new Set(data.flatMap(o=>Object.keys(o||{})))];
    const hidden=cols.length>14; if(hidden) cols=cols.slice(0,14);
    const head=cols.map(c=>'<th>'+esc(c)+'</th>').join('');
    const body=data.slice(0,cap).map(o=>'<tr>'+cols.map(c=>'<td class="reason" style="white-space:normal">'+cell(fmtVal(o?o[c]:null))+'</td>').join('')+'</tr>').join('');
    const foot=data.length>cap?'<div class="pager">showing '+cap+' of '+data.length+(hidden?' · first 14 columns':'')+'</div>':(hidden?'<div class="pager">first 14 columns</div>':'');
    return '<div style="overflow-x:auto"><table><thead><tr>'+head+'</tr></thead><tbody>'+body+'</tbody></table></div>'+foot;
  }
  if(typeof data==='object'){
    const rows=Object.entries(data).map(([k,v])=>'<tr><td class="reason">'+esc(k)+'</td><td class="reason" style="white-space:normal">'+cell(fmtVal(v))+'</td></tr>').join('');
    return '<table><tbody>'+rows+'</tbody></table>';
  }
  return '<div class="logline">'+esc(String(data))+'</div>';
}

async function loadDelta(force){
  let d={};
  try{ d=await (await fetch('/api/delta'+(force?'?refresh=1':''))).json(); }catch(e){ return; }
  deltaCache=d;
  const live=!!d.live_trading;
  const sec=d.sections||{};
  const cards=[`<div class="card"><div class="label">Live Trading</div><div class="val ${live?'neg':'pos'}">${live?'ENABLED':'DISABLED'}</div><div class="sub">${live?'write endpoints armed':'paper-safe'}</div></div>`];
  const order=['wallet_balances','positions','orders','fills','order_history','wallet_transactions','subaccounts','rate_limit_quota','assets','indices','stats','products','settlement_prices','trading_preferences','subaccount_transfer_history'];
  order.forEach(name=>{
    const s=sec[name]||{};
    const val=s.ok?fmtInt(s.count):'—';
    const sub=s.ok?('ok · '+(s.count||0)+' items'):esc(s.error||'not loaded');
    cards.push(`<div class="card"><div class="label">${esc(name)}</div><div class="val ${s.ok?'':'neg'}" style="font-size:16px">${val}</div><div class="sub" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(s.error||'')}">${sub}</div></div>`);
  });
  document.getElementById('dlCards').innerHTML=cards.join('');

  document.getElementById('dlDataAt').textContent=d.at?('as of '+dt(d.at)):'';
  const panelOrder=[...new Set([...deltaSectionOrder,...Object.keys(sec)])].filter(n=>sec[n]);
  const panels=panelOrder.map(name=>{
    const s=sec[name]||{};
    const status=s.ok?'<span class="badge active">ok</span>':'<span class="badge disabled">error</span>';
    const n=Array.isArray(s.data)?s.data.length:(s.data?1:0);
    const head='<div class="section-head">'+esc(name)+' '+status+' <span class="count">'+(s.ok?(n+' items'):esc(s.error||''))+'</span></div>';
    const bodyWrap=s.ok?renderData(s.data,25):'<div class="empty">'+esc(s.error||'failed')+'</div>';
    return '<div class="section" style="margin:0 0 12px">'+head+bodyWrap+'</div>';
  }).join('');
  document.getElementById('dlSections').innerHTML=panels||'<div class="empty">No data loaded yet</div>';

  const eps=d.endpoints||[];
  const cats=[...new Set(eps.map(e=>e.category))].sort();
  const catSel=document.getElementById('dlCategory');
  catSel.innerHTML='<option value="">All categories</option>'+cats.map(c=>`<option value="${esc(c)}"${c===deltaCategory?' selected':''}>${esc(c)}</option>`).join('');

  const list=eps.filter(e=>{
    if(deltaCategory && e.category!==deltaCategory) return false;
    if(deltaFilter){
      const hay=(e.key+' '+e.label+' '+e.method+' '+e.path+' '+e.description).toLowerCase();
      if(!hay.includes(deltaFilter.toLowerCase())) return false;
    }
    return true;
  });
  const rows=list.map(e=>{
    const write=e.write;
    const armed=live||!write;
    const cls=write&&armed?'btn stop':'btn';
    const label=write?(armed?'Execute':'Locked'):'Call';
    const auth=e.signed?'<span class="rb stop">signed</span>':'<span class="rb target">public</span>';
    const wtag=write?' <span class="rb time">write</span>':'';
    return `<tr>
      <td>${esc(e.method)}</td>
      <td>${esc(e.path)}<div class="reason">${esc(e.key)}</div></td>
      <td>${auth}${wtag}</td>
      <td class="reason">${esc(e.category)}</td>
      <td class="reason" style="white-space:normal;max-width:420px">${esc(e.label)} — ${esc(e.description)}</td>
      <td><button class="${cls}" ${armed?'':'disabled'} onclick="callDelta('${esc(e.key)}')">${label}</button></td>
    </tr>`;
  }).join('');
  document.getElementById('dlBody').innerHTML=rows||'<tr><td colspan="6" class="empty">No endpoints match</td></tr>';
  document.getElementById('dlCount').textContent=list.length+' of '+eps.length+' endpoints';
}

async function callDelta(key){
  if(!deltaCache) return;
  const ep=(deltaCache.endpoints||[]).find(e=>e.key===key);
  if(!ep) return;
  const path_params={}, query={}, body={};
  for(const p of ep.path_params){ const v=prompt(ep.label+'\npath param: '+p,''); if(v==null) return; if(v!=='') path_params[p]=v; }
  for(const p of ep.query_params){ const v=prompt(ep.label+'\nquery param (optional): '+p,''); if(v==null) return; if(v!=='') query[p]=v; }
  if(ep.write){
    for(const p of ep.body_params){ const v=prompt(ep.label+'\nbody field (optional): '+p,''); if(v==null) return; if(v!=='') body[p]=v; }
    if(!confirm('Execute LIVE '+ep.method+' '+ep.path+'?\n\nThis can place real orders or move funds.')) return;
  }
  let d={};
  try{
    d=await (await fetch('/api/delta/call',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key,path_params,query,body})})).json();
  }catch(e){ d={ok:false,error:String(e)}; }
  document.getElementById('dlResKey').textContent=key;
  document.getElementById('dlResult').innerHTML=d.ok?renderData(d.data,200):'<div class="empty">'+esc(d.error||'error')+'</div>';
  if(ep.write) loadDelta();
}

function refreshDelta(){ loadDelta(true); }

async function loadFeed(){
  let d={};
  try{ d=await (await fetch('/api/feed')).json(); }catch(e){ return; }
  const st=d.status||{};
  const pub=st.public||{}, priv=st.private||{};
  const card=(label,val,sub,cls)=>`<div class="card"><div class="label">${esc(label)}</div><div class="val ${cls||''}" style="font-size:16px">${val}</div><div class="sub">${sub||''}</div></div>`;
  const cards=[
    card('Feed', d.enabled?(d.running?'RUNNING':'IDLE'):'DISABLED', d.have_websockets?'websockets ready':'library missing', d.enabled?'pos':'neg'),
    card('Public', pub.connected?'CONNECTED':'OFFLINE', (pub.messages||0)+' msgs', pub.connected?'pos':'neg'),
    card('Private', priv.authenticated?'AUTHENTICATED':(priv.connected?'CONNECTED':'OFFLINE'), (priv.messages||0)+' msgs', priv.authenticated?'pos':'neg'),
    card('Symbols', fmtInt((d.symbols||[]).length), esc((d.symbols||[]).slice(0,6).join(' '))),
    card('Channels', fmtInt((d.channels||[]).length), 'documented'),
  ];
  document.getElementById('fdCards').innerHTML=cards.join('');

  const latest=d.latest||{};
  const chans=d.channels||[];
  const rows=chans.map(c=>{
    const n=(latest[c.name]||[]).length;
    const access=c.public?'<span class="rb target">public</span>':'<span class="rb stop">private</span>';
    const active=c.active?'<span class="rb target">active</span>':'<span class="rb other">idle</span>';
    const syms=c.symbols==='none'?'—':(c.symbols==='all'?'all / list':(c.symbols==='index'?'index':(c.symbols==='expiry'?'ASSET-DDMMYY':'list')));
    return `<tr><td>${esc(c.name)}<div class="reason">${esc(c.label)}</div></td><td>${active}</td><td>${access}</td><td class="reason">${esc(syms)}</td><td class="num">${n}</td><td class="reason" style="white-space:normal;max-width:460px">${esc(c.description)}</td></tr>`;
  }).join('');
  document.getElementById('fdChanBody').innerHTML=rows||'<tr><td colspan="6" class="empty">No channels</td></tr>';
  document.getElementById('fdChanCount').textContent=chans.length+' channels · '+((d.subscribed||[]).length)+' subscribed';

  const names=Object.keys(latest);
  const panels=names.map(name=>{
    const msgs=latest[name]||[];
    const head='<div class="section-head">'+esc(name)+' <span class="count">'+msgs.length+' symbols</span></div>';
    return '<div class="section" style="margin:0 0 12px">'+head+renderData(msgs,50)+'</div>';
  }).join('');
  document.getElementById('fdLatest').innerHTML=panels||'<div class="empty">No messages yet — the feed fills as subscriptions arrive</div>';
  document.getElementById('fdLatestCount').textContent=names.length+' channels';

  const recent=(d.recent||[]).slice().reverse();
  const lines=recent.map(r=>'<div class="logline"><span class="lt">'+esc((r.at||'').replace('T',' ').slice(0,19))+'</span> <span class="ll">'+esc(r.channel||'')+'</span> <span class="lg">'+esc(r.symbol||'')+'</span> <span class="lm">'+esc(JSON.stringify(r.message))+'</span></div>').join('');
  document.getElementById('fdRecent').innerHTML=lines||'<div class="empty">No messages yet</div>';
  document.getElementById('fdRecentCount').textContent=recent.length+' recent';
}

document.querySelectorAll('.tab').forEach(btn=>btn.addEventListener('click',()=>showView(btn.dataset.view)));
document.getElementById('dlFilter').addEventListener('input',e=>{deltaFilter=e.target.value.trim();loadDelta();});
document.getElementById('dlCategory').addEventListener('change',e=>{deltaCategory=e.target.value;loadDelta();});
document.getElementById('otStrategy').addEventListener('change',e=>{tradeFilters.strategy=e.target.value;loadTrades(true);});
document.getElementById('otReason').addEventListener('change',e=>{tradeFilters.reason=e.target.value;loadTrades(true);});
let searchTimer;
document.getElementById('otSearch').addEventListener('input',e=>{
  clearTimeout(searchTimer);
  const v=e.target.value.trim();
  searchTimer=setTimeout(()=>{tradeFilters.q=v;loadTrades(true);},300);
});
document.getElementById('otPrev').addEventListener('click',()=>{tradeOffset=Math.max(0,tradeOffset-tradeLimit);loadTrades();});
document.getElementById('otNext').addEventListener('click',()=>{tradeOffset+=tradeLimit;loadTrades();});
document.getElementById('candStrategy').addEventListener('change',()=>loadCandidates());
document.getElementById('candResolved').addEventListener('change',()=>loadCandidates());

setRunning(INITIAL_TRADING, '', false);

// Polling only while the tab is visible: a hidden dashboard tab does no browser
// or server work, so leaving it open in the background is effectively free.
let pollTimer=null, tabTimer=null, buildTimer=null, tabTick=0;
async function checkBuild(){
  try{
    const r=await fetch('/healthz'); const d=await r.json();
    if(d && d.build && d.build!==BUILD){ console.warn('dashboard updated — reloading'); location.reload(); }
  }catch(e){}
}
function startTimers(){
  if(pollTimer) return;
  checkBuild();
  poll();
  pollTimer=setInterval(poll,3000);
  buildTimer=setInterval(checkBuild,15000);
  tabTimer=setInterval(()=>{
    tabTick++;
    if(currentView==='exits') loadExits();
    else if(currentView==='learning') loadLearning();
    else if(currentView==='decisions') loadDecisions();
    else if(currentView==='pnl') loadPnL();
    else if(currentView==='notrade'){ loadFunnel(); loadRejections(); }
    else if(currentView==='feed') loadFeed();
    else if(currentView==='logs') loadLogs('all');
    else if(currentView==='errors') loadLogs('error');
    // Heavier evidence panels refresh on a slower cadence while selected.
    else if(currentView==='candidates' && tabTick%6===0) loadCandidates();
    else if(currentView==='edges' && tabTick%6===0) loadEdges();
    else if(currentView==='backtest' && tabTick%6===0) loadBacktest();
    else if(currentView==='walkforward' && tabTick%6===0) loadWalkForward();
    else if(currentView==='delta' && tabTick%6===0) loadDelta();
  },5000);
}
function stopTimers(){
  clearInterval(pollTimer); clearInterval(tabTimer); clearInterval(buildTimer);
  pollTimer=null; tabTimer=null; buildTimer=null;
}
document.addEventListener('visibilitychange',()=>{
  if(document.hidden) stopTimers();
  else { lastRenderKey=null; startTimers(); }
});
if(document.hidden) stopTimers(); else startTimers();
</script>
</body>
</html>
"""

_BUILD = hashlib.sha1(_PAGE.encode("utf-8")).hexdigest()[:12]
