"""Stripe subscriptions: Checkout, Customer Portal and the webhook.

Credits reset to the plan allowance every time an invoice is paid (unused
credits don't roll over). Referral commissions are recorded on each paid
invoice of a referred customer; you pay them out manually from /admin.
"""
from __future__ import annotations

import logging

import stripe
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .db import ProcessedEvent, ReferralEarning, User, set_credits
from .plans import PLANS

log = logging.getLogger("tapeback.billing")


def client() -> stripe.StripeClient:
    if not config.BILLING_ENABLED:
        raise RuntimeError("Billing is not configured (set STRIPE_* environment variables).")
    return stripe.StripeClient(config.STRIPE_SECRET_KEY)


def plan_for_price(price_id: str | None) -> str | None:
    for key, pid in config.STRIPE_PRICES.items():
        if pid and pid == price_id:
            return key
    return None


def checkout_url(user: User, plan_key: str) -> str:
    if plan_key not in PLANS:
        raise ValueError("unknown plan")
    params = {
        "mode": "subscription",
        "line_items": [{"price": config.STRIPE_PRICES[plan_key], "quantity": 1}],
        "success_url": f"{config.BASE_URL}/app?welcome=1",
        "cancel_url": f"{config.BASE_URL}/app/billing",
        "client_reference_id": str(user.id),
        "allow_promotion_codes": True,
        "subscription_data": {"metadata": {"user_id": str(user.id)}},
        "metadata": {"user_id": str(user.id), "plan": plan_key},
    }
    if user.stripe_customer_id:
        params["customer"] = user.stripe_customer_id
    else:
        params["customer_email"] = user.email
    session = client().v1.checkout.sessions.create(params=params)
    return session.url


def portal_url(user: User) -> str:
    s = client().v1.billing_portal.sessions.create(
        params={"customer": user.stripe_customer_id, "return_url": f"{config.BASE_URL}/app/billing"})
    return s.url


def _get(obj, *path, default=None):
    cur = obj
    for p in path:
        if cur is None:
            return default
        try:
            cur = cur[p]
        except (KeyError, IndexError, TypeError):
            return default
    return cur


def _invoice_subscription(inv) -> str | None:
    # Older API versions: invoice.subscription; newer: invoice.parent.subscription_details.subscription
    return _get(inv, "subscription") or _get(inv, "parent", "subscription_details", "subscription")


def _invoice_price(inv) -> str | None:
    line = _get(inv, "lines", "data", 0)
    return (_get(line, "price", "id") or _get(line, "pricing", "price_details", "price")
            or _get(line, "plan", "id"))


def _user_for_customer(db: Session, customer_id: str | None) -> User | None:
    if not customer_id:
        return None
    return db.scalar(select(User).where(User.stripe_customer_id == customer_id))


def handle_event(db: Session, payload: bytes, sig_header: str | None) -> str:
    event = stripe.Webhook.construct_event(payload, sig_header, config.STRIPE_WEBHOOK_SECRET)
    if db.get(ProcessedEvent, event["id"]):
        return "duplicate"
    etype = event["type"]
    obj = event["data"]["object"]

    if etype == "checkout.session.completed":
        uid = _get(obj, "client_reference_id") or _get(obj, "metadata", "user_id")
        user = db.get(User, int(uid)) if uid else None
        if user:
            user.stripe_customer_id = _get(obj, "customer")
            user.stripe_subscription_id = _get(obj, "subscription")
            plan = _get(obj, "metadata", "plan")
            if plan in PLANS:
                user.plan = plan
            user.subscription_status = "active"

    elif etype == "invoice.paid":
        user = _user_for_customer(db, _get(obj, "customer"))
        if user is None:
            # checkout.session.completed may arrive after the first invoice
            sub_id = _invoice_subscription(obj)
            if sub_id:
                sub = client().v1.subscriptions.retrieve(sub_id)
                uid = _get(sub, "metadata", "user_id")
                user = db.get(User, int(uid)) if uid else None
                if user:
                    user.stripe_customer_id = _get(obj, "customer")
                    user.stripe_subscription_id = sub_id
        if user:
            plan = None
            sub_id = _invoice_subscription(obj)
            if sub_id:  # the subscription is the source of truth (proration invoices list old prices too)
                sub = client().v1.subscriptions.retrieve(sub_id)
                plan = plan_for_price(_get(sub, "items", "data", 0, "price", "id"))
            plan = plan or plan_for_price(_invoice_price(obj)) or user.plan
            if plan in PLANS:
                user.plan = plan
                user.subscription_status = "active"
                allowance = PLANS[plan].credits
                if _get(obj, "billing_reason") == "subscription_update":
                    if user.credits < allowance:  # upgrade mid-cycle: top up, never take away
                        set_credits(db, user, allowance, f"upgrade top-up ({plan})")
                else:
                    set_credits(db, user, allowance, f"monthly refill ({plan})")
            amount = int(_get(obj, "amount_paid", default=0) or 0)
            if user.referred_by_id and amount > 0:
                exists = db.scalar(select(ReferralEarning).where(ReferralEarning.invoice_id == obj["id"]))
                if not exists:
                    db.add(ReferralEarning(referrer_id=user.referred_by_id, referred_user_id=user.id,
                                           invoice_id=obj["id"], amount_cents=round(amount * config.REFERRAL_RATE)))

    elif etype in ("customer.subscription.updated", "customer.subscription.created"):
        user = _user_for_customer(db, _get(obj, "customer"))
        if user:
            user.subscription_status = _get(obj, "status", default="")
            plan = plan_for_price(_get(obj, "items", "data", 0, "price", "id"))
            if plan:
                user.plan = plan

    elif etype == "customer.subscription.deleted":
        user = _user_for_customer(db, _get(obj, "customer"))
        if user:
            user.plan = "free"
            user.subscription_status = "canceled"
            set_credits(db, user, 0, "subscription ended")

    elif etype == "invoice.payment_failed":
        user = _user_for_customer(db, _get(obj, "customer"))
        if user:
            user.subscription_status = "past_due"

    db.add(ProcessedEvent(id=event["id"]))
    db.commit()
    return etype
