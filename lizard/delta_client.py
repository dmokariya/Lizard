from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)


class DeltaError(Exception):
    def __init__(self, message: str, status: int = 0, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class DeltaClient:
    """Minimal Delta Exchange India REST client.

    Public market-data endpoints are unauthenticated. Signed endpoints use
    HMAC-SHA256 over `method + timestamp + path + queryString + body` (hex),
    per https://docs.delta.exchange/. All traffic is optionally tunnelled
    through an outbound HTTP proxy so Delta sees a stable whitelisted IP.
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

    def close(self) -> None:
        self._client.close()

    def _throttle(self) -> None:
        wait = self._min_interval - (time.monotonic() - self._last_at)
        if wait > 0:
            time.sleep(wait)
        self._last_at = time.monotonic()

    def _sign(self, method: str, timestamp: str, path: str, query_string: str, body: str) -> str:
        prehash = f"{method}{timestamp}{path}{query_string}{body}"
        return hmac.new(self.api_secret.encode(), prehash.encode(), hashlib.sha256).hexdigest()

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        signed: bool = False,
    ) -> Any:
        self._throttle()
        query_string = ""
        if params:
            parts = []
            for k, v in params.items():
                parts.append(f"{k}={v}")
            query_string = "?" + "&".join(parts)

        headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        payload = ""
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        if signed:
            if not self.api_key or not self.api_secret:
                raise DeltaError("signed request requires api_key and api_secret")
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
            raise DeltaError(f"network error: {exc}") from exc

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

        try:
            payload_obj = resp.json()
        except Exception as exc:
            raise DeltaError("malformed JSON response", resp.status_code) from exc

        if isinstance(payload_obj, dict) and payload_obj.get("success") is False:
            code = payload_obj.get("error", {}).get("code")
            raise DeltaError(f"Delta API error: {code}", resp.status_code, code)
        return payload_obj

    def unwrap(self, payload: Any) -> Any:
        if isinstance(payload, dict) and "result" in payload:
            return payload["result"]
        return payload

    # ---- public endpoints ----

    def products(self, **params: Any) -> list[dict]:
        return self.unwrap(self._request("GET", "/v2/products", params=params)) or []

    def product(self, symbol: str) -> dict:
        return self.unwrap(self._request("GET", f"/v2/products/{symbol}")) or {}

    def tickers(self) -> list[dict]:
        return self.unwrap(self._request("GET", "/v2/tickers")) or []

    def ticker(self, symbol: str) -> dict:
        return self.unwrap(self._request("GET", f"/v2/tickers/{symbol}")) or {}

    def l2orderbook(self, symbol: str) -> dict:
        return self.unwrap(self._request("GET", f"/v2/l2orderbook/{symbol}")) or {}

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

    # ---- signed (read) endpoints ----

    def rate_limit_quota(self) -> dict:
        return self.unwrap(self._request("GET", "/v2/rate_limits/quota", signed=True)) or {}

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
