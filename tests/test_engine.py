"""Engine tests on hand-made minute bars where the right answer is known."""
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.engine import ExprError, Strategy, run
from app.engine import data as data_mod

# NQ: tick 0.25, $20/pt. Tests set commission 0 and slippage 1 tick unless noted.


def write_bars(tmp_path, bars, day="2024-03-05", start="09:30", symbol="NQ"):
    """bars: list of (o, h, l, c). One bar per minute from `start` New York time."""
    t0 = pd.Timestamp(f"{day} {start}", tz="America/New_York")
    ts = [t0 + pd.Timedelta(minutes=i) for i in range(len(bars))]
    df = pd.DataFrame(bars, columns=["open", "high", "low", "close"])
    df.insert(0, "ts", pd.DatetimeIndex(ts).tz_convert("UTC"))
    df["volume"] = 100
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), tmp_path / f"{symbol}.parquet")


@pytest.fixture(autouse=True)
def datadir(tmp_path, monkeypatch):
    monkeypatch.setattr(data_mod, "DATA_DIR", str(tmp_path))
    data_mod._cache.clear()
    return tmp_path


def strat(**kw):
    base = dict(name="t", symbol="NQ", timeframe="1m", commission_per_side=0, slippage_ticks=1)
    base.update(kw)
    return Strategy(**base)


FLAT = (100, 100.5, 99.5, 100)


def test_market_entry_and_stop(datadir):
    bars = [FLAT, (100, 101, 99.5, 100.5), (100.5, 101, 95, 96), FLAT, FLAT]
    write_bars(datadir, bars)
    r = run(strat(long_entry="time == '09:30'", stop={"type": "points", "value": 4}))
    assert len(r.trades) == 1
    t = r.trades[0]
    assert t.entry_price == 100.25          # open of 09:31 bar + 1 tick
    assert t.reason == "stop"
    assert t.exit_price == 96.0             # stop 96.25 - 1 tick slippage
    assert t.points == pytest.approx(-4.25)
    assert t.pnl == pytest.approx(-4.25 * 20)


def test_target_needs_trade_through(datadir):
    # entry 100.25, target +2 = 102.25. Bar 2 touches 102.25 exactly (no fill), bar 3 trades 102.5.
    bars = [FLAT, (100, 100.5, 99.75, 100), (100, 102.25, 99.75, 102), (102, 102.5, 101.75, 102), FLAT]
    write_bars(datadir, bars)
    r = run(strat(long_entry="time == '09:30'", target={"type": "points", "value": 2}))
    t = r.trades[0]
    assert t.reason == "target"
    assert t.exit_ts == r.trades[0].exit_ts
    assert pd.Timestamp(t.exit_ts, tz="UTC").tz_convert("America/New_York").strftime("%H:%M") == "09:33"
    assert t.exit_price == 102.25


def test_stop_first_when_both_hit_same_minute(datadir):
    bars = [FLAT, (100, 100.5, 99.75, 100), (100, 105, 95, 100), FLAT]
    write_bars(datadir, bars)
    r = run(strat(long_entry="time == '09:30'", stop={"type": "points", "value": 2},
                  target={"type": "points", "value": 2}))
    assert r.trades[0].reason == "stop"


def test_gap_through_stop_fills_at_open(datadir):
    bars = [FLAT, (100, 100.5, 99.75, 100), (90, 91, 89, 90), FLAT]
    write_bars(datadir, bars)
    r = run(strat(long_entry="time == '09:30'", stop={"type": "points", "value": 2}))
    assert r.trades[0].exit_price == 89.75  # open 90 - 1 tick


def test_opening_range_breakout_with_stop_order(datadir):
    # 5-minute opening range: high 101, low 99. Breakout at 09:37.
    rng = [(100, 101, 99, 100)] * 5
    after = [FLAT, FLAT, (100.5, 101.75, 100.5, 101.5), (101.5, 104, 101.25, 104), FLAT]
    write_bars(datadir, rng + after)
    r = run(strat(long_entry="true", short_entry="true",
                  long_order={"type": "stop", "price": "or_high(5) + tick", "valid_bars": 30},
                  short_order={"type": "stop", "price": "or_low(5) - tick", "valid_bars": 30},
                  entry_window={"start": "09:35", "end": "09:35"},
                  target={"type": "points", "value": 2}))
    assert len(r.trades) == 1
    t = r.trades[0]
    assert t.side == 1
    assert t.entry_price == 101.5           # stop 101.25 + 1 tick slippage
    assert t.reason == "target"
    assert t.exit_price == 103.5


def test_limit_entry_needs_trade_through(datadir):
    bars = [FLAT, (100, 100.5, 99.0, 99.5), (99.5, 99.75, 98.75, 99), FLAT, FLAT]
    write_bars(datadir, bars)
    r = run(strat(long_entry="time == '09:30'",
                  long_order={"type": "limit", "price": "99", "valid_bars": 5}))
    t = r.trades[0]
    # 09:31 low 99.0 only touches the limit; 09:32 trades through -> filled at 99
    assert pd.Timestamp(t.entry_ts, tz="UTC").tz_convert("America/New_York").strftime("%H:%M") == "09:32"
    assert t.entry_price == 99.0


def test_session_end_flatten_and_commission(datadir):
    bars = [FLAT] * 3
    write_bars(datadir, bars, start="16:57")
    r = run(strat(long_entry="time == '16:57'", commission_per_side=2.5, slippage_ticks=0))
    t = r.trades[0]
    assert t.reason == "session_end"
    assert t.commission == 5.0
    assert t.pnl == pytest.approx(-5.0)


def test_micro_contract_multiplier(datadir):
    bars = [FLAT, (100, 110, 99.75, 110), FLAT]
    write_bars(datadir, bars)
    r = run(strat(symbol="MNQ", long_entry="time == '09:30'", slippage_ticks=0,
                  target={"type": "points", "value": 5}))
    assert r.trades[0].pnl == pytest.approx(5 * 2.0)


@pytest.mark.parametrize("bad", ["__import__('os')", "close.real", "open('x')", "[1,2]", "lambda: 1",
                                 "exec('1')", "close if True else open"])
def test_expressions_are_sandboxed(bad):
    with pytest.raises(Exception):
        strat(long_entry=bad)


def test_unknown_function_message():
    with pytest.raises(Exception) as e:
        strat(long_entry="smaa(close, 5) > 1")
    assert "Unknown function" in str(e.value)


def test_r_target_requires_stop(datadir):
    write_bars(datadir, [FLAT] * 20)
    with pytest.raises(ExprError):
        run(strat(long_entry="true", target={"type": "r", "value": 2}))


def test_session_levels(datadir):
    from app.engine.contracts import get_contract
    from app.engine.data import build_signal_bars, load_minutes
    from app.engine.expr import EvalContext
    day1 = [(100, 105, 95, 101)] + [(101, 102, 100, 101)] * 9
    day2 = [(110, 111, 109, 110)] * 10
    t1 = pd.Timestamp("2024-03-05 09:30", tz="America/New_York")
    t2 = pd.Timestamp("2024-03-06 09:30", tz="America/New_York")
    ts = [t1 + pd.Timedelta(minutes=i) for i in range(10)] + [t2 + pd.Timedelta(minutes=i) for i in range(10)]
    df = pd.DataFrame(day1 + day2, columns=["open", "high", "low", "close"])
    df.insert(0, "ts", pd.DatetimeIndex(ts).tz_convert("UTC"))
    df["volume"] = 100
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), datadir / "NQ.parquet")
    m = load_minutes("NQ")
    c = get_contract("NQ")
    sig = build_signal_bars(m, 1, c.rth_open)
    ctx = EvalContext(m, sig, c)
    ph = ctx.eval("prev_high()").to_numpy()
    assert np.isnan(ph[0]) and ph[10] == 105
    assert ctx.eval("prev_low()").to_numpy()[15] == 95
    assert ctx.eval("prev_close()").to_numpy()[12] == 101
    assert ctx.eval("day_open()").to_numpy()[12] == 110
    orh = ctx.eval("or_high(5)").to_numpy()
    assert np.isnan(orh[3]) and orh[4] == 105 and orh[14] == 111
    assert ctx.eval("vwap()").to_numpy()[19] == pytest.approx(110)
