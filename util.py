"""Small pure helpers: numeric rounding (Bybit tick/qty step), fixed-point formatting, ATR."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from typing import Iterable, Sequence


def to_float(value, default: float = 0.0) -> float:
    """Best-effort float conversion (Bybit returns numbers as strings, '' for empty fields)."""
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def round_to_step(value, step, direction: str = "down") -> float:
    """Round ``value`` to a multiple of ``step``.

    direction: "down" (never exceed), "up" (never below), "nearest".
    """
    d = Decimal(str(value))
    s = Decimal(str(step))
    if s <= 0:
        return float(d)
    rounding = {"down": ROUND_DOWN, "up": ROUND_UP, "nearest": ROUND_HALF_UP}[direction]
    q = (d / s).to_integral_value(rounding=rounding) * s
    return float(q)


def round_to_tick(value, tick, direction: str = "nearest") -> float:
    return round_to_step(value, tick, direction)


def fmt_num(value) -> str:
    """Fixed-point decimal string (no scientific notation, no trailing zeros)."""
    if value is None:
        return ""
    d = Decimal(str(value))
    if d == d.to_integral_value():
        return format(d.quantize(Decimal("1")), "f")
    return format(d.normalize(), "f")


def compute_atr(klines: Sequence[Sequence[str]], period: int = 14, drop_forming: bool = True):
    """Wilder ATR(period) from Bybit V5 kline rows (newest first).

    Bybit kline rows: [startTime, open, high, low, close, volume, turnover].
    The newest row is the candle still forming; with ``drop_forming`` it is
    skipped so the ATR is computed on closed candles only.
    Returns None when there are not enough candles.
    """
    if not klines:
        return None
    rows = list(klines)
    if drop_forming and len(rows) > period + 1:
        rows = rows[1:]
    rows = list(reversed(rows))  # chronological
    if len(rows) < period + 1:
        return None
    prev_close = None
    trs: list[float] = []
    for r in rows:
        high = float(r[2])
        low = float(r[3])
        close = float(r[4])
        if prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
        prev_close = close
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def valid_sl_side(side: str, sl: float, last: float, tick: float) -> bool:
    """A stop loss must sit on the protective side of the current price."""
    if sl is None or sl <= 0 or last <= 0:
        return False
    if side == "Buy":
        return sl < last - tick * 0.5
    return sl > last + tick * 0.5


def valid_tp_side(side: str, tp: float, last: float, tick: float) -> bool:
    if tp is None or tp <= 0 or last <= 0:
        return False
    if side == "Buy":
        return tp > last + tick * 0.5
    return tp < last - tick * 0.5
