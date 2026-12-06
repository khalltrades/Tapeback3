"""Loading 1-minute bars and building signal-timeframe bars.

Storage: one Parquet file per data symbol at DATA_DIR/<SYM>.parquet with
columns ts (UTC timestamp), open, high, low, close, volume. Prices should be
a continuous (ideally back-adjusted) front-month series.

Time conventions (all wall-clock America/New_York):
  * A trading session runs 18:00 -> 17:00 the next day and is labelled by the
    calendar date it ends on ("session date").
  * `msess` = minutes since 18:00 for each bar (0..1439).
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .contracts import hhmm_to_minutes

ET = "America/New_York"
SESSION_START_MIN = 18 * 60  # 18:00 ET
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "..", "data"))


def to_msess(minute_of_day: int) -> int:
    return (minute_of_day - SESSION_START_MIN) % 1440


@dataclass
class MinuteBars:
    symbol: str
    ts: np.ndarray            # int64 ns UTC
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    mod: np.ndarray           # minute of day ET (0..1439)
    msess: np.ndarray         # minutes since 18:00 ET
    sdate: np.ndarray         # session date as int (days since 1970-01-01)
    dow: np.ndarray           # session-date weekday, 0=Mon
    session_last: np.ndarray = field(default=None)  # bool: last bar of its session

    def __len__(self) -> int:
        return len(self.ts)

    def slice(self, a: int, b: int) -> "MinuteBars":
        return MinuteBars(
            self.symbol, self.ts[a:b], self.open[a:b], self.high[a:b], self.low[a:b],
            self.close[a:b], self.volume[a:b], self.mod[a:b], self.msess[a:b],
            self.sdate[a:b], self.dow[a:b], self.session_last[a:b],
        )


_cache: dict[str, tuple[float, MinuteBars]] = {}
_lock = threading.Lock()


def data_path(data_symbol: str) -> str:
    return os.path.join(DATA_DIR, f"{data_symbol.upper()}.parquet")


def load_minutes(data_symbol: str) -> MinuteBars:
    path = data_path(data_symbol)
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"No price data for {data_symbol}. Expected {path}. "
            "Run scripts/make_demo_data.py or import real data with scripts/import_csv.py."
        )
    mtime = os.path.getmtime(path)
    with _lock:
        hit = _cache.get(data_symbol)
        if hit and hit[0] == mtime:
            return hit[1]
    table = pq.read_table(path, columns=["ts", "open", "high", "low", "close", "volume"])
    df = table.to_pandas()
    ts = pd.DatetimeIndex(pd.to_datetime(df["ts"], utc=True)).as_unit("ns")
    order = np.argsort(ts.asi8, kind="stable")
    ts = ts[order]
    et = ts.tz_convert(ET)
    mod = (et.hour * 60 + et.minute).to_numpy().astype(np.int32)
    msess = ((mod - SESSION_START_MIN) % 1440).astype(np.int32)
    # session date = ET date of (ts + 6h)
    shifted = et + pd.Timedelta(hours=6)
    sdate_dt = shifted.normalize().tz_localize(None).as_unit("ns")
    sdate = (sdate_dt.asi8 // (86400 * 10**9)).astype(np.int32)
    dow = sdate_dt.dayofweek.to_numpy().astype(np.int8)
    session_last = np.ones(len(sdate), dtype=bool)
    if len(sdate) > 1:
        session_last[:-1] = sdate[1:] != sdate[:-1]
    bars = MinuteBars(
        symbol=data_symbol.upper(),
        ts=ts.asi8.astype(np.int64),
        open=df["open"].to_numpy(np.float64)[order],
        high=df["high"].to_numpy(np.float64)[order],
        low=df["low"].to_numpy(np.float64)[order],
        close=df["close"].to_numpy(np.float64)[order],
        volume=df["volume"].to_numpy(np.float64)[order],
        mod=mod, msess=msess, sdate=sdate, dow=dow, session_last=session_last,
    )
    with _lock:
        _cache[data_symbol] = (mtime, bars)
    return bars


def date_to_int(d) -> int:
    return int(pd.Timestamp(d).normalize().value // (86400 * 10**9))


def int_to_date(i: int) -> str:
    return str((pd.Timestamp(0) + pd.Timedelta(days=int(i))).date())


def coverage(data_symbol: str) -> dict | None:
    try:
        b = load_minutes(data_symbol)
    except FileNotFoundError:
        return None
    if len(b) == 0:
        return None
    return {"first": int_to_date(b.sdate[0]), "last": int_to_date(b.sdate[-1]), "bars": int(len(b))}


def window(bars: MinuteBars, start: str | None, end: str | None) -> MinuteBars:
    a, b = 0, len(bars)
    if start:
        a = int(np.searchsorted(bars.sdate, date_to_int(start), side="left"))
    if end:
        b = int(np.searchsorted(bars.sdate, date_to_int(end), side="right"))
    return bars.slice(a, b)


@dataclass
class SignalBars:
    """Bars on the strategy's timeframe, each mapped back to minute bars."""
    tf: int
    frame: pd.DataFrame          # open high low close volume time close_time dow
    first_idx: np.ndarray        # first minute index in the bar
    last_idx: np.ndarray         # last minute index in the bar
    act_idx: np.ndarray          # minute index where we can act (first bar at/after close), -1 if none this session
    sdate: np.ndarray
    close_mod: np.ndarray        # minute of day ET when the bar closes (decision time)
    close_msess: np.ndarray      # minutes since 18:00 ET when the bar closes (can be 1440)


def build_signal_bars(m: MinuteBars, tf: int, rth_open: str) -> SignalBars:
    n = len(m)
    if n == 0:
        raise ValueError("No data in the selected date range.")
    off = to_msess(hhmm_to_minutes(rth_open)) % tf
    bucket = np.floor_divide(m.msess.astype(np.int64) - off, tf)
    key_change = np.ones(n, dtype=bool)
    key_change[1:] = (bucket[1:] != bucket[:-1]) | (m.sdate[1:] != m.sdate[:-1])
    starts = np.flatnonzero(key_change)
    ends = np.append(starts[1:], n) - 1

    o = m.open[starts]
    h = np.maximum.reduceat(m.high, starts)
    l = np.minimum.reduceat(m.low, starts)
    c = m.close[ends]
    v = np.add.reduceat(m.volume, starts)

    b = bucket[starts]
    start_msess = off + b * tf
    open_mod = (start_msess + SESSION_START_MIN) % 1440
    close_mod = (start_msess + tf + SESSION_START_MIN) % 1440

    act = ends + 1
    sd = m.sdate[starts]
    valid = act < n
    act_same = np.where(valid, act, 0)
    act = np.where(valid & (m.sdate[act_same] == sd), act, -1)

    frame = pd.DataFrame({
        "open": o, "high": h, "low": l, "close": c, "volume": v,
        "time": open_mod.astype(np.int64), "close_time": close_mod.astype(np.int64),
        "dow": m.dow[starts].astype(np.int64),
    })
    return SignalBars(tf, frame, starts, ends, act.astype(np.int64), sd, close_mod.astype(np.int64),
                      (start_msess + tf).astype(np.int64))
