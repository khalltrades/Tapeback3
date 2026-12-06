"""Business logic shared by the web pages and the AI connector."""
from __future__ import annotations

import copy
import json
import os
import threading
import zlib

import pandas as pd
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .db import Backtest, User, add_credits, try_spend_credits
from .engine import ExprError, Strategy, run
from .engine.contracts import CONTRACTS, DATA_SYMBOLS
from .engine.data import coverage
from .plans import get_plan

_run_slots = threading.BoundedSemaphore(int(os.environ.get("MAX_CONCURRENT_RUNS", "2")))


class UserError(Exception):
    """A problem the user (or their AI) can fix. Message is safe to show."""


def is_demo_data() -> bool:
    return os.path.exists(os.path.join(config.DATA_DIR, "DEMO_DATA"))


def data_coverage() -> dict:
    out = {}
    for s in DATA_SYMBOLS:
        out[s] = coverage(s)
    return out


def format_validation(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"]) or "strategy"
        msg = err["msg"].replace("Value error, ", "")
        parts.append(f"{loc}: {msg}")
    return "Strategy is not valid -> " + "; ".join(parts)


def parse_strategy(spec: dict | str) -> Strategy:
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except json.JSONDecodeError as e:
            raise UserError(f"That isn't valid JSON: {e.msg} (line {e.lineno})")
    if not isinstance(spec, dict):
        raise UserError("Strategy must be a JSON object.")
    try:
        return Strategy.model_validate(spec)
    except ValidationError as e:
        raise UserError(format_validation(e))
    except ExprError as e:
        raise UserError(str(e))


def _trade_rows(trades, point_value: float) -> list[dict]:
    if not trades:
        return []
    et_in = pd.to_datetime([t.entry_ts for t in trades], utc=True).tz_convert("America/New_York")
    et_out = pd.to_datetime([t.exit_ts for t in trades], utc=True).tz_convert("America/New_York")
    rows = []
    for i, (t, a, b) in enumerate(zip(trades, et_in, et_out), 1):
        rows.append({
            "n": i, "side": "long" if t.side > 0 else "short",
            "entry_time": a.strftime("%Y-%m-%d %H:%M"), "entry_price": t.entry_price,
            "exit_time": b.strftime("%Y-%m-%d %H:%M"), "exit_price": t.exit_price,
            "exit_reason": t.reason, "contracts": t.contracts, "points": round(t.points, 2),
            "pnl": round(t.pnl, 2), "commission": round(t.commission, 2),
            "mae_points": round(t.mae, 2), "mfe_points": round(t.mfe, 2), "minutes": t.minutes,
        })
    return rows


def run_backtest_for_user(db: Session, user: User, spec: dict | str, source: str = "web",
                          parent: Backtest | None = None) -> Backtest:
    strategy = parse_strategy(spec)
    contract = CONTRACTS[strategy.symbol]
    if coverage(contract.data_symbol) is None:
        raise UserError(f"No data is loaded for {strategy.symbol} yet.")

    if strategy.commission_per_side is None:  # store the default so the test is reproducible later
        strategy.commission_per_side = contract.commission_per_side
    cost = config.CREDITS_PER_BACKTEST
    if not try_spend_credits(db, user.id, cost, f"backtest: {strategy.name[:80]}"):
        db.rollback()
        raise UserError("You're out of backtest credits. Upgrade or wait for your monthly refill: "
                        f"{config.BASE_URL}/app/billing")
    db.commit()

    try:
        with _run_slots:
            result = run(strategy)
    except ExprError as e:
        add_credits(db, user.id, cost, "refund: invalid strategy")
        db.commit()
        raise UserError(str(e))
    except Exception:
        add_credits(db, user.id, cost, "refund: engine error")
        db.commit()
        raise

    rows = _trade_rows(result.trades, contract.point_value)
    st = result.stats
    bt = Backtest(
        user_id=user.id, name=strategy.name, symbol=strategy.symbol, timeframe=strategy.timeframe,
        spec_json=strategy.model_dump_json(exclude_none=True),
        stats_json=json.dumps(st), equity_json=json.dumps(result.equity),
        trades_blob=zlib.compress(json.dumps(rows).encode()),
        warnings_json=json.dumps(result.warnings), source=source,
        parent_id=parent.id if parent else None,
        net_pnl=st.get("net_pnl", 0.0), profit_factor=st.get("profit_factor"),
        n_trades=st.get("trades", 0), runtime_ms=result.runtime_ms, demo_data=is_demo_data(),
    )
    db.add(bt)
    db.commit()
    db.refresh(bt)
    return bt


def deep_merge(base: dict, changes: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in changes.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def rerun(db: Session, user: User, bt: Backtest, changes: dict | None, source: str) -> Backtest:
    require_tools(user, "Re-runs")
    spec = deep_merge(bt.spec, changes or {})
    spec = {k: v for k, v in spec.items() if v is not None}
    if changes and "name" not in changes:
        spec["name"] = (bt.name + " (re-run)")[:120]
    return run_backtest_for_user(db, user, spec, source=source, parent=bt)


def require_tools(user: User, what: str) -> None:
    if not get_plan(user.plan).tools:
        raise UserError(f"{what} are part of the Trader and Pro plans: {config.BASE_URL}/app/billing")


def get_user_backtest(db: Session, user: User, ref: str | int) -> Backtest:
    ref = str(ref).strip()
    q = select(Backtest).where(Backtest.user_id == user.id)
    bt = db.scalar(q.where(Backtest.public_id == ref))
    if bt is None and ref.isdigit():
        bt = db.scalar(q.where(Backtest.id == int(ref)))
    if bt is None:
        raise UserError(f"No backtest '{ref}' in your vault.")
    return bt


def set_tags(db: Session, user: User, bt: Backtest, tags: list[str] | str) -> None:
    require_tools(user, "Tags")
    if isinstance(tags, str):
        tags = tags.split(",")
    clean = []
    for t in tags:
        t = "".join(ch for ch in t.strip().lower() if ch.isalnum() or ch in "-_ ").strip().replace(" ", "-")
        if t and t not in clean:
            clean.append(t[:30])
    bt.tags = ",".join(clean[:10])
    db.commit()


COMPARE_KEYS = [
    ("trades", "Trades"), ("win_rate", "Win rate %"), ("profit_factor", "Profit factor"),
    ("net_pnl", "Net P&L $"), ("avg_trade", "Avg trade $"), ("max_drawdown", "Max drawdown $"),
    ("sharpe", "Sharpe"), ("payoff_ratio", "Avg win / avg loss"), ("max_consecutive_losses", "Max losing streak"),
    ("profitable_years", "Profitable years"),
]


def compare(backtests: list[Backtest]) -> dict:
    return {
        "backtests": [{"id": b.public_id, "name": b.name, "symbol": b.symbol, "timeframe": b.timeframe,
                       "verdict": b.stats.get("verdict", {}).get("label")} for b in backtests],
        "rows": [{"metric": label, "values": [b.stats.get(k) for b in backtests]} for k, label in COMPARE_KEYS],
    }


def summary(bt: Backtest) -> dict:
    s = bt.stats
    keep = ["trades", "win_rate", "profit_factor", "net_pnl", "avg_trade", "max_drawdown", "sharpe",
            "payoff_ratio", "max_consecutive_losses", "profitable_years", "years", "first_date", "last_date",
            "commissions", "exit_reasons", "long", "short"]
    return {
        "id": bt.public_id, "name": bt.name, "symbol": bt.symbol, "timeframe": bt.timeframe,
        "verdict": s.get("verdict"), "stats": {k: s.get(k) for k in keep if k in s},
        "warnings": bt.warnings, "tags": bt.tag_list,
        "url": f"{config.BASE_URL}/app/b/{bt.public_id}",
        "demo_data": bt.demo_data, "created_at": bt.created_at.isoformat(),
    }
