"""Minimal async Bybit V5 REST client (Unified Trading Account, linear USDT perps).

Signing (HMAC-SHA256, V5):
    sign = hex(hmac_sha256(secret, timestamp + api_key + recv_window + payload))
    payload = query string for GET, raw JSON body string for POST.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.parse
from typing import Any

import httpx

log = logging.getLogger("pickle_bot.bybit")

DEFAULT_BASE_URL = "https://api.bybit.com"
RECV_WINDOW_MS = "5000"


class BybitError(Exception):
    """Bybit API error (retCode != 0) or transport/HTTP failure."""

    def __init__(self, message: str, *, ret_code: int | None = None, status: int | None = None, payload: Any = None):
        super().__init__(message)
        self.ret_code = ret_code
        self.status = status
        self.payload = payload

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"message": str(self), "ret_code": self.ret_code, "http_status": self.status}
        if self.payload is not None:
            out["bybit_response"] = self.payload
        return out


class BybitClient:
    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = DEFAULT_BASE_URL,
        recv_window: int = int(RECV_WINDOW_MS),
        timeout: float = 10.0,
    ):
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.recv_window = str(recv_window)
        self._timeout = timeout
        self._time_offset_ms = 0
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=5.0),
            headers={"User-Agent": "pickle-btc-bot/1.0"},
        )

    @property
    def signed(self) -> bool:
        return bool(self.api_key and self.api_secret)

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ signing
    def _now_ms(self) -> int:
        return int(time.time() * 1000 + self._time_offset_ms)

    def _sign(self, payload: str, ts: str) -> str:
        raw = f"{ts}{self.api_key}{self.recv_window}{payload}"
        return hmac.new(self.api_secret.encode(), raw.encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ request
    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        *,
        auth: bool = True,
        timeout: float | None = None,
        _retry_time: bool = True,
    ) -> dict[str, Any]:
        method = method.upper()
        query = ""
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            query = urllib.parse.urlencode(clean)
        url = path + (("?" + query) if query else "")

        headers: dict[str, str] = {"Accept": "application/json"}
        content: bytes | None = None
        body_str = ""
        if method == "POST":
            body_str = json.dumps(body or {}, separators=(",", ":"), ensure_ascii=False)
            content = body_str.encode("utf-8")
            headers["Content-Type"] = "application/json"

        if auth:
            if not self.signed:
                raise BybitError("Bybit API credentials are not configured on the server")
            ts = str(self._now_ms())
            signed_payload = query if method == "GET" else body_str
            headers.update(
                {
                    "X-BAPI-API-KEY": self.api_key,
                    "X-BAPI-TIMESTAMP": ts,
                    "X-BAPI-RECV-WINDOW": self.recv_window,
                    "X-BAPI-SIGN": self._sign(signed_payload, ts),
                    "X-BAPI-SIGN-TYPE": "2",
                }
            )

        try:
            resp = await self._http.request(method, url, headers=headers, content=content, timeout=timeout or self._timeout)
        except httpx.HTTPError as exc:
            raise BybitError(f"Bybit transport error: {type(exc).__name__}: {exc}") from exc

        try:
            data = resp.json()
        except ValueError:
            data = None

        if resp.status_code == 403:
            raise BybitError(
                "Bybit API returned HTTP 403 Forbidden (region-restricted IP: US/Mainland China IPs are blocked)",
                status=403,
                payload=data if data is not None else resp.text[:300],
            )
        if resp.status_code >= 400:
            raise BybitError(
                f"Bybit API HTTP {resp.status_code}",
                status=resp.status_code,
                payload=data if data is not None else resp.text[:300],
            )
        if not isinstance(data, dict):
            raise BybitError("Bybit API returned a non-JSON response", status=resp.status_code, payload=resp.text[:300])

        ret_code = data.get("retCode")
        if ret_code != 0:
            ret_msg = data.get("retMsg", "unknown error")
            if ret_code == 10002 and _retry_time:
                # Timestamp out of recv window: re-sync clock from server time and retry once.
                try:
                    await self.ping()
                except BybitError:
                    pass
                return await self._request(method, path, params=params, body=body, auth=auth, timeout=timeout, _retry_time=False)
            raise BybitError(f"Bybit error {ret_code}: {ret_msg}", ret_code=ret_code, status=resp.status_code, payload=data)
        return data

    # ------------------------------------------------------------------ market (public)
    async def ping(self) -> dict[str, Any]:
        """Public server-time call; also re-syncs the local clock offset."""
        t0 = time.time()
        data = await self._request("GET", "/v5/market/time", auth=False, timeout=5.0)
        local_ms = int(time.time() * 1000)
        res = data.get("result") or {}
        server_ms = 0
        try:
            if res.get("timeNano"):
                server_ms = int(res["timeNano"]) // 1_000_000
            elif res.get("timeSecond"):
                server_ms = int(res["timeSecond"]) * 1000
        except (TypeError, ValueError):
            server_ms = 0
        if server_ms:
            self._time_offset_ms = server_ms - local_ms
        return {
            "server_time_ms": server_ms,
            "latency_ms": int((time.time() - t0) * 1000),
            "time_second": res.get("timeSecond"),
        }

    async def get_ticker(self, symbol: str) -> dict[str, Any]:
        data = await self._request("GET", "/v5/market/tickers", params={"category": "linear", "symbol": symbol.upper()}, auth=False)
        lst = (data.get("result") or {}).get("list") or []
        return lst[0] if lst else {}

    async def get_klines(self, symbol: str, interval: str, limit: int = 60) -> list[list[str]]:
        data = await self._request(
            "GET",
            "/v5/market/kline",
            params={"category": "linear", "symbol": symbol.upper(), "interval": str(interval), "limit": int(limit)},
            auth=False,
        )
        return (data.get("result") or {}).get("list") or []

    async def get_instrument(self, symbol: str) -> dict[str, Any]:
        data = await self._request(
            "GET", "/v5/market/instruments-info", params={"category": "linear", "symbol": symbol.upper()}, auth=False
        )
        lst = (data.get("result") or {}).get("list") or []
        return lst[0] if lst else {}

    # ------------------------------------------------------------------ account / position / orders
    async def get_wallet_balance(self, coin: str = "USDT") -> dict[str, Any]:
        params = {"accountType": "UNIFIED"}
        if coin:
            params["coin"] = coin
        data = await self._request("GET", "/v5/account/wallet-balance", params=params)
        lst = (data.get("result") or {}).get("list") or []
        return lst[0] if lst else {}

    async def get_positions(self, symbol: str | None = None, settle_coin: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"category": "linear"}
        if symbol:
            params["symbol"] = symbol.upper()
        if settle_coin:
            params["settleCoin"] = settle_coin.upper()
        data = await self._request("GET", "/v5/position/list", params=params)
        return (data.get("result") or {}).get("list") or []

    async def get_open_orders(self, symbol: str | None = None, settle_coin: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"category": "linear", "openOnly": 0, "limit": int(limit)}
        if symbol:
            params["symbol"] = symbol.upper()
        if settle_coin:
            params["settleCoin"] = settle_coin.upper()
        data = await self._request("GET", "/v5/order/realtime", params=params)
        return (data.get("result") or {}).get("list") or []

    async def create_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/v5/order/create", body=payload)
        return data.get("result") or {}

    async def cancel_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/v5/order/cancel", body=payload)
        return data.get("result") or {}

    async def cancel_all_orders(self, symbol: str) -> dict[str, Any]:
        data = await self._request("POST", "/v5/order/cancel-all", body={"category": "linear", "symbol": symbol.upper()})
        return data.get("result") or {}

    async def set_trading_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/v5/position/trading-stop", body=payload)
        return data.get("result") or {}

    async def set_leverage(self, symbol: str, leverage: str) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/v5/position/set-leverage",
            body={"category": "linear", "symbol": symbol.upper(), "buyLeverage": str(leverage), "sellLeverage": str(leverage)},
        )
        return data.get("result") or {}
