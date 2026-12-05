# Market Lab: an NSE market dashboard you run on your own computer

A free, open-source dashboard for the Indian stock market. It runs on **your** computer, fetches **public**
data, and does every calculation locally. Nobody sends you tips:
you look at the market and decide for yourself.

> **Educational software, not investment advice.** The authors are not SEBI-registered investment advisers or
> research analysts. Patterns, backtests and research notes are produced by fixed rules from public data and may be
> wrong or delayed. Backtests are not promises: past results do not predict future returns. You are responsible for
> every trade you take.

![Smart Money: every F&O stock's move since the open, the strongest and weakest stocks, sectors and live tiles](docs/smart-money.jpg)

<table><tr>
<td width="50%"><img src="docs/swing-chart.png" alt="Daily chart with the swing rules' past signals, stop and target boxes, and the current setup"><br><sub><b>Charts:</b> past signals of the swing rules with stop/target boxes, and where today's setup stands</sub></td>
<td width="50%"><img src="docs/research-note.png" alt="Plain-language company note: business, results, valuation"><br><sub><b>Research note:</b> what the company does in plain words, quarterly results and valuation from NSE filings</sub></td>
</tr></table>

![Sector Map: which sectors are beating Nifty today](docs/sector-map.jpg)

⭐ **If this helps you, please star the repo.** It helps other traders find it.

## Quick start (no coding needed)

**You do not need Claude or any AI subscription.** No paid account of any kind. This is ordinary free software that runs on your own computer.

**What you need**
- Any Windows, Mac or Linux computer with an internet connection
- **Python** (free) from [python.org/downloads](https://www.python.org/downloads/)
  - On Windows, tick **"Add python.exe to PATH"** at the bottom of the installer
- About **1 GB** of free disk space, and **10-20 minutes** for the first setup

**Windows**
1. Click the green **Code** button at the top of this page, then **Download ZIP**
2. Right-click the ZIP file and choose **Extract All**
3. Open the extracted folder and double-click **`install.bat`**. The first run takes 10-20 minutes; keep the window open
4. When it finishes, double-click **`run.bat`**. The dashboard opens in your browser at **http://localhost:8810**

**Mac**
1. Click **Code**, then **Download ZIP**, then double-click the ZIP to unpack it
2. Open **Terminal** (press Cmd+Space, type "Terminal") and run:
   ```bash
   cd ~/Downloads/market-lab-main
   bash install.sh
   ```
3. After that, start it any time with:
   ```bash
   cd ~/Downloads/market-lab-main && bash run.sh
   ```

The dashboard keeps running while the window (or Terminal) stays open, and prices update on their own.
To refresh the history and re-run the backtest, run `install.bat` (Windows) or `bash install.sh` (Mac) again.

## What's inside
- **Smart Money:** every F&O stock's move since the open, the waterfall of strongest and weakest stocks, sector chips,
  live tiles, and smart-money structure (break of structure, order blocks, fair-value gaps, liquidity sweeps).
- **Sector Map:** which sectors are beating Nifty today, this week and this month; drill into a sector and its stocks.
- **Charts:** 1-minute to daily candles with the smart-money layers. Stock charts open on the daily view and show
  the swing rules' past signals with their stop and target boxes (you can switch this layer off).
- **Research note under every stock chart:** what the company does in plain words, results for the last quarters
  (from NSE filings), valuation against its sector, peers, which parts of the economy move it, and a strengths /
  weaknesses list built from the numbers.
- **Swing Lab:** a backtest of 23 swing strategies on 5 years of daily data **that you run yourself**, a radar of
  stocks whose pattern is forming, and what kind of stocks the rules worked best in, on your data.

## Install (once)
You need **Python 3.10 or newer** ([python.org/downloads](https://www.python.org/downloads/); on Windows tick
"Add Python to PATH").

**Mac / Linux**
```bash
git clone https://github.com/heysanjeevv/market-lab.git   # or: Code > Download ZIP
cd market-lab
bash install.sh
```

**Windows:** download the repository as ZIP (green *Code* button, *Download ZIP*), unzip it, and double-click
`install.bat`.

The installer creates a private Python environment inside the folder, installs three libraries (numpy, pandas,
tzdata), downloads about 5 years of daily prices for ~520 NSE stocks and indices, and runs the
backtest. It takes 10-20 minutes the first time.

## Run
- Mac / Linux: `bash run.sh`
- Windows: double-click `run.bat`

Then open **http://localhost:8810** (it opens by itself). Keep the window running while you use it.
Refresh the data and backtest any time with `.venv/bin/python -m lab.setup` (Windows: `.venv\Scripts\python -m lab.setup`).

## Data sources
NSE's public website (index members, quotes, company filings), Yahoo Finance (price history), Google News RSS
(headlines) and Wikipedia (company summaries), each fetched politely from your own computer for your own use. Check each source's terms before using the data for anything else.

## License
MIT. See [LICENSE](LICENSE).

## Indian-market research signals

After the standard install, run these from the Market Lab directory:

```bash
.venv/bin/python -m lab.india_signals vix --symbol NIFTY
.venv/bin/python -m lab.india_signals turtle --symbol RELIANCE --output data/reliance_turtle.csv
.venv/bin/python -m lab.india_signals trin --symbol NIFTY
.venv/bin/python -m lab.india_signals pcr --symbol NIFTY --bhavcopy /path/to/reports/*.zip
```

These command-line adaptations are inspired by [PyPatel's strategy examples](https://github.com/PyPatel/Options-Trading-Strategies-in-Python).

- **VIX** uses India VIX. Its example threshold is 22 and can be changed with `--vix-threshold`. The 5% exit levels are evaluated at daily closes.
- **Turtle** uses a 55-session breakout and moving-average exit.
- **TRIN** uses advances, declines and volumes from the cached NSE stock universe. Historical membership and data coverage can differ from today's cache.
- **PCR** divides put open interest by call open interest across strikes and expiries for the chosen symbol. Supply consecutive daily [NSE F&O UDiFF Common Bhavcopy Final](https://www.nseindia.com/all-reports-derivatives) files, with at least 22 sessions overlapping the local underlying history. Each report can be a CSV or its single-CSV ZIP.

The CSV marks signals at the close and applies them from the next open. Returns are gross underlying open-to-open research returns. Option premiums, contract fills, lot sizes, taxes and fees are outside this model.

## NIFTY options backtest

Open **NIFTY Options Backtest** from the dashboard header. The view compares all
four strategies with daily equity curves and maximum drawdown. It also provides
an INR trade ledger, per-trade fee breakdown and CSV export. Generate or
refresh the saved report after the standard install:

```bash
.venv/bin/python -m lab.options_backtest --start 2024-10-01 --end 2026-12-04 --download
```

The date range must fall within your cached NIFTY daily history. The command
downloads missing official F&O bhavcopies, including 24 prior sessions for PCR
warm-up, and updates the dashboard report only after a successful run. Omit
`--download` to replay from the local cache. Use `--lots`, `--brokerage` and
`--slippage` to adjust the default of one lot, ₹20 per executed order and 0.50
premium points per side. Use `--initial-equity` to change the ₹5,00,000
reference balance per strategy. The balance sets the drawdown scale, and
order size stays fixed at the selected lot count.

The replay treats a bullish signal as a long call and a bearish signal as a
long put. Each strategy runs independently, with one open position at a time.
At entry, the nearest expiry after the entry date and the closest strike to
the prior NIFTY close are selected from contracts with at least 100 traded
lots in the prior report. Each fill uses the actual contract's reported open,
and quantity uses its entry-day NSE lot size. Exit occurs at the open on a
direction change, expiry or the final test date. If the expiry open is
unavailable, exercise uses the official final settlement and intrinsic value.

Gross P&L uses the published prices. Net P&L deducts slippage, brokerage,
exchange and IPFT fees, SEBI fees, GST, buy-side stamp duty, and sell-side or
exercise STT. The modeled schedule starts in October 2024 and applies the
March 2026 exchange/IPFT split and April 2026 STT revision by trade date.
Broker fee rounding and actual execution may differ. Bhavcopy opens are the first reported trades in each contract, which
can occur after the market opens. TRIN uses the cached NSE stock universe and
is subject to historical membership and coverage bias.

Daily equity includes realized net P&L and open positions valued at the NSE
traded close, with entry costs deducted. If a contract does not trade, its
last traded price is carried forward. Maximum drawdown is the largest daily
percentage decline from a running equity peak, including initial equity.
The dashboard also shows the rupee decline, peak date and trough date for
that same interval.

- [NSE derivatives reports](https://www.nseindia.com/all-reports-derivatives)
- [NSE October 2024 STT circular](https://nsearchives.nseindia.com/content/circulars/FATAX63809.pdf)
- [NSE transaction charges and IPFT circular](https://nsearchives.nseindia.com/content/circulars/FA73061.pdf)
- [NSE STT circular](https://nsearchives.nseindia.com/content/circulars/FATAX73524.pdf)
- [NSE guidance on SEBI fees, stamp duty and GST](https://www.nseindia.com/static/invest/first-time-investor-sebi-turnover-fees-stt-other-levies)

### Compare risk-budgeted sizing with one lot

```bash
.venv/bin/python -m lab.options_backtest --start 2024-10-01 --end 2026-12-04 --risk-pct 1 2 3 5 --cash-buffer-pct 10 --max-position-pct 25
```

The comparison uses the same signals, contract-selection rules, exchange
prices, trading costs and starting equity for both runs. The risk-budgeted
run sizes from current equity immediately before entering while flat. It
selects the largest whole number of historical lots whose full premium at
the simulated fill plus buy-side fees fits the per-trade risk budget, position
cap and cash reserve. The risk limit also reserves flat closing fees. The model retains the strategy exits and assumes the
premium can fall to zero for sizing. A contract is blocked when one lot cannot
fit. A still-active signal can be checked again on the next session.

Pass one or more percentages after `--risk-pct`. The dashboard compares each
percentage with the one-lot run. Switch sizing modes to inspect equity and export the trade
ledger. The budgeted CSV includes entry equity, risk budget, maximum modeled loss
and the binding limit.

### Earlier PCR holdout

With the main comparison saved, append the held-out PCR test:

```bash
.venv/bin/python -m lab.options_backtest --start 2024-08-12 --end 2024-09-30 --pcr-holdout --download
```

The holdout precedes the main evaluation window and uses the saved 2% and
3% risk settings, execution assumptions, and a fresh starting balance.
Its own 24-session warm-up starts on 8 July 2024, the first session in the
supported UDiFF archive. Some holdout sessions also served as PCR warm-up
for the later evaluation. No holdout trade P&L was included in the later
comparison. The earlier fee model uses Upstox's published 0.0495% retail
NSE option transaction charge, the contemporaneous IPFT charge, and NSE's
0.0625% sale STT. The holdout appears alongside the main dashboard comparison.

- [Upstox historical retail charges](https://upstox.com/brokerage-charges/)
- [NSE September 2024 STT circular](https://nsearchives.nseindia.com/content/circulars/FATAX63809.pdf)

### PCR comparisons by calendar window

```bash
.venv/bin/python -m lab.options_backtest --start 2024-10-01 --end 2026-12-04 --pcr-windows
```

This partitions the saved main period at January and July boundaries, retaining
the partial windows at the edges. Each window replays the same one-lot, 2% and
3% PCR settings from the saved starting equity, begins flat, and closes any
position by the final session. Each window uses 24 preceding sessions for
indicator warm-up. Warm-up sessions contribute no trades or P&L to that window.
The earlier holdout remains separate because the calendar windows are slices
of the main evaluation history.

### Market Lab Chat

Open **Chat** in the dashboard header. It can read current public quotes and
sector data, company research, strategy lab results, and NIFTY options reports,
including the PCR holdout and calendar windows. Open **Platform jobs** to
refresh daily history and Swing Lab, rerun the saved options comparison, or
rerun the saved PCR calendar windows or holdout.
A chat suggestion provides a button to start the corresponding job. Job
status is retained while the server runs, and failure logs are under
`data/chat-jobs/`.

The backend reads your existing `OPENAI_API_KEY` from the server environment
or the ignored `.env.local` in the Market Lab folder. Only the backend reads
that file. Use `MARKET_LAB_OPENAI_MODEL` in the server environment to override
the default model. If you set the key in the shell after the server started,
restart the server from that shell. The browser uses OpenAI for chat only.
Recent messages and selected tool data go to the OpenAI API with API response
storage disabled. Market Lab keeps the current conversation in the browser
tab until the dashboard is reloaded.

Ask chat to compare saved options runs by strategy, sizing, or date window.
For example, “Compare Turtle 1% with TRIN one lot on the main report” or
“Compare PCR 2% and 3% across the 2025 calendar windows.” The server calculates
net P&L, closed trades, blocked attempts, and drawdown from the saved results.
Across independent windows it sums P&L, counts, and trades, and shows the worst
individual window drawdown. It also counts head-to-head wins for scenarios
with matching windows. Date filters select complete saved windows, since a
partial window does not have a saved blocked-attempt total.

### NIFTY options chain

Open **NIFTY option chain** in the header to see expiry-specific call and put
prices, open interest, change in open interest, traded volume, and OI PCR.
Market Lab polls NSE's public snapshots about every 20 seconds during regular
market hours. The nearest expiry refreshes while the server is running, and
additional expiries refresh on demand. The panel shows the exchange timestamp
in IST and labels closed-market and stale snapshots. It starts collecting the
intraday PCR series when Market Lab begins receiving snapshots for that expiry.

The view uses public snapshots. NSE offers separate licensed real-time feeds
for applications that require a streaming market-data subscription. Live PCR
divides aggregate put OI by aggregate call OI for a single selected expiry.
It uses all strikes in the snapshot even when the table is filtered. Saved PCR
backtests use the separate end-of-day dataset and their original methodology.

Ask Market Lab Chat for the latest PCR or for a specific NIFTY strike and
expiry. Chat uses the same cached NSE snapshot and its timestamp.

- [NSE public option chain](https://www.nseindia.com/option-chain)
- [NSE licensed real-time data](https://www.nseindia.com/static/market-data/real-time-data-subscription)

### Archive and replay intraday PCR

Market Lab stores received chain snapshots under `data/nifty_chain.sqlite3`.
The default feed captures the nearest expiry while the server is running.
Other expiries are captured when viewed. The archive keeps both the NSE
timestamp and local receipt time, preserves contracts and bid/ask quotes, and
deduplicates snapshots per exchange timestamp and expiry. Closed or stale
snapshots stay available for inspection. The replay only reads timely,
market-hours snapshots of the nearest expiry.

After a full session has been captured, use **Run intraday replay** in the
option chain or run:

```bash
.venv/bin/python -m lab.intraday_pcr --download-lots
```

The replay compares one lot with 2% and 3% risk on the same eligible sessions,
starting each portfolio at ₹5 lakh. The signal uses the preceding 20 completed
five-minute PCR observations and the same band rules as daily PCR. It selects
the near-spot strike from the signal snapshot, enters on the following
five-minute ask and exits on the bid, with ₹20 brokerage, 0.50 points of
slippage per side and the existing date-based fees. Positions are flat by
15:25 IST. The daily NSE report supplies historical lot size. Sessions with
incomplete snapshots, missing lot-size data or a missing required closing bid
are reported as skipped. This is a quote-based simulation. This replay does
not feed back into the daily PCR strategy or its saved reports.

### Upstox streaming data

For one-second NIFTY chain updates, generate a read-only **Analytics Token**
in Upstox Developer Apps and set `UPSTOX_ANALYTICS_TOKEN` in the ignored
`.env.local`. A valid `UPSTOX_ACCESS_TOKEN` also works. Market Lab rereads
these settings while running. The existing app key and secret alone cannot
authorize a data stream. The registered redirect, PIN, and TOTP secret are
unused by this integration.

During market hours, Market Lab subscribes to the nearest NIFTY expiry in
Upstox's full market-data mode and waits for all subscribed contracts before
publishing its OI PCR. It displays and archives at most one new snapshot per
second, with Upstox identified as the source. The public NSE chain remains the
fallback while disconnected and for other expiries. Upstox snapshots show
the reported open interest. The OI-change column is available on the NSE
fallback. The intraday replay still samples completed five-minute observations.

- [Upstox Analytics Token](https://upstox.com/developer/api-documentation/analytics-token/)
- [Upstox Market Data Feed V3](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/)

The intraday replay panel also shows cadence from the recent market-hours
Upstox archive. It counts consecutive exchange timestamps exactly one second
apart and reports the longest gap. The sample stops at a source, expiry, or
session change, so a public NSE fallback does not count as Upstox data.

## Container deployment

The single `Dockerfile` serves the browser dashboard and Python API from one
origin. Use one always-on instance with an attached volume at `/app/data`.
The process maintains the Upstox subscriptions, in-memory sessions and OAuth
state. The volume holds SQLite snapshots, downloaded history and backtest
reports. Existing reports are in the ignored local `data/` directory and
must be copied to the volume separately if needed. The container uses UID
10001, so a bind-mounted directory must be writable by that UID.

Build from the committed tree. This keeps local secrets and downloaded data
out of the Docker build context.

```sh
git archive HEAD | docker build --load -t market-lab -
docker run --detach --name market-lab --restart unless-stopped \
  --env-file .env.local -p 127.0.0.1:8810:8810 \
  -v market-lab-data:/app/data market-lab
```

For a hosted install, terminate TLS at the host's reverse proxy, forward the
configured public Host header, and enable unbuffered streaming for the SSE
routes. Vercel's function-backed containers are duration-limited and stateless.
A Vercel frontend or proxy can be paired with a separately hosted realtime
backend, but the complete app needs an always-on process and persistent storage.

| Variable | When to set |
|---|---|
| `MARKET_LAB_PUBLIC_ORIGIN` | For hosted access, the exact public HTTPS origin, e.g. `https://market.example.com` |
| `MARKET_LAB_USERNAME` | Dashboard login username, defaults to `admin` |
| `MARKET_LAB_PASSWORD` | Dashboard login password. A non-default password is required for a public origin |
| `MONGO_URI` | Required for saving holdings and watchlists |
| `UPSTOX_ANALYTICS_TOKEN` | Read-only Upstox feed credential, or use `UPSTOX_ACCESS_TOKEN` |
| `UPSTOX_ACCESS_TOKEN` | Alternative feed credential when an Analytics Token is not supplied |
| `UPSTOX_API_KEY`, `UPSTOX_API_SECRET`, `UPSTOX_REDIRECT_URI` | Required together for dashboard OAuth. Register the exact HTTPS URL ending in `/auth/upstox/callback` in Upstox |
| `OPENAI_API_KEY` | Required for the chat feature |
| `MARKET_LAB_OPENAI_MODEL` | Optional OpenAI model override |
| `PORT`, `MARKET_LAB_BIND` | Server listener overrides. The image sets port `8810` and bind address `0.0.0.0` |
| `MARKET_LAB_OPTION_CHECK_DATE` | Optional `YYYY-MM-DD` for a one-day opening monitor |

The application does not read `UPSTOX_PIN` or `UPSTOX_TOTP_SECRET`. Store
credentials on the backend host and supply them at runtime.

### Vercel-only services

`vercel.json` declares the same image as a public HTTP service and a
production-only Vercel Daemon. The worker publishes live quotes, setups,
and market views to MongoDB. Hosted sign-in sessions and one-use OAuth state
are shared through MongoDB, and OAuth access tokens are encrypted using the
configured dashboard password. The nearest-expiry option-chain archive is
stored in MongoDB in hosted mode. The local SQLite archive remains available
to the local app.

On Vercel, set `MARKET_LAB_HOSTED=1`, `MARKET_LAB_PUBLIC_ORIGIN` to the
production HTTPS origin, `MARKET_LAB_PASSWORD` to a non-default password,
and `MONGO_URI` in the production environment. Set the Upstox read-only token
and any feature-specific variables from the table above. Both runtime
services must see the same variables. The hosted HTTP service defaults to
port 80 and uses temporary local storage for its downloaded cache. MongoDB
network access must allow the hosted services to connect.

Seed previously computed JSON reports and daily stock bars from the local
workspace with `python app.py --seed-reports`. This uploads to dedicated
collections and does not change the original files. The worker also
checkpoints the forward paper-test and opening-gap reports periodically.
Older local SQLite snapshots and job records are not copied by the seed
command. Review MongoDB storage usage as chain snapshots accumulate.

Check `/auth/upstox/callback` on the production domain without an OAuth code
before changing the registered callback. A Market Lab missing-state response
confirms routing. To perform a token exchange, the production runtime's
`UPSTOX_REDIRECT_URI` must exactly match the callback registered in Upstox.

### Deploy production from main

The **Deploy Market Lab to Vercel** GitHub workflow runs when a commit lands on
`main`, including a merged pull request. It sends the committed source to the
existing Vercel project so Vercel can build the dashboard and market-data daemon
from `vercel.json`.

Add the following repository secrets under **Settings → Secrets and variables →
Actions** before the first deploy.

- `VERCEL_TOKEN` is an access token for the account or team that owns the production project.
- `VERCEL_ORG_ID` is that account or team's ID.
- `VERCEL_PROJECT_ID` is the ID of the existing Market Lab project.

Keep the application credentials, such as MongoDB and Upstox, in the Vercel
project's production environment. If Vercel is also configured to deploy this
repository directly on pushes to `main`, disable that Git trigger to avoid two
production deployments per push. After adding the secrets, run the workflow
manually from `main` to deploy the tip without another commit.
