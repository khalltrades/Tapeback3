"""Import 1-minute bars from a vendor CSV into Tapeback's Parquet format.

Works with most vendor exports (FirstRate Data, Kibot, Portara, Databento CSV,
NinjaTrader/Sierra exports...). It looks for these columns (any case):
  timestamp | ts | datetime | date+time,  open, high, low, close, volume

Examples
  python scripts/import_csv.py NQ ~/Downloads/NQ_continuous_1min.csv --tz America/New_York
  python scripts/import_csv.py ES es_part2.csv --tz UTC --merge

Timestamps must be the START of each minute bar. If your vendor stamps bars
at the close (some do), pass --stamp end and we shift them back one minute.
"""
import argparse
import os
import sys

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.engine.data import DATA_DIR  # noqa: E402


def read_any(path: str, no_header: bool) -> pd.DataFrame:
    if no_header:
        df = pd.read_csv(path, header=None)
        if df.shape[1] == 6:
            df.columns = ["timestamp", "open", "high", "low", "close", "volume"]
        elif df.shape[1] == 7:
            df.columns = ["date", "time", "open", "high", "low", "close", "volume"]
        else:
            raise SystemExit("Headerless file must have 6 or 7 columns")
        return df
    df = pd.read_csv(path)
    df.columns = [c.strip().lower().replace("<", "").replace(">", "") for c in df.columns]
    return df


def normalise(df: pd.DataFrame, tz: str, stamp: str) -> pd.DataFrame:
    cols = set(df.columns)
    if "ts_event" in cols:
        t = pd.to_datetime(df["ts_event"], utc=True)
    elif cols & {"timestamp", "ts", "datetime"}:
        c = next(x for x in ("timestamp", "ts", "datetime") if x in cols)
        t = pd.to_datetime(df[c])
    elif {"date", "time"} <= cols:
        t = pd.to_datetime(df["date"].astype(str) + " " + df["time"].astype(str))
    else:
        raise SystemExit(f"Could not find a timestamp column in {sorted(cols)}")
    if t.dt.tz is None:
        t = t.dt.tz_localize(tz, ambiguous="NaT", nonexistent="NaT")
    t = t.dt.tz_convert("UTC")
    if stamp == "end":
        t = t - pd.Timedelta(minutes=1)
    out = pd.DataFrame({
        "ts": t,
        "open": pd.to_numeric(df["open"]), "high": pd.to_numeric(df["high"]),
        "low": pd.to_numeric(df["low"]), "close": pd.to_numeric(df["close"]),
        "volume": pd.to_numeric(df.get("volume", 0)).fillna(0),
    }).dropna(subset=["ts", "open", "high", "low", "close"])
    bad = (out["high"] < out[["open", "close"]].max(axis=1)) | (out["low"] > out[["open", "close"]].min(axis=1))
    if bad.any():
        print(f"warning: {int(bad.sum())} bars had high/low inside open/close; repaired", file=sys.stderr)
        out.loc[bad, "high"] = out.loc[bad, ["open", "high", "close"]].max(axis=1)
        out.loc[bad, "low"] = out.loc[bad, ["open", "low", "close"]].min(axis=1)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("symbol", help="NQ, ES or GC (micros share these files)")
    ap.add_argument("csv", nargs="+")
    ap.add_argument("--tz", default="UTC", help="time zone of naive timestamps, e.g. America/New_York")
    ap.add_argument("--stamp", choices=["start", "end"], default="start")
    ap.add_argument("--merge", action="store_true", help="merge into the existing file instead of replacing it")
    ap.add_argument("--no-header", action="store_true")
    a = ap.parse_args()

    frames = [normalise(read_any(p, a.no_header), a.tz, a.stamp) for p in a.csv]
    df = pd.concat(frames)
    path = os.path.join(DATA_DIR, f"{a.symbol.upper()}.parquet")
    demo_flag = os.path.join(DATA_DIR, "DEMO_DATA")
    if a.merge and os.path.exists(path):
        df = pd.concat([pq.read_table(path).to_pandas(), df])
    df = df.drop_duplicates("ts", keep="last").sort_values("ts")
    os.makedirs(DATA_DIR, exist_ok=True)
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), path, compression="zstd")
    print(f"{a.symbol.upper()}: {len(df):,} bars {df['ts'].min()} -> {df['ts'].max()} written to {path}")
    if os.path.exists(demo_flag):
        print("note: data/DEMO_DATA still exists. Delete it once ALL symbols use real data so the demo banner disappears.")


if __name__ == "__main__":
    main()
