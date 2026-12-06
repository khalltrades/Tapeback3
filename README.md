# Tapeback by KhallTrades

Tapeback is a futures backtesting service built to be used through AI assistants. A trader describes a strategy to Claude, ChatGPT or Cursor in plain English. Their assistant turns it into rules and runs them through Tapeback's connector against 1-minute NQ, ES and GC data (plus the micro contracts). Every result is saved in the trader's private vault with an equity curve, drawdown, yearly and hourly breakdowns, a verdict in plain words, and the full trade log.

Everything is included and working: the backtest engine, the AI connector, accounts, Stripe subscriptions with monthly credits, a 30% referral program, an admin page and the marketing site. It ships with **synthetic demo data** so you can try every part right away. Before you charge anyone, you'll need real market data and your Stripe keys (see the launch checklist).

---

## Try it on your computer (about 5 minutes)

You'll need Python 3.11 or newer.

```bash
cd tapeback
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python scripts/make_demo_data.py --years 5               # creates fake NQ/ES/GC minute data in ./data
cp .env.example .env                                     # then open .env and set ADMIN_EMAILS to your email
ALLOW_FAKE_BILLING=1 uvicorn app.main:app --reload       # Windows PowerShell: $env:ALLOW_FAKE_BILLING=1; uvicorn app.main:app --reload
```

Next, open http://localhost:8000, sign up, and go to **Paste rules manually → Run backtest**. While `ALLOW_FAKE_BILLING=1` is set, the plan buttons change your plan right away without asking for payment, which makes it easy to test the Trader-only features.

To run the tests: `pytest`. There are 25 tests. Some check fills against hand-built price bars where the correct answer is known. The others go through signup, running a backtest, the connector and keeping vaults private.

### Connecting Claude to your local copy

Claude can only reach your connector at a public **https** address. For local testing, run a tunnel such as `cloudflared tunnel --url http://localhost:8000` or `ngrok http 8000`. Then set `BASE_URL` in `.env` to the tunnel address, restart the app, and paste the connector link from your dashboard into Claude under **Settings → Connectors → Add custom connector**.

---

## How it works

```
app/
  engine/            the backtester (no web code)
    contracts.py     NQ/MNQ/ES/MES/GC/MGC tick sizes, $ per point, session times, default commissions
    data.py          loads 1-minute Parquet files, builds 5m/15m/1h... bars aligned to the session open
    expr.py          safe rule language: sma, ema, rsi, atr, vwap(), or_high(30), prev_high(), crosses_above...
    spec.py          the strategy JSON format (validated with pydantic)
    backtest.py      fill simulation on 1-minute bars
    stats.py         metrics + the plain-English verdict
  mcp_server.py      the AI connector (MCP over HTTP) at /mcp/<private-token>
  services.py        credits, saving runs, re-runs, tags, compare
  billing.py         Stripe Checkout, Customer Portal, webhook (credits refill on each paid invoice)
  main.py            web pages, auth, admin
  templates/, static/
scripts/
  make_demo_data.py  synthetic data so the app runs out of the box
  import_csv.py      import vendor CSV files (FirstRate Data, Kibot, Portara, NinjaTrader exports, ...)
  fetch_databento.py download CME minute bars from Databento with your API key
tests/
```

**Fill rules.** These are deliberately pessimistic, and the site markets them that way:

- Signals are checked when each strategy bar closes. Market orders fill at the open of the next 1-minute bar, plus slippage.
- Stops and targets are tracked minute by minute.
- If price gaps through a stop, the fill is at the open.
- Limit orders and targets only fill when price trades through them by one tick.
- If a stop and a target are both hit inside the same minute, the stop counts.
- Commission and slippage apply to every fill.

**The strategy language.** AI assistants write JSON such as:

```json
{"name": "NQ 30m ORB", "symbol": "NQ", "timeframe": "5m",
 "long_entry": "true", "short_entry": "true",
 "long_order":  {"type": "stop", "price": "or_high(30) + tick", "valid_bars": 18},
 "short_order": {"type": "stop", "price": "or_low(30) - tick",  "valid_bars": 18},
 "entry_window": {"start": "10:00", "end": "10:00"},
 "stop": {"type": "price", "price": "(or_high(30) + or_low(30)) / 2"},
 "target": {"type": "r", "value": 2}, "exit_time": "15:55", "max_trades_per_day": 1}
```

Rules are parsed against a fixed list of allowed operations, so neither a user nor an AI can run arbitrary code on your server. Rules that fail validation don't use a credit, which lets the AI correct its mistake and try again. The full reference is at `/docs`, and the AI gets the same text from the `get_strategy_guide` tool.

**Connector tools:** `run_backtest`, `get_strategy_guide`, `list_backtests`, `get_backtest`, `get_trades`, `compare_backtests`, `rerun_backtest`, `tag_backtest` and `get_account`. Compare, re-run, tags and CSV export are limited to the Trader and Pro plans.

**Plans.** Edit `app/plans.py`, and make the prices match what you create in Stripe:

| Plan | Price | Credits / month | Extras |
|---|---|---|---|
| Starter | $19 | 100 | – |
| Trader | $35 | 400 | compare, re-run, tags, CSV |
| Pro | $69 | 2,000 | everything |

New accounts start with 5 free credits (`FREE_CREDITS`).

---

## Launch checklist

### 1. Real market data (the main cost and the main legal question)

- **Where to get it.** Databento's `GLBX.MDP3` dataset has CME minute bars going back to 2010. `scripts/fetch_databento.py` prints the cost before it downloads anything. Other options are FirstRate Data, Portara and Kibot; import their CSVs with `scripts/import_csv.py NQ file.csv --tz America/New_York`.
- **Licensing.** Before launch, read the vendor's terms for commercial use. Showing results calculated from licensed CME data to paying customers can require a redistribution or display license, and the rules differ from vendor to vendor. Ask them directly.
- **Rolls.** Databento's continuous series is not back-adjusted, so the price jumps at each quarterly roll. For intraday strategies that are flat every night this barely matters. It does affect overnight holds and `prev_close()` on roll days.
- **Switching off the demo banner.** Once all three markets have real data, delete `data/DEMO_DATA`. That removes the banner and the AI's demo-data warning.

### 2. Stripe

1. Create three monthly recurring Prices (Starter, Trader, Pro) and put their IDs in `STRIPE_PRICE_*`.
2. Add a webhook endpoint at `https://yourdomain.com/stripe/webhook` for these events: `checkout.session.completed`, `invoice.paid`, `invoice.payment_failed`, `customer.subscription.created`, `customer.subscription.updated` and `customer.subscription.deleted`. Put its signing secret in `STRIPE_WEBHOOK_SECRET`.
3. Turn on the Customer Portal in your Stripe settings so subscribers can upgrade, downgrade and cancel.
4. Test the whole flow in Stripe test mode with card `4242 4242 4242 4242` before you switch to live keys.

### 3. Hosting

**Easiest: Render.** Put this folder in a private GitHub repo. In Render, choose **New → Blueprint** and pick the repo. `render.yaml` sets up the web server, a disk for the price data and a Postgres database. Render only asks for `ADMIN_EMAILS` and `SUPPORT_EMAIL`. Then add your domain under the service's **Settings → Custom Domains** and copy the DNS records Render shows into your registrar.


- Any Docker host works (Render, Railway, Fly.io, a VPS). Use `docker compose up --build` on a VPS, or deploy the Dockerfile together with a managed Postgres database.
- **Memory.** Price data is held in memory. Five years of all three markets takes about 850 MB, and fifteen years takes roughly 2–2.5 GB, so choose a **4 GB** instance and keep `WEB_CONCURRENCY=1`. Parallel runs are controlled by `MAX_CONCURRENT_RUNS`.
- **Storage.** Mount a persistent volume at `DATA_DIR` for the Parquet files, and use Postgres (`DATABASE_URL`) for accounts. Don't use SQLite in production.
- **Settings.** Set `BASE_URL` to your https domain. Set `SECRET_KEY` to a long random value that never changes; changing it logs everyone out. Set `ADMIN_EMAILS` and `SUPPORT_EMAIL`.
- With no data present, the container creates demo data on its first start. Set `DEMO_DATA_ON_BOOT=0` once real data is loaded.

### 4. Legal (get a lawyer, not just this list)

- `/legal` is a **template**. Fill in the terms, privacy policy, refund policy and governing law.
- Every page already carries a hypothetical-performance disclaimer. If you promote specific strategies or results, especially to your Discord or course audience, ask a lawyer whether CFTC/NFA rules on promoting trading performance apply to you.
- The referral program pays 30% of every invoice for as long as the referred customer stays subscribed. Earnings are recorded automatically, and you mark them paid from `/admin` after sending the money. Write the payout terms into your Terms of Service.

### 5. Things worth adding later

- Password reset by email (it needs an email provider such as Postmark or Resend). Until then, reset passwords by hand.
- OAuth for the connector. Right now the private link works as the key, and users can generate a new one from the dashboard.
- More markets (CL, RTY, YM): add a line in `contracts.py` and import the data.
- Back-adjusted continuous contracts for swing strategies.

---

Hypothetical results have inherent limitations. Tapeback is a research tool, not investment advice.
