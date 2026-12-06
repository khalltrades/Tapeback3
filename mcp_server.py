"""MCP connector (Streamable HTTP transport, JSON responses, stateless).

Each user gets a private URL: {BASE_URL}/mcp/{connector_token}. Pasting that
URL into Claude (Settings > Connectors > Add custom connector), ChatGPT
(developer-mode connectors) or Cursor (mcp.json) exposes the tools below.
The token in the URL is the credential, so users can rotate it from the app.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from . import config
from .auth import mcp_limiter
from .db import Backtest, SessionLocal, get_user_by_token
from .engine import strategy_json_schema
from .guide import guide_text
from .plans import get_plan
from .services import (UserError, compare, data_coverage, get_user_backtest, is_demo_data, rerun,
                       require_tools, run_backtest_for_user, set_tags, summary)

log = logging.getLogger("tapeback.mcp")
router = APIRouter()

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_INFO = {"name": "tapeback", "title": config.FULL_NAME, "version": "1.0.0"}

INSTRUCTIONS = f"""{config.APP_NAME} backtests futures strategies (NQ, ES, GC and their micros) on 1-minute historical data.
Workflow: (1) if unsure of the syntax call get_strategy_guide; (2) translate the user's idea into the strategy JSON
and call run_backtest; (3) report the verdict and key numbers honestly, including drawdown and trade count, and link
the vault page. Each run costs {config.CREDITS_PER_BACKTEST} credit; specs that fail validation are free, so fix the
error and retry. State assumptions you made (timeframe, stop, session window). Results are hypothetical and are not
financial advice; never present a backtest as a promise of future returns."""

RUN_DESC = (
    "Run a backtest and save it to the user's vault. Pass the strategy as JSON. Minimal example: "
    '{"name":"NQ ORB","symbol":"NQ","timeframe":"5m","long_entry":"close > or_high(30)",'
    '"entry_window":{"start":"10:00","end":"11:00"},"stop":{"type":"points","value":20},'
    '"target":{"type":"r","value":2},"exit_time":"15:55","max_trades_per_day":1}. '
    "Expressions use close/open/high/low/volume/time and functions like sma, ema, rsi, atr, vwap(), "
    "or_high(m), or_low(m), prev_high(), prev_low(), prev_close(), day_open(), crosses_above(a,b). "
    "Times are New York time strings like '09:45'. Call get_strategy_guide for the full reference."
)


def _tools() -> list[dict]:
    ref = {"type": "string", "description": "Backtest id from the vault (e.g. 'a1b2c3d4e5f6')"}
    return [
        {"name": "get_strategy_guide", "title": "Strategy language guide",
         "description": "Full reference for the strategy JSON: fields, every function, fill rules and worked examples.",
         "inputSchema": {"type": "object", "properties": {}},
         "annotations": {"readOnlyHint": True}},
        {"name": "run_backtest", "title": "Run backtest", "description": RUN_DESC,
         "inputSchema": {"type": "object", "properties": {"strategy": strategy_json_schema()},
                         "required": ["strategy"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": False}},
        {"name": "list_backtests", "title": "List saved backtests",
         "description": "List backtests in the user's vault, newest first.",
         "inputSchema": {"type": "object", "properties": {
             "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
             "tag": {"type": "string", "description": "Only backtests with this tag"},
             "symbol": {"type": "string"}}},
         "annotations": {"readOnlyHint": True}},
        {"name": "get_backtest", "title": "Get backtest details",
         "description": "Full statistics for one backtest: verdict, by-year and by-hour breakdowns, exit reasons and the exact strategy JSON.",
         "inputSchema": {"type": "object", "properties": {"id": ref}, "required": ["id"]},
         "annotations": {"readOnlyHint": True}},
        {"name": "get_trades", "title": "Get trade log",
         "description": "Page through the individual trades of a backtest (entry/exit time and price, P&L, MAE/MFE, exit reason).",
         "inputSchema": {"type": "object", "properties": {
             "id": ref, "offset": {"type": "integer", "minimum": 0, "default": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
             "only": {"type": "string", "enum": ["all", "winners", "losers"], "default": "all"}},
             "required": ["id"]},
         "annotations": {"readOnlyHint": True}},
        {"name": "compare_backtests", "title": "Compare backtests",
         "description": "Side-by-side metrics for 2-6 backtests (Trader and Pro plans).",
         "inputSchema": {"type": "object", "properties": {
             "ids": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 6}},
             "required": ["ids"]},
         "annotations": {"readOnlyHint": True}},
        {"name": "rerun_backtest", "title": "Re-run with changes",
         "description": "Re-run a saved backtest, optionally changing some fields (merged into the original JSON), "
                        "e.g. {\"symbol\":\"ES\"} or {\"stop\":{\"type\":\"points\",\"value\":15}}. Trader and Pro plans. Costs a credit.",
         "inputSchema": {"type": "object", "properties": {
             "id": ref, "changes": {"type": "object", "description": "Fields to override"}}, "required": ["id"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": False}},
        {"name": "tag_backtest", "title": "Tag a backtest",
         "description": "Replace the tags on a backtest (Trader and Pro plans).",
         "inputSchema": {"type": "object", "properties": {
             "id": ref, "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 10}},
             "required": ["id", "tags"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True}},
        {"name": "get_account", "title": "Account and data coverage",
         "description": "Plan, remaining credits and the date range of data available for each market.",
         "inputSchema": {"type": "object", "properties": {}},
         "annotations": {"readOnlyHint": True}},
    ]


def _text(obj: Any, prefix: str = "") -> dict:
    body = obj if isinstance(obj, str) else json.dumps(obj, indent=1, default=str)
    return {"content": [{"type": "text", "text": (prefix + "\n" + body) if prefix else body}]}


def _err(msg: str) -> dict:
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def call_tool(db, user, name: str, args: dict) -> dict:
    demo_note = (" NOTE: this server is running on SYNTHETIC demo data, so these numbers are not real market history."
                 if is_demo_data() else "")
    if name == "get_strategy_guide":
        return _text(guide_text())
    if name == "get_account":
        plan = get_plan(user.plan)
        return _text({"plan": plan.name, "credits": user.credits, "credits_per_backtest": config.CREDITS_PER_BACKTEST,
                      "data": data_coverage(), "demo_data": is_demo_data(),
                      "billing": f"{config.BASE_URL}/app/billing"})
    if name == "run_backtest":
        spec = args.get("strategy", args)
        bt = run_backtest_for_user(db, user, spec, source="ai")
        db.refresh(user)
        out = summary(bt)
        out["credits_left"] = user.credits
        return _text(out, f"Saved to vault: {out['url']}.{demo_note}")
    if name == "list_backtests":
        q = select(Backtest).where(Backtest.user_id == user.id).order_by(Backtest.created_at.desc())
        if args.get("symbol"):
            q = q.where(Backtest.symbol == str(args["symbol"]).upper())
        rows = db.scalars(q.limit(500)).all()
        if args.get("tag"):
            rows = [b for b in rows if args["tag"].lower() in b.tag_list]
        limit = max(1, min(int(args.get("limit", 20)), 100))
        return _text([{"id": b.public_id, "name": b.name, "symbol": b.symbol, "timeframe": b.timeframe,
                       "trades": b.n_trades, "net_pnl": b.net_pnl, "profit_factor": b.profit_factor,
                       "tags": b.tag_list, "created_at": b.created_at.isoformat()} for b in rows[:limit]])
    if name == "get_backtest":
        bt = get_user_backtest(db, user, args.get("id", ""))
        st = bt.stats
        return _text({**summary(bt), "stats": st, "strategy": bt.spec})
    if name == "get_trades":
        bt = get_user_backtest(db, user, args.get("id", ""))
        trades = bt.trades()
        only = args.get("only", "all")
        if only == "winners":
            trades = [t for t in trades if t["pnl"] > 0]
        elif only == "losers":
            trades = [t for t in trades if t["pnl"] <= 0]
        off = max(0, int(args.get("offset", 0)))
        lim = max(1, min(int(args.get("limit", 50)), 200))
        return _text({"total": len(trades), "offset": off, "trades": trades[off:off + lim]})
    if name == "compare_backtests":
        require_tools(user, "Comparisons")
        ids = args.get("ids") or []
        if not 2 <= len(ids) <= 6:
            raise UserError("Give between 2 and 6 backtest ids.")
        bts = [get_user_backtest(db, user, i) for i in ids]
        return _text(compare(bts))
    if name == "rerun_backtest":
        bt = get_user_backtest(db, user, args.get("id", ""))
        new = rerun(db, user, bt, args.get("changes") or {}, source="ai")
        db.refresh(user)
        out = summary(new)
        out["credits_left"] = user.credits
        out["rerun_of"] = bt.public_id
        return _text(out, f"Saved to vault: {out['url']}.{demo_note}")
    if name == "tag_backtest":
        bt = get_user_backtest(db, user, args.get("id", ""))
        set_tags(db, user, bt, args.get("tags") or [])
        return _text({"id": bt.public_id, "tags": bt.tag_list})
    raise LookupError(name)


def _handle(db, user, msg: dict) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    mid = msg.get("id")
    method = msg["method"]
    params = msg.get("params") or {}
    if mid is None:  # notification
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        req = params.get("protocolVersion")
        ver = req if req in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return ok({"protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": _tools()})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            return ok(call_tool(db, user, name, args))
        except LookupError:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        except UserError as e:
            return ok(_err(str(e)))
        except Exception:
            log.exception("tool %s failed", name)
            db.rollback()
            return ok(_err("Something went wrong on our side running that request. Your credit was refunded if one was used."))
    if method in ("resources/list", "prompts/list"):
        return ok({method.split("/")[0]: []})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


@router.post("/mcp/{token}")
async def mcp_post(token: str, request: Request):
    if not mcp_limiter.allow(token):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Rate limit"}},
                            status_code=429)
    try:
        payload = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                            status_code=400)
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_process, token, payload)


def _process(token: str, payload):
    with SessionLocal() as db:
        user = get_user_by_token(db, token)
        if user is None:
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32001, "message": "Unknown connector link. Copy a fresh one from your dashboard."}},
                                status_code=404)
        if isinstance(payload, list):
            out = [r for r in (_handle(db, user, m) for m in payload) if r is not None]
            return JSONResponse(out) if out else Response(status_code=202)
        res = _handle(db, user, payload)
        return JSONResponse(res) if res is not None else Response(status_code=202)


@router.get("/mcp/{token}")
async def mcp_get(token: str):
    # No server-initiated stream; clients fall back to plain request/response.
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp/{token}")
async def mcp_delete(token: str):
    return Response(status_code=405, headers={"Allow": "POST"})
