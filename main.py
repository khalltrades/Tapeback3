"""Tapeback web app: marketing site, accounts, vault, billing, connector."""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from urllib.parse import quote, urlparse

from markupsafe import Markup
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import config  # noqa: F401  (sets DATA_DIR before the engine loads)
from . import billing
from .auth import clear_login, hash_password, login_limiter, read_session, set_login, verify_password
from .db import (Backtest, CreditEntry, ReferralEarning, SessionLocal, User, add_credits, init_db, new_token,
                 set_credits)
from .guide import EXAMPLES, RULES, guide_text
from .engine.contracts import CONTRACTS
from .engine.expr import FUNCTIONS, VARIABLES
from .mcp_server import router as mcp_router
from .plans import PLANS, get_plan
from .services import (UserError, compare, data_coverage, get_user_backtest, is_demo_data, rerun,
                       require_tools, run_backtest_for_user, set_tags)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("tapeback")
HERE = os.path.dirname(__file__)

@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title=config.APP_NAME, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
app.include_router(mcp_router)
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
templates.env.globals.update(app_name=config.APP_NAME, app_byline=config.APP_BYLINE, full_name=config.FULL_NAME, base_url=config.BASE_URL, plans=PLANS,
                             support_email=config.SUPPORT_EMAIL, free_credits=config.FREE_CREDITS)
templates.env.filters["money"] = lambda v: "—" if v is None else (("-$" if v < 0 else "$") + f"{abs(v):,.0f}")
templates.env.filters["cell"] = lambda v: "—" if v is None else (
    f"{v:,}" if isinstance(v, int) else (f"{v:,.0f}" if abs(v) >= 1000 else f"{v:,.2f}") if isinstance(v, float) else v)
templates.env.filters["num"] = lambda v, d=2: "—" if v is None else f"{v:,.{d}f}"
templates.env.filters["tojson_safe"] = lambda v: Markup(
    json.dumps(v).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


# --------------------------------------------------------------------------
# plumbing
# --------------------------------------------------------------------------

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = read_session(request)
    return db.get(User, uid) if uid else None


def require_user(user: User | None = Depends(current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


@app.middleware("http")
async def same_origin_posts(request: Request, call_next):
    """Reject cross-site form posts (SameSite cookies already block most)."""
    path = request.url.path
    if request.method == "POST" and not path.startswith(("/mcp/", "/stripe/")):
        origin = request.headers.get("origin")
        if origin and origin != "null":
            if urlparse(origin).netloc != request.url.netloc and urlparse(origin).netloc != urlparse(config.BASE_URL).netloc:
                return PlainTextResponse("Cross-site request blocked", status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


def render(request: Request, name: str, user: User | None = None, **ctx):
    ctx.update(user=user, demo=is_demo_data(), plan=get_plan(user.plan) if user else None,
               billing_enabled=config.BILLING_ENABLED, fake_billing=_fake_billing())
    return templates.TemplateResponse(request, name, ctx)


def _fake_billing() -> bool:
    return not config.BILLING_ENABLED and os.environ.get("ALLOW_FAKE_BILLING") == "1"


def connector_url(user: User) -> str:
    return f"{config.BASE_URL}/mcp/{user.connector_token}"


# --------------------------------------------------------------------------
# marketing
# --------------------------------------------------------------------------

_sample = {"lock": threading.Lock(), "value": None, "demo": None}


def sample_report() -> dict | None:
    """A real report generated from the loaded data, for the landing page."""
    demo = is_demo_data()
    if _sample["value"] is not None and _sample["demo"] == demo:
        return _sample["value"]
    with _sample["lock"]:
        try:
            from .engine import Strategy, run
            spec = dict(EXAMPLES[0]["spec"])
            r = run(Strategy.model_validate(spec))
            s = r.stats
            _sample["value"] = {"spec": spec, "stats": s, "equity": r.equity, "demo": demo}
        except Exception:
            log.exception("sample report failed")
            _sample["value"] = None
        _sample["demo"] = demo
    return _sample["value"]


@app.get("/", response_class=HTMLResponse)
def landing(request: Request, user: User | None = Depends(current_user)):
    cov = data_coverage()
    return render(request, "landing.html", user, sample=sample_report(), coverage=cov)


@app.get("/docs", response_class=HTMLResponse)
def docs(request: Request, user: User | None = Depends(current_user)):
    return render(request, "docs.html", user, examples=EXAMPLES, functions=FUNCTIONS, variables=VARIABLES,
                  rules=RULES, contracts=CONTRACTS.values(), coverage=data_coverage())


@app.get("/docs/guide.txt", response_class=PlainTextResponse)
def guide_txt():
    return guide_text()


@app.get("/legal", response_class=HTMLResponse)
def legal(request: Request, user: User | None = Depends(current_user)):
    return render(request, "legal.html", user)


@app.get("/healthz")
def healthz():
    return {"ok": True, "demo_data": is_demo_data()}


@app.get("/r/{code}")
def referral_link(code: str):
    resp = RedirectResponse("/signup", status_code=303)
    resp.set_cookie("tb_ref", code[:16], max_age=60 * 60 * 24 * 60, httponly=True, samesite="lax")
    return resp


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, user: User | None = Depends(current_user)):
    if user:
        return RedirectResponse("/app", status_code=303)
    return render(request, "auth.html", None, mode="signup")


@app.post("/signup")
def signup(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    email = email.strip().lower()
    ip = request.client.host if request.client else "?"
    if not login_limiter.allow("signup:" + ip):
        return render(request, "auth.html", None, mode="signup", error="Too many attempts. Try again in a few minutes.")
    if "@" not in email or "." not in email.split("@")[-1] or len(email) > 254:
        return render(request, "auth.html", None, mode="signup", error="Enter a valid email address.", email=email)
    if len(password) < 8:
        return render(request, "auth.html", None, mode="signup", error="Use at least 8 characters.", email=email)
    if db.scalar(select(User).where(User.email == email)):
        return render(request, "auth.html", None, mode="signup", error="That email already has an account. Log in instead.", email=email)
    user = User(email=email, password_hash=hash_password(password), credits=0,
                is_admin=email in config.ADMIN_EMAILS)
    ref = request.cookies.get("tb_ref")
    if ref:
        referrer = db.scalar(select(User).where(User.referral_code == ref))
        if referrer:
            user.referred_by_id = referrer.id
    db.add(user)
    db.flush()
    if config.FREE_CREDITS:
        add_credits(db, user.id, config.FREE_CREDITS, "free trial")
    db.commit()
    resp = RedirectResponse("/app?welcome=1", status_code=303)
    set_login(resp, user.id)
    resp.delete_cookie("tb_ref")
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: User | None = Depends(current_user)):
    if user:
        return RedirectResponse("/app", status_code=303)
    return render(request, "auth.html", None, mode="login")


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    email = email.strip().lower()
    ip = request.client.host if request.client else "?"
    if not login_limiter.allow("login:" + ip) or not login_limiter.allow("login:" + email):
        return render(request, "auth.html", None, mode="login", error="Too many attempts. Try again in a few minutes.", email=email)
    user = db.scalar(select(User).where(User.email == email))
    if not user or not verify_password(password, user.password_hash):
        return render(request, "auth.html", None, mode="login", error="Wrong email or password.", email=email)
    if email in config.ADMIN_EMAILS and not user.is_admin:
        user.is_admin = True
        db.commit()
    resp = RedirectResponse("/app", status_code=303)
    set_login(resp, user.id)
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/", status_code=303)
    clear_login(resp)
    return resp


# --------------------------------------------------------------------------
# app: dashboard & vault
# --------------------------------------------------------------------------

@app.get("/app", response_class=HTMLResponse)
def dashboard(request: Request, q: str = "", tag: str = "", symbol: str = "",
              user: User = Depends(require_user), db: Session = Depends(get_db)):
    stmt = select(Backtest).where(Backtest.user_id == user.id).order_by(Backtest.created_at.desc())
    if symbol:
        stmt = stmt.where(Backtest.symbol == symbol.upper())
    if q:
        stmt = stmt.where(Backtest.name.ilike(f"%{q}%"))
    rows = db.scalars(stmt.limit(500)).all()
    if tag:
        rows = [b for b in rows if tag in b.tag_list]
    all_tags = sorted({t for b in db.scalars(select(Backtest).where(Backtest.user_id == user.id)).all() for t in b.tag_list})
    total = db.scalar(select(func.count()).select_from(Backtest).where(Backtest.user_id == user.id))
    return render(request, "dashboard.html", user, backtests=rows, total=total, connector=connector_url(user),
                  q=q, tag=tag, symbol=symbol, all_tags=all_tags, welcome=request.query_params.get("welcome"),
                  example=json.dumps(EXAMPLES[0]["spec"], indent=2), examples=EXAMPLES,
                  coverage=data_coverage())


@app.post("/app/run")
def run_from_web(request: Request, spec: str = Form(...), user: User = Depends(require_user),
                 db: Session = Depends(get_db)):
    try:
        bt = run_backtest_for_user(db, user, spec, source="web")
    except UserError as e:
        return _dashboard_error(request, user, db, str(e), spec)
    return RedirectResponse(f"/app/b/{bt.public_id}", status_code=303)


def _dashboard_error(request, user, db, msg, spec):
    rows = db.scalars(select(Backtest).where(Backtest.user_id == user.id).order_by(Backtest.created_at.desc()).limit(500)).all()
    return render(request, "dashboard.html", user, backtests=rows, total=len(rows), connector=connector_url(user),
                  q="", tag="", symbol="", all_tags=[], error=msg, example=spec, examples=EXAMPLES,
                  coverage=data_coverage(), open_runner=True)


@app.post("/app/connector/rotate")
def rotate_connector(user: User = Depends(require_user), db: Session = Depends(get_db)):
    u = db.get(User, user.id)
    u.connector_token = new_token()
    db.commit()
    return RedirectResponse("/app?rotated=1#connect", status_code=303)


@app.get("/app/b/{pid}", response_class=HTMLResponse)
def backtest_page(request: Request, pid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    try:
        bt = get_user_backtest(db, user, pid)
    except UserError:
        raise HTTPException(404)
    parent = db.get(Backtest, bt.parent_id) if bt.parent_id else None
    return render(request, "backtest.html", user, bt=bt, s=bt.stats, parent=parent,
                  spec_pretty=json.dumps(bt.spec, indent=2), error=request.query_params.get("error"))


@app.get("/app/b/{pid}/trades.json")
def trades_json(pid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    try:
        bt = get_user_backtest(db, user, pid)
    except UserError:
        raise HTTPException(404)
    return JSONResponse(bt.trades())


@app.get("/app/b/{pid}/trades.csv")
def trades_csv(pid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    try:
        require_tools(user, "CSV exports")
        bt = get_user_backtest(db, user, pid)
    except UserError as e:
        return RedirectResponse(f"/app/b/{pid}?error={quote(str(e))}", status_code=303)
    rows = bt.trades()
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    fname = "".join(ch if ch.isalnum() else "-" for ch in bt.name)[:60] or "trades"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fname}-{bt.public_id}.csv"'})


@app.post("/app/b/{pid}/tags")
def tags_post(pid: str, tags: str = Form(""), user: User = Depends(require_user), db: Session = Depends(get_db)):
    try:
        bt = get_user_backtest(db, user, pid)
        set_tags(db, user, bt, tags)
    except UserError as e:
        return RedirectResponse(f"/app/b/{pid}?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/app/b/{pid}", status_code=303)


@app.post("/app/b/{pid}/rerun")
def rerun_post(request: Request, pid: str, spec: str = Form(...), user: User = Depends(require_user),
               db: Session = Depends(get_db)):
    try:
        bt = get_user_backtest(db, user, pid)
        new_spec = json.loads(spec)
        if not isinstance(new_spec, dict):
            raise UserError("Strategy must be a JSON object.")
        new = rerun(db, user, bt, {k: v for k, v in new_spec.items()}, source="web")
    except json.JSONDecodeError as e:
        return RedirectResponse(f"/app/b/{pid}?error={quote('Invalid JSON: ' + e.msg)}", status_code=303)
    except UserError as e:
        return RedirectResponse(f"/app/b/{pid}?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/app/b/{new.public_id}", status_code=303)


@app.post("/app/b/{pid}/delete")
def delete_post(pid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    try:
        bt = get_user_backtest(db, user, pid)
    except UserError:
        raise HTTPException(404)
    db.delete(bt)
    db.commit()
    return RedirectResponse("/app", status_code=303)


@app.get("/app/compare", response_class=HTMLResponse)
def compare_page(request: Request, ids: str = "", user: User = Depends(require_user), db: Session = Depends(get_db)):
    try:
        require_tools(user, "Comparisons")
        id_list = [i for i in ids.split(",") if i][:6]
        if len(id_list) < 2:
            raise UserError("Pick at least two backtests to compare.")
        bts = [get_user_backtest(db, user, i) for i in id_list]
    except UserError as e:
        return render(request, "compare.html", user, error=str(e), bts=[], table=None)
    return render(request, "compare.html", user, bts=bts, table=compare(bts),
                  curves=[{"name": b.name, "points": b.equity} for b in bts])


# --------------------------------------------------------------------------
# billing & referrals
# --------------------------------------------------------------------------

@app.get("/app/billing", response_class=HTMLResponse)
def billing_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    ledger = db.scalars(select(CreditEntry).where(CreditEntry.user_id == user.id)
                        .order_by(CreditEntry.created_at.desc()).limit(25)).all()
    return render(request, "billing.html", user, ledger=ledger, error=request.query_params.get("error"))


@app.post("/app/billing/checkout/{plan_key}")
def checkout(plan_key: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    if plan_key not in PLANS:
        raise HTTPException(404)
    if _fake_billing():
        u = db.get(User, user.id)
        u.plan = plan_key
        u.subscription_status = "active (test mode)"
        set_credits(db, u, PLANS[plan_key].credits, f"test-mode plan: {plan_key}")
        db.commit()
        return RedirectResponse("/app/billing", status_code=303)
    if not config.BILLING_ENABLED:
        return RedirectResponse("/app/billing?error=" + quote("Billing is not set up yet."), status_code=303)
    if user.stripe_subscription_id and user.plan in PLANS:
        return RedirectResponse(billing.portal_url(user), status_code=303)
    return RedirectResponse(billing.checkout_url(user, plan_key), status_code=303)


@app.post("/app/billing/portal")
def portal(user: User = Depends(require_user)):
    if not (config.BILLING_ENABLED and user.stripe_customer_id):
        return RedirectResponse("/app/billing", status_code=303)
    return RedirectResponse(billing.portal_url(user), status_code=303)


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig = request.headers.get("stripe-signature")
    from starlette.concurrency import run_in_threadpool

    def work():
        with SessionLocal() as db:
            return billing.handle_event(db, payload, sig)
    try:
        result = await run_in_threadpool(work)
    except Exception as e:  # bad signature or our bug: let Stripe retry
        log.warning("webhook rejected: %s", e)
        return PlainTextResponse("bad request", status_code=400)
    return {"ok": True, "handled": result}


@app.get("/app/referrals", response_class=HTMLResponse)
def referrals(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    referred = db.scalars(select(User).where(User.referred_by_id == user.id)).all()
    earnings = db.scalars(select(ReferralEarning).where(ReferralEarning.referrer_id == user.id)
                          .order_by(ReferralEarning.created_at.desc())).all()
    owed = sum(e.amount_cents for e in earnings if not e.paid_out)
    paid = sum(e.amount_cents for e in earnings if e.paid_out)
    return render(request, "referrals.html", user, link=f"{config.BASE_URL}/r/{user.referral_code}",
                  referred=referred, earnings=earnings, owed=owed, paid=paid, rate=int(config.REFERRAL_RATE * 100))


# --------------------------------------------------------------------------
# admin
# --------------------------------------------------------------------------

def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise HTTPException(404)
    return user


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.created_at.desc()).limit(300)).all()
    owed = db.execute(select(ReferralEarning.referrer_id, func.sum(ReferralEarning.amount_cents))
                      .where(ReferralEarning.paid_out.is_(False)).group_by(ReferralEarning.referrer_id)).all()
    emails = {u.id: u.email for u in db.scalars(select(User).where(User.id.in_([o[0] for o in owed] or [0]))).all()}
    counts = dict(db.execute(select(Backtest.user_id, func.count()).group_by(Backtest.user_id)).all())
    paying = sum(1 for u in users if u.plan in PLANS and u.subscription_status.startswith("active"))
    mrr = sum(PLANS[u.plan].price for u in users if u.plan in PLANS and u.subscription_status.startswith("active"))
    return render(request, "admin.html", user, users=users, owed=[(r, emails.get(r), c) for r, c in owed],
                  counts=counts, paying=paying, mrr=mrr, coverage=data_coverage())


@app.post("/admin/credits")
def admin_credits(user_id: int = Form(...), amount: int = Form(...), admin_user: User = Depends(require_admin),
                  db: Session = Depends(get_db)):
    add_credits(db, user_id, amount, f"admin grant by {admin_user.email}")
    db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/payout/{referrer_id}")
def admin_payout(referrer_id: int, admin_user: User = Depends(require_admin), db: Session = Depends(get_db)):
    for e in db.scalars(select(ReferralEarning).where(ReferralEarning.referrer_id == referrer_id,
                                                      ReferralEarning.paid_out.is_(False))).all():
        e.paid_out = True
    db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    return templates.TemplateResponse(request, "404.html", {"user": None, "demo": False}, status_code=404)
