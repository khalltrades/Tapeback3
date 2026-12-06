"""Subscription plans. Change prices/credits here AND in your Stripe dashboard."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    price: int            # USD per month, display only (Stripe holds the real price)
    credits: int          # monthly credits, reset each paid invoice
    tools: bool           # compare, re-run, tags, CSV export
    blurb: str
    features: tuple


PLANS = {
    "starter": Plan("starter", "Starter", 19, 100, False, "Test your main setups",
                    ("100 backtests / month", "NQ, ES, GC + micros", "Full trade logs", "Connector for Claude, ChatGPT, Cursor")),
    "trader": Plan("trader", "Trader", 35, 400, True, "For active strategy work",
                   ("400 backtests / month", "Everything in Starter", "Compare tests side by side",
                    "One-click re-runs with changes", "Tags + CSV export")),
    "pro": Plan("pro", "Pro", 69, 2000, True, "For heavy researchers",
                ("2,000 backtests / month", "Everything in Trader", "Priority support")),
}

FREE = Plan("free", "Free trial", 0, 0, False, "", ())


def get_plan(key: str | None) -> Plan:
    return PLANS.get(key or "", FREE)
