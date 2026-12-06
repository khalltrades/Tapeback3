"""The strategy-language guide shown to AI assistants and on /docs."""
import json

from .engine.contracts import CONTRACTS
from .engine.expr import FUNCTIONS, VARIABLES

EXAMPLES = [
    {
        "title": "30-minute opening range breakout on NQ (bracket of stop orders)",
        "spec": {
            "name": "NQ 30m ORB, 2R target",
            "symbol": "NQ", "timeframe": "5m",
            "long_entry": "true", "short_entry": "true",
            "long_order": {"type": "stop", "price": "or_high(30) + tick", "valid_bars": 18},
            "short_order": {"type": "stop", "price": "or_low(30) - tick", "valid_bars": 18},
            "entry_window": {"start": "10:00", "end": "10:00"},
            "stop": {"type": "price", "price": "(or_high(30) + or_low(30)) / 2"},
            "target": {"type": "r", "value": 2},
            "exit_time": "15:55", "max_trades_per_day": 1,
        },
    },
    {
        "title": "EMA 9/21 cross with VWAP filter on ES, ATR stop and trail",
        "spec": {
            "name": "ES EMA cross + VWAP",
            "symbol": "ES", "timeframe": "5m",
            "long_entry": "crosses_above(ema(close, 9), ema(close, 21)) and close > vwap()",
            "short_entry": "crosses_below(ema(close, 9), ema(close, 21)) and close < vwap()",
            "entry_window": {"start": "09:45", "end": "15:00"},
            "stop": {"type": "atr", "value": 1.5, "atr_length": 14},
            "trailing_stop": {"type": "atr", "value": 2},
            "exit_time": "15:55",
        },
    },
    {
        "title": "Gold: buy a break of the prior day high, 20-tick stop, breakeven at 1R",
        "spec": {
            "name": "GC prior-day-high break",
            "symbol": "GC", "timeframe": "15m",
            "long_entry": "close > prev_high() and prev(close) <= prev_high()",
            "entry_window": {"start": "08:30", "end": "12:00"},
            "stop": {"type": "ticks", "value": 20},
            "target": {"type": "r", "value": 2},
            "breakeven_after": {"type": "r", "value": 1},
            "exit_time": "13:25", "max_trades_per_day": 1,
        },
    },
    {
        "title": "RSI(2) pullback on MES with a limit entry below the bar",
        "spec": {
            "name": "MES RSI2 dip buy",
            "symbol": "MES", "timeframe": "15m",
            "long_entry": "rsi(close, 2) < 10 and close > sma(close, 200)",
            "long_order": {"type": "limit", "price": "close - 2", "valid_bars": 2},
            "long_exit": "rsi(close, 2) > 70",
            "stop": {"type": "points", "value": 10},
            "entry_window": {"start": "09:45", "end": "15:30"},
            "contracts": 2,
        },
    },
]

RULES = """\
How fills are simulated (conservative on purpose):
- Rules are checked when each strategy bar CLOSES. A market order fills at the open of the next 1-minute bar plus slippage.
- Stops, targets and resting orders are then tracked on 1-minute bars.
- Stop orders that gap through fill at the open; otherwise at the stop price. Slippage applies to market and stop fills.
- Limit orders and profit targets need price to trade THROUGH them by one tick.
- If a stop and a target are both hit in the same minute, the stop counts.
- Default costs: 1 tick slippage per side and a per-contract commission per side (editable).
- Times are New York time. NQ/ES regular session 09:30-16:00, GC 08:20-13:30. The futures session runs 18:00-17:00.
- Trades are flattened at the 17:00 session end unless flatten_at_session_end is false.
- If long and short stop/limit orders are both placed, they work as one-cancels-other.
"""


def guide_text() -> str:
    syms = ", ".join(f"{c.symbol} (${c.point_value:g}/pt, tick {c.tick_size:g})" for c in CONTRACTS.values())
    parts = [
        "TAPEBACK STRATEGY LANGUAGE",
        "A strategy is a JSON object. Rules are short expressions such as "
        "\"close > or_high(30) and time < '11:00'\".",
        f"Symbols: {syms}.",
        "",
        "Fields:",
        "  name (required), description, symbol, timeframe ('1m'..'4h'), start/end ('YYYY-MM-DD')",
        "  long_entry / short_entry: condition expressions (at least one)",
        "  long_order / short_order: {type: market|stop|limit, price: expression, valid_bars}",
        "  entry_window: {start:'HH:MM', end:'HH:MM'} checked against the signal bar's CLOSE time",
        "  days: [0..4] weekdays, max_trades_per_day",
        "  stop / target / trailing_stop / breakeven_after: {type: points|ticks|percent|atr|price|r, value, atr_length, price}",
        "     'price' uses an expression for an absolute level (e.g. or_low(30)); 'r' = multiple of the initial stop distance",
        "  long_exit / short_exit: condition that exits at the next bar's open",
        "  exit_time 'HH:MM', max_bars_in_trade, flatten_at_session_end (default true)",
        "  contracts, commission_per_side ($), slippage_ticks (default 1)",
        "",
        "Expressions: numbers, + - * /, comparisons, and/or/not, parentheses, times as 'HH:MM' strings.",
        "Variables:",
        *[f"  {k}: {v}" for k, v in VARIABLES.items()],
        "Functions:",
        *[f"  {doc}" for _, doc in FUNCTIONS.values()],
        "",
        RULES,
        "Examples:",
    ]
    for ex in EXAMPLES:
        parts.append(f"# {ex['title']}")
        parts.append(json.dumps(ex["spec"], indent=1))
    return "\n".join(parts)
