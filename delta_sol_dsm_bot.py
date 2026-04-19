# ============================================================
# DELTA EXCHANGE -- SOLANA 1HR DSM BOT (SELF-CONTAINED)
# ============================================================
#
# Data source : OKX -- SOL-USDT 1H candles (free, no auth)
# Trading     : Delta Exchange -- SOLUSD Perpetual (14823)
#
# FLOW (every hour at candle close):
#   1. Fetch SOL-USDT 1H candles from OKX
#   2. Calculate DSM
#   3. If flip detected → place market order on Delta
#
# NO TradingView needed
# NO webhook needed
# NO Pine Script needed
# Completely self-contained
# Runs 24/7
#
# RULES:
#   Green flip : Close SHORT → Open LONG
#   Red flip   : Close LONG  → Open SHORT
#   Capital    : 100% rolling
#   Leverage   : 5x
#   SL         : Flip only
#   Orders     : Market (instant)
#
# ============================================================

import hashlib
import hmac
import json
import logging
import math
import time
from datetime import datetime, timezone

import requests
from delta_rest_client import DeltaRestClient
from flask import Flask, jsonify, request

# ============================================================
# CONFIG -- FILL THESE IN
# ============================================================

DELTA_API_KEY    = "VRZW7VPa0BkTy2yZtrp7AaY3PejGyM"
DELTA_API_SECRET = "Omidq7v5upHUpcI6MhXB2WNmM5HIJdMHiZxfrxYXAhjDlSEM1BnLb4Dwtsgi"
DELTA_BASE_URL   = "https://api.india.delta.exchange"

# Delta trading pair
SOL_SYMBOL       = "SOLUSD"
SOL_PRODUCT_ID   = 14823

# OKX data source
OKX_INSTID       = "SOL-USDT"
OKX_BAR          = "1H"
OKX_CANDLE_URL   = "https://www.okx.com/api/v5/market/candles"

# Trading config
LEVERAGE         = 5
MAX_BALANCE_PCT  = 0.95
LOT_SIZE         = 1        # 1 lot = 1 SOL on Delta

# DSM parameters (same as backtest)
A_LEN            = 2
Y_LEN            = 5
Z_LEN            = 25
WARMUP           = 60       # candles needed for DSM warmup

# Scheduler -- check every hour
CHECK_INTERVAL   = 3600     # seconds

# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("sol_dsm_bot.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# ============================================================
# APP + STATE
# ============================================================

app = Flask(__name__)

# Delta client
delta_client = DeltaRestClient(
    base_url   = DELTA_BASE_URL,
    api_key    = DELTA_API_KEY,
    api_secret = DELTA_API_SECRET,
)

stats = {
    "trade_count"   : 0,
    "total_pnl"     : 0.0,
    "last_signal"   : None,
    "last_check"    : None,
    "last_flip"     : None,
    "last_dsm_state": None,
    "last_trend_age": None,
    "running"       : False,
}

# ============================================================
# OKX CANDLE DATA
# ============================================================

def fetch_okx_candles(limit=200):
    """
    Fetch SOL-USDT 1H candles from OKX.
    No authentication needed.
    Returns list of OHLCV dicts sorted oldest first.
    """
    try:
        params = {
            "instId": OKX_INSTID,
            "bar"   : OKX_BAR,
            "limit" : str(limit),
        }
        resp = requests.get(
            OKX_CANDLE_URL,
            params=params,
            timeout=10
        )
        data = resp.json()

        if data.get("code") != "0":
            log.error(f"OKX error: {data}")
            return None

        candles = data.get("data", [])
        if not candles:
            log.error("No candles from OKX")
            return None

        # OKX format: [ts, open, high, low, close, vol, ...]
        # Sort oldest first (OKX returns newest first)
        result = []
        for c in reversed(candles):
            result.append({
                "ts"    : int(c[0]),
                "open"  : float(c[1]),
                "high"  : float(c[2]),
                "low"   : float(c[3]),
                "close" : float(c[4]),
                "volume": float(c[5]),
            })

        log.info(
            f"OKX: {len(result)} candles | "
            f"Latest close: ${result[-1]['close']:,.4f}"
        )
        return result

    except Exception as e:
        log.error(f"OKX fetch error: {e}")
        return None


# ============================================================
# DSM CALCULATION
# ============================================================

def ema(values, period):
    """Exponential moving average."""
    if len(values) < period:
        return values[:]

    result   = [None] * len(values)
    k        = 2 / (period + 1)
    # Find first non-None starting point
    start    = period - 1
    result[start] = sum(values[:period]) / period

    for i in range(start + 1, len(values)):
        result[i] = values[i] * k + result[i-1] * (1 - k)

    return result


def calculate_dsm(candles):
    """
    Calculate DSM on candle data.
    Same formula as Pine Script and backtest.
    Returns list of DSM results per candle.
    """
    n      = len(candles)
    closes = [c["close"]  for c in candles]
    highs  = [c["high"]   for c in candles]
    lows   = [c["low"]    for c in candles]
    vols   = [c["volume"] for c in candles]

    # Highest close over aLen, lowest close over aLen
    hc = [max(closes[max(0,i-A_LEN+1):i+1]) for i in range(n)]
    lc = [min(closes[max(0,i-A_LEN+1):i+1]) for i in range(n)]

    # mom numerator and denominator
    num_raw = [closes[i] - lc[i] for i in range(n)]
    den_raw = [hc[i]     - lc[i] for i in range(n)]

    # Double EMA
    num_ema1 = ema(num_raw, Y_LEN)
    den_ema1 = ema(den_raw, Y_LEN)

    num_ema1_clean = [v if v is not None else 0 for v in num_ema1]
    den_ema1_clean = [v if v is not None else 0 for v in den_ema1]

    num_ema2 = ema(num_ema1_clean, Z_LEN)
    den_ema2 = ema(den_ema1_clean, Z_LEN)

    # Mom = 100 * top / bot
    mom = []
    for i in range(n):
        t = num_ema2[i]
        b = den_ema2[i]
        if t is None or b is None or b == 0:
            mom.append(0)
        else:
            mom.append(100 * t / b)

    # MomEMA
    mom_ema = ema(mom, Z_LEN)

    # State
    state = []
    for i in range(n):
        m  = mom[i]
        me = mom_ema[i]
        if me is None:
            state.append(0)
        elif m > me:
            state.append(1)
        elif m < me:
            state.append(-1)
        else:
            state.append(0)

    # TrendAge
    trend_age = [0] * n
    for i in range(1, n):
        if state[i] == state[i-1] and state[i] != 0:
            trend_age[i] = trend_age[i-1] + 1
        else:
            trend_age[i] = 0

    return {
        "mom"      : mom,
        "mom_ema"  : mom_ema,
        "state"    : state,
        "trend_age": trend_age,
    }


def detect_flip(dsm):
    """
    Check if latest candle is a flip (trendAge == 0).
    Returns "LONG", "SHORT", or None.
    """
    state     = dsm["state"]
    trend_age = dsm["trend_age"]
    n         = len(state)

    if n < WARMUP:
        log.warning(f"Not enough candles for warmup ({n} < {WARMUP})")
        return None

    latest_state     = state[-1]
    latest_trend_age = trend_age[-1]

    log.info(
        f"DSM | State: {latest_state} | "
        f"TrendAge: {latest_trend_age} | "
        f"Mom: {dsm['mom'][-1]:.2f} | "
        f"MomEMA: {dsm['mom_ema'][-1]:.2f}"
    )

    stats["last_dsm_state"] = latest_state
    stats["last_trend_age"] = latest_trend_age

    if latest_trend_age == 0 and latest_state == 1:
        log.info("GREEN FLIP detected → LONG signal")
        return "LONG"
    elif latest_trend_age == 0 and latest_state == -1:
        log.info("RED FLIP detected → SHORT signal")
        return "SHORT"

    return None


# ============================================================
# DELTA API
# ============================================================

def get_balance():
    """Get available USD balance from Delta."""
    try:
        assets = delta_client.get_assets()
        for asset in assets:
            balance = delta_client.get_balances(asset["id"])
            if balance and asset.get("symbol") in ["USD", "USDT"]:
                bal = float(balance.get("available_balance", 0))
                log.info(f"Balance: ${bal:,.2f}")
                return bal
    except Exception as e:
        log.error(f"Balance error: {e}")
    return None


def get_sol_price():
    """Get SOL last price from Delta."""
    try:
        resp  = requests.get(
            f"{DELTA_BASE_URL}/v2/tickers/{SOL_SYMBOL}",
            timeout=10
        )
        price = float(resp.json().get("result", {}).get("close", 0))
        log.info(f"SOL (Delta): ${price:,.4f}")
        return price
    except Exception as e:
        log.error(f"Price error: {e}")
        return None


def get_actual_position():
    """Read real open position from Delta."""
    try:
        positions = delta_client.get_position(SOL_PRODUCT_ID)
        if not positions:
            return None

        pos  = positions if isinstance(positions, dict) else next(
            (p for p in positions
             if p.get("product_id") == SOL_PRODUCT_ID), None
        )
        if not pos:
            return None

        size = float(pos.get("size", 0))
        if size == 0:
            return None

        direction   = "LONG" if size > 0 else "SHORT"
        entry_price = float(pos.get("entry_price", 0))
        lots        = abs(int(round(size / LOT_SIZE)))

        log.info(
            f"Position: {direction} | "
            f"{lots} lots @ ${entry_price:,.4f}"
        )
        return {
            "direction"  : direction,
            "size"       : abs(size),
            "lots"       : lots,
            "entry_price": entry_price,
        }

    except Exception as e:
        log.error(f"Position error: {e}")
        return None


def calculate_lots(balance, sol_price):
    """Max lots with 5x leverage."""
    if not balance or not sol_price or sol_price == 0:
        return 1
    effective    = balance * LEVERAGE
    cost_per_lot = LOT_SIZE * sol_price
    lots         = math.floor((effective * MAX_BALANCE_PCT) / cost_per_lot)
    lots         = max(1, lots)
    log.info(
        f"Sizing: ${balance:,.2f} × {LEVERAGE}x = "
        f"${effective:,.2f} | Lots: {lots}"
    )
    return lots


def set_leverage_api():
    """Set 5x leverage."""
    try:
        delta_client.set_leverage(
            product_id=SOL_PRODUCT_ID,
            leverage=str(LEVERAGE)
        )
        log.info(f"Leverage: {LEVERAGE}x set")
        return True
    except Exception as e:
        log.error(f"Leverage error: {e}")
        return False


def market_order(side, lots):
    """Place market order. Returns (success, avg_price)."""
    size = lots * LOT_SIZE
    log.info(f"Market {side.upper()} | {lots} lots | {size} SOL")
    try:
        order     = delta_client.place_order(
            product_id    = SOL_PRODUCT_ID,
            size          = size,
            side          = side,
            order_type    = "market_order",
            time_in_force = "ioc",
        )
        if not order:
            return False, None
        avg_price = float(
            order.get("average_fill_price") or
            order.get("limit_price") or 0
        )
        log.info(f"Filled ✓ | Avg: ${avg_price:,.4f}")
        return True, avg_price
    except Exception as e:
        log.error(f"Order error: {e}")
        return False, None


# ============================================================
# CORE FLIP HANDLER
# ============================================================

def handle_flip(signal_direction):
    """
    Execute trade on DSM flip.
    Reads actual position from Delta.
    Handles manual trades correctly.
    """
    log.info(f"{'='*55}")
    log.info(f"EXECUTING FLIP: {signal_direction}")
    log.info(f"{'='*55}")

    stats["last_signal"] = signal_direction
    stats["last_flip"]   = datetime.utcnow().isoformat()

    actual = get_actual_position()

    close_result = {
        "was_open": False,
        "pnl_usdt": 0,
        "pnl_pct" : 0,
    }

    # Close existing position if opposite
    if actual:
        current_dir   = actual["direction"]
        current_lots  = actual["lots"]
        current_entry = actual["entry_price"]

        if current_dir == signal_direction:
            log.warning(f"Already {current_dir} -- skip")
            return {"status": "already_in_direction"}

        close_side         = "sell" if current_dir == "LONG" else "buy"
        filled, exit_price = market_order(close_side, current_lots)

        if not filled:
            return {"status": "close_failed"}

        if current_dir == "LONG":
            pnl_pct  = ((exit_price - current_entry)
                        / current_entry) * 100 * LEVERAGE
            pnl_usdt = ((exit_price - current_entry)
                        * current_lots * LOT_SIZE * LEVERAGE)
        else:
            pnl_pct  = ((current_entry - exit_price)
                        / current_entry) * 100 * LEVERAGE
            pnl_usdt = ((current_entry - exit_price)
                        * current_lots * LOT_SIZE * LEVERAGE)

        pnl_usdt = round(pnl_usdt, 2)
        stats["total_pnl"] += pnl_usdt

        log.info(
            f"CLOSED {current_dir} | "
            f"PnL: {pnl_pct:+.2f}% | ${pnl_usdt:+,.2f}"
        )

        close_result = {
            "was_open"   : True,
            "direction"  : current_dir,
            "entry_price": current_entry,
            "exit_price" : exit_price,
            "pnl_usdt"   : pnl_usdt,
            "pnl_pct"    : round(pnl_pct, 2),
        }

        time.sleep(2)

    # Open new position
    balance = get_balance()
    if not balance:
        return {"status": "balance_error"}

    set_leverage_api()

    sol_price = get_sol_price()
    if not sol_price:
        return {"status": "price_error"}

    lots      = calculate_lots(balance, sol_price)
    open_side = "buy" if signal_direction == "LONG" else "sell"
    filled, entry_price = market_order(open_side, lots)

    if not filled:
        return {"status": "open_failed"}

    stats["trade_count"] += 1
    eff = lots * LOT_SIZE * entry_price * LEVERAGE

    log.info(
        f"OPENED {signal_direction} | "
        f"${entry_price:,.4f} | {lots} SOL | "
        f"{LEVERAGE}x | ${eff:,.2f} effective | "
        f"Trade #{stats['trade_count']}"
    )

    return {
        "status" : "flipped",
        "closed" : close_result,
        "opened" : {
            "direction"  : signal_direction,
            "entry_price": entry_price,
            "lots"       : lots,
            "eff_size"   : round(eff, 2),
        },
    }


# ============================================================
# SCHEDULER -- RUNS EVERY HOUR
# ============================================================

def wait_for_candle_close():
    """
    Wait until the current 1H candle closes.
    Candles close at :00 of every hour.
    Waits until next :00 + 5 seconds buffer.
    """
    now     = datetime.now(timezone.utc)
    minutes = now.minute
    seconds = now.second

    # Seconds until next hour
    wait    = (60 - minutes) * 60 - seconds + 5  # 5 sec buffer

    log.info(
        f"Waiting {wait}s for candle close "
        f"(next hour at :{str(now.hour+1).zfill(2)}:00 UTC)"
    )
    time.sleep(wait)


def run_scheduler():
    """
    Main scheduler loop.
    Runs forever -- checks DSM every hour at candle close.
    """
    import threading

    def scheduler_loop():
        log.info("=" * 55)
        log.info("  SCHEDULER STARTED")
        log.info("  Checking SOL-USDT 1H DSM every hour")
        log.info("=" * 55)

        stats["running"] = True

        while True:
            try:
                # Wait for candle close
                wait_for_candle_close()

                now = datetime.utcnow().isoformat()
                log.info(f"{'='*55}")
                log.info(f"HOURLY CHECK -- {now}")
                log.info(f"{'='*55}")

                stats["last_check"] = now

                # Fetch candles from OKX
                candles = fetch_okx_candles(limit=200)
                if not candles:
                    log.error("Cannot fetch candles -- skipping")
                    continue

                # Calculate DSM
                dsm = calculate_dsm(candles)

                # Detect flip
                signal = detect_flip(dsm)

                if signal:
                    log.info(f"FLIP DETECTED: {signal}")
                    result = handle_flip(signal)
                    log.info(f"Trade result: {result}")
                else:
                    current_state = dsm["state"][-1]
                    trend_age     = dsm["trend_age"][-1]
                    direction     = "LONG" if current_state == 1 \
                                    else "SHORT" if current_state == -1 \
                                    else "FLAT"
                    log.info(
                        f"No flip | "
                        f"State: {direction} | "
                        f"TrendAge: {trend_age} | "
                        f"Holding..."
                    )

            except Exception as e:
                log.error(f"Scheduler error: {e}", exc_info=True)
                time.sleep(60)

    # Run scheduler in background thread
    thread        = threading.Thread(
        target=scheduler_loop, daemon=True)
    thread.start()
    log.info("Scheduler thread started")


# ============================================================
# FLASK ENDPOINTS
# ============================================================

@app.route("/status", methods=["GET"])
def status():
    """Full bot status."""
    actual    = get_actual_position()
    balance   = get_balance()
    sol_price = get_sol_price()

    unrealized = None
    if actual and sol_price:
        entry = actual["entry_price"]
        pct   = (((sol_price - entry) / entry)
                 * (1 if actual["direction"] == "LONG" else -1)
                 * 100 * LEVERAGE)
        unrealized = f"{pct:+.2f}%"

    return jsonify({
        "bot"            : "running",
        "scheduler"      : "active" if stats["running"] else "starting",
        "pair"           : "SOLUSD Perpetual (Delta)",
        "data_source"    : "SOL-USDT 1H (OKX)",
        "timeframe"      : "1HR DSM",
        "position"       : actual["direction"] if actual else None,
        "entry_price"    : actual["entry_price"] if actual else None,
        "lots"           : actual["lots"] if actual else None,
        "unrealized_pnl" : unrealized,
        "realized_pnl"   : f"${stats['total_pnl']:+,.2f}",
        "trade_count"    : stats["trade_count"],
        "last_signal"    : stats["last_signal"],
        "last_check"     : stats["last_check"],
        "last_flip"      : stats["last_flip"],
        "dsm_state"      : stats["last_dsm_state"],
        "trend_age"      : stats["last_trend_age"],
        "balance"        : balance,
        "sol_price"      : sol_price,
        "leverage"       : f"{LEVERAGE}x",
        "capital_mode"   : "100% rolling",
        "sl_type"        : "flip only",
        "time"           : datetime.utcnow().isoformat(),
    })


@app.route("/check", methods=["GET"])
def manual_check():
    """
    Manually trigger a DSM check right now.
    Useful for testing without waiting for next hour.
    """
    log.info("Manual check triggered")
    candles = fetch_okx_candles(limit=200)
    if not candles:
        return jsonify({"status": "error", "message": "Cannot fetch candles"})

    dsm    = calculate_dsm(candles)
    signal = detect_flip(dsm)

    state     = dsm["state"][-1]
    trend_age = dsm["trend_age"][-1]
    direction = "LONG" if state == 1 else "SHORT" if state == -1 else "FLAT"

    return jsonify({
        "status"         : "checked",
        "signal"         : signal,
        "current_state"  : direction,
        "trend_age"      : trend_age,
        "mom"            : round(dsm["mom"][-1], 2),
        "mom_ema"        : round(dsm["mom_ema"][-1], 2),
        "latest_close"   : candles[-1]["close"],
        "candles_fetched": len(candles),
        "action"         : "trade placed" if signal else "holding",
        "time"           : datetime.utcnow().isoformat(),
    })


@app.route("/position", methods=["GET"])
def position():
    """Quick position check."""
    actual = get_actual_position()
    if actual:
        return jsonify({
            "open"       : True,
            "direction"  : actual["direction"],
            "lots"       : actual["lots"],
            "entry_price": actual["entry_price"],
        })
    return jsonify({"open": False})


@app.route("/close", methods=["POST"])
def manual_close():
    """Emergency close."""
    actual = get_actual_position()
    if not actual:
        return jsonify({"status": "no_position"})

    side         = "sell" if actual["direction"] == "LONG" else "buy"
    filled, exit_price = market_order(side, actual["lots"])

    if filled:
        entry = actual["entry_price"]
        pct   = (((exit_price - entry) / entry)
                 * (1 if actual["direction"] == "LONG" else -1)
                 * 100 * LEVERAGE)
        return jsonify({
            "status"   : "closed",
            "direction": actual["direction"],
            "entry"    : entry,
            "exit"     : exit_price,
            "pnl_pct"  : f"{pct:+.2f}%",
        })
    return jsonify({"status": "close_failed"}), 500


@app.route("/myip", methods=["GET"])
def my_ip():
    """Get server outbound IP."""
    try:
        resp = requests.get(
            "https://api.ipify.org?format=json", timeout=5)
        ip   = resp.json().get("ip")
        return jsonify({
            "outbound_ip": ip,
            "instruction": "Whitelist this IP on Delta API key",
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/test", methods=["POST"])
def test_sizing():
    """Test sizing without placing order."""
    data      = request.get_json(force=True)
    price     = float(data.get("price", 86))
    balance   = get_balance() or 1000
    lots      = calculate_lots(balance, price)
    eff       = lots * LOT_SIZE * price * LEVERAGE
    return jsonify({
        "test_mode" : True,
        "balance"   : balance,
        "sol_price" : price,
        "leverage"  : f"{LEVERAGE}x",
        "lots"      : lots,
        "effective" : f"${eff:,.2f}",
        "no_order"  : True,
    })


# ============================================================
# STARTUP
# ============================================================

if __name__ == "__main__":
    log.info("=" * 55)
    log.info("  SOLANA DSM BOT -- SELF-CONTAINED")
    log.info("=" * 55)
    log.info(f"  Data source : OKX SOL-USDT 1H")
    log.info(f"  Trading     : Delta SOLUSD ({SOL_PRODUCT_ID})")
    log.info(f"  Leverage    : {LEVERAGE}x")
    log.info(f"  Capital     : 100% rolling")
    log.info(f"  Orders      : Market (instant)")
    log.info(f"  SL          : Flip only")
    log.info(f"  Scheduler   : Every hour at candle close")
    log.info("=" * 55)

    # Startup checks
    balance   = get_balance()
    sol_price = get_sol_price()
    actual    = get_actual_position()

    if balance:
        log.info(f"  Balance     : ${balance:,.2f}")
    else:
        log.warning("  Balance failed -- check API keys")

    if sol_price:
        log.info(f"  SOL price   : ${sol_price:,.4f}")

    if actual:
        log.info(
            f"  Open pos    : {actual['direction']} | "
            f"{actual['lots']} lots @ ${actual['entry_price']:,.4f}"
        )
    else:
        log.info("  Open pos    : None")

    # Test OKX connection
    log.info("  Testing OKX connection...")
    candles = fetch_okx_candles(limit=5)
    if candles:
        log.info(
            f"  OKX OK      : Latest SOL close "
            f"${candles[-1]['close']:,.4f}"
        )
    else:
        log.warning("  OKX failed  : Check connection")

    # Run initial DSM check
    log.info("  Running initial DSM check...")
    candles = fetch_okx_candles(limit=200)
    if candles:
        dsm    = calculate_dsm(candles)
        state  = dsm["state"][-1]
        age    = dsm["trend_age"][-1]
        direct = "LONG" if state == 1 else \
                 "SHORT" if state == -1 else "FLAT"
        log.info(
            f"  DSM state   : {direct} | "
            f"TrendAge: {age}"
        )
        stats["last_dsm_state"] = state
        stats["last_trend_age"] = age

    log.info("=" * 55)
    log.info("  GET  /status  → Full status + P&L")
    log.info("  GET  /check   → Manual DSM check now")
    log.info("  GET  /position→ Quick position check")
    log.info("  GET  /myip    → Server outbound IP")
    log.info("  POST /close   → Emergency close")
    log.info("  POST /test    → Test sizing")
    log.info("=" * 55)

    # Start scheduler in background
    run_scheduler()

    log.info("  Scheduler running -- checking every hour")
    log.info("  Bot is LIVE -- waiting for SOL DSM flip")
    log.info("=" * 55)

    app.run(host="0.0.0.0", port=5000, debug=False)
