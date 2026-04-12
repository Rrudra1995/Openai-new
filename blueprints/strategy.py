import atexit
import json
import os
import queue
import re
import threading
import time as time_module
import uuid
from collections import deque
from datetime import datetime, time
from time import time
from types import SimpleNamespace

import pytz
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from database.auth_db import get_api_key_for_tradingview
from database.strategy_db import (
    Strategy,
    StrategySymbolMapping,
    WebhookSignal,
    add_symbol_mapping,
    bulk_add_symbol_mappings,
    clear_strategy_cache,
    create_strategy,
    create_webhook_signal,
    db_session,
    delete_strategy,
    delete_symbol_mapping,
    get_all_strategies,
    get_strategy,
    get_strategy_by_webhook_id,
    get_symbol_mappings,
    get_user_strategies,
    get_webhook_signals,
    toggle_strategy,
    update_strategy_times,
    update_strategy,
)
from database.symbol import enhanced_search_symbols
from limiter import limiter
from extensions import socketio
from utils.logging import get_logger
from utils.session import check_session_validity, is_session_valid

logger = get_logger(__name__)


def log_webhook_validation_error(strategy, webhook_id, data, message, status="error"):
    """Log a webhook validation failure for an existing strategy."""
    if not strategy:
        return

    try:
        create_webhook_signal(
            strategy_id=strategy.id,
            webhook_id=webhook_id,
            symbol=data.get("symbol", "") if isinstance(data, dict) else "",
            action=(data.get("action", "") or "").upper() if isinstance(data, dict) else "",
            position_size=(
                int(data.get("position_size"))
                if isinstance(data, dict) and data.get("position_size") is not None
                else None
            ),
            payload=json.dumps(data or {}),
            status=status,
            error_message=message,
        )
    except Exception as log_error:
        logger.exception(f"Error logging webhook validation failure: {str(log_error)}")


def emit_webhook_signal_event(signal):
    """Emit a websocket event when a webhook signal is logged."""
    try:
        socketio.emit(
            "webhook_signal_event",
            {
                "strategy_id": signal.strategy_id,
                "webhook_id": signal.webhook_id,
                "symbol": signal.symbol,
                "action": signal.action,
                "position_size": signal.position_size,
                "status": signal.status,
            },
        )
    except Exception as e:
        logger.exception(f"Error emitting webhook signal event: {str(e)}")


_original_create_webhook_signal = create_webhook_signal

def create_webhook_signal(*args, **kwargs):
    signal = _original_create_webhook_signal(*args, **kwargs)
    if signal:
        emit_webhook_signal_event(signal)
    return signal

# Rate limiting configuration
WEBHOOK_RATE_LIMIT = os.getenv("WEBHOOK_RATE_LIMIT", "100 per minute")
STRATEGY_RATE_LIMIT = os.getenv("STRATEGY_RATE_LIMIT", "200 per minute")

strategy_bp = Blueprint("strategy_bp", __name__, url_prefix="/strategy")

# Initialize scheduler for time-based controls
scheduler = BackgroundScheduler(
    timezone=pytz.timezone("Asia/Kolkata"),
    job_defaults={"coalesce": True, "misfire_grace_time": 300, "max_instances": 1},
)
scheduler.start()

# Get base URL from environment or default to localhost
BASE_URL = os.getenv("HOST_SERVER", "http://127.0.0.1:5000")

# Valid exchanges
VALID_EXCHANGES = ["NSE", "BSE", "NFO", "CDS", "BFO", "BCD", "MCX", "NCDEX"]

# Product types per exchange
EXCHANGE_PRODUCTS = {
    "NSE": ["MIS", "CNC"],
    "BSE": ["MIS", "CNC"],
    "NFO": ["MIS", "NRML"],
    "CDS": ["MIS", "NRML"],
    "BFO": ["MIS", "NRML"],
    "BCD": ["MIS", "NRML"],
    "MCX": ["MIS", "NRML"],
    "NCDEX": ["MIS", "NRML"],
}

# Default values
DEFAULT_EXCHANGE = "NSE"
DEFAULT_PRODUCT = "MIS"


def normalize_symbol_string(symbol: str) -> str:
    """Normalize webhook symbols for strategy mapping lookups."""
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return ""

    # Remove exchange prefix if present
    if ":" in symbol:
        symbol = symbol.split(":", 1)[1]

    # Remove common suffixes used by Amibroker / Indian exchanges
    for suffix in ["-EQ", "-INDEX", " EQ", " INDEX"]:
        if symbol.endswith(suffix):
            symbol = symbol[: -len(suffix)]
            break

    return symbol.strip()


def find_symbol_mapping(strategy_id: int, webhook_symbol: str):
    """Find a strategy symbol mapping using flexible symbol normalization."""
    mappings = get_symbol_mappings(strategy_id)
    normalized = normalize_symbol_string(webhook_symbol)

    for mapping in mappings:
        if mapping.symbol.strip().upper() == webhook_symbol.strip().upper():
            return mapping

    for mapping in mappings:
        if normalize_symbol_string(mapping.symbol) == normalized:
            return mapping

    return None


def normalize_webhook_exchange(exchange: str) -> str:
    exchange = (exchange or "").strip().upper()
    return exchange if exchange in VALID_EXCHANGES else DEFAULT_EXCHANGE


def normalize_webhook_product(exchange: str, product: str) -> str:
    product = (product or "").strip().upper()
    if product in EXCHANGE_PRODUCTS.get(exchange, []):
        return product
    return DEFAULT_PRODUCT


def parse_webhook_symbol_and_exchange(symbol: str, data: dict):
    symbol = (symbol or "").strip().upper()
    exchange = (data.get("exchange") or "").strip().upper()

    if ":" in symbol:
        parts = symbol.split(":", 1)
        candidate_exchange = parts[0].strip().upper()
        if candidate_exchange in VALID_EXCHANGES:
            exchange = candidate_exchange
            symbol = parts[1].strip().upper()

    exchange = normalize_webhook_exchange(exchange)
    return exchange, symbol


def build_fallback_mapping(data: dict, strategy):
    exchange, symbol = parse_webhook_symbol_and_exchange(data.get("symbol", ""), data)
    symbol = normalize_symbol_string(symbol)
    product = normalize_webhook_product(exchange, data.get("product"))

    quantity = None
    if "quantity" in data and data["quantity"] is not None:
        try:
            quantity = int(float(data["quantity"]))
        except (ValueError, TypeError):
            quantity = None

    if quantity is None and strategy.trading_mode == "BOTH":
        try:
            position_size = float(data.get("position_size", 0))
            quantity = abs(int(position_size)) if position_size != 0 else 0
        except (ValueError, TypeError):
            quantity = None

    # For fallback mapping, we need at least a valid symbol and exchange
    # Quantity can be determined later based on order type
    if not symbol or not exchange:
        return None

    return SimpleNamespace(
        symbol=symbol,
        exchange=exchange,
        product_type=product,
        quantity=quantity,
    )


# Separate queues for different order types
regular_order_queue = queue.Queue()  # For placeorder (up to 10/sec)
smart_order_queue = queue.Queue()  # For placesmartorder (1/sec)

# Order processor state
order_processor_running = False
order_processor_lock = threading.Lock()
_order_processor_thread = None

# Rate limiting state for regular orders
last_regular_orders = deque(maxlen=10)  # Track last 10 regular order timestamps

# In-memory cache for symbols (TTL: 5 minutes)
_symbol_cache = {"data": None, "timestamp": 0, "ttl": 300}


def process_orders():
    """Background task to process orders from both queues with rate limiting"""
    global order_processor_running

    while True:
        try:
            # Process smart orders first (1 per second)
            try:
                smart_order = smart_order_queue.get_nowait()
                if smart_order is None:  # Poison pill
                    break

                try:
                    response = requests.post(
                        f"{BASE_URL}/api/v1/placesmartorder", json=smart_order["payload"]
                    )
                    if response.ok:
                        logger.info(
                            f"Smart order placed for {smart_order['payload']['symbol']} in strategy {smart_order['payload']['strategy']}"
                        )
                    else:
                        logger.error(
                            f"Error placing smart order for {smart_order['payload']['symbol']}: {response.text}"
                        )
                except Exception as e:
                    logger.exception(f"Error placing smart order: {str(e)}")

                # Always wait 1 second after smart order
                time_module.sleep(1)
                continue  # Start next iteration

            except queue.Empty:
                pass  # No smart orders, continue to regular orders

            # Process regular orders (up to 10 per second)
            now = time()

            # Clean up old timestamps
            while last_regular_orders and now - last_regular_orders[0] > 1:
                last_regular_orders.popleft()

            # Process regular orders if under rate limit
            if len(last_regular_orders) < 10:
                try:
                    regular_order = regular_order_queue.get_nowait()
                    if regular_order is None:  # Poison pill
                        break

                    try:
                        response = requests.post(
                            f"{BASE_URL}/api/v1/placeorder", json=regular_order["payload"]
                        )
                        if response.ok:
                            logger.info(
                                f"Regular order placed for {regular_order['payload']['symbol']} in strategy {regular_order['payload']['strategy']}"
                            )
                            last_regular_orders.append(now)
                        else:
                            logger.error(
                                f"Error placing regular order for {regular_order['payload']['symbol']}: {response.text}"
                            )
                    except Exception as e:
                        logger.exception(f"Error placing regular order: {str(e)}")

                except queue.Empty:
                    pass  # No regular orders

            # Small sleep to prevent CPU spinning
            time_module.sleep(0.1)

        except Exception as e:
            logger.exception(f"Error in order processor: {str(e)}")
            time_module.sleep(1)  # Sleep on error to prevent rapid retries


def _shutdown_order_processor():
    """Drain remaining orders before process exit"""
    if _order_processor_thread and _order_processor_thread.is_alive():
        pending = smart_order_queue.qsize() + regular_order_queue.qsize()
        if pending:
            logger.info(f"Shutting down order processor, draining {pending} pending orders...")
        # Only poison the regular queue — smart orders drain first via the loop,
        # then the regular queue processes all remaining orders before hitting the pill
        regular_order_queue.put(None)
        _order_processor_thread.join(timeout=30)


atexit.register(_shutdown_order_processor)


def ensure_order_processor():
    """Ensure the order processor is running"""
    global order_processor_running, _order_processor_thread
    with order_processor_lock:
        if not order_processor_running:
            _order_processor_thread = threading.Thread(target=process_orders, daemon=True)
            _order_processor_thread.start()
            order_processor_running = True


def queue_order(endpoint, payload):
    """Add order to appropriate queue"""
    ensure_order_processor()
    if endpoint == "placesmartorder":
        smart_order_queue.put({"payload": payload})
    else:
        regular_order_queue.put({"payload": payload})


def validate_strategy_times(start_time, end_time, squareoff_time):
    """Validate strategy time settings"""
    try:
        if not all([start_time, end_time, squareoff_time]):
            return False, "All time fields are required"

        # Convert strings to time objects for comparison
        start = datetime.strptime(start_time, "%H:%M").time()
        end = datetime.strptime(end_time, "%H:%M").time()
        squareoff = datetime.strptime(squareoff_time, "%H:%M").time()

        # Market hours validation (9:15 AM to 3:30 PM)
        market_open = datetime.strptime("09:15", "%H:%M").time()
        market_close = datetime.strptime("15:30", "%H:%M").time()

        if start < market_open:
            return False, "Start time cannot be before market open (9:15)"
        if end > market_close:
            return False, "End time cannot be after market close (15:30)"
        if squareoff > market_close:
            return False, "Square off time cannot be after market close (15:30)"
        if start >= end:
            return False, "Start time must be before end time"
        if squareoff < start:
            return False, "Square off time must be after start time"
        if squareoff < end:
            return False, "Square off time must be after end time"

        return True, None

    except ValueError:
        return False, "Invalid time format. Use HH:MM format"


def validate_strategy_name(name):
    """Validate strategy name format"""
    if not name:
        return False, "Strategy name is required"

    # Check length
    if len(name) < 3 or len(name) > 50:
        return False, "Strategy name must be between 3 and 50 characters"

    # Check characters
    if not re.match(r"^[A-Za-z0-9\s\-_]+$", name):
        return (
            False,
            "Strategy name can only contain letters, numbers, spaces, hyphens and underscores",
        )

    return True, None


def schedule_squareoff(strategy_id):
    """Schedule squareoff for intraday strategy"""
    strategy = get_strategy(strategy_id)
    if not strategy or not strategy.is_intraday or not strategy.squareoff_time:
        return

    try:
        hours, minutes = map(int, strategy.squareoff_time.split(":"))
        job_id = f"squareoff_{strategy_id}"

        # Remove existing job if any
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

        # Add new job
        scheduler.add_job(
            squareoff_positions,
            "cron",
            hour=hours,
            minute=minutes,
            args=[strategy_id],
            id=job_id,
            timezone=pytz.timezone("Asia/Kolkata"),
        )
        logger.info(f"Scheduled squareoff for strategy {strategy_id} at {hours}:{minutes}")
    except Exception as e:
        logger.exception(f"Error scheduling squareoff for strategy {strategy_id}: {str(e)}")


def squareoff_positions(strategy_id):
    """Square off all positions for intraday strategy"""
    try:
        strategy = get_strategy(strategy_id)
        if not strategy or not strategy.is_intraday:
            return

        # Get API key for authentication
        api_key = get_api_key_for_tradingview(strategy.user_id)
        if not api_key:
            logger.error(f"No API key found for strategy {strategy_id}")
            return

        # Get all symbol mappings
        mappings = get_symbol_mappings(strategy_id)

        for mapping in mappings:
            # Use placesmartorder with quantity=0 and position_size=0 for squareoff
            payload = {
                "apikey": api_key,
                "symbol": mapping.symbol,
                "exchange": mapping.exchange,
                "product": mapping.product_type,
                "strategy": strategy.name,
                "action": "SELL",  # Direction doesn't matter for closing
                "pricetype": "MARKET",
                "quantity": "0",
                "position_size": "0",  # This will close the position
                "price": "0",
                "trigger_price": "0",
                "disclosed_quantity": "0",
            }

            # Queue the order instead of executing directly
            queue_order("placesmartorder", payload)

    except Exception as e:
        logger.exception(f"Error in squareoff_positions for strategy {strategy_id}: {str(e)}")


@strategy_bp.route("/")
def index():
    """List all strategies"""
    if not is_session_valid():
        return redirect(url_for("auth.login"))

    user_id = session.get("user")
    if not user_id:
        flash("Please login to continue", "error")
        return redirect(url_for("auth.login"))

    try:
        logger.info(f"Fetching strategies for user: {user_id}")
        strategies = get_user_strategies(user_id)
        return render_template("strategy/index.html", strategies=strategies)
    except Exception as e:
        logger.exception(f"Error in index route: {str(e)}")
        flash("Error loading strategies", "error")
        return redirect(url_for("dashboard_bp.index"))


@strategy_bp.route("/new", methods=["GET", "POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def new_strategy():
    """Create new strategy"""
    if request.method == "POST":
        try:
            # Get user_id from session
            user_id = session.get("user")
            if not user_id:
                logger.error("No user_id found in session")
                flash("Session expired. Please login again.", "error")
                return redirect(url_for("auth.login"))

            logger.info(f"Creating strategy for user: {user_id}")

            # Get form data
            platform = request.form.get("platform", "").strip()
            name = request.form.get("name", "").strip()

            # Validate platform
            if not platform:
                flash("Please select a platform", "error")
                return redirect(url_for("strategy_bp.new_strategy"))

            # Create prefixed strategy name
            name = f"{platform}_{name}"

            # Get other form data
            strategy_type = request.form.get("type")
            trading_mode = request.form.get("trading_mode", "LONG")  # Default to LONG
            start_time = request.form.get("start_time")
            end_time = request.form.get("end_time")
            squareoff_time = request.form.get("squareoff_time")

            # Validate strategy name
            if not validate_strategy_name(name):
                flash(
                    "Invalid strategy name. Use only letters, numbers, spaces, hyphens, and underscores",
                    "error",
                )
                return redirect(url_for("strategy_bp.new_strategy"))

            # Validate times for intraday strategy
            is_intraday = strategy_type == "intraday"
            if is_intraday:
                if not validate_strategy_times(start_time, end_time, squareoff_time):
                    flash(
                        "Invalid trading times. End time must be after start time and before square off time",
                        "error",
                    )
                    return redirect(url_for("strategy_bp.new_strategy"))
            else:
                start_time = end_time = squareoff_time = None

            # Generate webhook ID
            webhook_id = str(uuid.uuid4())

            # Create strategy with user ID
            strategy = create_strategy(
                name=name,
                webhook_id=webhook_id,
                user_id=user_id,  # Use username from session
                is_intraday=is_intraday,
                trading_mode=trading_mode,
                start_time=start_time,
                end_time=end_time,
                squareoff_time=squareoff_time,
                platform=platform,
            )

            if strategy:
                flash("Strategy created successfully!", "success")
                if strategy.is_intraday:
                    schedule_squareoff(strategy.id)
                return redirect(url_for("strategy_bp.configure_symbols", strategy_id=strategy.id))
            else:
                flash("Error creating strategy", "error")
                return redirect(url_for("strategy_bp.new_strategy"))

        except Exception as e:
            logger.exception(f"Error creating strategy: {str(e)}")
            flash("Error creating strategy", "error")
            return redirect(url_for("strategy_bp.new_strategy"))

    return render_template("strategy/new_strategy.html")


@strategy_bp.route("/<int:strategy_id>")
def view_strategy(strategy_id):
    """View strategy details"""
    if not is_session_valid():
        return redirect(url_for("auth.login"))

    strategy = get_strategy(strategy_id)
    if not strategy:
        flash("Strategy not found", "error")
        return redirect(url_for("strategy_bp.index"))

    if strategy.user_id != session.get("user"):
        flash("Unauthorized access", "error")
        return redirect(url_for("strategy_bp.index"))

    symbol_mappings = get_symbol_mappings(strategy_id)

    return render_template(
        "strategy/view_strategy.html", strategy=strategy, symbol_mappings=symbol_mappings
    )


@strategy_bp.route("/toggle/<int:strategy_id>", methods=["POST"])
def toggle_strategy_route(strategy_id):
    """Toggle strategy active status"""
    if not is_session_valid():
        return redirect(url_for("auth.login"))

    try:
        strategy = toggle_strategy(strategy_id)
        if strategy:
            if strategy.is_active:
                # Schedule squareoff if being activated
                schedule_squareoff(strategy_id)
                flash("Strategy activated successfully", "success")
            else:
                # Remove squareoff job if being deactivated
                try:
                    scheduler.remove_job(f"squareoff_{strategy_id}")
                except Exception:
                    pass
                flash("Strategy deactivated successfully", "success")

            return redirect(url_for("strategy_bp.view_strategy", strategy_id=strategy_id))
        else:
            flash("Error toggling strategy: Strategy not found", "error")
            return redirect(url_for("strategy_bp.index"))
    except Exception as e:
        flash(f"Error toggling strategy: {str(e)}", "error")
        return redirect(url_for("strategy_bp.index"))


@strategy_bp.route("/<int:strategy_id>/delete", methods=["POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def delete_strategy_route(strategy_id):
    """Delete strategy"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "error": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "error": "Strategy not found"}), 404

    # Check if strategy belongs to user
    if strategy.user_id != user_id:
        return jsonify({"status": "error", "error": "Unauthorized"}), 403

    try:
        # Remove squareoff job if exists
        try:
            scheduler.remove_job(f"squareoff_{strategy_id}")
        except Exception:
            pass

        if delete_strategy(strategy_id):
            return jsonify({"status": "success"})
        else:
            return jsonify({"status": "error", "error": "Failed to delete strategy"}), 500
    except Exception as e:
        logger.exception(f"Error deleting strategy {strategy_id}: {str(e)}")
        return jsonify({"status": "error", "error": str(e)}), 500


@strategy_bp.route("/<int:strategy_id>/configure", methods=["GET", "POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def configure_symbols(strategy_id):
    """Configure symbols for strategy"""
    user_id = session.get("user")
    if not user_id:
        flash("Session expired. Please login again.", "error")
        return redirect(url_for("auth.login"))

    strategy = get_strategy(strategy_id)
    if not strategy:
        abort(404)

    # Check if strategy belongs to user
    if strategy.user_id != user_id:
        abort(403)

    if request.method == "POST":
        try:
            # Get data from either JSON or form
            if request.is_json:
                data = request.get_json()
            else:
                data = request.form.to_dict()

            logger.info(f"Received data: {data}")

            # Handle bulk symbols
            if "symbols" in data:
                symbols_text = data.get("symbols")
                mappings = []

                for line in symbols_text.strip().split("\n"):
                    if not line.strip():
                        continue

                    parts = line.strip().split(",")
                    if len(parts) != 4:
                        raise ValueError(f"Invalid format in line: {line}")

                    symbol, exchange, quantity, product = parts
                    if exchange not in VALID_EXCHANGES:
                        raise ValueError(f"Invalid exchange: {exchange}")

                    mappings.append(
                        {
                            "symbol": symbol.strip(),
                            "exchange": exchange.strip(),
                            "quantity": int(quantity),
                            "product_type": product.strip(),
                        }
                    )

                if mappings:
                    bulk_add_symbol_mappings(strategy_id, mappings)
                    return jsonify({"status": "success"})

            # Handle single symbol
            else:
                symbol = data.get("symbol")
                exchange = data.get("exchange")
                quantity = data.get("quantity")
                product_type = data.get("product_type")

                logger.info(
                    f"Processing single symbol: symbol={symbol}, exchange={exchange}, quantity={quantity}, product_type={product_type}"
                )

                if not all([symbol, exchange, quantity, product_type]):
                    missing = []
                    if not symbol:
                        missing.append("symbol")
                    if not exchange:
                        missing.append("exchange")
                    if not quantity:
                        missing.append("quantity")
                    if not product_type:
                        missing.append("product_type")
                    raise ValueError(f"Missing required fields: {', '.join(missing)}")

                if exchange not in VALID_EXCHANGES:
                    raise ValueError(f"Invalid exchange: {exchange}")

                try:
                    quantity = int(quantity)
                except ValueError:
                    raise ValueError("Quantity must be a valid number")

                if quantity <= 0:
                    raise ValueError("Quantity must be greater than 0")

                mapping = add_symbol_mapping(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    exchange=exchange,
                    quantity=quantity,
                    product_type=product_type,
                )

                if mapping:
                    return jsonify({"status": "success"})
                else:
                    raise ValueError("Failed to add symbol mapping")

        except Exception as e:
            error_msg = str(e)
            logger.exception(f"Error configuring symbols: {error_msg}")
            return jsonify({"status": "error", "error": error_msg}), 400

    symbol_mappings = get_symbol_mappings(strategy_id)
    return render_template(
        "strategy/configure_symbols.html",
        strategy=strategy,
        symbol_mappings=symbol_mappings,
        exchanges=VALID_EXCHANGES,
    )


@strategy_bp.route("/<int:strategy_id>/symbol/<int:mapping_id>/delete", methods=["POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def delete_symbol(strategy_id, mapping_id):
    """Delete symbol mapping"""
    username = session.get("user")
    if not username:
        return jsonify({"status": "error", "error": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy or strategy.user_id != username:
        return jsonify({"status": "error", "error": "Strategy not found"}), 404

    try:
        if delete_symbol_mapping(mapping_id):
            return jsonify({"status": "success"})
        else:
            return jsonify({"status": "error", "error": "Symbol mapping not found"}), 404
    except Exception as e:
        logger.exception(f"Error deleting symbol mapping: {str(e)}")
        return jsonify({"status": "error", "error": str(e)}), 400


@strategy_bp.route("/search")
@check_session_validity
def search_symbols():
    """Search symbols endpoint"""
    query = request.args.get("q", "").strip()
    exchange = request.args.get("exchange")

    if not query:
        return jsonify({"results": []})

    results = enhanced_search_symbols(query, exchange)
    return jsonify(
        {
            "results": [
                {"symbol": result.symbol, "name": result.name, "exchange": result.exchange}
                for result in results
            ]
        }
    )


@strategy_bp.route("/api/symbols")
def api_get_symbols():
    """API: Get available symbols (cached, limited to 500 symbols for performance)"""
    from database.symbol import SymToken
    from flask import request
    
    global _symbol_cache
    current_time = time_module.time()
    
    # Return cached data if still valid
    if _symbol_cache["data"] and (current_time - _symbol_cache["timestamp"]) < _symbol_cache["ttl"]:
        return jsonify(_symbol_cache["data"]), 200
    
    # Get limit from query params (default 500, max 1000)
    limit = min(int(request.args.get('limit', 500)), 1000)
    
    try:
        # Query with LIMIT for performance
        symbols = (SymToken.query
                  .with_entities(SymToken.symbol)
                  .distinct()
                  .order_by(SymToken.symbol)
                  .limit(limit)
                  .all())
        symbol_list = [s[0] for s in symbols]
        
        response_data = {
            "symbols": symbol_list,
            "total": len(symbol_list),
            "limit": limit
        }
        
        # Cache the result
        _symbol_cache["data"] = response_data
        _symbol_cache["timestamp"] = current_time
        
        return jsonify(response_data), 200
    except Exception as e:
        logger.error(f"Error fetching symbols: {str(e)}")
        # Return fallback symbols if database fails
        fallback_symbols = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'SBIN', 'RELIANCE', 
                           'TCS', 'INFY', 'HDFC', 'ICICIBANK', 'AXISBANK']
        fallback_response = {
            "symbols": fallback_symbols,
            "total": len(fallback_symbols),
            "limit": limit,
            "note": "Using fallback symbols due to database error"
        }
        return jsonify(fallback_response), 200


# =============================================================================
# JSON API Endpoints for React Frontend
# =============================================================================


@strategy_bp.route("/api/strategies")
@check_session_validity
def api_get_strategies():
    """API: Get all strategies for current user as JSON"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategies = get_user_strategies(user_id)
    return jsonify(
        {
            "strategies": [
                {
                    "id": s.id,
                    "name": s.name,
                    "webhook_id": s.webhook_id,
                    "is_active": s.is_active,
                    "is_intraday": s.is_intraday,
                    "trading_mode": s.trading_mode,
                    "platform": s.platform,
                    "start_time": s.start_time,
                    "end_time": s.end_time,
                    "squareoff_time": s.squareoff_time,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                    "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                }
                for s in strategies
            ]
        }
    )


@strategy_bp.route("/api/strategy/<int:strategy_id>")
@check_session_validity
def api_get_strategy(strategy_id):
    """API: Get single strategy with mappings as JSON"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "message": "Strategy not found"}), 404

    if strategy.user_id != user_id:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    mappings = get_symbol_mappings(strategy_id)

    return jsonify(
        {
            "strategy": {
                "id": strategy.id,
                "name": strategy.name,
                "webhook_id": strategy.webhook_id,
                "is_active": strategy.is_active,
                "is_intraday": strategy.is_intraday,
                "trading_mode": strategy.trading_mode,
                "platform": strategy.platform,
                "start_time": strategy.start_time,
                "end_time": strategy.end_time,
                "squareoff_time": strategy.squareoff_time,
                "created_at": strategy.created_at.isoformat() if strategy.created_at else None,
                "updated_at": strategy.updated_at.isoformat() if strategy.updated_at else None,
            },
            "mappings": [
                {
                    "id": m.id,
                    "symbol": m.symbol,
                    "exchange": m.exchange,
                    "quantity": m.quantity,
                    "product_type": m.product_type,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in mappings
            ],
        }
    )


@strategy_bp.route("/api/strategy", methods=["POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def api_create_strategy():
    """API: Create new strategy (JSON)"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    try:
        data = request.get_json()
        if not data:
            return jsonify({"status": "error", "message": "No data provided"}), 400

        platform = data.get("platform", "").strip()
        name = data.get("name", "").strip()
        strategy_type = data.get("strategy_type", "intraday")
        trading_mode = data.get("trading_mode", "LONG")
        start_time = data.get("start_time")
        end_time = data.get("end_time")
        squareoff_time = data.get("squareoff_time")

        # Validate platform
        if not platform:
            return jsonify({"status": "error", "message": "Platform is required"}), 400

        # Create prefixed strategy name
        full_name = f"{platform}_{name}"

        # Validate strategy name
        if not validate_strategy_name(full_name):
            return jsonify({"status": "error", "message": "Invalid strategy name"}), 400

        is_intraday = strategy_type == "intraday"

        if is_intraday:
            if not validate_strategy_times(start_time, end_time, squareoff_time):
                return jsonify({"status": "error", "message": "Invalid trading times"}), 400
        else:
            start_time = end_time = squareoff_time = None

        webhook_id = str(uuid.uuid4())

        strategy = create_strategy(
            name=full_name,
            webhook_id=webhook_id,
            user_id=user_id,
            is_intraday=is_intraday,
            trading_mode=trading_mode,
            start_time=start_time,
            end_time=end_time,
            squareoff_time=squareoff_time,
            platform=platform,
        )

        if strategy:
            if is_intraday and squareoff_time:
                schedule_squareoff(strategy.id)

            return jsonify({"status": "success", "data": {"strategy_id": strategy.id}})
        else:
            return jsonify({"status": "error", "message": "Failed to create strategy"}), 500

    except Exception as e:
        logger.exception(f"Error creating strategy via API: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@strategy_bp.route("/api/strategy/<int:strategy_id>", methods=["PUT"])
@check_session_validity
def api_update_strategy(strategy_id):
    """API: Update existing strategy metadata"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "message": "Strategy not found"}), 404

    if strategy.user_id != user_id:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    try:
        data = request.get_json()
        if not data:
            return jsonify({"status": "error", "message": "No data provided"}), 400

        platform = data.get("platform", "").strip()
        name = data.get("name", "").strip()
        strategy_type = data.get("strategy_type", "intraday")
        trading_mode = data.get("trading_mode", "LONG")
        start_time = data.get("start_time")
        end_time = data.get("end_time")
        squareoff_time = data.get("squareoff_time")

        if not platform:
            return jsonify({"status": "error", "message": "Platform is required"}), 400

        full_name = f"{platform}_{name}"

        if not validate_strategy_name(full_name):
            return jsonify({"status": "error", "message": "Invalid strategy name"}), 400

        is_intraday = strategy_type == "intraday"
        if is_intraday:
            if not validate_strategy_times(start_time, end_time, squareoff_time):
                return jsonify({"status": "error", "message": "Invalid trading times"}), 400
        else:
            start_time = end_time = squareoff_time = None

        updated_strategy = update_strategy(
            strategy_id,
            name=full_name,
            platform=platform,
            is_intraday=is_intraday,
            trading_mode=trading_mode,
            start_time=start_time,
            end_time=end_time,
            squareoff_time=squareoff_time,
        )

        if updated_strategy:
            if is_intraday and squareoff_time:
                schedule_squareoff(updated_strategy.id)
            return jsonify({"status": "success", "data": {"strategy_id": updated_strategy.id}})

        return jsonify({"status": "error", "message": "Failed to update strategy"}), 500
    except Exception as e:
        logger.exception(f"Error updating strategy via API: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@strategy_bp.route("/api/strategy/<int:strategy_id>/toggle", methods=["POST"])
@check_session_validity
def api_toggle_strategy(strategy_id):
    """API: Toggle strategy active status (JSON)"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "message": "Strategy not found"}), 404

    if strategy.user_id != user_id:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    try:
        updated_strategy = toggle_strategy(strategy_id)
        if updated_strategy:
            return jsonify({"status": "success", "data": {"is_active": updated_strategy.is_active}})
        else:
            return jsonify({"status": "error", "message": "Failed to toggle strategy"}), 500
    except Exception as e:
        logger.exception(f"Error toggling strategy via API: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@strategy_bp.route("/api/webhook-signals", methods=["GET"])
@check_session_validity
def api_get_webhook_signals():
    """API: Get webhook signals for user's strategies"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    try:
        # Get all user's strategies
        user_strategies = get_user_strategies(user_id)
        strategy_ids = [s.id for s in user_strategies]
        
        if not strategy_ids:
            empty_response = jsonify({"status": "success", "data": {"signals": []}})
            empty_response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            return empty_response
        
        # Get webhook signals for user's strategies
        limit = int(request.args.get('limit', 50))
        signals = get_webhook_signals(limit=limit)
        
        # Filter to only user's strategies
        user_signals = [s for s in signals if s.strategy_id in strategy_ids]
        
        # Convert to dict format
        signals_data = []
        for signal in user_signals:
            signals_data.append({
                "id": signal.id,
                "strategy_id": signal.strategy_id,
                "strategy_name": next((s.name for s in user_strategies if s.id == signal.strategy_id), "Unknown"),
                "webhook_id": signal.webhook_id,
                "symbol": signal.symbol,
                "action": signal.action,
                "position_size": signal.position_size,
                "status": signal.status,
                "error_message": signal.error_message,
                "created_at": signal.created_at.isoformat() if signal.created_at else None,
                "payload": signal.payload
            })
        
        response = jsonify({"status": "success", "data": {"signals": signals_data}})
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return response
    except Exception as e:
        logger.exception(f"Error getting webhook signals: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@strategy_bp.route("/webhook/<webhook_id>", methods=["POST"])
@limiter.limit(WEBHOOK_RATE_LIMIT)
def webhook(webhook_id):
    """Handle webhook from trading platform"""
    try:
        strategy = get_strategy_by_webhook_id(webhook_id)
        if not strategy:
            # Log failed webhook attempt
            create_webhook_signal(
                strategy_id=None,
                webhook_id=webhook_id,
                symbol="",
                action="",
                payload=json.dumps(request.get_json() or {}),
                status="error",
                error_message="Invalid webhook ID"
            )
            return jsonify({"error": "Invalid webhook ID"}), 404

        if not strategy.is_active:
            # Log inactive strategy webhook
            create_webhook_signal(
                strategy_id=strategy.id,
                webhook_id=webhook_id,
                symbol="",
                action="",
                payload=json.dumps(request.get_json() or {}),
                status="rejected",
                error_message="Strategy is inactive"
            )
            return jsonify({"error": "Strategy is inactive"}), 400

        # Parse webhook data early
        data = request.get_json()
        if not data:
            create_webhook_signal(
                strategy_id=strategy.id,
                webhook_id=webhook_id,
                symbol="",
                action="",
                payload="{}",
                status="error",
                error_message="No data received"
            )
            return jsonify({"error": "No data received"}), 400

        action = data["action"].upper()
        position_size = int(data.get("position_size", 0))
        symbol = data.get("symbol", "")

        # Check trading hours for intraday strategies
        if strategy.is_intraday:
            now = datetime.now(pytz.timezone("Asia/Kolkata"))
            current_time = now.strftime("%H:%M")

            is_exit_order = False
            if strategy.trading_mode == "LONG":
                is_exit_order = action == "SELL"
            elif strategy.trading_mode == "SHORT":
                is_exit_order = action == "BUY"
            else:  # BOTH mode
                is_exit_order = position_size == 0

            # For entry orders, check if within entry time window
            if not is_exit_order:
                if strategy.start_time and current_time < strategy.start_time:
                    create_webhook_signal(
                        strategy_id=strategy.id,
                        webhook_id=webhook_id,
                        symbol=symbol,
                        action=action,
                        position_size=position_size,
                        payload=json.dumps(data),
                        status="rejected",
                        error_message="Entry orders not allowed before start time"
                    )
                    return jsonify({"error": "Entry orders not allowed before start time"}), 400

                if strategy.end_time and current_time > strategy.end_time:
                    create_webhook_signal(
                        strategy_id=strategy.id,
                        webhook_id=webhook_id,
                        symbol=symbol,
                        action=action,
                        position_size=position_size,
                        payload=json.dumps(data),
                        status="rejected",
                        error_message="Entry orders not allowed after end time"
                    )
                    return jsonify({"error": "Entry orders not allowed after end time"}), 400

            # For exit orders, check if within exit time window (up to square off time)
            else:
                if strategy.start_time and current_time < strategy.start_time:
                    create_webhook_signal(
                        strategy_id=strategy.id,
                        webhook_id=webhook_id,
                        symbol=symbol,
                        action=action,
                        position_size=position_size,
                        payload=json.dumps(data),
                        status="rejected",
                        error_message="Exit orders not allowed before start time"
                    )
                    return jsonify({"error": "Exit orders not allowed before start time"}), 400

                if strategy.squareoff_time and current_time > strategy.squareoff_time:
                    create_webhook_signal(
                        strategy_id=strategy.id,
                        webhook_id=webhook_id,
                        symbol=symbol,
                        action=action,
                        position_size=position_size,
                        payload=json.dumps(data),
                        status="rejected",
                        error_message="Exit orders not allowed after square off time"
                    )
                    return jsonify({"error": "Exit orders not allowed after square off time"}), 400

            is_exit_order = False
            if strategy.trading_mode == "LONG":
                is_exit_order = action == "SELL"
            elif strategy.trading_mode == "SHORT":
                is_exit_order = action == "BUY"
            else:  # BOTH mode
                is_exit_order = position_size == 0

            # For entry orders, check if within entry time window
            if not is_exit_order:
                if strategy.start_time and current_time < strategy.start_time:
                    return jsonify({"error": "Entry orders not allowed before start time"}), 400

                if strategy.end_time and current_time > strategy.end_time:
                    return jsonify({"error": "Entry orders not allowed after end time"}), 400

            # For exit orders, check if within exit time window (up to square off time)
            else:
                if strategy.start_time and current_time < strategy.start_time:
                    return jsonify({"error": "Exit orders not allowed before start time"}), 400

                if strategy.squareoff_time and current_time > strategy.squareoff_time:
                    return jsonify({"error": "Exit orders not allowed after square off time"}), 400

        # Parse webhook data
        data = request.get_json()
        if not data:
            return jsonify({"error": "No data received"}), 400

        # Validate required fields
        required_fields = ["symbol", "action"]
        if strategy.trading_mode == "BOTH":
            required_fields.append("position_size")

        missing_fields = [field for field in required_fields if field not in data]
        if missing_fields:
            log_webhook_validation_error(
                strategy,
                webhook_id,
                data,
                f"Missing required fields: {', '.join(missing_fields)}",
            )
            return jsonify({"error": f"Missing required fields: {', '.join(missing_fields)}"}), 400

        # Validate action based on trading mode
        action = data["action"].upper()
        position_size = int(data.get("position_size", 0))

        if strategy.trading_mode == "LONG":
            if action not in ["BUY", "SELL"]:
                log_webhook_validation_error(
                    strategy,
                    webhook_id,
                    data,
                    "Invalid action for LONG mode. Use BUY to enter, SELL to exit",
                )
                return jsonify(
                    {"error": "Invalid action for LONG mode. Use BUY to enter, SELL to exit"}
                ), 400
            use_smart_order = action == "SELL"
        elif strategy.trading_mode == "SHORT":
            if action not in ["BUY", "SELL"]:
                log_webhook_validation_error(
                    strategy,
                    webhook_id,
                    data,
                    "Invalid action for SHORT mode. Use SELL to enter, BUY to exit",
                )
                return jsonify(
                    {"error": "Invalid action for SHORT mode. Use SELL to enter, BUY to exit"}
                ), 400
            use_smart_order = action == "BUY"
        else:  # BOTH mode
            if action not in ["BUY", "SELL"]:
                log_webhook_validation_error(
                    strategy,
                    webhook_id,
                    data,
                    "Invalid action. Use BUY or SELL",
                )
                return jsonify({"error": "Invalid action. Use BUY or SELL"}), 400

            # Validate position size based on action
            if action == "BUY" and position_size < 0:
                log_webhook_validation_error(
                    strategy,
                    webhook_id,
                    data,
                    "For BUY orders in BOTH mode, position_size must be >= 0",
                )
                return jsonify(
                    {"error": "For BUY orders in BOTH mode, position_size must be >= 0"}
                ), 400
            if action == "SELL" and position_size > 0:
                log_webhook_validation_error(
                    strategy,
                    webhook_id,
                    data,
                    "For SELL orders in BOTH mode, position_size must be <= 0",
                )
                return jsonify(
                    {"error": "For SELL orders in BOTH mode, position_size must be <= 0"}
                ), 400

            # Smart order logic:
            # - BUY with position_size=0 means exit SHORT position
            # - SELL with position_size=0 means exit LONG position
            use_smart_order = position_size == 0

        # Get symbol mapping, allowing normalized lookup for Amibroker symbols
        mapping = find_symbol_mapping(strategy.id, data["symbol"])
        if not mapping:
            mapping = build_fallback_mapping(data, strategy)
            if not mapping:
                return jsonify(
                    {
                        "error": (
                            "No mapping found for symbol {symbol} and no fallback order data was provided. "
                            "Send exchange/product/quantity or add a symbol mapping for this strategy."
                        ).format(symbol=data.get("symbol", ""))
                    }
                ), 400

        # Get API key from database
        api_key = get_api_key_for_tradingview(strategy.user_id)
        if not api_key:
            logger.error(f"No API key found for user {strategy.user_id}")
            return jsonify({"error": "No API key found"}), 401

        # Prepare order payload
        payload = {
            "apikey": api_key,
            "symbol": mapping.symbol,
            "exchange": mapping.exchange,
            "product": mapping.product_type,
            "strategy": strategy.name,
            "action": action,
            "pricetype": "MARKET",
        }

        # Set quantity based on order type
        if strategy.trading_mode == "BOTH":
            # For BOTH mode, always use placesmartorder with direct position size
            # Set quantity to 0 if position_size is 0 (for exits)
            quantity = "0" if position_size == 0 else str(mapping.quantity)
            payload.update(
                {
                    "quantity": quantity,
                    "position_size": str(
                        position_size
                    ),  # Use position_size directly from webhook data
                    "price": "0",
                    "trigger_price": "0",
                    "disclosed_quantity": "0",
                }
            )
            endpoint = "placesmartorder"
        else:
            # For LONG/SHORT modes, keep existing logic
            if use_smart_order:
                payload.update(
                    {
                        "quantity": "0",
                        "position_size": "0",  # This will close the position
                        "price": "0",
                        "trigger_price": "0",
                        "disclosed_quantity": "0",
                    }
                )
                endpoint = "placesmartorder"
            else:
                # For regular orders, use absolute value of position_size if provided, otherwise use mapping quantity
                # For fallback mappings, use quantity from webhook data if mapping.quantity is None
                if position_size != 0:
                    quantity = abs(position_size)
                elif mapping.quantity is not None:
                    quantity = mapping.quantity
                else:
                    # Fallback: try to get quantity from webhook data
                    quantity = data.get("quantity", 1)  # Default to 1 if not specified
                    try:
                        quantity = int(float(quantity))
                    except (ValueError, TypeError):
                        quantity = 1
                payload.update({"quantity": str(quantity)})
                endpoint = "placeorder"

        # Queue the order
        queue_order(endpoint, payload)
        
        # Log successful webhook signal
        create_webhook_signal(
            strategy_id=strategy.id,
            webhook_id=webhook_id,
            symbol=data["symbol"],
            action=action,
            position_size=position_size,
            payload=json.dumps(data),
            status="success"
        )
        
        return jsonify({"message": f"Order queued successfully for {data['symbol']}"}), 200

    except Exception as e:
        logger.exception(f"Error processing webhook: {str(e)}")
        
        # Try to log error signal if we have strategy info
        try:
            if 'strategy' in locals() and strategy:
                data = request.get_json() or {}
                create_webhook_signal(
                    strategy_id=strategy.id,
                    webhook_id=webhook_id,
                    symbol=data.get("symbol", ""),
                    action=data.get("action", "").upper(),
                    position_size=int(data.get("position_size", 0)) if data.get("position_size") else None,
                    payload=json.dumps(data),
                    status="error",
                    error_message=str(e)
                )
        except Exception as log_error:
            logger.exception(f"Error logging webhook signal: {str(log_error)}")
            
        return jsonify({"error": "Internal server error"}), 500
