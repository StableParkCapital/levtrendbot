# levtrendbot

BTC trend-following bot, paper trading only. One decision per day.

## Rules

1. Each day after the daily bar closes (08:00 UTC), read BTC daily closes.
2. Signal = share of the 50, 100 and 200 day averages that price is above (0, 1/3, 2/3 or 1).
3. Position = signal x (RISK_TARGET / 30-day realized volatility), capped at MAX_LEVERAGE. Never short.
4. Trade only when the target differs from the current position by more than REBALANCE_BAND.
5. If equity falls MAX_DRAWDOWN_HALT below its peak, go flat and stop until reset by hand.
6. Between daily checks, an intraday guard looks every 10 minutes. If the balance is down GUARD_LOSS since the last daily check, it cuts the position to GUARD_KEEP of its size. It acts at most once a day and only ever reduces risk.

The backtest and the live engine run the same `step()` function, so paper results follow the tested logic exactly.

## Settings

Strategy settings live in `settings.env` at the repo root, so a change is a commit you can see and revert. A Railway variable with the same name overrides the file. Passwords, API keys and the live-trading switches (`MODE`, `LIVE_ENABLED`, `BROKER`) are only ever read from Railway variables.

The table shows the built-in defaults, used when neither the file nor Railway sets a value.

| Variable | Default | Meaning |
|---|---|---|
| `RISK_TARGET` | `0.15` | The risk dial: annualized volatility target. Clamped at 0.90 in code. |
| `MAX_LEVERAGE` | `1.0` | Hard cap on position size as a multiple of equity. Clamped at 5 in code. |
| `INSTRUMENT` | `spot` | `spot` (no funding, cap forced to 1x) or `perp` (funding and liquidation modeled). |
| `FEE_RATE` | `0.0025` spot, `0.0005` perp | Fee per unit of notional traded. |
| `REBALANCE_BAND` | `0.08` | Minimum change in position before trading. |
| `GUARD_LOSS` | `0.12` perp, off for spot | Intraday guard level: account loss since the daily check. `0` turns it off. |
| `GUARD_KEEP` | `0.5` | Share of the position the guard keeps. `0` goes flat. |
| `MAX_DRAWDOWN_HALT` | `0.30` | Kill switch. Set it above the backtest drawdown for your risk level, or it will trip. |
| `START_EQUITY` | `100` | Paper account starting balance. |
| `DATA_DIR` | `./data` | Where state and history are stored. Mount a volume here. |
| `RUN_TOKEN` | empty | If set, `POST /api/run` requires header `X-Run-Token`. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | empty | Optional alerts on trades and halts. |
| `MODE` | `paper` | `live` is a request. Real orders also need the locks under Going live. |
| `LIVE_ENABLED` | empty | Second lock for real orders. |
| `DASHBOARD_PASSWORD` | empty | Protects the dashboard and turns on its controls. |
| `BROKER` | `paper` | `paper` or `sim`. Any other name refuses to start. |

## Backtest reference (May 2019 to Dec 2026, $100 start)

| Setup | Ends at | Sharpe | Max drawdown |
|---|---|---|---|
| spot, 15% risk target | $243 | 1.07 | -15% |
| perp, 15%, 1x cap | $226 | 0.99 | -14% |
| perp, 60%, 3x cap | $1,405 | 0.98 | -49% |
| perp, 75%, 3.75x cap, 8% band (this deployment) | $2,241 | 1.00 | -55% |

Reproduce with `python -m trendbot.backtest` (set the env vars first). Past results, one asset, one period.

## Intraday guard: what the test showed

Hour-by-hour backtest at a 75% risk dial and 3.75x cap, May 2019 to Dec 2026 (`tools/guard_backtest.py`):

| Guard | $100 ends at | Sharpe | Max drawdown | Worst day | Triggers a year |
|---|---|---|---|---|---|
| None | $2,040 | 0.98 | -55% | -23% | 0 |
| Down 12%, cut to half (default) | $2,264 | 1.01 | -55% | -19% | 1.6 |
| Down 10%, go flat | $1,851 | 0.96 | -55% | -22% | 2.7 |
| Resting stop order at 12%, go flat | $1,096 | 0.83 | -53% | -14% | 3.1 |

The guard is cheap insurance, not a return booster. It trimmed the worst day a little and left drawdown unchanged. Tight guards and resting stop orders cap the worst day better but get shaken out by BTC's wicks and cost a third or more of the return. The bot's own replay on the dashboard uses daily bars and does not include the guard.

## Dashboard

The service's home page is a management dashboard, laid out in the order you need it on a phone:

- **Now:** one sentence on what the bot is doing and the price level that would change it, then balance, profit, position and signal.
- **Signal:** BTC against its three averages (chart and table with the gap to each), and what the bot would hold at each signal level today.
- **Results:** return and worst drop next to holding BTC, the balance curve, trades, and trade timing.
- **Daily log:** one row per daily check, plus a CSV download of the full history.
- **What to expect:** today's rules and risk dial replayed over the last year.
- **Controls, go-live checklist, health** (data freshness, rules-vs-bot check, alerts, self-test, activity).

Controls (only active when `DASHBOARD_PASSWORD` is set):

- **Pause / resume.** Pausing holds the current position and places no new trades. The kill switch still works while paused.
- **Go flat now.** Sells everything and pauses.
- **Reset kill switch.** Clears a halt and restarts drawdown measurement from the current balance.
- **Risk dial.** Changes the risk target within the hard ceiling. The leverage cap and kill switch level stay server settings.

With `DASHBOARD_PASSWORD` set, every page and endpoint asks for it (any username). `/healthz` stays open for uptime checks.

## Demo replay

The live market can sit below its averages for months, and the bot then does nothing. The Demo section of the dashboard
(and `GET /api/replay?scenario=uptrend|shock|collapse|gap`, or `python -m trendbot.replay gap`) runs made-up prices
through the real `step()` and `guard_cut()` with today's risk settings, so entries, rebalances, the intraday guard and
the kill switch can be watched on demand. It is always paper, saves nothing and places no order. The prices are invented
to exercise the engine; the results are not a forecast.

## Price source

`PRICE_SOURCE=deribit` (default) reads everything from Deribit. `PRICE_SOURCE=polymarket` prices the paper account on
Polymarket Perps public market data: daily bars built from its hourly candles (08:00 UTC close), its hourly funding and
its mark price, with Deribit supplying the history before that market listed in August 2026. `trendbot/polymarket.py`
calls only the unauthenticated `/v1/info/*` endpoints; it has no account, key or order code, and a test enforces that.
`settings.env` also sets the simulator's fee, maintenance margin and smallest order to that contract's published terms,
and the dashboard shows whether they still match.

## Daily heartbeat, slippage and the SHARPE hub

- **Heartbeat.** With Telegram set, every daily check that ends without a trade sends one short message (price,
  signal, position, balance, the next buy and sell levels). A day with no message means the bot needs a look.
  Trade days send the trade message instead. `HEARTBEAT=off` turns it off.
- **Slippage.** `SLIPPAGE` (0.0005 in `settings.env`) makes every paper fill that much worse than the daily close:
  buys fill higher, sells lower. The cost is tracked beside fees.
- **SHARPE.** `GET /api/summary` serves version 1 of the SHARPE summary contract, read-only. Set `SHARPE_TOKEN`
  (24+ characters) here and the same value as `BOT_TOKEN_LEVTREND` on SHARPE, and add
  `levtrend=https://<this service>` to SHARPE's `BOTS`. Without the token the address answers 404. The token reads
  the summary and nothing else; the dashboard password is not accepted there. `PUBLIC_URL` adds the dashboard link
  and `ACCOUNT_LABEL` names the account card (default `levtrend-paper`).

## Going live on Kalshi perps

The order layer is `trendbot/kalshi.py`, behind the same `Broker` interface as the simulator. It is tested against a
stand-in exchange (`tests/test_kalshi.py`); it has not yet been run against Kalshi itself, so the first run must be
on the demo exchange.

1. **Paper first.** `BROKER=paper` (default). Nothing reaches any exchange.
2. **Demo exchange.** In Railway set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY` (demo keys), `BROKER=kalshi`,
   leave `KALSHI_ENV` unset (demo). The dashboard's "Exchange connection" panel now reads the account: keys, perps
   enabled, market, balance, smallest order. It only reads. Then set `MODE=live` and `LIVE_ENABLED=true` to let the
   bot trade demo money. Use Controls to test: the Demo replay cannot reach the exchange, but "Go flat" and the daily
   check can.
3. **Real money.** Swap in production keys and set `KALSHI_ENV=prod`. Every lock must be open: `MODE=live`,
   `LIVE_ENABLED=true`, `BROKER=kalshi`, a dashboard password, and the connection check passing.

What protects the account: one immediate-or-cancel limit order per decision, priced within `MAX_ORDER_SLIPPAGE` of the
quote; `MAX_ORDER_USD` per buy and `MAX_POSITION_USD` overall (they only ever shrink an order, and never limit a sell);
the leverage cap re-checked against the exchange balance; reduce-only sells no larger than the position, so the bot
cannot go short; refusal when the market is closed, halted, one-sided or wide; refusal when one contract step is more
than a quarter of the account; refusal when the account holds any other position (give the bot its own account or
subaccount). A timeout or server error raises instead of retrying: the next check reads the real position first.
Every order and reply is written to `orders.jsonl` in the data folder.

When the account changes (paper to demo, demo to real, or a new paper starting balance before any trade), the old
state, history and tracking files are moved to an `archive-...` folder in the data folder and the bot starts clean,
so one account's results never mix with another's. Profit on a live account is measured from the first balance the
bot reads, so a later deposit shows up as profit.

The paper simulator's fee, maintenance margin and smallest order in `settings.env` are assumptions about Kalshi's BTC
perp until the connection panel shows the real ones.

## Order layer

The strategy never calls an exchange. It talks to a `Broker` (see `trendbot/brokers.py`), which has two methods: `account()` and `submit_market()`.

- `BROKER=paper` (default): the built-in simulator. This is what the backtest uses.
- `BROKER=sim`: runs the live execution path against a simulated exchange with slippage. In-memory only, for tests and dry runs.
- A real venue is added by subclassing `Broker` and registering it. None ships in this repo.

With a real broker the bot reads equity and position from the venue every day, acts only on the latest bar, and re-checks the leverage cap at the order boundary.

## Tracking

- **Markouts** (`/api/tracking`): for each trade, where price went 1 hour, 1 day, 3 days and 7 days later, signed so positive means the trade was well timed. Also records slippage between the decision price and the fill.
- **Shadow check**: replays the tested rules over the same days the bot has been running and compares positions bar by bar. `ok: false` means the live path did something the rules would not have.

Tracking is observational. A failure there is reported and never blocks or changes trading.

## Endpoints

- `GET /` the dashboard
- `GET /api/overview` everything the dashboard shows
- `POST /api/control/{pause,resume,flatten,reset_halt,risk}` controls (password required)
- `GET /api/status` settings, state, drawdown, P&L, health (for a SHARPE tile)
- `GET /api/equity` equity curve and trade events
- `GET /api/history.csv` the full day-by-day record
- `GET /api/tracking` markouts and shadow check
- `GET /api/selftest` end-to-end check: live data, one-year replay, simulated buy and sell. Changes no saved state.
- `POST /api/run` run the daily check now (idempotent)

## Run locally (Windows PowerShell)

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest -q
uvicorn trendbot.app:app --port 8000
```

## Deploy on Railway

1. Push this folder to a new repo in the StableParkCapital org.
2. New Railway service from that repo (Stable Park account).
3. Add a volume mounted at `/data` and set `DATA_DIR=/data`.
4. Set `RISK_TARGET`, `MAX_LEVERAGE`, `INSTRUMENT` and, if wanted, the Telegram variables.
5. The start command is in `Procfile`.

## Limits

- Paper only. No exchange keys, no orders.
- Prices come from Deribit's public BTC perp, used as a proxy for spot.
- Liquidation is checked against the daily low, which understates fast intraday moves.
- On the first run it starts flat from the latest completed bar. It does not back-fill trades.
