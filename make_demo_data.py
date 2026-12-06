"""Generate SYNTHETIC 1-minute futures data so the app runs end-to-end.

This is random-walk data with a realistic intraday volatility shape. It has
no real edge in it and must never be presented as real market history.
Replace it with licensed data before launch (see scripts/import_csv.py).

    python scripts/make_demo_data.py --years 5
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

SPECS = {  # start price, annual vol, tick
    "NQ": (12800.0, 0.23, 0.25),
    "ES": (3750.0, 0.17, 0.25),
    "GC": (1890.0, 0.15, 0.10),
}
MINUTES = 1380  # 18:00 -> 17:00 ET


def vol_profile(rth_open_min: int) -> np.ndarray:
    """Relative volatility for each minute since 18:00 ET."""
    m = np.arange(MINUTES)
    mod = (m + 18 * 60) % 1440
    prof = np.full(MINUTES, 0.45)
    prof[(mod >= 3 * 60) & (mod < 8 * 60)] = 0.6          # London
    prof[(mod >= 8 * 60 + 30) & (mod < 8 * 60 + 45)] = 1.4  # data releases
    since_open = mod - rth_open_min
    rth = (since_open >= 0) & (mod < 16 * 60)
    prof[rth] = 0.9 + 1.8 * np.exp(-since_open[rth] / 35.0)
    prof[(mod >= 12 * 60) & (mod < 13 * 60 + 30)] *= 0.7  # lunch
    prof[(mod >= 15 * 60 + 30) & (mod < 16 * 60)] *= 1.3  # close
    return prof / np.sqrt((prof ** 2).mean())


def generate(symbol: str, start: str, end: str, seed: int) -> pd.DataFrame:
    p0, ann_vol, tick = SPECS[symbol]
    rng = np.random.default_rng(seed)
    sessions = pd.bdate_range(start, end)
    ns = len(sessions)
    rth_open = 8 * 60 + 20 if symbol == "GC" else 9 * 60 + 30
    prof = vol_profile(rth_open)
    base = ann_vol / np.sqrt(252 * MINUTES)

    # slowly varying volatility regime per session
    lv = np.zeros(ns)
    for i in range(1, ns):
        lv[i] = 0.97 * lv[i - 1] + 0.08 * rng.standard_normal()
    regime = np.exp(lv)[:, None]
    sigma = base * prof[None, :] * regime                      # (ns, MINUTES)
    rets = rng.standard_t(5, size=(ns, MINUTES)) / np.sqrt(5 / 3) * sigma
    rets[:, 0] += rng.standard_normal(ns) * base * 25         # session gap
    rets += 0.07 / (252 * MINUTES)                            # mild upward drift
    logp = np.log(p0) + np.cumsum(rets.ravel())
    close = np.exp(logp)
    open_ = np.concatenate([[p0], close[:-1]])
    wick = np.abs(rng.standard_normal((2, close.size))) * sigma.ravel() * close * 0.6
    high = np.maximum(open_, close) + wick[0]
    low = np.minimum(open_, close) - wick[1]

    def rt(x):
        return np.round(x / tick) * tick

    open_, high, low, close = rt(open_), rt(high), rt(low), rt(close)
    high = np.maximum.reduce([high, open_, close])
    low = np.minimum.reduce([low, open_, close])
    vol = np.maximum(1, (rng.lognormal(3.0, 0.6, close.size) * np.tile(prof ** 2, ns) * 40)).astype(np.int64)

    starts = (sessions - pd.Timedelta(hours=6))  # 18:00 previous day (naive ET)
    naive = (starts.values[:, None] + (np.arange(MINUTES) * 60_000_000_000).astype("timedelta64[ns]")).ravel()
    ts = pd.DatetimeIndex(naive).tz_localize("America/New_York", nonexistent="shift_forward",
                                              ambiguous="NaT").tz_convert("UTC")
    df = pd.DataFrame({"ts": ts, "open": open_, "high": high, "low": low, "close": close, "volume": vol})
    return df.dropna(subset=["ts"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--end", default="2025-12-31")
    ap.add_argument("--out", default=os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data")))
    ap.add_argument("--symbols", default="NQ,ES,GC")
    a = ap.parse_args()
    end = pd.Timestamp(a.end)
    start = end - pd.DateOffset(years=a.years) + pd.Timedelta(days=1)
    os.makedirs(a.out, exist_ok=True)
    for i, sym in enumerate(a.symbols.split(",")):
        df = generate(sym, str(start.date()), str(end.date()), seed=42 + i)
        path = os.path.join(a.out, f"{sym}.parquet")
        table = pa.Table.from_pandas(df, preserve_index=False)
        table = table.replace_schema_metadata({**(table.schema.metadata or {}), b"tapeback_demo": b"1"})
        pq.write_table(table, path, compression="zstd")
        print(f"{sym}: {len(df):,} bars -> {path}", file=sys.stderr)
    open(os.path.join(a.out, "DEMO_DATA"), "w").write("synthetic data - not real market history\n")


if __name__ == "__main__":
    main()
