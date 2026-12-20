"""Local unit tests for the PickleBTCBot Render server (no network required)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bybit_client import BybitClient  # noqa: E402
from decision import decide_position_update  # noqa: E402
from manager import PositionManager  # noqa: E402
from util import compute_atr, fmt_num, round_to_step, round_to_tick, valid_sl_side, valid_tp_side  # noqa: E402


# --------------------------------------------------------------------------- util
def test_round_and_format():
    assert round_to_step(0.01234, 0.001, "down") == 0.012
    assert round_to_step(0.01234, 0.001, "up") == 0.013
    assert round_to_tick(47350.04, 0.1, "nearest") == 47350.0
    assert fmt_num(47350.0) == "47350"
    assert fmt_num(0.01) == "0.01"
    assert fmt_num(19.8) == "19.8"
    assert fmt_num(48150.04) == "48150.04"


def test_valid_sides():
    assert valid_sl_side("Buy", 47000, 47350, 0.1) is True
    assert valid_sl_side("Buy", 47400, 47350, 0.1) is False
    assert valid_sl_side("Sell", 48150, 47350, 0.1) is True
    assert valid_sl_side("Sell", 47000, 47350, 0.1) is False
    assert valid_tp_side("Buy", 48000, 47350, 0.1) is True
    assert valid_tp_side("Sell", 45500, 47350, 0.1) is True
    assert valid_tp_side("Sell", 48000, 47350, 0.1) is False


def test_compute_atr_wilder():
    # newest-first Bybit rows: [start, open, high, low, close, vol, turnover]
    rows = []
    base = 47000.0
    for i in range(20):  # ascending time
        high = base + 100 + i
        low = base - 100
        close = base + i
        rows.append([str(1000 + i), str(close), str(high), str(low), str(close), "1", "1"])
    newest_first = list(reversed(rows))
    # drop_forming=True removes the newest row -> first TR of the closed series is high-low
    atr = compute_atr(newest_first, period=14, drop_forming=True)
    assert atr is not None
    assert 198 <= atr <= 220
    # Without dropping the forming candle
    atr2 = compute_atr(newest_first, period=14, drop_forming=False)
    assert atr2 is not None and atr2 != atr
    assert compute_atr(rows[:5], period=14) is None


# --------------------------------------------------------------------------- signing
def test_signing_matches_bybit_spec():
    c = BybitClient("mykey", "mysecret", base_url="https://api.bybit.com")
    ts = "1658384314791"
    payload = "category=option&symbol=BTC-29JUL22-25000-C"
    expect = hmac.new(b"mysecret", f"{ts}mykey5000{payload}".encode(), hashlib.sha256).hexdigest()
    assert c._sign(payload, ts) == expect


# --------------------------------------------------------------------------- decision logic
def _decide(**overrides):
    base = dict(
        side="Sell", entry=47350.0, last=47000.0,
        sl_exchange=48150.0, tp_exchange=45500.0,
        state_sl=48150.0, state_tp=45500.0,
        initial_sl=48150.0, r_dist=800.0,
        peak=0.0, trough=47350.0,
        atr4h=500.0, atr1h=200.0, tick_size=0.1,
    )
    base.update(overrides)
    return decide_position_update(**base)


def test_below_1r_no_change():
    d = _decide(last=47000.0)  # profit = 350 = 0.4375R
    assert d.changed() is False
    assert d.profit_r == pytest.approx(0.4375)
    # existing TP is preserved and passed back when nothing changes
    assert d.take_profit == 45500.0


def test_breakeven_at_1r_short():
    # short @47350, SL 48150 -> 1R = 46550 (last 46500 => 0.0625/0.8 ... 850/800 = 1.06R)
    d = _decide(last=46500.0, trough=46500.0)
    assert d.be_reached is True
    # trail_4h = trough + 2*500 = 47500 > entry 47350 -> actually looser than entry, so breakeven (entry) wins
    assert d.stop_loss == 47350.0
    assert d.take_profit == 45500.0
    assert d.changed() is True


def test_trail_2atr_4h_when_further_than_breakeven():
    # short, trough 44000, price 44300 -> profit_r = 3050/800 = 3.81R
    # >= 2R -> 2xATR(1H)=400 -> trough+400 = 44400, tighter than 4H trail 45000 and BE 47350
    d = _decide(last=44300.0, trough=44000.0)
    assert d.stop_loss == 44400.0
    assert d.take_profit == 45500.0


def test_trail_skipped_when_candidate_would_be_above_price():
    # price bounced 500 above the trough: trough+2xATR(1H)=44400 < last 44500 -> must not be sent
    d = _decide(last=44500.0, trough=44000.0)
    assert d.changed() is False


def test_1r_to_2r_uses_4h_trail():
    # profit_r = (47350-46600)/800 = 0.9375 -> below 1R; use 46550 -> 1.0R; 46500 -> 1.06R
    # trough 46100 -> trail_4h = 46100+1000 = 47100, BE 47350 -> min(47350, 47100) = 47100? For short tighter = lower
    d = _decide(last=46300.0, trough=46100.0)  # profit 1050/800 = 1.31R
    assert d.stop_loss == 47100.0


def test_never_loosens_existing_sl():
    # Already have a tight SL at 45000; price bounced to 46000 (still 1.7R) -> target 47100 is looser -> unchanged
    d = _decide(last=46000.0, trough=46100.0, sl_exchange=45000.0, state_sl=45000.0)
    assert d.changed() is False


def test_min_improvement_threshold_skips_tiny_move():
    # cur SL 47400, target 47350 -> improve 50 >= 47350*0.0005=23.7 -> accepted. use cur 47360, target 47350 -> 10 < 23.7 -> skip
    d = _decide(last=46500.0, trough=46500.0, sl_exchange=47360.0, state_sl=47360.0)
    assert d.changed() is False


def test_missing_sl_is_not_reattached():
    # SL cleared on purpose (POST /tpsl stop_loss=0): the loop leaves it clear
    d = _decide(last=47200.0, sl_exchange=0.0, state_sl=0.0)
    assert d.stop_loss is None
    assert d.changed() is False
    # ... even once the short is deep in profit (>= 1R, >= 2R)
    d2 = _decide(last=44000.0, trough=44000.0, sl_exchange=0.0, state_sl=0.0)
    assert d2.profit_r > 2.0
    assert d2.stop_loss is None
    assert d2.changed() is False


def test_restores_missing_tp():
    d = _decide(last=47000.0, tp_exchange=0.0)
    assert d.restore_tp is True
    assert d.take_profit == 45500.0
    assert d.changed() is True


def test_long_breakeven_and_trail():
    # long @47000, SL 46200 -> r=800; last 47800 -> 1.0R
    d = _decide(side="Buy", entry=47000.0, last=47900.0, sl_exchange=46200.0, state_sl=46200.0,
                initial_sl=46200.0, r_dist=800.0, peak=47900.0, trough=0.0, tp_exchange=0.0, state_tp=0.0,
                atr4h=500.0, atr1h=200.0)
    # candidates [47000, peak-1000=46900] -> max = 47000 (BE)
    assert d.stop_loss == 47000.0
    # higher move: peak 49000, profit 2000/800=2.5R -> 1h trail=49000-400=48600 vs 4h 48000 vs BE 47000 -> 48600
    d2 = _decide(side="Buy", entry=47000.0, last=48700.0, sl_exchange=47000.0, state_sl=47000.0,
                 initial_sl=46200.0, r_dist=800.0, peak=49000.0, trough=0.0, tp_exchange=0.0, state_tp=0.0,
                 atr4h=500.0, atr1h=200.0)
    assert d2.stop_loss == 48600.0


# --------------------------------------------------------------------------- manager tick (fake client)
class FakeBybit:
    signed = True

    def __init__(self):
        self.position = {
            "symbol": "BTCUSDT", "side": "Sell", "size": "0.031", "avgPrice": "47350",
            "stopLoss": "48150", "takeProfit": "45500", "positionIdx": 0, "createdTime": "1700000000000",
        }
        self.last = 47000.0
        self.calls = []

    async def get_positions(self, symbol=None, settle_coin=None):
        return [dict(self.position)] if float(self.position["size"]) > 0 else [
            {"symbol": "BTCUSDT", "side": "", "size": "0", "avgPrice": "", "stopLoss": "", "takeProfit": "", "positionIdx": 0, "createdTime": "0"}
        ]

    async def get_ticker(self, symbol):
        return {"symbol": symbol, "lastPrice": str(self.last)}

    async def get_klines(self, symbol, interval, limit=60):
        # constant true range per interval: 4H ATR = 500, 1H ATR = 200
        amp = 250.0 if str(interval) == "240" else 100.0
        rows = []
        for i in range(limit):
            base = self.last
            rows.append([str(2000 - i), str(base), str(base + amp), str(base - amp), str(base), "1", "1"])
        return rows

    async def get_instrument(self, symbol):
        return {"priceFilter": {"tickSize": "0.1"}, "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "maxOrderQty": "100"}}

    async def set_trading_stop(self, payload):
        self.calls.append(payload)
        if "stopLoss" in payload:
            self.position["stopLoss"] = payload["stopLoss"]
        if "takeProfit" in payload:
            self.position["takeProfit"] = payload["takeProfit"]
        return {}


def _run(coro):
    return asyncio.run(coro)


def test_manager_breakeven_then_trail_then_close():
    fake = FakeBybit()
    mgr = PositionManager(fake, state_file=None)

    # 1) below 1R: tracked but no trading-stop call
    _run(mgr.tick())
    assert fake.calls == []
    assert len(mgr.states) == 1
    st = next(iter(mgr.states.values()))
    assert st.r_dist == 800.0

    # 2) at ~1.06R: SL moves to breakeven
    fake.last = 46500.0
    _run(mgr.tick())
    assert len(fake.calls) == 1
    assert fake.calls[0]["stopLoss"] == "47350"
    assert fake.calls[0]["takeProfit"] == "45500"
    assert fake.calls[0]["tpslMode"] == "Full"

    # 3) at ~4R: trail tightens to trough + 2xATR(1H) = 44000 + 400 = 44400
    fake.last = 44000.0
    _run(mgr.tick())
    assert len(fake.calls) == 2
    assert fake.calls[1]["stopLoss"] == "44400"
    assert fake.calls[1]["takeProfit"] == "45500"

    # 4) position closes -> state removed
    fake.position["size"] = "0"
    _run(mgr.tick())
    assert len(mgr.states) == 0


# --------------------------------------------------------------------------- HTTP auth (TestClient)
def test_api_auth_and_health(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module

    monkeypatch.setenv("BOT_ADMIN_TOKEN", "test-token-123")
    monkeypatch.setenv("BYBIT_API_KEY", "")
    monkeypatch.setenv("BYBIT_API_SECRET", "")
    monkeypatch.setenv("BYBIT_BASE_URL", "http://127.0.0.1:9")  # closed port -> ping fails fast
    monkeypatch.setenv("STATE_FILE", "")

    with TestClient(app_module.app, raise_server_exceptions=False) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["status"] == "running"
        assert body["bybit_api_ok"] is False
        assert body["bybit_last_ping_at"] is not None

        # no token -> 401
        assert client.get("/status").status_code == 401
        # wrong token -> 401
        assert client.get("/status", headers={"Authorization": "Bearer nope"}).status_code == 401
        # order without token -> 401
        assert client.post("/order", json={"side": "Sell", "qty": 0.01}).status_code == 401

        # correct token but Bybit unreachable -> 502/400 (not 401)
        r = client.get("/status", headers={"Authorization": "Bearer test-token-123"})
        assert r.status_code in (400, 502)

        r = client.post("/cancel", json={"all": False}, headers={"Authorization": "Bearer test-token-123"})
        assert r.status_code == 422
