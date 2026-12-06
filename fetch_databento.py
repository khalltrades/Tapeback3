"""Download CME 1-minute bars from Databento and save them for Tapeback.

Databento's GLBX.MDP3 dataset covers CME Globex futures (NQ, ES, GC...).
You need your own Databento account and API key. Check their pricing and,
importantly, their licence terms for commercial use before you launch:
showing backtest results built on licensed data to paying customers may
need a redistribution or display licence.

    pip install databento
    export DATABENTO_API_KEY=db-...
    python scripts/fetch_databento.py NQ --start 2010-06-07 --end 2025-12-31

Always run the cost estimate first (it is free):
    python scripts/fetch_databento.py NQ --start 2010-06-07 --end 2025-12-31 --estimate

The series requested is the volume-based front-month continuous contract
(e.g. NQ.v.0). It is NOT back-adjusted: prices jump at each quarterly roll.
For intraday strategies that are flat every night that matters little, but
overnight holds and prev_close() can be affected on roll days.
"""
import argparse
import os
import sys

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.engine.data import DATA_DIR  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol", choices=["NQ", "ES", "GC"])
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--estimate", action="store_true", help="only print the cost estimate")
    a = ap.parse_args()

    import databento as db  # imported here so the app itself doesn't need it

    client = db.Historical(os.environ["DATABENTO_API_KEY"])
    params = dict(dataset="GLBX.MDP3", symbols=[f"{a.symbol}.v.0"], stype_in="continuous",
                  schema="ohlcv-1m", start=a.start, end=a.end)
    cost = client.metadata.get_cost(**params)
    print(f"Estimated cost: ${cost:,.2f}")
    if a.estimate:
        return
    if input("Download? [y/N] ").strip().lower() != "y":
        return
    data = client.timeseries.get_range(**params)
    df = data.to_df()  # prices already scaled to floats
    df = df.reset_index().rename(columns={"ts_event": "ts"})
    out = pd.DataFrame({
        "ts": pd.to_datetime(df["ts"], utc=True),
        "open": df["open"].astype(float), "high": df["high"].astype(float),
        "low": df["low"].astype(float), "close": df["close"].astype(float),
        "volume": df["volume"].astype(float),
    }).drop_duplicates("ts").sort_values("ts")
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"{a.symbol}.parquet")
    pq.write_table(pa.Table.from_pandas(out, preserve_index=False), path, compression="zstd")
    print(f"{a.symbol}: {len(out):,} bars written to {path}")


if __name__ == "__main__":
    main()
