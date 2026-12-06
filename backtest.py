"""The simulator.

Signals are evaluated on the strategy timeframe; every fill and exit is
simulated on 1-minute bars so stops and targets are checked with minute
precision. Assumptions are deliberately conservative:

* Market orders fill at the open of the first 1-minute bar after the signal
  bar closes, plus slippage.
* Stop orders (entries and stop-losses) that gap through fill at the open,
  otherwise at the stop price; slippage applies.
* Limit orders (limit entries and profit targets) only fill if price trades
  THROUGH the limit by at least one tick. No slippage.
* If a stop and a target are both touched inside the same minute, the stop
  is assumed to have been hit first.
* On the bar a stop/limit entry fills, only the stop-loss is checked.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import numpy as np

from .contracts import get_contract, hhmm_to_minutes
from .data import build_signal_bars, load_minutes, to_msess, window
from .expr import EvalContext, ExprError
from .spec import Distance, Strategy
from . import stats as stats_mod


@dataclass
class Trade:
    side: int
    entry_ts: int
    entry_price: float
    exit_ts: int
    exit_price: float
    reason: str
    contracts: int
    points: float
    pnl: float
    commission: float
    mae: float
    mfe: float
    minutes: int
    sdate: int


@dataclass
class Result:
    trades: list[Trade]
    stats: dict
    equity: list[list]
    warnings: list[str] = field(default_factory=list)
    runtime_ms: int = 0


def _dist_value(d: Distance | None, ctx: EvalContext, cache: dict) -> np.ndarray | None:
    """Per-signal-bar array used to compute a distance or price level."""
    if d is None:
        return None
    if d.type == "atr":
        key = ("atr", d.atr_length)
        if key not in cache:
            cache[key] = ctx.eval(f"atr({d.atr_length})").to_numpy(float)
        return cache[key] * d.value
    if d.type == "price":
        return ctx.eval_num(d.price)
    return None


def _distance(d: Distance, arr, k: int, fill: float, tick: float, init_stop_dist: float | None) -> float:
    if d.type == "points":
        return d.value
    if d.type == "ticks":
        return d.value * tick
    if d.type == "percent":
        return fill * d.value / 100.0
    if d.type == "atr":
        return float(arr[k])
    if d.type == "r":
        return (init_stop_dist or np.nan) * d.value
    raise ValueError(d.type)


def _round_tick(p: float, tick: float) -> float:
    return round(round(p / tick) * tick, 10)


def run(strategy: Strategy) -> Result:
    t0 = time.time()
    c = get_contract(strategy.symbol)
    tick = c.tick_size
    slip = strategy.slippage_ticks * tick
    comm = c.commission_per_side if strategy.commission_per_side is None else strategy.commission_per_side
    qty = strategy.contracts
    warnings: list[str] = []

    all_minutes = load_minutes(c.data_symbol)
    m = window(all_minutes, strategy.start and str(strategy.start), strategy.end and str(strategy.end))
    if len(m) == 0:
        raise ExprError("No price data in that date range.")
    tf = strategy.tf_minutes
    sig = build_signal_bars(m, tf, c.rth_open)
    ctx = EvalContext(m, sig, c)
    nb = len(sig.frame)

    if strategy.target and strategy.target.type == "r" and not strategy.stop:
        raise ExprError("A target of type 'r' needs a stop.")
    if strategy.breakeven_after and strategy.breakeven_after.type == "r" and not strategy.stop:
        raise ExprError("breakeven_after of type 'r' needs a stop.")

    # --- signal filters -------------------------------------------------
    allowed = sig.act_idx >= 0
    if strategy.entry_window:
        a = hhmm_to_minutes(strategy.entry_window.start)
        b = hhmm_to_minutes(strategy.entry_window.end)
        cm = sig.close_mod
        allowed &= ((cm >= a) & (cm <= b)) if a <= b else ((cm >= a) | (cm <= b))
    if strategy.days is not None:
        allowed &= np.isin(sig.frame["dow"].to_numpy(), strategy.days)
    exit_msess = to_msess(hhmm_to_minutes(strategy.exit_time)) if strategy.exit_time else None
    if exit_msess is not None:
        act_safe = np.where(sig.act_idx >= 0, sig.act_idx, 0)
        allowed &= m.msess[act_safe] < exit_msess

    long_sig = ctx.eval_bool(strategy.long_entry) & allowed if strategy.long_entry else np.zeros(nb, bool)
    short_sig = ctx.eval_bool(strategy.short_entry) & allowed if strategy.short_entry else np.zeros(nb, bool)

    long_px = ctx.eval_num(strategy.long_order.price) if strategy.long_order.type != "market" and strategy.long_entry else None
    short_px = ctx.eval_num(strategy.short_order.price) if strategy.short_order.type != "market" and strategy.short_entry else None

    dcache: dict = {}
    stop_arr = _dist_value(strategy.stop, ctx, dcache)
    tgt_arr = _dist_value(strategy.target, ctx, dcache)
    trail_arr = _dist_value(strategy.trailing_stop, ctx, dcache)
    be_arr = _dist_value(strategy.breakeven_after, ctx, dcache)

    n = len(m)
    long_exit_at = np.zeros(n, bool)
    short_exit_at = np.zeros(n, bool)
    if strategy.long_exit:
        f = ctx.eval_bool(strategy.long_exit) & (sig.act_idx >= 0)
        long_exit_at[sig.act_idx[f]] = True
    if strategy.short_exit:
        f = ctx.eval_bool(strategy.short_exit) & (sig.act_idx >= 0)
        short_exit_at[sig.act_idx[f]] = True

    entry_bars = np.flatnonzero(long_sig | short_sig)
    entry_minutes = sig.act_idx[entry_bars]

    O, H, L, C = m.open, m.high, m.low, m.close
    msess, sdate, sess_last, ts = m.msess, m.sdate, m.session_last, m.ts
    max_per_day = strategy.max_trades_per_day
    max_minutes = strategy.max_bars_in_trade * tf if strategy.max_bars_in_trade else None

    trades: list[Trade] = []
    trades_today: dict[int, int] = {}
    bad_stop = 0

    pos = 0
    entry_px = stop = target = trail_dist = be_dist = np.nan
    init_stop_dist = None
    entry_i = 0
    best = worst = 0.0
    be_done = False
    pending = None  # list of (side, type, price, expires_before_i, sig_k)

    def close_trade(i: int, px: float, reason: str):
        nonlocal pos
        pts = (px - entry_px) * pos
        commission = comm * 2 * qty
        pnl = pts * c.point_value * qty - commission
        mae = min((worst - entry_px) * pos, pts, 0.0)
        mfe = max((best - entry_px) * pos, pts, 0.0)
        trades.append(Trade(pos, int(ts[entry_i]), float(entry_px), int(ts[i]), float(px), reason, qty,
                            float(pts), float(pnl), float(commission), float(mae), float(mfe),
                            int((ts[i] - ts[entry_i]) // 60_000_000_000) + 1, int(sdate[entry_i])))
        pos = 0

    def open_trade(i: int, side: int, px: float, k: int, order_type: str):
        nonlocal pos, entry_px, stop, target, trail_dist, be_dist, init_stop_dist, entry_i, best, worst, be_done, bad_stop
        pos, entry_px, entry_i = side, px, i
        best = worst = px
        be_done = False
        stop = target = trail_dist = be_dist = np.nan
        init_stop_dist = None
        s = strategy
        if s.stop:
            if s.stop.type == "price":
                stop = _round_tick(float(stop_arr[k]), tick)
            else:
                stop = _round_tick(px - side * _distance(s.stop, stop_arr, k, px, tick, None), tick)
            if np.isfinite(stop):
                init_stop_dist = abs(px - stop)
                if (side > 0 and stop >= px) or (side < 0 and stop <= px):
                    bad_stop += 1
        if s.target:
            if s.target.type == "price":
                target = _round_tick(float(tgt_arr[k]), tick)
            else:
                target = _round_tick(px + side * _distance(s.target, tgt_arr, k, px, tick, init_stop_dist), tick)
        if s.trailing_stop:
            trail_dist = _distance(s.trailing_stop, trail_arr, k, px, tick, None)
            tstop = _round_tick(px - side * trail_dist, tick)
            if np.isfinite(tstop):
                stop = tstop if not np.isfinite(stop) else (max(stop, tstop) if side > 0 else min(stop, tstop))
        if s.breakeven_after:
            if s.breakeven_after.type == "price":
                be_dist = abs(float(be_arr[k]) - px)
            else:
                be_dist = _distance(s.breakeven_after, be_arr, k, px, tick, init_stop_dist)
        trades_today[int(sdate[i])] = trades_today.get(int(sdate[i]), 0) + 1

    def check_stop_target(i: int, allow_target: bool, use_open: bool) -> bool:
        """Returns True if the position was closed on bar i."""
        o = O[i] if use_open else None
        if pos > 0:
            if np.isfinite(stop):
                if o is not None and o <= stop:
                    close_trade(i, o - slip, _stop_reason()); return True
                if L[i] <= stop:
                    close_trade(i, stop - slip, _stop_reason()); return True
            if allow_target and np.isfinite(target):
                if o is not None and o >= target:
                    close_trade(i, o, "target"); return True
                if H[i] >= target + tick:
                    close_trade(i, target, "target"); return True
        else:
            if np.isfinite(stop):
                if o is not None and o >= stop:
                    close_trade(i, o + slip, _stop_reason()); return True
                if H[i] >= stop:
                    close_trade(i, stop + slip, _stop_reason()); return True
            if allow_target and np.isfinite(target):
                if o is not None and o <= target:
                    close_trade(i, o, "target"); return True
                if L[i] <= target - tick:
                    close_trade(i, target, "target"); return True
        return False

    def _stop_reason() -> str:
        if be_done and abs(stop - entry_px) < 1e-9:
            return "breakeven"
        if np.isfinite(trail_dist) and (init_stop_dist is None or abs(abs(entry_px - stop) - init_stop_dist) > 1e-9):
            return "trailing_stop"
        return "stop"

    def update_after_bar(i: int):
        nonlocal stop, best, worst, be_done
        if pos > 0:
            best = max(best, H[i]); worst = min(worst, L[i])
            if np.isfinite(be_dist) and not be_done and best - entry_px >= be_dist:
                stop = entry_px if not np.isfinite(stop) else max(stop, entry_px); be_done = True
            if np.isfinite(trail_dist):
                t = _round_tick(best - trail_dist, tick)
                stop = t if not np.isfinite(stop) else max(stop, t)
        else:
            best = min(best, L[i]); worst = max(worst, H[i])
            if np.isfinite(be_dist) and not be_done and entry_px - best >= be_dist:
                stop = entry_px if not np.isfinite(stop) else min(stop, entry_px); be_done = True
            if np.isfinite(trail_dist):
                t = _round_tick(best + trail_dist, tick)
                stop = t if not np.isfinite(stop) else min(stop, t)

    def make_order(side: int, k: int, i: int):
        order = strategy.long_order if side > 0 else strategy.short_order
        if order.type == "market":
            return (side, "market", np.nan, i + 1, k)
        px_arr = long_px if side > 0 else short_px
        px = float(px_arr[k])
        if not np.isfinite(px):
            return None
        last_k = min(k + order.valid_bars, nb - 1)
        return (side, order.type, _round_tick(px, tick), int(sig.last_idx[last_k]) + 1, k)

    def try_new_signal(i: int):
        nonlocal pending
        k = sig_at_minute.get(i)
        if k is None:
            return
        if max_per_day and trades_today.get(int(sdate[i]), 0) >= max_per_day:
            return
        orders = []
        if long_sig[k]:
            orders.append(make_order(1, k, i))
        if short_sig[k]:
            orders.append(make_order(-1, k, i))
        orders = [o for o in orders if o is not None]
        if len(orders) == 2 and any(o[1] == "market" for o in orders):
            return  # long and short market signals on the same bar: stand aside
        pending = orders or None

    def fill_price(order, i: int):
        side, typ, px, _, _ = order
        o = O[i]
        if typ == "market":
            return o + side * slip
        if typ == "stop":
            if side > 0:
                if o >= px: return o + slip
                if H[i] >= px: return px + slip
            else:
                if o <= px: return o - slip
                if L[i] <= px: return px - slip
            return None
        if side > 0:  # limit
            if o <= px: return o
            if L[i] <= px - tick: return px
        else:
            if o >= px: return o
            if H[i] >= px + tick: return px
        return None

    def try_fill(i: int) -> bool:
        """Working orders are one-cancels-other: the first to fill wins."""
        nonlocal pending
        fills = []
        for order in pending:
            f = fill_price(order, i)
            if f is not None:
                ref = order[2] if order[1] != "market" else O[i]
                fills.append((abs(ref - O[i]), order, f))
        if not fills:
            return False
        fills.sort(key=lambda x: x[0])  # both triggered in one minute: assume the one nearer the open came first
        _, order, fill = fills[0]
        side, typ, _, _, k = order
        pending = None
        open_trade(i, side, float(fill), k, typ)
        at_open = typ == "market" or abs(fill - O[i]) <= slip + 1e-9
        if not check_stop_target(i, allow_target=at_open, use_open=False):
            update_after_bar(i)
        return True

    sig_at_minute = {int(sig.act_idx[k]): int(k) for k in entry_bars}

    i = 0
    ptr = 0
    n_entries = len(entry_minutes)
    while i < n:
        if pos == 0 and pending is None:
            while ptr < n_entries and entry_minutes[ptr] < i:
                ptr += 1
            if ptr >= n_entries:
                break
            i = int(entry_minutes[ptr])

        if pos != 0:
            done = False
            ex_flag = long_exit_at[i] if pos > 0 else short_exit_at[i]
            if ex_flag and i > entry_i:
                close_trade(i, O[i] - pos * slip, "exit_signal"); done = True
            elif exit_msess is not None and i > entry_i and msess[i] >= exit_msess and \
                    (sdate[i] > sdate[entry_i] or msess[entry_i] < exit_msess):
                close_trade(i, O[i] - pos * slip, "time_exit"); done = True
            elif max_minutes and (ts[i] - ts[entry_i]) // 60_000_000_000 >= max_minutes:
                close_trade(i, O[i] - pos * slip, "max_bars"); done = True
            if not done and i > entry_i:
                done = check_stop_target(i, allow_target=True, use_open=True)
            if not done and pos != 0 and i > entry_i:
                update_after_bar(i)

        if pending is not None:
            pending = [o for o in pending if i < o[3] and sdate[i] == sdate[sig.last_idx[o[4]]]] or None
        if pos == 0 and pending is None:
            try_new_signal(i)
        if pos == 0 and pending is not None:
            try_fill(i)

        if sess_last[i]:
            if pos != 0 and strategy.flatten_at_session_end:
                close_trade(i, C[i] - pos * slip, "session_end")
            pending = None
        i += 1

    if pos != 0:
        close_trade(n - 1, C[n - 1] - pos * slip, "data_end")

    if bad_stop:
        warnings.append(f"{bad_stop} trade(s) had a stop on the wrong side of the entry and were stopped out immediately.")
    if not trades:
        warnings.append("No trades were taken. Check that the entry rules can be true inside the entry window.")

    sessions = np.unique(m.sdate)
    st = stats_mod.compute(trades, sessions, c, strategy)
    equity = stats_mod.equity_curve(trades)
    return Result(trades, st, equity, warnings, int((time.time() - t0) * 1000))
