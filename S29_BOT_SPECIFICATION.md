# S29 Bot — Full Technical Specification

> Use this document to build a version of this bot for other cryptocurrencies and window durations on Polymarket.

---

## What It Does

The S29 bot trades Polymarket's BTC 5-minute Up/Down prediction markets. These markets resolve to $1.00 (winner) or $0.00 (loser) at the end of each 5-minute window. The bot:

1. Monitors both sides (Up/Down) of each window
2. Buys whichever side reaches 85c (the "favorite" — market thinks it will win)
3. Immediately places a limit sell at 99c to lock in ~14c/share profit
4. If the profit lock doesn't fill and the trade goes bad, exits via TIME_EXIT or holds to settlement

**Win condition**: Buy at 85c, sell at 99c = +14c/share profit (~$1.54 on 11 shares)
**Loss condition**: Buy at 85c, market reverses, sell at exit price or settle at $0 = up to -85c/share loss (~$9.35 on 11 shares)

The strategy is profitable because the favorite wins ~72% of the time, and the profit lock captures gains before settlement risk.

---

## Architecture

### Single-file Python bot (~1650 lines)

```
s29_bot.py
├── CLI args (--env, --name, --dry-run)
├── CLOB Client (py-clob-client) — places orders on Polymarket
├── Market Data (Gamma API + CLOB API) — fetches prices/books
├── Order Execution (FOK buy, FOK sell, GTC limit sell)
├── Settlement Resolution (background thread)
├── Trade History (JSONL file)
├── Terminal Dashboard (ANSI full-screen redraw)
├── Telegram Notifications
└── Main Loop (state machine)
```

### Dependencies

```
py-clob-client    — Polymarket CLOB trading API
python-dotenv     — .env file loading
requests          — HTTP
```

### File Structure Per Instance

```
s29_{instance_name}/
├── trades.jsonl          — Trade history (one JSON per line)
├── bot.log               — All log output
├── starting_balance.txt  — USDC balance at start of day
├── roi_halt.txt          — ROI halt state (persists across restarts)
└── daily_roi.jsonl       — Daily ROI snapshots for past sessions
```

---

## State Machine

```
SCANNING → ALERT → READY → ENTERED → EXITING → SETTLING
   ↑                                      |
   └──────────────────────────────────────-┘
```

| State | Trigger | Polling Rate | Description |
|-------|---------|-------------|-------------|
| `SCANNING` | Default | 1.0s | No opportunity. Both asks below 78c. |
| `ALERT` | Any ask >= 78c | 0.2s | Getting close. Fast polling starts. |
| `READY` | Any ask >= 83c | 0.05s | Pre-warm allowance. Near-zero latency. |
| `ENTERED` | FOK buy fills at 85-86c | 0.2s | Holding position. Monitoring exits. |
| `EXITING` | Exit triggered | — | Selling position (FOK sell). |
| `SETTLING` | Window ends while holding | — | Background thread resolves at settlement. |

### Adaptive Polling (Critical for Latency)

The bot uses 4 polling tiers to balance API load vs reaction speed:

1. **CRUISE** (1.0s): Nothing happening. Saves API calls.
2. **ALERT** (0.2s): Price approaching entry. 5x faster.
3. **READY** (0.05s): Price at 83c+. Pre-warms allowance. 20x faster than cruise.
4. **ENTERED** (0.2s): Holding position. Fast enough to detect crashes.
5. **FINAL 15s** (0.2s): Last 15 seconds of window while holding.

---

## Entry Logic

### Pre-Warm Phase (83c+)

When any side's ask reaches 83c, the bot:
1. Identifies which side is the candidate
2. Calls `update_balance_allowance()` on that token (expensive CLOB call)
3. Enters READY state at 0.05s polling

This means when price hits 85c, the bot only needs to build + post the order — the allowance is already cached. Saves ~200-500ms on entry.

### Entry Conditions

ALL must be true:
- Ask price >= 85c (`ENTRY_ASK_THRESHOLD`)
- Ask price <= 86c (`MAX_ENTRY_PRICE`) — no price chasing
- TTL >= 60 seconds (`MIN_TTL_FOR_ENTRY`)
- ROI halt not active
- No existing position for this token (anti-double-buy)

### Order Execution

```python
shares = math.floor(ENTRY_BUDGET / candidate_ask)  # e.g., floor(10.00 / 0.85) = 11
```

Uses **FOK (Fill-or-Kill)** market order:
- Fills entirely or not at all
- No partial fills, no resting orders
- `skip_allowance=True` because we pre-warmed in READY phase

### Anti-Double-Buy Protection

On every entry attempt, queries the Position API to check if we already hold shares for this token. This handles:
- Bot restart mid-window (cancel_all_orders killed the profit lock)
- Re-places the profit lock sell if position exists

### Profit Lock (Background Thread)

After FOK buy fills:
1. Wait 3 seconds (on-chain settlement delay)
2. Attempt GTC limit sell at 99c
3. Retry up to 8 times with 2s delay between attempts
4. Must call `update_balance_allowance()` before limit sell (CLOB needs to see our conditional token balance)

```python
def _profit_lock_bg():
    time.sleep(3)
    for attempt in range(8):
        time.sleep(2)
        ok, sell_id = place_limit_sell(token, 0.99, shares)
        if ok:
            ws["profit_lock_order_id"] = sell_id
            return
```

The profit lock is the primary exit. When someone buys our 99c sell, we pocket 14c/share.

---

## Exit Logic

### Exit Priority (checked every tick while ENTERED)

1. **Profit Lock Fill** — check if our 99c sell order filled → record PROFIT_LOCK
2. **Time Exit** — at T-30s, if ask < 70c for 3 consecutive ticks → FOK sell

### Profit Lock Check

Every tick, calls `check_order_filled()` on the profit lock order ID. If `size_matched >= original_size * 0.99`:
- Record as PROFIT_LOCK exit
- PnL = (0.99 * shares) - cost

### Time Exit (T-30s)

The fallback exit when the market is going against us:

```
Conditions (ALL required):
1. TTL <= 30 seconds
2. our_bid > 0 (filtered, excluding phantom bids)
3. our_ask < 70c for 3 CONSECUTIVE ticks (0.6 seconds)
```

Why 3 consecutive ticks: Single-tick price dips at T-30 are common (order book gaps) and usually recover. Requiring 3 consecutive ticks filters out false signals while still catching real crashes quickly (0.6s delay).

Why 70c (not entry price): At 70-84c, the trade is still likely to win at settlement. Only exit when the market is clearly reversing (below 70c).

### Phantom Bid Filter

```python
PHANTOM_BIDS = {0.01, 0.50}
```

The order book often has stale/phantom bids at 1c and 50c. The `best_bid()` function filters these out. `best_bid_raw()` includes them (used for logging only).

This filter is critical: without it, `our_bid > 0` would be true even when the only bid is a phantom 1c, and the bot would try to sell into nothing.

### Settlement (Background Thread)

If the bot is still holding when the window transitions to the next:
1. Records an UNRESOLVED trade immediately (yellow in dashboard)
2. Spawns background thread that polls Gamma API every 5 seconds
3. Up to 12 retries (60 seconds total)
4. When market resolves: updates trade to WIN ($1.00) or LOSS ($0.00)
5. Sends Telegram notification

---

## Sell Execution (Chunked FOK)

When exiting via TIME_EXIT, the bot uses chunked FOK sells:

```python
def execute_sell(token_id, shares, books, side):
    for attempt in range(10):  # MAX_SELL_RETRIES
        depth = bid_depth(books, side)
        chunk = min(remaining, max(1, depth * 0.90))  # 90% of book depth
        success, oid, filled, is_balance_error = place_fok_sell(token_id, chunk)

        if is_balance_error:
            remaining *= 0.90  # Reduce by 10%
            # Stop after 3 balance errors
        elif not success:
            # Refresh order books and retry
```

Key behaviors:
- **Chunks to book depth**: Never tries to sell more than 90% of available bids
- **Balance error handling**: Reduces share count by 10% on each balance error (CLOB's cached balance lags behind on-chain)
- **Max 3 balance errors**: After 3, gives up and sends Telegram alert
- **FOK rejections**: Refreshes order books and retries

---

## Market Data

### Window Calculation

```python
WINDOW_SECONDS = 300  # 5 minutes

def get_current_window():
    now = int(time.time())
    window_start = (now // WINDOW_SECONDS) * WINDOW_SECONDS
    slug = f"btc-updown-5m-{window_start}"
    remaining = WINDOW_SECONDS - (now - window_start)
    return slug, window_start, remaining
```

**To adapt for other cryptos/windows**: Change the slug format and WINDOW_SECONDS. The slug must match Polymarket's naming convention for that market.

### APIs Used

| API | Endpoint | Purpose |
|-----|----------|---------|
| Gamma API | `gamma-api.polymarket.com/events?slug=` | Market data, token IDs, settlement results |
| CLOB API | `clob.polymarket.com/book?token_id=` | Order books (bids/asks) |
| CLOB Client | `py-clob-client` | Place/cancel/check orders |
| Polygon RPC | Configurable | USDC balance check (on-chain) |
| Data API | `data-api.polymarket.com/positions` | Position verification |

### Order Book Fetching

Both UP and DOWN order books are fetched in parallel using `ThreadPoolExecutor(max_workers=2)`. This halves the latency vs sequential fetches.

---

## Portfolio & ROI Tracking

### Balance Source

Uses **on-chain USDC balance** as source of truth (not trade log PnL):

```python
def get_usdc_balance():
    # eth_call to USDC contract on Polygon
    # balanceOf(wallet_address)
    # Returns USDC / 1e6
```

Cached for 30 seconds (`BALANCE_CHECK_INTERVAL`) to avoid hammering the RPC.

### Portfolio Calculation

```python
if holding_position:
    portfolio = on_chain_cash + position_cost  # Cost basis, not market value
else:
    portfolio = on_chain_cash
```

While holding, the portfolio includes the cost of the position (what we spent). This keeps the portfolio value stable during the trade — it doesn't bounce with market price.

### ROI Formula

```
ROI = (portfolio - starting_balance) / avg_trade_cost * 100
```

This is ROI per trade, not ROI on total capital. A $1.54 profit on a $9.35 trade = 16.5% ROI.

### High/Low Water Marks

Both use a **20-tick confirmation** to filter out noise:

```python
if actual_roi >= _roi_hwm_candidate:
    _roi_hwm_consec += 1
    if _roi_hwm_consec >= 20:  # ~10 seconds
        _roi_high_water = _roi_hwm_candidate
else:
    _roi_hwm_candidate = actual_roi
    _roi_hwm_consec = 1
```

This prevents flash readings from setting false records.

### ROI Halt (200%)

When ROI >= 200% for 20 consecutive ticks (~10 seconds) while in SCANNING state (not holding a position):
1. Sets `_roi_halt_active = True`
2. Writes halt file (persists across restarts)
3. Sends Telegram notification
4. Stops entering new trades
5. Shows gold banner on dashboard
6. Resets at next daily reset (9:08am PDT)

### Daily Reset (9:08am PDT)

At 9:08am PDT each day:
- Snapshots new starting balance
- Clears ROI halt
- Resets high/low water marks
- Resets window counters
- Sends Telegram notification

### Daily ROI Stats File

Every 30 seconds, saves current ROI stats to `daily_roi.jsonl`:
```json
{"date": "Mar 28", "reset_iso": "...", "peak_roi": 188.5, "low_roi": -12.3, "current_roi": 145.2, "trades": 42, "pnl": 12.50}
```

Used by the PAST SESSIONS section of the dashboard.

---

## Trade History

### Format (trades.jsonl)

```json
{
    "time": "14:35:22",
    "timestamp": "2026-03-28T14:35:22-07:00",
    "slug": "btc-updown-5m-1774659600",
    "side": "Up",
    "shares": 11.0,
    "entry_price": 0.85,
    "cost": 9.35,
    "exit_type": "PROFIT_LOCK",
    "exit_price": 0.99,
    "pnl": 1.54
}
```

### Exit Types

| Exit Type | Meaning | Typical PnL |
|-----------|---------|-------------|
| `PROFIT_LOCK` | 99c sell filled | +$1.54 (on 11sh @ 85c) |
| `TIME_EXIT` | Sold at T-30s, ask < 70c | -$2 to -$9 |
| `WIN` | Held to settlement, our side won $1.00 | +$1.65 |
| `LOSS` | Held to settlement, our side lost $0.00 | -$9.35 |
| `UNRESOLVED` | Settlement pending (temporary) | $0 (updates in-place) |

### Stats Calculation

```python
def calc_stats():
    # Only trades since today's 9:08am reset
    # Only resolved trades (not UNRESOLVED)
    trades = [t for t in trade_history
              if t["exit_type"] != "UNRESOLVED"
              and t["timestamp"] >= reset_iso]
```

---

## Terminal Dashboard

Full-screen ANSI dashboard, redrawn every tick. Only renders when `sys.stdout.isatty()` is True.

### Sections

1. **Header**: Bot name, version, instance, time
2. **Status Bar**: State, window slug, TTL, UP/DN asks, position, poll rate
3. **Portfolio**: On-chain value, change from start, cash vs position
4. **Today's Session**: Trades, wins, losses, win%, ROI (colored), high/low water, expectancy, streak
5. **ROI Halt Banner** (gold, when active): Shows ROI achieved and resume time
6. **Past Sessions**: Last 7 days with trades/W/L/win%/PnL/ROI/peak/low
7. **All Time**: Aggregate of all resolved trades
8. **Trade Log**: Last 30 trades with session separators

### Colors

```python
C_GREEN  = "\033[32m"    # Positive PnL, wins
C_RED    = "\033[31m"    # Negative PnL, losses
C_YELLOW = "\033[33m"    # UNRESOLVED, ALERT state
C_CYAN   = "\033[36m"    # Borders, headers
C_GOLD   = "\033[38;5;220m"  # ROI halt banner
C_DIM    = "\033[2m"     # Secondary info
C_BOLD   = "\033[1m"     # Emphasis
```

---

## Telegram Notifications

Sends notifications for:
- Bot start/stop
- Entry (side, shares, price, TTL)
- Profit lock fill (PnL)
- Time exit (exit price, PnL)
- Settlement (WIN/LOSS, PnL)
- ROI halt activation
- Daily reset
- Sell failures (balance errors)

Config: `~/.telegram-bot.json`
```json
{"token": "BOT_TOKEN", "chat_id": "CHAT_ID"}
```

---

## Window State Object

The `ws` dict tracks everything about the current window:

```python
{
    "window_id": "btc-updown-5m-1774659600",
    "state": "ENTERED",
    "market_data": {...},          # Token IDs from Gamma API
    "entry_side": "Up",            # Which side we bought
    "entry_token": "0x...",        # Token ID we bought
    "entry_price": 0.85,           # Price paid
    "entry_order_id": "abc...",    # FOK buy order ID
    "my_shares": 11.0,             # Confirmed shares held
    "entry_cost": 9.35,            # Total cost
    "entry_time": 1774659620.5,    # Unix timestamp of entry
    "exited": False,               # True after any exit
    "exit_type": None,             # PROFIT_LOCK, TIME_EXIT, etc.
    "exit_price": 0.0,
    "exit_pnl": 0.0,
    "prewarmed_token": "0x...",    # Token we pre-warmed allowance for
    "profit_lock_order_id": "def...",  # GTC sell order ID
    "profit_lock_filled": False,
    "time_exit_consec": 0,         # Consecutive ticks below 70c
}
```

Reset at every window transition via `reset_window()`.

---

## Key Constants to Adapt

When building for other cryptos/windows, these are the constants to change:

### Must Change

| Constant | Current | Purpose |
|----------|---------|---------|
| `WINDOW_SECONDS` | `300` (5 min) | Window duration |
| Slug format | `btc-updown-5m-{epoch}` | Must match Polymarket's naming |

### May Need Tuning

| Constant | Current | Purpose | Tuning Notes |
|----------|---------|---------|-------------|
| `ENTRY_ASK_THRESHOLD` | `0.85` | Buy when ask >= this | Higher = safer but fewer entries |
| `MAX_ENTRY_PRICE` | `0.86` | Never buy above this | Prevents chasing |
| `ENTRY_BUDGET` | `$10.00` | USD per trade | Scale to your bankroll |
| `TIME_EXIT_THRESHOLD` | `0.70` | Exit if ask < this for 3 ticks | Lower = more patient |
| `TIME_EXIT_TTL` | `30` | Start checking exits at T-30s | May need adjustment for longer windows |
| `MIN_TTL_FOR_ENTRY` | `60` | Don't enter with < 60s left | Scale with window size |
| `PROFIT_LOCK_SELL_PRICE` | `0.99` | Sell price for profit lock | Higher = more profit but fewer fills |
| `ALERT_ASK_THRESHOLD` | `0.78` | Start fast polling at this price | |
| `READY_ASK_THRESHOLD` | `0.83` | Pre-warm at this price | |
| `ROI_HALT_THRESHOLD` | `200` | Halt at this ROI% | |

### Probably Don't Change

| Constant | Current | Purpose |
|----------|---------|---------|
| `TIME_EXIT_CONSECUTIVE_REQUIRED` | `3` | 3 consecutive ticks before exit |
| `PHANTOM_BIDS` | `{0.01, 0.50}` | Filter stale bids |
| `ORDER_COOLDOWN_SECONDS` | `1.0` | Prevent rapid-fire orders |
| `MAX_SELL_RETRIES` | `10` | Retry sells this many times |
| `MAX_BALANCE_ERRORS` | `3` | Give up after 3 balance errors |
| `SETTLEMENT_RETRIES` | `12` | Poll for settlement 12 times |

---

## Hard-Won Lessons (DO NOT IGNORE)

1. **FOK fills report 0 filledAmount on success** — The CLOB API returns `filledAmount: 0` when a FOK fully fills. Check for `status: "MATCHED"` OR `filledAmount > 0`.

2. **Balance/allowance lags behind on-chain** — After buying, the CLOB doesn't immediately know you have conditional tokens. The 3-second delay before profit lock placement is essential. Must call `update_balance_allowance()` before placing the limit sell.

3. **Position API returns cumulative shares** — The position API at `data-api.polymarket.com/positions` can return shares from PREVIOUS windows if the token ID is reused. Use `confirm_fill()` carefully.

4. **Order books have phantom bids** — 1c and 50c bids are always present but never real. Filter them or your exit logic will fire on false signals.

5. **cancel_all_orders() on window transition** — Essential. Old profit lock sells must be cancelled or they'll fill in the wrong window.

6. **Pre-warming saves 200-500ms** — The `update_balance_allowance()` call is the slowest part of order placement. Do it at 83c, not 85c.

7. **Don't chase above 86c** — If the ask jumps from 84c to 88c between ticks, don't buy at 88c. The edge is smaller and the risk is higher.

8. **3-tick consecutive requirement** — Single-tick price dips are noise, not signal. At 0.2s polling, 3 ticks = 0.6s delay, which is negligible for real crashes but filters out false exits.

9. **Background threads for blocking operations** — Settlement resolution (up to 60s of polling) and profit lock placement (up to 19s of retries) must run in background threads. The main loop must never block while holding a position.

10. **Portfolio = cash + position AT COST, not market value** — Using market value causes the portfolio to bounce with every tick, making ROI unreliable. Cost basis keeps it stable.

---

## CLI Usage

```bash
# Live trading
python3 s29_bot.py --env ~/.env --name dagger2

# Paper trading (no real orders)
python3 s29_bot.py --env ~/.env --name paper1 --dry-run

# Multiple instances (different wallets)
python3 s29_bot.py --env ~/.env_account2 --name dagger3
```

Each `--name` creates a separate state directory, so multiple instances can run side by side.

---

## Wallet & Credentials

`.env` file:
```
PRIVATE_KEY=0x...
WALLET_ADDRESS=0x...
POLYGON_RPC=https://polygon-mainnet.g.alchemy.com/v2/YOUR_KEY
```

The wallet must:
- Have USDC on Polygon (for buying shares)
- Have MATIC on Polygon (for gas, ~0.005 per transaction)
- Be approved on Polymarket's CLOB (first-time setup via py-clob-client)
