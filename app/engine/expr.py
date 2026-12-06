"""A small, safe expression language for strategy rules.

Expressions are parsed with Python's `ast` module and only a whitelist of
node types, variables and functions is allowed, so user (or AI) input can
never execute arbitrary code.

Every expression evaluates on the strategy's timeframe bars and yields a
pandas Series (or a scalar). Values are known at the *close* of each bar.
"""
from __future__ import annotations

import ast
import re
from typing import Callable

import numpy as np
import pandas as pd

from .contracts import Contract, hhmm_to_minutes
from .data import MinuteBars, SignalBars, to_msess


class ExprError(ValueError):
    pass


_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


# ---------------------------------------------------------------------------
# Bar-series indicators
# ---------------------------------------------------------------------------

def _n(x, name="length") -> int:
    if isinstance(x, (int, float)) and float(x).is_integer() and x >= 1:
        return int(x)
    raise ExprError(f"{name} must be a whole number >= 1 (got {x!r})")


def _s(ctx: "EvalContext", x) -> pd.Series:
    if isinstance(x, pd.Series):
        return x.astype(float)
    return pd.Series(float(x), index=ctx.index)


def _rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def f_sma(ctx, x, n):
    n = _n(n); return _s(ctx, x).rolling(n, min_periods=n).mean()


def f_ema(ctx, x, n):
    n = _n(n); return _s(ctx, x).ewm(span=n, adjust=False, min_periods=n).mean()


def f_rsi(ctx, x, n=14):
    n = _n(n)
    d = _s(ctx, x).diff()
    up = _rma(d.clip(lower=0), n)
    dn = _rma((-d).clip(lower=0), n)
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(dn != 0, 100.0).where(up.notna())


def f_atr(ctx, n=14):
    n = _n(n)
    f = ctx.frame
    pc = f["close"].shift(1)
    tr = pd.concat([f["high"] - f["low"], (f["high"] - pc).abs(), (f["low"] - pc).abs()], axis=1).max(axis=1)
    return _rma(tr, n)


def f_highest(ctx, x, n):
    n = _n(n); return _s(ctx, x).rolling(n, min_periods=n).max()


def f_lowest(ctx, x, n):
    n = _n(n); return _s(ctx, x).rolling(n, min_periods=n).min()


def f_stdev(ctx, x, n):
    n = _n(n); return _s(ctx, x).rolling(n, min_periods=n).std(ddof=0)


def f_bb_upper(ctx, x, n=20, k=2):
    return f_sma(ctx, x, n) + float(k) * f_stdev(ctx, x, n)


def f_bb_lower(ctx, x, n=20, k=2):
    return f_sma(ctx, x, n) - float(k) * f_stdev(ctx, x, n)


def f_macd(ctx, x, fast=12, slow=26):
    return f_ema(ctx, x, fast) - f_ema(ctx, x, slow)


def f_macd_signal(ctx, x, fast=12, slow=26, signal=9):
    return f_ema(ctx, f_macd(ctx, x, fast, slow), signal)


def f_prev(ctx, x, n=1):
    return _s(ctx, x).shift(_n(n, "bars back"))


def f_change(ctx, x, n=1):
    s = _s(ctx, x); return s - s.shift(_n(n))


def f_crosses_above(ctx, a, b):
    a, b = _s(ctx, a), _s(ctx, b)
    return (a > b) & (a.shift(1) <= b.shift(1))


def f_crosses_below(ctx, a, b):
    a, b = _s(ctx, a), _s(ctx, b)
    return (a < b) & (a.shift(1) >= b.shift(1))


def f_abs(ctx, x):
    return x.abs() if isinstance(x, pd.Series) else abs(x)


def f_min(ctx, a, b):
    if isinstance(a, pd.Series) or isinstance(b, pd.Series):
        return np.fmin(_s(ctx, a), _s(ctx, b))
    return min(a, b)


def f_max(ctx, a, b):
    if isinstance(a, pd.Series) or isinstance(b, pd.Series):
        return np.fmax(_s(ctx, a), _s(ctx, b))
    return max(a, b)


def f_round_tick(ctx, x):
    t = ctx.contract.tick_size
    return (x / t).round() * t


# ---------------------------------------------------------------------------
# Session-anchored functions (computed on 1-minute data for precision)
# ---------------------------------------------------------------------------

def f_or_high(ctx, minutes=30):
    return ctx.opening_range(_n(minutes, "minutes"))[0]


def f_or_low(ctx, minutes=30):
    return ctx.opening_range(_n(minutes, "minutes"))[1]


def f_day_open(ctx):
    return ctx.session_series("day_open")


def f_day_high(ctx):
    return ctx.session_series("day_high")


def f_day_low(ctx):
    return ctx.session_series("day_low")


def f_vwap(ctx):
    return ctx.session_series("vwap")


def f_prev_high(ctx):
    return ctx.session_series("prev_high")


def f_prev_low(ctx):
    return ctx.session_series("prev_low")


def f_prev_close(ctx):
    return ctx.session_series("prev_close")


def f_overnight_high(ctx):
    return ctx.session_series("on_high")


def f_overnight_low(ctx):
    return ctx.session_series("on_low")


FUNCTIONS: dict[str, tuple[Callable, str]] = {
    "sma": (f_sma, "sma(x, n) simple moving average"),
    "ema": (f_ema, "ema(x, n) exponential moving average"),
    "rsi": (f_rsi, "rsi(x, n=14) Wilder RSI"),
    "atr": (f_atr, "atr(n=14) average true range"),
    "highest": (f_highest, "highest(x, n) highest value of the last n bars INCLUDING this bar; use highest(prev(high), n) for a prior-range breakout"),
    "lowest": (f_lowest, "lowest(x, n) lowest value of the last n bars including this bar"),
    "stdev": (f_stdev, "stdev(x, n) rolling standard deviation"),
    "bb_upper": (f_bb_upper, "bb_upper(x, n=20, k=2) Bollinger upper band"),
    "bb_lower": (f_bb_lower, "bb_lower(x, n=20, k=2) Bollinger lower band"),
    "macd": (f_macd, "macd(x, fast=12, slow=26) MACD line"),
    "macd_signal": (f_macd_signal, "macd_signal(x, fast=12, slow=26, signal=9) MACD signal line"),
    "prev": (f_prev, "prev(x, n=1) value n bars ago"),
    "change": (f_change, "change(x, n=1) x minus x n bars ago"),
    "crosses_above": (f_crosses_above, "crosses_above(a, b) true on the bar a crosses above b"),
    "crosses_below": (f_crosses_below, "crosses_below(a, b) true on the bar a crosses below b"),
    "abs": (f_abs, "abs(x)"),
    "min": (f_min, "min(a, b)"),
    "max": (f_max, "max(a, b)"),
    "round_tick": (f_round_tick, "round_tick(x) round a price to the contract's tick size"),
    "or_high": (f_or_high, "or_high(minutes=30) high of the opening range that starts at the regular-session open; empty until the range is complete"),
    "or_low": (f_or_low, "or_low(minutes=30) low of the opening range"),
    "day_open": (f_day_open, "day_open() today's regular-session open price"),
    "day_high": (f_day_high, "day_high() today's regular-session high so far"),
    "day_low": (f_day_low, "day_low() today's regular-session low so far"),
    "vwap": (f_vwap, "vwap() VWAP anchored to today's regular-session open"),
    "prev_high": (f_prev_high, "prev_high() previous regular session's high"),
    "prev_low": (f_prev_low, "prev_low() previous regular session's low"),
    "prev_close": (f_prev_close, "prev_close() previous regular session's last price"),
    "overnight_high": (f_overnight_high, "overnight_high() high from 18:00 ET to the regular-session open"),
    "overnight_low": (f_overnight_low, "overnight_low() low from 18:00 ET to the regular-session open"),
}

VARIABLES = {
    "open": "bar open", "high": "bar high", "low": "bar low", "close": "bar close",
    "volume": "bar volume", "hl2": "(high+low)/2", "hlc3": "(high+low+close)/3",
    "ohlc4": "(open+high+low+close)/4",
    "time": "bar OPEN time, compare with 'HH:MM' strings (New York time)",
    "close_time": "bar CLOSE time (the moment the signal is known)",
    "dow": "weekday of the session, 0=Mon ... 4=Fri",
    "tick": "the contract's tick size (e.g. 0.25 for NQ)",
}


class EvalContext:
    def __init__(self, minutes: MinuteBars, sig: SignalBars, contract: Contract):
        self.m = minutes
        self.sig = sig
        self.contract = contract
        self.frame = sig.frame
        self.index = sig.frame.index
        self._vars: dict[str, object] = {}
        self._session: dict[str, pd.Series] | None = None
        self._or: dict[int, tuple[pd.Series, pd.Series]] = {}
        self._cache: dict[str, object] = {}
        self.rth_open_s = to_msess(hhmm_to_minutes(contract.rth_open))
        self.rth_close_s = to_msess(hhmm_to_minutes(contract.rth_close))
        m = self.m
        sid = np.zeros(len(m), dtype=np.int64)
        if len(m) > 1:
            sid[1:] = np.cumsum(m.sdate[1:] != m.sdate[:-1])
        self.sid = sid
        self.n_sessions = int(sid[-1]) + 1 if len(m) else 0
        self.bar_sid = sid[sig.first_idx]

    # -- variables ---------------------------------------------------------
    def var(self, name: str):
        if name in self._vars:
            return self._vars[name]
        f = self.frame
        if name in ("open", "high", "low", "close", "volume"):
            v = f[name].astype(float)
        elif name == "hl2":
            v = (f["high"] + f["low"]) / 2
        elif name == "hlc3":
            v = (f["high"] + f["low"] + f["close"]) / 3
        elif name == "ohlc4":
            v = (f["open"] + f["high"] + f["low"] + f["close"]) / 4
        elif name in ("time", "close_time", "dow"):
            v = f[name].astype(float)
        elif name == "tick":
            v = self.contract.tick_size
        else:
            raise ExprError(f"Unknown variable '{name}'. Available: {', '.join(VARIABLES)}")
        self._vars[name] = v
        return v

    # -- session helpers ---------------------------------------------------
    def _per_session_reduce(self, values: np.ndarray, mask: np.ndarray, how: str) -> np.ndarray:
        s = pd.Series(np.where(mask, values, np.nan))
        g = s.groupby(self.sid)
        if how == "max":
            r = g.max()
        elif how == "min":
            r = g.min()
        elif how == "first":
            r = g.first()
        elif how == "last":
            r = g.last()
        else:
            raise ValueError(how)
        return r.reindex(range(self.n_sessions)).to_numpy()

    def _running(self, values: np.ndarray, mask: np.ndarray, how: str) -> np.ndarray:
        fill = -np.inf if how == "max" else np.inf
        s = pd.Series(np.where(mask, values, fill))
        g = s.groupby(self.sid)
        r = (g.cummax() if how == "max" else g.cummin()).to_numpy(dtype=float, copy=True)
        r[~np.isfinite(r)] = np.nan
        return r

    def session_series(self, key: str) -> pd.Series:
        if self._session is None:
            self._session = self._build_session()
        return self._session[key]

    def _build_session(self) -> dict[str, pd.Series]:
        m, sig = self.m, self.sig
        ms = m.msess
        rth = (ms >= self.rth_open_s) & (ms < self.rth_close_s)
        pre = ms < self.rth_open_s
        last = sig.last_idx
        out: dict[str, pd.Series] = {}
        idx = self.index
        # bar must have reached RTH for intraday RTH values
        reached = sig.close_msess > self.rth_open_s

        day_open = self._per_session_reduce(m.open, rth, "first")[self.bar_sid]
        out["day_open"] = pd.Series(np.where(reached, day_open, np.nan), index=idx)

        out["day_high"] = pd.Series(self._running(m.high, rth, "max")[last], index=idx)
        out["day_low"] = pd.Series(self._running(m.low, rth, "min")[last], index=idx)

        tp = (m.high + m.low + m.close) / 3.0
        vol = np.where(rth, m.volume, 0.0)
        pv = pd.Series(tp * vol).groupby(self.sid).cumsum().to_numpy()
        cv = pd.Series(vol).groupby(self.sid).cumsum().to_numpy()
        with np.errstate(invalid="ignore", divide="ignore"):
            vw = np.where(cv > 0, pv / cv, np.nan)
        out["vwap"] = pd.Series(vw[last], index=idx)

        hi = pd.Series(self._per_session_reduce(m.high, rth, "max"))
        lo = pd.Series(self._per_session_reduce(m.low, rth, "min"))
        cl = pd.Series(self._per_session_reduce(m.close, rth, "last"))
        has = hi.notna()
        # previous session WITH regular-hours data
        prev_hi = hi.where(has).ffill().shift(1).to_numpy()
        prev_lo = lo.where(has).ffill().shift(1).to_numpy()
        prev_cl = cl.where(has).ffill().shift(1).to_numpy()
        out["prev_high"] = pd.Series(prev_hi[self.bar_sid], index=idx)
        out["prev_low"] = pd.Series(prev_lo[self.bar_sid], index=idx)
        out["prev_close"] = pd.Series(prev_cl[self.bar_sid], index=idx)

        out["on_high"] = pd.Series(self._running(m.high, pre, "max")[last], index=idx)
        out["on_low"] = pd.Series(self._running(m.low, pre, "min")[last], index=idx)
        return out

    def opening_range(self, minutes: int) -> tuple[pd.Series, pd.Series]:
        if minutes in self._or:
            return self._or[minutes]
        m, sig = self.m, self.sig
        ms = m.msess
        in_or = (ms >= self.rth_open_s) & (ms < self.rth_open_s + minutes)
        hi = self._per_session_reduce(m.high, in_or, "max")[self.bar_sid]
        lo = self._per_session_reduce(m.low, in_or, "min")[self.bar_sid]
        done = sig.close_msess >= self.rth_open_s + minutes
        res = (pd.Series(np.where(done, hi, np.nan), index=self.index),
               pd.Series(np.where(done, lo, np.nan), index=self.index))
        self._or[minutes] = res
        return res

    # -- evaluation --------------------------------------------------------
    def eval(self, text: str):
        key = text.strip()
        if key in self._cache:
            return self._cache[key]
        tree = parse(key)
        val = _Evaluator(self).visit(tree.body)
        self._cache[key] = val
        return val

    def eval_bool(self, text: str) -> np.ndarray:
        v = self.eval(text)
        if isinstance(v, pd.Series):
            if v.dtype != bool:
                raise ExprError(f"Rule '{text}' must be a true/false condition (e.g. close > sma(close, 20)).")
            return v.fillna(False).to_numpy(bool)
        if isinstance(v, (bool, np.bool_)):
            return np.full(len(self.index), bool(v))
        raise ExprError(f"Rule '{text}' must be a true/false condition.")

    def eval_num(self, text: str) -> np.ndarray:
        v = self.eval(text)
        if isinstance(v, pd.Series):
            if v.dtype == bool:
                raise ExprError(f"'{text}' must be a number/price, not a condition.")
            return v.to_numpy(float)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return np.full(len(self.index), float(v))
        raise ExprError(f"'{text}' must be a number/price.")


_ALLOWED = (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.UAdd,
            ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Compare, ast.Gt, ast.GtE, ast.Lt,
            ast.LtE, ast.Eq, ast.NotEq, ast.Call, ast.Name, ast.Load, ast.Constant, ast.keyword,
            ast.BitAnd, ast.BitOr)


def parse(text: str) -> ast.Expression:
    if not text or len(text) > 1000:
        raise ExprError("Expression is empty or too long (max 1000 characters).")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        raise ExprError(f"Could not read rule '{text}': {e.msg}. Use and/or, parentheses and functions like sma(close, 20).")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise ExprError(f"'{type(node).__name__}' is not allowed in rules ('{text}').")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
                name = getattr(node.func, "id", "?")
                raise ExprError(f"Unknown function '{name}'. Available: {', '.join(FUNCTIONS)}")
        if isinstance(node, ast.Name) and node.id not in VARIABLES and node.id not in FUNCTIONS \
                and node.id not in ("true", "false", "True", "False"):
            raise ExprError(f"Unknown name '{node.id}'. Variables: {', '.join(VARIABLES)}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and not _TIME_RE.match(node.value):
            raise ExprError(f"Text '{node.value}' is not allowed; only times like '09:45'.")
    return tree


def validate(text: str) -> None:
    parse(text)


class _Evaluator(ast.NodeVisitor):
    def __init__(self, ctx: EvalContext):
        self.ctx = ctx

    def generic_visit(self, node):  # pragma: no cover - guarded by parse()
        raise ExprError(f"Unsupported syntax: {type(node).__name__}")

    def visit_Constant(self, node):
        v = node.value
        if isinstance(v, str):
            return hhmm_to_minutes(v)
        if isinstance(v, bool) or isinstance(v, (int, float)):
            return v
        raise ExprError(f"Unsupported value {v!r}")

    def visit_Name(self, node):
        if node.id in ("true", "True"):
            return True
        if node.id in ("false", "False"):
            return False
        if node.id in FUNCTIONS:
            raise ExprError(f"'{node.id}' is a function; write it with parentheses, e.g. {node.id}(...)")
        return self.ctx.var(node.id)

    def visit_UnaryOp(self, node):
        v = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            return ~_as_bool(self.ctx, v) if isinstance(v, pd.Series) else (not v)
        if isinstance(node.op, ast.USub):
            return -v
        return v

    def visit_BinOp(self, node):
        a, b = self.visit(node.left), self.visit(node.right)
        op = node.op
        if isinstance(op, ast.Add):
            return a + b
        if isinstance(op, ast.Sub):
            return a - b
        if isinstance(op, ast.Mult):
            return a * b
        if isinstance(op, ast.Div):
            if isinstance(b, pd.Series):
                return a / b.replace(0, np.nan)
            if b == 0:
                raise ExprError("Division by zero.")
            return a / b
        if isinstance(op, ast.BitAnd):
            return _as_bool(self.ctx, a) & _as_bool(self.ctx, b)
        if isinstance(op, ast.BitOr):
            return _as_bool(self.ctx, a) | _as_bool(self.ctx, b)
        raise ExprError("Unsupported operator")

    def visit_BoolOp(self, node):
        vals = [_as_bool(self.ctx, self.visit(v)) for v in node.values]
        out = vals[0]
        for v in vals[1:]:
            out = (out & v) if isinstance(node.op, ast.And) else (out | v)
        return out

    def visit_Compare(self, node):
        left = self.visit(node.left)
        result = None
        for op, comp in zip(node.ops, node.comparators):
            right = self.visit(comp)
            if isinstance(op, ast.Gt):
                r = left > right
            elif isinstance(op, ast.GtE):
                r = left >= right
            elif isinstance(op, ast.Lt):
                r = left < right
            elif isinstance(op, ast.LtE):
                r = left <= right
            elif isinstance(op, ast.Eq):
                r = left == right
            else:
                r = left != right
            r = _as_bool(self.ctx, r)
            result = r if result is None else (result & r)
            left = right
        return result

    def visit_Call(self, node):
        fn = FUNCTIONS[node.func.id][0]
        args = [self.visit(a) for a in node.args]
        kwargs = {k.arg: self.visit(k.value) for k in node.keywords}
        try:
            return fn(self.ctx, *args, **kwargs)
        except TypeError as e:
            raise ExprError(f"Wrong arguments for {node.func.id}: {FUNCTIONS[node.func.id][1]} ({e})")


def _as_bool(ctx, v):
    if isinstance(v, pd.Series):
        if v.dtype == bool:
            return v
        return v.fillna(0).astype(bool)
    if isinstance(v, (bool, np.bool_)):
        return pd.Series(bool(v), index=ctx.index)
    return pd.Series(bool(v), index=ctx.index)


def reference_text() -> str:
    lines = ["Variables:"]
    lines += [f"  {k}: {v}" for k, v in VARIABLES.items()]
    lines.append("Functions:")
    lines += [f"  {doc}" for _, doc in FUNCTIONS.values()]
    return "\n".join(lines)
