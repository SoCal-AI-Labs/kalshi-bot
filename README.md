# kalshi-bot

A small MIT-licensed Python bot for Kalshi prediction markets, with conservative
defaults for a **$50 bankroll**. It scans markets, generates automatic probability estimates from free public
crypto data, and submits capped limit orders only after centralized risk checks. No paid AI APIs, telemetry, Sentry, or external analytics.

**Default: demo, trading disabled, dry-run.** There is no claim of profitability.
No forecasts file is required: `STRATEGIES=crypto,favorite` is the default. Dry-run records proposals; it does
not invent fills, account balances, or investment returns.

## $50 quickstart: demo first

Use Python 3.11 or newer. From this project folder, in PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
python -m pytest
python -m kalshi_bot scan
python -m kalshi_bot run --once
python -m kalshi_bot status
python -m kalshi_bot pnl
```

On macOS/Linux, activate with `source .venv/bin/activate` and use
`cp .env.example .env`. Public `scan` needs no key. A credential-free `run`
uses the configured $50 budget solely to check and reserve dry-run proposals.

For authenticated demo reads, generate an **RSA** API key in your Kalshi account
([API keys](https://docs.kalshi.com/getting_started/api_keys); demo and production
keys are separate). Save the private key to a PEM file inside this project, for
example `secrets/demo.pem`. Set these entries in `.env`:

```dotenv
KALSHI_ENV=demo
TRADING_ENABLED=0
KALSHI_API_KEY_ID=your-demo-key-id
KALSHI_PRIVATE_KEY_PATH=secrets/demo.pem
```

Then run `python -m kalshi_bot positions` and `python -m kalshi_bot status`.
Demo and production keys are separate. The private key is loaded locally for
RSA-PSS/SHA-256 signing; it is never transmitted, printed, or logged. Keep the
system clock synchronized. Only `.env` in this project is loaded; environment
variables take precedence, and paths must remain inside this project.

Demo order writes are optional: **all three** of `KALSHI_ENV=demo`,
`TRADING_ENABLED=1`, and `--live` are required. They use the official demo host
and demo funds. `KALSHI_ENV=prod` still requires all three production gates below.
Both environments use identical risk, fee, reconciliation, and reservation checks.
Keep `TRADING_ENABLED=0` for dry-run operation.

## Commands

| Command | Behavior |
| --- | --- |
| `python -m kalshi_bot scan` | Public market scan; audits proposals locally, never writes orders or reserves funds |
| `python -m kalshi_bot run --once` | One scan/decision cycle; at most one admitted proposal |
| `python -m kalshi_bot run` | Repeat with `POLL_INTERVAL` seconds between cycles (default 60) |
| `python -m kalshi_bot status` | Current risk/account snapshot; synthetic budget if credentials are absent |
| `python -m kalshi_bot positions` | Authenticated, paginated unsettled primary-account position history |
| `python -m kalshi_bot report` | Fresh plain-English cash, exposure, positions, UTC-day/total observed P&L, last five journal events |
| `python -m kalshi_bot pnl` | Offline summary from SQLite, including last-observed account P&L |
| `python -m kalshi_bot cancel-all` | Preview all resting primary-account cancellations |

All commands accept `--live`. Production order writes require **all three
conditions**: `--live`, `KALSHI_ENV=prod`, and `TRADING_ENABLED=1`. Demo writes
require `--live`, `KALSHI_ENV=demo`, and `TRADING_ENABLED=1`. Missing the flag or
enable setting means dry-run. `scan` never writes to the exchange, even with
`--live`; it only appends proposal audit events in the dry scope.

To refresh the live journal, use `status --live` with production configuration and
trading enabled. `status` only reads the exchange and reconciles the local journal.
`pnl` shows all recorded dry/live scopes for the configured environment without
enabling trading. It does not fetch fresh prices; its snapshots have timestamps.
`report` refreshes the account snapshot and, with credentials, prefers an existing
live P&L baseline without requiring write opt-in. Otherwise it reports the selected
dry/live scope. It shows the last five events across both scopes of the environment. It
labels a credential-free configured budget explicitly; it never invents fills.
Do not run another CLI journal command while `run` is active: stop the loop first
with Ctrl+C. The process lock prevents concurrent writers.

## Automatic strategies and optional forecasts

`STRATEGIES` is a comma-separated selection of `crypto`, `favorite`, and `manual`.
The default is `crypto,favorite`; neither needs a local forecasts file or paid API.
Invalid or duplicate names fail configuration validation.

- **Crypto:** supports allowlisted BTC/ETH terminal USD price series `KXBTC`,
  `KXBTCD`, `KXETH`, and `KXETHD`. Above, below, and range payoffs are mapped from
  `strike_type`, `floor_strike`, and `cap_strike`, with an independent match against
  the known CF Benchmarks settlement rule text. Unknown formats, custom payoffs,
  barriers, conflicting fields, and unsupported assets cause abstention.
- **Public data:** Coinbase USD ticker and five-minute candles, with Kraken as
  fallback. No credentials are passed to either service. Each cycle caches each
  asset, including failures. The model needs at least 72 contiguous completed
  candles (six hours), uses at most 288 (24 hours), and rejects gaps, duplicate
  timestamps, stale data, invalid prices, or spot/history disagreement. Kraken's
  uncommitted candle is discarded; its timestamp-free ticker uses a tight current
  bid/ask midpoint validated against the latest completed candle.
- **Probability:** zero arithmetic drift lognormal distribution, with volatility
  estimated from the sample standard deviation of five-minute log returns. The
  volatility floor is 20% annualized. Each side uses its lowest probability across
  0.75x/1x/1.5x volatility and +/-0.1% spot-basis scenarios, then a two-percentage-
  point haircut. These are conservative heuristics, not calibrated confidence
  bounds. CF Benchmarks' final minute average is approximated by terminal spot;
  exchange basis, jumps, rounding, and volatility changes remain model risks.
- **Near-expiry favorite:** favorite ask between 85c and 96c, spread at most 2c
  (or the configured tighter limit), the same time/volume filters, and **one
  contract maximum**. With crypto corroboration it applies another one-percentage-
  point probability haircut. Otherwise it uses midpoint minus one percentage
  point, which cannot clear a positive fee-adjusted edge threshold. High price and
  imminent expiry alone are not evidence of an advantage. At default thresholds,
  many 90-96c favorites necessarily abstain. When both providers propose the same
  market, the favorite's one-contract proposal takes precedence.
- **Manual (optional):** add `manual` to `STRATEGIES`, copy
  `forecasts.example.json` to `forecasts.json`, and provide `probability_yes` and
  a current UTC `as_of`. The supplied example is deliberately stale.

All providers retain these filters: open binary market, 15 minutes to 24 hours
until close (configurable), at least 1,000 contracts of 24-hour volume, spread at
most 5c, and `probability - ask - 0.03 >= EDGE_THRESHOLD` (default 0.05).
Manual forecasts also retain the 24-hour maximum age. Crypto sizes whole contracts
within `MAX_ORDER_USD`, including the unchanged 3c per-contract fee reserve.

`scan` and `run` journal every returned proposal before admission, including those
never selected for submission. Each `proposal` event contains provider, model
probability for the purchased side, ask, net edge, and reason as JSON in the
existing CSV/SQLite `reason` field. This preserves the append-only CSV schema.
Proposal events neither reserve funds nor count as fills or P&L. `run` still
admits at most one proposal per cycle. Both commands print full proposal details.

Discovery is bounded by `SCAN_PAGES` pages of 100 markets per query: one general
query plus one for each of the four crypto series when an automatic provider is
selected. Results are deduplicated by ticker; this is not an exhaustive search.
Before an order write, the broker independently verifies account state, opposing
orderbook depth, market status, direct-member access, and supported fees.

To add a strategy, implement `Strategy.propose(markets, now)` in
`kalshi_bot/strategy.py` and register it in `AutomaticStrategies`. Providers return
immutable `OrderIntent` values and receive no broker, journal, or authenticated
Kalshi client. Public-data access is confined to the credential-free price adapter.
Python plugins remain trusted local code, not a sandbox.

## Safety design

`kalshi_bot/risk.py` is the single admission policy for every new order.
Settings are immutable, validated with Pydantic, and use `Decimal` USD values.

| Environment setting | Default | Enforcement |
| --- | ---: | --- |
| `BANKROLL_USD` | 50 | Absolute allocation ceiling; order and exposure settings cannot exceed it |
| `MAX_ORDER_USD` | 5 | Limit notional plus fee reserve per proposal |
| `MAX_TOTAL_EXPOSURE_USD` | 50 | Existing cost basis + durable reservations + new order budget |
| `MAX_DAILY_LOSS_USD` | 10 | Account equity decline, including realized and unrealized loss |
| `MAX_DRAWDOWN_USD` | 15 | Decline from the persisted highest observed account equity |
| `MAX_OPEN_POSITIONS` | 8 | Distinct held or reserved tickers; no adding to an occupied ticker |

The aggregate exposure calculation must also fit the freshly read **available
account balance**. This is stricter than a normal available-buying-power check.
Accepted filled orders retain their full reservation until verified settlement,
so their cost can overlap the account position cost basis. This intentionally
reduces utilization and protects against delayed API reads. Empty IOC orders
release reservations once confirmed. Dry-run reservations persist across restarts
and are separate from live reservations; no dry-run event is counted as a fill.

The bot uses immediate-or-cancel limit orders, never market orders, leverage,
perpetuals, or automated position exits. It holds purchased outcomes to settlement.
The API uses a single YES book: YES buys map to `bid`; NO buys map to `ask` at
`1 - NO price`. Outstanding account orders block new trades, and a first live
observation requires a flat account.

The $0.03 per-contract fee reserve supports **direct-member quadratic taker fees
with multiplier at most 1**. It conservatively includes rounding for up to 100
fractional fills per whole contract. Other fee models, larger multipliers, fee
changes near submission, incomplete account pagination, stale/slow verification,
unknown schemas, and failed reads block trading. Do not use an FCM account.

Daily loss is measured as the change in `available cash + portfolio value` from
the persisted UTC-day baseline. It includes fees and both realized and marked
unrealized P&L. The first observation establishes the baseline; pre-installation
loss cannot be reconstructed. On day rollover, the last observed equity becomes
the baseline so an overnight gap is not silently forgiven. A loss of **exactly
$10** latches the stop for the rest of that UTC day, including after recovery or
restart. The rolling drawdown stop can remain active across days.

Use one dedicated primary account (subaccount 0) and one project instance.
Deposits, withdrawals, external trades, and another machine trading the account
invalidate the equity-change assumptions and can defeat local coordination.
Do not switch accounts or delete/edit `data/` while exposure exists. Key rotation
and host aliases do not reset the local risk scope. Preserve the journal and
governor state when moving the bot. Polling cannot detect a temporary loss that
recovers between observations; these stops cannot guarantee a maximum final loss.

Create an empty **`STOP`** file in the project root to halt all new orders:

```powershell
New-Item STOP -ItemType File
```

It does not cancel existing orders or liquidate positions. Cancellation remains
available under a loss stop or `STOP`, but still requires all write gates for the selected environment:
`python -m kalshi_bot cancel-all --live`. This cancels all resting orders in the
primary account, including orders created outside this bot. Without the gates it
only previews. Ctrl+C stops the loop without closing positions.

## API, storage, and recovery

Defaults:

- Demo: `https://external-api.demo.kalshi.co`
- Production: `https://external-api.kalshi.com`
- API prefix: `/trade-api/v2`

`KALSHI_BASE_URL` may override the HTTPS origin, without the API prefix. Demo
configuration accepts the official demo host or `https://demo-api.kalshi.co`,
preventing an accidental production host under a demo label. Production origin
overrides are explicit operator configuration. Redirects and environment HTTP
proxies are disabled to avoid forwarding authentication to an unexpected host.

The adapter follows Kalshi's current [RSA authentication documentation](https://docs.kalshi.com/getting_started/api_keys)
and [V2 order API](https://docs.kalshi.com/api-reference/orders/create-order-v2).
It uses fixed-point dollar/count fields and `/portfolio/events/orders` for writes;
the old `/portfolio/orders` write endpoints are no longer used. Reads use the
current portfolio endpoints. See also [fee rounding](https://docs.kalshi.com/getting_started/fee_rounding)
and [historical data](https://docs.kalshi.com/getting_started/historical_data).

`data/trades.sqlite3` is the durable source of truth. `data/trades.csv` is an
append-only mirror with event ID, UTC timestamp, environment/mode scope, event,
order ID, ticker, side, price, quantity, cost, fee, P&L, and reason.
Events include proposal, intent, placed, filled, cancelled, closed, dry-run, unknown, and
immediate `fill_ack` observations. `fill_ack` is not an additional fill: canonical
`filled` records are deduplicated by exchange fill ID. Never sum notional across
different event kinds as if each were a separate trade.

The bot commits an intent and its reservation **before** a POST. Writes are never
retried automatically. A timeout or ambiguous response leaves a pending intent
that blocks new orders. `run --live` and `status --live` reconcile matching client
order IDs, fills, cancellations and settlements, including archived order/fill/
position endpoints after downtime. A missing order is never treated as rejection.
If the exchange cannot resolve an intent, manually reconcile it with account
records before any repair; there is no unsafe force-clear command.

SQLite commits survive a failed CSV append. Missing complete CSV rows are
appended on startup; a partial row or mismatched contents stops processing rather
than rewriting audit history. Preserve both files for investigation. Keep the
bot running or periodically run authenticated status to record delayed fills and
settlements. An offline `pnl` report can be stale.

P&L reports show observed account equity change since the first snapshot, current
UTC-day equity change, and settled net P&L after fees. Settlement totals are
account-level per ticker, another reason to use a dedicated account. Prices and
marks are exchange observations, not guarantees of executable liquidation value.


## Optional scheduler and trade alerts

`tools/cycle.ps1` is a Windows helper you can attach to Task Scheduler. It runs
one `run --once --live` cycle and then `tools/notify.py`. Notifications are
optional: `notify.py` posts new live fills, settlements, and risk-halt changes
to a signed HTTPS webhook only when `NOTIFY_WEBHOOK_URL` is set (environment
variable or gitignored `secrets/webhook_url.txt`) and `secrets/webhook_secret.txt`
holds the HMAC secret. If either is missing, alerting is skipped. Never commit
webhook URLs or secrets.

## Development and license

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

Tests mock all HTTP traffic and block the real HTTP transport. They exercise caps,
daily-loss persistence and UTC rollover, drawdown, STOP, signing, configuration,
three-way gating, V2 side conversion, partial fills, timeout/restart recovery,
archival reconciliation, CSV durability, and strategy abstention. Test files and
temporary keys stay under the project `.tmp/` directory.

Runtime dependencies: `httpx`, `cryptography`, `pydantic`, `python-dotenv`.
`pytest` is only a development dependency. The source is licensed under [MIT](LICENSE).
No private credentials belong in source control: `.env`, private key extensions,
`data/`, `logs/`, and `_ref/` are ignored. Review staged artifacts before publishing.

## Credits

Independent implementation informed by these MIT projects:

- [kalshi-trading-bot](https://github.com/Viprasol-Tech/kalshi-trading-bot): modular
  API/auth/config structure and safe execution defaults.
- [kalshi-ai-trading-bot](https://github.com/ryanfrigo/kalshi-ai-trading-bot): persistent
  daily-loss/drawdown governor and SQLite trade journal ideas.
- [kalshi-mcp-server](https://github.com/cejor6/kalshi-mcp-server): hard dollar caps,
  durable reservation patterns, and explicit write/production opt-ins.

See [NOTICE](NOTICE) for snapshot identifiers and provenance. No upstream source
code was copied. No code from the unlicensed Kalshi starter repository was used.

## Disclaimer

**Trade at your own risk.** Educational software, provided as-is. **Not financial advice.** Prediction markets
can lose the entire amount committed, and bugs, stale data, fees, or outages can
cause additional harm. A $50 budget is a configuration example, not a promise of
safety or returns. Verify market rules, eligibility, applicable terms, and all
behavior in demo before considering real funds. This project is not affiliated
with or endorsed by Kalshi.
