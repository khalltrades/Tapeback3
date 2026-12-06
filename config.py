"""All settings come from environment variables (see .env.example)."""
import os
import secrets


def _load_dotenv(path: str) -> None:
    """Minimal .env reader (KEY=VALUE lines). Real environment variables win."""
    if not os.path.exists(path):
        return
    for raw in open(path, encoding="utf-8"):
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), val)


_load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


APP_NAME = _env("APP_NAME", "Tapeback")
APP_BYLINE = _env("APP_BYLINE", "by KhallTrades")  # shown next to the logo; blank to hide
FULL_NAME = f"{APP_NAME} {APP_BYLINE}".strip()
BASE_URL = _env("BASE_URL", "http://localhost:8000").rstrip("/")
SECRET_KEY = _env("SECRET_KEY") or secrets.token_hex(32)  # set a fixed value in production!
DATABASE_URL = _env("DATABASE_URL", "sqlite:///./tapeback.db")
DATA_DIR = _env("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data"))
os.environ.setdefault("DATA_DIR", DATA_DIR)

SUPPORT_EMAIL = _env("SUPPORT_EMAIL", "support@example.com")
FREE_CREDITS = int(_env("FREE_CREDITS", "5"))
CREDITS_PER_BACKTEST = int(_env("CREDITS_PER_BACKTEST", "1"))
REFERRAL_RATE = float(_env("REFERRAL_RATE", "0.30"))
ADMIN_EMAILS = {e.strip().lower() for e in _env("ADMIN_EMAILS").split(",") if e.strip()}
SECURE_COOKIES = BASE_URL.startswith("https://")

STRIPE_SECRET_KEY = _env("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = _env("STRIPE_WEBHOOK_SECRET")
STRIPE_PRICES = {
    "starter": _env("STRIPE_PRICE_STARTER"),
    "trader": _env("STRIPE_PRICE_TRADER"),
    "pro": _env("STRIPE_PRICE_PRO"),
}
BILLING_ENABLED = bool(STRIPE_SECRET_KEY and all(STRIPE_PRICES.values()))
