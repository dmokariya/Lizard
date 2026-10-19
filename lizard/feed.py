from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .config import Settings

log = logging.getLogger(__name__)

try:  # websockets is optional at runtime; the app degrades to REST-only.
    from websockets.sync.client import connect as _ws_connect

    ws_connect: Any = _ws_connect
    HAVE_WS = True
except Exception:  # noqa: BLE001
    ws_connect = None
    HAVE_WS = False


@dataclass(frozen=True)
class Channel:
    name: str
    label: str
    public: bool
    symbols: str  # "list" | "all" | "none" | "index" | "expiry"
    description: str


CANDLE_RESOLUTIONS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d", "1w")

_PUBLIC = (
    Channel("ticker", "Ticker", True, "list", "24h rolling price/OHLC/quote, every 5s."),
    Channel("ob_l1", "Order book L1", True, "list", "Best bid/ask (top of book)."),
    Channel("ob_l2", "Order book L2", True, "list", "Top 15 order book levels, max 100 symbols."),
    Channel("ob_updates", "Order book updates", True, "list", "Snapshot + incremental order book with checksum."),
    Channel("trades", "Public trades", True, "all", "Real-time public trades/fills."),
    Channel("mark_price", "Mark price", True, "list", "Mark price updates (prefix MARK: for options)."),
    Channel("spot_price", "Spot price", True, "index", "Underlying spot index price."),
    Channel("spot_30mtwap_price", "Spot 30m TWAP", True, "index", "30-minute TWAP of the underlying index."),
    Channel("funding_rate", "Funding rate", True, "all", "Real-time perpetual funding rates."),
    Channel("product_updates", "Product updates", True, "none", "Market disruption / auction lifecycle events."),
    Channel("system_status", "System status", True, "none", "Platform maintenance and health events."),
) + tuple(
    # Delta names the candlestick channel per resolution (`candlestick_<res>`),
    # not a single `candlesticks` channel, and requires an explicit symbol list.
    # Registered per resolution so `DEFAULT_PUBLIC` names actually subscribe.
    Channel(f"candlestick_{r}", f"Candles {r}", True, "list",
            "Last OHLC candle per bar; subscribe per resolution with symbols.")
    for r in CANDLE_RESOLUTIONS
)
_PRIVATE = (
    Channel("margins", "Margins", False, "none", "Wallet balance / margin updates per asset."),
    Channel("positions", "Positions", False, "all", "Position snapshot + incremental updates."),
    Channel("orders", "Orders", False, "all", "Order create/update/delete, snapshot + incremental."),
    Channel("user_trades", "User trades", False, "all", "Fill updates (reason: normal / adl)."),
    Channel("v2/user_trades", "User trades v2", False, "all", "Lower-latency fills feed."),
    Channel("portfolio_margins", "Portfolio margins", False, "index", "Portfolio margin values every 2s."),
    Channel("mmp_trigger", "MMP trigger", False, "none", "Fires when market-maker protection triggers."),
)
CHANNELS: dict[str, Channel] = {c.name: c for c in (*_PUBLIC, *_PRIVATE)}

DEFAULT_PUBLIC = (
    "ticker", "ob_l1", "trades", "mark_price", "funding_rate",
    "candlestick_5m", "candlestick_15m", "system_status", "product_updates",
)
DEFAULT_PRIVATE = ("margins", "positions", "orders", "v2/user_trades")

_HEARTBEAT_TIMEOUT = 35.0


class DeltaFeed:
    """Delta Exchange India WebSocket feed.

    Streams every documented public channel (and, when an API key is present,
    the private account channels) into a bounded in-memory buffer that the
    dashboard renders. Reconnects automatically and degrades to REST-only if
    `websockets` is unavailable or the feed is disabled.
    """

    def __init__(self, client: Any, settings: Settings) -> None:
        self.client = client
        self.s = settings
        self.public_url = settings.ws_public_url
        self.private_url = settings.ws_private_url
        self.proxy = settings.ws_proxy_url or settings.proxy_url or None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._symbols: list[str] = list(settings.feed_symbols)
        # Per-worker subscription state: public and private workers do not
        # overwrite each other, and the UI can show the union truthfully.
        self._subscribed: dict[str, list[str]] = {"public": [], "private": []}
        self._symbols_sent: list[str] = []
        self._resub_event = threading.Event()
        self._latest: dict[str, dict] = {}
        self._recent: deque[dict] = deque(maxlen=200)
        self._status: dict[str, dict] = {
            "public": self._blank_status(),
            "private": {**self._blank_status(), "authenticated": False},
        }

    @staticmethod
    def _blank_status() -> dict:
        return {"connected": False, "error": None, "at": None, "messages": 0, "subscriptions": []}

    @property
    def enabled(self) -> bool:
        return bool(self.s.feed_enabled and HAVE_WS)

    def start(self) -> None:
        if not self.enabled or self._threads:
            return
        self._stop.clear()
        for name, target in (("public", self._run_public), ("private", self._run_private)):
            t = threading.Thread(target=target, name=f"delta-feed-{name}", daemon=True)
            t.start()
            self._threads.append(t)
        log.info("Delta WebSocket feed starting (public=%s private=%s)",
                 bool(self.public_url), bool(self.s.api_key and self.s.api_secret))

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=3)
        self._threads.clear()

    def set_symbols(self, symbols: list[str]) -> None:
        new = [s for s in symbols if s]
        with self._lock:
            if new == self._symbols:
                return
            self._symbols = new
        # The worker wakes from its 1s recv timeout and re-subscribes in place;
        # no reconnect is needed.
        self._resub_event.set()

    # ---- workers ----

    def _connect(self, url: str):
        return ws_connect(
            url,
            proxy=self.proxy,
            open_timeout=10,
            ping_interval=None,
            close_timeout=5,
            max_size=None,
        )

    def _run_public(self) -> None:
        while not self._stop.is_set():
            try:
                with self._connect(self.public_url) as ws:
                    self._mark("public", connected=True, error=None)
                    ws.send(json.dumps({"type": "enable_heartbeat"}))
                    self._subscribe_public(ws)
                    last_message = time.monotonic()
                    while not self._stop.is_set():
                        if self._resub_event.is_set():
                            self._subscribe_public(ws, replace=True)
                            last_message = time.monotonic()
                        try:
                            raw = ws.recv(timeout=1.0)
                        except TimeoutError:
                            if time.monotonic() - last_message > _HEARTBEAT_TIMEOUT:
                                log.debug("feed public heartbeat timeout")
                                break
                            continue
                        if raw is None:
                            break
                        last_message = time.monotonic()
                        self._handle(raw, "public")
            except Exception as exc:  # noqa: BLE001
                self._mark("public", connected=False, error=str(exc))
                log.debug("feed public connection error: %s", exc)
            finally:
                self._mark("public", connected=False)
                with self._lock:
                    self._subscribed["public"] = []
                    self._symbols_sent = []
            if not self._stop.is_set():
                self._stop.wait(5)

    def _subscribe_public(self, ws, replace: bool = False) -> None:
        # Clear before reading so a set_symbols() that races this call leaves
        # the event set for the next loop instead of being lost.
        self._resub_event.clear()
        with self._lock:
            symbols = list(self._symbols)
            previous = list(self._subscribed["public"])
        if replace and previous:
            ws.send(json.dumps({"type": "unsubscribe",
                                "payload": {"channels": [{"name": n} for n in previous]}}))
        channels: list[dict] = []
        for name in DEFAULT_PUBLIC:
            ch = CHANNELS.get(name)
            if ch is None:
                continue
            entry: dict[str, Any] = {"name": name}
            # Delta public channels that take a symbol list (both "list" and
            # "all") are rejected without an explicit symbol array, so send one.
            if ch.symbols in ("list", "all"):
                entry["symbols"] = symbols
            channels.append(entry)
        if channels:
            ws.send(json.dumps({"type": "subscribe", "payload": {"channels": channels}}))
            with self._lock:
                self._subscribed["public"] = [c["name"] for c in channels]
                self._symbols_sent = list(symbols)

    def _run_private(self) -> None:
        if not (self.s.api_key and self.s.api_secret):
            self._mark("private", error="no api key configured")
            return
        while not self._stop.is_set():
            try:
                with self._connect(self.private_url) as ws:
                    self._mark("private", connected=True, error=None)
                    ws.send(json.dumps({"type": "enable_heartbeat"}))
                    if not self._authenticate(ws):
                        if not self._stop.is_set():
                            self._stop.wait(10)
                        continue
                    self._mark("private", authenticated=True, error=None)
                    self._subscribe_private(ws)
                    while not self._stop.is_set():
                        try:
                            raw = ws.recv(timeout=_HEARTBEAT_TIMEOUT)
                        except TimeoutError:
                            break
                        if raw is None:
                            break
                        self._handle(raw, "private")
            except Exception as exc:  # noqa: BLE001
                self._mark("private", connected=False, error=str(exc))
                log.debug("feed private connection error: %s", exc)
            finally:
                self._mark("private", connected=False, authenticated=False)
                with self._lock:
                    self._subscribed["private"] = []
            if not self._stop.is_set():
                self._stop.wait(10)

    def _authenticate(self, ws) -> bool:
        timestamp = str(int(time.time()))
        prehash = f"GET{timestamp}/live"
        signature = hmac.new(
            self.s.api_secret.encode(), prehash.encode(), hashlib.sha256
        ).hexdigest()
        ws.send(json.dumps({
            "type": "key-auth",
            "payload": {"api-key": self.s.api_key, "signature": signature, "timestamp": timestamp},
        }))
        deadline = time.time() + 10
        while time.time() < deadline and not self._stop.is_set():
            try:
                raw = ws.recv(timeout=max(0.1, deadline - time.time()))
            except TimeoutError:
                break
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if msg.get("type") == "key-auth":
                if msg.get("success"):
                    return True
                self._mark("private", authenticated=False,
                           error=msg.get("status") or msg.get("message") or "auth failed")
                return False
        self._mark("private", authenticated=False, error="auth timeout")
        return False

    def _subscribe_private(self, ws) -> None:
        channels: list[dict] = []
        for name in DEFAULT_PRIVATE:
            ch = CHANNELS.get(name)
            if ch is None:
                continue
            entry: dict[str, Any] = {"name": name}
            if ch.symbols in ("list", "all"):
                entry["symbols"] = ["all"]
            channels.append(entry)
        if channels:
            ws.send(json.dumps({"type": "subscribe", "payload": {"channels": channels}}))
            with self._lock:
                self._subscribed["private"] = [c["name"] for c in channels]

    # ---- message handling ----

    def _handle(self, raw: Any, which: str) -> None:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype in ("heartbeat", "pong", "enable_heartbeat", "disable_heartbeat"):
            return
        if mtype == "subscriptions":
            with self._lock:
                self._status[which]["subscriptions"] = msg.get("channels", [])
            return
        if mtype == "key-auth":
            with self._lock:
                self._status["private"]["authenticated"] = bool(msg.get("success"))
                if not msg.get("success"):
                    self._status["private"]["error"] = msg.get("status") or msg.get("message")
            return
        symbol = msg.get("sy") or msg.get("symbol") or ""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._latest[f"{mtype}|{symbol}"] = msg
            self._status[which]["messages"] += 1
            self._status[which]["at"] = now
            self._recent.append({"channel": mtype, "symbol": symbol, "at": now, "message": msg})

    def _mark(self, which: str, **kwargs: Any) -> None:
        with self._lock:
            self._status[which].update(kwargs)

    # ---- snapshot ----

    def snapshot(self) -> dict:
        with self._lock:
            status = {
                k: {**v, "subscriptions": list(v.get("subscriptions", []))}
                for k, v in self._status.items()
            }
            latest = dict(self._latest)
            recent = list(self._recent)[-100:]
            symbols = list(self._symbols)
            subscribed = sorted({*self._subscribed["public"], *self._subscribed["private"]})
        active = set(subscribed)
        by_channel: dict[str, list[dict]] = {}
        for msg in latest.values():
            by_channel.setdefault(msg.get("type", "?"), []).append(msg)
        return {
            "enabled": self.enabled,
            "have_websockets": HAVE_WS,
            "running": bool(self._threads),
            "public_url": self.public_url,
            "private_url": self.private_url,
            "symbols": symbols,
            "subscribed": subscribed,
            "channels": [
                {
                    "name": c.name,
                    "label": c.label,
                    "public": c.public,
                    "symbols": c.symbols,
                    "description": c.description,
                    "active": c.name in active,
                }
                for c in CHANNELS.values()
            ],
            "candle_resolutions": list(CANDLE_RESOLUTIONS),
            "status": status,
            "latest": {ch: msgs[-50:] for ch, msgs in by_channel.items()},
            "recent": recent,
        }

    def summary(self) -> dict:
        with self._lock:
            status = {k: {"connected": v["connected"], "error": v["error"],
                          "messages": v["messages"], "authenticated": v.get("authenticated")}
                      for k, v in self._status.items()}
        return {
            "enabled": self.enabled,
            "running": bool(self._threads),
            "symbols": len(self._symbols),
            "status": status,
        }
