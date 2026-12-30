"""Groww API integration for NSE option chain and order execution.

Uses the official `growwapi` SDK. Falls back to direct REST calls if SDK unavailable.
Authentication: TOTP token → access_token, or pre-generated access_token stored in profile.
"""

import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

_lock = threading.Lock()
_client = None
_client_token = None  # track which token was used to avoid re-init
_client_created_at = 0  # timestamp of last auth
_CLIENT_TTL = 3600  # re-authenticate every 1 hour (Groww tokens expire)

# Cache
_chain_cache = {}  # {(symbol, expiry): {data, ts}}
_CACHE_TTL = 15  # seconds
# How long a cached chain may still be SERVED (as stale) when a refresh fails,
# instead of returning None and tripping downstream api_failure closes (fix #4).
_CHAIN_STALE_TTL = 180  # seconds
_chain_cache_lock = threading.Lock()   # guards _chain_cache reads/writes (fix #2)

# Per-(symbol, expiry) single-flight locks so concurrent cache-misses wait for
# ONE refresh instead of stampeding the Groww API (fix #1).
_chain_refresh_locks = {}
_chain_refresh_locks_guard = threading.Lock()
# Per-key exponential backoff after failures (fix #3).
_chain_backoff = {}   # cache_key -> {'fail_count': int, 'next_try': ts}
_CHAIN_BACKOFF_BASE = 2.0
_CHAIN_BACKOFF_MAX = 60.0


def _get_chain_refresh_lock(cache_key):
    with _chain_refresh_locks_guard:
        lock = _chain_refresh_locks.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            _chain_refresh_locks[cache_key] = lock
            _chain_backoff[cache_key] = {'fail_count': 0, 'next_try': 0.0}
        return lock

# BSE symbols that need exchange='BSE' instead of 'NSE'
_BSE_SYMBOLS = {'SENSEX', 'BANKEX'}


def _get_exchange(symbol):
    """Return the correct exchange for a symbol."""
    return 'BSE' if symbol in _BSE_SYMBOLS else 'NSE'

# Auth error indicators
_AUTH_ERROR_KEYWORDS = ('authentication failed', 'expired', 'invalid', 'unauthorized', '401')


def _is_auth_error(error):
    """Check if an exception indicates an expired/invalid token."""
    err_str = str(error).lower()
    return any(kw in err_str for kw in _AUTH_ERROR_KEYWORDS)


def _get_client(api_key=None, api_secret=None, force_refresh=False):
    """Get or create GrowwAPI client. Thread-safe singleton per token.

    Re-authenticates automatically when the token TTL expires or when
    force_refresh=True (e.g., after an auth error).

    Auth flows:
    1. TOTP flow: api_key = TOTP JWT token, api_secret = TOTP secret (base32)
       → generates 6-digit OTP, exchanges for access_token
    2. API Key + Secret flow: api_key = API key, api_secret = API secret
       → uses checksum-based auth (requires daily approval on Groww dashboard)
    3. Direct access token: api_key = access_token, api_secret = empty
       → uses token directly (e.g., already exchanged externally)
    """
    global _client, _client_token, _client_created_at
    from config import get_api_key, get_api_secret

    token = api_key or get_api_key()
    secret = api_secret or get_api_secret()

    with _lock:
        # Reuse cached client if token matches, TTL hasn't expired, and no forced refresh
        if _client and _client_token == token and not force_refresh:
            if (time.time() - _client_created_at) < _CLIENT_TTL:
                return _client
            else:
                logger.info("Groww: token TTL expired, re-authenticating...")

        try:
            from growwapi import GrowwAPI
        except ImportError:
            logger.error("growwapi SDK not installed. Run: pip install growwapi")
            raise RuntimeError("growwapi SDK not installed. Run: pip install growwapi")

        access_token = None

        if secret and secret.strip():
            # Determine if secret is a base32 TOTP secret or an API secret
            is_base32 = all(c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567=' for c in secret.strip().upper())
            is_short = len(secret.strip()) <= 64  # TOTP secrets are typically 16-32 chars

            if is_base32 and is_short:
                # TOTP flow: secret is a base32 TOTP secret
                try:
                    import pyotp
                    totp_gen = pyotp.TOTP(secret.strip())
                    totp = totp_gen.now()
                    access_token = GrowwAPI.get_access_token(api_key=token, totp=totp)
                    logger.info("Groww: authenticated via TOTP flow")
                except Exception as e:
                    logger.warning(f"Groww TOTP auth failed ({e})")
            else:
                # API Key + Secret flow (approval-based)
                try:
                    access_token = GrowwAPI.get_access_token(api_key=token, secret=secret.strip())
                    logger.info("Groww: authenticated via API Key + Secret flow")
                except Exception as e:
                    logger.warning(f"Groww API Key+Secret auth failed ({e})")

        if not access_token:
            # Last resort: use token directly as access_token
            logger.info("Groww: using token directly as access_token")
            access_token = token

        _client = GrowwAPI(access_token)
        _client_token = token
        _client_created_at = time.time()
        logger.info("Groww API client initialized")
        return _client


def check_connection(api_key=None, api_secret=None, symbol=None):
    """Verify Groww API connectivity. Returns True if working.
    If symbol is provided, checks LTP for that specific asset first.
    Falls back to NIFTY (NSE) if the symbol-specific check fails.
    """
    try:
        client = _get_client(api_key, api_secret)
        # Try the selected symbol first, then fallback to NIFTY
        symbols_to_try = []
        if symbol:
            symbols_to_try.append(symbol)
        if symbol != 'NIFTY':
            symbols_to_try.append('NIFTY')

        for check_sym in symbols_to_try:
            try:
                exchange = _get_exchange(check_sym)
                exchange_symbol = f'{exchange}_{check_sym}'
                resp = client.get_ltp(
                    segment='CASH',
                    exchange_trading_symbols=exchange_symbol
                )
                if resp and exchange_symbol in resp:
                    logger.info(f"Groww connection OK. {check_sym} LTP: {resp[exchange_symbol]}")
                    return True
            except Exception:
                continue
        return False
    except Exception as e:
        logger.warning(f"Groww connection check failed: {e}")
        return False


def _next_year_expiries(client, exchange, symbol, next_year, today_str, known_future, anchor=None):
    """Expiries falling in `next_year` (YYYY-MM-DD strings). Never raises.

    1) get_expiries(year=next_year), works once Groww allows it.
    2) Otherwise probe get_contracts() for the dates that follow the last expiry of this year
       (`anchor`, which may already be PAST, e.g. on 30 Dec after the 29 Dec expiry; falls back
       to today): every 7 days for 5 weeks (enough to see the next month's last expiry, which
       monthly resolution needs),
       trying the day before when that date has no contracts (holiday shift). Probes are spaced out
       and a rate-limit answer is retried once. A complete result is cached for 30 min, an
       incomplete one (rate limited) for only 1 min so it is retried soon."""
    key = (exchange, symbol, next_year, tuple(known_future), anchor)
    hit = _next_year_cache.get(key)
    if hit and time.time() - hit[0] < hit[2]:
        return hit[1]
    found, complete = [], True
    try:
        resp = client.get_expiries(exchange=exchange, underlying_symbol=symbol, year=next_year)
        found = [e for e in resp.get('expiries', []) if e >= today_str]
    except Exception as e:
        logger.info(f"Groww get_expiries({symbol}, {next_year}) unavailable ({e}); probing contracts")
        # Anchor on the last expiry of this year even if it is already past: with no future
        # expiry left (e.g. 30 Dec) anchoring on future dates probed nothing and returned [].
        last_s = max([*known_future, *([anchor] if anchor else [])], default=None)
        last = datetime.strptime(last_s, '%Y-%m-%d').date() if last_s else \
            datetime.strptime(today_str, '%Y-%m-%d').date()
        stop = False
        for step in range(1, 6):
            base = last + timedelta(days=7 * step)
            for cand in (base, base - timedelta(days=1)):
                if cand.strftime('%Y-%m-%d') < today_str:
                    continue
                r, ok = None, False
                for attempt in range(2):
                    try:
                        time.sleep(0.4)
                        r, ok = client.get_contracts(exchange=exchange, underlying_symbol=symbol,
                                                     expiry_date=cand.strftime('%Y-%m-%d')), True
                        break
                    except Exception as ex:
                        if attempt == 0 and 'rate' in str(ex).lower():
                            time.sleep(2.5)
                            continue
                        logger.warning(f"Groww contracts probe {cand} failed: {ex}")
                        break
                if not ok:
                    complete, stop = False, True
                    break
                if (r or {}).get('contracts'):
                    if cand.strftime('%Y-%m-%d') not in known_future:
                        found.append(cand.strftime('%Y-%m-%d'))
                    break
            if stop:
                break
    _next_year_cache[key] = (time.time(), found, 1800 if complete else 60)
    return found


_next_year_cache = {}


def get_groww_expiries(symbol, year=None, month=None):
    """Get expiry dates for a symbol from Groww API.

    Returns list of expiry dates in DD-MM-YYYY format (matching existing NSE format).
    Auto-retries with fresh authentication if the token has expired.
    """
    exchange = _get_exchange(symbol)
    for attempt in range(2):  # max 1 retry after re-auth
        try:
            client = _get_client(force_refresh=(attempt > 0))
            now = datetime.now(IST)
            y = year or now.year

            # Only pass month if explicitly provided; otherwise fetch all expiries for the year
            kwargs = {'exchange': exchange, 'underlying_symbol': symbol, 'year': y}
            if month:
                kwargs['month'] = month

            resp = client.get_expiries(**kwargs)
            expiries_raw = resp.get('expiries', [])

            # Filter to future expiries only
            today_str = now.strftime('%Y-%m-%d')
            future = [e for e in expiries_raw if e >= today_str]

            # If the year is almost over (e.g. 23 Dec: only 29 Dec left), also look at next year.
            # Groww's get_expiries REJECTS a future year ("Year cannot be in the future"), which
            # used to raise here and make the whole call return [] for the last ~9 days of every
            # year, so recurring Strategy Builder runs found no expiry. Next-year dates are now
            # best-effort: ask Groww first, else probe the contracts API week by week.
            if len(future) < 2 and not year and not month:
                future = sorted(set(future + _next_year_expiries(client, exchange, symbol, y + 1,
                                                                 today_str, future,
                                                                 anchor=max(expiries_raw, default=None))))

            # Convert from YYYY-MM-DD to DD-MM-YYYY (project standard)
            result = []
            for e in sorted(future):
                try:
                    dt = datetime.strptime(e, '%Y-%m-%d')
                    result.append(dt.strftime('%d-%m-%Y'))
                except Exception:
                    continue

            return result
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for get_expiries({symbol}), re-authenticating...")
                continue
            logger.error(f"Groww get_expiries error for {symbol}: {e}")
            return []


def get_groww_chain(symbol, expiry_date):
    """Fetch option chain from Groww API.

    Args:
        symbol: Underlying symbol (NIFTY, BANKNIFTY, SENSEX, etc.)
        expiry_date: Date in DD-MM-YYYY format (project standard)

    Returns:
        (chain, spot, expiry) matching the format of api.nse.get_nse_chain
        chain: list of {strike, call, put} dicts
        spot: underlying LTP
        expiry: expiry date string

    Auto-retries with fresh authentication if the token has expired.

    Resilience (mirrors api/pricing.py):
      - Fresh cache hit (<_CACHE_TTL) returns immediately.
      - On a miss, a SINGLE shared refresh runs per (symbol, expiry) under a lock;
        concurrent callers wait for it instead of stampeding the API (fix #1, #2).
      - After failures, a per-key exponential backoff skips the network (fix #3).
      - If a refresh can't succeed, a recent-but-stale cached chain (<_CHAIN_STALE_TTL)
        is served rather than (None, None, None) so transient outages don't trip
        downstream emergency closes (fix #4).
    """
    cache_key = (symbol, expiry_date)

    # 1) Fresh cache hit — serve immediately (locked read, fix #2).
    now = time.time()
    with _chain_cache_lock:
        cached = _chain_cache.get(cache_key)
        if cached and now - cached['ts'] < _CACHE_TTL:
            return cached['chain'], cached['spot'], cached['expiry']

    # 2) Single-flight: only one thread refreshes a given (symbol, expiry) (fix #1).
    lock = _get_chain_refresh_lock(cache_key)
    with lock:
        # Re-check — another thread may have refreshed while we waited.
        now = time.time()
        with _chain_cache_lock:
            cached = _chain_cache.get(cache_key)
            if cached and now - cached['ts'] < _CACHE_TTL:
                return cached['chain'], cached['spot'], cached['expiry']

        # Respect backoff window — don't hammer a struggling API (fix #3).
        backoff = _chain_backoff[cache_key]
        if now < backoff['next_try']:
            fresh = None  # skip network this cycle
        else:
            fresh = _fetch_and_parse_chain(symbol, expiry_date)

        if fresh is not None:
            chain, spot, expiry = fresh
            with _chain_cache_lock:
                _chain_cache[cache_key] = {'chain': chain, 'spot': spot,
                                           'expiry': expiry, 'ts': time.time()}
            backoff['fail_count'] = 0
            backoff['next_try'] = 0.0
            return chain, spot, expiry

        # Refresh failed (or skipped by backoff). Grow backoff if we actually tried.
        if now >= backoff['next_try']:
            backoff['fail_count'] += 1
            delay = min(_CHAIN_BACKOFF_BASE * (2 ** (backoff['fail_count'] - 1)), _CHAIN_BACKOFF_MAX)
            backoff['next_try'] = time.time() + delay
            logger.warning(f"Groww chain refresh failed for {symbol} {expiry_date} "
                           f"(fail#{backoff['fail_count']}, backoff {delay:.0f}s)")

    # 3) Serve stale cache during an outage rather than None (fix #4).
    now = time.time()
    with _chain_cache_lock:
        cached = _chain_cache.get(cache_key)
    if cached and now - cached['ts'] < _CHAIN_STALE_TTL:
        logger.warning(f"Serving STALE Groww chain for {symbol} {expiry_date} "
                       f"(age {now - cached['ts']:.0f}s) — refresh unavailable")
        return cached['chain'], cached['spot'], cached['expiry']
    return None, None, None


def _fetch_and_parse_chain(symbol, expiry_date):
    """Fetch and parse the Groww option chain for (symbol, expiry_date).
    Returns (chain, spot, expiry) on success, or None on any failure. Keeps the
    original fetch/parse logic (including one re-auth retry on token expiry)."""
    exchange = _get_exchange(symbol)
    for attempt in range(2):  # max 1 retry after re-auth
        try:
            client = _get_client(force_refresh=(attempt > 0))

            # Convert DD-MM-YYYY → YYYY-MM-DD for Groww API
            try:
                exp_dt = datetime.strptime(expiry_date, '%d-%m-%Y')
                groww_expiry = exp_dt.strftime('%Y-%m-%d')
            except Exception:
                logger.error(f"Invalid expiry format: {expiry_date}")
                return None

            resp = client.get_option_chain(
                exchange=exchange,
                underlying=symbol,
                expiry_date=groww_expiry
            )

            if not resp:
                logger.warning(f"Groww: empty option chain response for {symbol} {expiry_date}")
                return None

            spot = resp.get('underlying_ltp', 0)
            strikes_data = resp.get('strikes', {})

            if not strikes_data:
                logger.warning(f"Groww: no strikes for {symbol} expiry {expiry_date}")
                return None

            # Convert to project-standard chain format
            chain = []
            for strike_price, contracts in strikes_data.items():
                row = {'strike': str(strike_price), 'call': None, 'put': None}

                ce = contracts.get('CE')
                if ce:
                    greeks = ce.get('greeks', {})
                    row['call'] = {
                        'symbol': ce.get('trading_symbol', f"{symbol}-CE-{strike_price}-{expiry_date}"),
                        'trading_symbol': ce.get('trading_symbol', ''),
                        'product_id': None,
                        'strike': str(strike_price),
                        'mark_price': ce.get('ltp', 0),
                        'oi': str(int(ce.get('open_interest', 0))),
                        'volume': int(ce.get('volume', 0)),
                        'iv': greeks.get('iv', 0) / 100 if greeks.get('iv', 0) > 1 else greeks.get('iv', 0),
                        'delta': greeks.get('delta', 0),
                        'gamma': greeks.get('gamma', 0),
                        'theta': greeks.get('theta', 0),
                        'vega': greeks.get('vega', 0),
                        'bid': 0,
                        'ask': 0,
                        'bid_size': '0',
                        'ask_size': '0',
                        'change': 0,
                        'pchange': 0,
                    }

                pe = contracts.get('PE')
                if pe:
                    greeks = pe.get('greeks', {})
                    row['put'] = {
                        'symbol': pe.get('trading_symbol', f"{symbol}-PE-{strike_price}-{expiry_date}"),
                        'trading_symbol': pe.get('trading_symbol', ''),
                        'product_id': None,
                        'strike': str(strike_price),
                        'mark_price': pe.get('ltp', 0),
                        'oi': str(int(pe.get('open_interest', 0))),
                        'volume': int(pe.get('volume', 0)),
                        'iv': greeks.get('iv', 0) / 100 if greeks.get('iv', 0) > 1 else greeks.get('iv', 0),
                        'delta': greeks.get('delta', 0),
                        'gamma': greeks.get('gamma', 0),
                        'theta': greeks.get('theta', 0),
                        'vega': greeks.get('vega', 0),
                        'bid': 0,
                        'ask': 0,
                        'bid_size': '0',
                        'ask_size': '0',
                        'change': 0,
                        'pchange': 0,
                    }

                chain.append(row)

            # Sort by strike
            chain.sort(key=lambda r: float(r['strike']))

            return chain, spot, expiry_date

        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for get_option_chain({symbol}), re-authenticating...")
                continue
            logger.error(f"Groww get_option_chain error for {symbol} {expiry_date}: {e}")
            return None

    # Both attempts exhausted (e.g., repeated auth errors) — treat as failure.
    return None

def get_spot_price(symbol):
    """Get current spot/LTP for an underlying symbol."""
    exchange = _get_exchange(symbol)
    exchange_symbol = f'{exchange}_{symbol}'
    for attempt in range(2):
        try:
            client = _get_client(force_refresh=(attempt > 0))
            resp = client.get_ltp(
                segment='CASH',
                exchange_trading_symbols=exchange_symbol
            )
            return resp.get(exchange_symbol, 0)
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for get_spot({symbol}), re-authenticating...")
                continue
            logger.error(f"Groww get_spot error for {symbol}: {e}")
            return None


def get_option_ltp(trading_symbol):
    """Get LTP for a specific FNO trading symbol."""
    for attempt in range(2):
        try:
            client = _get_client(force_refresh=(attempt > 0))
            resp = client.get_ltp(
                segment='FNO',
                exchange_trading_symbols=f'NSE_{trading_symbol}'
            )
            return resp.get(f'NSE_{trading_symbol}', 0)
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for get_option_ltp({trading_symbol}), re-authenticating...")
                continue
            logger.error(f"Groww get_option_ltp error for {trading_symbol}: {e}")
            return None


def get_option_ltps(trading_symbols):
    """Get LTPs for multiple FNO trading symbols. Max 50 per call."""
    for attempt in range(2):
        try:
            client = _get_client(force_refresh=(attempt > 0))
            def _key(ts):
                ex = 'BSE' if any(ts.startswith(b) for b in _BSE_SYMBOLS) else 'NSE'
                return f'{ex}_{ts}'
            keys = tuple(_key(ts) for ts in trading_symbols)
            resp = client.get_ltp(
                segment='FNO',
                exchange_trading_symbols=keys
            )
            # Return {original_symbol: ltp}
            result = {}
            for ts in trading_symbols:
                result[ts] = resp.get(_key(ts), 0)
            return result
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning("Groww token expired for get_option_ltps, re-authenticating...")
                continue
            logger.error(f"Groww get_option_ltps error: {e}")
            return {}


# ── Order Placement ──


def place_order(trading_symbol, quantity, transaction_type, order_type='MARKET',
                product='NRML', price=None, trigger_price=None):
    """Place an order through Groww.

    Args:
        trading_symbol: Exchange trading symbol (e.g., NIFTY25JUL24500CE, SENSEX26JUL78000CE)
        quantity: Number of contracts
        transaction_type: 'BUY' or 'SELL'
        order_type: 'MARKET', 'LIMIT', 'SL', 'SL_M'
        product: 'NRML' (overnight) or 'MIS' (intraday)
        price: Required for LIMIT/SL orders
        trigger_price: Required for SL/SL_M orders

    Returns:
        dict with groww_order_id, order_status, remark
    """
    # Determine exchange from trading symbol — BSE symbols start with SENSEX or BANKEX
    exchange = 'BSE' if any(trading_symbol.startswith(s) for s in _BSE_SYMBOLS) else 'NSE'

    for attempt in range(2):
        try:
            client = _get_client(force_refresh=(attempt > 0))
            kwargs = dict(
                trading_symbol=trading_symbol,
                quantity=quantity,
                validity='DAY',
                exchange=exchange,
                segment='FNO',
                product=product,
                order_type=order_type,
                transaction_type=transaction_type,
            )
            if price is not None:
                kwargs['price'] = price
            if trigger_price is not None:
                kwargs['trigger_price'] = trigger_price

            resp = client.place_order(**kwargs)
            logger.info(f"Groww order placed: {resp}")
            return resp
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for place_order({trading_symbol}), re-authenticating...")
                continue
            logger.error(f"Groww place_order error: {e}")
            return {'error': str(e)}


def cancel_order(groww_order_id):
    """Cancel an open order."""
    try:
        client = _get_client()
        resp = client.cancel_order(
            segment='FNO',
            groww_order_id=groww_order_id
        )
        return resp
    except Exception as e:
        logger.error(f"Groww cancel_order error: {e}")
        return {'error': str(e)}


def get_order_status(groww_order_id):
    """Get status of an order."""
    try:
        client = _get_client()
        resp = client.get_order_status(
            groww_order_id=groww_order_id,
            segment='FNO'
        )
        return resp
    except Exception as e:
        logger.error(f"Groww get_order_status error: {e}")
        return {'error': str(e)}


# Order status buckets (Groww StocksOrderStatus enum).
_FILLED_STATUSES = {'EXECUTED', 'COMPLETED'}
_FAILED_STATUSES = {'REJECTED', 'FAILED', 'CANCELLED'}
# NEW, ACKED, APPROVED, TRIGGER_PENDING, DELIVERY_AWAITED, *_REQUESTED -> still pending


def _extract_status(resp):
    """Pull the order_status string out of a place/status response dict."""
    if not isinstance(resp, dict):
        return None
    return (resp.get('order_status') or resp.get('orderStatus')
            or resp.get('status'))


def confirm_order_filled(groww_order_id, timeout=20, poll_interval=2):
    """Poll Groww until an order reaches a terminal state.

    Returns (filled: bool, status: str). `filled` is True only when the broker
    confirms EXECUTED/COMPLETED. On REJECTED/FAILED/CANCELLED or timeout it
    returns False, so callers must NOT record a position or start monitoring.
    """
    import time as _time
    if not groww_order_id:
        return False, 'no_order_id'
    deadline = _time.time() + timeout
    last_status = 'UNKNOWN'
    while _time.time() < deadline:
        resp = get_order_status(groww_order_id)
        if isinstance(resp, dict) and resp.get('error'):
            last_status = f"error:{resp['error']}"
            _time.sleep(poll_interval)
            continue
        status = _extract_status(resp)
        if status:
            last_status = status
            up = status.upper()
            if up in _FILLED_STATUSES:
                return True, up
            if up in _FAILED_STATUSES:
                return False, up
        _time.sleep(poll_interval)
    return False, f'timeout:{last_status}'


def get_positions():
    """Get open positions from Groww."""
    try:
        client = _get_client()
        resp = client.get_positions()
        return resp
    except Exception as e:
        logger.error(f"Groww get_positions error: {e}")
        return None


def reset_client():
    """Reset the cached client (e.g., after token refresh)."""
    global _client, _client_token, _client_created_at
    with _lock:
        _client = None
        _client_token = None
        _client_created_at = 0


# ── Public instruments master (no auth) — lot sizes / expiries for stock options ──

INSTRUMENTS_URL = 'https://growwapi-assets.groww.in/instruments/instrument.csv'
_INSTRUMENTS_CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  '.nse_cache', 'groww_instruments.csv')
_INSTRUMENTS_MAX_AGE = 12 * 3600
_stock_opts = {'ts': 0, 'by_symbol': {}}
_stock_opts_lock = threading.Lock()


def _load_stock_options():
    """Parse Groww's public instruments CSV into {underlying: {lot_size, contracts}} for
    NSE stock options (CE/PE). Downloaded at most every 12 h and cached on disk."""
    import csv
    import requests
    with _stock_opts_lock:
        if _stock_opts['by_symbol'] and time.time() - _stock_opts['ts'] < _INSTRUMENTS_MAX_AGE:
            return _stock_opts['by_symbol']
        path = _INSTRUMENTS_CACHE
        fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < _INSTRUMENTS_MAX_AGE
        if not fresh:
            try:
                r = requests.get(INSTRUMENTS_URL, timeout=60)
                r.raise_for_status()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, 'wb') as f:
                    f.write(r.content)
            except Exception as e:
                logger.warning(f"Groww instruments download failed: {e}")
                if not os.path.exists(path):
                    return _stock_opts['by_symbol']
        out = {}
        index_names = {'NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'NIFTYNXT50', 'SENSEX', 'BANKEX'}
        with open(path, newline='') as f:
            for row in csv.DictReader(f):
                if (row.get('exchange') != 'NSE' or row.get('segment') != 'FNO'
                        or row.get('instrument_type') not in ('CE', 'PE')):
                    continue
                und = row.get('underlying_symbol') or ''
                if not und or und in index_names:
                    continue
                try:
                    strike = float(row['strike_price'])
                    lot = int(float(row['lot_size']))
                except (TypeError, ValueError, KeyError):
                    continue
                d = out.setdefault(und, {'lot_size': lot, 'contracts': {}})
                d['contracts'][(row['expiry_date'], row['instrument_type'], strike)] = row['trading_symbol']
        _stock_opts.update(ts=time.time(), by_symbol=out)
        logger.info(f"Groww instruments: {len(out)} stock-option underlyings loaded")
        return out


def get_stock_option_meta(symbol):
    """F&O metadata for a stock from Groww's public instruments master.

    Returns {'lot_size': int, 'expiries': ['YYYY-MM-DD', ...] (future, sorted),
             'contracts': {(expiry, 'CE'|'PE', strike): trading_symbol}}
    or None if the stock has no listed options.
    """
    d = _load_stock_options().get(symbol)
    if not d:
        return None
    today = datetime.now(IST).strftime('%Y-%m-%d')
    expiries = sorted({e for e, _, _ in d['contracts'] if e >= today})
    return {'lot_size': d['lot_size'], 'expiries': expiries, 'contracts': d['contracts']}


# ── Index options (NIFTY / BANKNIFTY / SENSEX ...) ──

INDEX_UNDERLYINGS = ('NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'NIFTYNXT50', 'SENSEX', 'BANKEX')
_index_opts = {'ts': 0, 'by_symbol': {}}


def get_index_option_meta(symbol):
    """F&O metadata of an index from Groww's public instruments master.

    Returns {'expiries': ['YYYY-MM-DD', ...] (today and later, sorted),
             'contracts': {(expiry, 'CE'|'PE', strike): (trading_symbol, lot_size)}}
    or None if the index has no listed options. The lot size is per contract (it can differ by expiry)."""
    import csv
    _load_stock_options()                              # refreshes the cached instruments CSV when it is stale
    with _stock_opts_lock:
        if not _index_opts['by_symbol'] or time.time() - _index_opts['ts'] > _INSTRUMENTS_MAX_AGE:
            out = {}
            try:
                with open(_INSTRUMENTS_CACHE, newline='') as f:
                    for row in csv.DictReader(f):
                        und = row.get('underlying_symbol') or ''
                        if (und not in INDEX_UNDERLYINGS or row.get('segment') != 'FNO'
                                or row.get('instrument_type') not in ('CE', 'PE')):
                            continue
                        try:
                            strike = float(row['strike_price'])
                            lot = int(float(row['lot_size']))
                        except (TypeError, ValueError, KeyError):
                            continue
                        d = out.setdefault(und, {})
                        d[(row['expiry_date'], row['instrument_type'], strike)] = (row['trading_symbol'], lot)
            except OSError as e:
                logger.warning(f"Groww instruments file unreadable: {e}")
            if out:
                _index_opts.update(ts=time.time(), by_symbol=out)
    contracts = _index_opts['by_symbol'].get(symbol)
    if not contracts:
        return None
    today = datetime.now(IST).strftime('%Y-%m-%d')
    return {'expiries': sorted({e for e, _, _ in contracts if e >= today}), 'contracts': contracts}


def get_index_ohlc(symbol):
    """Today's {'open', 'high', 'low', 'close'} of an index (close = previous close while the session is on)."""
    exchange = _get_exchange(symbol)
    key = f'{exchange}_{symbol}'
    for attempt in range(2):
        try:
            client = _get_client(force_refresh=(attempt > 0))
            resp = client.get_ohlc(exchange_trading_symbols=(key,), segment='CASH')
            return resp.get(key) or None
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for get_index_ohlc({symbol}), re-authenticating...")
                continue
            logger.error(f"Groww get_index_ohlc error for {symbol}: {e}")
            return None


def get_option_quote(trading_symbol):
    """Quote of one F&O contract, or None on failure:
    {'ltp', 'volume' (traded today), 'last_trade_time' (epoch s), 'bid', 'ask', 'bid_qty', 'ask_qty'}.

    `volume` tells whether the contract actually traded TODAY (the LTP of a contract that did not trade is just
    yesterday's last price). `bid` / `ask` are the best resting prices from the order-book depth (None when that
    side of the book is empty)."""
    exchange = 'BSE' if any(trading_symbol.startswith(b) for b in _BSE_SYMBOLS) else 'NSE'

    def best(levels):
        for lv in levels or []:
            try:
                if float(lv.get('price') or 0) > 0 and float(lv.get('quantity') or 0) > 0:
                    return float(lv['price']), float(lv['quantity'])
            except (TypeError, ValueError, AttributeError):
                continue
        return None, None

    for attempt in range(2):
        try:
            client = _get_client(force_refresh=(attempt > 0))
            q = client.get_quote(exchange=exchange, segment='FNO', trading_symbol=trading_symbol) or {}
            depth = q.get('depth') or {}
            bid, bid_qty = best(depth.get('buy'))
            ask, ask_qty = best(depth.get('sell'))
            return {'ltp': float(q.get('last_price') or 0), 'volume': float(q.get('volume') or 0),
                    'last_trade_time': q.get('last_trade_time'), 'bid': bid, 'ask': ask,
                    'bid_qty': bid_qty, 'ask_qty': ask_qty}
        except Exception as e:
            if attempt == 0 and _is_auth_error(e):
                logger.warning(f"Groww token expired for get_option_quote({trading_symbol}), re-authenticating...")
                continue
            logger.error(f"Groww get_option_quote error for {trading_symbol}: {e}")
            return None


def get_order_detail(groww_order_id):
    """Full order detail: includes filled_quantity, remaining_quantity and average_fill_price."""
    try:
        client = _get_client()
        return client.get_order_detail(groww_order_id=groww_order_id, segment='FNO')
    except Exception as e:
        logger.error(f"Groww get_order_detail error: {e}")
        return {'error': str(e)}
