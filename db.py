"""Database models (SQLite by default, Postgres via DATABASE_URL)."""
from __future__ import annotations

import json
import secrets
import zlib
from datetime import datetime, timezone

from sqlalchemy import (Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text,
                        create_engine, event, select, update)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from . import config

_url = config.DATABASE_URL
for _prefix in ("postgres://", "postgresql://"):  # hosts hand these out; we use the psycopg 3 driver
    if _url.startswith(_prefix):
        _url = "postgresql+psycopg://" + _url[len(_prefix):]
_kw = {"connect_args": {"check_same_thread": False}} if _url.startswith("sqlite") else {"pool_pre_ping": True}
engine = create_engine(_url, **_kw)

if _url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(conn, _):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_token(n: int = 24) -> str:
    return secrets.token_urlsafe(n)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    plan: Mapped[str] = mapped_column(String(20), default="free")
    subscription_status: Mapped[str] = mapped_column(String(30), default="")
    credits: Mapped[int] = mapped_column(Integer, default=0)
    connector_token: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=new_token)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    referral_code: Mapped[str] = mapped_column(String(16), unique=True, index=True, default=lambda: secrets.token_hex(4))
    referred_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)

    backtests: Mapped[list["Backtest"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Backtest(Base):
    __tablename__ = "backtests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(16), unique=True, index=True, default=lambda: secrets.token_hex(6))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    symbol: Mapped[str] = mapped_column(String(8))
    timeframe: Mapped[str] = mapped_column(String(8))
    spec_json: Mapped[str] = mapped_column(Text)
    stats_json: Mapped[str] = mapped_column(Text)
    equity_json: Mapped[str] = mapped_column(Text)
    trades_blob: Mapped[bytes] = mapped_column(LargeBinary)
    warnings_json: Mapped[str] = mapped_column(Text, default="[]")
    tags: Mapped[str] = mapped_column(String(300), default="")
    source: Mapped[str] = mapped_column(String(20), default="web")  # web | ai
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("backtests.id", ondelete="SET NULL"), nullable=True)
    net_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    profit_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_trades: Mapped[int] = mapped_column(Integer, default=0)
    runtime_ms: Mapped[int] = mapped_column(Integer, default=0)
    demo_data: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    user: Mapped[User] = relationship(back_populates="backtests")

    @property
    def spec(self) -> dict:
        return json.loads(self.spec_json)

    @property
    def stats(self) -> dict:
        return json.loads(self.stats_json)

    @property
    def equity(self) -> list:
        return json.loads(self.equity_json)

    @property
    def warnings(self) -> list:
        return json.loads(self.warnings_json or "[]")

    @property
    def tag_list(self) -> list[str]:
        return [t for t in self.tags.split(",") if t]

    def trades(self) -> list[dict]:
        return json.loads(zlib.decompress(self.trades_blob))


class CreditEntry(Base):
    __tablename__ = "credit_ledger"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ReferralEarning(Base):
    __tablename__ = "referral_earnings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referrer_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    referred_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    invoice_id: Mapped[str] = mapped_column(String(64), unique=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    paid_out: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ProcessedEvent(Base):
    """Stripe webhook idempotency."""
    __tablename__ = "stripe_events"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


def init_db() -> None:
    Base.metadata.create_all(engine)


def add_credits(db: Session, user_id: int, delta: int, reason: str) -> None:
    db.execute(update(User).where(User.id == user_id).values(credits=User.credits + delta))
    db.add(CreditEntry(user_id=user_id, delta=delta, reason=reason))


def set_credits(db: Session, user: User, amount: int, reason: str) -> None:
    delta = amount - user.credits
    user.credits = amount
    db.add(CreditEntry(user_id=user.id, delta=delta, reason=reason))


def try_spend_credits(db: Session, user_id: int, amount: int, reason: str) -> bool:
    """Atomically take credits; False if the balance is too low."""
    res = db.execute(update(User).where(User.id == user_id, User.credits >= amount)
                     .values(credits=User.credits - amount))
    if res.rowcount != 1:
        return False
    db.add(CreditEntry(user_id=user_id, delta=-amount, reason=reason))
    return True


def get_user_by_token(db: Session, token: str) -> User | None:
    return db.scalar(select(User).where(User.connector_token == token))
