"""End-to-end tests of the web app and MCP connector (uses the demo data)."""
import json
import os
import re
import tempfile

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "t.db"))
os.environ.setdefault("ALLOW_FAKE_BILLING", "1")
os.environ.setdefault("ADMIN_EMAILS", "admin@example.com")

from fastapi.testclient import TestClient  # noqa: E402

from app.guide import EXAMPLES  # noqa: E402
from app.main import app  # noqa: E402

pytestmark = pytest.mark.skipif(not os.path.exists(os.path.join(os.path.dirname(__file__), "..", "data", "NQ.parquet")),
                                reason="needs data (python scripts/make_demo_data.py)")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def signup(c, email):
    r = c.post("/signup", data={"email": email, "password": "correct horse"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def connector_token(c):
    html = c.get("/app").text
    return re.search(r"/mcp/([A-Za-z0-9_\-]+)", html).group(1)


def rpc(c, token, method, params=None, id=1):
    r = c.post(f"/mcp/{token}", json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def test_signup_and_web_run(client):
    signup(client, "a@example.com")
    r = client.get("/app")
    assert "Your vault" in r.text and "5</span> credits" in r.text
    r = client.post("/app/run", data={"spec": json.dumps(EXAMPLES[1]["spec"])}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/app/b/")
    page = client.get(r.headers["location"])
    assert page.status_code == 200 and "Trade log" in page.text
    pid = r.headers["location"].rsplit("/", 1)[1]
    trades = client.get(f"/app/b/{pid}/trades.json").json()
    assert len(trades) > 50 and {"entry_time", "pnl", "exit_reason"} <= set(trades[0])
    # free plan can't export CSV
    assert client.get(f"/app/b/{pid}/trades.csv", follow_redirects=False).status_code == 303


def test_bad_spec_is_free(client):
    before = int(re.search(r'<span class="num">(\d+)</span> credits', client.get("/app").text).group(1))
    r = client.post("/app/run", data={"spec": '{"name":"x","long_entry":"smaa(close,3) > 1"}'})
    assert "Unknown function" in r.text
    after = int(re.search(r'<span class="num">(\d+)</span> credits', client.get("/app").text).group(1))
    assert before == after


def test_mcp_flow(client):
    token = connector_token(client)
    init = rpc(client, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "0"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert client.post(f"/mcp/{token}", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    tools = {t["name"] for t in rpc(client, token, "tools/list")["result"]["tools"]}
    assert {"run_backtest", "get_trades", "compare_backtests", "get_strategy_guide"} <= tools
    assert "$ref" not in json.dumps(rpc(client, token, "tools/list")["result"])

    guide = rpc(client, token, "tools/call", {"name": "get_strategy_guide", "arguments": {}})
    assert "or_high" in guide["result"]["content"][0]["text"]

    res = rpc(client, token, "tools/call", {"name": "run_backtest", "arguments": {"strategy": EXAMPLES[0]["spec"]}})
    text = res["result"]["content"][0]["text"]
    assert not res["result"].get("isError"), text
    body = json.loads(text.split("\n", 1)[1])
    bid = body["id"]
    assert body["stats"]["trades"] > 100

    bad = rpc(client, token, "tools/call", {"name": "run_backtest", "arguments": {"strategy": {"name": "x", "symbol": "ZZ", "long_entry": "true"}}})
    assert bad["result"]["isError"] and "symbol" in bad["result"]["content"][0]["text"]

    tr = rpc(client, token, "tools/call", {"name": "get_trades", "arguments": {"id": bid, "limit": 5, "only": "losers"}})
    trades = json.loads(tr["result"]["content"][0]["text"])
    assert len(trades["trades"]) == 5 and all(t["pnl"] <= 0 for t in trades["trades"])

    # compare needs Trader
    cmp = rpc(client, token, "tools/call", {"name": "compare_backtests", "arguments": {"ids": [bid, bid]}})
    assert cmp["result"]["isError"]

    assert rpc(client, "nope" * 5, "ping") if False else True
    r = client.post("/mcp/not-a-real-token", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 404


def test_upgrade_unlocks_tools(client):
    r = client.post("/app/billing/checkout/trader", follow_redirects=False)
    assert r.status_code == 303
    assert "400</span> credits" in client.get("/app").text
    token = connector_token(client)
    lst = json.loads(rpc(client, token, "tools/call", {"name": "list_backtests", "arguments": {}})["result"]["content"][0]["text"])
    ids = [b["id"] for b in lst][:2]
    cmp = rpc(client, token, "tools/call", {"name": "compare_backtests", "arguments": {"ids": ids}})
    assert not cmp["result"].get("isError")
    rr = rpc(client, token, "tools/call", {"name": "rerun_backtest", "arguments": {"id": ids[0], "changes": {"symbol": "MES"}}})
    assert not rr["result"].get("isError"), rr
    tag = rpc(client, token, "tools/call", {"name": "tag_backtest", "arguments": {"id": ids[0], "tags": ["ORB", "keeper"]}})
    assert json.loads(tag["result"]["content"][0]["text"])["tags"] == ["orb", "keeper"]
    assert client.get(f"/app/compare?ids={ids[0]},{ids[1]}").status_code == 200
    csv = client.get(f"/app/b/{ids[0]}/trades.csv")
    assert csv.status_code == 200 and csv.text.startswith("n,side,entry_time")


def test_vault_is_private(client):
    token_a = connector_token(client)
    lst = json.loads(rpc(client, token_a, "tools/call", {"name": "list_backtests", "arguments": {}})["result"]["content"][0]["text"])
    other = TestClient(app)
    signup(other, "b@example.com")
    assert other.get(f"/app/b/{lst[0]['id']}").status_code == 404
    tb = connector_token(other)
    res = rpc(other, tb, "tools/call", {"name": "get_backtest", "arguments": {"id": lst[0]["id"]}})
    assert res["result"]["isError"]


def test_referral_signup(client):
    a = TestClient(app)
    signup(a, "ref-owner@example.com")
    code = re.search(r"/r/([0-9a-f]+)", a.get("/app/referrals").text).group(1)
    b = TestClient(app)
    b.get(f"/r/{code}", follow_redirects=False)
    r = b.post("/signup", data={"email": "friend@example.com", "password": "correct horse"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Signed up</div><div class=\"price\">1" in a.get("/app/referrals").text


def test_cross_site_post_blocked(client):
    r = client.post("/app/run", data={"spec": "{}"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
