"""Performance statistics and the plain-English verdict."""
from __future__ import annotations

import math
from collections import Counter, defaultdict

import numpy as np
import pandas as pd

ET = "America/New_York"


def _pf(gp: float, gl: float):
    if gl == 0:
        return None if gp == 0 else 999.0
    return round(gp / abs(gl), 2)


def _group(rows) -> dict:
    n = len(rows)
    if n == 0:
        return {"trades": 0, "net": 0.0, "win_rate": None, "profit_factor": None}
    pnl = np.array([t.pnl for t in rows])
    gp = pnl[pnl > 0].sum()
    gl = pnl[pnl <= 0].sum()
    return {"trades": n, "net": round(float(pnl.sum()), 2),
            "win_rate": round(float((pnl > 0).mean() * 100), 1), "profit_factor": _pf(gp, gl)}


def _streak(flags) -> int:
    best = cur = 0
    for f in flags:
        cur = cur + 1 if f else 0
        best = max(best, cur)
    return best


def compute(trades, sessions: np.ndarray, contract, strategy) -> dict:
    n = len(trades)
    first = str((pd.Timestamp(0) + pd.Timedelta(days=int(sessions[0]))).date()) if len(sessions) else None
    last = str((pd.Timestamp(0) + pd.Timedelta(days=int(sessions[-1]))).date()) if len(sessions) else None
    base = {"trades": n, "first_date": first, "last_date": last, "sessions": int(len(sessions)),
            "symbol": contract.symbol, "point_value": contract.point_value}
    if n == 0:
        base.update({"net_pnl": 0.0, "win_rate": None, "profit_factor": None, "max_drawdown": 0.0,
                     "sharpe": None, "verdict": verdict(base)})
        return base

    pnl = np.array([t.pnl for t in trades])
    pts = np.array([t.points for t in trades])
    wins = pnl > 0
    gp = float(pnl[wins].sum())
    gl = float(pnl[~wins].sum())
    eq = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = eq - peak
    max_dd = float(dd.min()) if len(dd) else 0.0

    # Daily P&L over every session in the test (zeros on flat days)
    daily = defaultdict(float)
    for t in trades:
        daily[t.sdate] += t.pnl
    dvec = np.array([daily.get(int(s), 0.0) for s in sessions])
    sd = dvec.std(ddof=1) if len(dvec) > 1 else 0.0
    sharpe = float(dvec.mean() / sd * math.sqrt(252)) if sd > 0 else None
    downside = dvec[dvec < 0]
    dsd = math.sqrt((downside ** 2).sum() / len(dvec)) if len(downside) else 0.0
    sortino = float(dvec.mean() / dsd * math.sqrt(252)) if dsd > 0 else None

    entry_et = pd.to_datetime([t.entry_ts for t in trades], utc=True).tz_convert(ET)
    years = defaultdict(list)
    hours = defaultdict(list)
    for t, ts in zip(trades, entry_et):
        years[ts.year].append(t)
        hours[ts.hour].append(t)
    by_year = [{"year": y, **_group(rows)} for y, rows in sorted(years.items())]
    by_hour = [{"hour": f"{h:02d}:00", **_group(rows)} for h, rows in sorted(hours.items())]
    prof_years = sum(1 for r in by_year if r["net"] > 0)

    avg_win = float(pnl[wins].mean()) if wins.any() else 0.0
    avg_loss = float(pnl[~wins].mean()) if (~wins).any() else 0.0
    base.update({
        "net_pnl": round(float(pnl.sum()), 2),
        "gross_profit": round(gp, 2),
        "gross_loss": round(gl, 2),
        "profit_factor": _pf(gp, gl),
        "win_rate": round(float(wins.mean() * 100), 1),
        "avg_trade": round(float(pnl.mean()), 2),
        "avg_points": round(float(pts.mean()), 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "payoff_ratio": round(avg_win / abs(avg_loss), 2) if avg_loss else None,
        "largest_win": round(float(pnl.max()), 2),
        "largest_loss": round(float(pnl.min()), 2),
        "max_drawdown": round(max_dd, 2),
        "recovery_factor": round(float(pnl.sum()) / abs(max_dd), 2) if max_dd < 0 else None,
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "sortino": round(sortino, 2) if sortino is not None else None,
        "max_consecutive_losses": _streak(~wins),
        "max_consecutive_wins": _streak(wins),
        "avg_minutes_in_trade": round(float(np.mean([t.minutes for t in trades])), 1),
        "commissions": round(float(sum(t.commission for t in trades)), 2),
        "long": _group([t for t in trades if t.side > 0]),
        "short": _group([t for t in trades if t.side < 0]),
        "by_year": by_year,
        "by_hour": by_hour,
        "profitable_years": prof_years,
        "years": len(by_year),
        "exit_reasons": dict(Counter(t.reason for t in trades)),
        "best_day": round(float(dvec.max()), 2),
        "worst_day": round(float(dvec.min()), 2),
    })
    base["verdict"] = verdict(base)
    return base


def verdict(s: dict) -> dict:
    n = s.get("trades", 0)
    pf = s.get("profit_factor")
    if n == 0:
        return {"tone": "bad", "label": "No trades", "text": "The rules never triggered. Loosen the conditions or widen the entry window."}
    if n < 30:
        return {"tone": "warn", "label": "Too few trades to judge",
                "text": f"Only {n} trades. A sample this small is mostly luck; test a longer period or broader rules."}
    yrs, py = s.get("years", 0), s.get("profitable_years", 0)
    consistency = ""
    if yrs >= 3:
        consistency = f" Profitable in {py} of {yrs} years."
        if py / yrs < 0.6 and s.get("net_pnl", 0) > 0:
            consistency += " Results lean on a few good years."
    if pf is None or s["net_pnl"] <= 0 or pf < 0.97:
        return {"tone": "bad", "label": "Loses money after costs",
                "text": "Commissions and slippage eat the edge, if there was one." + consistency}
    if pf < 1.1:
        return {"tone": "warn", "label": "Roughly breakeven after costs",
                "text": "Too thin to survive a little extra slippage or a regime change." + consistency}
    if pf < 1.3:
        return {"tone": "ok", "label": "Modest edge",
                "text": "Worth exploring. Check that it holds out-of-sample and on a sister market." + consistency}
    return {"tone": "good", "label": "Strong historical edge",
            "text": "Looks good on paper. Before trusting it, re-test on dates you did not tune on and watch for overfitting." + consistency}


def equity_curve(trades, max_points: int = 1000) -> list[list]:
    if not trades:
        return []
    eq = np.cumsum([t.pnl for t in trades])
    ts = np.array([t.exit_ts // 1_000_000 for t in trades])
    pts = [[int(ts[i]), round(float(eq[i]), 2)] for i in range(len(eq))]
    if len(pts) <= max_points:
        return pts
    # keep extremes inside each bucket so drawdowns stay visible
    idx = set([0, len(pts) - 1])
    edges = np.linspace(0, len(pts), max_points // 2 + 1).astype(int)
    for a, b in zip(edges[:-1], edges[1:]):
        if b > a:
            seg = eq[a:b]
            idx.add(a + int(seg.argmax()))
            idx.add(a + int(seg.argmin()))
    return [pts[i] for i in sorted(idx)]
