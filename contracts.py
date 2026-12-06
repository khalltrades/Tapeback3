"""Contract specifications.

Micro contracts share price data with their full-size sibling; only the
dollar multiplier and default commission change.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Contract:
    symbol: str
    name: str
    data_symbol: str          # which price file to read
    tick_size: float
    point_value: float        # dollars per 1.00 price move per contract
    commission_per_side: float  # default $ per contract per side (editable per test)
    rth_open: str             # "HH:MM" America/New_York
    rth_close: str

    @property
    def tick_value(self) -> float:
        return self.tick_size * self.point_value


CONTRACTS: dict[str, Contract] = {
    "NQ": Contract("NQ", "E-mini Nasdaq-100", "NQ", 0.25, 20.0, 2.50, "09:30", "16:00"),
    "MNQ": Contract("MNQ", "Micro E-mini Nasdaq-100", "NQ", 0.25, 2.0, 0.85, "09:30", "16:00"),
    "ES": Contract("ES", "E-mini S&P 500", "ES", 0.25, 50.0, 2.50, "09:30", "16:00"),
    "MES": Contract("MES", "Micro E-mini S&P 500", "ES", 0.25, 5.0, 0.85, "09:30", "16:00"),
    "GC": Contract("GC", "Gold", "GC", 0.10, 100.0, 2.50, "08:20", "13:30"),
    "MGC": Contract("MGC", "Micro Gold", "GC", 0.10, 10.0, 0.85, "08:20", "13:30"),
}

DATA_SYMBOLS = sorted({c.data_symbol for c in CONTRACTS.values()})


def get_contract(symbol: str) -> Contract:
    s = symbol.upper().strip()
    if s not in CONTRACTS:
        raise ValueError(f"Unknown symbol '{symbol}'. Supported: {', '.join(CONTRACTS)}")
    return CONTRACTS[s]


def hhmm_to_minutes(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)
