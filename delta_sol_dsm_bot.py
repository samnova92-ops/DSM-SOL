# ============================================================
# DELTA EXCHANGE -- SOLANA 1HR DSM BOT
# ============================================================
#
# Pair      : SOLUSD (Solana Perpetual)
# Timeframe : 1HR DSM flip
# Green flip: Close SHORT → Open LONG
# Red flip  : Close LONG  → Open SHORT
# Orders    : Market (instant fill)
# Capital   : 100% rolling
# Leverage  : 5x
# SL        : Flip only
# Sync      : Reads ACTUAL position from Delta API
#             Manual trades fully supported
#
# ============================================================

import hashlib
import hmac
import json
import logging
import math
import time
from datetime import datetime

import requests
from flask import Flask, jsonify, request

# ============================================================
# CONFIG -- FILL THESE IN
# ============================================================

DELTA_API_KEY    = "YOUR_API_KEY_HERE"
DELTA_API_SECRET = "YOUR_API_SECRET_HERE"
DELTA_BASE_URL   = "https://api.india.delta.exchange"

SOL_SYMBOL       = "SOLUSD"
SOL_PRODUCT_ID   = 0        # ← fill after checking /v2/products

# ── KEY SETTINGS ─────────────────────────────────────────────
LEVERAGE         = 5
MAX_BALANCE_PCT  = 0.95
LOT_SIZE         = 1        # 1 lot = 1 SOL on Delta (verify)
WEBHOOK_SECRET   = "your_secret_here"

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
# APP
# ============================================================

app = Flask(__name__)

stats = {
    "trade_count" : 0,
    "total_pnl"   : 0.0,
    "last_signal" : None,
    "last_action" : None,
}

# ============================================================
# DELTA API CORE
# ============================================================

def _sign(method, path, body, ts):
    msg = method + ts + path + (body or "")
    return hmac.new(
        DELTA_API_SECRET.encode(),
        msg.encode(),
        hashlib.sha256
    ).hexdigest()


def delta_request(method, endpoint, payload=None):
    ts   = str(int(time.time()))
    body = json.dumps(payload) if payload else ""
    sig  = _sign(method.upper(), endpoint, body, ts)

    headers = {
        "api-key"     : DELTA_API_KEY,
        "timestamp"   : ts,
        "signature"   : sig,
        "Content-Type": "application/json",
    }

    url = DELTA_BASE_URL + endpoint

    try:
        if method == "GET":
            r = requests.get(url, headers=headers, timeout=10)
        elif method == "POST":
            r = requests.post(url, headers=headers,
                              data=body, timeout=10)
        elif method == "DELETE":
            r = requests.delete(url, headers=headers,
                                data=body, timeout=10)
        else:
            return None

        r.raise_for_status()
        return r.json()

    except Exception as e:
        log.error(f"API error [{method} {endpoint}]: {e}")
        return None


# ============================================================
# READ ACTUAL POSITION FROM DELTA
# Source of truth -- handles manual trades correctly
# ============================================================

def get_actual_position():
    """
    Read real open SOL position from Delta.
    Returns None if flat, or dict with position details.
    """
    resp = delta_request("GET", "/v2/positions")

    if not resp or not resp.get("success"):
        log.error("Cannot read positions from Delta")
        return None

    for pos in resp.get("result", []):
        if pos.get("product_id") != SOL_PRODUCT_ID:
            continue

        size = float(pos.get("size", 0))
        if size == 0:
            continue

        direction    = "LONG" if size > 0 else "SHORT"
        entry_price  = float(pos.get("entry_price", 0))
        lots         = abs(int(round(size / LOT_SIZE)))

        log.info(
            f"Delta position: {direction} | "
            f"Size: {size} SOL | "
            f"Lots: {lots} | "
            f"Entry: ${entry_price:,.4f}"
        )

        return {
            "direction"  : direction,
            "size"       : abs(size),
            "lots"       : lots,
            "entry_price": entry_price,
        }

    log.info("No open SOL position")
    return None


# ============================================================
# MARKET DATA
# ============================================================

def get_balance():
    """Get available USD balance."""
    resp = delta_request("GET", "/v2/wallet/balances")
    if not resp or not resp.get("success"):
        log.error("Balance fetch failed")
        return None

    for b in resp.get("result", []):
        # SOLUSD margin is in USD
        if b.get("asset_symbol") in ["USD", "USDT"]:
            bal = float(b.get("available_balance", 0))
            log.info(f"Balance: ${bal:,.2f}")
            return bal
    return None


def get_sol_price():
    """Get SOL last price."""
    resp = delta_request("GET", f"/v2/tickers/{SOL_SYMBOL}")
    if not resp or not resp.get("success"):
        log.error("SOL price fetch failed")
        return None

    price = float(resp.get("result", {}).get("close", 0))
    log.info(f"SOL: ${price:,.4f}")
    return price


# ============================================================
# POSITION SIZING
# ============================================================

def calculate_lots(balance, sol_price):
    """
    Max lots with 5x leverage and rolling capital.

    Formula:
      effective    = balance × leverage
      cost_per_lot = lot_size × sol_price
      lots         = floor(effective × 0.95 ÷ cost_per_lot)

    Example:
      Balance  : $1,000
      SOL      : $140
      Leverage : 5x
      Effective: $5,000
      Cost/lot : 1 × $140 = $140
      Lots     : floor(5,000 × 0.95 ÷ 140) = 33 lots
    """
    if not balance or not sol_price or sol_price == 0:
        return 1

    effective    = balance * LEVERAGE
    cost_per_lot = LOT_SIZE * sol_price
    lots         = math.floor((effective * MAX_BALANCE_PCT) / cost_per_lot)
    lots         = max(1, lots)

    log.info(
        f"Sizing: ${balance:,.2f} × {LEVERAGE}x = "
        f"${effective:,.2f} | "
        f"SOL: ${sol_price:.4f} | "
        f"Cost/lot: ${cost_per_lot:.4f} | "
        f"Lots: {lots} SOL"
    )
    return lots


# ============================================================
# ORDER EXECUTION
# ============================================================

def set_leverage_api():
    """Set 5x leverage on Delta for SOLUSD."""
    payload = {
        "product_id": SOL_PRODUCT_ID,
        "leverage"  : str(LEVERAGE),
    }
    resp = delta_request("POST", "/v2/products/leverage", payload)
    if resp and resp.get("success"):
        log.info(f"Leverage: {LEVERAGE}x set for SOLUSD")
        return True
    log.error(f"Leverage set failed: {resp}")
    return False


def market_order(side, lots):
    """
    Market order -- instant fill.
    Returns (success, avg_fill_price)
    """
    size    = lots * LOT_SIZE
    payload = {
        "product_id"   : SOL_PRODUCT_ID,
        "side"         : side,
        "order_type"   : "market_order",
        "size"         : size,
        "time_in_force": "ioc",
    }

    log.info(f"Market {side.upper()} | Lots: {lots} | {size} SOL")

    resp = delta_request("POST", "/v2/orders", payload)

    if not resp or not resp.get("success"):
        log.error(f"Market order failed: {resp}")
        return False, None

    result    = resp.get("result", {})
    avg_price = float(result.get("average_fill_price") or 0)
    order_id  = result.get("id")

    log.info(f"Filled ✓ | ID: {order_id} | Avg: ${avg_price:,.4f}")
    return True, avg_price


# ============================================================
# CORE FLIP HANDLER
# ============================================================

def handle_flip(signal_direction):
    """
    Called on every DSM 1HR flip.

    Always reads ACTUAL position from Delta API.
    Handles manual open/close correctly.

    Scenarios:
      A. Bot LONG → red flip → close LONG → open SHORT
      B. You opened LONG manually → red flip → close → open SHORT
      C. You closed manually → red flip → skip close → open SHORT
      D. No position ever → first flip → open trade
    """
    log.info(f"{'='*55}")
    log.info(f"FLIP: {signal_direction}")
    log.info(f"{'='*55}")

    stats["last_signal"] = signal_direction

    # ── READ ACTUAL POSITION FROM DELTA ───────────────────
    actual = get_actual_position()

    close_result = {
        "was_open"   : False,
        "direction"  : None,
        "entry_price": None,
        "exit_price" : None,
        "lots"       : None,
        "pnl_usdt"   : 0,
        "pnl_pct"    : 0,
    }

    # ── CLOSE IF OPPOSITE POSITION OPEN ───────────────────
    if actual:
        current_dir   = actual["direction"]
        current_lots  = actual["lots"]
        current_entry = actual["entry_price"]

        if current_dir == signal_direction:
            log.warning(
                f"Already {current_dir} -- "
                f"same as signal -- ignoring"
            )
            return {
                "status"  : "already_in_direction",
                "position": current_dir,
                "skipped" : True,
            }

        log.info(
            f"Closing {current_dir} | "
            f"{current_lots} lots @ ${current_entry:,.4f}"
        )

        close_side         = "sell" if current_dir == "LONG" else "buy"
        filled, exit_price = market_order(close_side, current_lots)

        if not filled:
            log.error("CLOSE FAILED -- aborting")
            return {"status": "close_failed"}

        # P&L calculation with 5x leverage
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
            f"Entry: ${current_entry:,.4f} | "
            f"Exit: ${exit_price:,.4f} | "
            f"PnL ({LEVERAGE}x): {pnl_pct:+.2f}% | "
            f"${pnl_usdt:+,.2f}"
        )

        close_result = {
            "was_open"   : True,
            "direction"  : current_dir,
            "entry_price": current_entry,
            "exit_price" : exit_price,
            "lots"       : current_lots,
            "pnl_usdt"   : pnl_usdt,
            "pnl_pct"    : round(pnl_pct, 2),
        }

        # Wait for Delta to update balance
        time.sleep(2)

    else:
        log.info("No open position -- opening fresh")

    # ── GET FRESH ROLLING BALANCE ──────────────────────────
    balance = get_balance()
    if not balance:
        log.error("Cannot get balance")
        return {
            "status"      : "balance_error",
            "close_result": close_result,
        }

    # ── SET LEVERAGE ───────────────────────────────────────
    set_leverage_api()

    # ── OPEN NEW POSITION ──────────────────────────────────
    sol_price = get_sol_price()
    if not sol_price:
        log.error("Cannot get SOL price")
        return {
            "status"      : "price_error",
            "close_result": close_result,
        }

    lots      = calculate_lots(balance, sol_price)
    open_side = "buy" if signal_direction == "LONG" else "sell"

    filled, entry_price = market_order(open_side, lots)

    if not filled:
        log.error("OPEN FAILED")
        return {
            "status"      : "open_failed",
            "close_result": close_result,
        }

    stats["trade_count"] += 1
    eff_size = lots * LOT_SIZE * entry_price * LEVERAGE

    log.info(
        f"OPENED {signal_direction} | "
        f"Price: ${entry_price:,.4f} | "
        f"Lots: {lots} SOL | "
        f"{LEVERAGE}x | "
        f"Effective: ${eff_size:,.2f} | "
        f"Trade #{stats['trade_count']}"
    )

    stats["last_action"] = datetime.utcnow().isoformat()

    return {
        "status"  : "flipped",
        "closed"  : close_result,
        "opened"  : {
            "direction"  : signal_direction,
            "entry_price": entry_price,
            "lots"       : lots,
            "leverage"   : f"{LEVERAGE}x",
            "eff_size"   : round(eff_size, 2),
        },
        "rolling" : {
            "balance"    : balance,
            "total_pnl"  : round(stats["total_pnl"], 2),
            "trade_count": stats["trade_count"],
        },
    }


# ============================================================
# WEBHOOK
# ============================================================

@app.route("/webhook", methods=["POST"])
def webhook():
    """
    TradingView DSM 1HR flip alert.

    Payload:
    {
      "signal" : "LONG" or "SHORT",
      "price"  : 140.50,
      "secret" : "your_secret_here"
    }
    """
    try:
        data   = request.get_json(force=True)
        signal = data.get("signal", "").upper()
        price  = float(data.get("price", 0))

        log.info(f"Webhook: {signal} @ ${price:,.4f}")

        if WEBHOOK_SECRET and data.get("secret") != WEBHOOK_SECRET:
            log.warning("Bad secret -- rejected")
            return jsonify({"status": "unauthorized"}), 401

        if signal not in ["LONG", "SHORT"]:
            return jsonify({"status": "unknown_signal"})

        result = handle_flip(signal)
        log.info(f"Result: {result.get('status')}")
        return jsonify(result)

    except Exception as e:
        log.error(f"Webhook error: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500


# ============================================================
# UTILITY ENDPOINTS
# ============================================================

@app.route("/status", methods=["GET"])
def status():
    """Full status -- reads actual position from Delta."""
    actual    = get_actual_position()
    balance   = get_balance()
    sol_price = get_sol_price()

    unrealized = None
    if actual and sol_price:
        entry = actual["entry_price"]
        if actual["direction"] == "LONG":
            pct = ((sol_price - entry) / entry) * 100 * LEVERAGE
        else:
            pct = ((entry - sol_price) / entry) * 100 * LEVERAGE
        unrealized = f"{pct:+.2f}%"

    return jsonify({
        "bot"            : "running",
        "pair"           : "SOLUSD Perpetual",
        "timeframe"      : "1HR DSM",
        "position"       : actual["direction"] if actual else None,
        "entry_price"    : actual["entry_price"] if actual else None,
        "lots"           : actual["lots"] if actual else None,
        "size_sol"       : actual["size"] if actual else None,
        "unrealized_pnl" : unrealized,
        "realized_pnl"   : f"${stats['total_pnl']:+,.2f}",
        "trade_count"    : stats["trade_count"],
        "last_signal"    : stats["last_signal"],
        "balance"        : balance,
        "sol_price"      : sol_price,
        "leverage"       : f"{LEVERAGE}x",
        "capital_mode"   : "100% rolling",
        "sl_type"        : "flip only",
        "source"         : "Delta API -- manual trades synced",
        "time"           : datetime.utcnow().isoformat(),
    })


@app.route("/position", methods=["GET"])
def position():
    """Quick position check from Delta."""
    actual = get_actual_position()
    if actual:
        return jsonify({
            "open"       : True,
            "direction"  : actual["direction"],
            "lots"       : actual["lots"],
            "entry_price": actual["entry_price"],
            "size_sol"   : actual["size"],
        })
    return jsonify({"open": False, "direction": None})


@app.route("/close", methods=["POST"])
def manual_close():
    """Emergency close -- reads actual position."""
    actual = get_actual_position()
    if not actual:
        return jsonify({"status": "no_position"})

    side         = "sell" if actual["direction"] == "LONG" else "buy"
    filled, exit_price = market_order(side, actual["lots"])

    if filled:
        entry = actual["entry_price"]
        if actual["direction"] == "LONG":
            pnl = ((exit_price - entry) / entry) * 100 * LEVERAGE
        else:
            pnl = ((entry - exit_price) / entry) * 100 * LEVERAGE

        return jsonify({
            "status"   : "closed",
            "direction": actual["direction"],
            "entry"    : entry,
            "exit"     : exit_price,
            "pnl_pct"  : f"{pnl:+.2f}%",
        })

    return jsonify({"status": "close_failed"}), 500


@app.route("/test", methods=["POST"])
def test_sizing():
    """Test lot sizing without placing order."""
    data      = request.get_json(force=True)
    price     = float(data.get("price", 140))
    balance   = get_balance() or 1000
    lots      = calculate_lots(balance, price)
    eff       = lots * LOT_SIZE * price * LEVERAGE

    return jsonify({
        "test_mode"  : True,
        "pair"       : "SOLUSD",
        "balance"    : balance,
        "sol_price"  : price,
        "leverage"   : f"{LEVERAGE}x",
        "lots"       : lots,
        "size_sol"   : lots * LOT_SIZE,
        "effective"  : f"${eff:,.2f}",
        "no_order"   : True,
    })


@app.route("/products", methods=["GET"])
def find_product():
    """
    Helper to find SOLUSD product ID.
    Open browser: https://your-bot.railway.app/products
    Look for SOLUSD product_id and update SOL_PRODUCT_ID in config.
    """
    resp = delta_request("GET", "/v2/products")
    if not resp or not resp.get("success"):
        return jsonify({"error": "Cannot fetch products"})

    sol_products = [
        {
            "id"         : p.get("id"),
            "symbol"     : p.get("symbol"),
            "description": p.get("description"),
            "type"       : p.get("contract_type"),
        }
        for p in resp.get("result", [])
        if "SOL" in str(p.get("symbol", "")).upper()
    ]

    return jsonify({
        "sol_products"     : sol_products,
        "current_setting"  : SOL_PRODUCT_ID,
        "instruction"      : "Find SOLUSD perpetual ID and update SOL_PRODUCT_ID in bot",
    })


# ============================================================
# STARTUP
# ============================================================

if __name__ == "__main__":
    log.info("=" * 55)
    log.info("  DELTA EXCHANGE SOLUSD DSM BOT")
    log.info("=" * 55)
    log.info(f"  Pair        : {SOL_SYMBOL} Perpetual")
    log.info(f"  Timeframe   : 1HR DSM")
    log.info(f"  Leverage    : {LEVERAGE}x")
    log.info(f"  Lot size    : {LOT_SIZE} SOL")
    log.info(f"  Capital     : 100% rolling")
    log.info(f"  Orders      : Market (instant)")
    log.info(f"  SL          : Flip only")
    log.info(f"  Manual sync : YES")
    log.info("=" * 55)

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

    if balance and sol_price:
        lots = calculate_lots(balance, sol_price)
        log.info(f"  Next lots   : {lots} SOL")
        log.info(f"  Eff size    : ${lots*LOT_SIZE*sol_price*LEVERAGE:,.2f}")

    if SOL_PRODUCT_ID == 0:
        log.warning("  SOL_PRODUCT_ID not set!")
        log.warning("  Visit /products endpoint to find correct ID")

    log.info("=" * 55)
    log.info("  POST /webhook   → TradingView alerts")
    log.info("  GET  /status    → Full status + P&L")
    log.info("  GET  /position  → Quick position check")
    log.info("  GET  /products  → Find SOLUSD product ID")
    log.info("  POST /close     → Emergency close")
    log.info("  POST /test      → Test sizing")
    log.info("=" * 55)
    log.info("  Waiting for SOL DSM flip...")
    log.info("=" * 55)
       (before app.run):
@app.route("/myip", methods=["GET"])
def my_ip():
    resp = requests.get("https://api.ipify.org?format=json")
    return jsonify(resp.json())

    app.run(host="0.0.0.0", port=5000, debug=False)
