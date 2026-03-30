#!/usr/bin/env python3
"""
S29 Bot — 85c Favorite Sniper (5-Minute BTC Up/Down)
=====================================================
Buys whichever side is priced >= 85c via FOK market order, then holds to
settlement ($1.00) or exits early via hard stop / time exit.

Run:
  python3 s29_bot.py --env ~/.env_s4_acct2 --name dagger2
"""

import argparse
import json
import math
import os
import sys
import time
import threading
import requests
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

TZ_PDT = timezone(timedelta(hours=-7))
from dotenv import load_dotenv

BOT_VERSION = {
    "version": "v0.8",
    "codename": "Gold Standard",
    "date": "2026-03-27",
    "changes": "ROI halt at 200% (10s confirmed while idle), gold banner",
}

# ─── CLI Arguments ──────────────────────────────────────────────────

parser = argparse.ArgumentParser(description="S29 Bot — 85c Favorite Sniper")
parser.add_argument("--env", default=os.path.expanduser("~/.env"),
                    help="Path to .env file with wallet credentials")
parser.add_argument("--name", default="s29",
                    help="Instance name for state dir and logs")
parser.add_argument("--dry-run", action="store_true",
                    help="Skip actual CLOB orders (simulation mode)")
args = parser.parse_args()

# ─── Load Credentials ──────────────────────────────────────────────

load_dotenv(args.env)

PRIVATE_KEY = os.getenv("PRIVATE_KEY") or os.getenv("PK")
WALLET_ADDRESS = os.getenv("WALLET_ADDRESS")
POLYGON_RPC = os.getenv("POLYGON_RPC", "https://polygon-rpc.com")

if not PRIVATE_KEY or not WALLET_ADDRESS:
    print(f"ERROR: PRIVATE_KEY and WALLET_ADDRESS must be set in {args.env}")
    sys.exit(1)

INSTANCE_NAME = args.name
DRY_RUN = args.dry_run

# ─── Paths ──────────────────────────────────────────────────────────

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BOT_DIR, f"s29_{INSTANCE_NAME}")
TRADES_FILE = os.path.join(STATE_DIR, "trades.jsonl")
STARTING_BAL_FILE = os.path.join(STATE_DIR, "starting_balance.txt")
ROI_HALT_FILE = os.path.join(STATE_DIR, "roi_halt.txt")
BOT_LOG = os.path.join(STATE_DIR, "bot.log")
os.makedirs(STATE_DIR, exist_ok=True)

# ─── Constants ──────────────────────────────────────────────────────

# Entry
ENTRY_ASK_THRESHOLD = 0.85       # Buy when ask >= 85c
MAX_ENTRY_PRICE = 0.86           # Never buy above 86c (no price chasing)
ALERT_ASK_THRESHOLD = 0.78       # Start fast polling at 78c
READY_ASK_THRESHOLD = 0.83       # Enter READY mode at 83c (pre-warm, near-zero sleep)
ENTRY_BUDGET = 10.00             # USD per trade (~11 shares at 85c)
MIN_TTL_FOR_ENTRY = 60           # Don't enter with < 60s left

# Profit Lock
PROFIT_LOCK_SELL_PRICE = 0.99    # Immediately sell at 99c after fill

# Exit
TIME_EXIT_TTL = 30               # Time exit at T-30s if losing
TIME_EXIT_CONSECUTIVE_REQUIRED = 3  # Require 3 consecutive ticks below threshold
TIME_EXIT_THRESHOLD = 0.70       # Only exit if ask < 70c (not just below entry)
PHANTOM_BIDS = {0.01, 0.50}      # Ignore these stale/phantom bid prices

# ROI Halt
ROI_HALT_THRESHOLD = 200         # Halt at 200% ROI
ROI_HALT_MIN_TRADES = 5          # Minimum resolved trades before halt can trigger
ROI_HALT_TICKS = 20              # 20 consecutive idle ticks (~10 seconds)

# Polling
CRUISE_INTERVAL = 1.0            # Normal polling
ALERT_INTERVAL = 0.2             # Fast polling when ask >= 78c
READY_INTERVAL = 0.05            # Near-zero polling in READY mode (83c+)
ENTERED_INTERVAL = 0.2           # While holding position (fast detect)
DAILY_RESET_HOUR = 9             # Reset daily stats at 9:08am PDT
DAILY_RESET_MINUTE = 8
FINAL_15S_INTERVAL = 0.2         # Last 15s of window

# Sell
MAX_SELL_RETRIES = 10
MAX_BALANCE_ERRORS = 3
SELL_RETRY_FRACTION = 0.90       # Reduce by 10% on balance error
ORDER_COOLDOWN_SECONDS = 1.0     # Reduced from 3.0 for faster retry

# Settlement
SETTLEMENT_RETRIES = 12
SETTLEMENT_DELAY = 5

# APIs
GAMMA_API_URL = "https://gamma-api.polymarket.com"
CLOB_API_URL = "https://clob.polymarket.com"
USDC_CONTRACT = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
WINDOW_SECONDS = 300  # 5 minutes

# States
STATE_SCANNING = "SCANNING"
STATE_ALERT = "ALERT"
STATE_READY = "READY"
STATE_ENTERED = "ENTERED"
STATE_EXITING = "EXITING"
STATE_SETTLING = "SETTLING"

# ─── Globals ────────────────────────────────────────────────────────

clob_client = None
http_session = requests.Session()
http_session.headers.update({"User-Agent": f"S29-{INSTANCE_NAME}/1.0"})
market_cache = {}
last_order_time = 0
_log_file_handle = None
IS_TTY = sys.stdout.isatty()

# Telegram
TELEGRAM_CONFIG_FILE = os.path.expanduser("~/.telegram-bot.json")
telegram_config = None

# ─── Logging ────────────────────────────────────────────────────────

def setup_logging():
    global _log_file_handle
    _log_file_handle = open(BOT_LOG, "a", buffering=1)


def log(msg):
    """Write to log file. Dashboard handles terminal output."""
    line = f"[{ts()}] {msg}"
    if _log_file_handle:
        try:
            _log_file_handle.write(line + "\n")
        except Exception:
            pass
    if not IS_TTY:
        print(line)


def ts():
    return datetime.now(TZ_PDT).strftime("%H:%M:%S")


def get_day_reset_time():
    """Return the most recent 9:08am PDT as a datetime.
    If it's before 9:08am today, return yesterday's 9:08am."""
    now = datetime.now(TZ_PDT)
    reset_today = now.replace(hour=DAILY_RESET_HOUR, minute=DAILY_RESET_MINUTE, second=0, microsecond=0)
    if now >= reset_today:
        return reset_today
    return reset_today - timedelta(days=1)


_day_reset_ts = None  # ISO timestamp string of current day's reset


def get_period_key(timestamp_str):
    """Return the period start date for a trade timestamp.
    Periods run 9:08am PDT to 9:08am PDT next day.
    Returns date string like 'Mar 27' (the date the period STARTED)."""
    try:
        dt = datetime.fromisoformat(timestamp_str).astimezone(TZ_PDT)
        reset_that_day = dt.replace(hour=DAILY_RESET_HOUR, minute=DAILY_RESET_MINUTE, second=0, microsecond=0)
        if dt < reset_that_day:
            # Before 9:08am — belongs to previous day's period
            period_start = reset_that_day - timedelta(days=1)
        else:
            period_start = reset_that_day
        return period_start.strftime("%b %d")
    except Exception:
        return "unknown"


# ─── Telegram ──────────────────────────────────────────────────────

def init_telegram():
    global telegram_config
    try:
        if os.path.exists(TELEGRAM_CONFIG_FILE):
            with open(TELEGRAM_CONFIG_FILE) as f:
                telegram_config = json.load(f)
            log("Telegram: connected")
    except Exception:
        pass


def send_telegram(message):
    if not telegram_config:
        return
    try:
        url = f"https://api.telegram.org/bot{telegram_config['token']}/sendMessage"
        requests.post(url, data={
            "chat_id": telegram_config["chat_id"],
            "text": message,
            "parse_mode": "HTML",
        }, timeout=5)
    except Exception:
        pass


# ─── CLOB Client ──────────────────────────────────────────────────

def init_clob_client(max_retries=3):
    global clob_client
    from py_clob_client.client import ClobClient

    for attempt in range(max_retries):
        try:
            clob_client = ClobClient(
                host=CLOB_API_URL,
                key=PRIVATE_KEY,
                chain_id=137,
                signature_type=2,
                funder=WALLET_ADDRESS,
            )
            clob_client.set_api_creds(clob_client.create_or_derive_api_creds())
            log(f"CLOB client connected (wallet={WALLET_ADDRESS[:10]}...)")
            return
        except Exception as e:
            if attempt < max_retries - 1:
                log(f"CLOB connection attempt {attempt + 1} failed, retrying in 3s...")
                time.sleep(3)
            else:
                raise


def cancel_all_orders():
    try:
        clob_client.cancel_all()
    except Exception:
        pass


def cancel_order(order_id):
    """Cancel a single order."""
    try:
        clob_client.cancel(order_id)
        log(f"ORDER CANCELLED: {order_id[:12]}...")
    except Exception as e:
        log(f"CANCEL ERROR: {e}")


# ─── USDC Balance ──────────────────────────────────────────────────

_last_known_balance = 0.0
_starting_balance = 0.0
_last_balance_check = 0
_roi_halt_active = False
_roi_halt_roi = 0.0
_roi_halt_consec = 0
_roi_high_water = 0.0
_roi_low_water = 0.0
_roi_hwm_candidate = 0.0
_roi_hwm_consec = 0
_roi_lwm_candidate = 0.0
_roi_lwm_consec = 0
ROI_CONFIRM_TICKS = 20  # 20 ticks (~10s) to confirm high/low water mark
BALANCE_CHECK_INTERVAL = 30  # Refresh balance every 30 seconds

def get_usdc_balance():
    global _last_known_balance
    try:
        addr_padded = WALLET_ADDRESS.lower().replace("0x", "").zfill(64)
        data = f"0x70a08231{addr_padded}"
        payload = {
            "jsonrpc": "2.0",
            "method": "eth_call",
            "params": [{"to": USDC_CONTRACT, "data": data}, "latest"],
            "id": 1,
        }
        response = requests.post(POLYGON_RPC, json=payload, timeout=5)
        result = response.json().get("result")
        if result:
            balance = int(result, 16) / 1e6
            _last_known_balance = balance
            return balance
    except Exception as e:
        log(f"BALANCE ERROR: {e}")
    return _last_known_balance


def get_cached_balance():
    """Get USDC balance, cached for BALANCE_CHECK_INTERVAL seconds."""
    global _last_balance_check
    now = time.time()
    if now - _last_balance_check >= BALANCE_CHECK_INTERVAL:
        _last_balance_check = now
        get_usdc_balance()
    return _last_known_balance


# ─── Market Data ──────────────────────────────────────────────────

def get_current_window():
    now = int(time.time())
    window_start = (now // WINDOW_SECONDS) * WINDOW_SECONDS
    slug = f"btc-updown-5m-{window_start}"
    remaining = WINDOW_SECONDS - (now - window_start)
    return slug, window_start, remaining


def get_market_data(slug):
    if slug in market_cache:
        return market_cache[slug]
    try:
        resp = http_session.get(f"{GAMMA_API_URL}/events?slug={slug}", timeout=5)
        data = resp.json()
        if data:
            market = data[0]
            clob_ids_str = market.get("markets", [{}])[0].get("clobTokenIds", "")
            clob_ids_str = clob_ids_str.replace("[", "").replace("]", "").replace('"', "")
            tokens = [t.strip() for t in clob_ids_str.split(",") if t.strip()]
            if len(tokens) >= 2:
                result = {
                    "up_token": tokens[0],
                    "dn_token": tokens[1],
                    "raw": market,
                }
                market_cache[slug] = result
                return result
    except Exception as e:
        log(f"MARKET_DATA_ERROR: {e}")
    return None


def fetch_order_books(market_data):
    """Fetch UP and DOWN order books in parallel."""
    if not market_data:
        return None
    try:
        def fetch_book(token_id):
            try:
                resp = http_session.get(
                    f"{CLOB_API_URL}/book",
                    params={"token_id": token_id},
                    timeout=3,
                )
                book = resp.json()
                return book.get("asks", []), book.get("bids", [])
            except Exception:
                return [], []

        with ThreadPoolExecutor(max_workers=2) as ex:
            up_f = ex.submit(fetch_book, market_data["up_token"])
            dn_f = ex.submit(fetch_book, market_data["dn_token"])
            up_asks, up_bids = up_f.result(timeout=5)
            dn_asks, dn_bids = dn_f.result(timeout=5)

        return {
            "up_asks": sorted(up_asks, key=lambda x: float(x["price"])),
            "up_bids": sorted(up_bids, key=lambda x: float(x["price"]), reverse=True),
            "dn_asks": sorted(dn_asks, key=lambda x: float(x["price"])),
            "dn_bids": sorted(dn_bids, key=lambda x: float(x["price"]), reverse=True),
        }
    except Exception as e:
        log(f"ORDER_BOOK_ERROR: {e}")
        return None


def best_ask(books, side):
    key = "up_asks" if side == "Up" else "dn_asks"
    asks = books.get(key, [])
    return float(asks[0]["price"]) if asks else 1.0


def best_bid(books, side):
    """Best bid EXCLUDING phantom prices."""
    key = "up_bids" if side == "Up" else "dn_bids"
    bids = books.get(key, [])
    for b in bids:
        price = float(b["price"])
        if price not in PHANTOM_BIDS:
            return price
    return 0.0


def best_bid_raw(books, side):
    """Best bid including phantom prices (for logging)."""
    key = "up_bids" if side == "Up" else "dn_bids"
    bids = books.get(key, [])
    return float(bids[0]["price"]) if bids else 0.0


def bid_depth(books, side):
    """Total bid depth in shares (for chunked selling)."""
    key = "up_bids" if side == "Up" else "dn_bids"
    bids = books.get(key, [])
    return sum(float(b.get("size", 0)) for b in bids)


# ─── Order Execution ──────────────────────────────────────────────

def place_fok_buy(token_id, shares, skip_allowance=False):
    """FOK market buy. Returns (success, order_id, filled_shares)."""
    global last_order_time

    if DRY_RUN:
        log(f"DRY_RUN: would FOK BUY {shares:.1f} shares")
        return True, "dry-run-order", shares

    now = time.time()
    if now - last_order_time < ORDER_COOLDOWN_SECONDS:
        return False, None, 0

    try:
        from py_clob_client.clob_types import MarketOrderArgs, OrderType, BalanceAllowanceParams, AssetType
        from py_clob_client.order_builder.constants import BUY

        if not skip_allowance:
            clob_client.update_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
            )

        buy_args = MarketOrderArgs(token_id=token_id, amount=shares, side=BUY)
        signed_order = clob_client.create_market_order(buy_args)
        response = clob_client.post_order(signed_order, orderType=OrderType.FOK)

        last_order_time = time.time()
        order_id = response.get("orderID", "unknown")
        status = response.get("status", "UNKNOWN").upper()
        filled = float(response.get("filledAmount", 0))

        if status == "MATCHED" or filled > 0:
            actual = filled if filled > 0 else shares
            log(f"FOK BUY FILLED: {actual:.1f}/{shares:.1f} shares, order={order_id[:12]}...")
            return True, order_id, actual
        else:
            log(f"FOK BUY REJECTED: status={status}")
            return False, order_id, 0

    except Exception as e:
        last_order_time = time.time()
        log(f"FOK BUY ERROR: {e}")
        return False, None, 0


def place_fok_sell(token_id, shares):
    """FOK market sell. Returns (success, order_id, filled, is_balance_error)."""
    global last_order_time

    if DRY_RUN:
        log(f"DRY_RUN: would FOK SELL {shares:.1f} shares")
        return True, "dry-run-sell", shares, False

    try:
        from py_clob_client.clob_types import MarketOrderArgs, OrderType
        from py_clob_client.order_builder.constants import SELL

        sell_args = MarketOrderArgs(token_id=token_id, amount=shares, side=SELL)
        signed_order = clob_client.create_market_order(sell_args)
        response = clob_client.post_order(signed_order, orderType=OrderType.FOK)

        last_order_time = time.time()
        order_id = response.get("orderID", "unknown")
        status = response.get("status", "UNKNOWN").upper()
        filled = float(response.get("filledAmount", 0))

        if status == "MATCHED" or filled > 0:
            # MATCHED with filledAmount=0 means full fill (API quirk)
            actual = filled if filled > 0 else shares
            log(f"FOK SELL FILLED: {actual:.1f}/{shares:.1f} shares")
            return True, order_id, actual, False
        else:
            log(f"FOK SELL REJECTED: status={status}")
            return False, order_id, 0, False

    except Exception as e:
        last_order_time = time.time()
        err = str(e).lower()
        is_bal = "not enough balance" in err or "allowance" in err
        log(f"FOK SELL ERROR: {e}" + (" [BALANCE]" if is_bal else ""))
        return False, None, 0, is_bal


def prewarm_allowance(token_id):
    """Pre-call update_balance_allowance so the hot path only needs order build + post."""
    try:
        from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
        clob_client.update_balance_allowance(
            BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
        )
        return True
    except Exception as e:
        log(f"PREWARM_ERROR: {e}")
        return False


def place_limit_sell(token_id, price, shares):
    """Place GTC limit sell at given price. Returns (success, order_id)."""
    if DRY_RUN:
        log(f"DRY_RUN: would LIMIT SELL {shares:.1f} shares @ {price*100:.0f}c")
        return True, "dry-run-limit-sell"

    try:
        from py_clob_client.clob_types import OrderArgs, BalanceAllowanceParams, AssetType
        from py_clob_client.order_builder.constants import SELL

        # Must refresh allowance after buy so CLOB sees our conditional token balance
        clob_client.update_balance_allowance(
            BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
        )

        result = clob_client.create_and_post_order(
            OrderArgs(token_id=token_id, price=price, size=shares, side=SELL)
        )
        order_id = result.get('orderID', str(result))
        log(f"LIMIT SELL PLACED: {shares:.0f}sh @ {price*100:.0f}c | order={order_id[:12]}...")
        return True, order_id
    except Exception as e:
        log(f"LIMIT SELL ERROR: {e}")
        return False, None


def check_order_filled(order_id):
    """Check if a resting order has filled. Returns (filled_shares, is_filled)."""
    if DRY_RUN:
        return 0, False
    try:
        order = clob_client.get_order(order_id)
        size_matched = float(order.get("size_matched", 0))
        original_size = float(order.get("original_size", order.get("size", 0)))
        return size_matched, size_matched >= original_size * 0.99
    except Exception:
        return 0, False


def confirm_fill(order_id, requested_shares):
    """Get exact fill count from order status. Returns confirmed shares."""
    if DRY_RUN:
        return requested_shares

    confirmed = requested_shares  # Assume full fill for FOK

    try:
        order = clob_client.get_order(order_id)
        if order:
            matched = float(order.get("size_matched", 0))
            if matched > 0:
                confirmed = max(confirmed, matched)
    except Exception as e:
        log(f"CONFIRM_FILL_ERROR: {e}")

    # Cross-check with position API
    api_shares = verify_position_from_api()
    if api_shares is not None and api_shares > 0:
        confirmed = max(confirmed, api_shares)

    return confirmed


def verify_position_from_api():
    """Query position API for shares of our entry token. Returns float or None."""
    try:
        resp = http_session.get(
            f"https://data-api.polymarket.com/positions",
            params={"user": WALLET_ADDRESS.lower()},
            timeout=5,
        )
        positions = resp.json()
        entry_token = ws.get("entry_token")
        if not entry_token:
            return None
        for pos in positions:
            if pos.get("asset") == entry_token:
                return float(pos.get("size", 0))
    except Exception as e:
        log(f"POSITION_API_ERROR: {e}")
    return None


def check_existing_position(token_id):
    """Check if we already hold shares for a token. Returns share count or 0."""
    try:
        resp = http_session.get(
            f"https://data-api.polymarket.com/positions",
            params={"user": WALLET_ADDRESS.lower()},
            timeout=5,
        )
        positions = resp.json()
        for pos in positions:
            if pos.get("asset") == token_id:
                size = float(pos.get("size", 0))
                if size > 0.5:
                    return size
    except Exception:
        pass
    return 0


def execute_sell(token_id, shares, books, side):
    """Execute sell with chunking + balance error retry.
    Returns (success, total_filled, avg_price)."""
    remaining = shares
    total_filled = 0
    balance_errors = 0

    for attempt in range(MAX_SELL_RETRIES):
        if remaining <= 0:
            break

        # Chunk to book depth
        depth = bid_depth(books, side)
        chunk = min(remaining, max(1, depth * 0.90))

        log(f"SELL attempt {attempt+1}/{MAX_SELL_RETRIES}: {chunk:.1f} of {remaining:.1f} shares")

        success, oid, filled, is_bal = place_fok_sell(token_id, chunk)

        if success and filled > 0:
            total_filled += filled
            remaining -= filled
            if remaining <= 0.5:
                break
            continue

        if is_bal:
            balance_errors += 1
            if balance_errors >= MAX_BALANCE_ERRORS:
                log("SELL FAILED: too many balance errors")
                send_telegram(
                    f"<b>[{INSTANCE_NAME}] SELL FAILED</b>\n"
                    f"Could not sell {shares:.0f} shares after {balance_errors} balance errors"
                )
                break
            remaining = round(remaining * SELL_RETRY_FRACTION, 2)
            log(f"SELL: balance error, reducing to {remaining:.1f} shares")
            time.sleep(0.5)
        else:
            # FOK rejected — refresh books and retry
            time.sleep(0.2)
            books = fetch_order_books(ws.get("market_data"))
            if not books:
                time.sleep(0.5)

    # Estimate exit price from bid at time of sell
    exit_price = best_bid(books, side) if books else 0
    return total_filled > 0, total_filled, exit_price


# ─── Settlement ──────────────────────────────────────────────────

def check_market_winner(slug):
    """Check if market is resolved. Returns 'Up', 'Down', or None."""
    try:
        resp = http_session.get(f"{GAMMA_API_URL}/markets?slug={slug}", timeout=5)
        data = resp.json()
        if not data:
            return None
        m = data[0]
        if not m.get("closed"):
            return None
        prices = m.get("outcomePrices")
        if isinstance(prices, str):
            prices = json.loads(prices)
        if prices and len(prices) >= 2:
            up = float(prices[0])
            dn = float(prices[1])
            if up >= 0.99:
                return "Up"
            elif dn >= 0.99:
                return "Down"
    except Exception:
        pass
    return None


def resolve_outcome_bg(slug, side, shares, entry_price, cost):
    """Resolve settlement in background thread.

    Immediately records an UNRESOLVED trade (yellow in dashboard), then
    polls the Gamma API until it gets a winner. Once resolved, updates
    the trade in-place so UNRESOLVED → WIN/LOSS with real PnL.
    """
    # Record immediately as UNRESOLVED so dashboard shows it
    record_trade(slug, side, shares, entry_price, cost, "UNRESOLVED", 0, 0)

    def _resolve():
        winner = None
        for i in range(SETTLEMENT_RETRIES):
            time.sleep(SETTLEMENT_DELAY)
            winner = check_market_winner(slug)
            if winner:
                break

        if not winner:
            log(f"SETTLEMENT UNRESOLVED after {SETTLEMENT_RETRIES} retries: {slug}")
            return

        won = (side == winner)
        pnl = (shares * 1.0 - cost) if won else -cost
        exit_type = "WIN" if won else "LOSS"

        log(f"SETTLED: {side} → {winner} = {exit_type} | P&L ${pnl:+.2f}")

        # Update the UNRESOLVED entry in-place
        update_trade(slug, exit_type, 1.0 if won else 0.0, pnl)

        send_telegram(
            f"<b>[{INSTANCE_NAME}] {exit_type}</b>\n"
            f"{side} {shares:.0f}sh @ {entry_price*100:.0f}c → {winner}\n"
            f"P&L: ${pnl:+.2f}"
        )

    threading.Thread(target=_resolve, daemon=True).start()


# ─── Trade History & Stats ──────────────────────────────────────

trade_history = []


def load_trade_history():
    """Load trades from JSONL file."""
    global trade_history
    if os.path.exists(TRADES_FILE):
        try:
            with open(TRADES_FILE) as f:
                trade_history = [json.loads(line) for line in f if line.strip()]
        except Exception:
            trade_history = []


def resolve_unresolved_on_startup():
    """Re-check any UNRESOLVED trades from previous runs."""
    unresolved = [t for t in trade_history if t["exit_type"] == "UNRESOLVED"]
    if not unresolved:
        return
    log(f"Found {len(unresolved)} UNRESOLVED trades from previous run, resolving...")
    for t in unresolved:
        winner = check_market_winner(t["slug"])
        if winner:
            won = (t["side"] == winner)
            shares = t["shares"]
            cost = t["cost"]
            pnl = (shares * 1.0 - cost) if won else -cost
            exit_type = "WIN" if won else "LOSS"
            update_trade(t["slug"], exit_type, 1.0 if won else 0.0, pnl)
            log(f"  Resolved {t['slug']}: {t['side']} → {winner} = {exit_type} ${pnl:+.2f}")
        else:
            log(f"  Still unresolved: {t['slug']} (market not closed yet)")


def record_trade(slug, side, shares, entry_price, cost, exit_type, exit_price, pnl):
    """Append trade to history and persist."""
    trade = {
        "time": datetime.now(TZ_PDT).strftime("%H:%M:%S"),
        "timestamp": datetime.now(TZ_PDT).isoformat(),
        "slug": slug,
        "side": side,
        "shares": round(shares, 1),
        "entry_price": round(entry_price, 4),
        "cost": round(cost, 2),
        "exit_type": exit_type,
        "exit_price": round(exit_price, 4),
        "pnl": round(pnl, 2),
    }
    trade_history.append(trade)
    _persist_trades()


def update_trade(slug, exit_type, exit_price, pnl):
    """Update an existing UNRESOLVED trade in-place (by slug match)."""
    for t in reversed(trade_history):
        if t["slug"] == slug and t["exit_type"] == "UNRESOLVED":
            t["exit_type"] = exit_type
            t["exit_price"] = round(exit_price, 4)
            t["pnl"] = round(pnl, 2)
            _persist_trades()
            return


def _persist_trades():
    """Rewrite full trades file from memory."""
    try:
        with open(TRADES_FILE, "w") as f:
            for t in trade_history:
                f.write(json.dumps(t) + "\n")
    except Exception:
        pass


def calc_stats():
    """Calculate session statistics from trade history (current day only)."""
    reset_iso = _day_reset_ts or ""
    trades = [
        t for t in trade_history
        if t["exit_type"] not in ("UNRESOLVED",)
        and t.get("timestamp", "") >= reset_iso
    ]
    total = len(trades)
    if total == 0:
        return {
            "trades": 0, "wins": 0, "losses": 0, "win_pct": 0,
            "avg_cost": 0, "avg_win": 0, "avg_loss": 0,
            "streak": "", "best": 0, "worst": 0, "expectancy": 0,
            "total_pnl": 0,
        }

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_pct = len(wins) / total * 100 if total else 0

    avg_cost = sum(t["cost"] for t in trades) / total if total else 1

    avg_win = sum(t["pnl"] for t in wins) / len(wins) if wins else 0
    avg_loss = sum(t["pnl"] for t in losses) / len(losses) if losses else 0

    best = max(t["pnl"] for t in trades) if trades else 0
    worst = min(t["pnl"] for t in trades) if trades else 0

    # Current streak
    streak = ""
    if trades:
        last_result = "W" if trades[-1]["pnl"] > 0 else "L"
        count = 0
        for t in reversed(trades):
            r = "W" if t["pnl"] > 0 else "L"
            if r == last_result:
                count += 1
            else:
                break
        streak = f"{last_result}{count}"

    # Expectancy
    w_rate = len(wins) / total if total else 0
    l_rate = len(losses) / total if total else 0
    expectancy = (w_rate * avg_win) + (l_rate * avg_loss)

    total_pnl = sum(t["pnl"] for t in trades)

    return {
        "trades": total, "wins": len(wins), "losses": len(losses),
        "win_pct": win_pct, "avg_cost": avg_cost,
        "avg_win": avg_win, "avg_loss": avg_loss, "streak": streak,
        "best": best, "worst": worst, "expectancy": expectancy,
        "total_pnl": total_pnl,
    }


def calc_period_stats(trades):
    """Calculate summary stats for a list of trades."""
    total = len(trades)
    if total == 0:
        return None
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_pct = len(wins) / total * 100
    total_pnl = sum(t["pnl"] for t in trades)
    total_cost = sum(t["cost"] for t in trades)
    avg_cost = total_cost / total
    roi = total_pnl / avg_cost * 100 if avg_cost > 0 else 0
    return {
        "trades": total, "wins": len(wins), "losses": len(losses),
        "win_pct": win_pct, "pnl": total_pnl, "roi": roi,
    }


def check_roi_halt(roi, state, num_trades):
    """Activate ROI halt if ROI >= 200% for 20 consecutive idle ticks (~10s)."""
    global _roi_halt_active, _roi_halt_roi, _roi_halt_consec
    if _roi_halt_active:
        return True
    if num_trades < ROI_HALT_MIN_TRADES:
        _roi_halt_consec = 0
        return False
    # Only count while idle (SCANNING) — not while holding a position
    if state != STATE_SCANNING:
        _roi_halt_consec = 0
        return False
    if roi >= ROI_HALT_THRESHOLD:
        _roi_halt_consec += 1
        if _roi_halt_consec >= ROI_HALT_TICKS:
            _roi_halt_active = True
            _roi_halt_roi = roi
            next_reset = get_day_reset_time() + timedelta(days=1)
            with open(ROI_HALT_FILE, "w") as f:
                f.write(f"{next_reset.isoformat()},{roi:.1f}")
            log(f"ROI HALT ACTIVATED: +{roi:.0f}% confirmed for {ROI_HALT_TICKS} ticks")
            send_telegram(f"🏆 <b>ROI HALT: +{roi:.0f}%</b>\nTrading paused until next reset.")
            return True
    else:
        _roi_halt_consec = 0
    return False


_last_daily_roi_save = 0
DAILY_ROI_FILE = os.path.join(STATE_DIR, "daily_roi.jsonl")

def _save_daily_roi_stats(current_roi, stats):
    """Save wallet-based ROI stats to daily file (every 30s)."""
    global _last_daily_roi_save
    now = time.time()
    if now - _last_daily_roi_save < 30:
        return
    _last_daily_roi_save = now
    reset_dt = get_day_reset_time()
    date_key = reset_dt.strftime("%b %d")
    entry = {
        "date": date_key,
        "reset_iso": reset_dt.isoformat(),
        "peak_roi": round(_roi_high_water, 1),
        "low_roi": round(_roi_low_water, 1),
        "current_roi": round(current_roi, 1),
        "trades": stats["trades"],
        "pnl": round(stats["total_pnl"], 2),
    }
    # Read existing, update today's entry, write back
    try:
        lines = []
        if os.path.exists(DAILY_ROI_FILE):
            with open(DAILY_ROI_FILE) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        existing = json.loads(line)
                        if existing.get("date") != date_key:
                            lines.append(line)
                    except json.JSONDecodeError:
                        lines.append(line)
        lines.append(json.dumps(entry))
        with open(DAILY_ROI_FILE, "w") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass

def _load_daily_roi_stats():
    """Load past daily ROI stats from file."""
    stats = {}
    try:
        if os.path.exists(DAILY_ROI_FILE):
            with open(DAILY_ROI_FILE) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        stats[entry["date"]] = entry
                    except (json.JSONDecodeError, KeyError):
                        pass
    except Exception:
        pass
    return stats


# ─── Terminal Dashboard ────────────────────────────────────────

# ANSI colors
C_RESET = "\033[0m"
C_GREEN = "\033[32m"
C_RED = "\033[31m"
C_YELLOW = "\033[33m"
C_CYAN = "\033[36m"
C_BOLD = "\033[1m"
C_GOLD = "\033[38;5;220m"
C_DIM = "\033[2m"


def pnl_color(val):
    if val > 0:
        return f"{C_GREEN}+${val:.2f}{C_RESET}"
    elif val < 0:
        return f"{C_RED}-${abs(val):.2f}{C_RESET}"
    return f"$0.00"


def state_color(state):
    colors = {
        STATE_SCANNING: C_DIM,
        STATE_ALERT: C_YELLOW,
        STATE_READY: C_YELLOW,
        STATE_ENTERED: C_GREEN,
        STATE_EXITING: C_RED,
        STATE_SETTLING: C_CYAN,
    }
    return f"{colors.get(state, '')}{state}{C_RESET}"


def render_dashboard(ttl, books, windows_seen, windows_entered=0):
    """Full-screen dashboard redraw."""
    if not IS_TTY:
        return

    stats = calc_stats()
    now = datetime.now(TZ_PDT).strftime("%H:%M:%S")
    state = ws["state"]
    slug = ws["window_id"]

    # Prices
    up_ask = best_ask(books, "Up") * 100 if books else 0
    dn_ask = best_ask(books, "Down") * 100 if books else 0
    up_bid_raw = best_bid_raw(books, "Up") * 100 if books else 0
    dn_bid_raw = best_bid_raw(books, "Down") * 100 if books else 0

    # Position info
    pos_str = "-"
    if ws["entry_side"]:
        pos_str = f"{ws['entry_side']} {ws['my_shares']:.0f}sh @ {ws['entry_price']*100:.0f}c"
        if ws["profit_lock_filled"]:
            pos_str += " [SOLD@99c]"
        elif ws["profit_lock_order_id"]:
            pos_str += " [SELL@99c pending]"

    # Poll interval
    if state == STATE_READY:
        poll_str = f"{READY_INTERVAL}s (ready)"
    elif state == STATE_ALERT:
        poll_str = f"{ALERT_INTERVAL}s (alert)"
    elif state == STATE_ENTERED and ttl <= 15:
        poll_str = f"{FINAL_15S_INTERVAL}s (final)"
    elif state == STATE_ENTERED:
        poll_str = f"{ENTERED_INTERVAL}s (holding)"
    else:
        poll_str = f"{CRUISE_INTERVAL}s"

    ttl_str = f"{int(ttl)//60}:{int(ttl)%60:02d}" if ttl >= 0 else "ENDED"

    # Build output
    lines = []
    w = 64  # width

    lines.append(f"\033[2J\033[H")  # clear screen
    lines.append(f"{C_CYAN}{C_BOLD}{'=' * w}{C_RESET}")
    lines.append(f"{C_BOLD}  S29 BOT  |  {INSTANCE_NAME}  |  {BOT_VERSION['version']} \"{BOT_VERSION['codename']}\"  |  {now} PDT{C_RESET}")
    if DRY_RUN:
        lines.append(f"  {C_YELLOW}*** DRY RUN MODE — NO REAL ORDERS ***{C_RESET}")
    lines.append(f"{C_CYAN}{C_BOLD}{'=' * w}{C_RESET}")
    lines.append("")
    lines.append(f"  STATUS: {state_color(state):30s} WINDOW: {slug}")
    lines.append(f"  TTL: {ttl_str:16s}       UP ask: {up_ask:.0f}c  DN ask: {dn_ask:.0f}c")
    lines.append(f"  POSITION: {pos_str:25s} POLL: {poll_str}")
    if books:
        lines.append(f"  {C_DIM}BIDS: UP {up_bid_raw:.0f}c  DN {dn_bid_raw:.0f}c{C_RESET}")

    # Portfolio — on-chain USDC is source of truth
    on_chain = get_cached_balance()

    if ws["entry_side"] and ws["my_shares"] > 0 and not ws["exited"]:
        pos_cost = ws["entry_cost"]
        portfolio = on_chain + pos_cost   # cash + what we spent = stable total
    else:
        pos_cost = 0.0
        portfolio = on_chain

    cash = on_chain
    change = portfolio - _starting_balance
    change_pct = change / _starting_balance * 100 if _starting_balance > 0 else 0

    lines.append("")
    lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
    lines.append(f"{C_BOLD}  PORTFOLIO{C_RESET}")
    lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
    change_color = C_GREEN if change >= 0 else C_RED
    lines.append(
        f"  {C_BOLD}VALUE: ${portfolio:<10.2f}{C_RESET}"
        f"  {change_color}{C_BOLD}{change:+.2f} ({change_pct:+.1f}%){C_RESET}"
        f"     (was ${_starting_balance:.2f})"
    )
    lines.append(
        f"  {C_DIM}Cash: ${cash:<12.2f}"
        f"Position: ${pos_cost:.2f} (at cost){C_RESET}"
    )

    # ── Today's Session ──
    lines.append("")
    lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
    reset_dt = None
    try:
        reset_dt = datetime.fromisoformat(_day_reset_ts) if _day_reset_ts else None
    except Exception:
        pass
    reset_str = reset_dt.strftime("%b %d %H:%M") if reset_dt else "?"
    lines.append(f"{C_BOLD}  TODAY's SESSION{C_RESET}  {C_DIM}(since {reset_str} PDT){C_RESET}")
    lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")

    lines.append(
        f"  Trades: {stats['trades']:<12d}"
        f"Wins: {stats['wins']:<7d}"
        f"Losses: {stats['losses']:<7d}"
        f"Win%: {stats['win_pct']:.1f}%"
    )
    # ROI = actual PnL / avg trade cost
    actual_pnl = portfolio - _starting_balance
    actual_roi = actual_pnl / stats['avg_cost'] * 100 if stats['avg_cost'] > 0 else 0
    global _roi_high_water, _roi_low_water
    global _roi_hwm_candidate, _roi_hwm_consec, _roi_lwm_candidate, _roi_lwm_consec
    # Confirmed high water mark (20 consecutive ticks above candidate)
    if actual_roi >= _roi_hwm_candidate:
        _roi_hwm_consec += 1
        if actual_roi > _roi_hwm_candidate:
            _roi_hwm_candidate = actual_roi
            _roi_hwm_consec = 1
        if _roi_hwm_consec >= ROI_CONFIRM_TICKS and _roi_hwm_candidate > _roi_high_water:
            _roi_high_water = _roi_hwm_candidate
    else:
        _roi_hwm_candidate = actual_roi
        _roi_hwm_consec = 1
    # Confirmed low water mark (20 consecutive ticks below candidate)
    if actual_roi <= _roi_lwm_candidate:
        _roi_lwm_consec += 1
        if actual_roi < _roi_lwm_candidate:
            _roi_lwm_candidate = actual_roi
            _roi_lwm_consec = 1
        if _roi_lwm_consec >= ROI_CONFIRM_TICKS and _roi_lwm_candidate < _roi_low_water:
            _roi_low_water = _roi_lwm_candidate
    else:
        _roi_lwm_candidate = actual_roi
        _roi_lwm_consec = 1
    # Save daily ROI stats periodically
    _save_daily_roi_stats(actual_roi, stats)
    check_roi_halt(actual_roi, state, stats["trades"])
    roi_c = C_GREEN if actual_roi >= 0 else C_RED
    hwm_str = ""
    if _roi_high_water != 0 or _roi_low_water != 0:
        hi_c = C_GREEN if _roi_high_water >= 0 else C_RED
        lo_c = C_GREEN if _roi_low_water >= 0 else C_RED
        hwm_str = f"  (hi: {hi_c}{_roi_high_water:+.0f}%{C_RESET} lo: {lo_c}{_roi_low_water:+.0f}%{C_RESET})"
    lines.append(
        f"  Actual PnL: {pnl_color(actual_pnl):20s}  "
        f"ROI: {roi_c}{actual_roi:+.1f}%{C_RESET}{hwm_str}   "
        f"Expectancy: {pnl_color(stats['expectancy'])}"
    )
    lines.append(
        f"  Avg Win: {pnl_color(stats['avg_win']):20s}  "
        f"Avg Loss: {pnl_color(stats['avg_loss']):20s}"
    )
    lines.append(
        f"  Streak: {stats['streak']:<12s}"
        f"Best: {pnl_color(stats['best']):20s}  "
        f"Worst: {pnl_color(stats['worst'])}"
    )
    lines.append(f"  Avg Trade: ${stats['avg_cost']:.2f}")
    entry_rate = windows_entered / windows_seen * 100 if windows_seen > 0 else 0
    lines.append(f"  Windows: {windows_seen:<12d}Entry Rate: {entry_rate:.1f}%")

    # ── ROI Halt Banner ──
    if _roi_halt_active:
        _now_dt = datetime.now(TZ_PDT)
        _resume = _now_dt.replace(hour=DAILY_RESET_HOUR, minute=DAILY_RESET_MINUTE, second=0, microsecond=0)
        if _now_dt >= _resume:
            _resume += timedelta(days=1)
        _resume_str = _resume.strftime("%b %d at %I:%M %p PDT")
        lines.append("")
        lines.append(f"  {C_GOLD}{C_BOLD}{'=' * 56}{C_RESET}")
        lines.append(f"  {C_GOLD}{C_BOLD}{'':>10}    SESSION ROI: +{_roi_halt_roi:.0f}%    {C_RESET}")
        lines.append(f"  {C_GOLD}{C_BOLD}{'=' * 56}{C_RESET}")
        lines.append(f"  {C_GOLD}{C_BOLD}{'':>6}TRADING HALTED — PROFITS LOCKED{C_RESET}")
        lines.append(f"  {C_GOLD}{'':>6}Resumes {_resume_str}{C_RESET}")
        lines.append(f"  {C_GOLD}{C_BOLD}{'=' * 56}{C_RESET}")

    # ── Past Sessions + All Time ──
    resolved = [t for t in trade_history if t["exit_type"] not in ("UNRESOLVED",)]
    reset_iso = _day_reset_ts or ""
    past_trades = [t for t in resolved if t.get("timestamp", "") < reset_iso]
    daily_roi = _load_daily_roi_stats()
    today_key = get_day_reset_time().strftime("%b %d")

    if past_trades or daily_roi:
        # Collect all period keys from trades
        periods = {}
        for t in past_trades:
            key = get_period_key(t.get("timestamp", ""))
            periods.setdefault(key, []).append(t)
        # Merge daily ROI keys (for days that have wallet data but may not have trades)
        all_keys = set(periods.keys()) | set(daily_roi.keys())
        all_keys.discard(today_key)  # Don't show today in past sessions

        lines.append("")
        lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
        lines.append(f"{C_BOLD}  PAST SESSIONS{C_RESET}")
        lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
        lines.append(f"  {C_DIM}{'DATE':>8s}  {'TRADES':>6s}  {'W':>3s}  {'L':>3s}  {'WIN%':>5s}  {'PNL':>10s}  {'ROI':>7s}  {'HI':>6s}  {'LO':>6s}{C_RESET}")

        for key in sorted(all_keys, reverse=True)[:7]:
            ps = calc_period_stats(periods[key]) if key in periods else None
            dr = daily_roi.get(key)
            trades_n = ps["trades"] if ps else (dr["trades"] if dr else 0)
            wins_n = ps["wins"] if ps else 0
            losses_n = ps["losses"] if ps else 0
            win_pct = ps["win_pct"] if ps else 0
            pnl_val = ps["pnl"] if ps else (dr["pnl"] if dr else 0)
            # Use wallet-based ROI if available, fall back to trade-log
            roi_val = dr["current_roi"] if dr else (ps["roi"] if ps else 0)
            peak_roi = dr["peak_roi"] if dr else None
            low_roi = dr["low_roi"] if dr else None
            pnl_c = C_GREEN if pnl_val >= 0 else C_RED
            roi_c = C_GREEN if roi_val >= 0 else C_RED
            hi_str = f"{C_GREEN}{peak_roi:>+5.0f}%{C_RESET}" if peak_roi is not None else f"{C_DIM}{'--':>6s}{C_RESET}"
            lo_str = f"{C_RED}{low_roi:>+5.0f}%{C_RESET}" if low_roi is not None else f"{C_DIM}{'--':>6s}{C_RESET}"
            lines.append(
                f"  {key:>8s}  {trades_n:>6d}  {wins_n:>3d}  {losses_n:>3d}"
                f"  {win_pct:>4.0f}%"
                f"  {pnl_c}{pnl_val:>+8.2f}{C_RESET}"
                f"  {roi_c}{roi_val:>+5.1f}%{C_RESET}"
                f"  {hi_str}  {lo_str}"
            )

        all_stats = calc_period_stats(resolved)
        if all_stats:
            all_c = C_GREEN if all_stats["pnl"] >= 0 else C_RED
            lines.append(
                f"  {C_BOLD}{'ALL TIME':>8s}  {all_stats['trades']:>6d}  {all_stats['wins']:>3d}  {all_stats['losses']:>3d}"
                f"  {all_stats['win_pct']:>4.0f}%"
                f"  {all_c}{all_stats['pnl']:>+8.2f}{C_RESET}"
                f"  {all_c}{all_stats['roi']:>+5.1f}%{C_RESET}"
            )

    lines.append("")
    lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
    lines.append(f"{C_BOLD}  TRADE LOG{C_RESET}")
    lines.append(f"{C_CYAN}{'─' * w}{C_RESET}")
    lines.append(f"  {C_DIM}{'#':>3s}  {'TIME':8s}  {'SIDE':4s}  {'SH':>4s}  {'ENTRY':>5s}  {'EXIT':>6s}  {'PNL':>8s}  {'TYPE'}{C_RESET}")

    display_trades = list(reversed(trade_history[-30:]))
    trade_num = len(trade_history)
    last_period = None
    for t in display_trades:
        # Session separator when period changes
        period = get_period_key(t.get("timestamp", ""))
        if last_period is not None and period != last_period:
            lines.append(f"  {C_DIM}· · · {last_period} · · ·{C_RESET}")
        last_period = period
        # Convert stored timestamp to PDT for display
        display_time = t["time"]
        if "timestamp" in t:
            try:
                dt = datetime.fromisoformat(t["timestamp"])
                display_time = dt.astimezone(TZ_PDT).strftime("%H:%M:%S")
            except Exception:
                pass
        is_unresolved = t["exit_type"] == "UNRESOLVED"
        exit_str = "$1.00" if t["exit_type"] == "WIN" else ("???" if is_unresolved else f"{t['exit_price']*100:.0f}c")
        if is_unresolved:
            color = C_YELLOW
            pnl_str = "pending"
        elif t["pnl"] > 0:
            color = C_GREEN
            pnl_str = f"+${t['pnl']:.2f}"
        else:
            color = C_RED
            pnl_str = f"-${abs(t['pnl']):.2f}"
        lines.append(
            f"  {color}{trade_num:>3d}  {display_time:8s}  {t['side']:4s}  "
            f"{t['shares']:>4.0f}  {t['entry_price']*100:>4.0f}c  "
            f"{exit_str:>6s}  {pnl_str:>8s}  {t['exit_type']}{C_RESET}"
        )
        trade_num -= 1

    if not display_trades:
        lines.append(f"  {C_DIM}No trades yet...{C_RESET}")

    lines.append(f"{C_CYAN}{C_BOLD}{'=' * w}{C_RESET}")

    print("\n".join(lines), flush=True)


# ─── Window State ──────────────────────────────────────────────

def reset_window():
    return {
        "window_id": "",
        "state": STATE_SCANNING,
        "market_data": None,
        "entry_side": None,
        "entry_token": None,
        "entry_price": 0.0,
        "entry_order_id": None,
        "my_shares": 0.0,
        "entry_cost": 0.0,
        "entry_time": 0,
        "exited": False,
        "exit_type": None,
        "exit_price": 0.0,
        "exit_pnl": 0.0,
        "prewarmed_token": None,
        "profit_lock_order_id": None,
        "profit_lock_filled": False,
        "time_exit_consec": 0,
    }


ws = reset_window()


# ─── Main Loop ──────────────────────────────────────────────────

def main():
    global ws

    # Init
    setup_logging()
    log(f"S29 Bot {BOT_VERSION['version']} \"{BOT_VERSION['codename']}\" starting...")
    log(f"Instance: {INSTANCE_NAME} | Budget: ${ENTRY_BUDGET} | Dry run: {DRY_RUN}")

    if not DRY_RUN:
        init_clob_client()
    init_telegram()
    load_trade_history()
    resolve_unresolved_on_startup()

    if not DRY_RUN:
        cancel_all_orders()

    # Capture starting balance (persisted so restarts don't reset it)
    global _starting_balance
    if os.path.exists(STARTING_BAL_FILE):
        try:
            _starting_balance = float(open(STARTING_BAL_FILE).read().strip())
            log(f"Loaded starting balance from file: ${_starting_balance:.2f}")
        except Exception:
            _starting_balance = 0.0
    if _starting_balance <= 0:
        if not DRY_RUN:
            _starting_balance = get_usdc_balance()
            log(f"Starting USDC balance: ${_starting_balance:.2f}")
        else:
            _starting_balance = 100.0
        with open(STARTING_BAL_FILE, "w") as f:
            f.write(str(_starting_balance))

    # Load ROI halt state (persists across restarts)
    global _roi_halt_active, _roi_halt_roi, _roi_halt_consec
    if os.path.exists(ROI_HALT_FILE):
        try:
            halt_data = open(ROI_HALT_FILE).read().strip().split(",")
            halt_until = halt_data[0]
            if halt_until > datetime.now(TZ_PDT).isoformat():
                _roi_halt_active = True
                _roi_halt_roi = float(halt_data[1]) if len(halt_data) > 1 else 200.0
                log(f"ROI HALT loaded: +{_roi_halt_roi:.0f}% — paused until next reset")
        except Exception:
            pass

    # Initialize daily reset boundary
    global _day_reset_ts
    _day_reset_ts = get_day_reset_time().isoformat()
    log(f"Day reset boundary: {_day_reset_ts}")

    send_telegram(
        f"<b>[{INSTANCE_NAME}] S29 STARTED</b>\n"
        f"{BOT_VERSION['version']} \"{BOT_VERSION['codename']}\"\n"
        f"Budget: ${ENTRY_BUDGET} | Balance: ${_starting_balance:.2f} | Dry run: {DRY_RUN}"
    )

    last_slug = None
    windows_seen = 0
    windows_entered = 0
    last_books = None

    while True:
        try:
            slug, window_start, ttl = get_current_window()

            # ═══ WINDOW TRANSITION ═══
            if slug != last_slug:
                # Settle previous window
                if last_slug and ws["entry_side"] and not ws["exited"]:
                    resolve_outcome_bg(
                        last_slug, ws["entry_side"], ws["my_shares"],
                        ws["entry_price"], ws["entry_cost"],
                    )
                elif last_slug and ws["exited"]:
                    pass  # Already recorded

                if not DRY_RUN:
                    cancel_all_orders()

                # ═══ DAILY RESET at 9:08am PDT ═══
                new_reset = get_day_reset_time().isoformat()
                if new_reset != _day_reset_ts:
                    _day_reset_ts = new_reset
                    windows_seen = 0
                    windows_entered = 0
                    # Snapshot new starting balance for today
                    _starting_balance = get_usdc_balance()
                    with open(STARTING_BAL_FILE, "w") as f:
                        f.write(str(_starting_balance))
                    # Clear ROI halt and high/low water for new day
                    _roi_halt_active = False
                    _roi_halt_roi = 0.0
                    _roi_halt_consec = 0
                    _roi_high_water = 0.0
                    _roi_low_water = 0.0
                    _roi_hwm_candidate = 0.0
                    _roi_hwm_consec = 0
                    _roi_lwm_candidate = 0.0
                    _roi_lwm_consec = 0
                    if os.path.exists(ROI_HALT_FILE):
                        os.remove(ROI_HALT_FILE)
                    log(f"DAILY RESET: new day starting at ${_starting_balance:.2f}")
                    send_telegram(
                        f"<b>[{INSTANCE_NAME}] DAILY RESET</b>\n"
                        f"New starting balance: ${_starting_balance:.2f}"
                    )

                ws = reset_window()
                ws["window_id"] = slug
                last_slug = slug
                windows_seen += 1
                market_cache.clear()
                log(f"=== NEW WINDOW: {slug} | TTL: {ttl}s ===")
                continue

            # ═══ FETCH DATA ═══
            if not ws["market_data"]:
                ws["market_data"] = get_market_data(slug)
            if not ws["market_data"]:
                render_dashboard(ttl, None, windows_seen, windows_entered)
                time.sleep(1)
                continue

            books = fetch_order_books(ws["market_data"])
            if not books:
                render_dashboard(ttl, last_books, windows_seen, windows_entered)
                time.sleep(0.5)
                continue
            last_books = books

            up_ask = best_ask(books, "Up")
            dn_ask = best_ask(books, "Down")

            # ═══ SCANNING / ALERT / READY ═══
            if ws["state"] in (STATE_SCANNING, STATE_ALERT, STATE_READY) and not ws["exited"]:

                # Determine candidate (trigger at 83c for READY, not 85c)
                candidate_side = None
                candidate_ask = 0
                if up_ask >= READY_ASK_THRESHOLD:
                    candidate_side, candidate_ask = "Up", up_ask
                elif dn_ask >= READY_ASK_THRESHOLD:
                    candidate_side, candidate_ask = "Down", dn_ask

                if candidate_side and ttl >= MIN_TTL_FOR_ENTRY:
                    # ROI halt — don't enter new trades
                    if _roi_halt_active:
                        continue

                    token = ws["market_data"]["up_token"] if candidate_side == "Up" else ws["market_data"]["dn_token"]

                    # ── PRE-WARM at 83c+ ──
                    if ws["prewarmed_token"] != token:
                        prewarm_allowance(token)
                        ws["prewarmed_token"] = token
                        log(f"READY: pre-warmed {candidate_side} @ {candidate_ask*100:.0f}c")

                    # ── ENTRY at 85c-86c only ──
                    if ENTRY_ASK_THRESHOLD <= candidate_ask <= MAX_ENTRY_PRICE:

                        # Anti-double-buy: skip if we already hold shares for this token
                        existing = check_existing_position(token)
                        if existing > 0:
                            log(f"SKIP_ENTRY: already holding {existing:.1f} {candidate_side} shares (restart protection)")
                            ws["entry_side"] = candidate_side
                            ws["entry_token"] = token
                            ws["entry_price"] = candidate_ask
                            ws["my_shares"] = existing
                            ws["entry_cost"] = existing * candidate_ask
                            ws["entry_time"] = time.time()
                            ws["state"] = STATE_ENTERED
                            windows_entered += 1
                            # Re-place profit lock (cancel_all_orders on startup killed it)
                            _pl_token = token
                            _pl_shares = existing
                            def _relock_bg():
                                time.sleep(1)
                                for attempt in range(8):
                                    time.sleep(2)
                                    ok, sell_id = place_limit_sell(_pl_token, PROFIT_LOCK_SELL_PRICE, _pl_shares)
                                    if ok:
                                        ws["profit_lock_order_id"] = sell_id
                                        log(f"PROFIT_LOCK RESTORED: sell {_pl_shares:.0f}sh @ 99c (attempt {attempt+1})")
                                        return
                                    log(f"PROFIT_LOCK restore attempt {attempt+1}/8 failed...")
                                log(f"PROFIT_LOCK: gave up restoring after 8 attempts")
                            threading.Thread(target=_relock_bg, daemon=True).start()
                            continue

                        shares = math.floor(ENTRY_BUDGET / candidate_ask)
                        if shares < 1:
                            shares = 1

                        ws["entry_side"] = candidate_side
                        ws["entry_token"] = token
                        ws["entry_price"] = candidate_ask

                        log(f"ENTRY: {candidate_side} {shares} shares @ {candidate_ask*100:.0f}c")
                        success, order_id, filled = place_fok_buy(token, shares, skip_allowance=True)

                        if success and filled > 0:
                            ws["entry_order_id"] = order_id
                            ws["my_shares"] = confirm_fill(order_id, filled)
                            ws["entry_cost"] = ws["my_shares"] * ws["entry_price"]
                            ws["entry_time"] = time.time()
                            ws["state"] = STATE_ENTERED
                            windows_entered += 1

                            log(f"ENTERED: {candidate_side} {ws['my_shares']:.0f}sh @ {candidate_ask*100:.0f}c | cost=${ws['entry_cost']:.2f}")
                            send_telegram(
                                f"<b>[{INSTANCE_NAME}] S29 ENTRY</b>\n"
                                f"{candidate_side} {ws['my_shares']:.0f}sh @ {candidate_ask*100:.0f}c\n"
                                f"Cost: ${ws['entry_cost']:.2f} | TTL: {ttl:.0f}s"
                            )

                            # ── PROFIT LOCK: sell at 99c in background (needs settlement delay) ──
                            _pl_token = token
                            _pl_shares = filled  # Use actual FOK fill, not inflated confirm_fill
                            def _profit_lock_bg():
                                time.sleep(3)  # Initial delay for on-chain settlement
                                for attempt in range(8):
                                    time.sleep(2)
                                    ok, sell_id = place_limit_sell(_pl_token, PROFIT_LOCK_SELL_PRICE, _pl_shares)
                                    if ok:
                                        ws["profit_lock_order_id"] = sell_id
                                        log(f"PROFIT_LOCK: sell {_pl_shares:.0f}sh @ 99c placed (attempt {attempt+1})")
                                        return
                                    log(f"PROFIT_LOCK attempt {attempt+1}/8 failed, retrying...")
                                log(f"PROFIT_LOCK: gave up after 8 attempts")
                            threading.Thread(target=_profit_lock_bg, daemon=True).start()
                        else:
                            # FOK rejected — DON'T chase. Stay in READY, wait for 85c again.
                            ws["entry_side"] = None
                            ws["entry_token"] = None
                            ws["entry_price"] = 0

                    else:
                        # 83c-84c or >86c — stay in READY mode, don't attempt entry
                        ws["state"] = STATE_READY

                elif max(up_ask, dn_ask) >= ALERT_ASK_THRESHOLD:
                    ws["state"] = STATE_ALERT
                    ws["prewarmed_token"] = None
                else:
                    ws["state"] = STATE_SCANNING
                    ws["prewarmed_token"] = None

            # ═══ ENTERED — CHECK EXITS ═══
            elif ws["state"] == STATE_ENTERED and not ws["exited"]:
                side = ws["entry_side"]
                our_bid = best_bid(books, side)
                our_ask = best_ask(books, side)

                # Per-tick price logging (forensic — see crash trajectories)
                opp_side = "Down" if side == "Up" else "Up"
                opp_bid = best_bid(books, opp_side)
                opp_ask = best_ask(books, opp_side)
                raw_bid = best_bid_raw(books, side)
                log(f"TICK | T-{ttl:.0f}s | {side} bid:{our_bid*100:.0f}c ask:{our_ask*100:.0f}c raw:{raw_bid*100:.0f}c | {opp_side} bid:{opp_bid*100:.0f}c ask:{opp_ask*100:.0f}c")

                # --- Check profit lock fill ---
                if ws["profit_lock_order_id"] and not ws["profit_lock_filled"]:
                    pl_filled, pl_is_done = check_order_filled(ws["profit_lock_order_id"])
                    if pl_is_done:
                        ws["profit_lock_filled"] = True
                        pnl = PROFIT_LOCK_SELL_PRICE * ws["my_shares"] - ws["entry_cost"]
                        ws["exited"] = True
                        ws["exit_type"] = "PROFIT_LOCK"
                        ws["exit_price"] = PROFIT_LOCK_SELL_PRICE
                        ws["exit_pnl"] = pnl
                        record_trade(slug, side, ws["my_shares"], ws["entry_price"],
                                     ws["entry_cost"], "PROFIT_LOCK", PROFIT_LOCK_SELL_PRICE, pnl)
                        log(f"PROFIT_LOCK FILLED: sold {ws['my_shares']:.0f}sh @ 99c | P&L: ${pnl:+.2f}")
                        send_telegram(
                            f"<b>[{INSTANCE_NAME}] PROFIT LOCK</b>\n"
                            f"{side} {ws['my_shares']:.0f}sh sold @ 99c\n"
                            f"P&L: ${pnl:+.2f}"
                        )
                        continue

                # --- Exit: Time exit at T-30s if ask < 70c (3 consecutive ticks) ---
                if ttl <= TIME_EXIT_TTL and our_bid > 0:
                    if our_ask < TIME_EXIT_THRESHOLD:
                        ws["time_exit_consec"] += 1
                        if ws["time_exit_consec"] == 1:
                            log(f"TIME_EXIT_TICK: ask={our_ask*100:.0f}c < {TIME_EXIT_THRESHOLD*100:.0f}c (1/{TIME_EXIT_CONSECUTIVE_REQUIRED})")
                    else:
                        if ws["time_exit_consec"] > 0:
                            log(f"TIME_EXIT_RESET: ask={our_ask*100:.0f}c >= {TIME_EXIT_THRESHOLD*100:.0f}c, reset counter")
                        ws["time_exit_consec"] = 0

                if ws["time_exit_consec"] >= TIME_EXIT_CONSECUTIVE_REQUIRED and our_bid > 0:
                    log(f"TIME EXIT: T-{ttl:.0f}s, ask={our_ask*100:.0f}c < {TIME_EXIT_THRESHOLD*100:.0f}c ({ws['time_exit_consec']}/{TIME_EXIT_CONSECUTIVE_REQUIRED})")
                    # FOK sell FIRST — don't waste time cancelling profit lock
                    ws["state"] = STATE_EXITING
                    success, filled, exit_price = execute_sell(
                        ws["entry_token"], ws["my_shares"], books, side
                    )
                    # Cancel profit lock AFTER (cleanup — shares already sold)
                    if ws["profit_lock_order_id"] and not ws["profit_lock_filled"]:
                        cancel_order(ws["profit_lock_order_id"])
                        ws["profit_lock_order_id"] = None
                    sold_shares = filled if success else 0
                    proceeds = exit_price * sold_shares
                    pnl = proceeds - ws["entry_cost"]
                    ws["exited"] = True
                    ws["exit_type"] = "TIME_EXIT"
                    ws["exit_price"] = exit_price
                    ws["exit_pnl"] = pnl

                    record_trade(slug, side, ws["my_shares"], ws["entry_price"],
                                 ws["entry_cost"], "TIME_EXIT", exit_price, pnl)
                    send_telegram(
                        f"<b>[{INSTANCE_NAME}] TIME EXIT</b>\n"
                        f"{side} {ws['my_shares']:.0f}sh | Exit: {exit_price*100:.0f}c | T-{ttl:.0f}s\n"
                        f"P&L: ${pnl:+.2f}"
                    )

            # ═══ DASHBOARD + SLEEP ═══
            render_dashboard(ttl, books, windows_seen, windows_entered)

            # Adaptive sleep
            if ws["state"] == STATE_READY:
                time.sleep(READY_INTERVAL)
            elif ws["state"] == STATE_ALERT:
                time.sleep(ALERT_INTERVAL)
            elif ws["state"] == STATE_ENTERED and ttl <= 15:
                time.sleep(FINAL_15S_INTERVAL)
            elif ws["state"] == STATE_ENTERED:
                time.sleep(ENTERED_INTERVAL)
            else:
                time.sleep(CRUISE_INTERVAL)

        except KeyboardInterrupt:
            log("Shutting down...")
            send_telegram(f"<b>[{INSTANCE_NAME}] S29 STOPPED</b>")
            break
        except Exception as e:
            log(f"LOOP_ERROR: {e}")
            time.sleep(2)

    if _log_file_handle:
        _log_file_handle.close()


if __name__ == "__main__":
    main()
