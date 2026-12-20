"""5-second position manager: breakeven at +1R, 2xATR trailing stop on an existing SL.

The loop queries open USDT-margined linear positions from Bybit, updates the
exchange-side stop loss when the rules say so, and never loosens an existing
stop loss. A stop loss that is absent from the exchange is respected (manual
clear via POST /tpsl stop_loss=0) and never re-attached. All state is also
mirrored to a small JSON file (best effort, since Render's free filesystem is
ephemeral).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from bybit_client import BybitClient, BybitError
from decision import decide_position_update
from util import compute_atr, fmt_num, round_to_tick, to_float, valid_sl_side

log = logging.getLogger("pickle_bot.manager")

LOOP_INTERVAL_S = 5.0
ATR_TTL_S = 60.0
INSTRUMENT_TTL_S = 3600.0

TRAIL_MULT = 2.0          # trailing distance = 2 x ATR
BE_TRIGGER_R = 1.0        # move SL to breakeven once profit >= 1R
TIGHT_TRIGGER_R = 2.0     # tighten trail to 2 x ATR(1H) once profit >= 2R
MIN_IMPROVE_RATIO = 0.0005  # ignore SL moves smaller than 0.05% of price
ATR_PERIOD = 14
DEFAULT_STOP_ATR_MULT = 1.5  # fallback initial stop when the exchange has none
MAX_EVENTS = 120


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class PositionState:
    key: str
    symbol: str
    side: str
    entry: float
    r_dist: float
    initial_sl: float
    sl: float = 0.0
    tp: float = 0.0
    peak: float = 0.0
    trough: float = 0.0
    be_moved: bool = False
    created_time: str = ""
    last_action_at: float = 0.0
    last_action: str = ""

    def to_public(self) -> dict[str, Any]:
        d = asdict(self)
        d["last_action_at"] = _iso(self.last_action_at) if self.last_action_at else None
        return d


class PositionManager:
    def __init__(
        self,
        client: BybitClient,
        *,
        state_file: str | None = None,
        trail_mult: float = TRAIL_MULT,
        be_trigger_r: float = BE_TRIGGER_R,
        tight_trigger_r: float = TIGHT_TRIGGER_R,
        loop_interval: float = LOOP_INTERVAL_S,
    ):
        self.client = client
        self.state_file = state_file
        self.trail_mult = trail_mult
        self.be_trigger_r = be_trigger_r
        self.tight_trigger_r = tight_trigger_r
        self.loop_interval = loop_interval

        self.states: dict[str, PositionState] = {}
        self.atr_cache: dict[tuple[str, str], tuple[float, float | None]] = {}
        self.instrument_cache: dict[str, tuple[float, dict[str, float]]] = {}
        self.events: list[dict[str, Any]] = []

        self.loop_alive = False
        self.last_tick_at: float | None = None
        self.last_tick_error: str | None = None
        self.tick_count = 0
        self._stop_event: asyncio.Event | None = None
        self._load_state()

    # ------------------------------------------------------------------ events
    def record_event(self, kind: str, **data: Any) -> None:
        ev = {"time": _iso(time.time()), "type": kind, **data}
        self.events.append(ev)
        if len(self.events) > MAX_EVENTS:
            self.events = self.events[-MAX_EVENTS:]
        log.info("event %s %s", kind, json.dumps(data, ensure_ascii=False, default=str))

    # ------------------------------------------------------------------ persistence
    def _load_state(self) -> None:
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            for item in raw.get("states", []):
                st = PositionState(**item)
                self.states[st.key] = st
            log.info("loaded %d position state(s) from %s", len(self.states), self.state_file)
        except Exception as exc:  # noqa: BLE001 - best effort only
            log.warning("could not load state file %s: %s", self.state_file, exc)

    def _save_state(self) -> None:
        if not self.state_file:
            return
        try:
            tmp = f"{self.state_file}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"saved_at": _iso(time.time()), "states": [asdict(s) for s in self.states.values()]}, fh, ensure_ascii=False)
            os.replace(tmp, self.state_file)
        except Exception as exc:  # noqa: BLE001 - best effort only
            log.debug("could not save state file %s: %s", self.state_file, exc)

    # ------------------------------------------------------------------ market data helpers
    async def get_instrument(self, symbol: str) -> dict[str, float]:
        symbol = symbol.upper()
        now = time.time()
        cached = self.instrument_cache.get(symbol)
        if cached and now - cached[0] < INSTRUMENT_TTL_S:
            return cached[1]
        inst = await self.client.get_instrument(symbol)
        price_filter = inst.get("priceFilter") or {}
        lot_filter = inst.get("lotSizeFilter") or {}
        info = {
            "tick_size": to_float(price_filter.get("tickSize"), 0.1),
            "qty_step": to_float(lot_filter.get("qtyStep"), 0.001),
            "min_qty": to_float(lot_filter.get("minOrderQty"), 0.001),
            "max_qty": to_float(lot_filter.get("maxOrderQty"), 0.0),
        }
        if info["tick_size"] <= 0:
            info["tick_size"] = 0.1
        if info["qty_step"] <= 0:
            info["qty_step"] = 0.001
        self.instrument_cache[symbol] = (now, info)
        return info

    async def get_atr(self, symbol: str, interval: str, period: int = ATR_PERIOD) -> float | None:
        symbol = symbol.upper()
        key = (symbol, str(interval))
        now = time.time()
        cached = self.atr_cache.get(key)
        if cached and now - cached[0] < ATR_TTL_S:
            return cached[1]
        klines = await self.client.get_klines(symbol, str(interval), limit=period + 5)
        atr = compute_atr(klines, period=period, drop_forming=True)
        self.atr_cache[key] = (now, atr)
        return atr

    # ------------------------------------------------------------------ main loop
    async def run(self) -> None:
        self.loop_alive = True
        self._stop_event = asyncio.Event()
        try:
            await asyncio.sleep(2.0)  # let the web server finish starting
            while not self._stop_event.is_set():
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - loop must never die
                    self.last_tick_error = f"{type(exc).__name__}: {exc}"
                    log.exception("position manager tick failed")
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.loop_interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.loop_alive = False

    def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()

    async def tick(self) -> None:
        self.last_tick_at = time.time()
        self.tick_count += 1
        self.last_tick_error = None
        if not self.client.signed:
            return

        positions = await self.client.get_positions(settle_coin="USDT")
        open_positions = [p for p in positions if to_float(p.get("size")) > 0]

        open_keys: set[str] = set()
        for pos in open_positions:
            key = self._position_key(pos)
            open_keys.add(key)
            await self._manage_position(pos, key)

        closed = False
        for k in list(self.states):
            if k not in open_keys:
                st = self.states.pop(k)
                closed = True
                self.record_event("position_closed", symbol=st.symbol, side=st.side, entry=st.entry)

        if open_keys or closed:
            self._save_state()

    @staticmethod
    def _position_key(pos: dict[str, Any]) -> str:
        return f"{pos.get('symbol')}:{pos.get('positionIdx', 0)}:{pos.get('side')}:{pos.get('createdTime', '')}"

    async def _manage_position(self, pos: dict[str, Any], key: str) -> None:
        symbol = str(pos.get("symbol") or "BTCUSDT")
        side = str(pos.get("side") or "")
        if side not in ("Buy", "Sell"):
            return
        entry = to_float(pos.get("avgPrice"))
        size = to_float(pos.get("size"))
        sl_ex = to_float(pos.get("stopLoss"))
        tp_ex = to_float(pos.get("takeProfit"))
        position_idx = int(pos.get("positionIdx") or 0)
        created_time = str(pos.get("createdTime") or "")

        ticker = await self.client.get_ticker(symbol)
        last = to_float(ticker.get("lastPrice"))
        if last <= 0 or entry <= 0:
            return

        info = await self.get_instrument(symbol)
        tick = info["tick_size"]
        atr4h = await self.get_atr(symbol, "240")
        atr1h = await self.get_atr(symbol, "60")

        state = self.states.get(key)
        if state is not None and abs(state.entry - entry) / entry > 0.01:
            # Entry drifted >1%: treat as a new position (old state is stale).
            state = None

        if state is None:
            if sl_ex > 0:
                init_sl = sl_ex
            elif atr4h:
                init_sl = entry - DEFAULT_STOP_ATR_MULT * atr4h if side == "Buy" else entry + DEFAULT_STOP_ATR_MULT * atr4h
            else:
                init_sl = entry * (0.99 if side == "Buy" else 1.01)
            init_sl = round_to_tick(init_sl, tick, "down" if side == "Buy" else "up")
            r_dist = abs(entry - init_sl)
            if r_dist <= 0:
                r_dist = entry * 0.01
            state = PositionState(
                key=key,
                symbol=symbol,
                side=side,
                entry=entry,
                r_dist=r_dist,
                initial_sl=init_sl,
                sl=sl_ex,
                tp=tp_ex,
                peak=last if side == "Buy" else 0.0,
                trough=last if side == "Sell" else 0.0,
                created_time=created_time,
            )
            self.states[key] = state
            self.record_event(
                "position_tracked",
                symbol=symbol,
                side=side,
                entry=entry,
                size=size,
                initial_sl=init_sl,
                r_dist=round(r_dist, 4),
                atr4h=round(atr4h, 2) if atr4h else None,
                atr1h=round(atr1h, 2) if atr1h else None,
            )

        # Refresh exchange-derived fields
        state.entry = entry
        state.sl = sl_ex
        state.tp = tp_ex
        if side == "Buy":
            state.peak = max(state.peak if state.peak > 0 else last, last)
        else:
            state.trough = min(state.trough if state.trough > 0 else last, last)

        decision = decide_position_update(
            side=side,
            entry=entry,
            last=last,
            sl_exchange=sl_ex,
            tp_exchange=tp_ex,
            state_sl=state.sl,
            state_tp=state.tp,
            initial_sl=state.initial_sl,
            r_dist=state.r_dist,
            peak=state.peak,
            trough=state.trough,
            atr4h=atr4h,
            atr1h=atr1h,
            tick_size=tick,
            trail_mult=self.trail_mult,
            be_trigger_r=self.be_trigger_r,
            tight_trigger_r=self.tight_trigger_r,
            min_improve_ratio=MIN_IMPROVE_RATIO,
        )

        if not decision.changed():
            return

        payload: dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "tpslMode": "Full",
            "positionIdx": position_idx,
        }
        if decision.stop_loss is not None:
            if not valid_sl_side(side, decision.stop_loss, last, tick):
                self.record_event("sl_skipped_invalid_side", symbol=symbol, side=side, candidate=decision.stop_loss, last=last)
                return
            payload["stopLoss"] = fmt_num(decision.stop_loss)
        if decision.take_profit is not None and decision.take_profit > 0:
            payload["takeProfit"] = fmt_num(decision.take_profit)

        try:
            await self.client.set_trading_stop(payload)
        except BybitError as exc:
            self.record_event("sl_update_failed", symbol=symbol, side=side, error=str(exc), request=payload)
            return

        if decision.stop_loss is not None:
            state.sl = decision.stop_loss
            d = 1.0 if side == "Buy" else -1.0
            if (state.sl - entry) * d >= 0:
                state.be_moved = True
        if decision.restore_tp and decision.take_profit:
            state.tp = decision.take_profit
        state.last_action_at = time.time()
        state.last_action = "; ".join(decision.reasons)
        self.record_event(
            "sl_updated",
            symbol=symbol,
            side=side,
            new_sl=decision.stop_loss,
            take_profit=decision.take_profit,
            profit_r=round(decision.profit_r, 3),
            reasons=decision.reasons,
        )

    # ------------------------------------------------------------------ API hooks
    def note_tpsl(self, symbol: str, take_profit: float | None = None, stop_loss: float | None = None) -> None:
        """Keep manager state in sync after a manual POST /tpsl change."""
        symbol = symbol.upper()
        for st in self.states.values():
            if st.symbol != symbol:
                continue
            if take_profit is not None:
                st.tp = take_profit
            if stop_loss is not None:
                st.sl = stop_loss

    def snapshot(self) -> dict[str, Any]:
        return {
            "loop_alive": self.loop_alive,
            "loop_interval_seconds": self.loop_interval,
            "last_tick_at": _iso(self.last_tick_at),
            "tick_count": self.tick_count,
            "last_tick_error": self.last_tick_error,
            "parameters": {
                "trail_atr_multiple": self.trail_mult,
                "breakeven_trigger_r": self.be_trigger_r,
                "tight_trail_trigger_r": self.tight_trigger_r,
                "atr_period": ATR_PERIOD,
                "atr_intervals": ["240", "60"],
                "min_improve_ratio": MIN_IMPROVE_RATIO,
            },
            "tracking": [s.to_public() for s in self.states.values()],
            "recent_events": self.events[-25:],
        }
