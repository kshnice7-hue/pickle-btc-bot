"""Pure decision logic for the 5-second position manager (no I/O, easy to test).

Rules (per the PickleBTCBot brief):
- While a position is open, the exchange-side stop loss (and take profit) must
  always exist.
- Once unrealised profit reaches >= 1R (R = |entry - initial stop|), move the
  stop loss to breakeven and start trailing with 2 x ATR(4H).
- Once profit reaches >= 2R, tighten the trail to 2 x ATR(1H).
- The stop loss is never loosened (only moved toward profit), and small changes
  below a minimum improvement threshold are skipped to avoid API spam.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from util import fmt_num, round_to_tick, valid_sl_side, valid_tp_side


@dataclass
class Decision:
    stop_loss: float | None = None      # new stop loss to send to the exchange
    take_profit: float | None = None    # existing TP to pass back (never canceled by omission)
    restore_tp: bool = False            # True when an exchange TP is missing and must be re-attached
    profit_r: float = 0.0
    be_reached: bool = False
    reasons: list[str] = field(default_factory=list)

    def changed(self) -> bool:
        return self.stop_loss is not None or self.restore_tp


def decide_position_update(
    *,
    side: str,
    entry: float,
    last: float,
    sl_exchange: float,
    tp_exchange: float,
    state_sl: float,
    state_tp: float,
    initial_sl: float,
    r_dist: float,
    peak: float,
    trough: float,
    atr4h: float | None,
    atr1h: float | None,
    tick_size: float,
    trail_mult: float = 2.0,
    be_trigger_r: float = 1.0,
    tight_trigger_r: float = 2.0,
    min_improve_ratio: float = 0.0005,
) -> Decision:
    """Return the stop-loss / take-profit changes (if any) for one open position."""
    d = 1.0 if side == "Buy" else -1.0
    out = Decision()
    if entry <= 0 or last <= 0 or r_dist <= 0:
        return out

    profit_r = (last - entry) * d / r_dist
    out.profit_r = profit_r
    out.be_reached = profit_r >= be_trigger_r

    cur_sl = sl_exchange if sl_exchange > 0 else state_sl
    tp_to_preserve = tp_exchange if tp_exchange > 0 else state_tp

    # Rounding direction for stop losses: away from the market (slightly looser)
    # so a tick-level rounding never causes an instant stop-out.
    sl_round_dir = "down" if side == "Buy" else "up"

    # ---- A) Exchange-side stop loss must always exist --------------------
    if cur_sl <= 0:
        cand = round_to_tick(initial_sl, tick_size, sl_round_dir)
        if valid_sl_side(side, cand, last, tick_size):
            out.stop_loss = cand
            out.reasons.append(f"attach_missing_sl={fmt_num(cand)}")
        cur_sl = 0.0

    # ---- B) Breakeven + 2xATR trailing once >= 1R -----------------------
    if profit_r >= be_trigger_r:
        candidates = [entry]  # breakeven
        if atr4h and atr4h > 0:
            trail4 = peak - trail_mult * atr4h if d > 0 else trough + trail_mult * atr4h
            candidates.append(trail4)
        if profit_r >= tight_trigger_r and atr1h and atr1h > 0:
            trail1 = peak - trail_mult * atr1h if d > 0 else trough + trail_mult * atr1h
            candidates.append(trail1)

        target = max(candidates) if d > 0 else min(candidates)
        target = round_to_tick(target, tick_size, sl_round_dir)

        if valid_sl_side(side, target, last, tick_size):
            if cur_sl <= 0:
                if out.stop_loss is None or (target > out.stop_loss if d > 0 else target < out.stop_loss):
                    out.stop_loss = target
                    out.reasons.append(f"profit {profit_r:.2f}R -> SL {fmt_num(target)} (was none)")
            else:
                improve = (target - cur_sl) if d > 0 else (cur_sl - target)
                min_improve = max(tick_size * 2, last * min_improve_ratio)
                if improve >= min_improve:
                    out.stop_loss = target
                    at_be = abs(target - entry) <= max(tick_size * 2, last * 0.0002)
                    label = "breakeven" if at_be else "trail"
                    out.reasons.append(f"{label} {profit_r:.2f}R -> SL {fmt_num(target)}")

    # ---- C) Restore a take profit that vanished from the exchange -------
    if tp_exchange <= 0 and state_tp > 0 and valid_tp_side(side, state_tp, last, tick_size):
        out.take_profit = state_tp
        out.restore_tp = True
        out.reasons.append(f"restore_missing_tp={fmt_num(state_tp)}")
    elif tp_to_preserve > 0:
        # Always pass the existing TP back when we touch the stop loss so it is never cancelled.
        out.take_profit = tp_to_preserve

    return out
