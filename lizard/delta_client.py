from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)


class DeltaError(Exception):
    def __init__(self, message: str, status: int = 0, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Endpoint:
    """Self-describing Delta REST endpoint.

    The registry is the single source of truth for every API point Delta
    exposes. The dashboard enumerates it and the engine dispatches through it,
    so no documented endpoint can be left unwired.
    """

    key: str
    label: str
    method: str
    path: str
    category: str
    description: str = ""
    signed: bool = False
    write: bool = False
    raw: bool = False
    path_params: tuple[str, ...] = ()
    query_params: tuple[str, ...] = ()
    body_params: tuple[str, ...] = ()


def _ep(*args: Any, **kwargs: Any) -> Endpoint:
    return Endpoint(*args, **kwargs)


ENDPOINTS: dict[str, Endpoint] = {
    # ---- Market data (public) ----
    "assets": _ep("assets", "Get list of all assets", "GET", "/v2/assets", "Market",
                  "Every asset with precision, deposit/withdrawal status and fees."),
    "indices": _ep("indices", "Get indices", "GET", "/v2/indices", "Market",
                   "Spot price indices underlying futures and options."),
    "products": _ep("products", "Get list of products", "GET", "/v2/products", "Market",
                    "All trading products (perps, futures, options, spot).",
                    query_params=("contract_types", "states", "after", "before", "page_size", "expiry")),
    "product": _ep("product", "Get product by symbol", "GET", "/v2/products/{symbol}", "Market",
                   "Details of one product by symbol.", path_params=("symbol",)),
    "tickers": _ep("tickers", "Get tickers for products", "GET", "/v2/tickers", "Market",
                   "Live tickers for all (or filtered) products.",
                   query_params=("contract_types", "underlying_asset_symbols", "expiry_date")),
    "ticker": _ep("ticker", "Get ticker for a product by symbol", "GET", "/v2/tickers/{symbol}", "Market",
                  "Live ticker for one or more comma-separated symbols (max 10).", path_params=("symbol",)),
    "option_chain": _ep("option_chain", "Get option chain", "GET", "/v2/tickers", "Market",
                        "Live option chain (with implied volatility) for an underlying + expiry.",
                        query_params=("contract_types", "underlying_asset_symbols", "expiry_date")),
    "orderbook": _ep("orderbook", "Get L2 orderbook", "GET", "/v2/l2orderbook/{symbol}", "Market",
                     "Level-2 order book depth for a symbol.", path_params=("symbol",), query_params=("depth",)),
    "trades": _ep("trades", "Get public trades", "GET", "/v2/trades/{symbol}", "Market",
                  "Recent public trades for a symbol.", path_params=("symbol",)),
    "stats": _ep("stats", "Get volume stats", "GET", "/v2/stats", "Market",
                 "Platform volume statistics."),
    "candles": _ep("candles", "GET historical OHLC candles", "GET", "/v2/history/candles", "Market",
                   "OHLC candles. Prefix symbol with FUNDING:/MARK:/OI: for funding/mark/OI history.",
                   query_params=("resolution", "symbol", "start", "end")),
    "sparklines": _ep("sparklines", "GET product history sparklines", "GET", "/v2/history/sparklines", "Market",
                      "Compact price sparklines for comma-separated symbols.", query_params=("symbols",)),
    "settlement_prices": _ep("settlement_prices", "Get product settlement prices", "GET", "/v2/products", "Market",
                             "Expired products, including settlement prices (states=expired).",
                             query_params=("states", "contract_types", "page_size")),

    # ---- Orders (signed) ----
    "orders": _ep("orders", "Get active orders", "GET", "/v2/orders", "Orders",
                  "Open/pending orders by filter.", signed=True,
                  query_params=("product_ids", "states", "contract_types", "order_types",
                                "start_time", "end_time", "after", "before", "page_size")),
    "order": _ep("order", "Get order by id", "GET", "/v2/orders/{order_id}", "Orders",
                 "A single order by id.", signed=True, path_params=("order_id",)),
    "order_by_client_id": _ep("order_by_client_id", "Get order by client oid", "GET",
                              "/v2/orders/client_order_id/{client_oid}", "Orders",
                              "A single order by client order id (max 32 chars).", signed=True,
                              path_params=("client_oid",)),
    "order_history": _ep("order_history", "Get order history", "GET", "/v2/orders/history", "Orders",
                         "Cancelled and closed orders.", signed=True,
                         query_params=("product_ids", "contract_types", "order_types",
                                       "start_time", "end_time", "after", "before", "page_size")),
    "place_order": _ep("place_order", "Place order", "POST", "/v2/orders", "Orders",
                       "Place a new order.", signed=True, write=True,
                       body_params=("product_id", "product_symbol", "size", "side", "order_type",
                                    "limit_price", "stop_order_type", "stop_price", "trail_amount",
                                    "stop_trigger_method", "time_in_force", "post_only", "reduce_only",
                                    "mmp", "client_order_id")),
    "edit_order": _ep("edit_order", "Edit order", "PUT", "/v2/orders", "Orders",
                      "Edit an existing order.", signed=True, write=True,
                      body_params=("id", "product_id", "product_symbol", "size", "limit_price",
                                   "stop_price", "trail_amount", "post_only", "mmp")),
    "cancel_order": _ep("cancel_order", "Cancel order", "DELETE", "/v2/orders", "Orders",
                        "Cancel an order by id or client order id.", signed=True, write=True,
                        body_params=("id", "client_order_id", "product_id")),
    "cancel_all": _ep("cancel_all", "Cancel all open orders", "DELETE", "/v2/orders/all", "Orders",
                      "Cancel all orders, optionally filtered by product/contract type.", signed=True, write=True,
                      body_params=("product_id", "contract_types", "cancel_limit_orders",
                                   "cancel_stop_orders", "cancel_reduce_only_orders")),
    "bracket_order": _ep("bracket_order", "Place bracket order", "POST", "/v2/orders/bracket", "Orders",
                         "Place a take-profit + stop-loss bracket on a position.", signed=True, write=True,
                         body_params=("product_id", "product_symbol", "stop_loss_order",
                                      "take_profit_order", "bracket_stop_trigger_method")),
    "edit_bracket": _ep("edit_bracket", "Edit bracket order", "PUT", "/v2/orders/bracket", "Orders",
                        "Edit bracket stop-loss / take-profit parameters.", signed=True, write=True,
                        body_params=("id", "product_id", "product_symbol", "bracket_stop_loss_price",
                                     "bracket_stop_loss_limit_price", "bracket_take_profit_price",
                                     "bracket_take_profit_limit_price", "bracket_trail_amount",
                                     "bracket_stop_trigger_method")),
    "batch_create": _ep("batch_create", "Create batch orders", "POST", "/v2/orders/batch", "Orders",
                        "Create up to 50 orders on one contract.", signed=True, write=True,
                        body_params=("product_id", "product_symbol", "orders")),
    "batch_edit": _ep("batch_edit", "Edit batch orders", "PUT", "/v2/orders/batch", "Orders",
                      "Edit up to 50 orders on one contract.", signed=True, write=True,
                      body_params=("product_id", "product_symbol", "orders")),
    "batch_delete": _ep("batch_delete", "Delete batch orders", "DELETE", "/v2/orders/batch", "Orders",
                        "Cancel up to 50 orders on one contract.", signed=True, write=True,
                        body_params=("product_id", "product_symbol", "orders")),
    "order_leverage": _ep("order_leverage", "Get order leverage", "GET",
                          "/v2/products/{product_id}/orders/leverage", "Orders",
                          "Current leverage for a product.", signed=True, path_params=("product_id",)),
    "set_leverage": _ep("set_leverage", "Change order leverage", "POST",
                        "/v2/products/{product_id}/orders/leverage", "Orders",
                        "Set leverage for a product.", signed=True, write=True,
                        path_params=("product_id",), body_params=("leverage",)),

    # ---- Positions (signed) ----
    "positions": _ep("positions", "Get position", "GET", "/v2/positions", "Positions",
                     "Real-time position for a product.", signed=True,
                     query_params=("product_id", "underlying_asset_symbol")),
    "positions_margined": _ep("positions_margined", "Get margined positions", "GET", "/v2/positions/margined",
                              "Positions", "All margined positions.", signed=True,
                              query_params=("product_ids", "contract_types")),
    "auto_topup": _ep("auto_topup", "Auto Topup", "PUT", "/v2/positions/auto_topup", "Positions",
                      "Enable/disable auto top-up for a position.", signed=True, write=True,
                      body_params=("product_id", "auto_topup")),
    "change_margin": _ep("change_margin", "Add/Remove position margin", "POST", "/v2/positions/change_margin",
                         "Positions", "Add (positive) or remove (negative) isolated margin.", signed=True,
                         write=True, body_params=("product_id", "delta_margin")),
    "close_all": _ep("close_all", "Close all positions", "POST", "/v2/positions/close_all", "Positions",
                     "Close all portfolio and/or isolated positions.", signed=True, write=True,
                     body_params=("close_all_portfolio", "close_all_isolated", "user_id")),

    # ---- Wallet (signed) ----
    "wallet_balances": _ep("wallet_balances", "Get Wallet Balances", "GET", "/v2/wallet/balances", "Wallet",
                           "All wallet balances.", signed=True),
    "wallet_transactions": _ep("wallet_transactions", "Get Wallet transactions", "GET",
                               "/v2/wallet/transactions", "Wallet", "Wallet ledger entries.", signed=True,
                               query_params=("asset_ids", "start_time", "end_time", "after", "before",
                                             "page_size", "transaction_types")),
    "wallet_transactions_csv": _ep("wallet_transactions_csv", "Download Wallet transactions", "GET",
                                   "/v2/wallet/transactions/download", "Wallet",
                                   "Wallet transactions as CSV.", signed=True, raw=True,
                                   query_params=("asset_ids", "start_time", "end_time", "after", "before",
                                                 "page_size")),
    "subaccount_transfer": _ep("subaccount_transfer", "Request asset transfer", "POST",
                               "/v2/wallets/sub_account_balance_transfer", "Wallet",
                               "Transfer an asset between subaccounts / parent.", signed=True, write=True,
                               body_params=("transferrer_user_id", "transferee_user_id", "asset_symbol", "amount")),
    "subaccount_transfer_history": _ep("subaccount_transfer_history", "Subaccount transfer history", "GET",
                                       "/v2/wallets/sub_accounts_transfer_history", "Wallet",
                                       "Subaccount balance transfer history.", signed=True,
                                       query_params=("subaccount_user_id", "before", "after", "page_size")),

    # ---- Account (signed) ----
    "trading_preferences": _ep("trading_preferences", "Get users trading preferences", "GET",
                               "/v2/users/trading_preferences", "Account",
                               "User trading preferences.", signed=True),
    "update_trading_preferences": _ep("update_trading_preferences", "Update users trading preferences", "PUT",
                                      "/v2/users/trading_preferences", "Account",
                                      "Update user trading preferences.", signed=True, write=True,
                                      body_params=("default_auto_topup", "showMarketOrdersForOptionsInBracket",
                                                   "interest_credit", "email_preferences",
                                                   "notification_preferences")),
    "subaccounts": _ep("subaccounts", "Get subaccounts", "GET", "/v2/sub_accounts", "Account",
                       "All subaccounts of the parent user.", signed=True),
    "margin_mode": _ep("margin_mode", "Change margin mode", "PUT", "/v2/users/margin_mode", "Account",
                       "Switch between isolated and portfolio margin.", signed=True, write=True,
                       body_params=("margin_mode", "subaccount_user_id")),
    "rate_limit_quota": _ep("rate_limit_quota", "Get current rate limit quota", "GET", "/v2/rate_limits/quota",
                            "Account", "Remaining API rate-limit quota.", signed=True),

    # ---- Risk / MMP / heartbeat (signed) ----
    "update_mmp": _ep("update_mmp", "Update MMP config", "PUT", "/v2/users/update_mmp", "Risk",
                      "Update market-maker protection config.", signed=True, write=True,
                      body_params=("asset", "window_interval", "freeze_interval", "trade_limit",
                                   "delta_limit", "vega_limit", "mmp")),
    "reset_mmp": _ep("reset_mmp", "Reset MMP", "PUT", "/v2/users/reset_mmp", "Risk",
                     "Reset market-maker protection config.", signed=True, write=True,
                     body_params=("asset", "mmp")),
    "heartbeat_create": _ep("heartbeat_create", "Create Heartbeat", "POST", "/v2/heartbeat/create", "Risk",
                            "Create a deadman-switch heartbeat.", signed=True, write=True,
                            body_params=("heartbeat_id", "impact", "contract_types", "underlying_assets",
                                         "product_symbols", "config")),
    "heartbeat_ack": _ep("heartbeat_ack", "Send Heartbeat Acknowledgment", "POST", "/v2/heartbeat", "Risk",
                         "Acknowledge a heartbeat.", signed=True, write=True,
                         body_params=("heartbeat_id", "ttl")),
    "heartbeats": _ep("heartbeats", "Get Heartbeats", "GET", "/v2/heartbeat", "Risk",
                      "Configured heartbeats.", signed=True, query_params=("user_id", "heartbeat_id")),

    # ---- Trade history (signed) ----
    "fills": _ep("fills", "GET user fills by filters", "GET", "/v2/fills", "History",
                 "User fills by filter.", signed=True,
                 query_params=("product_ids", "contract_types", "start_time", "end_time", "after", "before",
                               "page_size")),
    "fills_csv": _ep("fills_csv", "Download Fills history", "GET", "/v2/fills/history/download/csv", "History",
                     "Fills history as CSV.", signed=True, raw=True,
                     query_params=("product_ids", "contract_types", "start_time", "end_time")),
}


class DeltaClient:
    """Complete Delta Exchange India REST client.

    Public market-data endpoints are unauthenticated. Signed endpoints use
    HMAC-SHA256 over `method + timestamp + path + queryString + body` (hex),
    per https://docs.delta.exchange/. All traffic is optionally tunnelled
    through an outbound HTTP proxy so Delta sees a stable whitelisted IP.

    Every documented endpoint is registered in `ENDPOINTS` and reachable via
    `call_endpoint`; typed helpers below wrap the ones the app uses directly.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        api_secret: str = "",
        proxy_url: str = "",
        user_agent: str = "lizard/0.1",
        timeout: float = 20.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.user_agent = user_agent
        proxy = proxy_url or None
        self._client = httpx.Client(proxy=proxy, timeout=timeout)
        self._min_interval = 0.12
        self._last_at = 0.0
        # Market data is fetched from a thread pool; the throttle must be atomic
        # or concurrent workers can all read the same stale timestamp and burst
        # past Delta's rate limit.
        self._throttle_lock = threading.Lock()

    def close(self) -> None:
        self._client.close()

    def _throttle(self) -> None:
        with self._throttle_lock:
            wait = self._min_interval - (time.monotonic() - self._last_at)
            if wait > 0:
                time.sleep(wait)
            self._last_at = time.monotonic()

    def _sign(self, method: str, timestamp: str, path: str, query_string: str, body: str) -> str:
        prehash = f"{method}{timestamp}{path}{query_string}{body}"
        return hmac.new(self.api_secret.encode(), prehash.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _query_string(params: dict[str, Any] | None) -> str:
        if not params:
            return ""
        parts: list[str] = []
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                v = ",".join(str(x) for x in v)
            parts.append(f"{k}={v}")
        return "?" + "&".join(parts) if parts else ""

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        signed: bool = False,
        raw: bool = False,
    ) -> Any:
        self._throttle()
        query_string = self._query_string(params)

        headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        payload = ""
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        if signed:
            if not self.api_key or not self.api_secret:
                raise DeltaError("signed request requires api_key and api_secret",
                                 code="not_signed")
            timestamp = str(int(time.time()))
            headers["api-key"] = self.api_key
            headers["timestamp"] = timestamp
            headers["signature"] = self._sign(method, timestamp, path, query_string, payload)
            headers["Content-Type"] = "application/json"

        url = f"{self.base_url}{path}{query_string}"
        try:
            resp = self._client.request(
                method, url, headers=headers, content=payload if body is not None else None
            )
        except httpx.HTTPError as exc:
            # status 0: the request may or may not have reached Delta, so a
            # caller can never read this as a proven rejection.
            raise DeltaError(f"network error: {exc}", 0, "network_error") from exc

        if resp.status_code == 429:
            reset = resp.headers.get("X-RATE-LIMIT-RESET", "5000")
            raise DeltaError(f"rate limited (reset {reset}ms)", 429, "rate_limited")
        if resp.status_code >= 400:
            code = None
            try:
                code = resp.json().get("error", {}).get("code")
            except Exception:
                code = None
            text = resp.text[:200]
            raise DeltaError(f"HTTP {resp.status_code}: {text}", resp.status_code, code)

        if raw:
            return resp.text

        try:
            payload_obj = resp.json()
        except Exception as exc:
            raise DeltaError("malformed JSON response", resp.status_code,
                             "malformed_response") from exc

        if isinstance(payload_obj, dict) and payload_obj.get("success") is False:
            code = payload_obj.get("error", {}).get("code")
            raise DeltaError(f"Delta API error: {code}", resp.status_code, code)
        return payload_obj

    def unwrap(self, payload: Any) -> Any:
        if isinstance(payload, dict) and "result" in payload:
            return payload["result"]
        return payload

    # ---- generic registry dispatch ----

    def call_endpoint(
        self,
        key: str,
        path_params: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        """Dispatch any registered endpoint by key. The single entry point that
        guarantees complete coverage of Delta's API surface."""
        ep = ENDPOINTS.get(key)
        if ep is None:
            raise DeltaError(f"unknown endpoint: {key}", code="local_error")
        path = ep.path
        for name in ep.path_params:
            value = (path_params or {}).get(name)
            if value in (None, ""):
                raise DeltaError(f"missing path param '{name}' for {key}", code="local_error")
            path = path.replace("{" + name + "}", str(value))
        result = self._request(ep.method, path, params=query, body=body, signed=ep.signed, raw=ep.raw)
        if ep.raw:
            return result
        return self.unwrap(result)

    @staticmethod
    def endpoint_catalog() -> list[dict]:
        """Serialisable metadata for every API point, for the dashboard."""
        return [
            {
                "key": ep.key,
                "label": ep.label,
                "method": ep.method,
                "path": ep.path,
                "category": ep.category,
                "description": ep.description,
                "signed": ep.signed,
                "write": ep.write,
                "raw": ep.raw,
                "path_params": list(ep.path_params),
                "query_params": list(ep.query_params),
                "body_params": list(ep.body_params),
            }
            for ep in ENDPOINTS.values()
        ]

    # ---- public endpoints ----

    def assets(self) -> list[dict]:
        return self.call_endpoint("assets") or []

    def indices(self) -> list[dict]:
        return self.call_endpoint("indices") or []

    def products(self, **params: Any) -> list[dict]:
        return self.unwrap(self._request("GET", "/v2/products", params=params)) or []

    def products_all(self, page_size: int = 100, **params: Any) -> list[dict]:
        """Every product, following the `meta.after` cursor.

        A single large `page_size` can be silently capped by Delta, which would
        truncate the universe, so page through instead. Stops on an empty page,
        a missing cursor, or a cursor that fails to advance (loop guard)."""
        out: list[dict] = []
        after: str | None = None
        while True:
            query = {"page_size": page_size, **params}
            if after:
                query["after"] = after
            payload = self._request("GET", "/v2/products", params=query)
            if not isinstance(payload, dict):
                break
            result = payload.get("result")
            if not isinstance(result, list) or not result:
                break
            out.extend(result)
            next_after = (payload.get("meta") or {}).get("after")
            if not next_after or next_after == after:
                break
            after = next_after
        return out

    def product(self, symbol: str) -> dict:
        return self.call_endpoint("product", path_params={"symbol": symbol}) or {}

    def tickers(self, **params: Any) -> list[dict]:
        return self.unwrap(self._request("GET", "/v2/tickers", params=params)) or []

    def ticker(self, symbol: str) -> dict:
        return self.unwrap(self._request("GET", f"/v2/tickers/{symbol}")) or {}

    def option_chain(self, underlying: str, expiry_date: str | None = None) -> list[dict]:
        query = {"contract_types": "call_options,put_options", "underlying_asset_symbols": underlying}
        if expiry_date:
            query["expiry_date"] = expiry_date
        return self.call_endpoint("option_chain", query=query) or []

    def l2orderbook(self, symbol: str, depth: int | None = None) -> dict:
        return self.call_endpoint("orderbook", path_params={"symbol": symbol},
                                  query={"depth": depth} if depth else None) or {}

    def public_trades(self, symbol: str) -> list[dict]:
        return self.call_endpoint("trades", path_params={"symbol": symbol}) or []

    def stats(self) -> dict:
        return self.call_endpoint("stats") or {}

    def candles(
        self,
        symbol: str,
        resolution: str = "15m",
        start_sec: int | None = None,
        end_sec: int | None = None,
    ) -> list[dict]:
        if end_sec is None:
            end_sec = int(time.time())
        if start_sec is None:
            start_sec = end_sec - 7 * 24 * 60 * 60
        return (
            self.unwrap(
                self._request(
                    "GET",
                    "/v2/history/candles",
                    params={"resolution": resolution, "symbol": symbol, "start": start_sec, "end": end_sec},
                )
            )
            or []
        )

    def sparklines(self, symbols: list[str]) -> list[dict]:
        return self.call_endpoint("sparklines", query={"symbols": ",".join(symbols)}) or []

    def settlement_products(self, page_size: int = 100) -> list[dict]:
        return self.call_endpoint("settlement_prices", query={"states": "expired", "page_size": page_size}) or []

    # ---- signed read endpoints ----

    def active_orders(self, **params: Any) -> list[dict]:
        return self.call_endpoint("orders", query=params) or []

    def order(self, order_id: int) -> dict:
        return self.call_endpoint("order", path_params={"order_id": order_id}) or {}

    def order_by_client_id(self, client_oid: str) -> dict:
        return self.call_endpoint("order_by_client_id", path_params={"client_oid": client_oid}) or {}

    def order_history(self, **params: Any) -> list[dict]:
        return self.call_endpoint("order_history", query=params) or []

    def fills(self, **params: Any) -> list[dict]:
        return self.call_endpoint("fills", query=params) or []

    def fills_csv(self, **params: Any) -> str:
        return self.call_endpoint("fills_csv", query=params)

    def positions(self, product_id: int | None = None, underlying: str | None = None) -> list[dict]:
        query: dict[str, Any] = {}
        if product_id is not None:
            query["product_id"] = product_id
        if underlying:
            query["underlying_asset_symbol"] = underlying
        return self.call_endpoint("positions", query=query or None) or []

    def margined_positions(self, **params: Any) -> list[dict]:
        return self.call_endpoint("positions_margined", query=params) or []

    def wallet_balances(self) -> list[dict]:
        return self.call_endpoint("wallet_balances") or []

    def wallet_transactions(self, **params: Any) -> list[dict]:
        return self.call_endpoint("wallet_transactions", query=params) or []

    def wallet_transactions_csv(self, **params: Any) -> str:
        return self.call_endpoint("wallet_transactions_csv", query=params)

    def subaccount_transfer_history(self, **params: Any) -> list[dict]:
        return self.call_endpoint("subaccount_transfer_history", query=params) or []

    def trading_preferences(self) -> dict:
        return self.call_endpoint("trading_preferences") or {}

    def subaccounts(self) -> list[dict]:
        return self.call_endpoint("subaccounts") or []

    def rate_limit_quota(self) -> dict:
        return self.call_endpoint("rate_limit_quota") or {}

    def order_leverage(self, product_id: int) -> dict:
        return self.call_endpoint("order_leverage", path_params={"product_id": product_id}) or {}

    def heartbeats(self, user_id: int, heartbeat_id: str | None = None) -> list[dict]:
        query: dict[str, Any] = {"user_id": user_id}
        if heartbeat_id:
            query["heartbeat_id"] = heartbeat_id
        return self.call_endpoint("heartbeats", query=query) or []

    # ---- signed write endpoints (guarded by the engine's live-trading flag) ----

    def place_order(self, body: dict) -> dict:
        return self.call_endpoint("place_order", body=body) or {}

    def edit_order(self, body: dict) -> dict:
        return self.call_endpoint("edit_order", body=body) or {}

    def cancel_order(self, body: dict) -> dict:
        return self.call_endpoint("cancel_order", body=body) or {}

    def cancel_all_orders(self, body: dict | None = None) -> dict:
        return self.call_endpoint("cancel_all", body=body or {}) or {}

    def bracket_order(self, body: dict) -> dict:
        return self.call_endpoint("bracket_order", body=body) or {}

    def edit_bracket(self, body: dict) -> dict:
        return self.call_endpoint("edit_bracket", body=body) or {}

    def batch_create(self, body: dict) -> dict:
        return self.call_endpoint("batch_create", body=body) or {}

    def batch_edit(self, body: dict) -> dict:
        return self.call_endpoint("batch_edit", body=body) or {}

    def batch_delete(self, body: dict) -> dict:
        return self.call_endpoint("batch_delete", body=body) or {}

    def set_leverage(self, product_id: int, leverage: str) -> dict:
        return self.call_endpoint("set_leverage", path_params={"product_id": product_id},
                                  body={"leverage": str(leverage)}) or {}

    def auto_topup(self, product_id: int, enabled: bool) -> dict:
        return self.call_endpoint("auto_topup", body={"product_id": product_id, "auto_topup": enabled}) or {}

    def change_margin(self, product_id: int, delta_margin: str) -> dict:
        return self.call_endpoint("change_margin", body={"product_id": product_id, "delta_margin": str(delta_margin)}) or {}

    def close_all_positions(self, body: dict) -> dict:
        return self.call_endpoint("close_all", body=body) or {}

    def subaccount_transfer(self, body: dict) -> dict:
        return self.call_endpoint("subaccount_transfer", body=body) or {}

    def update_trading_preferences(self, body: dict) -> dict:
        return self.call_endpoint("update_trading_preferences", body=body) or {}

    def change_margin_mode(self, body: dict) -> dict:
        return self.call_endpoint("margin_mode", body=body) or {}

    def update_mmp(self, body: dict) -> dict:
        return self.call_endpoint("update_mmp", body=body) or {}

    def reset_mmp(self, body: dict) -> dict:
        return self.call_endpoint("reset_mmp", body=body) or {}

    def create_heartbeat(self, body: dict) -> dict:
        return self.call_endpoint("heartbeat_create", body=body) or {}

    def heartbeat_ack(self, body: dict) -> dict:
        return self.call_endpoint("heartbeat_ack", body=body) or {}

    # ---- connectivity ----

    def connection_test(self) -> dict:
        out: dict[str, Any] = {"public": False, "signed": False, "quota": None, "error": None}
        try:
            products = self.products(page_size=1)
            out["public"] = bool(products)
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)
        try:
            quota = self.rate_limit_quota()
            out["signed"] = True
            out["quota"] = quota
        except Exception as exc:  # noqa: BLE001
            if out["error"] is None:
                out["error"] = str(exc)
            out["signed"] = False
        return out
