"""Strategy specification: the JSON an AI assistant (or a user) sends us."""
from __future__ import annotations

import re
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import expr
from .contracts import CONTRACTS

_TF_RE = re.compile(r"^(\d+)\s*(m|min|h|hr)$", re.I)
_HHMM = r"^([01]?\d|2[0-3]):[0-5]\d$"


def parse_timeframe(tf: str) -> int:
    m = _TF_RE.match(tf.strip())
    if not m:
        raise ValueError("timeframe must look like '1m', '5m', '15m', '1h'")
    n = int(m.group(1)) * (60 if m.group(2).lower().startswith("h") else 1)
    if n < 1 or n > 240:
        raise ValueError("timeframe must be between 1m and 4h")
    return n


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Distance(_Base):
    """How far from the entry price a stop/target sits."""
    type: Literal["points", "ticks", "percent", "atr", "price", "r"] = Field(
        description="points | ticks | percent (of entry) | atr (multiple of ATR) | "
                    "price (an absolute price from an expression, e.g. 'or_low()') | "
                    "r (targets/breakeven only: multiple of the initial stop distance)")
    value: Optional[float] = Field(None, description="Amount for points/ticks/percent/atr/r", gt=0)
    atr_length: int = Field(14, ge=1, le=500, description="ATR length when type='atr'")
    price: Optional[str] = Field(None, description="Price expression when type='price'")

    @model_validator(mode="after")
    def _check(self):
        if self.type == "price":
            if not self.price:
                raise ValueError("type 'price' needs a 'price' expression, e.g. \"or_low()\"")
            expr.validate(self.price)
        elif self.value is None:
            raise ValueError(f"type '{self.type}' needs a positive 'value'")
        return self


class EntryOrder(_Base):
    type: Literal["market", "stop", "limit"] = Field(
        "market", description="market = fill at the next bar's open after the signal; "
                              "stop/limit = resting order at 'price'")
    price: Optional[str] = Field(None, description="Price expression for stop/limit orders, e.g. 'or_high() + tick'")
    valid_bars: int = Field(1, ge=1, le=500, description="How many strategy bars a stop/limit order stays working")

    @model_validator(mode="after")
    def _check(self):
        if self.type != "market":
            if not self.price:
                raise ValueError(f"{self.type} orders need a 'price' expression")
            expr.validate(self.price)
        return self


class Window(_Base):
    start: str = Field(pattern=_HHMM, description="HH:MM New York time")
    end: str = Field(pattern=_HHMM, description="HH:MM New York time")


class Strategy(_Base):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field("", max_length=2000, description="Plain-language summary of the idea")
    symbol: str = Field("NQ", description="NQ, MNQ, ES, MES, GC or MGC")
    timeframe: str = Field("5m", description="Bar size the rules are evaluated on, e.g. 1m, 5m, 15m, 1h")
    start: Optional[date] = Field(None, description="First session date to test (default: all data)")
    end: Optional[date] = Field(None, description="Last session date to test (default: all data)")

    long_entry: Optional[str] = Field(None, description="Condition to go long, e.g. 'close > or_high(30)'")
    short_entry: Optional[str] = Field(None, description="Condition to go short")
    long_order: EntryOrder = Field(default_factory=EntryOrder)
    short_order: EntryOrder = Field(default_factory=EntryOrder)

    entry_window: Optional[Window] = Field(None, description="Only take signals whose bar closes inside this window")
    days: Optional[list[int]] = Field(None, description="Allowed weekdays 0=Mon..4=Fri (default all)")
    max_trades_per_day: Optional[int] = Field(None, ge=1, le=100)

    stop: Optional[Distance] = None
    target: Optional[Distance] = None
    trailing_stop: Optional[Distance] = Field(None, description="Trails from the best price since entry")
    breakeven_after: Optional[Distance] = Field(None, description="Move stop to entry once price moves this far in favour")

    long_exit: Optional[str] = Field(None, description="Condition that closes a long at the next bar open")
    short_exit: Optional[str] = Field(None, description="Condition that closes a short at the next bar open")
    exit_time: Optional[str] = Field(None, pattern=_HHMM, description="Flatten at this New York time")
    max_bars_in_trade: Optional[int] = Field(None, ge=1, le=100000)
    flatten_at_session_end: bool = Field(True, description="Close open trades at the 17:00 ET session end")

    contracts: int = Field(1, ge=1, le=100)
    commission_per_side: Optional[float] = Field(None, ge=0, le=50, description="$ per contract per side (default by symbol)")
    slippage_ticks: float = Field(1.0, ge=0, le=20, description="Ticks of slippage on market and stop fills, each side")

    @field_validator("symbol")
    @classmethod
    def _sym(cls, v: str) -> str:
        v = v.upper().strip()
        if v not in CONTRACTS:
            raise ValueError(f"symbol must be one of {', '.join(CONTRACTS)}")
        return v

    @field_validator("timeframe")
    @classmethod
    def _tf(cls, v: str) -> str:
        parse_timeframe(v)
        return v.strip().lower()

    @field_validator("days")
    @classmethod
    def _days(cls, v):
        if v is not None and (not v or any(d not in range(5) for d in v)):
            raise ValueError("days must be a list of 0..4 (Mon..Fri)")
        return v

    @model_validator(mode="after")
    def _check(self):
        if not self.long_entry and not self.short_entry:
            raise ValueError("Give at least one of long_entry or short_entry")
        for f in ("long_entry", "short_entry", "long_exit", "short_exit"):
            v = getattr(self, f)
            if v:
                expr.validate(v)
        if self.trailing_stop and self.trailing_stop.type in ("price", "r"):
            raise ValueError("trailing_stop supports points, ticks, percent or atr")
        if self.stop and self.stop.type == "r":
            raise ValueError("stop cannot be type 'r'")
        if self.start and self.end and self.start > self.end:
            raise ValueError("start must be before end")
        return self

    @property
    def tf_minutes(self) -> int:
        return parse_timeframe(self.timeframe)


def strategy_json_schema() -> dict:
    """JSON schema with $refs inlined (some AI clients dislike $ref)."""
    schema = Strategy.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                merged = {k: v for k, v in node.items() if k != "$ref"}
                merged.update(inline(defs[name]))
                return merged
            return {k: inline(v) for k, v in node.items()}
        if isinstance(node, list):
            return [inline(x) for x in node]
        return node

    return inline(schema)
