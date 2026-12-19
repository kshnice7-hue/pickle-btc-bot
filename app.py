"""PickleBTCBot — lightweight Bybit V5 API server for Render (Singapore / Frankfurt).

Endpoints
    GET  /health          no auth  — server status + last Bybit API ping (keeps free tier awake)
    GET  /status          Bearer   — Unified Trading wallet, positions, open orders, BTCUSDT ticker
    POST /order           Bearer   — limit / market order (optional TP/SL, leverage)
    POST /cancel          Bearer   — cancel one order or all orders for a symbol
    POST /tpsl            Bearer   — set / modify take profit, stop loss, trailing stop
    Background: a 5-second loop moves the stop loss to breakeven at +1R and trails with 2xATR.

Environment variables
    BYBIT_API_KEY      Bybit API key (Unified Trading, Read-Write)
    BYBIT_API_SECRET   Bybit API secret
    BOT_ADMIN_TOKEN    bearer token required for every endpoint except /health

Optional: BYBIT_BASE_URL (default https://api.bybit.com), STATE_FILE, LOG_LEVEL.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

from bybit_client import BybitClient, BybitError
from manager import LOOP_INTERVAL_S, PositionManager
from util import fmt_num, round_to_step, round_to_tick, to_float, valid_sl_side, valid_tp_side

SERVICE_NAME = "pickle-btc-bot"
SERVICE_VERSION = "1.0.0"
DEFAULT_SYMBOL = "BTCUSDT"

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("pickle_bot.app")


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_http(exc: BybitError) -> HTTPException:
    if exc.ret_code is not None:
        return HTTPException(status_code=400, detail=exc.to_dict())
    return HTTPException(status_code=502, detail=exc.to_dict())


# --------------------------------------------------------------------------- request models
class OrderRequest(BaseModel):
    symbol: str = DEFAULT_SYMBOL
    side: str  # Buy / Sell (also accepts long / short)
    order_type: str = "Limit"  # Limit / Market
    qty: str | float | int
    price: str | float | int | None = None
    time_in_force: str | None = None  # default GTC for Limit
    reduce_only: bool = False
    take_profit: str | float | int | None = None
    stop_loss: str | float | int | None = None
    tpsl_mode: str = "Full"
    leverage: str | float | int | None = None  # optional: set leverage before ordering
    position_idx: int = 0
    order_link_id: str | None = None
    tp_trigger_by: str = "LastPrice"
    sl_trigger_by: str = "LastPrice"


class CancelRequest(BaseModel):
    symbol: str = DEFAULT_SYMBOL
    order_id: str | None = None
    order_link_id: str | None = None
    all: bool = False


class TpslRequest(BaseModel):
    symbol: str = DEFAULT_SYMBOL
    take_profit: str | float | int | None = None
    stop_loss: str | float | int | None = None
    trailing_stop: str | float | int | None = None  # price distance (0 cancels)
    tpsl_mode: str = "Full"
    position_idx: int = 0
    tp_trigger_by: str | None = None
    sl_trigger_by: str | None = None
    active_price: str | float | int | None = None


# --------------------------------------------------------------------------- runtime
class BotRuntime:
    def __init__(self) -> None:
        self.started_at = time.time()
        self.base_url = os.environ.get("BYBIT_BASE_URL", "https://api.bybit.com").strip() or "https://api.bybit.com"
        self.client = BybitClient(
            os.environ.get("BYBIT_API_KEY", ""),
            os.environ.get("BYBIT_API_SECRET", ""),
            base_url=self.base_url,
        )
        self.manager = PositionManager(
            self.client,
            state_file=os.environ.get("STATE_FILE", "/tmp/pickle-btc-bot-state.json"),
        )
        self._ping_lock = asyncio.Lock()
        self.last_ping_at: float | None = None
        self.last_ping_ok: bool | None = None
        self.last_ping_latency_ms: int | None = None
        self.last_ping_error: str | None = None
        self.last_ping_server_time_ms: int | None = None
        self._task: asyncio.Task | None = None

    # ---- lifecycle
    async def start(self) -> None:
        self._task = asyncio.create_task(self.manager.run(), name="position-manager-loop")

    async def stop(self) -> None:
        self.manager.stop()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.client.aclose()

    # ---- Bybit ping (server time) used by /health
    async def ping_bybit(self, max_age_s: float = 0.0) -> dict[str, Any]:
        now = time.time()
        if self.last_ping_at is not None and now - self.last_ping_at < max_age_s:
            return self._ping_summary()
        async with self._ping_lock:
            now = time.time()
            if self.last_ping_at is not None and now - self.last_ping_at < max_age_s:
                return self._ping_summary()
            try:
                res = await self.client.ping()
                self.last_ping_ok = True
                self.last_ping_latency_ms = res.get("latency_ms")
                self.last_ping_server_time_ms = res.get("server_time_ms")
                self.last_ping_error = None
            except BybitError as exc:
                self.last_ping_ok = False
                self.last_ping_error = str(exc)
                self.last_ping_latency_ms = None
            except Exception as exc:  # noqa: BLE001
                self.last_ping_ok = False
                self.last_ping_error = f"{type(exc).__name__}: {exc}"
                self.last_ping_latency_ms = None
            self.last_ping_at = time.time()
        return self._ping_summary()

    def _ping_summary(self) -> dict[str, Any]:
        return {
            "bybit_api_ok": bool(self.last_ping_ok),
            "bybit_last_ping_at": _iso(self.last_ping_at),
            "bybit_last_ping_latency_ms": self.last_ping_latency_ms,
            "bybit_last_ping_error": self.last_ping_error,
            "bybit_server_time_ms": self.last_ping_server_time_ms,
        }

    # ---- status
    async def get_status(self, symbol: str) -> dict[str, Any]:
        results = await asyncio.gather(
            self.client.get_wallet_balance("USDT"),
            self.client.get_positions(symbol=symbol),
            self.client.get_open_orders(symbol=symbol),
            self.client.get_ticker(symbol),
            return_exceptions=True,
        )
        wallet_raw, positions_raw, orders_raw, ticker_raw = results
        errors: dict[str, str] = {}
        for name, value in zip(("wallet", "positions", "open_orders", "ticker"), results):
            if isinstance(value, Exception):
                errors[name] = str(value)

        if isinstance(positions_raw, Exception) and isinstance(ticker_raw, Exception):
            first = positions_raw if isinstance(positions_raw, BybitError) else None
            raise first or BybitError(f"Bybit queries failed: {errors}")

        wallet = _summarize_wallet(wallet_raw) if isinstance(wallet_raw, dict) else None
        positions = _summarize_positions(positions_raw) if isinstance(positions_raw, list) else []
        open_orders = _summarize_orders(orders_raw) if isinstance(orders_raw, list) else []
        ticker = _summarize_ticker(ticker_raw) if isinstance(ticker_raw, dict) else None

        atr: dict[str, Any] = {}
        try:
            atr4h = await self.manager.get_atr(symbol, "240")
            atr1h = await self.manager.get_atr(symbol, "60")
            last = ticker["last_price"] if ticker else None
            atr = {
                "4h": round(atr4h, 2) if atr4h is not None else None,
                "4h_pct_of_price": round(atr4h / last * 100, 3) if atr4h and last else None,
                "1h": round(atr1h, 2) if atr1h is not None else None,
                "1h_pct_of_price": round(atr1h / last * 100, 3) if atr1h and last else None,
                "period": 14,
            }
        except Exception as exc:  # noqa: BLE001
            errors["atr"] = str(exc)

        return {
            "ok": not errors,
            "time": _iso(time.time()),
            "symbol": symbol,
            "wallet": wallet,
            "positions": positions,
            "open_orders": open_orders,
            "ticker": ticker,
            "atr": atr,
            "manager": self.manager.snapshot(),
            "bybit": {"base_url": self.base_url, **self._ping_summary()},
            "errors": errors or None,
        }

    # ---- order
    async def place_order(self, req: OrderRequest) -> dict[str, Any]:
        symbol = req.symbol.upper()
        side = {"buy": "Buy", "long": "Buy", "sell": "Sell", "short": "Sell"}.get(req.side.strip().lower())
        if side is None:
            raise HTTPException(status_code=422, detail="side must be Buy/Sell (or long/short)")
        order_type = {"limit": "Limit", "market": "Market"}.get(req.order_type.strip().lower())
        if order_type is None:
            raise HTTPException(status_code=422, detail="order_type must be Limit or Market")

        info = await self.manager.get_instrument(symbol)
        tick = info["tick_size"]
        qty_step = info["qty_step"]
        qty = round_to_step(req.qty, qty_step, "down")
        if qty <= 0 or qty < info["min_qty"] - 1e-12:
            raise HTTPException(
                status_code=422,
                detail=f"qty {req.qty} is smaller than minOrderQty {info['min_qty']} (step {qty_step})",
            )

        price: float | None = None
        if order_type == "Limit":
            if req.price is None:
                raise HTTPException(status_code=422, detail="price is required for Limit orders")
            price = round_to_tick(req.price, tick, "nearest")
            if price <= 0:
                raise HTTPException(status_code=422, detail="price must be positive")
            ref_price = price
        else:
            ref_price = to_float((await self.client.get_ticker(symbol)).get("lastPrice"))

        tp = round_to_tick(req.take_profit, tick, "nearest") if req.take_profit is not None else None
        sl = round_to_tick(req.stop_loss, tick, "nearest") if req.stop_loss is not None else None
        if sl is not None and ref_price > 0:
            if side == "Buy" and sl >= ref_price:
                raise HTTPException(status_code=422, detail=f"stop_loss {sl} must be below {ref_price} for a Buy/long order")
            if side == "Sell" and sl <= ref_price:
                raise HTTPException(status_code=422, detail=f"stop_loss {sl} must be above {ref_price} for a Sell/short order")
        if tp is not None and ref_price > 0:
            if side == "Buy" and tp <= ref_price:
                raise HTTPException(status_code=422, detail=f"take_profit {tp} must be above {ref_price} for a Buy/long order")
            if side == "Sell" and tp >= ref_price:
                raise HTTPException(status_code=422, detail=f"take_profit {tp} must be below {ref_price} for a Sell/short order")

        leverage_applied = None
        if req.leverage is not None:
            lev = to_float(req.leverage)
            if lev < 1 or lev > 100:
                raise HTTPException(status_code=422, detail="leverage must be between 1 and 100")
            lev_str = fmt_num(lev)
            try:
                await self.client.set_leverage(symbol, lev_str)
                leverage_applied = lev_str
            except BybitError as exc:
                if exc.ret_code != 110043:  # 110043 = leverage not modified (same value)
                    raise

        body: dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "qty": fmt_num(qty),
            "positionIdx": int(req.position_idx),
        }
        if order_type == "Limit":
            body["price"] = fmt_num(price)
            body["timeInForce"] = (req.time_in_force or "GTC").upper()
        elif req.time_in_force:
            body["timeInForce"] = req.time_in_force.upper()
        if req.reduce_only:
            body["reduceOnly"] = True
        if req.order_link_id:
            body["orderLinkId"] = req.order_link_id
        if tp is not None or sl is not None:
            body["tpslMode"] = req.tpsl_mode
            if tp is not None:
                body["takeProfit"] = fmt_num(tp)
                body["tpTriggerBy"] = req.tp_trigger_by
            if sl is not None:
                body["stopLoss"] = fmt_num(sl)
                body["slTriggerBy"] = req.sl_trigger_by
            if req.tpsl_mode == "Full":
                body["tpOrderType"] = "Market"
                body["slOrderType"] = "Market"

        result = await self.client.create_order(body)
        self.manager.record_event(
            "order_created", symbol=symbol, side=side, order_type=order_type, qty=fmt_num(qty),
            price=fmt_num(price) if price else None, order_id=result.get("orderId"),
        )
        return {
            "symbol": symbol,
            "side": side,
            "order_type": order_type,
            "qty": fmt_num(qty),
            "price": fmt_num(price) if price else None,
            "take_profit": fmt_num(tp) if tp is not None else None,
            "stop_loss": fmt_num(sl) if sl is not None else None,
            "leverage_applied": leverage_applied,
            "order_id": result.get("orderId"),
            "order_link_id": result.get("orderLinkId"),
            "bybit_request": body,
        }

    # ---- cancel
    async def cancel(self, req: CancelRequest) -> dict[str, Any]:
        symbol = req.symbol.upper()
        if req.all:
            result = await self.client.cancel_all_orders(symbol)
            self.manager.record_event("orders_cancelled_all", symbol=symbol)
            return {"symbol": symbol, "cancelled_all": True, "result": result}
        if not req.order_id and not req.order_link_id:
            raise HTTPException(status_code=422, detail="provide order_id, order_link_id, or all=true")
        body: dict[str, Any] = {"category": "linear", "symbol": symbol}
        if req.order_id:
            body["orderId"] = req.order_id
        else:
            body["orderLinkId"] = req.order_link_id
        result = await self.client.cancel_order(body)
        self.manager.record_event("order_cancelled", symbol=symbol, order_id=req.order_id, order_link_id=req.order_link_id)
        return {"symbol": symbol, "result": result}

    # ---- tpsl
    async def set_tpsl(self, req: TpslRequest) -> dict[str, Any]:
        symbol = req.symbol.upper()
        if req.take_profit is None and req.stop_loss is None and req.trailing_stop is None:
            raise HTTPException(status_code=422, detail="provide at least one of take_profit, stop_loss, trailing_stop")

        positions = await self.client.get_positions(symbol=symbol)
        open_positions = [p for p in positions if to_float(p.get("size")) > 0]
        if not open_positions:
            raise HTTPException(
                status_code=409,
                detail=f"No open position for {symbol} (set TP/SL for a new order via POST /order instead)",
            )
        pos = next((p for p in open_positions if int(p.get("positionIdx") or 0) == int(req.position_idx)), open_positions[0])
        side = str(pos.get("side") or "")
        position_idx = int(pos.get("positionIdx") or 0)
        cur_tp = to_float(pos.get("takeProfit"))
        cur_sl = to_float(pos.get("stopLoss"))

        tick = (await self.manager.get_instrument(symbol))["tick_size"]
        last = to_float((await self.client.get_ticker(symbol)).get("lastPrice"))

        body: dict[str, Any] = {
            "category": "linear",
            "symbol": symbol,
            "tpslMode": req.tpsl_mode,
            "positionIdx": position_idx,
        }

        # stop loss
        new_sl_effective: float | None = None
        if req.stop_loss is not None:
            if to_float(req.stop_loss) == 0:
                body["stopLoss"] = "0"
                new_sl_effective = 0.0
            else:
                sl = round_to_tick(req.stop_loss, tick, "nearest")
                if not valid_sl_side(side, sl, last, tick):
                    raise HTTPException(
                        status_code=422,
                        detail=f"stop_loss {fmt_num(sl)} is on the wrong side of the current price {last} for a {side} position",
                    )
                body["stopLoss"] = fmt_num(sl)
                new_sl_effective = sl
        elif cur_sl > 0:
            body["stopLoss"] = fmt_num(cur_sl)

        # take profit
        new_tp_effective: float | None = None
        if req.take_profit is not None:
            if to_float(req.take_profit) == 0:
                body["takeProfit"] = "0"
                new_tp_effective = 0.0
            else:
                tp = round_to_tick(req.take_profit, tick, "nearest")
                if not valid_tp_side(side, tp, last, tick):
                    raise HTTPException(
                        status_code=422,
                        detail=f"take_profit {fmt_num(tp)} is on the wrong side of the current price {last} for a {side} position",
                    )
                body["takeProfit"] = fmt_num(tp)
                new_tp_effective = tp
        elif cur_tp > 0:
            body["takeProfit"] = fmt_num(cur_tp)

        if req.trailing_stop is not None:
            body["trailingStop"] = fmt_num(round_to_tick(req.trailing_stop, tick, "nearest"))
        if req.tp_trigger_by:
            body["tpTriggerBy"] = req.tp_trigger_by
        if req.sl_trigger_by:
            body["slTriggerBy"] = req.sl_trigger_by
        if req.active_price is not None:
            body["activePrice"] = fmt_num(round_to_tick(req.active_price, tick, "nearest"))

        await self.client.set_trading_stop(body)
        self.manager.note_tpsl(symbol, take_profit=new_tp_effective, stop_loss=new_sl_effective)
        self.manager.record_event("tpsl_updated", symbol=symbol, request=body)
        return {"symbol": symbol, "side": side, "applied": body}


def _summarize_wallet(wallet: dict[str, Any]) -> dict[str, Any] | None:
    if not wallet:
        return None
    coins = []
    for c in wallet.get("coin") or []:
        coins.append(
            {
                "coin": c.get("coin"),
                "equity": c.get("equity"),
                "usd_value": c.get("usdValue"),
                "wallet_balance": c.get("walletBalance"),
                "unrealised_pnl": c.get("unrealisedPnl"),
                "total_position_im": c.get("totalPositionIM"),
                "total_order_im": c.get("totalOrderIM"),
                "total_position_mm": c.get("totalPositionMM"),
                "locked": c.get("locked"),
                "bonus": c.get("bonus"),
            }
        )
    return {
        "account_type": wallet.get("accountType"),
        "total_equity_usd": _num(wallet.get("totalEquity")),
        "total_wallet_balance_usd": _num(wallet.get("totalWalletBalance")),
        "total_margin_balance_usd": _num(wallet.get("totalMarginBalance")),
        "total_available_balance_usd": _num(wallet.get("totalAvailableBalance")),
        "total_perp_upl_usd": _num(wallet.get("totalPerpUPL")),
        "total_initial_margin_usd": _num(wallet.get("totalInitialMargin")),
        "total_maintenance_margin_usd": _num(wallet.get("totalMaintenanceMargin")),
        "account_im_rate": _num(wallet.get("accountIMRate")),
        "account_mm_rate": _num(wallet.get("accountMMRate")),
        "raw_account_fields": {k: v for k, v in wallet.items() if k != "coin"},
        "coins": coins,
    }


_POSITION_KEYS = (
    "symbol", "side", "size", "avgPrice", "positionValue", "leverage", "unrealisedPnl", "curRealisedPnl",
    "takeProfit", "stopLoss", "trailingStop", "liqPrice", "markPrice", "positionIdx", "positionStatus",
    "positionIM", "positionMM", "breakEvenPrice", "createdTime", "updatedTime",
)


def _summarize_positions(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for p in positions:
        if to_float(p.get("size")) <= 0:
            continue
        item = {k: p.get(k) for k in _POSITION_KEYS if k in p}
        item["size_float"] = to_float(p.get("size"))
        item["avg_price_float"] = to_float(p.get("avgPrice"))
        item["unrealised_pnl_float"] = to_float(p.get("unrealisedPnl"))
        out.append(item)
    return out


_ORDER_KEYS = (
    "orderId", "orderLinkId", "symbol", "side", "orderType", "price", "qty", "leavesQty", "cumExecQty",
    "orderStatus", "timeInForce", "reduceOnly", "takeProfit", "stopLoss", "triggerPrice", "stopOrderType",
    "positionIdx", "createdTime", "updatedTime",
)


def _summarize_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: o.get(k) for k in _ORDER_KEYS if k in o} for o in orders]


def _summarize_ticker(t: dict[str, Any]) -> dict[str, Any] | None:
    if not t:
        return None
    funding = _num(t.get("fundingRate"))
    pct24 = _num(t.get("price24hPcnt"))
    return {
        "symbol": t.get("symbol"),
        "last_price": _num(t.get("lastPrice")),
        "mark_price": _num(t.get("markPrice")),
        "index_price": _num(t.get("indexPrice")),
        "bid1_price": _num(t.get("bid1Price")),
        "ask1_price": _num(t.get("ask1Price")),
        "price_24h_pct": round(pct24 * 100, 3) if pct24 is not None else None,
        "funding_rate_pct": round(funding * 100, 4) if funding is not None else None,
        "next_funding_time_ms": _num(t.get("nextFundingTime")),
        "high_24h": _num(t.get("highPrice24h")),
        "low_24h": _num(t.get("lowPrice24h")),
    }


# --------------------------------------------------------------------------- FastAPI app
@asynccontextmanager
async def lifespan(app: FastAPI):
    runtime = BotRuntime()
    app.state.bot = runtime
    await runtime.start()
    log.info("%s v%s started (bybit_base=%s, credentials_configured=%s)", SERVICE_NAME, SERVICE_VERSION, runtime.base_url, runtime.client.signed)
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(title="PickleBTCBot API", version=SERVICE_VERSION, lifespan=lifespan, docs_url="/docs", redoc_url=None)


def require_admin(authorization: Optional[str] = Header(default=None)) -> None:
    token = os.environ.get("BOT_ADMIN_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="BOT_ADMIN_TOKEN is not configured on the server")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Authorization: Bearer <BOT_ADMIN_TOKEN>")
    provided = authorization.split(" ", 1)[1].strip()
    if not hmac.compare_digest(provided.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin token")


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "endpoints": {
            "GET /health": "no auth — server status + last Bybit API ping",
            "GET /status": "Bearer — wallet, positions, open orders, ticker, ATR, manager state",
            "POST /order": "Bearer — place limit/market order",
            "POST /cancel": "Bearer — cancel order(s)",
            "POST /tpsl": "Bearer — set take profit / stop loss / trailing stop",
            "GET /docs": "OpenAPI docs",
        },
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    bot: BotRuntime = app.state.bot
    ping = await bot.ping_bybit(max_age_s=5.0)
    body = {
        "ok": True,
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "status": "running",
        "time": _iso(time.time()),
        "uptime_seconds": round(time.time() - bot.started_at, 1),
        "credentials_configured": bot.client.signed,
        **ping,
        "manager": {
            "loop_alive": bot.manager.loop_alive,
            "loop_interval_seconds": LOOP_INTERVAL_S,
            "last_tick_at": _iso(bot.manager.last_tick_at),
            "tick_count": bot.manager.tick_count,
            "last_tick_error": bot.manager.last_tick_error,
            "tracking_positions": len(bot.manager.states),
        },
    }
    # Always 200 while the process is alive so Render never restart-loops on a Bybit blip;
    # bybit_api_ok tells whether the last Bybit ping succeeded (e.g. false on HTTP 403).
    return body


@app.get("/status")
async def status(symbol: str = Query(default=DEFAULT_SYMBOL), _: None = Depends(require_admin)) -> dict[str, Any]:
    bot: BotRuntime = app.state.bot
    try:
        return await bot.get_status(symbol.upper())
    except BybitError as exc:
        raise _to_http(exc) from exc


@app.get("/public-status")
async def public_status(symbol: str = Query(default=DEFAULT_SYMBOL)) -> dict[str, Any]:
    bot: BotRuntime = app.state.bot
    try:
        return await bot.get_status(symbol.upper())
    except BybitError as exc:
        raise _to_http(exc) from exc


@app.post("/order")
async def order(req: OrderRequest, _: None = Depends(require_admin)) -> dict[str, Any]:
    bot: BotRuntime = app.state.bot
    try:
        result = await bot.place_order(req)
    except BybitError as exc:
        raise _to_http(exc) from exc
    return {"ok": True, **result}


@app.post("/cancel")
async def cancel(req: CancelRequest, _: None = Depends(require_admin)) -> dict[str, Any]:
    bot: BotRuntime = app.state.bot
    try:
        result = await bot.cancel(req)
    except BybitError as exc:
        raise _to_http(exc) from exc
    return {"ok": True, **result}


@app.post("/tpsl")
async def tpsl(req: TpslRequest, _: None = Depends(require_admin)) -> dict[str, Any]:
    bot: BotRuntime = app.state.bot
    try:
        result = await bot.set_tpsl(req)
    except BybitError as exc:
        raise _to_http(exc) from exc
    return {"ok": True, **result}
