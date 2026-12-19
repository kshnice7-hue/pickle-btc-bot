"""Throwaway mock Bybit V5 server to test the PickleBTCBot server end-to-end locally.

Run: python3 tests/mock_bybit_server.py  (listens on 127.0.0.1:18081)
Then start the bot with BYBIT_BASE_URL=http://127.0.0.1:18081 and the test credentials below.
The mock verifies the X-BAPI-SIGN HMAC signature exactly like Bybit does.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = "testkey"
API_SECRET = "testsecret"
RECV = "5000"

STATE = {
    "position": {
        "symbol": "BTCUSDT", "side": "Sell", "size": "0.031", "avgPrice": "47350",
        "stopLoss": "48150", "takeProfit": "45500", "positionIdx": 0, "createdTime": "1700000000000",
        "leverage": "19.8", "unrealisedPnl": "10.85", "positionValue": "1467.85", "markPrice": "47000",
    },
    "orders": [
        {"orderId": "abc123", "orderLinkId": "", "symbol": "BTCUSDT", "side": "Sell", "orderType": "Limit",
         "price": "47500", "qty": "0.01", "leavesQty": "0.01", "orderStatus": "New", "timeInForce": "GTC",
         "reduceOnly": False, "takeProfit": "", "stopLoss": "", "positionIdx": 0}
    ],
    "last": 47000.0,
    "trading_stop_calls": [],
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, result):
        self._send(200, {"retCode": 0, "retMsg": "OK", "result": result, "retExtInfo": {}, "time": int(time.time() * 1000)})

    def _check_sig(self, payload):
        key = self.headers.get("X-BAPI-API-KEY")
        ts = self.headers.get("X-BAPI-TIMESTAMP")
        rw = self.headers.get("X-BAPI-RECV-WINDOW")
        sig = self.headers.get("X-BAPI-SIGN")
        if key != API_KEY or rw != RECV or not ts or not sig:
            self._send(200, {"retCode": 10004, "retMsg": "error sign", "result": {}, "retExtInfo": {}})
            return False
        expect = hmac.new(API_SECRET.encode(), f"{ts}{key}{rw}{payload}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expect, sig):
            self._send(200, {"retCode": 10004, "retMsg": "invalid signature", "result": {}, "retExtInfo": {}})
            return False
        return True

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = parsed.query
        if path == "/v5/market/time":
            now = time.time()
            return self._ok({"timeSecond": str(int(now)), "timeNano": str(int(now * 1e9))})
        if path == "/v5/market/tickers":
            return self._ok({"category": "linear", "list": [{
                "symbol": "BTCUSDT", "lastPrice": str(STATE["last"]), "markPrice": str(STATE["last"]),
                "indexPrice": str(STATE["last"]), "bid1Price": str(STATE["last"]), "ask1Price": str(STATE["last"]),
                "price24hPcnt": "-0.0166", "fundingRate": "0.0001", "nextFundingTime": "1790000000000",
                "highPrice24h": "48000", "lowPrice24h": "46000"}]})
        if path == "/v5/market/kline":
            rows = []
            for i in range(40):
                base = STATE["last"]
                rows.append([str(2000 - i), str(base), str(base + 250), str(base - 250), str(base), "1", "1"])
            return self._ok({"symbol": "BTCUSDT", "category": "linear", "list": rows})
        if path == "/v5/market/instruments-info":
            return self._ok({"category": "linear", "list": [{
                "symbol": "BTCUSDT", "priceFilter": {"tickSize": "0.1", "minPrice": "0.1", "maxPrice": "999999"},
                "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "maxOrderQty": "100", "maxMktOrderQty": "100"}}]})
        if not self._check_sig(query):
            return
        if path == "/v5/account/wallet-balance":
            return self._ok({"list": [{
                "accountType": "UNIFIED", "totalEquity": "92.3018", "totalWalletBalance": "92.2018",
                "totalMarginBalance": "92.3018", "totalAvailableBalance": "50.0", "totalPerpUPL": "0.10",
                "totalInitialMargin": "42.0", "totalMaintenanceMargin": "2.0", "accountIMRate": "0.45",
                "accountMMRate": "0.02", "coin": [{"coin": "USDT", "equity": "92.3018", "usdValue": "92.30",
                "walletBalance": "92.2018", "unrealisedPnl": "0.10", "totalOrderIM": "0", "totalPositionIM": "42",
                "totalPositionMM": "2", "locked": "0", "bonus": "0"}]}]})
        if path == "/v5/position/list":
            return self._ok({"category": "linear", "list": [STATE["position"]]})
        if path == "/v5/order/realtime":
            return self._ok({"category": "linear", "list": STATE["orders"]})
        self._send(404, {"retCode": 404, "retMsg": "not found: " + path})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode() if length else ""
        if not self._check_sig(raw):
            return
        body = json.loads(raw) if raw else {}
        if path == "/v5/order/create":
            oid = "ord" + str(int(time.time() * 1000))[-6:]
            STATE["orders"].append({"orderId": oid, "orderLinkId": body.get("orderLinkId", ""), "symbol": body["symbol"],
                                    "side": body["side"], "orderType": body["orderType"], "price": body.get("price", ""),
                                    "qty": body["qty"], "leavesQty": body["qty"], "orderStatus": "New",
                                    "timeInForce": body.get("timeInForce", "GTC"), "reduceOnly": body.get("reduceOnly", False),
                                    "takeProfit": body.get("takeProfit", ""), "stopLoss": body.get("stopLoss", ""),
                                    "positionIdx": body.get("positionIdx", 0)})
            return self._ok({"orderId": oid, "orderLinkId": body.get("orderLinkId", "")})
        if path == "/v5/order/cancel":
            oid = body.get("orderId")
            STATE["orders"] = [o for o in STATE["orders"] if o["orderId"] != oid]
            return self._ok({"orderId": oid, "orderLinkId": body.get("orderLinkId", "")})
        if path == "/v5/order/cancel-all":
            cancelled = [{"orderId": o["orderId"], "orderLinkId": o["orderLinkId"]} for o in STATE["orders"]]
            STATE["orders"] = []
            return self._ok({"list": cancelled, "success": "1"})
        if path == "/v5/position/trading-stop":
            STATE["trading_stop_calls"].append(body)
            if body.get("stopLoss") is not None:
                STATE["position"]["stopLoss"] = body["stopLoss"]
            if body.get("takeProfit") is not None:
                STATE["position"]["takeProfit"] = body["takeProfit"] if body["takeProfit"] != "0" else ""
            return self._ok({})
        if path == "/v5/position/set-leverage":
            STATE["position"]["leverage"] = body.get("buyLeverage")
            return self._ok({})
        self._send(404, {"retCode": 404, "retMsg": "not found: " + path})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", 18081), Handler)
    print("mock bybit on 18081", flush=True)
    srv.serve_forever()
