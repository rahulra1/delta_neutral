import threading
import queue
import uuid
import os
import sys
import time
import logging
import jwt as pyjwt
from datetime import datetime, timedelta, timezone
import config as default_config
from flask import Flask, request, jsonify, Response, session, g, send_from_directory
from functools import wraps
from auth import check_api_connection
from strategy import DeltaNeutralStrategy
from trade_history import record_start, record_end, get_history
from models import init_db, create_user, verify_user, get_user, update_api_keys, get_profiles, get_profile, create_profile, update_profile, delete_profile, get_user_credits, deduct_credits, add_credits, set_user_plan, get_credit_history, is_admin, set_admin, get_all_users, get_all_plans, CREDIT_COSTS, save_strategy, update_strategy_db, get_live_strategies, delete_strategy_db, get_db, save_pnl_snapshot, get_pnl_snapshots
from strategy.tracker import TrackedStrategy, registry
from api.position_tracker import position_tracker

logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder=None)
_secret = os.environ.get('FLASK_SECRET_KEY')
if not _secret:
    import secrets as _secrets
    _secret = _secrets.token_hex(32)
    logger.warning("⚠ FLASK_SECRET_KEY not set — using random key (sessions won't survive restarts)")
app.secret_key = _secret
JWT_SECRET = _secret

init_db()

# Lock protecting strategies, all_tracked, and active_monitors
_state_lock = threading.Lock()

# {sid: {thread, strategy, log_queue, running, params, user_id}}
strategies = {}

# Unified tracker for all strategies from any source
# {sid: {source, name, status, user_id, pnl, started_at, details, ...}}
all_tracked = {}

# {monitor_id: {monitor, user_id, profile_id}}
active_monitors = {}

# Forward declarations for strategy dicts (fully defined later in their sections)
iv_crush_strategies = {}
call_ratio_strategies = {}
oi_strategies = {}
strangle_strategies = {}
nse_strangle_strategies = {}
portfolio_strangle_strategies = {}
hybrid_strategies = {}
weekly_dn_strategies = {}
ema_spread_strategies = {}
ema_spread_scheduled_strategies = {}
ema_spread_v2_strategies = {}
ema_trend_strategies = {}
dual_momentum_strategies = {}
pivot_st_strategies = {}
nse_dn_strategies = {}
nse_ema_strategies = {}
nse_dual_momentum_strategies = {}
nse_sector_options_strategies = {}
crypto_futures_strategies = {}
_futures_traders = {}

# Resume strategies from DB on startup
def _resume_db_strategies():
    from models import get_db
    from strategy.monitor import StrategyMonitor
    import json as _json
    conn = get_db()
    rows = conn.execute("SELECT * FROM live_strategies WHERE status IN ('running', 'open (no monitor)')").fetchall()
    conn.close()
    for r in rows:
        d = dict(r)
        sid = d['sid']
        legs = _json.loads(d['legs']) if d['legs'] else []
        # Handle double-encoded legs (string inside a string)
        if isinstance(legs, str):
            try:
                legs = _json.loads(legs)
            except (ValueError, TypeError):
                legs = []
        if not isinstance(legs, list):
            legs = []
        details = _json.loads(d['details']) if d['details'] else {}
        if isinstance(details, str):
            try:
                details = _json.loads(details)
            except (ValueError, TypeError):
                details = {}
        user_id = d['user_id']
        source = d['source']
        max_profit = d.get('max_profit', 0) or 0
        max_loss = d.get('max_loss', 0) or 0
        asset = d.get('asset', 'BTC')
        lot_size = d.get('lot_size', 0.001) or 0.001
        profile_id = d.get('profile_id')

        # 1. Restore all_tracked
        all_tracked[sid] = {
            'sid': sid, 'source': source, 'name': d['name'],
            'user_id': user_id, 'status': d['status'],
            'started_at': d['started_at'], 'pnl': d['pnl'] or 0,
            'details': details,
        }

        # 2. Restore position_tracker
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            position_tracker.open(user_id, leg.get('product_id'), leg.get('symbol') or '',
                type=leg.get('type') or '', strike=leg.get('strike') or '',
                side=leg.get('side') or '', size=int(leg.get('size') or 0),
                entry_price=float(leg.get('entry_price') or 0),
                asset=asset, source=source)

        # 3. Futures Signal — resume scanning (doesn't require legs)
        if source == 'Futures Signal':
            from strategy.futures_signal_trader import FuturesSignalTrader
            trader = FuturesSignalTrader(
                signal_key=details.get('signal_key', ''),
                asset=details.get('asset', asset),
                timeframe=details.get('timeframe', '15m'),
                lots=int(details.get('lots', 1)),
                scan_interval=int(details.get('scan_interval', 60)),
                max_trades_per_day=int(details.get('max_trades_per_day', 3)),
                api_key='', api_secret='', broker=details.get('broker'),
                profile_id=profile_id,
            )
            trader.sid = sid
            trader.legs = legs  # restore previously filled legs
            trader.last_signal_time = details.get('last_signal_time', 0) or 0
            trader._pending_signal = details.get('pending_signal')
            trader.trades_today = details.get('trades_today', 0) or 0
            if profile_id:
                try:
                    p = get_profile(int(profile_id), user_id)
                    if p:
                        trader._api_key = p['api_key']
                        trader._api_secret = p['api_secret']
                        trader._broker = p.get('broker')
                except Exception:
                    pass
            trader.start()
            _futures_traders[sid] = {'trader': trader, 'user_id': user_id}
            logger.info(f"[resume] Resumed Futures Signal {sid} — {d['name']}")
            continue

        if not legs:
            # Daily-recurring strategies don't need legs to resume — they open trades on schedule
            if source not in ('EMA Spread', 'EMA Spread Scheduled', 'EMA Spread V2', 'EMA Trend', 'Dual Momentum', 'OI Strategy', 'Daily Strangle', 'Weekly DN',
                              'Portfolio Strangle', 'Hybrid Switch', 'Pivot SuperTrend',
                              'NSE Strangle', 'NSE Delta Neutral', 'NSE EMA Spread', 'NSE Dual Momentum',
                              'NSE Sector Options', 'Crypto Scanner Futures', 'Strategy Builder (Recurring)'):
                continue

        # Skip strategies where all legs have no product_id (invalid/empty data)
        valid_legs = [l for l in legs if l.get('product_id')]
        if not valid_legs and source not in ('EMA Spread', 'EMA Spread Scheduled', 'EMA Spread V2', 'EMA Trend', 'Dual Momentum', 'OI Strategy', 'Daily Strangle',
                                              'Weekly DN', 'Portfolio Strangle', 'Hybrid Switch',
                                              'Pivot SuperTrend', 'NSE Strangle',
                                              'NSE Delta Neutral', 'NSE EMA Spread', 'NSE Dual Momentum',
                                              'NSE Sector Options', 'Crypto Scanner Futures', 'Strategy Builder (Recurring)'):
            logger.warning(f"[resume] Skipping {sid} — no valid legs (missing product_id)")
            all_tracked[sid]['status'] = 'closed'
            try:
                update_strategy_db(sid, status='closed', exit_reason='invalid_legs')
            except Exception:
                pass
            continue

        _lsl = float((details or {}).get('leg_sl_pct') or 0) if isinstance(details, dict) else 0
        _ltp = float((details or {}).get('leg_tp_pct') or 0) if isinstance(details, dict) else 0
        _leg_lim = _lsl > 0 or _ltp > 0 or any(
            float(l.get('sl_pct') or 0) > 0 or float(l.get('tp_pct') or 0) > 0 for l in legs)
        if source in ('Option Chain', 'Strategy Builder') and (max_profit > 0 or max_loss > 0 or _leg_lim
                                                                or (details or {}).get('square_off_at')):
            # NSE/BSE Strategy Builder legs are Groww trading symbols: price/close via Groww.
            _gw = source == 'Strategy Builder' and asset not in ('BTC', 'ETH')
            _sq = None
            if isinstance(details, dict) and details.get('square_off_at'):
                try:
                    _sq = datetime.fromisoformat(details['square_off_at'])
                except (ValueError, TypeError):
                    _sq = None
            if _sq is not None and datetime.now(_sq.tzinfo).date() > _sq.date():
                # Intraday (MIS) from an earlier session: the broker has already squared it off.
                # Do NOT resume: a closing order now would open a fresh position.
                logger.warning(f"[resume] {sid} — intraday position from {_sq.date()} not resumed "
                               f"(broker auto square-off)")
                all_tracked[sid]['status'] = 'closed'
                for _l in legs:
                    if isinstance(_l, dict) and _l.get('product_id'):
                        position_tracker.close(user_id, _l['product_id'])
                try:
                    update_strategy_db(sid, status='closed', exit_reason='intraday_expired')
                except Exception:
                    pass
                continue
            mon = StrategyMonitor(
                legs=legs, max_profit=max_profit, max_loss=max_loss,
                asset=asset, lot_size=lot_size, broker='groww' if _gw else None,
                leg_sl_pct=_lsl, leg_tp_pct=_ltp,
                realized_pnl=float((details or {}).get('realized_pnl') or 0) if isinstance(details, dict) else 0,
                on_leg_closed=_make_leg_closed_cb(sid), square_off_at=_sq,
            )
            mon.current_pnl = d['pnl'] or 0
            mon.user_id = user_id
            mon.sid = sid
            mon.profile_id = profile_id
            active_monitors[sid] = {'monitor': mon, 'user_id': user_id, 'profile_id': profile_id}
            mon.on_complete = lambda pnl, reason, s=sid: (update_tracked(s, status='completed', pnl=round(pnl, 2)), record_end(s, pnl, 0))
            mon._log("🔄 Resumed after restart")
            mon.start()
            logger.info(f"[resume] Resumed monitor {sid} — {d['name']}")
        # 4. Restore AlgoX DN with full DeltaNeutralStrategy (adjustments enabled)
        elif source == 'AlgoX DN':
            call_leg = next((l for l in legs if l.get('type') == 'call'), None)
            put_leg = next((l for l in legs if l.get('type') == 'put'), None)
            if not call_leg or not put_leg:
                # Can't restore without both legs — fall back to monitor-only
                strat = TrackedStrategy(
                    sid=sid, source=source, name=d['name'],
                    user_id=user_id, legs=legs, asset=asset,
                    lot_size=lot_size, max_profit=max_profit, max_loss=max_loss,
                    profile_id=profile_id, interval=d.get('interval', 10),
                    details=details,
                )
                strat.started_at = d['started_at']
                strat.current_pnl = d['pnl'] or 0
                registry.register(strat)
                strat.start_monitoring()
                logger.info(f"[resume] Resumed DN {sid} as monitor-only (incomplete legs)")
                continue

            # Launch full DN strategy in a background thread (same as /start)
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False,
                     'params': details, 'user_id': user_id, 'profile_id': profile_id}
            strategies[sid] = entry

            def _resume_dn(sid=sid, entry=entry, details=details, call_leg=call_leg,
                           put_leg=put_leg, asset=asset, lot_size=lot_size,
                           profile_id=profile_id, user_id=user_id, d=d):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] DN {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] DN {sid} — setup failed after 5 attempts")
                    return
                try:
                    s = DeltaNeutralStrategy(
                        asset=details.get('asset', asset),
                        expiry_date=details.get('expiry_date', ''),
                        target_delta=float(details.get('target_delta', 0.20)),
                        delta_tolerance=float(details.get('delta_tolerance', 0.05)),
                        lot_size=int(details.get('lot_size', lot_size)),
                        premium_threshold=float(details.get('premium_threshold', 40)) / 100,
                        target_pnl=float(details.get('target_pnl', 25)),
                        max_adjustments=int(details.get('max_adjustments', 5)),
                        monitoring_interval=int(details.get('monitoring_interval', 5)),
                    )
                    # Restore positions from DB legs (skip order placement)
                    s.call_position = {'product_id': call_leg['product_id'],
                                       'symbol': call_leg['symbol'],
                                       'strike_price': call_leg.get('strike', ''),
                                       'mark_price': call_leg['entry_price']}
                    s.put_position = {'product_id': put_leg['product_id'],
                                      'symbol': put_leg['symbol'],
                                      'strike_price': put_leg.get('strike', ''),
                                      'mark_price': put_leg['entry_price']}
                    s.call_entry_price = call_leg['entry_price']
                    s.put_entry_price = put_leg['entry_price']
                    s.call_actual_entry_price = call_leg['entry_price']
                    s.put_actual_entry_price = put_leg['entry_price']
                    s.adjustment_count = d.get('adjustment_count', 0) or 0
                    s.cumulative_realized_pnl = d.get('pnl', 0) or 0

                    entry['strategy'] = s
                    entry['running'] = True

                    # Start WebSocket for live prices + adjustment triggers
                    s.ws_manager.start()
                    import time as _t; _t.sleep(2)
                    symbols = [s.call_position['symbol'], s.put_position['symbol']]
                    s.ws_manager.subscribe(symbols)

                    _save_dn_legs(sid, s)
                    _orig_adjust = s.adjust_position
                    def _hooked_adjust(*a, **kw):
                        _orig_adjust(*a, **kw)
                        _save_dn_legs(sid, s)
                    s.adjust_position = _hooked_adjust

                    s.monitor_and_adjust()
                except Exception as e:
                    logger.error(f"[resume] DN {sid} error: {e}")
                    if entry.get('strategy'):
                        entry['strategy'].close_all_positions()
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy.running:
                        pnl = strategy.cumulative_realized_pnl if strategy else 0
                        adj = strategy.adjustment_count if strategy else 0
                        _save_dn_legs(sid, strategy)
                        record_end(sid, pnl, adj)
                        update_tracked(sid, status='completed', pnl=round(pnl, 2),
                                       exit_reason='intentional_close')
                        if strategy:
                            strategy.ws_manager.stop()
                    elif not strategy:
                        logger.warning(f"[resume] DN {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] DN {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                        if strategy:
                            _save_dn_legs(sid, strategy)
                            strategy.ws_manager.stop()
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_dn, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed DN strategy {sid} with full adjustments")

        # 5. Restore IV Crush with full IVCrushStrategy
        elif source == 'IV Crush':
            call_leg = next((l for l in legs if l.get('type') == 'call'), None)
            put_leg = next((l for l in legs if l.get('type') == 'put'), None)
            if not call_leg or not put_leg:
                strat = TrackedStrategy(sid=sid, source=source, name=d['name'],
                    user_id=user_id, legs=legs, asset=asset, lot_size=lot_size,
                    max_profit=max_profit, max_loss=max_loss, profile_id=profile_id,
                    interval=d.get('interval', 10), details=details)
                strat.started_at = d['started_at']
                strat.current_pnl = d['pnl'] or 0
                registry.register(strat)
                strat.start_monitoring()
                continue

            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            iv_crush_strategies[sid] = entry

            def _resume_iv(sid=sid, entry=entry, details=details, call_leg=call_leg,
                           put_leg=put_leg, asset=asset, user_id=user_id, d=d):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] IV Crush {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] IV Crush {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.iv_crush import IVCrushStrategy
                    s = IVCrushStrategy(
                        asset=details.get('asset', asset),
                        expiry_date=details.get('expiry_date', ''),
                        lot_size=int(details.get('lot_size', 10)),
                        iv_rv_threshold=float(details.get('iv_rv_threshold', 1.3)),
                        max_loss_pct=float(details.get('max_loss_pct', 50)),
                        target_profit_pct=float(details.get('target_profit_pct', 30)),
                        monitoring_interval=int(details.get('monitoring_interval', 10)),
                    )
                    s.call_position = {'product_id': call_leg['product_id'],
                                       'symbol': call_leg['symbol'],
                                       'strike_price': call_leg.get('strike', '')}
                    s.put_position = {'product_id': put_leg['product_id'],
                                      'symbol': put_leg['symbol'],
                                      'strike_price': put_leg.get('strike', '')}
                    s.call_entry_price = call_leg['entry_price']
                    s.put_entry_price = put_leg['entry_price']
                    s.call_contract_value = call_leg.get('contract_value', 0.001)
                    s.put_contract_value = put_leg.get('contract_value', 0.001)
                    entry['strategy'] = s
                    entry['running'] = True
                    s.ws_manager.start()
                    import time as _t; _t.sleep(2)
                    s.ws_manager.subscribe([call_leg['symbol'], put_leg['symbol']])
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] IV Crush {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'total_pnl', 0), 2)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                        if strategy:
                            strategy.ws_manager.stop()
                    elif not strategy:
                        logger.warning(f"[resume] IV Crush {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] IV Crush {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                        if strategy:
                            strategy.ws_manager.stop()
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_iv, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed IV Crush {sid} with full monitoring")

        # 6. Restore Call Ratio with full CallRatioStrategy
        elif source == 'Call Ratio':
            if len(legs) < 2:
                strat = TrackedStrategy(sid=sid, source=source, name=d['name'],
                    user_id=user_id, legs=legs, asset=asset, lot_size=lot_size,
                    max_profit=max_profit, max_loss=max_loss, profile_id=profile_id,
                    interval=d.get('interval', 10), details=details)
                strat.started_at = d['started_at']
                strat.current_pnl = d['pnl'] or 0
                registry.register(strat)
                strat.start_monitoring()
                continue

            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            call_ratio_strategies[sid] = entry

            def _resume_cr(sid=sid, entry=entry, details=details, legs=legs,
                           asset=asset, user_id=user_id, d=d):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] Call Ratio {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] Call Ratio {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.call_ratio import CallRatioStrategy
                    s = CallRatioStrategy(
                        asset=details.get('asset', asset),
                        expiry_date=details.get('expiry_date', ''),
                        lot_size=int(details.get('lot_size', 10)),
                        buy_offset_pct=float(details.get('buy_offset_pct', 2)),
                        sell_offset_pct=float(details.get('sell_offset_pct', 4)),
                        hedge_offset_pct=float(details.get('hedge_offset_pct', 7)),
                        target_pct=float(details.get('target_pct', 5)),
                        sl_pct=float(details.get('sl_pct', 8)),
                        monitoring_interval=int(details.get('monitoring_interval', 30)),
                    )
                    s.legs = legs
                    entry['strategy'] = s
                    entry['running'] = True
                    s.ws_manager.start()
                    import time as _t; _t.sleep(2)
                    s.ws_manager.subscribe([l['symbol'] for l in legs if l.get('symbol')])
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] Call Ratio {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'total_pnl', 0), 2)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                        if strategy:
                            strategy.ws_manager.stop()
                    elif not strategy:
                        logger.warning(f"[resume] Call Ratio {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] Call Ratio {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                        if strategy:
                            strategy.ws_manager.stop()
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_cr, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Call Ratio {sid} with full monitoring")

        # 7. Restore OI Strategy
        elif source == 'OI Strategy':
            if not legs:
                continue
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            oi_strategies[sid] = entry

            def _resume_oi(sid=sid, entry=entry, details=details, legs=legs,
                           asset=asset, user_id=user_id, d=d):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] OI Strategy {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] OI Strategy {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.oi_strategy import OIStrategy
                    s = OIStrategy(
                        asset=details.get('asset', asset),
                        lot_size=int(details.get('lot_size', 100)),
                        target_pct=float(details.get('target_pct', 50)) / 100,
                        stop_loss_pct=float(details.get('stop_loss_pct', 50)) / 100,
                        monitor_interval=int(details.get('monitoring_interval', 30)),
                        entry_hour=int(details.get('entry_hour', 18)),
                        entry_minute=int(details.get('entry_minute', 30)),
                    )
                    s.legs = legs
                    from config import get_contract_value
                    cv = get_contract_value(asset)
                    s.max_premium = sum(l['entry_price'] * l['size'] * cv for l in legs)
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s._running = True
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    # Resume monitoring for any open legs
                    if legs:
                        import threading as _thr
                        premium = sum(l['entry_price'] * l['size'] * cv for l in legs)
                        day_num = s.total_days_traded or 1
                        _thr.Thread(target=s._monitor_day_trade,
                                    args=(legs, premium, day_num), daemon=True).start()
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] OI Strategy {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, '_pnl', 0), 2)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] OI Strategy {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] OI Strategy {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_oi, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed OI Strategy {sid}")

        # 8. Restore Weekly Delta Neutral
        elif source == 'Weekly DN':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            weekly_dn_strategies[sid] = entry

            def _resume_wdn(sid=sid, entry=entry, details=details, user_id=user_id):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] Weekly DN {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] Weekly DN {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.weekly_delta_neutral import WeeklyDeltaNeutral
                    s = WeeklyDeltaNeutral(
                        asset=details.get('asset', 'BTC'),
                        target_delta=float(details.get('target_delta', 0.20)),
                        delta_tolerance=float(details.get('delta_tolerance', 0.05)),
                        lot_size=int(details.get('lot_size', 100)),
                        premium_threshold=float(details.get('premium_threshold', 40)) / 100,
                        tp_percent=float(details.get('tp_percent', details.get('tp_sl_percent', 70))) / 100,
                        sl_percent=float(details.get('sl_percent', details.get('tp_sl_percent', 70))) / 100,
                        max_adjustments=int(details.get('max_adjustments', 5)),
                        monitoring_interval=int(details.get('monitoring_interval', 5)),
                        expiry_week=int(details.get('expiry_week', 3)),
                        start_day=details.get('start_day', 'friday'),
                        entry_hour=int(details.get('entry_hour', 21)),
                        entry_minute=int(details.get('entry_minute', 0)),
                    )
                    entry['strategy'] = s
                    entry['running'] = True
                    s._sid = sid
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.weeks_traded = int(details.get('weeks_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.sessions = details.get('sessions', [])
                    s.initialize()
                    # Restore any mid-cycle sessions that were running before restart
                    active_session_state = details.get('active_session_state', [])
                    if active_session_state:
                        logger.info(f"[resume] Weekly DN {sid} — restoring {len(active_session_state)} active session(s)")
                        s._restore_active_sessions(active_session_state)
                    elif legs:
                        # Fallback: reconstruct session from legs column
                        call_leg = next((l for l in legs if l.get('type') == 'call'), None)
                        put_leg = next((l for l in legs if l.get('type') == 'put'), None)
                        if call_leg and put_leg:
                            logger.info(f"[resume] Weekly DN {sid} — no active_session_state, restoring from legs column")
                            fallback_session = [{
                                'session_id': call_leg.get('session_id', f"S{s.weeks_traded + 1}"),
                                'expiry_date': details.get('expiry_date', ''),
                                'call_position': {
                                    'product_id': call_leg['product_id'],
                                    'symbol': call_leg.get('symbol', ''),
                                    'strike_price': call_leg.get('strike', ''),
                                    'mark_price': call_leg.get('entry_price', 0),
                                },
                                'put_position': {
                                    'product_id': put_leg['product_id'],
                                    'symbol': put_leg.get('symbol', ''),
                                    'strike_price': put_leg.get('strike', ''),
                                    'mark_price': put_leg.get('entry_price', 0),
                                },
                                'call_entry_price': call_leg.get('entry_price', 0),
                                'put_entry_price': put_leg.get('entry_price', 0),
                                'call_actual_entry_price': call_leg.get('entry_price', 0),
                                'put_actual_entry_price': put_leg.get('entry_price', 0),
                                'call_contract_value': 0.001,
                                'put_contract_value': 0.001,
                                'total_premium_collected': details.get('total_premium_collected', 0),
                                'target_pnl': details.get('target_pnl', 0),
                                'stop_loss': details.get('stop_loss', 0),
                                'adjustment_count': details.get('adjustment_count', 0) or d.get('adjustment_count', 0) or 0,
                                'cumulative_realized_pnl': float(d.get('pnl', 0) or 0),
                                'realized_pnl_snapshot': 0,
                                'adjustment_history': [],
                            }]
                            s._restore_active_sessions(fallback_session)
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] Weekly DN {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 2)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] Weekly DN {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] Weekly DN {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_wdn, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Weekly DN {sid}")

        # 9. Restore EMA Credit Spread
        elif source == 'EMA Spread':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            ema_spread_strategies[sid] = entry

            def _resume_ecs(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                # Retry setup up to 5 times with backoff — handles transient API failures on restart
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] EMA Spread {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] EMA Spread {sid} — setup failed after 5 attempts, will retry on next restart")
                    return
                try:
                    from strategy.ema_credit_spread import EMACreditSpread
                    s = EMACreditSpread(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 100)),
                        sell_delta=float(details.get('sell_delta', 0.20)),
                        buy_delta=float(details.get('buy_delta', 0.10)),
                        ema_period=int(details.get('ema_period', 14)),
                        tp_pct=float(details.get('tp_pct', 90)) / 100,
                        sl_pct=float(details.get('sl_pct', 100)) / 100,
                        monitor_interval=int(details.get('monitoring_interval', 30)),
                        entry_hour=int(details.get('entry_hour', 18)),
                        entry_minute=int(details.get('entry_minute', 30)),
                        min_expiry_days=int(details.get('min_expiry_days', 8)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s.initialize()
                    # Log restored trade history
                    if s.trade_log:
                        for t in s.trade_log:
                            print(f"[EMA Day{t.get('day',0)}] {t.get('date','')} | {t.get('direction','')} | {t.get('exit_reason','')} | PnL: ${t.get('pnl',0):+.4f}")
                        print(f"[EMA Spread] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    # Resume monitoring for open legs — group into spread pairs (sell+buy)
                    # and spawn a separate monitor thread per pair so logs show per-day
                    if legs:
                        import threading as _thr
                        from config import get_contract_value
                        cv = get_contract_value(details.get('asset', 'BTC'))
                        lot_size = int(details.get('lot_size', 100))
                        # Group legs by day_num if available, else pair sequentially
                        day_groups = {}
                        has_day_nums = any(l.get('day_num', 0) > 0 for l in legs)
                        if has_day_nums:
                            # Separate legs with valid day_num from legacy ones (day_num=0)
                            valid_legs = [l for l in legs if l.get('day_num', 0) > 0]
                            legacy_legs = [l for l in legs if l.get('day_num', 0) <= 0]

                            for l in valid_legs:
                                dn = l['day_num']
                                day_groups.setdefault(dn, []).append(l)

                            # Pair legacy legs (day_num=0) into sell+buy spreads
                            if legacy_legs:
                                sell_q = [l for l in legacy_legs if l.get('side') == 'sell']
                                buy_q = [l for l in legacy_legs if l.get('side') == 'buy']
                                used_buys = set()
                                # Use negative day_nums to avoid collision with valid ones
                                neg_day = 0
                                for sl in sell_q:
                                    neg_day -= 1
                                    pair = [sl]
                                    for i, bl in enumerate(buy_q):
                                        if i not in used_buys and bl.get('type') == sl.get('type'):
                                            pair.append(bl)
                                            used_buys.add(i)
                                            break
                                    day_groups[neg_day] = pair
                                for i, bl in enumerate(buy_q):
                                    if i not in used_buys:
                                        neg_day -= 1
                                        day_groups[neg_day] = [bl]
                        else:
                            # Legacy: no day_num — pair sell+buy sequentially
                            sell_queue = [l for l in legs if l.get('side') == 'sell']
                            buy_queue = [l for l in legs if l.get('side') == 'buy']
                            paired_buys = set()
                            for idx, sl in enumerate(sell_queue):
                                best = None
                                for i, bl in enumerate(buy_queue):
                                    if i not in paired_buys and bl.get('type') == sl.get('type'):
                                        best = i
                                        break
                                if best is not None:
                                    paired_buys.add(best)
                                    day_groups[idx + 1] = [sl, buy_queue[best]]
                                else:
                                    day_groups[idx + 1] = [sl]
                            for i, bl in enumerate(buy_queue):
                                if i not in paired_buys:
                                    day_groups.setdefault(0, []).append(bl)

                        for day_num, pair_legs in sorted(day_groups.items()):
                            sell_in_pair = [l for l in pair_legs if l.get('side') == 'sell']
                            buy_in_pair = [l for l in pair_legs if l.get('side') == 'buy']
                            premium = sum(l['entry_price'] for l in sell_in_pair) - sum(l['entry_price'] for l in buy_in_pair)
                            premium *= lot_size * cv
                            direction = 'bear_call' if any(l.get('type') == 'call' for l in pair_legs) else 'bull_put'
                            _thr.Thread(target=s._monitor_day_trade,
                                        args=(pair_legs, premium, day_num, direction), daemon=True).start()
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] EMA Spread {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    # Only mark as completed if the strategy intentionally stopped
                    # (i.e., _running was set to False by close_all or user action).
                    # If it crashed or never ran, leave status as 'running' so it
                    # gets resumed on next restart.
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=round(pnl, 2),
                                       exit_reason='intentional_close')
                    elif not strategy:
                        # Strategy object never created — setup failed, don't close
                        logger.warning(f"[resume] EMA Spread {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        # Strategy crashed — log but keep status as running for next restart
                        logger.warning(f"[resume] EMA Spread {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_ecs, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed EMA Spread {sid}")

        # 9-sched. Restore EMA Credit Spread Scheduled (selected-weekday variant)
        elif source == 'EMA Spread Scheduled':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            ema_spread_scheduled_strategies[sid] = entry

            def _resume_ecss(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                # Retry setup up to 5 times with backoff — handles transient API failures on restart
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] EMA Spread Scheduled {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] EMA Spread Scheduled {sid} — setup failed after 5 attempts, will retry on next restart")
                    return
                try:
                    from strategy.ema_credit_spread_scheduled import EMACreditSpreadScheduled
                    _td = details.get('trading_days', [0, 1, 2, 3, 4])
                    if isinstance(_td, str):
                        _td = [int(x) for x in _td.split(',') if x.strip() != '']
                    s = EMACreditSpreadScheduled(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 100)),
                        sell_delta=float(details.get('sell_delta', 0.20)),
                        buy_delta=float(details.get('buy_delta', 0.10)),
                        ema_period=int(details.get('ema_period', 14)),
                        tp_pct=float(details.get('tp_pct', 90)) / 100,
                        sl_pct=float(details.get('sl_pct', 100)) / 100,
                        monitor_interval=int(details.get('monitoring_interval', 5)),
                        entry_hour=int(details.get('entry_hour', 18)),
                        entry_minute=int(details.get('entry_minute', 30)),
                        min_expiry_days=int(details.get('min_expiry_days', 8)),
                        trading_days=_td,
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    s._user_id = user_id
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.restore_state(details=details, legs=legs)
                    s.initialize()
                    if s.trade_log:
                        print(f"[EMA Spread Scheduled] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    # Resume TP/SL monitoring for any restored open spread
                    if s.legs:
                        s.resume_monitoring()
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] EMA Spread Scheduled {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=round(pnl, 2),
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] EMA Spread Scheduled {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] EMA Spread Scheduled {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_ecss, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed EMA Spread Scheduled {sid}")

        # 9a. Restore EMA Credit Spread V2 (two-tier TP1/TP2/SL1/SL2)
        elif source == 'EMA Spread V2':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            ema_spread_v2_strategies[sid] = entry

            def _resume_ecs_v2(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                # Retry setup up to 5 times with backoff — handles transient API failures on restart
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] EMA Spread V2 {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] EMA Spread V2 {sid} — setup failed after 5 attempts, will retry on next restart")
                    return
                try:
                    from strategy.ema_credit_spread_v2 import EMACreditSpreadV2
                    s = EMACreditSpreadV2(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 100)),
                        sell_delta=float(details.get('sell_delta', 0.20)),
                        buy_delta=float(details.get('buy_delta', 0.10)),
                        ema_period=int(details.get('ema_period', 14)),
                        tp1_pct=float(details.get('tp1_pct', 50)) / 100,
                        tp2_pct=float(details.get('tp2_pct', 90)) / 100,
                        sl1_pct=float(details.get('sl1_pct', 90)) / 100,
                        sl2_pct=float(details.get('sl2_pct', 150)) / 100,
                        monitor_interval=int(details.get('monitoring_interval', 30)),
                        entry_hour=int(details.get('entry_hour', 18)),
                        entry_minute=int(details.get('entry_minute', 30)),
                        min_expiry_days=int(details.get('min_expiry_days', 8)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s.initialize()
                    if s.trade_log:
                        for t in s.trade_log:
                            print(f"[EMA V2 Day{t.get('day',0)}] {t.get('date','')} | {t.get('direction','')} | {t.get('exit_reason','')} | PnL: ${t.get('pnl',0):+.4f}")
                        print(f"[EMA Spread V2] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    # Resume monitoring for open legs — group into spread pairs (sell+buy)
                    if legs:
                        import threading as _thr
                        from config import get_contract_value
                        cv = get_contract_value(details.get('asset', 'BTC'))
                        lot_size = int(details.get('lot_size', 100))
                        day_groups = {}
                        has_day_nums = any(l.get('day_num', 0) > 0 for l in legs)
                        if has_day_nums:
                            valid_legs = [l for l in legs if l.get('day_num', 0) > 0]
                            legacy_legs = [l for l in legs if l.get('day_num', 0) <= 0]
                            for l in valid_legs:
                                dn = l['day_num']
                                day_groups.setdefault(dn, []).append(l)
                            if legacy_legs:
                                sell_q = [l for l in legacy_legs if l.get('side') == 'sell']
                                buy_q = [l for l in legacy_legs if l.get('side') == 'buy']
                                used_buys = set()
                                neg_day = 0
                                for sl in sell_q:
                                    neg_day -= 1
                                    pair = [sl]
                                    for i, bl in enumerate(buy_q):
                                        if i not in used_buys and bl.get('type') == sl.get('type'):
                                            pair.append(bl)
                                            used_buys.add(i)
                                            break
                                    day_groups[neg_day] = pair
                                for i, bl in enumerate(buy_q):
                                    if i not in used_buys:
                                        neg_day -= 1
                                        day_groups[neg_day] = [bl]
                        else:
                            sell_queue = [l for l in legs if l.get('side') == 'sell']
                            buy_queue = [l for l in legs if l.get('side') == 'buy']
                            paired_buys = set()
                            for idx, sl in enumerate(sell_queue):
                                best = None
                                for i, bl in enumerate(buy_queue):
                                    if i not in paired_buys and bl.get('type') == sl.get('type'):
                                        best = i
                                        break
                                if best is not None:
                                    paired_buys.add(best)
                                    day_groups[idx + 1] = [sl, buy_queue[best]]
                                else:
                                    day_groups[idx + 1] = [sl]
                            for i, bl in enumerate(buy_queue):
                                if i not in paired_buys:
                                    day_groups.setdefault(0, []).append(bl)

                        for day_num, pair_legs in sorted(day_groups.items()):
                            sell_in_pair = [l for l in pair_legs if l.get('side') == 'sell']
                            buy_in_pair = [l for l in pair_legs if l.get('side') == 'buy']
                            premium = sum(l['entry_price'] for l in sell_in_pair) - sum(l['entry_price'] for l in buy_in_pair)
                            premium *= lot_size * cv
                            direction = 'bear_call' if any(l.get('type') == 'call' for l in pair_legs) else 'bull_put'
                            _thr.Thread(target=s._monitor_day_trade,
                                        args=(pair_legs, premium, day_num, direction), daemon=True).start()
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] EMA Spread V2 {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=round(pnl, 2),
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] EMA Spread V2 {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] EMA Spread V2 {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_ecs_v2, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed EMA Spread V2 {sid}")

        # 9b. Restore EMA Trend Follower (long-only perp basket, hourly loop)
        elif source == 'EMA Trend':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            ema_trend_strategies[sid] = entry

            def _resume_etf(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] EMA Trend {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] EMA Trend {sid} — setup failed after 5 attempts, will retry on next restart")
                    return
                try:
                    from strategy.ema_trend_follower import EmaTrendFollower
                    # Saved rows from the old gainers/losers version carry incompatible settings
                    # (top_n=50, EMA20/50, $100) — start those on the validated v2 defaults.
                    _p = details if details.get('strategy_version') == 'daily_ema_v2' else {}
                    s = EmaTrendFollower(
                        top_n=int(_p.get('top_n', 10)),
                        notional_usd=float(_p.get('notional_usd', 500)),
                        ema_fast=int(_p.get('ema_fast', 10)),
                        ema_slow=int(_p.get('ema_slow', 30)),
                        refresh_interval=int(_p.get('refresh_interval', 300)),
                        risk_per_atr_usd=float(_p.get('risk_per_atr_usd', 25)),
                        max_gross_usd=float(_p.get('max_gross_usd', 7500)),
                        allow_shorts=bool(_p.get('allow_shorts', True)),
                        btc_regime=bool(_p.get('btc_regime', True)),
                        dry_run=bool(details.get('dry_run', True)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    s._user_id = user_id
                    entry['running'] = True
                    s.restore_state(details=details, legs=legs)
                    s.initialize()
                    if s.trade_log:
                        print(f"[EMA Trend] Restored {len(s.legs)} position(s) | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] EMA Trend {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=round(pnl, 2),
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] EMA Trend {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] EMA Trend {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_etf, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed EMA Trend {sid}")

        # 9c. Restore Dual Momentum Basket (twice-daily long/short basket)
        elif source == 'Dual Momentum':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            dual_momentum_strategies[sid] = entry

            def _resume_dmb(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] Dual Momentum {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] Dual Momentum {sid} — setup failed after 5 attempts, will retry on next restart")
                    return
                try:
                    from strategy.dual_momentum_basket import DualMomentumBasket
                    s = DualMomentumBasket(
                        top_n=int(details.get('top_n', 10)),
                        notional_usd=float(details.get('notional_usd', 10)),
                        run_hours=tuple(details.get('run_hours', (6, 18))),
                        rotate_on_runs=details.get('rotate_on_runs', 'all'),
                        dry_run=bool(details.get('dry_run', False)),
                        tp_pct=float(details.get('tp_pct', 0.10)),
                        sl_pct=float(details.get('sl_pct', 0.05)),
                        min_oi_change_pct=float(details.get('min_oi_change_pct', 10.0)),
                        price_check_interval=int(details.get('price_check_interval', 60)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    s._user_id = user_id
                    entry['running'] = True
                    s.restore_state(details=details, legs=legs)
                    s.initialize()
                    if s.trade_log:
                        print(f"[Dual Momentum] Restored {len(s.legs)} position(s) | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] Dual Momentum {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=round(pnl, 2),
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] Dual Momentum {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] Dual Momentum {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_dmb, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Dual Momentum {sid}")

        # 10. Resume Daily Strangle
        elif source == 'Daily Strangle':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            strangle_strategies[sid] = entry

            def _resume_strangle(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] Daily Strangle {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] Daily Strangle {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.daily_strangle import DailyStrangle
                    s = DailyStrangle(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 100)),
                        target_premium=float(details.get('target_premium', 100)),
                        sl_pct=float(details.get('sl_pct', 105)) / 100,
                        entry_hour=int(details.get('entry_hour', 9)),
                        entry_minute=int(details.get('entry_minute', 0)),
                        exit_hour=int(details.get('exit_hour', 17)),
                        exit_minute=int(details.get('exit_minute', 15)),
                        monitor_interval=int(details.get('monitoring_interval', 10)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s._sid = sid
                    s.initialize()
                    # Log restored trade history
                    if s.trade_log:
                        for t in s.trade_log:
                            print(f"[Strangle Day{t.get('day',0)}] {t.get('date','')} | {t.get('exit_reason','')} | PnL: ${t.get('pnl',0):+.2f}")
                        print(f"[Strangle] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.2f}")
                    if legs:
                        import threading as _thr
                        day_num = s.total_days_traded or 1
                        _thr.Thread(target=s._monitor_day,
                                    args=(legs, day_num), daemon=True).start()
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] Daily Strangle {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 2)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] Daily Strangle {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] Daily Strangle {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_strangle, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Daily Strangle {sid}")

        # 10a. Resume NSE Strangle (Paper Trading)
        elif source == 'NSE Strangle':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            nse_strangle_strategies[sid] = entry

            def _resume_nse_strangle(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] NSE Strangle {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] NSE Strangle {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.nse_daily_strangle import NseDailyStrangle
                    trading_days = details.get('trading_days', [0, 1, 2, 3, 4])
                    s = NseDailyStrangle(
                        symbol=details.get('symbol', 'NIFTY'),
                        lots=int(details.get('lots', 1)),
                        target_premium=float(details.get('target_premium', 100)),
                        sl_pct=float(details.get('sl_pct', 200)) / 100,
                        entry_hour=int(details.get('entry_hour', 9)),
                        entry_minute=int(details.get('entry_minute', 20)),
                        exit_hour=int(details.get('exit_hour', 15)),
                        exit_minute=int(details.get('exit_minute', 15)),
                        monitor_interval=int(details.get('monitoring_interval', 15)),
                        trading_days=trading_days,
                        lot_size=int(details['lot_size']) if details.get('lot_size') else None,
                    )
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    entry['strategy'] = s
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s.initialize()
                    if s.trade_log:
                        print(f"[NSE Strangle] Restored {len(s.trade_log)} days | Cum PnL: ₹{s.cumulative_pnl:+.2f}")
                    # Resume monitoring for open (non-stopped) legs
                    if legs:
                        import threading as _thr
                        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                        _ist = _tz(_td(hours=5, minutes=30))
                        now_ist = _dt.now(_ist)

                        # If past exit time or market closed, close ALL legs immediately
                        # (can't trust 'stopped' flag if server crashed mid-close)
                        past_exit = (now_ist.hour > s.exit_hour or
                                     (now_ist.hour == s.exit_hour and now_ist.minute >= s.exit_minute))
                        market_closed = (now_ist.hour > 15 or
                                         (now_ist.hour == 15 and now_ist.minute > 30) or
                                         now_ist.hour < 9 or
                                         (now_ist.hour == 9 and now_ist.minute < 15))

                        if past_exit or market_closed:
                            # Close any legs that aren't confirmed stopped
                            unstopped = [l for l in legs if not l.get('stopped', False)]
                            if unstopped:
                                print(f"[NSE Strangle] Post-exit restart: closing {len(unstopped)} open leg(s)")
                                try:
                                    from api.groww import place_order
                                    for leg in unstopped:
                                        close_side = 'BUY' if leg.get('side', 'sell') == 'sell' else 'SELL'
                                        resp = place_order(
                                            trading_symbol=leg.get('trading_symbol', ''),
                                            quantity=s.quantity,
                                            transaction_type=close_side,
                                            order_type='MARKET',
                                            product='NRML')
                                        leg['stopped'] = True
                                        print(f"[NSE Strangle] Closed {leg.get('type','').upper()} {leg.get('strike','')} (post-exit)")
                                except Exception as e:
                                    logger.warning(f"[resume] NSE Strangle {sid} — post-exit close error: {e}")
                            # Clear legs from strategy
                            with s._legs_lock:
                                s.legs.clear()
                            s._persist_state()
                        else:
                            # Market is open and before exit time — resume monitoring
                            open_legs = [l for l in legs if not l.get('stopped', False)]
                            if open_legs:
                                day_num = s.total_days_traded or 1
                                _thr.Thread(target=s._monitor_day,
                                            args=(open_legs, day_num), daemon=True).start()
                                print(f"[NSE Strangle] Resumed monitoring {len(open_legs)} open leg(s)")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] NSE Strangle {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(strategy.cumulative_pnl, 2)
                        record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
                        update_tracked(sid, status='completed', pnl=pnl, exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] NSE Strangle {sid} — no strategy object")
                    else:
                        logger.warning(f"[resume] NSE Strangle {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_nse_strangle, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed NSE Strangle {sid}")

        # 10a2. Resume NSE Delta Neutral
        elif source == 'NSE Delta Neutral':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=200),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            nse_dn_strategies[sid] = entry

            def _resume_nse_dn(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] NSE DN {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] NSE DN {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.nse_delta_neutral import NseDeltaNeutral
                    trading_days = details.get('trading_days', [0, 1, 2, 3, 4])
                    s = NseDeltaNeutral(
                        symbol=details.get('symbol', 'NIFTY'),
                        lots=int(details.get('lots', 1)),
                        target_delta=float(details.get('target_delta', 0.20)),
                        delta_tolerance=float(details.get('delta_tolerance', 0.05)),
                        premium_threshold=float(details.get('premium_threshold', 40)) / 100,
                        tp_percent=float(details.get('tp_percent', 70)) / 100,
                        sl_percent=float(details.get('sl_percent', 70)) / 100,
                        max_adjustments=int(details.get('max_adjustments', 5)),
                        monitor_interval=int(details.get('monitoring_interval', 15)),
                        trading_days=trading_days,
                        lot_size=int(details['lot_size']) if details.get('lot_size') else None,
                    )
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    entry['strategy'] = s
                    entry['running'] = True
                    s.cumulative_realized_pnl = float(details.get('cumulative_realized_pnl', 0))
                    s.adjustment_count = int(details.get('adjustment_count', 0))
                    s.total_premium_collected = float(details.get('total_premium_collected', 0))
                    s.target_pnl = float(details.get('target_pnl', 0))
                    s.stop_loss = float(details.get('stop_loss', 0))
                    s._expiry = details.get('expiry')
                    s.trade_log = details.get('trade_log', [])
                    s.adjustment_history = details.get('adjustment_history', [])
                    # Restore positions from legs
                    if legs:
                        call_leg = next((l for l in legs if l.get('type') == 'call'), None)
                        put_leg = next((l for l in legs if l.get('type') == 'put'), None)
                        if call_leg:
                            s.call_position = {
                                'symbol': call_leg.get('symbol', ''),
                                'trading_symbol': call_leg.get('trading_symbol', ''),
                                'strike': call_leg.get('strike', ''),
                                'mark_price': call_leg.get('entry_price', 0),
                                'delta': call_leg.get('delta', 0),
                            }
                            s.call_entry_price = float(call_leg.get('entry_price', 0))
                            # Use current_mark if available, otherwise fallback to entry_price
                            # so PnL shows correctly until live data arrives
                            s._call_current = float(call_leg.get('current_mark', 0)) or s.call_entry_price
                        if put_leg:
                            s.put_position = {
                                'symbol': put_leg.get('symbol', ''),
                                'trading_symbol': put_leg.get('trading_symbol', ''),
                                'strike': put_leg.get('strike', ''),
                                'mark_price': put_leg.get('entry_price', 0),
                                'delta': put_leg.get('delta', 0),
                            }
                            s.put_entry_price = float(put_leg.get('entry_price', 0))
                            s._put_current = float(put_leg.get('current_mark', 0)) or s.put_entry_price
                    s.initialize()
                    if s.trade_log:
                        print(f"[NSE DN] Restored {len(s.trade_log)} trades | Cum PnL: ₹{s.cumulative_realized_pnl:+.2f}")
                    # If positions are open, resume monitoring directly (blocks until exit)
                    if s.call_position or s.put_position:
                        tag = "[NSE DN]"
                        print(f"[NSE DN] Resumed monitoring with open positions")
                        s._monitor_position(tag)
                        # After position exits, continue with weekly loop for next cycle
                        s.adjustment_count = 0
                        s.adjustment_history = []
                        s.total_premium_collected = 0
                        s._persist_state()
                    # Run full monitor loop (waits for Wed entry for next/first cycle)
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] NSE DN {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(strategy.cumulative_realized_pnl, 2)
                        record_end(sid, pnl, len(strategy.trade_log))
                        update_tracked(sid, status='completed', pnl=pnl, exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] NSE DN {sid} — no strategy object")
                    else:
                        logger.warning(f"[resume] NSE DN {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_nse_dn, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed NSE Delta Neutral {sid}")

        # 10a-b. Resume NSE EMA Spread
        elif source == 'NSE EMA Spread':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            nse_ema_strategies[sid] = entry

            def _resume_nse_ema(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] NSE EMA {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] NSE EMA {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.nse_ema_spread import NseEmaCreditSpread
                    trading_days = details.get('trading_days', [0, 1, 2, 3, 4])
                    s = NseEmaCreditSpread(
                        symbol=details.get('symbol', 'NIFTY'),
                        lots=int(details.get('lots', 1)),
                        ema_period=int(details.get('ema_period', 10)),
                        sell_delta=float(details.get('sell_delta', 0.20)),
                        buy_delta=float(details.get('buy_delta', 0.10)),
                        tp_pct=float(details.get('tp_pct', 90)) / 100,
                        sl_pct=float(details.get('sl_pct', 150)) / 100,
                        monitor_interval=int(details.get('monitoring_interval', 15)),
                        entry_hour=int(details.get('entry_hour', 10)),
                        entry_minute=int(details.get('entry_minute', 25)),
                        exit_hour=int(details.get('exit_hour', 15)),
                        exit_minute=int(details.get('exit_minute', 15)),
                        trading_days=trading_days,
                        lot_size=int(details['lot_size']) if details.get('lot_size') else None,
                    )
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    entry['strategy'] = s
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s.initialize()
                    if s.trade_log:
                        print(f"[NSE EMA] Restored {len(s.trade_log)} days | Cum PnL: ₹{s.cumulative_pnl:+.2f}")
                    # Resume monitoring for open legs — group by day_num
                    if legs:
                        import threading as _thr
                        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                        _ist = _tz(_td(hours=5, minutes=30))
                        today_str = _dt.now(_ist).strftime('%Y-%m-%d')

                        # Group legs by day_num so each day gets its own monitor thread
                        from collections import defaultdict
                        day_groups = defaultdict(list)
                        for leg in legs:
                            dn = leg.get('day_num', 0)
                            day_groups[dn].append(leg)

                        # Spawn a separate monitor thread for each day group
                        for dn, day_legs in day_groups.items():
                            sell_legs = [l for l in day_legs if l.get('side') == 'sell']
                            buy_legs = [l for l in day_legs if l.get('side') == 'buy']
                            if sell_legs and buy_legs:
                                premium = (sell_legs[0].get('entry_price', 0) - buy_legs[0].get('entry_price', 0)) * s.quantity
                                direction = 'bear_call' if sell_legs[0].get('type') == 'call' else 'bull_put'
                                opened_date = day_legs[0].get('opened_at', '')
                                _thr.Thread(target=s._monitor_day_trade,
                                            args=(day_legs, premium, dn, direction), daemon=True).start()
                                logger.info(f"[resume] NSE EMA {sid} — resumed D{dn} monitor ({len(day_legs)} legs, opened {opened_date})")

                        # Skip today if any restored legs were opened today
                        # (prevents opening a duplicate trade for the same day)
                        today_day_nums = [dn for dn, dl in day_groups.items()
                                          if dl[0].get('opened_at', '') == today_str]
                        if today_day_nums:
                            s._skip_today = today_str
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] NSE EMA {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(strategy.cumulative_pnl, 2)
                        record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
                        update_tracked(sid, status='completed', pnl=pnl, exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] NSE EMA {sid} — no strategy object")
                    else:
                        logger.warning(f"[resume] NSE EMA {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_nse_ema, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed NSE EMA Spread {sid}")

        # 10a-c. Resume NSE Dual Momentum
        elif source == 'NSE Dual Momentum':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            nse_dual_momentum_strategies[sid] = entry

            def _resume_nse_dual_momentum(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] NSE Dual Momentum {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] NSE Dual Momentum {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.nse_dual_momentum_stocks import NseDualMomentumStocks
                    trading_days = details.get('trading_days', [0, 1, 2, 3, 4])
                    if isinstance(trading_days, str):
                        import json as _j
                        trading_days = _j.loads(trading_days)
                    s = NseDualMomentumStocks(
                        top_n=int(details.get('top_n', 5)),
                        amount_per_stock=float(details.get('amount_per_stock', 10000)),
                        tp_pct=float(details.get('tp_pct', 0.10)),
                        sl_pct=float(details.get('sl_pct', 0.05)),
                        min_oi_change_pct=float(details.get('min_oi_change_pct', 10.0)),
                        entry_hour=int(details.get('entry_hour', 9)),
                        entry_minute=int(details.get('entry_minute', 30)),
                        exit_hour=int(details.get('exit_hour', 15)),
                        exit_minute=int(details.get('exit_minute', 15)),
                        monitor_interval=int(details.get('monitoring_interval', 30)),
                        refresh_interval=int(details.get('refresh_interval', 1800)),
                        trading_days=trading_days,
                        dry_run=bool(details.get('dry_run', True)),
                        # On resume, never re-fire the one-off test entry; just
                        # resume normal daily scheduling at entry_hour:entry_minute.
                        run_immediately=False,
                    )
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    s._user_id = user_id
                    entry['strategy'] = s
                    entry['running'] = True
                    s.restore_state(details=details, legs=legs)
                    s.initialize()
                    if s.trade_log:
                        print(f"[NSE Dual Momentum] Restored {len(s.trade_log)} trades | Cum PnL: ₹{s.cumulative_pnl:+.2f}")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] NSE Dual Momentum {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(strategy.cumulative_pnl, 2)
                        record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
                        update_tracked(sid, status='completed', pnl=pnl, exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] NSE Dual Momentum {sid} — no strategy object")
                    else:
                        logger.warning(f"[resume] NSE Dual Momentum {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_nse_dual_momentum, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed NSE Dual Momentum {sid}")

        # Resume NSE Sector Options (paper)
        elif source == 'NSE Sector Options':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            nse_sector_options_strategies[sid] = entry
            t = threading.Thread(target=_sector_options_thread,
                                 args=(sid, entry, details, legs, True), daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed NSE Sector Options {sid}")

        # Resume Crypto Scanner Futures (paper / live)
        elif source == 'Crypto Scanner Futures':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            crypto_futures_strategies[sid] = entry
            t = threading.Thread(target=_crypto_futures_thread,
                                 args=(sid, entry, details, legs, True), daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Crypto Scanner Futures {sid}")

        # Resume recurring Strategy Builder
        elif source == 'Strategy Builder (Recurring)':
            entry = {'thread': None, 'strategy': None, 'running': False,
                     'user_id': user_id, 'profile_id': profile_id, 'params': details,
                     'log_queue': queue.Queue(maxsize=500), 'log_history': []}
            builder_scheduler_strategies[sid] = entry

            def _resume_builder_sched(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                try:
                    from strategy.builder_scheduler import BuilderScheduler
                    asset = details.get('underlying', details.get('asset', 'BTC'))
                    sched = BuilderScheduler(config=details, asset=asset,
                                             profile_id=details.get('profile_id'))
                    sched._sid = sid
                    sched._user_id = user_id
                    sched._log_queue = entry['log_queue']
                    sched._log_history = entry['log_history']
                    import config as _cfg
                    # Apply profile creds for this thread so re-armed monitors can trade.
                    try:
                        pid = details.get('profile_id')
                        if pid:
                            p = get_profile(int(pid), user_id)
                            if p:
                                _cfg.set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
                    except Exception:
                        pass
                    sched._api_key = _cfg.get_api_key()
                    sched._api_secret = _cfg.get_api_secret()
                    sched._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    sched._running = True  # before exposing it to the dashboard poll
                    entry['strategy'] = sched
                    entry['running'] = True
                    # Restore BEFORE initialize(): initialize() persists the current state,
                    # and doing it first wrote an EMPTY open_positions/legs/PnL/trade_log over
                    # the saved row — a second restart then lost every open position.
                    sched.restore_state(details=details, legs=legs)
                    sched.initialize()
                    sched.monitor()
                except Exception as e:
                    logger.error(f"[resume] Builder Scheduler {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        update_tracked(sid, status='completed',
                                       pnl=round(getattr(strategy, 'cumulative_pnl', 0), 2))

            t = threading.Thread(target=_resume_builder_sched, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Strategy Builder (Recurring) {sid}")

        # 10b. Resume Pivot SuperTrend
        elif source == 'Pivot SuperTrend':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            pivot_st_strategies[sid] = entry

            def _resume_pivot_st(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] PivotST {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] PivotST {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.pivot_supertrend import PivotSuperTrend
                    s = PivotSuperTrend(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 100)),
                        target_delta=float(details.get('target_delta', 0.50)),
                        delta_tolerance=float(details.get('delta_tolerance', 0.15)),
                        st_period=int(details.get('st_period', 7)),
                        st_multiplier=int(details.get('st_multiplier', 3)),
                        max_trades=int(details.get('max_trades', 3)),
                        monitor_interval=int(details.get('monitoring_interval', 10)),
                        entry_hour=int(details.get('entry_hour', 9)),
                        entry_minute=int(details.get('entry_minute', 20)),
                        exit_hour=int(details.get('exit_hour', 17)),
                        exit_minute=int(details.get('exit_minute', 0)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s._sid = sid
                    s.initialize()
                    if s.trade_log:
                        print(f"[PivotST] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] PivotST {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] PivotST {sid} — thread exited without strategy object")
                    else:
                        logger.warning(f"[resume] PivotST {sid} — thread exited unexpectedly, keeping status 'running'")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_pivot_st, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Pivot SuperTrend {sid}")

        # 11. Resume Hybrid Switch
        elif source == 'Hybrid Switch':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            hybrid_strategies[sid] = entry

            def _resume_hybrid(sid=sid, entry=entry, details=details, user_id=user_id):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] Hybrid Switch {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] Hybrid Switch {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.hybrid_switch import HybridSwitch
                    s = HybridSwitch(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 1)),
                        buy_multiplier=int(details.get('buy_multiplier', 10)),
                        sell_sl_pct=float(details.get('sell_sl_pct', 200)) / 100,
                        buy_sl_pct=float(details.get('buy_sl_pct', 50)) / 100,
                        trail_points=float(details.get('trail_points', 10)),
                        otm_index=int(details.get('otm_index', 5)),
                        entry_hour=int(details.get('entry_hour', 19)),
                        entry_minute=int(details.get('entry_minute', 15)),
                        exit_hour=int(details.get('exit_hour', 17)),
                        exit_minute=int(details.get('exit_minute', 15)),
                        monitor_interval=int(details.get('monitoring_interval', 10)),
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s._sid = sid
                    # Restore open legs from DB
                    s.legs = legs or []
                    s.initialize()
                    # Log restored trade history
                    if s.trade_log:
                        for t in s.trade_log:
                            # Prefer enriched direction (e.g. "C105000/P95000") over generic count
                            if t.get('direction'):
                                legs_str = t['direction']
                            elif 'sell_legs' in t:
                                sell_info = f"S:{t['sell_legs']}"
                                buy_info = f" B:{t['buy_legs_activated']}" if t.get('buy_legs_activated') else ""
                                legs_str = sell_info + buy_info
                            else:
                                legs_str = ""
                            exit_info = t.get('exit_reason', '')
                            print(f"[Hybrid Day{t.get('day',0)}] {t.get('date','')} | {legs_str} | {exit_info} | PnL: ${t.get('pnl',0):+.2f}")
                        print(f"[Hybrid] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.2f}")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] Hybrid Switch {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 2)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=pnl,
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] Hybrid Switch {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] Hybrid Switch {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_hybrid, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Hybrid Switch {sid}")

        # 11b. Resume Portfolio Strangle
        elif source == 'Portfolio Strangle':
            entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500),
                     'log_history': [], 'running': False, 'params': details,
                     'user_id': user_id, 'profile_id': profile_id}
            portfolio_strangle_strategies[sid] = entry

            def _resume_portfolio(sid=sid, entry=entry, details=details, user_id=user_id, legs=legs):
                for attempt in range(5):
                    if _setup_strategy_thread(entry):
                        break
                    logger.warning(f"[resume] Portfolio Strangle {sid} — setup failed (attempt {attempt+1}/5), retrying in 30s")
                    entry['running'] = False
                    time.sleep(30)
                else:
                    logger.error(f"[resume] Portfolio Strangle {sid} — setup failed after 5 attempts")
                    return
                try:
                    from strategy.portfolio_strangle import PortfolioStrangle
                    # Parse entry_times
                    entry_times_raw = details.get('entry_times', ['9:15', '10:20', '11:15'])
                    entry_times = []
                    for t in entry_times_raw:
                        parts = t.split(':')
                        entry_times.append((int(parts[0]), int(parts[1])))
                    skip_days_raw = details.get('skip_weekdays', [4, 6])
                    skip_days = [int(d) for d in skip_days_raw]

                    s = PortfolioStrangle(
                        asset=details.get('asset', 'BTC'),
                        lot_size=int(details.get('lot_size', 30)),
                        sl_pct=float(details.get('sl_pct', 300)) / 100,
                        recost_entries=int(details.get('recost_entries', 1)),
                        otm_index=int(details.get('otm_index', 5)),
                        entry_times=entry_times,
                        exit_hour=int(details.get('exit_hour', 17)),
                        exit_minute=int(details.get('exit_minute', 29)),
                        monitor_interval=int(details.get('monitoring_interval', 10)),
                        skip_weekdays=skip_days,
                    )
                    entry['strategy'] = s
                    s._log_queue = entry['log_queue']
                    s._log_history = entry['log_history']
                    s._sid = sid
                    import config as _cfg
                    s._api_key = _cfg.get_api_key()
                    s._api_secret = _cfg.get_api_secret()
                    s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
                    entry['running'] = True
                    s.cumulative_pnl = float(details.get('cumulative_pnl', 0))
                    s.total_days_traded = int(details.get('total_days_traded', 0))
                    s.trade_log = details.get('trade_log', [])
                    s.legs = legs or []
                    s.initialize()
                    # Log restored trade history
                    if s.trade_log:
                        for t in s.trade_log:
                            print(f"[Portfolio D{t.get('day',0)}] {t.get('date','')} | {t.get('exit_reason','')} | PnL: ${t.get('pnl',0):+.4f}")
                        print(f"[Portfolio] Restored {len(s.trade_log)} days | Cum PnL: ${s.cumulative_pnl:+.4f}")
                    # If there are active (non-stopped) legs from before restart,
                    # monitor them in a background thread while main loop waits for next entry
                    active_legs = [l for l in s.legs if not l.get('stopped', False)]
                    if active_legs:
                        import threading as _thr
                        day_num = s.total_days_traded or 1
                        day_legs_all = [{
                            'legs': active_legs,
                            'slot': 1,
                            'entry_time': 'restored',
                            'recost_used': {l['type']: True for l in active_legs},  # no recost on restored legs
                            'sl_hit': {l['type']: False for l in active_legs},
                        }]
                        _thr.Thread(target=s._monitor_all_slots,
                                    args=(f"[Portfolio D{day_num}]", day_legs_all, day_num),
                                    daemon=True).start()
                        print(f"[Portfolio] Resumed monitoring {len(active_legs)} active legs")
                    s.monitor()
                except Exception as e:
                    logger.error(f"[resume] Portfolio Strangle {sid} error: {e}")
                finally:
                    strategy = entry.get('strategy')
                    if strategy and not strategy._running:
                        pnl = round(getattr(strategy, 'cumulative_pnl', 0), 4)
                        record_end(sid, pnl, 0)
                        update_tracked(sid, status='completed', pnl=round(pnl, 4),
                                       exit_reason='intentional_close')
                    elif not strategy:
                        logger.warning(f"[resume] Portfolio Strangle {sid} — thread exited without strategy object, keeping status 'running'")
                    else:
                        logger.warning(f"[resume] Portfolio Strangle {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
                    _teardown_strategy_thread(entry)

            t = threading.Thread(target=_resume_portfolio, daemon=True)
            entry['thread'] = t
            t.start()
            logger.info(f"[resume] Resumed Portfolio Strangle {sid}")

        # 12. Everything else — use TrackedStrategy
        else:
            strat = TrackedStrategy(
                sid=sid, source=source, name=d['name'],
                user_id=user_id, legs=legs, asset=asset,
                lot_size=lot_size, max_profit=max_profit, max_loss=max_loss,
                profile_id=profile_id, interval=d.get('interval', 10),
                details=details,
            )
            strat.started_at = d['started_at']
            strat.current_pnl = d['pnl'] or 0
            strat.adjustment_count = d.get('adjustment_count', 0)
            strat.log("🔄 Resumed after restart")
            registry.register(strat)
            strat.start_monitoring()
            logger.info(f"[resume] Resumed strategy {sid} — {d['name']}")

_db_resumed = False

@app.before_request
def _resume_once():
    global _db_resumed
    if not _db_resumed:
        _db_resumed = True
        _resume_db_strategies()
        try:
            from api.proxy_pcr import start_sampler
            start_sampler()
        except Exception as e:
            logger.error(f"Proxy PCR sampler failed to start: {e}")

def _builder_live_pnls(uid=None):
    """sid -> (total_pnl, cumulative_pnl) for running recurring Strategy Builder strategies,
    priced against each strategy's own broker (request threads default to testnet)."""
    out = {}
    for sid, e in list(builder_scheduler_strategies.items()):
        s = e.get('strategy')
        if not s or not e.get('running') or (uid is not None and e.get('user_id') != uid):
            continue
        try:
            from config import set_thread_credentials, set_thread_broker
            if getattr(s, '_api_key', None):
                set_thread_credentials(s._api_key, s._api_secret, getattr(s, '_broker', None))
            elif getattr(s, '_broker', None):
                set_thread_broker(s._broker)
        except Exception:
            pass
        try:
            st = s.status()
            out[sid] = (round(st.get('total_pnl', 0), 2), round(st.get('cumulative_pnl', 0), 2))
        except Exception:
            pass
    return out


def track_strategy(sid, source, name, user_id, details=None):
    """Register a strategy in the unified tracker."""
    with _state_lock:
        all_tracked[sid] = {
            'sid': sid, 'source': source, 'name': name,
            'user_id': user_id, 'status': 'running',
            'started_at': datetime.now().isoformat(),
            'pnl': 0, 'details': details or {},
        }
        started_at = all_tracked[sid]['started_at']
    try:
        legs = (details or {}).get('legs', [])
        save_strategy(sid, user_id, source, name, 'running',
                      started_at, details=details, legs=legs,
                      max_profit=(details or {}).get('max_profit', 0),
                      max_loss=(details or {}).get('max_loss', 0),
                      profile_id=(details or {}).get('profile_id'),
                      asset=(details or {}).get('asset', 'BTC'))
    except Exception:
        pass

def update_tracked(sid, **kwargs):
    with _state_lock:
        if sid in all_tracked:
            all_tracked[sid].update(kwargs)
    try:
        update_strategy_db(sid, **{k: v for k, v in kwargs.items()
                                   if k in ('status', 'pnl', 'details', 'legs', 'exit_reason', 'adjustment_count')})
    except Exception:
        pass


def _get_jwt_user_id():
    """Extract user_id from JWT Bearer token or query param."""
    token = None
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        token = auth[7:]
    if not token:
        token = request.args.get('token')
    if token:
        try:
            payload = pyjwt.decode(token, JWT_SECRET, algorithms=['HS256'])
            return payload.get('user_id')
        except pyjwt.ExpiredSignatureError:
            return None
        except pyjwt.InvalidTokenError:
            return None
    return None


def current_user_id():
    uid = _get_jwt_user_id()
    if uid:
        return uid
    return session.get('user_id')


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        uid = current_user_id()
        if not uid:
            if request.path.startswith('/api/'):
                return jsonify(error='Unauthorized'), 401
            return jsonify(error='Unauthorized'), 401
        g.user_id = uid
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        uid = current_user_id()
        if not uid or not is_admin(uid):
            return jsonify(error='Admin access required'), 403
        return f(*args, **kwargs)
    return decorated


def credits_required(action):
    """Decorator that checks and deducts credits before running the endpoint."""
    def wrapper(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            uid = current_user_id()
            ok, cost = deduct_credits(uid, action, f.__name__)
            if not ok:
                creds = get_user_credits(uid)
                return jsonify(error=f'Insufficient credits. Need {cost}, have {creds["credits_remaining"] if creds else 0}. Upgrade your plan.'), 402
            return f(*args, **kwargs)
        return decorated
    return wrapper


def _make_token(user_id):
    return pyjwt.encode({'user_id': user_id, 'exp': datetime.now(tz=timezone.utc) + timedelta(days=7)}, JWT_SECRET, algorithm='HS256')


# ── JWT Auth API ──

@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    d = request.json or {}
    user = verify_user(d.get('username', ''), d.get('password', ''))
    if not user:
        return jsonify(error='Invalid credentials'), 401
    return jsonify(token=_make_token(user['id']), user={'id': user['id'], 'username': user['username'], 'is_admin': bool(user.get('is_admin'))})


@app.route('/api/auth/register', methods=['POST'])
def api_auth_register():
    d = request.json or {}
    username = (d.get('username') or '').strip()
    password = d.get('password', '')
    if not username or len(password) < 6:
        return jsonify(error='Username required, password min 6 chars'), 400
    if not create_user(username, password):
        return jsonify(error='Username already taken'), 400
    user = verify_user(username, password)
    return jsonify(token=_make_token(user['id']), user={'id': user['id'], 'username': user['username'], 'is_admin': False})


# ── Serve React frontend ──

# React catch-all moved to end of file


class LogCapture:
    """Thread-aware stdout that routes print() to the correct strategy's log queue.
    Kept as fallback for any remaining print() calls or third-party library output."""
    _local = threading.local()

    def __init__(self, original):
        self.original = original

    def write(self, text):
        self.original.write(text)
        q = getattr(LogCapture._local, 'log_queue', None)
        if q and text.strip():
            try:
                q.put_nowait(text.strip())
            except queue.Full:
                # Discard oldest message to make room
                try:
                    q.get_nowait()
                    q.put_nowait(text.strip())
                except (queue.Empty, queue.Full):
                    pass
        h = getattr(LogCapture._local, 'log_history', None)
        if h is not None and text.strip():
            h.append(text.strip())
            if len(h) > 200:
                del h[:len(h)-200]

    def flush(self):
        self.original.flush()


class _StrategyQueueHandler(logging.Handler):
    """Logging handler that routes log records to the thread-local strategy queue."""
    def emit(self, record):
        msg = self.format(record)
        q = getattr(LogCapture._local, 'log_queue', None)
        if q and msg.strip():
            try:
                q.put_nowait(msg.strip())
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(msg.strip())
                except (queue.Empty, queue.Full):
                    pass
        h = getattr(LogCapture._local, 'log_history', None)
        if h is not None and msg.strip():
            h.append(msg.strip())
            if len(h) > 200:
                del h[:len(h)-200]


def _setup_logging():
    """Configure root logger with both console and strategy-queue handlers."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        console = logging.StreamHandler(sys.__stderr__)
        console.setFormatter(logging.Formatter('%(message)s'))
        root.addHandler(console)
        queue_handler = _StrategyQueueHandler()
        queue_handler.setFormatter(logging.Formatter('%(message)s'))
        root.addHandler(queue_handler)


_setup_logging()


def _save_dn_legs(sid, s):
    """Extract call/put legs from a DeltaNeutralStrategy and persist to DB."""
    legs = []
    for leg_name in ('call', 'put'):
        pos = getattr(s, f'{leg_name}_position', None)
        if pos:
            legs.append({
                'product_id': pos.get('product_id'),
                'symbol': pos.get('symbol', ''),
                'type': leg_name,
                'strike': pos.get('strike_price', ''),
                'side': 'sell',
                'size': s.lot_size,
                'entry_price': round(getattr(s, f'{leg_name}_actual_entry_price', 0), 2),
            })
    if legs:
        try:
            update_strategy_db(sid, legs=legs, adjustment_count=s.adjustment_count)
        except Exception:
            pass


def _save_nse_dn_legs(sid, s):
    """Persist NSE Delta Neutral strategy state to DB — called periodically and on adjustments."""
    legs = []
    if s.call_position:
        legs.append({
            'symbol': s.call_position.get('symbol', ''),
            'trading_symbol': s.call_position.get('trading_symbol', ''),
            'strike': s.call_position.get('strike', ''),
            'type': 'call',
            'side': 'sell',
            'size': s.quantity,
            'entry_price': round(s.call_entry_price, 2),
            'delta': s.call_position.get('delta', 0),
            'current_mark': round(s._call_current, 2),
            'expiry': s._expiry,
        })
    if s.put_position:
        legs.append({
            'symbol': s.put_position.get('symbol', ''),
            'trading_symbol': s.put_position.get('trading_symbol', ''),
            'strike': s.put_position.get('strike', ''),
            'type': 'put',
            'side': 'sell',
            'size': s.quantity,
            'entry_price': round(s.put_entry_price, 2),
            'delta': s.put_position.get('delta', 0),
            'current_mark': round(s._put_current, 2),
            'expiry': s._expiry,
        })
    details = {
        'symbol': s.symbol,
        'lots': s.lots,
        'lot_size': s.lot_size,
        'quantity': s.quantity,
        'target_delta': s.target_delta,
        'delta_tolerance': s.delta_tolerance,
        'premium_threshold': int(s.premium_threshold * 100),
        'tp_percent': int(s.tp_percent * 100),
        'sl_percent': int(s.sl_percent * 100),
        'max_adjustments': s.max_adjustments,
        'monitoring_interval': s.monitor_interval,
        'entry_hour': s.entry_hour,
        'entry_minute': s.entry_minute,
        'exit_hour': s.exit_hour,
        'exit_minute': s.exit_minute,
        'trading_days': s.trading_days,
        'cumulative_realized_pnl': round(s.cumulative_realized_pnl, 2),
        'total_days_traded': s.total_days_traded,
        'adjustment_count': s.adjustment_count,
        'total_premium_collected': round(s.total_premium_collected, 2),
        'target_pnl': round(s.target_pnl, 2),
        'stop_loss': round(s.stop_loss, 2),
        'expiry': s._expiry,
        'trade_log': s.trade_log[-50:],
        'adjustment_history': s.adjustment_history[-20:],
    }
    try:
        update_strategy_db(sid, legs=legs, details=details,
                           pnl=round(s.pnl, 2),
                           adjustment_count=s.adjustment_count)
    except Exception:
        pass


# Install once at import time — all threads share this, but each routes to its own queue
import sys
sys.stdout = LogCapture(sys.stdout)


def _setup_strategy_thread(entry):
    """Common setup for strategy runner threads: log routing + credential resolution.
    Returns True if setup succeeded, False if it failed (error already logged to queue)."""
    LogCapture._local.log_queue = entry['log_queue']
    LogCapture._local.log_history = entry['log_history']
    from config import set_thread_credentials
    profile_id = entry.get('profile_id')
    if not profile_id:
        entry['log_queue'].put("❌ No profile selected. Please select an API profile.")
        entry['running'] = False
        return False
    p = get_profile(int(profile_id), entry['user_id'])
    if not p:
        entry['log_queue'].put("❌ Profile not found.")
        entry['running'] = False
        return False
    set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
    broker_name = p.get('broker', '')
    if broker_name == 'groww':
        from api.groww import check_connection
        # Use the strategy's symbol for connection check (correct exchange for BSE symbols)
        symbol = (entry.get('params') or {}).get('symbol', None)
        if not _check_conn_with_retry(
                lambda: check_connection(p['api_key'], p['api_secret'], symbol=symbol),
                entry, label='Groww API'):
            entry['log_queue'].put("❌ Cannot connect to Groww API")
            entry['running'] = False
            return False
    else:
        if not _check_conn_with_retry(check_api_connection, entry, label='API'):
            entry['log_queue'].put("❌ Cannot connect to API")
            entry['running'] = False
            return False
    return True


def _check_conn_with_retry(check_fn, entry, label='API', attempts=3, base_delay=2):
    """Run a connection-check callable with retry/backoff to ride out transient
    DNS/network blips. Returns True as soon as a check succeeds, False if all
    attempts fail."""
    for attempt in range(1, attempts + 1):
        try:
            if check_fn():
                return True
        except Exception as e:
            logger.warning(f"[setup] {label} connection check raised on attempt "
                           f"{attempt}/{attempts}: {e}")
        if attempt < attempts:
            wait = base_delay * (2 ** (attempt - 1))
            try:
                entry['log_queue'].put(
                    f"⚠ {label} connection check failed (attempt {attempt}/{attempts}) — retrying in {wait}s")
            except Exception:
                pass
            time.sleep(wait)
    return False


def _teardown_strategy_thread(entry):
    """Common cleanup for strategy runner threads."""
    LogCapture._local.log_queue = None
    LogCapture._local.log_history = None
    entry['running'] = False
    entry['log_queue'].put("__STOPPED__")


def run_strategy(sid, params):
    entry = strategies[sid]
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        s = DeltaNeutralStrategy(
            asset=params.get('asset', 'BTC'),
            expiry_date=params['expiry_date'],
            target_delta=float(params['target_delta']),
            delta_tolerance=float(params['delta_tolerance']),
            lot_size=int(params['lot_size']),
            premium_threshold=float(params['premium_threshold']) / 100,
            target_pnl=float(params['target_pnl']),
            max_adjustments=int(params['max_adjustments']),
            monitoring_interval=int(params['monitoring_interval']),
        )

        entry['strategy'] = s
        entry['running'] = True

        if not s.initialize():
            entry['log_queue'].put("✗ Strategy initialization failed")
            s.ws_manager.stop()
            entry['running'] = False
            return

        # Save legs to DB so they survive restart
        _save_dn_legs(sid, s)

        # Hook: save legs after each adjustment
        _orig_adjust = s.adjust_position
        def _hooked_adjust(*a, **kw):
            _orig_adjust(*a, **kw)
            _save_dn_legs(sid, s)
        s.adjust_position = _hooked_adjust

        s.monitor_and_adjust()
    except Exception as e:
        entry['log_queue'].put(f"✗ Error: {e}")
        if entry.get('strategy'):
            entry['strategy'].close_all_positions()
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy.running:
            pnl = strategy.cumulative_realized_pnl
            adj = strategy.adjustment_count
            _save_dn_legs(sid, strategy)
            record_end(sid, pnl, adj)
            update_tracked(sid, status='completed', pnl=round(pnl, 2),
                           exit_reason='intentional_close')
            strategy.ws_manager.stop()
        elif not strategy:
            logger.warning(f"[deploy] DN {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] DN {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
            _save_dn_legs(sid, strategy)
            strategy.ws_manager.stop()
        _teardown_strategy_thread(entry)


# ── Old template routes removed — React frontend serves all pages ──


# ── Profile API ──

def get_profile_creds(profile_id):
    """Get API credentials + broker from a profile, or fall back to user's default keys."""
    uid = current_user_id()
    if profile_id:
        p = get_profile(int(profile_id), uid)
        if p:
            return p['api_key'], p['api_secret'], p['name'], p.get('broker', 'demo')
    user = get_user(uid)
    if user and user.get('api_key') and user.get('api_secret'):
        return user['api_key'], user['api_secret'], 'Default', 'demo'
    return None, None, None, None


@app.route('/api/profiles')
@login_required
def api_profiles():
    return jsonify(profiles=get_profiles(current_user_id()))


@app.route('/api/brokers')
@login_required
def api_brokers():
    from config import BROKERS
    return jsonify(brokers=[
        {'id': k, 'name': mod.BROKER_NAME}
        for k, mod in BROKERS.items()
    ])


@app.route('/api/profiles', methods=['POST'])
@login_required
def api_create_profile():
    d = request.json
    name = (d.get('name') or '').strip()
    api_key = (d.get('api_key') or '').strip()
    api_secret = (d.get('api_secret') or '').strip()
    broker = (d.get('broker') or 'demo').strip()
    if not name or not api_key:
        return jsonify(error="Name and API key are required"), 400
    if not api_secret and broker != 'groww':
        return jsonify(error="API secret is required"), 400
    create_profile(current_user_id(), name, api_key, api_secret, broker)
    return jsonify(status="created")


@app.route('/api/profiles/<int:pid>', methods=['PUT'])
@login_required
def api_update_profile(pid):
    d = request.json
    update_profile(pid, current_user_id(), d.get('name',''), d.get('api_key',''), d.get('api_secret',''), d.get('broker', 'demo'))
    return jsonify(status="updated")


@app.route('/api/profiles/<int:pid>', methods=['DELETE'])
@login_required
def api_delete_profile(pid):
    delete_profile(pid, current_user_id())
    return jsonify(status="deleted")


@app.route('/api/test-connection')
@login_required
def api_test_connection():
    """Test if an API profile can connect to the broker."""
    from config import set_thread_credentials
    api_key, api_secret, _, broker = get_profile_creds(request.args.get('profile_id'))
    if not api_key:
        return jsonify(success=False, error="No keys")
    set_thread_credentials(api_key, api_secret, broker)
    try:
        if broker == 'groww':
            from api.groww import check_connection
            ok = check_connection(api_key, api_secret)
        else:
            ok = check_api_connection()
        return jsonify(success=ok)
    except Exception:
        return jsonify(success=False)


# ── Strategy Routes (per-user isolated) ──

@app.route('/api/dashboard/live-pnl')
@login_required
def dashboard_live_pnl():
    """SSE endpoint streaming real-time aggregated P&L for all active strategies."""
    uid = current_user_id()
    import json as _json

    _last_persist = [0]  # mutable ref for closure

    def generate():
        while True:
            try:
                active_pnls = []
                total_live_pnl = 0.0

                with _state_lock:
                    for sid, e in strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.total_pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Delta Neutral', 'pnl': pnl})

                    for sid, e in weekly_dn_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Weekly DN', 'pnl': pnl, 'weeks': s.weeks_traded})

                    for sid, e in strangle_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Daily Strangle', 'pnl': pnl})

                    for sid, e in portfolio_strangle_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Portfolio Strangle', 'pnl': pnl})

                    for sid, e in ema_spread_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'EMA Spread', 'pnl': pnl})

                    for sid, e in ema_spread_scheduled_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'EMA Spread Scheduled', 'pnl': pnl})

                    for sid, e in ema_spread_v2_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'EMA Spread V2', 'pnl': pnl})

                    for sid, e in ema_trend_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'EMA Trend', 'pnl': pnl})

                    for sid, e in dual_momentum_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Dual Momentum', 'pnl': pnl})

                    for sid, e in pivot_st_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Pivot SuperTrend', 'pnl': pnl})

                    for sid, e in hybrid_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Hybrid', 'pnl': pnl})

                    for sid, e in iv_crush_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.total_pnl, 4)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'IV Crush', 'pnl': pnl})

                    for sid, e in _futures_traders.items():
                        if e.get('user_id') != uid or not e['trader'].running:
                            continue
                        pnl = round(e['trader'].pnl, 4)
                        total_live_pnl += pnl
                        active_pnls.append({'sid': sid, 'name': 'Futures Signal', 'pnl': pnl})

                    for sid, e in nse_strangle_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 2)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'NSE Strangle', 'pnl': pnl})

                    for sid, e in nse_dn_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 2)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'NSE Delta Neutral', 'pnl': pnl})

                    for sid, e in nse_ema_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 2)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'NSE EMA Spread', 'pnl': pnl})

                    for sid, e in nse_dual_momentum_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 2)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'NSE Dual Momentum', 'pnl': pnl})

                    for sid, e in nse_sector_options_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 2)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'NSE Sector Options', 'pnl': pnl})

                    for sid, e in crypto_futures_strategies.items():
                        if e.get('user_id') != uid or not e.get('running'):
                            continue
                        s = e.get('strategy')
                        if s:
                            pnl = round(s.pnl, 2)
                            total_live_pnl += pnl
                            active_pnls.append({'sid': sid, 'name': 'Crypto Scanner Futures', 'pnl': pnl})

                    # One-shot Option Chain / Strategy Builder deploys (StrategyMonitor)
                    for sid, e in active_monitors.items():
                        if e.get('user_id') != uid:
                            continue
                        mon = e.get('monitor')
                        if not mon or not mon.running:
                            continue
                        pnl = round(mon.current_pnl, 4)
                        total_live_pnl += pnl
                        nm = (all_tracked.get(sid) or {}).get('name') or 'Strategy Builder'
                        active_pnls.append({'sid': sid, 'name': nm, 'pnl': pnl})

                # Recurring Strategy Builder (priced outside the lock, per-strategy broker)
                for sid, (pnl, _cum) in _builder_live_pnls(uid).items():
                    total_live_pnl += pnl
                    nm = (all_tracked.get(sid) or {}).get('name') or 'Strategy Builder (Recurring)'
                    active_pnls.append({'sid': sid, 'name': nm, 'pnl': pnl})

                for rs in registry.get_running(uid):
                    pnl = round(rs.current_pnl, 4)
                    total_live_pnl += pnl
                    active_pnls.append({'sid': rs.sid, 'name': rs.name, 'pnl': pnl})

                payload = _json.dumps({
                    'timestamp': datetime.now(timezone.utc).isoformat(),
                    'total_live_pnl': round(total_live_pnl, 4),
                    'active_count': len(active_pnls),
                    'strategies': active_pnls,
                })
                yield f"data: {payload}\n\n"

                # Persist snapshots to DB every 30 seconds
                now_ts = time.time()
                if now_ts - _last_persist[0] >= 30 and active_pnls:
                    _last_persist[0] = now_ts
                    try:
                        for s in active_pnls:
                            save_pnl_snapshot(uid, s['sid'], s['pnl'])
                            # Keep all_tracked in sync so /dashboard reflects live P&L
                            with _state_lock:
                                if s['sid'] in all_tracked:
                                    all_tracked[s['sid']]['pnl'] = s['pnl']
                        # Also save aggregated total as a special "dashboard" entry
                        save_pnl_snapshot(uid, f"_dashboard_{uid}", total_live_pnl)
                        # Update DB pnl field for each strategy so it survives restart
                        for s in active_pnls:
                            try:
                                update_strategy_db(s['sid'], pnl=round(s['pnl'], 4))
                            except Exception:
                                pass
                    except Exception:
                        pass
            except Exception:
                yield f": heartbeat\n\n"

            time.sleep(5)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/dashboard')
@login_required
def api_dashboard():
    """Compute dashboard stats from trade history + DB."""
    uid = current_user_id()
    all_history = get_history()
    with _state_lock:
        user_sids = {sid for sid, e in strategies.items() if e.get('user_id') == uid}
        user_sids.update(sid for sid, t in all_tracked.items() if t.get('user_id') == uid)
    user_sids.update(s.sid for s in registry.get_user_strategies(uid))
    trades = [t for t in all_history if t.get('sid') in user_sids or t.get('user_id') == uid]

    # Include DB-tracked strategies not in trade history
    trade_sids = {t.get('sid') for t in trades}
    with _state_lock:
        for sid, t in all_tracked.items():
            if t.get('user_id') != uid or sid in trade_sids:
                continue
            trades.append({
                'sid': sid, 'user_id': uid, 'status': t.get('status', 'running'),
                'started_at': t.get('started_at', ''), 'ended_at': None,
                'pnl': t.get('pnl', 0), 'params': t.get('details', {}),
                'adjustments': 0,
            })

    # Also include completed/closed strategies from DB not yet in trades
    try:
        import json as _json
        conn = get_db()
        db_rows = conn.execute('SELECT * FROM live_strategies WHERE user_id=?', (uid,)).fetchall()
        conn.close()
        for r in db_rows:
            d = dict(r)
            if d['sid'] in trade_sids or d['sid'] in {t.get('sid') for t in trades}:
                continue
            trades.append({
                'sid': d['sid'], 'user_id': uid, 'status': d['status'],
                'started_at': d['started_at'], 'ended_at': None,
                'pnl': d.get('pnl', 0) or 0,
                'params': _json.loads(d.get('details') or '{}'),
                'adjustments': d.get('adjustment_count', 0),
            })
    except Exception:
        pass

    # Inject live PnL for running strategies into trade list
    _builder_pnls = _builder_live_pnls(uid)
    with _state_lock:
        for t in trades:
            sid = t.get('sid')
            if t.get('status') == 'running':
                # Check active monitors (Option Chain / Strategy Builder)
                if sid in active_monitors and active_monitors[sid].get('user_id') == uid:
                    mon = active_monitors[sid]['monitor']
                    t['pnl'] = round(mon.current_pnl, 2)
                    if not mon.running:
                        t['status'] = 'completed'
                # Check old strategies dict (Delta Neutral)
                elif sid in strategies and strategies[sid].get('strategy'):
                    t['pnl'] = round(strategies[sid]['strategy'].total_pnl, 2)
                # Check IV Crush
                elif sid in iv_crush_strategies and iv_crush_strategies[sid].get('strategy'):
                    t['pnl'] = round(iv_crush_strategies[sid]['strategy'].total_pnl, 2)
                # Check Call Ratio
                elif sid in call_ratio_strategies and call_ratio_strategies[sid].get('strategy'):
                    t['pnl'] = round(call_ratio_strategies[sid]['strategy'].total_pnl, 2)
                # Check OI Strategy
                elif sid in oi_strategies and oi_strategies[sid].get('strategy'):
                    s = oi_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                # Check Weekly DN
                elif sid in weekly_dn_strategies and weekly_dn_strategies[sid].get('strategy'):
                    s = weekly_dn_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                # Check EMA Spread
                elif sid in ema_spread_strategies and ema_spread_strategies[sid].get('strategy'):
                    s = ema_spread_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check EMA Spread Scheduled
                elif sid in ema_spread_scheduled_strategies and ema_spread_scheduled_strategies[sid].get('strategy'):
                    s = ema_spread_scheduled_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check EMA Spread V2
                elif sid in ema_spread_v2_strategies and ema_spread_v2_strategies[sid].get('strategy'):
                    s = ema_spread_v2_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check EMA Trend
                elif sid in ema_trend_strategies and ema_trend_strategies[sid].get('strategy'):
                    s = ema_trend_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check Dual Momentum
                elif sid in dual_momentum_strategies and dual_momentum_strategies[sid].get('strategy'):
                    s = dual_momentum_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check Daily Strangle
                elif sid in strangle_strategies and strangle_strategies[sid].get('strategy'):
                    s = strangle_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                # Check Pivot SuperTrend
                elif sid in pivot_st_strategies and pivot_st_strategies[sid].get('strategy'):
                    s = pivot_st_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check Portfolio Strangle
                elif sid in portfolio_strangle_strategies and portfolio_strangle_strategies[sid].get('strategy'):
                    s = portfolio_strangle_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 4)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 4)
                # Check Hybrid Switch
                elif sid in hybrid_strategies and hybrid_strategies[sid].get('strategy'):
                    s = hybrid_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                # Check NSE Strangle
                elif sid in nse_strangle_strategies and nse_strangle_strategies[sid].get('strategy'):
                    s = nse_strangle_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                # Check NSE Delta Neutral
                elif sid in nse_dn_strategies and nse_dn_strategies[sid].get('strategy'):
                    s = nse_dn_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_realized_pnl, 2)
                # Check NSE EMA Spread
                elif sid in nse_ema_strategies and nse_ema_strategies[sid].get('strategy'):
                    s = nse_ema_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                # Check NSE Dual Momentum
                elif sid in nse_dual_momentum_strategies and nse_dual_momentum_strategies[sid].get('strategy'):
                    s = nse_dual_momentum_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                elif sid in nse_sector_options_strategies and nse_sector_options_strategies[sid].get('strategy'):
                    s = nse_sector_options_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                elif sid in crypto_futures_strategies and crypto_futures_strategies[sid].get('strategy'):
                    s = crypto_futures_strategies[sid]['strategy']
                    t['pnl'] = round(s.pnl, 2)
                    t['cumulative_pnl'] = round(s.cumulative_pnl, 2)
                elif sid in _builder_pnls:
                    t['pnl'], t['cumulative_pnl'] = _builder_pnls[sid]
                # Check unified tracker
                rs = registry.get(sid)
                if rs and rs.running:
                    t['pnl'] = rs.current_pnl

        completed = [t for t in trades if t.get('status') == 'completed']
        running_count = sum(1 for sid, e in strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in active_monitors.items() if e.get('user_id') == uid and e['monitor'].running)
        running_count += sum(1 for sid, e in iv_crush_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in call_ratio_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in oi_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in weekly_dn_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in ema_spread_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in ema_spread_scheduled_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in ema_spread_v2_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in ema_trend_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in dual_momentum_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in strangle_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in nse_strangle_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in nse_dn_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in nse_ema_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in nse_dual_momentum_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in nse_sector_options_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in crypto_futures_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in pivot_st_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in portfolio_strangle_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in hybrid_strategies.items() if e.get('user_id') == uid and e.get('running'))
        running_count += sum(1 for sid, e in _futures_traders.items() if e.get('user_id') == uid and e['trader'].running)
        running_count += sum(1 for sid, e in builder_scheduler_strategies.items() if e.get('user_id') == uid and e.get('running'))
    running_count += len(registry.get_running(uid))
    pnls = [t.get('pnl', 0) for t in completed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    total_pnl = sum(pnls)

    # Add live P&L from running strategies
    live_pnl = 0.0
    running_trades = [t for t in trades if t.get('status') == 'running']
    for t in running_trades:
        live_pnl += t.get('pnl', 0)
    total_pnl += live_pnl

    # P&L over time for chart — sorted by end date, deduplicated per day
    completed_sorted = sorted(completed, key=lambda t: t.get('ended_at') or t.get('started_at', ''))
    pnl_by_date = {}
    cumulative = 0
    for t in completed_sorted:
        cumulative += t.get('pnl', 0)
        date_key = (t.get('ended_at') or t.get('started_at', ''))[:10]
        pnl_by_date[date_key] = round(cumulative, 2)

    # Add today's live P&L to the chart so it reflects real-time
    if live_pnl != 0:
        today_key = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        pnl_by_date[today_key] = round(cumulative + live_pnl, 2)

    pnl_series = [{'date': d, 'pnl': p} for d, p in pnl_by_date.items()]

    # Asset allocation from params
    asset_counts = {}
    for t in trades:
        asset = t.get('params', {}).get('asset', 'BTC')
        asset_counts[asset] = asset_counts.get(asset, 0) + 1

    return jsonify(
        total_pnl=round(total_pnl, 2),
        open_positions=running_count,
        total_trades=len(completed),
        win_rate=round(len(wins)/len(completed)*100, 2) if completed else 0,
        avg_gain=round(sum(wins)/len(wins), 2) if wins else 0,
        avg_loss=round(sum(losses)/len(losses), 2) if losses else 0,
        big_win=round(max(wins), 2) if wins else 0,
        big_loss=round(min(losses), 2) if losses else 0,
        max_drawdown=round(min(pnls), 2) if pnls else 0,
        profitable_trades=len(wins),
        losing_trades=len(losses),
        pnl_series=pnl_series,
        asset_allocation=asset_counts,
        recent_trades=trades[-20:][::-1],
    )


PEER_PORT = os.environ.get('ALGOX_PEER_PORT', '')  # Set by deploy script to old instance port


def _fetch_peer_strategies(uid, token):
    """Fetch running strategies from the peer (old) instance."""
    if not PEER_PORT:
        return []
    try:
        import requests as req
        r = req.get(f'http://127.0.0.1:{PEER_PORT}/api/strategies',
                     headers={'Authorization': f'Bearer {token}'}, timeout=3)
        if r.ok:
            return r.json().get('strategies', [])
    except Exception:
        pass
    return []


def _bind_groww_ctx(details, asset):
    """Point this request thread at the strategy's Groww profile so Groww LTP calls
    authenticate (request threads otherwise default to the demo broker)."""
    if asset in ('BTC', 'ETH') or not details:
        return
    try:
        from config import set_thread_credentials
        k, sec, _n, brk = get_profile_creds(details.get('profile_id'))
        if brk == 'groww' and k:
            set_thread_credentials(k, sec, 'groww')
    except Exception as e:
        logger.warning(f"Groww ctx bind failed: {e}")


@app.route('/api/strategies')
@login_required
def api_all_strategies():
    """Return all tracked strategies for the current user with live PnL."""
    uid = current_user_id()
    from api.live_pnl import compute_live_legs
    result = []
    with _state_lock:
        for sid, t in list(all_tracked.items()):
            if t['user_id'] != uid:
                continue
            entry = dict(t)
            if entry['status'] in ('completed', 'closed'):
                continue  # Don't show finished strategies on main page
            if entry['status'] in ('running', 'open (no monitor)'):
                if sid in strategies and strategies[sid].get('strategy'):
                    s = strategies[sid]['strategy']
                    entry['pnl'] = round(getattr(s, 'total_pnl', 0), 2)
                    if not s.running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.cumulative_realized_pnl, 2))
                        continue
                elif sid in active_monitors:
                    mon = active_monitors[sid]['monitor']
                    entry['pnl'] = round(mon.current_pnl, 2)
                    if not mon.running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(mon.current_pnl, 2))
                        continue  # skip — just completed
                elif sid in iv_crush_strategies and iv_crush_strategies[sid].get('strategy'):
                    s = iv_crush_strategies[sid]['strategy']
                    entry['pnl'] = round(s.total_pnl, 2)
                    if not s.running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.total_pnl, 2))
                        continue
                elif sid in call_ratio_strategies and call_ratio_strategies[sid].get('strategy'):
                    s = call_ratio_strategies[sid]['strategy']
                    entry['pnl'] = round(s.total_pnl, 2)
                    if not s.running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.total_pnl, 2))
                        continue
                elif sid in oi_strategies and oi_strategies[sid].get('strategy'):
                    s = oi_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                elif sid in weekly_dn_strategies and weekly_dn_strategies[sid].get('strategy'):
                    s = weekly_dn_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                elif sid in ema_spread_strategies and ema_spread_strategies[sid].get('strategy'):
                    s = ema_spread_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                elif sid in ema_spread_scheduled_strategies and ema_spread_scheduled_strategies[sid].get('strategy'):
                    s = ema_spread_scheduled_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                elif sid in ema_spread_v2_strategies and ema_spread_v2_strategies[sid].get('strategy'):
                    s = ema_spread_v2_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                        continue
                elif sid in ema_trend_strategies and ema_trend_strategies[sid].get('strategy'):
                    s = ema_trend_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                        continue
                elif sid in dual_momentum_strategies and dual_momentum_strategies[sid].get('strategy'):
                    s = dual_momentum_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                        continue
                elif sid in strangle_strategies and strangle_strategies[sid].get('strategy'):
                    s = strangle_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                    # Include live legs for dashboard display
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'strike': l.get('strike', ''),
                             'type': l.get('type', ''), 'side': l.get('side', ''),
                             'size': l.get('size', 0), 'entry_price': round(l.get('entry_price', 0), 4),
                             'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 4),
                             'current_pnl': round(l.get('current_pnl', 0), 4),
                             'stopped': l.get('stopped', False),
                             'product_id': l.get('product_id')}
                            for l in s.legs
                        ]
                elif sid in nse_strangle_strategies and nse_strangle_strategies[sid].get('strategy'):
                    s = nse_strangle_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'strike': l.get('strike', ''),
                             'type': l.get('type', ''), 'side': l.get('side', ''),
                             'size': l.get('size', 0), 'entry_price': round(l.get('entry_price', 0), 2),
                             'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 2),
                             'current_pnl': round(l.get('current_pnl', 0), 2),
                             'stopped': l.get('stopped', False)}
                            for l in s.legs
                        ]
                elif sid in nse_dn_strategies and nse_dn_strategies[sid].get('strategy'):
                    s = nse_dn_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                    entry['legs'] = s.legs
                elif sid in nse_ema_strategies and nse_ema_strategies[sid].get('strategy'):
                    s = nse_ema_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                    entry['legs'] = s.legs
                elif sid in nse_dual_momentum_strategies and nse_dual_momentum_strategies[sid].get('strategy'):
                    s = nse_dual_momentum_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'side': l.get('side', ''),
                             'type': 'long' if l.get('side') == 'buy' else 'short',
                             'qty': l.get('qty', 0), 'size': l.get('size', 0),
                             'entry_price': round(l.get('entry_price', 0), 2),
                             'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 2),
                             'current_pnl': round(l.get('current_pnl', 0), 2),
                             'stopped': l.get('stopped', False)}
                            for l in s.legs
                        ]
                elif sid in nse_sector_options_strategies and nse_sector_options_strategies[sid].get('strategy'):
                    s = nse_sector_options_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.cumulative_pnl, 2))
                        continue
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'side': 'buy', 'type': l.get('type', ''),
                             'strike': l.get('strike', ''), 'qty': l.get('qty', 0), 'size': l.get('size', 0),
                             'entry_price': round(l.get('entry_price', 0), 2),
                             'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 2),
                             'current_pnl': round(l.get('current_pnl', 0), 2), 'stopped': False}
                            for l in s.legs if not l.get('stopped')
                        ]
                elif sid in crypto_futures_strategies and crypto_futures_strategies[sid].get('strategy'):
                    s = crypto_futures_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.cumulative_pnl, 2))
                        continue
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l['symbol'], 'side': l['side'], 'type': 'long' if l['side'] == 'buy' else 'short',
                             'strike': '', 'qty': l['lots'], 'size': l['lots'],
                             'entry_price': l['entry_price'], 'current_mark': l.get('current_mark', l['entry_price']),
                             'current_pnl': round(l.get('current_pnl', 0), 2), 'stopped': False}
                            for l in s.legs
                        ]
                elif sid in pivot_st_strategies and pivot_st_strategies[sid].get('strategy'):
                    s = pivot_st_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                        continue
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'strike': l.get('strike', ''),
                             'type': l.get('type', ''), 'side': l.get('side', ''),
                             'size': l.get('size', 0), 'entry_price': round(l.get('entry_price', 0), 4),
                             'signal': l.get('signal', ''),
                             'product_id': l.get('product_id')}
                            for l in s.legs
                        ]
                elif sid in portfolio_strangle_strategies and portfolio_strangle_strategies[sid].get('strategy'):
                    s = portfolio_strangle_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 4)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 4))
                        continue
                    # Include live legs for dashboard display
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'strike': l.get('strike', ''),
                             'type': l.get('type', ''), 'side': l.get('side', ''),
                             'size': l.get('size', 0), 'entry_price': round(l.get('entry_price', 0), 4),
                             'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 4),
                             'current_pnl': round(l.get('current_pnl', 0), 4),
                             'stopped': l.get('stopped', False),
                             'product_id': l.get('product_id')}
                            for l in s.legs
                        ]
                elif sid in hybrid_strategies and hybrid_strategies[sid].get('strategy'):
                    s = hybrid_strategies[sid]['strategy']
                    entry['pnl'] = round(s.pnl, 2)
                    if not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.pnl, 2))
                        continue
                    # Include live legs for dashboard display
                    with s._legs_lock:
                        entry['legs'] = [
                            {'symbol': l.get('symbol', ''), 'strike': l.get('strike', ''),
                             'type': l.get('type', ''), 'side': l.get('side', ''),
                             'size': l.get('size', 0), 'entry_price': round(l.get('entry_price', 0), 4),
                             'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 4),
                             'current_pnl': round(l.get('current_pnl', 0), 4),
                             'active': l.get('active', True),
                             'product_id': l.get('product_id')}
                            for l in s.legs
                        ]
                elif sid in _futures_traders:
                    trader = _futures_traders[sid]['trader']
                    if not trader.running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed')
                        continue
                    entry['running'] = True
                    # Realized + open P&L at the trader's own last mark (priced on the trader thread,
                    # i.e. the profile's venue; this request thread would default to the testnet).
                    entry['pnl'] = round(trader.pnl, 2)
                    entry['cumulative_pnl'] = round(trader.cumulative_pnl, 2)
                    entry['legs'] = trader.legs_view()
                elif sid in builder_scheduler_strategies and builder_scheduler_strategies[sid].get('strategy'):
                    s = builder_scheduler_strategies[sid]['strategy']
                    if not builder_scheduler_strategies[sid].get('running', False) or not s._running:
                        entry['status'] = 'completed'
                        update_tracked(sid, status='completed', pnl=round(s.cumulative_pnl, 2))
                        continue
                    try:
                        from config import set_thread_credentials, set_thread_broker
                        if getattr(s, '_api_key', None):
                            set_thread_credentials(s._api_key, s._api_secret, getattr(s, '_broker', None))
                        elif getattr(s, '_broker', None):
                            set_thread_broker(s._broker)
                    except Exception:
                        pass
                    st = s.status()
                    entry['pnl'] = round(st.get('total_pnl', 0), 2)
                    entry['legs'] = st.get('legs', [])
                else:
                    # No monitor — compute live P&L from legs
                    raw_legs = entry.get('details', {}).get('legs', [])
                    asset = entry.get('details', {}).get('asset', 'BTC')
                    if raw_legs:
                        _bind_groww_ctx(entry.get('details'), asset)
                        _, pnl = compute_live_legs(raw_legs, asset)
                        entry['pnl'] = pnl
            result.append(entry)

    # Merge strategies from unified tracker (only running)
    for ts in registry.get_user_strategies(uid):
        if ts.sid not in {s['sid'] for s in result}:
            if not ts.running and ts.status in ('completed', 'closed'):
                continue
            st = ts.get_status()
            st.pop('logs', None)
            result.append(st)

    # Merge running strategies from peer (old) instance
    token = request.headers.get('Authorization', '').replace('Bearer ', '')
    peer = _fetch_peer_strategies(uid, token)
    local_sids = {s['sid'] for s in result}
    for ps in peer:
        if ps['sid'] not in local_sids:
            ps['_peer'] = True
            result.append(ps)

    return jsonify(strategies=result)


@app.route('/api/strategies/<sid>/close', methods=['POST'])
@login_required
def api_close_strategy(sid):
    """Close a single strategy by sid."""
    uid = current_user_id()

    # If not local, proxy to peer
    with _state_lock:
        found = sid in all_tracked
    if not found and PEER_PORT:
        try:
            import requests as req
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            r = req.post(f'http://127.0.0.1:{PEER_PORT}/api/strategies/{sid}/close',
                         headers={'Authorization': f'Bearer {token}'}, timeout=10)
            return jsonify(r.json()), r.status_code
        except Exception:
            return jsonify(error="Not found"), 404

    with _state_lock:
        if sid not in all_tracked or all_tracked[sid]['user_id'] != uid:
            return jsonify(error="Not found"), 404

    from config import set_thread_credentials
    from api.orders import place_order

    # Resolve profile_id from whichever source has it
    with _state_lock:
        profile_id = None
        if sid in strategies:
            profile_id = strategies[sid].get('profile_id')
        elif sid in active_monitors:
            profile_id = active_monitors[sid].get('profile_id')
        elif sid in iv_crush_strategies:
            profile_id = iv_crush_strategies[sid].get('profile_id')
        elif sid in call_ratio_strategies:
            profile_id = call_ratio_strategies[sid].get('profile_id')
        elif sid in oi_strategies:
            profile_id = oi_strategies[sid].get('profile_id')
        elif sid in weekly_dn_strategies:
            profile_id = weekly_dn_strategies[sid].get('profile_id')
        elif sid in ema_spread_strategies:
            profile_id = ema_spread_strategies[sid].get('profile_id')
        elif sid in ema_spread_scheduled_strategies:
            profile_id = ema_spread_scheduled_strategies[sid].get('profile_id')
        elif sid in ema_spread_v2_strategies:
            profile_id = ema_spread_v2_strategies[sid].get('profile_id')
        elif sid in ema_trend_strategies:
            profile_id = ema_trend_strategies[sid].get('profile_id')
        elif sid in dual_momentum_strategies:
            profile_id = dual_momentum_strategies[sid].get('profile_id')
        elif sid in nse_ema_strategies:
            profile_id = nse_ema_strategies[sid].get('profile_id')
        elif sid in nse_dn_strategies:
            profile_id = nse_dn_strategies[sid].get('profile_id')
        elif sid in nse_dual_momentum_strategies:
            profile_id = nse_dual_momentum_strategies[sid].get('profile_id')
        elif sid in nse_sector_options_strategies:
            profile_id = nse_sector_options_strategies[sid].get('profile_id')
        elif sid in crypto_futures_strategies:
            profile_id = crypto_futures_strategies[sid].get('profile_id')
        elif sid in strangle_strategies:
            profile_id = strangle_strategies[sid].get('profile_id')
        elif sid in pivot_st_strategies:
            profile_id = pivot_st_strategies[sid].get('profile_id')
        elif sid in portfolio_strangle_strategies:
            profile_id = portfolio_strangle_strategies[sid].get('profile_id')
        elif sid in hybrid_strategies:
            profile_id = hybrid_strategies[sid].get('profile_id')
        if not profile_id:
            rs = registry.get(sid)
            if rs:
                profile_id = rs.profile_id
        if not profile_id and all_tracked.get(sid, {}).get('details', {}).get('profile_id'):
            profile_id = all_tracked[sid]['details']['profile_id']

    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    logger.info(f"[close] sid={sid} profile_id={profile_id} broker={broker}")
    if api_key:
        set_thread_credentials(api_key, api_secret, broker)

    closed = False
    # Delta Neutral strategy
    if sid in strategies:
        e = strategies[sid]
        if e.get('strategy'):
            e['strategy'].running = False
            e['strategy'].close_all_positions()
            closed = True
    # IV Crush strategy
    if not closed and sid in iv_crush_strategies:
        ic = iv_crush_strategies[sid]
        if ic.get('strategy'):
            ic['strategy'].running = False
            ic['strategy'].close_all()
            closed = True
    # Call Ratio strategy
    if not closed and sid in call_ratio_strategies:
        cr = call_ratio_strategies[sid]
        if cr.get('strategy'):
            cr['strategy'].running = False
            cr['strategy'].close_all()
            closed = True
    # OI Strategy
    if not closed and sid in oi_strategies:
        oi = oi_strategies[sid]
        if oi.get('strategy'):
            oi['strategy'].close_all()
        closed = True
    # Weekly DN
    if not closed and sid in weekly_dn_strategies:
        wdn = weekly_dn_strategies[sid]
        if wdn.get('strategy'):
            wdn['strategy'].close_all()
        closed = True
    # EMA Spread
    if not closed and sid in ema_spread_strategies:
        ecs = ema_spread_strategies[sid]
        if ecs.get('strategy'):
            try:
                ecs['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] EMA Spread {sid} close_all error: {e}")
        closed = True
    # EMA Spread Scheduled
    if not closed and sid in ema_spread_scheduled_strategies:
        ecs = ema_spread_scheduled_strategies[sid]
        if ecs.get('strategy'):
            try:
                ecs['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] EMA Spread Scheduled {sid} close_all error: {e}")
        closed = True
    # EMA Spread V2
    if not closed and sid in ema_spread_v2_strategies:
        ecs = ema_spread_v2_strategies[sid]
        if ecs.get('strategy'):
            try:
                ecs['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] EMA Spread V2 {sid} close_all error: {e}")
        closed = True
    # EMA Trend
    if not closed and sid in ema_trend_strategies:
        etf = ema_trend_strategies[sid]
        if etf.get('strategy'):
            try:
                etf['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] EMA Trend {sid} close_all error: {e}")
        closed = True
    # Dual Momentum
    if not closed and sid in dual_momentum_strategies:
        dmb = dual_momentum_strategies[sid]
        if dmb.get('strategy'):
            try:
                dmb['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] Dual Momentum {sid} close_all error: {e}")
        closed = True
    # NSE EMA Spread
    if not closed and sid in nse_ema_strategies:
        nes = nse_ema_strategies[sid]
        if nes.get('strategy'):
            try:
                nes['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] NSE EMA {sid} close_all error: {e}")
        closed = True
    # NSE Delta Neutral
    if not closed and sid in nse_dn_strategies:
        ndn = nse_dn_strategies[sid]
        if ndn.get('strategy'):
            try:
                ndn['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] NSE DN {sid} close_all error: {e}")
        closed = True
    # NSE Dual Momentum
    if not closed and sid in nse_dual_momentum_strategies:
        ndm = nse_dual_momentum_strategies[sid]
        if ndm.get('strategy'):
            try:
                ndm['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] NSE Dual Momentum {sid} close_all error: {e}")
        closed = True
    # NSE Sector Options (paper)
    if not closed and sid in nse_sector_options_strategies:
        nso = nse_sector_options_strategies[sid]
        if nso.get('strategy'):
            try:
                nso['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] NSE Sector Options {sid} close_all error: {e}")
        nso['running'] = False
        closed = True
    # Crypto Scanner Futures (paper / live)
    if not closed and sid in crypto_futures_strategies:
        cfs = crypto_futures_strategies[sid]
        if cfs.get('strategy'):
            try:
                cfs['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] Crypto Scanner Futures {sid} close_all error: {e}")
        cfs['running'] = False
        closed = True
    # Daily Strangle
    if not closed and sid in strangle_strategies:
        st = strangle_strategies[sid]
        if st.get('strategy'):
            try:
                st['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] Strangle {sid} close_all error: {e}")
        closed = True
    # Pivot SuperTrend
    if not closed and sid in pivot_st_strategies:
        pst = pivot_st_strategies[sid]
        if pst.get('strategy'):
            try:
                pst['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] PivotST {sid} close_all error: {e}")
        closed = True
    # Portfolio Strangle
    if not closed and sid in portfolio_strangle_strategies:
        ps = portfolio_strangle_strategies[sid]
        if ps.get('strategy'):
            try:
                ps['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] Portfolio Strangle {sid} close_all error: {e}")
        closed = True
    # Hybrid Switch
    if not closed and sid in hybrid_strategies:
        hs = hybrid_strategies[sid]
        if hs.get('strategy'):
            try:
                hs['strategy'].close_all()
            except Exception as e:
                logger.error(f"[close] Hybrid {sid} close_all error: {e}")
        closed = True
    # Option Chain monitor
    if not closed and sid in active_monitors:
        active_monitors[sid]['monitor'].stop()
        closed = True
    # TrackedStrategy (registry)
    if not closed:
        rs = registry.get(sid)
        if rs and rs.user_id == uid:
            rs.close()
            closed = True
    # Fallback — close positions by reversing each leg
    if not closed and api_key:
        details = all_tracked.get(sid, {}).get('details', {})
        placed_legs = details.get('legs', [])
        if isinstance(placed_legs, list) and placed_legs:
            failed = []
            for leg in placed_legs:
                try:
                    close_side = 'buy' if leg['side'] == 'sell' else 'sell'
                    result = place_order(leg['product_id'], leg['symbol'], int(leg['size']), close_side)
                    if result is None:
                        failed.append(leg.get('symbol', 'unknown'))
                except Exception as e:
                    failed.append(f"{leg.get('symbol')}: {e}")
            if failed:
                return jsonify(success=False, error=f"Failed to close: {', '.join(failed)}"), 500
            closed = True
    # Futures Signal trader
    if not closed and sid in _futures_traders:
        _futures_traders[sid]['trader'].stop()
        closed = True

    if not closed:
        return jsonify(success=False, error="Failed to close strategy"), 500

    update_tracked(sid, status='closed', exit_reason='user_closed')
    # Clean up position tracker
    try:
        tracked_details = all_tracked.get(sid, {}).get('details', {})
        if isinstance(tracked_details, str):
            import json as _j
            tracked_details = _j.loads(tracked_details)
        tracked_legs = tracked_details.get('legs', []) if isinstance(tracked_details, dict) else []
        if isinstance(tracked_legs, str):
            import json as _j
            tracked_legs = _j.loads(tracked_legs)
        if isinstance(tracked_legs, list):
            for leg in tracked_legs:
                if isinstance(leg, dict) and leg.get('product_id'):
                    position_tracker.close(uid, leg['product_id'])
    except Exception as e:
        logger.warning(f"[close] position_tracker cleanup error for {sid}: {e}")
    return jsonify(success=True, status='closed')


@app.route('/api/strategies/close-all', methods=['POST'])
@login_required
def api_close_all_strategies():
    """Close all running strategies for the current user."""
    uid = current_user_id()
    from config import set_thread_credentials
    closed_count = 0

    with _state_lock:
        items_to_close = [(sid, dict(t)) for sid, t in all_tracked.items()
                          if t['user_id'] == uid and t['status'] in ('running', 'open (no monitor)')]

    for sid, t in items_to_close:

        # Resolve profile_id from all sources
        with _state_lock:
            profile_id = None
            if sid in strategies:
                profile_id = strategies[sid].get('profile_id')
            elif sid in active_monitors:
                profile_id = active_monitors[sid].get('profile_id')
            elif sid in iv_crush_strategies:
                profile_id = iv_crush_strategies[sid].get('profile_id')
            elif sid in call_ratio_strategies:
                profile_id = call_ratio_strategies[sid].get('profile_id')
            elif sid in oi_strategies:
                profile_id = oi_strategies[sid].get('profile_id')
            elif sid in weekly_dn_strategies:
                profile_id = weekly_dn_strategies[sid].get('profile_id')
            elif sid in ema_spread_strategies:
                profile_id = ema_spread_strategies[sid].get('profile_id')
            elif sid in ema_spread_scheduled_strategies:
                profile_id = ema_spread_scheduled_strategies[sid].get('profile_id')
            elif sid in ema_spread_v2_strategies:
                profile_id = ema_spread_v2_strategies[sid].get('profile_id')
            elif sid in ema_trend_strategies:
                profile_id = ema_trend_strategies[sid].get('profile_id')
            elif sid in dual_momentum_strategies:
                profile_id = dual_momentum_strategies[sid].get('profile_id')
            elif sid in nse_ema_strategies:
                profile_id = nse_ema_strategies[sid].get('profile_id')
            elif sid in nse_dn_strategies:
                profile_id = nse_dn_strategies[sid].get('profile_id')
            elif sid in nse_dual_momentum_strategies:
                profile_id = nse_dual_momentum_strategies[sid].get('profile_id')
            elif sid in nse_sector_options_strategies:
                profile_id = nse_sector_options_strategies[sid].get('profile_id')
            elif sid in crypto_futures_strategies:
                profile_id = crypto_futures_strategies[sid].get('profile_id')
            elif sid in strangle_strategies:
                profile_id = strangle_strategies[sid].get('profile_id')
            elif sid in pivot_st_strategies:
                profile_id = pivot_st_strategies[sid].get('profile_id')
            elif sid in portfolio_strangle_strategies:
                profile_id = portfolio_strangle_strategies[sid].get('profile_id')
            elif sid in hybrid_strategies:
                profile_id = hybrid_strategies[sid].get('profile_id')
            if not profile_id:
                rs = registry.get(sid)
                if rs:
                    profile_id = rs.profile_id
            if not profile_id and t.get('details', {}).get('profile_id'):
                profile_id = t['details']['profile_id']

        api_key, api_secret, _, broker = get_profile_creds(profile_id)
        if api_key:
            set_thread_credentials(api_key, api_secret, broker)

        closed = False
        if sid in strategies and strategies[sid].get('strategy'):
            strategies[sid]['strategy'].running = False
            strategies[sid]['strategy'].close_all_positions()
            closed = True
        if not closed and sid in iv_crush_strategies and iv_crush_strategies[sid].get('strategy'):
            iv_crush_strategies[sid]['strategy'].running = False
            iv_crush_strategies[sid]['strategy'].close_all()
            closed = True
        if not closed and sid in call_ratio_strategies and call_ratio_strategies[sid].get('strategy'):
            call_ratio_strategies[sid]['strategy'].running = False
            call_ratio_strategies[sid]['strategy'].close_all()
            closed = True
        if not closed and sid in oi_strategies:
            oi = oi_strategies[sid]
            if oi.get('strategy'):
                oi['strategy'].close_all()
            closed = True
        if not closed and sid in weekly_dn_strategies:
            wdn = weekly_dn_strategies[sid]
            if wdn.get('strategy'):
                wdn['strategy'].close_all()
            closed = True
        if not closed and sid in ema_spread_strategies:
            ecs = ema_spread_strategies[sid]
            if ecs.get('strategy'):
                ecs['strategy'].close_all()
            closed = True
        if not closed and sid in ema_spread_scheduled_strategies:
            ecs = ema_spread_scheduled_strategies[sid]
            if ecs.get('strategy'):
                ecs['strategy'].close_all()
            closed = True
        if not closed and sid in ema_spread_v2_strategies:
            ecs = ema_spread_v2_strategies[sid]
            if ecs.get('strategy'):
                ecs['strategy'].close_all()
            closed = True
        if not closed and sid in ema_trend_strategies:
            etf = ema_trend_strategies[sid]
            if etf.get('strategy'):
                etf['strategy'].close_all()
            closed = True
        if not closed and sid in dual_momentum_strategies:
            dmb = dual_momentum_strategies[sid]
            if dmb.get('strategy'):
                dmb['strategy'].close_all()
            closed = True
        if not closed and sid in nse_ema_strategies:
            nes = nse_ema_strategies[sid]
            if nes.get('strategy'):
                nes['strategy'].close_all()
            closed = True
        if not closed and sid in nse_dn_strategies:
            ndn = nse_dn_strategies[sid]
            if ndn.get('strategy'):
                ndn['strategy'].close_all()
            closed = True
        if not closed and sid in nse_dual_momentum_strategies:
            ndm = nse_dual_momentum_strategies[sid]
            if ndm.get('strategy'):
                ndm['strategy'].close_all()
            closed = True
        if not closed and sid in nse_sector_options_strategies:
            nso = nse_sector_options_strategies[sid]
            if nso.get('strategy'):
                nso['strategy'].close_all()
            nso['running'] = False
            closed = True
        if not closed and sid in crypto_futures_strategies:
            cfs = crypto_futures_strategies[sid]
            if cfs.get('strategy'):
                cfs['strategy'].close_all()
            cfs['running'] = False
            closed = True
        if not closed and sid in strangle_strategies:
            st = strangle_strategies[sid]
            if st.get('strategy'):
                st['strategy'].close_all()
            closed = True
        if not closed and sid in pivot_st_strategies:
            pst = pivot_st_strategies[sid]
            if pst.get('strategy'):
                pst['strategy'].close_all()
            closed = True
        if not closed and sid in portfolio_strangle_strategies:
            ps = portfolio_strangle_strategies[sid]
            if ps.get('strategy'):
                ps['strategy'].close_all()
            closed = True
        if not closed and sid in hybrid_strategies:
            hs = hybrid_strategies[sid]
            if hs.get('strategy'):
                hs['strategy'].close_all()
            closed = True
        if not closed and sid in active_monitors:
            active_monitors[sid]['monitor'].stop()
            closed = True
        if not closed:
            rs = registry.get(sid)
            if rs:
                rs.close()
                closed = True
        # Fallback — close by reversing legs
        if not closed and api_key:
            from api.orders import place_order
            placed_legs = t.get('details', {}).get('legs', [])
            if isinstance(placed_legs, list):
                for leg in placed_legs:
                    close_side = 'buy' if leg['side'] == 'sell' else 'sell'
                    place_order(leg['product_id'], leg['symbol'], int(leg['size']), close_side)

        update_tracked(sid, status='closed', exit_reason='user_closed')
        closed_count += 1

    return jsonify(closed=closed_count)


@app.route('/api/strategy-detail/<sid>')
@login_required
def api_strategy_detail(sid):
    uid = current_user_id()
    from api.live_pnl import compute_live_legs

    # Check in-memory tracked strategies
    with _state_lock:
        t = all_tracked.get(sid)
        if t:
            t = dict(t)
    if t and t['user_id'] == uid:
        entry = dict(t)
        asset = entry.get('details', {}).get('asset', 'BTC')
        live_legs = []
        logs = []
        pnl_history = []

        if sid in strategies and strategies[sid].get('strategy'):
            strat = strategies[sid]['strategy']
            entry['pnl'] = round(strat.total_pnl, 2)
            entry['realized_pnl'] = round(getattr(strat, 'realized_pnl', 0), 2)
            entry['unrealized_pnl'] = round(getattr(strat, 'unrealized_pnl', 0), 2)
            entry['adjustment_count'] = getattr(strat, 'adjustment_count', 0)
            entry['adjustment_history'] = getattr(strat, 'adjustment_history', [])
            entry['running'] = strategies[sid].get('running', False)
            logs = strategies[sid].get('log_history', [])
            for leg_name in ['call', 'put']:
                info = _leg_info(strat, leg_name)
                if info:
                    live_legs.append({
                        'symbol': info['symbol'], 'type': leg_name, 'strike': info['strike'],
                        'side': 'sell', 'size': info['size'], 'product_id': None,
                        'entry_price': info['entry'], 'current_mark': info['mark'],
                        'current_pnl': info['payoff'], 'delta': info['delta'],
                    })
        elif sid in iv_crush_strategies and iv_crush_strategies[sid].get('strategy'):
            ic = iv_crush_strategies[sid]
            strat = ic['strategy']
            entry['pnl'] = round(strat.total_pnl, 2)
            entry['realized_pnl'] = round(getattr(strat, 'realized_pnl', 0), 2)
            entry['unrealized_pnl'] = round(getattr(strat, 'unrealized_pnl', 0), 2)
            entry['running'] = ic.get('running', False)
            logs = ic.get('log_history', [])
            live_legs = _iv_crush_legs(strat)
            # Enrich with live marks
            for leg in live_legs:
                ws = strat.ws_manager.get_latest_price(leg['symbol'])
                mark = ws['mark_price'] if ws else leg['entry_price']
                d = -1  # short
                leg['current_mark'] = round(mark, 2)
                leg['current_pnl'] = round(d * (mark - leg['entry_price']) * leg['size'] * leg.get('contract_value', 0.001), 2)
        elif sid in call_ratio_strategies and call_ratio_strategies[sid].get('strategy'):
            cr = call_ratio_strategies[sid]
            strat = cr['strategy']
            entry['pnl'] = round(strat.total_pnl, 2)
            entry['running'] = cr.get('running', False)
            logs = cr.get('log_history', [])
            for leg in strat.legs:
                live_legs.append({
                    'product_id': leg.get('product_id'), 'symbol': leg['symbol'],
                    'type': 'call', 'strike': leg.get('strike', ''),
                    'side': leg['side'], 'size': leg['size'],
                    'entry_price': round(leg['entry_price'], 2),
                    'current_mark': round(leg.get('current_mark', leg['entry_price']), 2),
                    'current_pnl': leg.get('current_pnl', 0),
                })
        elif sid in oi_strategies and oi_strategies[sid].get('strategy'):
            oi = oi_strategies[sid]
            strat = oi['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['running'] = oi.get('running', False)
            logs = oi.get('log_history', [])
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': 'sell', 'size': leg['size'], 'entry_price': round(leg['entry_price'], 4),
                    'current_mark': 0, 'current_pnl': 0})
        elif sid in weekly_dn_strategies and weekly_dn_strategies[sid].get('strategy'):
            wdn = weekly_dn_strategies[sid]
            strat = wdn['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['running'] = wdn.get('running', False)
            logs = wdn.get('log_history', [])
        elif sid in ema_spread_strategies and ema_spread_strategies[sid].get('strategy'):
            ecs = ema_spread_strategies[sid]
            strat = ecs['strategy']
            entry['pnl'] = round(strat.pnl, 4)
            entry['running'] = ecs.get('running', False)
            logs = ecs.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            # Surface the open legs so the dashboard "Legs" tab isn't empty while
            # a spread is live (mirrors the EMA Spread V2 branch below).
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': leg['side'], 'size': leg['size'], 'entry_price': round(leg['entry_price'], 4),
                    'current_mark': round(leg.get('current_mark', 0), 4),
                    'current_pnl': round(leg.get('current_pnl', 0), 4),
                    'delta': leg.get('delta', 0)})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in ema_spread_scheduled_strategies and ema_spread_scheduled_strategies[sid].get('strategy'):
            ecs = ema_spread_scheduled_strategies[sid]
            strat = ecs['strategy']
            entry['pnl'] = round(strat.pnl, 4)
            entry['running'] = ecs.get('running', False)
            logs = ecs.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            # Surface the open legs so the dashboard "Legs" tab isn't empty while
            # a spread is live (mirrors the EMA Spread V2 branch below).
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': leg['side'], 'size': leg['size'], 'entry_price': round(leg['entry_price'], 4),
                    'current_mark': round(leg.get('current_mark', 0), 4),
                    'current_pnl': round(leg.get('current_pnl', 0), 4),
                    'delta': leg.get('delta', 0)})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in ema_spread_v2_strategies and ema_spread_v2_strategies[sid].get('strategy'):
            ecs = ema_spread_v2_strategies[sid]
            strat = ecs['strategy']
            entry['pnl'] = round(strat.pnl, 4)
            entry['running'] = ecs.get('running', False)
            logs = ecs.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': leg['side'], 'size': leg['size'], 'entry_price': round(leg['entry_price'], 4),
                    'current_mark': round(leg.get('current_mark', 0), 4),
                    'current_pnl': round(leg.get('current_pnl', 0), 4),
                    'delta': leg.get('delta', 0)})
            # Use in-memory pnl_history for the chart
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in ema_trend_strategies and ema_trend_strategies[sid].get('strategy'):
            etf = ema_trend_strategies[sid]
            strat = etf['strategy']
            # Price against the SAME broker the strategy trades on. Without this
            # the request thread falls back to the default (testnet) broker,
            # whose ticker board lacks production-only coins — leaving those
            # legs frozen at entry with $0 PnL. Set this BEFORE computing pnl.
            try:
                from config import set_thread_credentials, set_thread_broker
                if getattr(strat, '_api_key', None):
                    set_thread_credentials(strat._api_key, strat._api_secret, getattr(strat, '_broker', None))
                elif getattr(strat, '_broker', None):
                    set_thread_broker(strat._broker)
            except Exception:
                pass
            entry['pnl'] = round(strat.pnl, 4)
            entry['running'] = etf.get('running', False)
            logs = etf.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_trades
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            from api.pricing import get_futures_prices_bulk as _gfpb
            _marks = _gfpb([leg['symbol'] for leg in strat.legs])
            for leg in strat.legs:
                _md = _marks.get(leg['symbol'])
                _mark = _md['mark_price'] if _md and _md.get('mark_price') else leg['entry_price']
                _sign = 1 if leg.get('side', 'buy') == 'buy' else -1
                _lp = _sign * (_mark - leg['entry_price']) * leg['size'] * leg.get('contract_value', 0)
                live_legs.append({'symbol': leg['symbol'],
                    'type': 'long' if leg.get('side', 'buy') == 'buy' else 'short',
                    'strike': leg.get('coin', ''),
                    'side': leg.get('side', 'buy'), 'size': leg['size'], 'entry_price': round(leg['entry_price'], 6),
                    'current_mark': round(_mark, 6),
                    'current_pnl': round(_lp, 4),
                    'delta': 0})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in dual_momentum_strategies and dual_momentum_strategies[sid].get('strategy'):
            dmb = dual_momentum_strategies[sid]
            strat = dmb['strategy']
            # Price against the SAME broker the strategy trades on (see EMA Trend note above).
            try:
                from config import set_thread_credentials, set_thread_broker
                if getattr(strat, '_api_key', None):
                    set_thread_credentials(strat._api_key, strat._api_secret, getattr(strat, '_broker', None))
                elif getattr(strat, '_broker', None):
                    set_thread_broker(strat._broker)
            except Exception:
                pass
            entry['pnl'] = round(strat.pnl, 4)
            entry['running'] = dmb.get('running', False)
            logs = dmb.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_trades
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            from api.pricing import get_futures_prices_bulk as _gfpb
            _marks = _gfpb([leg['symbol'] for leg in strat.legs])
            for leg in strat.legs:
                _md = _marks.get(leg['symbol'])
                _mark = _md['mark_price'] if _md and _md.get('mark_price') else leg['entry_price']
                _sign = 1 if leg.get('side', 'buy') == 'buy' else -1
                _lp = _sign * (_mark - leg['entry_price']) * leg['size'] * leg.get('contract_value', 0)
                live_legs.append({'symbol': leg['symbol'],
                    'type': 'long' if leg.get('side', 'buy') == 'buy' else 'short',
                    'strike': leg.get('coin', ''),
                    'side': leg.get('side', 'buy'), 'size': leg['size'], 'entry_price': round(leg['entry_price'], 6),
                    'current_mark': round(_mark, 6),
                    'current_pnl': round(_lp, 4),
                    'delta': 0})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in strangle_strategies and strangle_strategies[sid].get('strategy'):
            st = strangle_strategies[sid]
            strat = st['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = st.get('running', False)
            logs = st.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': 'sell', 'size': leg['size'], 'entry_price': round(leg['entry_price'], 2),
                    'current_mark': round(leg.get('current_mark', 0), 2),
                    'current_pnl': round(leg.get('current_pnl', 0), 2),
                    'stopped': leg.get('stopped', False)})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in nse_strangle_strategies and nse_strangle_strategies[sid].get('strategy'):
            nst = nse_strangle_strategies[sid]
            strat = nst['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = nst.get('running', False)
            logs = nst.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': 'sell', 'size': leg['size'], 'entry_price': round(leg['entry_price'], 2),
                    'current_mark': round(leg.get('current_mark', 0), 2),
                    'current_pnl': round(leg.get('current_pnl', 0), 2),
                    'stopped': leg.get('stopped', False)})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in nse_dual_momentum_strategies and nse_dual_momentum_strategies[sid].get('strategy'):
            ndm = nse_dual_momentum_strategies[sid]
            strat = ndm['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = ndm.get('running', False)
            logs = ndm.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                if leg.get('stopped'):
                    continue
                live_legs.append({'symbol': leg['symbol'],
                    'type': 'long' if leg.get('side', 'buy') == 'buy' else 'short',
                    'strike': '', 'side': leg.get('side', 'buy'),
                    'size': leg.get('qty', leg.get('size', 0)),
                    'entry_price': round(leg['entry_price'], 2),
                    'current_mark': round(leg.get('current_mark', 0), 2),
                    'current_pnl': round(leg.get('current_pnl', 0), 2),
                    'stopped': leg.get('stopped', False)})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in nse_sector_options_strategies and nse_sector_options_strategies[sid].get('strategy'):
            nso = nse_sector_options_strategies[sid]
            strat = nso['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = nso.get('running', False)
            logs = nso.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                if leg.get('stopped'):
                    continue
                live_legs.append({'symbol': leg['symbol'], 'type': leg.get('type', ''),
                    'strike': leg.get('strike', ''), 'side': 'buy', 'size': leg.get('qty', 0),
                    'entry_price': round(leg['entry_price'], 2),
                    'current_mark': round(leg.get('current_mark', 0), 2),
                    'current_pnl': round(leg.get('current_pnl', 0), 2), 'stopped': False})
            if strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in crypto_futures_strategies and crypto_futures_strategies[sid].get('strategy'):
            cfs = crypto_futures_strategies[sid]
            strat = cfs['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = cfs.get('running', False)
            logs = cfs.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = len(strat._day_trades)
            for leg in list(strat.legs):
                live_legs.append({'symbol': leg['symbol'], 'type': 'long' if leg['side'] == 'buy' else 'short',
                    'strike': '', 'side': leg['side'], 'size': leg['lots'],
                    'entry_price': leg['entry_price'], 'current_mark': leg.get('current_mark', 0),
                    'current_pnl': round(leg.get('current_pnl', 0), 2), 'stopped': False})
            if strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in nse_dn_strategies and nse_dn_strategies[sid].get('strategy'):
            ndn = nse_dn_strategies[sid]
            strat = ndn['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_realized_pnl, 2)
            entry['running'] = ndn.get('running', False)
            logs = ndn.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            entry['adjustment_count'] = strat.adjustment_count
            entry['max_adjustments'] = strat.max_adjustments
            entry['adjustment_history'] = strat.adjustment_history
            entry['premium_collected'] = round(strat.total_premium_collected, 2)
            entry['target_pnl'] = round(strat.target_pnl, 2)
            entry['stop_loss'] = round(strat.stop_loss, 2)
            for leg in strat.legs:
                live_legs.append(leg)
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in nse_ema_strategies and nse_ema_strategies[sid].get('strategy'):
            nema = nse_ema_strategies[sid]
            strat = nema['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = nema.get('running', False)
            logs = nema.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                live_legs.append(leg)
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in pivot_st_strategies and pivot_st_strategies[sid].get('strategy'):
            pst = pivot_st_strategies[sid]
            strat = pst['strategy']
            entry['pnl'] = round(strat.pnl, 4)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            entry['running'] = pst.get('running', False)
            logs = pst.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            entry['today_trades'] = strat.today_trade_count
            entry['pivot'] = round(strat._pivot, 0) if strat._pivot else None
            entry['r1'] = round(strat._r1, 0) if strat._r1 else None
            entry['s1'] = round(strat._s1, 0) if strat._s1 else None
            entry['st_direction'] = 'bullish' if strat._st_direction == 1 else 'bearish' if strat._st_direction == -1 else None
            for leg in strat.legs:
                live_legs.append({'symbol': leg.get('symbol', ''), 'type': leg.get('type', ''),
                    'strike': leg.get('strike', ''), 'side': 'sell', 'size': leg.get('size', 0),
                    'entry_price': round(leg.get('entry_price', 0), 4),
                    'signal': leg.get('signal', '')})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in portfolio_strangle_strategies and portfolio_strangle_strategies[sid].get('strategy'):
            ps = portfolio_strangle_strategies[sid]
            strat = ps['strategy']
            entry['pnl'] = round(strat.pnl, 4)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 4)
            entry['running'] = ps.get('running', False)
            logs = ps.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': leg['side'], 'size': leg['size'], 'entry_price': round(leg['entry_price'], 4),
                    'current_mark': round(leg.get('current_mark', 0), 4),
                    'current_pnl': round(leg.get('current_pnl', 0), 4),
                    'stopped': leg.get('stopped', False)})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in hybrid_strategies and hybrid_strategies[sid].get('strategy'):
            hs = hybrid_strategies[sid]
            strat = hs['strategy']
            entry['pnl'] = round(strat.pnl, 2)
            entry['cumulative_pnl'] = round(strat.cumulative_pnl, 2)
            entry['running'] = hs.get('running', False)
            logs = hs.get('log_history', [])
            entry['trade_log'] = strat.trade_log[-20:]
            entry['days_traded'] = strat.total_days_traded
            for leg in strat.legs:
                if not leg.get('active', False):
                    continue
                live_legs.append({'symbol': leg['symbol'], 'type': leg['type'], 'strike': leg['strike'],
                    'side': leg['side'], 'size': leg['size'], 'entry_price': round(leg['entry_price'], 2),
                    'current_mark': round(leg.get('current_mark', 0), 2),
                    'current_pnl': round(leg.get('current_pnl', 0), 2),
                    'role': leg.get('role', ''), 'active': True})
            if hasattr(strat, '_pnl_history') and strat._pnl_history:
                pnl_history = list(strat._pnl_history[-500:])
        elif sid in _futures_traders:
            trader = _futures_traders[sid]['trader']
            entry['running'] = trader.running
            logs = [f"[FST] {trader.signal_key} {trader.asset} {trader.timeframe} | Scans: {trader._scan_count} | "
                    f"Trades today: {trader.trades_today}/{trader.max_trades_per_day} | closed {trader.closed_count} "
                    f"(W {trader.wins} / L {trader.losses}) | realized ${trader.cumulative_pnl:+.2f}"]
            logs += [trader.format_log(t) for t in trader.trade_log]
            entry['trade_log'] = trader.trade_log[-50:]
            entry['cumulative_pnl'] = round(trader.cumulative_pnl, 2)
            live_legs.extend(trader.legs_view())
            entry['pnl'] = round(trader.pnl, 2)
        elif sid in builder_scheduler_strategies and builder_scheduler_strategies[sid].get('strategy'):
            bse = builder_scheduler_strategies[sid]
            strat = bse['strategy']
            # Price against the strategy's broker so running PnL isn't frozen.
            try:
                from config import set_thread_credentials, set_thread_broker
                if getattr(strat, '_api_key', None):
                    set_thread_credentials(strat._api_key, strat._api_secret, getattr(strat, '_broker', None))
                elif getattr(strat, '_broker', None):
                    set_thread_broker(strat._broker)
            except Exception:
                pass
            st = strat.status()
            entry['pnl'] = round(st.get('total_pnl', 0), 2)
            entry['cumulative_pnl'] = round(st.get('cumulative_pnl', 0), 2)
            entry['running_pnl'] = round(st.get('running_pnl', 0), 2)
            entry['running'] = bse.get('running', False) and st.get('running', False)
            entry['total_entries'] = st.get('total_entries', 0)
            entry['trade_log'] = st.get('trade_log', [])
            logs = list(bse.get('log_history', []))
            for l in st.get('legs', []):
                live_legs.append({
                    'symbol': l.get('symbol', ''), 'type': l.get('type', ''),
                    'strike': l.get('strike', ''), 'side': l.get('side', ''),
                    'size': l.get('size', 0),
                    'entry_price': round(l.get('entry_price', 0), 4),
                    'current_mark': round(l.get('current_mark', l.get('entry_price', 0)), 4),
                    'current_pnl': round(l.get('current_pnl', 0), 4),
                    'expiry': l.get('expiry', '')})
        else:
            # Option Chain / Strategy Builder / Tracker — use common P&L calculator
            raw_legs = []
            if sid in active_monitors:
                mon = active_monitors[sid]['monitor']
                raw_legs = mon.legs
                logs = mon.get_status().get('logs', [])
                entry['running'] = mon.running
                if not mon.running:
                    entry['status'] = 'completed'
            rs = registry.get(sid)
            if rs:
                raw_legs = rs.legs
                logs = rs.get_logs(200)
                entry['running'] = rs.running
            if not raw_legs:
                raw_legs = entry.get('details', {}).get('legs', [])

            if raw_legs:
                _bind_groww_ctx(entry.get('details'), asset)
                live_legs, total_pnl = compute_live_legs(raw_legs, asset)
                entry['pnl'] = total_pnl

        entry['legs'] = live_legs
        entry['logs'] = logs
        # Include pnl_history from in-memory or DB snapshots
        if not pnl_history:
            if sid in active_monitors:
                pnl_history = active_monitors[sid]['monitor'].pnl_history[-500:]
            rs = registry.get(sid)
            if rs and rs._pnl_history:
                pnl_history = rs._pnl_history[-500:]
        if not pnl_history:
            pnl_history = [(s['ts'], s['pnl']) for s in get_pnl_snapshots(uid, sid=sid)]
        entry['pnl_history'] = pnl_history
        return jsonify(**entry)
    # Try peer instance
    if PEER_PORT:
        try:
            import requests as req
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            r = req.get(f'http://127.0.0.1:{PEER_PORT}/api/strategy-detail/{sid}',
                        headers={'Authorization': f'Bearer {token}'}, timeout=3)
            if r.ok:
                return jsonify(r.json())
        except Exception:
            pass
    # Fallback: trade_history.json
    for h in get_history():
        if h.get('sid') == sid:
            return jsonify(
                sid=sid, source='Trade History', name=h.get('params', {}).get('asset', 'BTC') + ' ' + h.get('params', {}).get('expiry_date', ''),
                status=h.get('status', 'completed'), pnl=h.get('pnl', 0),
                started_at=h.get('started_at', ''), details=h.get('params', {}),
                adjustments=h.get('adjustments', 0), ended_at=h.get('ended_at', ''),
                user_id=uid,
            )
    # Fallback: DB live_strategies
    db = get_db()
    row = db.execute('SELECT * FROM live_strategies WHERE sid=? AND user_id=?', (sid, uid)).fetchone()
    db.close()
    if row:
        import json as _j
        d = dict(row)
        d['details'] = _j.loads(d.get('details') or '{}')
        d['legs'] = _j.loads(d.get('legs') or '[]')
        d['logs'] = _j.loads(d.get('logs') or '[]')
        d['running'] = d.get('status') == 'running'
        d['pnl'] = d.get('pnl', 0)
        return jsonify(**d)
    return jsonify(error='Not found'), 404


def _validate_strategy_params(params):
    """Validate and clamp strategy parameters. Returns (cleaned_params, error_msg)."""
    try:
        p = {
            'asset': str(params.get('asset', 'BTC')),
            'expiry_date': str(params.get('expiry_date', '')),
            'target_delta': max(0.01, min(0.50, float(params.get('target_delta', 0.20)))),
            'delta_tolerance': max(0.01, min(0.20, float(params.get('delta_tolerance', 0.05)))),
            'lot_size': max(1, min(10000, int(params.get('lot_size', 100)))),
            'premium_threshold': max(5, min(200, float(params.get('premium_threshold', 40)))),
            'target_pnl': max(1, min(100000, float(params.get('target_pnl', 25)))),
            'max_adjustments': max(0, min(50, int(params.get('max_adjustments', 5)))),
            'monitoring_interval': max(2, min(300, int(params.get('monitoring_interval', 5)))),
        }
        if not p['expiry_date']:
            return None, "expiry_date is required"
        if p['asset'] not in ('BTC', 'ETH'):
            return None, f"Unsupported asset: {p['asset']}"
        return p, None
    except (ValueError, TypeError) as e:
        return None, f"Invalid parameter: {e}"


@app.route('/start', methods=['POST'])
@app.route('/api/start', methods=['POST'])
@login_required
@credits_required('deploy_live')
def start():
    params = request.json
    profile_id = params.pop('profile_id', None)

    # Validate credentials from profile or default
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected or keys not configured."), 400

    # Validate strategy parameters
    clean_params, err = _validate_strategy_params(params)
    if err:
        return jsonify(error=err), 400

    sid = params.pop('sid', '') or str(uuid.uuid4())[:8]

    with _state_lock:
        if sid in strategies and strategies[sid]['running']:
            return jsonify(error="Strategy already running"), 400

    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [], 'running': False, 'params': clean_params, 'user_id': current_user_id(), 'profile_id': profile_id}
    with _state_lock:
        strategies[sid] = entry
    record_start(sid, clean_params, user_id=current_user_id())
    track_strategy(sid, 'AlgoX DN', f"{clean_params.get('asset','BTC')} {clean_params.get('expiry_date','')}", current_user_id(), details={**clean_params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_strategy, args=(sid, clean_params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/stop', methods=['POST'])
@app.route('/api/stop', methods=['POST'])
@login_required
def stop():
    sid = request.json.get('sid')
    e = strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if not e['running'] or not e.get('strategy'):
        return jsonify(error="No strategy running"), 400
    e['strategy'].running = False
    e['strategy'].close_all_positions()
    return jsonify(status="stopping")


@app.route('/stream/<sid>')
@app.route('/api/stream/<sid>')
@login_required
def stream(sid):
    e = strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']

    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/status/<sid>')
@app.route('/api/status/<sid>')
@login_required
def status(sid):
    e = strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        # Try peer
        if PEER_PORT:
            try:
                import requests as req
                token = request.headers.get('Authorization', '').replace('Bearer ', '')
                r = req.get(f'http://127.0.0.1:{PEER_PORT}/api/status/{sid}',
                            headers={'Authorization': f'Bearer {token}'}, timeout=3)
                if r.ok: return jsonify(r.json())
            except Exception: pass
        return jsonify(running=False)
    if not e['running'] or not e.get('strategy'):
        return jsonify(running=False)
    s = e['strategy']
    return jsonify(
        running=True,
        adjustment_count=s.adjustment_count,
        adjustment_history=s.adjustment_history,
        total_pnl=round(s.total_pnl, 2),
        realized_pnl=round(s.realized_pnl, 2),
        unrealized_pnl=round(s.unrealized_pnl, 2),
        total_premium=round(getattr(s, 'total_premium_collected', 0), 2),
        target_pnl=round(getattr(s, 'target_pnl', 0), 2),
        stop_loss=round(getattr(s, 'stop_loss', 0), 2),
        pnl_pct=round(s.total_pnl / s.total_premium_collected * 100, 1) if getattr(s, 'total_premium_collected', 0) > 0 else 0,
        call=_leg_info(s, 'call'),
        put=_leg_info(s, 'put'),
    )


def _leg_info(s, leg):
    pos = getattr(s, f'{leg}_position')
    if not pos:
        return None
    cv = getattr(s, f'{leg}_contract_value')

    # Try WebSocket first, then REST API for live price
    ws_data = s.ws_manager.get_latest_price(pos['symbol'])
    mark = None
    delta = 0
    if ws_data:
        mark = ws_data['mark_price']
        delta = ws_data.get('delta', 0)
    if not mark:
        try:
            from api.pricing import get_current_price
            rest_data = get_current_price(pos['product_id'], getattr(s, 'asset', 'BTC'))
            if rest_data:
                mark = rest_data.get('mark_price', 0)
                delta = rest_data.get('delta', 0)
        except Exception:
            pass
    if not mark:
        mark = getattr(s, f'{leg}_actual_entry_price')

    from api import get_position_entry_price
    real_entry, real_size = get_position_entry_price(pos['product_id'])
    entry = real_entry if real_entry else getattr(s, f'{leg}_actual_entry_price')
    size = abs(real_size) if real_size else s.lot_size
    payoff = (entry - mark) * size * cv

    return dict(
        symbol=pos['symbol'],
        strike=pos.get('strike_price', ''),
        entry=round(entry, 2),
        mark=round(mark, 2),
        delta=round(delta, 4),
        size=size,
        payoff=round(payoff, 2),
    )


def _enrich_leg(leg, asset='BTC', profile_id=None, user_id=None):
    """Add live mark_price and pnl to a strategy leg dict.
    
    If profile_id/user_id are provided, temporarily sets thread-local credentials
    so the API call uses the correct broker keys.
    """
    from api.pricing import get_current_price
    from config import get_contract_value, set_thread_credentials, get_api_key, get_api_secret
    mark = None
    # Set credentials for this API call if a profile is specified
    _creds_set = False
    if profile_id and user_id:
        try:
            p = get_profile(int(profile_id), int(user_id))
            if p:
                set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
                _creds_set = True
        except Exception:
            pass
    try:
        data = get_current_price(leg['product_id'], asset)
        if data:
            mark = data.get('mark_price')
    except Exception:
        pass
    if not mark:
        mark = leg.get('entry_price', 0)
    cv = get_contract_value(asset)
    size = leg.get('size', 0)
    entry = leg.get('entry_price', 0)
    side = leg.get('side', 'sell')
    if side == 'sell':
        pnl = (entry - mark) * size * cv
    else:
        pnl = (mark - entry) * size * cv
    return round(mark, 4), round(pnl, 4)


@app.route('/api/history')
@login_required
def api_history():
    uid = current_user_id()
    all_history = get_history()
    user_sids = {sid for sid, e in strategies.items() if e.get('user_id') == uid}
    user_sids.update(sid for sid, t in all_tracked.items() if t.get('user_id') == uid)
    user_history = [h for h in all_history if h.get('sid') in user_sids or h.get('user_id') == uid]
    return jsonify(user_history)


@app.route('/api/pnl-series')
@login_required
def api_pnl_series():
    """Return cumulative P&L series for the performance chart with date range filtering."""
    uid = current_user_id()
    since = request.args.get('since')  # ISO date string e.g. '2025-01-01'
    until = request.args.get('until')  # ISO date string

    # Build trades list same as dashboard
    all_history = get_history()
    user_sids = {sid for sid, e in strategies.items() if e.get('user_id') == uid}
    user_sids.update(sid for sid, t in all_tracked.items() if t.get('user_id') == uid)
    user_sids.update(s.sid for s in registry.get_user_strategies(uid))
    trades = [t for t in all_history if t.get('sid') in user_sids or t.get('user_id') == uid]
    trade_sids = {t.get('sid') for t in trades}
    for sid_t, t in all_tracked.items():
        if t.get('user_id') != uid or sid_t in trade_sids:
            continue
        trades.append({'sid': sid_t, 'status': t.get('status', 'running'),
                       'started_at': t.get('started_at', ''), 'ended_at': None,
                       'pnl': t.get('pnl', 0), 'params': t.get('details', {})})
    try:
        import json as _json
        conn = get_db()
        db_rows = conn.execute('SELECT * FROM live_strategies WHERE user_id=?', (uid,)).fetchall()
        conn.close()
        existing_sids = {t.get('sid') for t in trades}
        for r in db_rows:
            d = dict(r)
            if d['sid'] in existing_sids:
                continue
            trades.append({'sid': d['sid'], 'status': d['status'],
                           'started_at': d['started_at'], 'ended_at': None,
                           'pnl': d.get('pnl', 0) or 0, 'params': _json.loads(d.get('details') or '{}')})
    except Exception:
        pass

    completed = [t for t in trades if t.get('status') == 'completed']
    completed.sort(key=lambda t: t.get('ended_at') or t.get('started_at', ''))

    # Inject live P&L into running strategies
    _builder_pnls = _builder_live_pnls(uid)
    with _state_lock:
        for t in trades:
            if t.get('status') != 'running':
                continue
            sid = t.get('sid')
            if sid in strategies and strategies[sid].get('strategy'):
                t['pnl'] = round(strategies[sid]['strategy'].total_pnl, 2)
            elif sid in weekly_dn_strategies and weekly_dn_strategies[sid].get('strategy'):
                t['pnl'] = round(weekly_dn_strategies[sid]['strategy'].pnl, 2)
            elif sid in strangle_strategies and strangle_strategies[sid].get('strategy'):
                t['pnl'] = round(strangle_strategies[sid]['strategy'].pnl, 2)
            elif sid in portfolio_strangle_strategies and portfolio_strangle_strategies[sid].get('strategy'):
                t['pnl'] = round(portfolio_strangle_strategies[sid]['strategy'].pnl, 4)
            elif sid in ema_spread_strategies and ema_spread_strategies[sid].get('strategy'):
                t['pnl'] = round(ema_spread_strategies[sid]['strategy'].pnl, 4)
            elif sid in ema_spread_scheduled_strategies and ema_spread_scheduled_strategies[sid].get('strategy'):
                t['pnl'] = round(ema_spread_scheduled_strategies[sid]['strategy'].pnl, 4)
            elif sid in ema_spread_v2_strategies and ema_spread_v2_strategies[sid].get('strategy'):
                t['pnl'] = round(ema_spread_v2_strategies[sid]['strategy'].pnl, 4)
            elif sid in ema_trend_strategies and ema_trend_strategies[sid].get('strategy'):
                t['pnl'] = round(ema_trend_strategies[sid]['strategy'].pnl, 4)
            elif sid in dual_momentum_strategies and dual_momentum_strategies[sid].get('strategy'):
                t['pnl'] = round(dual_momentum_strategies[sid]['strategy'].pnl, 4)
            elif sid in pivot_st_strategies and pivot_st_strategies[sid].get('strategy'):
                t['pnl'] = round(pivot_st_strategies[sid]['strategy'].pnl, 4)
            elif sid in hybrid_strategies and hybrid_strategies[sid].get('strategy'):
                t['pnl'] = round(hybrid_strategies[sid]['strategy'].pnl, 2)
            elif sid in iv_crush_strategies and iv_crush_strategies[sid].get('strategy'):
                t['pnl'] = round(iv_crush_strategies[sid]['strategy'].total_pnl, 4)
            elif sid in nse_strangle_strategies and nse_strangle_strategies[sid].get('strategy'):
                t['pnl'] = round(nse_strangle_strategies[sid]['strategy'].pnl, 2)
            elif sid in nse_dn_strategies and nse_dn_strategies[sid].get('strategy'):
                t['pnl'] = round(nse_dn_strategies[sid]['strategy'].pnl, 2)
            elif sid in nse_ema_strategies and nse_ema_strategies[sid].get('strategy'):
                t['pnl'] = round(nse_ema_strategies[sid]['strategy'].pnl, 2)
            elif sid in nse_dual_momentum_strategies and nse_dual_momentum_strategies[sid].get('strategy'):
                t['pnl'] = round(nse_dual_momentum_strategies[sid]['strategy'].pnl, 2)
            elif sid in nse_sector_options_strategies and nse_sector_options_strategies[sid].get('strategy'):
                t['pnl'] = round(nse_sector_options_strategies[sid]['strategy'].pnl, 2)
            elif sid in crypto_futures_strategies and crypto_futures_strategies[sid].get('strategy'):
                t['pnl'] = round(crypto_futures_strategies[sid]['strategy'].pnl, 2)
            elif sid in _builder_pnls:
                t['pnl'] = _builder_pnls[sid][0]

    # Apply date filters
    if since:
        completed = [t for t in completed if (t.get('ended_at') or t.get('started_at', ''))[:10] >= since]
    if until:
        completed = [t for t in completed if (t.get('ended_at') or t.get('started_at', ''))[:10] <= until]

    pnl_by_date = {}
    cumulative = 0
    for t in completed:
        cumulative += t.get('pnl', 0)
        date_key = (t.get('ended_at') or t.get('started_at', ''))[:10]
        pnl_by_date[date_key] = round(cumulative, 2)

    # Add live P&L from running strategies as today's data point
    running_trades = [t for t in trades if t.get('status') == 'running']
    live_pnl = sum(t.get('pnl', 0) for t in running_trades)
    if live_pnl != 0:
        today_key = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        if not until or today_key <= until:
            pnl_by_date[today_key] = round(cumulative + live_pnl, 2)

    series = [{'date': d, 'pnl': p} for d, p in pnl_by_date.items()]

    # Also include DB snapshots for running strategies (intraday granularity)
    snapshots = get_pnl_snapshots(uid, since=since)
    if until:
        snapshots = [s for s in snapshots if s['ts'][:10] <= until]

    return jsonify(pnl_series=series, snapshots=snapshots)


# ── IV Crush Strategy Routes ──


def _iv_crush_legs(s):
    """Extract legs list from IVCrushStrategy's call/put positions."""
    legs = []
    for name, pos, entry_p, cv in [
        ('call', s.call_position, s.call_entry_price, s.call_contract_value),
        ('put', s.put_position, s.put_entry_price, s.put_contract_value),
    ]:
        if pos:
            legs.append({
                'product_id': pos.get('product_id'), 'symbol': pos.get('symbol', ''),
                'type': name, 'strike': pos.get('strike_price', ''), 'side': 'sell',
                'size': s.lot_size, 'entry_price': round(entry_p, 2),
                'contract_value': cv,
            })
    return legs


def run_iv_crush(sid, params):
    entry = iv_crush_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.iv_crush import IVCrushStrategy
        s = IVCrushStrategy(
            asset=params.get('asset', 'BTC'),
            expiry_date=params['expiry_date'],
            lot_size=int(params.get('lot_size', 10)),
            iv_rv_threshold=float(params.get('iv_rv_threshold', 1.3)),
            max_loss_pct=float(params.get('max_loss_pct', 50)),
            target_profit_pct=float(params.get('target_profit_pct', 30)),
            monitoring_interval=int(params.get('monitoring_interval', 10)),
        )
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put(f"✗ Init failed: {s.status_msg or 'unknown'}")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Save legs to DB and register positions
        legs = _iv_crush_legs(s)
        try:
            update_strategy_db(sid, legs=legs)
        except Exception:
            pass
        for leg in legs:
            position_tracker.open(uid, leg['product_id'], leg['symbol'],
                type=leg['type'], strike=leg.get('strike', ''), side='sell',
                size=leg['size'], entry_price=leg['entry_price'],
                asset=params.get('asset', 'BTC'), source='IV Crush')

        # Wrap monitor to inject PnL snapshots
        import strategy.iv_crush as _iv_mod
        _orig_sleep = _iv_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.total_pnl, 2))
                    update_strategy_db(sid, pnl=round(s.total_pnl, 2), legs=_iv_crush_legs(s))
                except Exception:
                    pass
        _iv_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _iv_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(getattr(strategy, 'total_pnl', 0), 2)
            record_end(sid, pnl, 0)
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] IV Crush {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] IV Crush {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/iv-crush/start', methods=['POST'])
@login_required
def iv_crush_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    iv_crush_strategies[sid] = entry
    track_strategy(sid, 'IV Crush', f"{params.get('asset','BTC')} IV Crush {params.get('expiry_date','')}", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_iv_crush, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/iv-crush/stop', methods=['POST'])
@login_required
def iv_crush_stop():
    sid = request.json.get('sid')
    e = iv_crush_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        e['strategy'].running = False
        e['strategy'].close_all()
    return jsonify(status="stopping")


@app.route('/api/iv-crush/stream/<sid>')
@login_required
def iv_crush_stream(sid):
    e = iv_crush_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/iv-crush/status/<sid>')
@login_required
def iv_crush_status(sid):
    e = iv_crush_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False, status_msg=getattr(s, 'status_msg', '') if s else '')
    pnl_pct = (s.total_pnl / s.total_premium * 100) if s.total_premium > 0 else 0
    return jsonify(
        running=True,
        total_pnl=round(s.total_pnl, 2),
        unrealized_pnl=round(s.unrealized_pnl, 2),
        total_premium=round(s.total_premium, 2),
        pnl_pct=round(pnl_pct, 1),
        iv_at_entry=round(s.iv_at_entry, 4),
        current_iv=round(s.current_iv, 4),
        iv_crush_pct=s.iv_crush_pct,
        iv_rv_ratio=round(s.iv_rv_ratio, 2),
        call=_iv_leg(s, 'call'),
        put=_iv_leg(s, 'put'),
    )


def _iv_leg(s, leg):
    pos = getattr(s, f'{leg}_position')
    if not pos:
        return None
    entry = getattr(s, f'{leg}_entry_price')
    ws = s.ws_manager.get_latest_price(pos['symbol'])
    mark = ws['mark_price'] if ws else entry
    return dict(symbol=pos['symbol'], strike=pos.get('strike_price', ''),
                entry=round(entry, 2), mark=round(mark, 2))


# ── Call Ratio Spread Routes ──


def run_call_ratio(sid, params):
    entry = call_ratio_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.call_ratio import CallRatioStrategy
        s = CallRatioStrategy(
            asset=params.get('asset', 'BTC'), expiry_date=params.get('expiry_date', ''),
            lot_size=int(params.get('lot_size', 10)),
            buy_offset_pct=float(params.get('buy_offset_pct', 2)),
            sell_offset_pct=float(params.get('sell_offset_pct', 4)),
            hedge_offset_pct=float(params.get('hedge_offset_pct', 7)),
            target_pct=float(params.get('target_pct', 5)),
            sl_pct=float(params.get('sl_pct', 8)),
            monitoring_interval=int(params.get('monitoring_interval', 30)),
        )
        entry['strategy'] = s; entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put(f"✗ Init failed: {s.status_msg or 'unknown'}")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Save legs to DB and register positions
        try:
            update_strategy_db(sid, legs=s.legs)
        except Exception:
            pass
        for leg in s.legs:
            position_tracker.open(uid, leg['product_id'], leg['symbol'],
                type='call', strike=leg.get('strike', ''), side=leg['side'],
                size=leg['size'], entry_price=leg['entry_price'],
                asset=params.get('asset', 'BTC'), source='Call Ratio')

        # Wrap monitor to inject PnL snapshots
        import strategy.call_ratio as _cr_mod
        _orig_sleep = _cr_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.total_pnl, 2))
                    update_strategy_db(sid, pnl=round(s.total_pnl, 2), legs=s.legs)
                except Exception:
                    pass
        _cr_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _cr_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(getattr(strategy, 'total_pnl', 0), 2)
            record_end(sid, pnl, 0)
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] Call Ratio {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] Call Ratio {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/call-ratio/start', methods=['POST'])
@login_required
def call_ratio_start():
    params = request.json; profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key: return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [], 'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    call_ratio_strategies[sid] = entry
    track_strategy(sid, 'Call Ratio', f"{params.get('asset','BTC')} Call Ratio", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_call_ratio, args=(sid, params), daemon=True); entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/call-ratio/stop', methods=['POST'])
@login_required
def call_ratio_stop():
    sid = request.json.get('sid'); e = call_ratio_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id(): return jsonify(error="Not found"), 404
    if e.get('strategy'): e['strategy'].running = False; e['strategy'].close_all()
    return jsonify(status="stopping")


@app.route('/api/call-ratio/stream/<sid>')
@login_required
def call_ratio_stream(sid):
    e = call_ratio_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id(): return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__": yield f"event: stopped\ndata: done\n\n"; break
                yield f"data: {msg}\n\n"
            except queue.Empty: yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/call-ratio/status/<sid>')
@login_required
def call_ratio_status(sid):
    e = call_ratio_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id(): return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s: return jsonify(running=False, status_msg=getattr(s, 'status_msg', '') if s else '')
    return jsonify(running=True, total_pnl=s.total_pnl, pnl_pct=s.pnl_pct, deployed_margin=round(s.deployed_margin, 2),
                   legs=[{'symbol': l['symbol'], 'strike': l['strike'], 'side': l['side'], 'size': l['size'],
                          'entry': round(l['entry_price'], 2), 'mark': round(l.get('current_mark', l['entry_price']), 2),
                          'pnl': l.get('current_pnl', 0)} for l in s.legs])


# ── OI Strategy Routes ──


def run_oi_strategy(sid, params):
    entry = oi_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.oi_strategy import OIStrategy
        print(f"[OI] Params received: entry_hour={params.get('entry_hour')}, entry_minute={params.get('entry_minute')}")
        s = OIStrategy(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 100)),
            target_pct=float(params.get('target_pct', 50)) / 100,
            stop_loss_pct=float(params.get('stop_loss_pct', 50)) / 100,
            monitor_interval=int(params.get('monitoring_interval', 30)),
            entry_hour=int(params.get('entry_hour', 18)),
            entry_minute=int(params.get('entry_minute', 30)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Save legs to DB and register positions
        try:
            update_strategy_db(sid, legs=s.legs)
        except Exception:
            pass
        for leg in s.legs:
            position_tracker.open(uid, leg['product_id'], leg['symbol'],
                type=leg['type'], strike=leg.get('strike', ''), side='sell',
                size=leg['size'], entry_price=leg['entry_price'],
                asset=params.get('asset', 'BTC'), source='OI Strategy')

        # Wrap monitor to inject PnL snapshots
        import strategy.oi_strategy as _oi_mod
        _orig_sleep = _oi_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                    update_strategy_db(sid, pnl=round(s.pnl, 2), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _oi_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _oi_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl + strategy._pnl, 2)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] OI Strategy {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] OI Strategy {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/oi-strategy/start', methods=['POST'])
@login_required
def oi_strategy_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    oi_strategies[sid] = entry
    track_strategy(sid, 'OI Strategy', f"{params.get('asset','BTC')} OI Strategy", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_oi_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/oi-strategy/stop', methods=['POST'])
@login_required
def oi_strategy_stop():
    sid = request.json.get('sid')
    e = oi_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        e['strategy']._running = False
        e['strategy'].close_all()
    return jsonify(status="stopping")


@app.route('/api/oi-strategy/stream/<sid>')
@login_required
def oi_strategy_stream(sid):
    e = oi_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/oi-strategy/status/<sid>')
@login_required
def oi_strategy_status(sid):
    e = oi_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)
    pnl_pct = (s._pnl / s.max_premium * 100) if s.max_premium > 0 else 0
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        today_pnl=round(s._pnl, 2),
        max_premium=round(s.max_premium, 2),
        pnl_pct=round(pnl_pct, 1),
        cumulative_pnl=round(s.cumulative_pnl, 2),
        days_traded=s.total_days_traded,
        max_call_oi_strike=s.max_call_oi_strike,
        max_put_oi_strike=s.max_put_oi_strike,
        spot_price=s.spot_price,
        expiry=s.expiry,
        entry_hour=s.entry_hour,
        entry_minute=s.entry_minute,
        trade_log=s.trade_log[-10:],
        legs=[{'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
               'side': l['side'], 'size': l['size'], 'entry_price': round(l['entry_price'], 2)}
              for l in s.legs],
    )


# ── Daily Strangle Strategy Routes ──


def run_strangle_strategy(sid, params):
    entry = strangle_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.daily_strangle import DailyStrangle
        s = DailyStrangle(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 100)),
            target_premium=float(params.get('target_premium', 100)),
            sl_pct=float(params.get('sl_pct', 105)) / 100,
            entry_hour=int(params.get('entry_hour', 9)),
            entry_minute=int(params.get('entry_minute', 0)),
            exit_hour=int(params.get('exit_hour', 17)),
            exit_minute=int(params.get('exit_minute', 15)),
            monitor_interval=int(params.get('monitoring_interval', 10)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        import strategy.daily_strangle as _ds_mod
        _orig_sleep = _ds_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                    update_strategy_db(sid, pnl=round(s.pnl, 2), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _ds_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _ds_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 2)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] Daily Strangle {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] Daily Strangle {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/strangle/start', methods=['POST'])
@login_required
def strangle_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    strangle_strategies[sid] = entry
    track_strategy(sid, 'Daily Strangle', f"{params.get('asset','BTC')} 0DTE Strangle", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_strangle_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/strangle/stop', methods=['POST'])
@login_required
def strangle_stop():
    sid = request.json.get('sid')
    e = strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[strangle_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/strangle/stream/<sid>')
@login_required
def strangle_stream(sid):
    e = strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        # Send buffered history first
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/strangle/status/<sid>')
@login_required
def strangle_status(sid):
    e = strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, days_traded=0, trade_log=[], legs=[])
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'size': l['size'], 'entry_price': round(l['entry_price'], 2),
            'mark_price': mark, 'pnl': pnl,
            'stopped': l.get('stopped', False),
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        cumulative_pnl=round(s.cumulative_pnl, 2),
        session_pnl=round(s._pnl, 4),
        days_traded=s.total_days_traded,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── NSE Daily Strangle (Paper Trading) Routes ──


def run_nse_strangle_strategy(sid, params):
    entry = nse_strangle_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.nse_daily_strangle import NseDailyStrangle
        trading_days = params.get('trading_days', [0, 1, 2, 3, 4])
        if isinstance(trading_days, str):
            import json as _j
            trading_days = _j.loads(trading_days)
        s = NseDailyStrangle(
            symbol=params.get('symbol', 'NIFTY'),
            lots=int(params.get('lots', 1)),
            target_premium=float(params.get('target_premium', 100)),
            sl_pct=float(params.get('sl_pct', 200)) / 100,
            entry_hour=int(params.get('entry_hour', 9)),
            entry_minute=int(params.get('entry_minute', 20)),
            exit_hour=int(params.get('exit_hour', 15)),
            exit_minute=int(params.get('exit_minute', 15)),
            monitor_interval=int(params.get('monitoring_interval', 15)),
            trading_days=trading_days,
            lot_size=int(params['lot_size']) if params.get('lot_size') else None,
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        import strategy.nse_daily_strangle as _nse_ds_mod
        _orig_sleep = _nse_ds_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                    update_strategy_db(sid, pnl=round(s.pnl, 2), legs=s.legs,
                        details={**params, 'trading_days': trading_days,
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _nse_ds_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _nse_ds_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 2)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] NSE Strangle {sid} — thread exited without strategy object")
        else:
            logger.warning(f"[deploy] NSE Strangle {sid} — thread exited unexpectedly, keeping status 'running'")
        _teardown_strategy_thread(entry)


@app.route('/api/nse-strangle/start', methods=['POST'])
@login_required
def nse_strangle_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    sid = str(uuid.uuid4())[:8]
    symbol = params.get('symbol', 'NIFTY')
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    nse_strangle_strategies[sid] = entry
    # Include profile_id in details so it's persisted and available on resume
    save_details = {**params, 'profile_id': profile_id}
    track_strategy(sid, 'NSE Strangle', f"{symbol} Live Strangle", current_user_id(), details=save_details)
    entry['thread'] = threading.Thread(target=run_nse_strangle_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/nse-strangle/stop', methods=['POST'])
@login_required
def nse_strangle_stop():
    sid = request.json.get('sid')
    e = nse_strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            # Set credentials on this thread so close_all() can place orders
            profile_id = e.get('profile_id')
            if profile_id:
                p = get_profile(int(profile_id), e['user_id'])
                if p:
                    from config import set_thread_credentials
                    set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[nse_strangle_stop] {sid} error: {ex}")
    e['running'] = False
    return jsonify(status="stopped")


@app.route('/api/nse-strangle/stream/<sid>')
@login_required
def nse_strangle_stream(sid):
    e = nse_strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/nse-strangle/status/<sid>')
@login_required
def nse_strangle_status(sid):
    e = nse_strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, days_traded=0, trade_log=[], legs=[])
    enriched_legs = []
    for l in s.legs:
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'size': l['size'], 'entry_price': round(l['entry_price'], 2),
            'mark_price': round(l.get('current_mark', 0), 2),
            'pnl': round(l.get('current_pnl', 0), 2),
            'stopped': l.get('stopped', False),
        })
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        cumulative_pnl=round(s.cumulative_pnl, 2),
        session_pnl=round(s._pnl, 2),
        days_traded=s.total_days_traded,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
        symbol=s.symbol,
        lot_size=s.lot_size,
        quantity=s.quantity,
    )


# ── NSE Dual Momentum (Stocks) Routes ──


def run_nse_dual_momentum_strategy(sid, params):
    entry = nse_dual_momentum_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.nse_dual_momentum_stocks import NseDualMomentumStocks
        trading_days = params.get('trading_days', [0, 1, 2, 3, 4])
        if isinstance(trading_days, str):
            import json as _j
            trading_days = _j.loads(trading_days)
        s = NseDualMomentumStocks(
            top_n=int(params.get('top_n', 5)),
            amount_per_stock=float(params.get('amount_per_stock', 10000)),
            tp_pct=float(params.get('tp_pct', 0.10)),
            sl_pct=float(params.get('sl_pct', 0.05)),
            min_oi_change_pct=float(params.get('min_oi_change_pct', 10.0)),
            entry_hour=int(params.get('entry_hour', 9)),
            entry_minute=int(params.get('entry_minute', 30)),
            exit_hour=int(params.get('exit_hour', 15)),
            exit_minute=int(params.get('exit_minute', 15)),
            monitor_interval=int(params.get('monitoring_interval', 30)),
            refresh_interval=int(params.get('refresh_interval', 1800)),
            trading_days=trading_days,
            dry_run=bool(params.get('dry_run', True)),
            run_immediately=bool(params.get('run_immediately', False)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        s._user_id = uid
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        import strategy.nse_dual_momentum_stocks as _nse_dm_mod
        _orig_sleep = _nse_dm_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                    update_strategy_db(sid, pnl=round(s.pnl, 2), legs=s.legs,
                        details={**params, 'trading_days': trading_days,
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_trades': s.total_trades,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _nse_dm_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _nse_dm_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 2)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] NSE Dual Momentum {sid} — thread exited without strategy object")
        else:
            logger.warning(f"[deploy] NSE Dual Momentum {sid} — thread exited unexpectedly, keeping status 'running'")
        _teardown_strategy_thread(entry)


@app.route('/api/nse-dual-momentum/start', methods=['POST'])
@login_required
def nse_dual_momentum_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    sid = str(uuid.uuid4())[:8]
    top_n = params.get('top_n', 5)
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    nse_dual_momentum_strategies[sid] = entry
    # Include profile_id in details so it's persisted and available on resume
    save_details = {**params, 'profile_id': profile_id}
    track_strategy(sid, 'NSE Dual Momentum', f"NSE Dual Momentum ({top_n}x2)", current_user_id(), details=save_details)
    entry['thread'] = threading.Thread(target=run_nse_dual_momentum_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/nse-dual-momentum/stop', methods=['POST'])
@login_required
def nse_dual_momentum_stop():
    sid = request.json.get('sid')
    e = nse_dual_momentum_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            # Set credentials on this thread so close_all() can place orders
            profile_id = e.get('profile_id')
            if profile_id:
                p = get_profile(int(profile_id), e['user_id'])
                if p:
                    from config import set_thread_credentials
                    set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[nse_dual_momentum_stop] {sid} error: {ex}")
    e['running'] = False
    return jsonify(status="stopped")


@app.route('/api/nse-dual-momentum/stream/<sid>')
@login_required
def nse_dual_momentum_stream(sid):
    e = nse_dual_momentum_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/nse-dual-momentum/status/<sid>')
@login_required
def nse_dual_momentum_status(sid):
    e = nse_dual_momentum_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, session_pnl=0, days_traded=0,
                       total_trades=0, trade_log=[], legs=[])
    enriched_legs = []
    for l in s.legs:
        if l.get('stopped'):
            continue
        enriched_legs.append({
            'symbol': l['symbol'],
            'side': l['side'],
            'type': 'long' if l['side'] == 'buy' else 'short',
            'qty': l['qty'],
            'size': l['size'],
            'entry_price': round(l['entry_price'], 2),
            'mark_price': round(l.get('current_mark', 0), 2),
            'pnl': round(l.get('current_pnl', 0), 2),
            'stopped': l.get('stopped', False),
        })
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        cumulative_pnl=round(s.cumulative_pnl, 2),
        session_pnl=round(s.cumulative_pnl, 2),
        days_traded=s.total_days_traded,
        total_trades=s.total_trades,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── NSE Sector Options (paper) Routes ──

def _as_bool(v):
    if isinstance(v, str):
        return v.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(v)


def _build_sector_options(params, resume=False):
    from strategy.nse_sector_options import NseSectorOptions
    days = params.get('trading_days', [0, 1, 2, 3, 4])
    if isinstance(days, str):
        days = [int(d) for d in days.replace('[', '').replace(']', '').split(',') if d.strip()]
    if params.get('mode') == 'btst':
        # BTST index options (15:15 -> next day 09:18): same registry / routes / resume path, different class
        from strategy.nse_btst import NseBtst
        return NseBtst(
            instrument=params.get('instrument', 'SENSEX'), lots=int(params.get('lots', 5)),
            strike_step=float(params.get('strike_step', 500)), min_dte=int(params.get('min_dte', 8)),
            max_premium=float(params.get('max_premium', 0) or 0),
            entry_hour=int(params.get('entry_hour', 15)), entry_minute=int(params.get('entry_minute', 15)),
            exit_hour=int(params.get('exit_hour', 9)), exit_minute=int(params.get('exit_minute', 18)),
            trading_days=days, monitor_interval=int(params.get('monitoring_interval', 15)),
            run_immediately=False if resume else _as_bool(params.get('run_immediately', False)),
            dry_run=_as_bool(params.get('dry_run', True)),
            stt_rate=float(params.get('stt_rate', 0.001)),
            fallback=_as_bool(params.get('fallback', True)),
            limit_buffer_pct=float(params.get('limit_buffer_pct', 0)),
        )
    if params.get('mode') == 'overnight':
        # Scanner Overnight Options: same registry / routes / resume path, different class
        from strategy.nse_scanner_overnight import NseScannerOvernight
        return NseScannerOvernight(
            max_trades=int(params.get('max_trades', 5)), min_dte=int(params.get('min_dte', 15)),
            lots=int(params.get('lots', 1)), max_premium=float(params.get('max_premium', 100000)),
            sector_group=params.get('sector_group', 'Sectoral'),
            entry_hour=int(params.get('entry_hour', 15)), entry_minute=int(params.get('entry_minute', 15)),
            exit_hour=int(params.get('exit_hour', 9)), exit_minute=int(params.get('exit_minute', 17)),
            trading_days=days, monitor_interval=int(params.get('monitoring_interval', 15)),
            run_immediately=False if resume else _as_bool(params.get('run_immediately', False)),
            dry_run=_as_bool(params.get('dry_run', True)),   # saved in details: a resume keeps the mode
        )
    return NseSectorOptions(
        entry_hour=int(params.get('entry_hour', 9)), entry_minute=int(params.get('entry_minute', 50)),
        exit_hour=int(params.get('exit_hour', 15)), exit_minute=int(params.get('exit_minute', 15)),
        stop_pct=float(params.get('stop_pct', 0.5)), target_pct=float(params.get('target_pct', 0.75)),
        lots=int(params.get('lots', 1)), min_dte=int(params.get('min_dte', 10)),
        max_premium=float(params.get('max_premium', 100000)),
        rescan_sec=int(params.get('rescan_sec', 60)),
        sector_group=params.get('sector_group', 'Sectoral'), trading_days=days,
        monitor_interval=int(params.get('monitoring_interval', 15)),
        max_open=int(params.get('max_open', 5)), max_entries=int(params.get('max_entries', 6)),
        max_watchlist=int(params.get('max_watchlist', 15)),
        last_entry_hour=int(params.get('last_entry_hour', 14)),
        last_entry_minute=int(params.get('last_entry_minute', 45)),
        use_vwap=_as_bool(params.get('use_vwap', True)),
        candle_min=int(params.get('candle_min', 5)),
        # never re-fire the one-off test entry after a restart
        run_immediately=False if resume else _as_bool(params.get('run_immediately', False)),
        # LIVE vs PAPER and the daily limits are saved in details, so a resume keeps the same mode
        dry_run=_as_bool(params.get('dry_run', True)),
        day_tp=float(params.get('day_tp') or 0), day_sl=float(params.get('day_sl') or 0),
    )


def _sector_options_thread(sid, entry, details=None, legs=None, resume=False):
    uid = entry['user_id']
    if resume:
        for attempt in range(5):
            if _setup_strategy_thread(entry):
                break
            logger.warning(f"[resume] NSE Sector Options {sid} — setup failed ({attempt + 1}/5), retrying in 30s")
            entry['running'] = False
            time.sleep(30)
        else:
            logger.error(f"[resume] NSE Sector Options {sid} — setup failed after 5 attempts")
            return
    elif not _setup_strategy_thread(entry):
        update_tracked(sid, status='completed', exit_reason='setup_failed')
        entry['log_queue'].put("__STOPPED__")
        return
    try:
        s = _build_sector_options(details or entry['params'], resume=resume)
        s._log_queue, s._log_history = entry['log_queue'], entry['log_history']
        s._sid, s._user_id = sid, uid
        entry['strategy'] = s
        entry['running'] = True
        if resume:
            s.restore_state(details=details, legs=legs)
        else:
            record_start(sid, entry['params'], user_id=uid)
        s.initialize()
        s._persist_state()
        s.monitor()
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
        logger.error(f"[NSE Sector Options] {sid} error: {e}")
    finally:
        s = entry.get('strategy')
        if s and not s._running:
            pnl = round(s.cumulative_pnl, 2)
            record_end(sid, pnl, s.total_days_traded)
            update_tracked(sid, status='completed', pnl=pnl, exit_reason='intentional_close')
        elif s:
            logger.warning(f"[NSE Sector Options] {sid} thread exited unexpectedly — keeping 'running' for resume")
        _teardown_strategy_thread(entry)


@app.route('/api/nse-sector-options/start', methods=['POST'])
@login_required
def nse_sector_options_start():
    params = dict(request.json or {})
    profile_id = params.pop('profile_id', None)
    overnight = params.get('mode') == 'overnight'
    btst = params.get('mode') == 'btst'
    if btst:
        from strategy.nse_btst import INSTRUMENTS
        params['instrument'] = str(params.get('instrument', 'SENSEX')).upper()
        if params['instrument'] not in INSTRUMENTS:
            return jsonify(error=f"instrument must be one of {', '.join(INSTRUMENTS)}"), 400
    # NSE Sector Options, Scanner Overnight Options and BTST all run PAPER (default) or LIVE (Groww)
    params['dry_run'] = _as_bool(params.get('dry_run', True))
    for k in ('day_tp', 'day_sl'):
        try:
            params[k] = max(0.0, float(params.get(k) or 0))
        except (TypeError, ValueError):
            return jsonify(error=f'{k} must be a number (0 = off)'), 400
    if not params['dry_run']:
        p = get_profile(int(profile_id), current_user_id()) if profile_id else None
        if not p:
            return jsonify(error='LIVE mode needs an API profile — select your Groww profile'), 400
        if p.get('broker') != 'groww':
            return jsonify(error=f"LIVE mode needs a Groww profile; '{p.get('name')}' is '{p.get('broker')}'"), 400
    mode = 'paper' if params['dry_run'] else 'LIVE'
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    nse_sector_options_strategies[sid] = entry
    if btst:
        name = (f"BTST {params['instrument']} (15:15 -> 09:18, ITM {params.get('strike_step', 500)}-multiple CE/PE, "
                f"expiry >= {params.get('min_dte', 8)}d, {params.get('lots', 5)} lots, {mode})")
    elif overnight:
        name = (f"Scanner Overnight Options (15:15 -> 09:17, top {params.get('max_trades', 5)} by sector, "
                f"expiry >= {params.get('min_dte', 15)}d, {params.get('lots', 1)} lot, {mode})")
    else:
        day_txt = ''
        if params['day_tp'] or params['day_sl']:
            day_txt = f", day TP {params['day_tp']:,.0f} / SL {params['day_sl']:,.0f}"
        name = (f"NSE Sector Options (ORB 09:15-{int(params.get('entry_hour', 9)):02d}:{int(params.get('entry_minute', 50)):02d}, max {params.get('max_open', 5)} open / {params.get('max_entries', 6)} a day, "
                f"SL {params.get('stop_pct', 0.5)}% / TP {params.get('target_pct', 0.75)}%{day_txt}, "
                f"{params.get('lots', 1)} lot, {mode})")
    track_strategy(sid, 'NSE Sector Options', name, current_user_id(),
                   details={**params, 'profile_id': profile_id, 'asset': 'NSE'})
    entry['thread'] = threading.Thread(target=_sector_options_thread, args=(sid, entry), daemon=True)
    entry['thread'].start()
    return jsonify(status='started', sid=sid, mode=mode)


@app.route('/api/nse-sector-options/stop', methods=['POST'])
@login_required
def nse_sector_options_stop():
    sid = (request.json or {}).get('sid')
    e = nse_sector_options_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error='Not found'), 404
    if e.get('strategy'):
        try:
            p = get_profile(int(e['profile_id']), e['user_id']) if e.get('profile_id') else None
            if p:
                from config import set_thread_credentials
                set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[nse_sector_options_stop] {sid} error: {ex}")
    e['running'] = False
    return jsonify(status='stopped')


@app.route('/api/nse-sector-options/stream/<sid>')
@login_required
def nse_sector_options_stream(sid):
    e = nse_sector_options_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q, history = e['log_queue'], e.get('log_history', [])

    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield "event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield ": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/nse-sector-options/status/<sid>')
@login_required
def nse_sector_options_status(sid):
    e = nse_sector_options_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id() or not e.get('running'):
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, total_charges=0, days_traded=0,
                       total_trades=0, trade_log=[], legs=[], last_scan=None)
    return jsonify(running=True, **s.status())


# ── Crypto Scanner Futures (paper / live, Delta Exchange) Routes ──

def _build_crypto_futures(params):
    from strategy.crypto_scanner_futures import CryptoScannerFutures
    return CryptoScannerFutures(
        amount_usd=float(params.get('amount_usd', 100)), max_positions=int(params.get('max_positions', 3)),
        max_trades_per_day=int(params.get('max_trades_per_day', 6)), stop_mode=params.get('stop_mode', 'vwap'),
        stop_pct=float(params.get('stop_pct', 1.5)), rr=float(params.get('rr', 2)),
        max_hold_hours=float(params.get('max_hold_hours', 24)),
        min_turnover_usd=float(params.get('min_turnover_usd', 1_000_000)),
        require_sector_bias=_as_bool(params.get('require_sector_bias', True)), sectors=params.get('sectors', ''),
        allow_long=_as_bool(params.get('allow_long', True)), allow_short=_as_bool(params.get('allow_short', True)),
        cooldown_hours=float(params.get('cooldown_hours', 24)),
        scan_interval_min=int(params.get('scan_interval_min', 15)),
        price_check_sec=int(params.get('price_check_sec', 15)),
        dry_run=_as_bool(params.get('dry_run', True)),
        # runs started before the rating existed have no rating_mode -> 'off' = unchanged behaviour
        rating_mode=params.get('rating_mode') or 'off', min_rating=float(params.get('min_rating') or 0),
        rating_weights=params.get('rating_weights') if isinstance(params.get('rating_weights'), dict) else None)


def _crypto_futures_setup(entry, live):
    """LIVE needs the selected Delta profile (and a working signed connection). PAPER only needs public
    production market data, so a profile is optional and no connection check is done."""
    if live:
        return _setup_strategy_thread(entry)
    LogCapture._local.log_queue = entry['log_queue']
    LogCapture._local.log_history = entry['log_history']
    from config import set_thread_credentials
    p = get_profile(int(entry['profile_id']), entry['user_id']) if entry.get('profile_id') else None
    set_thread_credentials((p or {}).get('api_key', '') or '', (p or {}).get('api_secret', '') or '', 'delta_exchange')
    return True


def _crypto_futures_thread(sid, entry, details=None, legs=None, resume=False):
    uid = entry['user_id']
    params = details or entry['params']
    live = not _as_bool(params.get('dry_run', True))
    for attempt in range(5 if resume else 1):
        if _crypto_futures_setup(entry, live):
            break
        if not resume:
            update_tracked(sid, status='completed', exit_reason='setup_failed')
            entry['log_queue'].put("__STOPPED__")
            return
        logger.warning(f"[resume] Crypto Scanner Futures {sid} — setup failed ({attempt + 1}/5), retrying in 30s")
        entry['running'] = False
        time.sleep(30)
    else:
        if resume:
            logger.error(f"[resume] Crypto Scanner Futures {sid} — setup failed after 5 attempts")
            return
    try:
        s = _build_crypto_futures(params)
        s._log_queue, s._log_history = entry['log_queue'], entry['log_history']
        s._sid, s._user_id = sid, uid
        entry['strategy'] = s
        entry['running'] = True
        if resume:
            s.restore_state(details=details, legs=legs)
        else:
            record_start(sid, entry['params'], user_id=uid)
        if not s.initialize():
            entry['running'] = False
            update_tracked(sid, status='completed', exit_reason='init_failed')
            return
        s._persist_state()
        s.monitor()
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
        logger.error(f"[Crypto Scanner Futures] {sid} error: {e}")
    finally:
        s = entry.get('strategy')
        if s and not s._running:
            pnl = round(s.cumulative_pnl, 2)
            record_end(sid, pnl, len(s._day_trades))
            if all_tracked.get(sid, {}).get('status') == 'running':
                update_tracked(sid, status='completed', pnl=pnl, exit_reason='intentional_close')
        elif s:
            logger.warning(f"[Crypto Scanner Futures] {sid} thread exited unexpectedly — keeping 'running' for resume")
        _teardown_strategy_thread(entry)


@app.route('/api/crypto-futures/start', methods=['POST'])
@login_required
def crypto_futures_start():
    params = dict(request.json or {})
    profile_id = params.pop('profile_id', None) or None
    params['dry_run'] = _as_bool(params.get('dry_run', True))
    try:
        amount = float(params.get('amount_usd', 100))
    except (TypeError, ValueError):
        return jsonify(error='amount_usd must be a number'), 400
    if amount <= 0:
        return jsonify(error='amount_usd must be > 0'), 400
    if not params['dry_run']:
        p = get_profile(int(profile_id), current_user_id()) if profile_id else None
        if not p:
            return jsonify(error='LIVE mode needs an API profile — select your Delta Exchange profile'), 400
        if p.get('broker') != 'delta_exchange':
            return jsonify(error=f"LIVE mode needs a Delta Exchange (production) profile; '{p.get('name')}' is "
                                 f"'{p.get('broker')}'"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    crypto_futures_strategies[sid] = entry
    mode = 'paper' if params['dry_run'] else 'LIVE'
    rmode = params.get('rating_mode') or 'off'
    rtxt = '' if rmode == 'off' else f", rating {'filter' if rmode == 'filter' else 'entries'} >= {params.get('min_rating', 0)}"
    name = f"Crypto Scanner Futures (${amount:,.0f}/trade, max {params.get('max_positions', 3)} open{rtxt}, {mode})"
    track_strategy(sid, 'Crypto Scanner Futures', name, current_user_id(),
                   details={**params, 'profile_id': profile_id, 'asset': 'CRYPTO'})
    entry['thread'] = threading.Thread(target=_crypto_futures_thread, args=(sid, entry), daemon=True)
    entry['thread'].start()
    return jsonify(status='started', sid=sid, mode=mode)


@app.route('/api/crypto-futures/stop', methods=['POST'])
@login_required
def crypto_futures_stop():
    sid = (request.json or {}).get('sid')
    e = crypto_futures_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error='Not found'), 404
    if e.get('strategy'):
        try:
            p = get_profile(int(e['profile_id']), e['user_id']) if e.get('profile_id') else None
            from config import set_thread_credentials
            set_thread_credentials((p or {}).get('api_key', '') or '', (p or {}).get('api_secret', '') or '',
                                   (p or {}).get('broker') or 'delta_exchange')
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[crypto_futures_stop] {sid} error: {ex}")
    e['running'] = False
    return jsonify(status='stopped')


@app.route('/api/crypto-futures/stream/<sid>')
@login_required
def crypto_futures_stream(sid):
    e = crypto_futures_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q, history = e['log_queue'], e.get('log_history', [])

    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield "event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield ": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/crypto-futures/status/<sid>')
@login_required
def crypto_futures_status(sid):
    e = crypto_futures_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id() or not e.get('running'):
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, total_fees=0, total_trades=0, legs=[],
                       trade_log=[], last_scan=None)
    return jsonify(running=True, **s.status())


# ── NSE Delta Neutral Routes ──


def run_nse_dn_strategy(sid, params):
    entry = nse_dn_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.nse_delta_neutral import NseDeltaNeutral
        trading_days = params.get('trading_days', [0, 1, 2, 3, 4])
        if isinstance(trading_days, str):
            import json as _j
            trading_days = _j.loads(trading_days)
        s = NseDeltaNeutral(
            symbol=params.get('symbol', 'NIFTY'),
            lots=int(params.get('lots', 1)),
            target_delta=float(params.get('target_delta', 0.20)),
            delta_tolerance=float(params.get('delta_tolerance', 0.05)),
            premium_threshold=float(params.get('premium_threshold', 40)) / 100,
            tp_percent=float(params.get('tp_percent', 70)) / 100,
            sl_percent=float(params.get('sl_percent', 70)) / 100,
            max_adjustments=int(params.get('max_adjustments', 5)),
            monitor_interval=int(params.get('monitoring_interval', 15)),
            trading_days=trading_days,
            lot_size=int(params['lot_size']) if params.get('lot_size') else None,
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Periodic DB persistence: hook time.sleep to save state every 6 ticks
        import strategy.nse_delta_neutral as _nse_dn_mod
        _orig_sleep = _nse_dn_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    _save_nse_dn_legs(sid, s)
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                except Exception:
                    pass
        _nse_dn_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _nse_dn_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_realized_pnl, 2)
            record_end(sid, pnl, len(strategy.trade_log))
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] NSE DN {sid} — thread exited without strategy object")
        else:
            logger.warning(f"[deploy] NSE DN {sid} — thread exited unexpectedly, keeping status 'running'")
        _teardown_strategy_thread(entry)


@app.route('/api/nse-dn/start', methods=['POST'])
@login_required
def nse_dn_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    sid = str(uuid.uuid4())[:8]
    symbol = params.get('symbol', 'NIFTY')
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=200), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    nse_dn_strategies[sid] = entry
    save_details = {**params, 'profile_id': profile_id}
    track_strategy(sid, 'NSE Delta Neutral', f"{symbol} Delta Neutral", current_user_id(), details=save_details)
    entry['thread'] = threading.Thread(target=run_nse_dn_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/nse-dn/stop', methods=['POST'])
@login_required
def nse_dn_stop():
    sid = request.json.get('sid')
    e = nse_dn_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            # Set credentials on this thread so close_all() can place orders
            profile_id = e.get('profile_id')
            if profile_id:
                p = get_profile(int(profile_id), e['user_id'])
                if p:
                    from config import set_thread_credentials
                    set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[nse_dn_stop] {sid} error: {ex}")
    e['running'] = False
    return jsonify(status="stopped")


@app.route('/api/nse-dn/stream/<sid>')
@login_required
def nse_dn_stream(sid):
    e = nse_dn_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/nse-dn/status/<sid>')
@login_required
def nse_dn_status(sid):
    e = nse_dn_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, weeks_traded=0, trade_log=[], legs=[])
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        cumulative_pnl=round(s.cumulative_realized_pnl, 2),
        weeks_traded=len(s.trade_log),
        adjustment_count=s.adjustment_count,
        max_adjustments=s.max_adjustments,
        target_pnl=round(s.target_pnl, 2),
        stop_loss=round(s.stop_loss, 2),
        premium_collected=round(s.total_premium_collected, 2),
        trade_log=s.trade_log[-10:],
        legs=s.legs,
        symbol=s.symbol,
        lot_size=s.lot_size,
        quantity=s.quantity,
    )


# ── NSE EMA Spread Routes ──


def run_nse_ema_strategy(sid, params):
    entry = nse_ema_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.nse_ema_spread import NseEmaCreditSpread
        trading_days = params.get('trading_days', [0, 1, 2, 3, 4])
        if isinstance(trading_days, str):
            import json as _j
            trading_days = _j.loads(trading_days)
        s = NseEmaCreditSpread(
            symbol=params.get('symbol', 'NIFTY'),
            lots=int(params.get('lots', 1)),
            ema_period=int(params.get('ema_period', 10)),
            sell_delta=float(params.get('sell_delta', 0.20)),
            buy_delta=float(params.get('buy_delta', 0.10)),
            tp_pct=float(params.get('tp_pct', 90)) / 100,
            sl_pct=float(params.get('sl_pct', 150)) / 100,
            monitor_interval=int(params.get('monitoring_interval', 15)),
            entry_hour=int(params.get('entry_hour', 10)),
            entry_minute=int(params.get('entry_minute', 25)),
            exit_hour=int(params.get('exit_hour', 15)),
            exit_minute=int(params.get('exit_minute', 15)),
            trading_days=trading_days,
            lot_size=int(params['lot_size']) if params.get('lot_size') else None,
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Periodic DB persistence: hook time.sleep to save state every 6 ticks
        import strategy.nse_ema_spread as _nse_ema_mod
        _orig_sleep = _nse_ema_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    _save_nse_ema_legs(sid, s)
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                except Exception:
                    pass
        _nse_ema_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _nse_ema_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 2)
            record_end(sid, pnl, strategy.total_days_traded)
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] NSE EMA {sid} — thread exited without strategy object")
        else:
            logger.warning(f"[deploy] NSE EMA {sid} — thread exited unexpectedly, keeping status 'running'")
        _teardown_strategy_thread(entry)


def _save_nse_ema_legs(sid, s):
    """Persist NSE EMA Spread strategy state to DB."""
    legs = list(s.legs) if hasattr(s, 'legs') else []
    details = {
        'symbol': s.symbol,
        'lots': s.lots,
        'lot_size': s.lot_size,
        'quantity': s.quantity,
        'ema_period': s.ema_period,
        'sell_delta': s.sell_delta,
        'buy_delta': s.buy_delta,
        'tp_pct': int(s.tp_pct * 100),
        'sl_pct': int(s.sl_pct * 100),
        'monitoring_interval': s.monitor_interval,
        'entry_hour': s.entry_hour,
        'entry_minute': s.entry_minute,
        'exit_hour': s.exit_hour,
        'exit_minute': s.exit_minute,
        'trading_days': s.trading_days,
        'cumulative_pnl': round(s.cumulative_pnl, 2),
        'total_days_traded': s.total_days_traded,
        'trade_log': s.trade_log[-50:],
    }
    try:
        update_strategy_db(sid, legs=legs, details=details,
                           pnl=round(s.pnl, 2),
                           status='running')
    except Exception as e:
        logger.debug(f"[save_nse_ema] {sid}: {e}")


@app.route('/api/nse-ema/start', methods=['POST'])
@login_required
def nse_ema_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    sid = str(uuid.uuid4())[:8]
    symbol = params.get('symbol', 'NIFTY')

    # Prevent duplicate — only one running NSE EMA per symbol per user
    uid = current_user_id()
    for sid_existing, e in nse_ema_strategies.items():
        if e.get('user_id') == uid and e.get('running'):
            existing_symbol = e.get('params', {}).get('symbol', 'NIFTY')
            if existing_symbol == symbol:
                return jsonify(error=f"Already running NSE EMA for {symbol} (sid: {sid_existing})"), 400

    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': uid, 'profile_id': profile_id}
    nse_ema_strategies[sid] = entry
    save_details = {**params, 'profile_id': profile_id}
    track_strategy(sid, 'NSE EMA Spread', f"{symbol} EMA Credit Spread", uid, details=save_details)
    entry['thread'] = threading.Thread(target=run_nse_ema_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/nse-ema/stop', methods=['POST'])
@login_required
def nse_ema_stop():
    sid = request.json.get('sid')
    e = nse_ema_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            # Set credentials on this thread so close_all() can place orders
            profile_id = e.get('profile_id')
            if profile_id:
                p = get_profile(int(profile_id), e['user_id'])
                if p:
                    from config import set_thread_credentials
                    set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[nse_ema_stop] {sid} error: {ex}")
    e['running'] = False
    return jsonify(status="stopped")


@app.route('/api/nse-ema/stream/<sid>')
@login_required
def nse_ema_stream(sid):
    e = nse_ema_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/nse-ema/status/<sid>')
@login_required
def nse_ema_status(sid):
    e = nse_ema_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, days_traded=0, trade_log=[], legs=[])
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        cumulative_pnl=round(s.cumulative_pnl, 2),
        days_traded=s.total_days_traded,
        trade_log=s.trade_log[-10:],
        legs=s.legs,
        symbol=s.symbol,
        lot_size=s.lot_size,
        quantity=s.quantity,
    )


# ── Pivot + SuperTrend (0DTE) Routes ──


def run_pivot_st_strategy(sid, params):
    entry = pivot_st_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.pivot_supertrend import PivotSuperTrend
        s = PivotSuperTrend(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 100)),
            target_delta=float(params.get('target_delta', 0.50)),
            delta_tolerance=float(params.get('delta_tolerance', 0.15)),
            st_period=int(params.get('st_period', 7)),
            st_multiplier=int(params.get('st_multiplier', 3)),
            max_trades=int(params.get('max_trades', 3)),
            monitor_interval=int(params.get('monitoring_interval', 10)),
            entry_hour=int(params.get('entry_hour', 9)),
            entry_minute=int(params.get('entry_minute', 20)),
            exit_hour=int(params.get('exit_hour', 17)),
            exit_minute=int(params.get('exit_minute', 0)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        s._sid = sid
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return
        s.monitor()
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, strategy.total_days_traded)
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] PivotST {sid} — thread exited without strategy object")
        else:
            logger.warning(f"[deploy] PivotST {sid} — thread exited unexpectedly, keeping status 'running'")
        _teardown_strategy_thread(entry)


@app.route('/api/pivot-st/start', methods=['POST'])
@login_required
def pivot_st_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    pivot_st_strategies[sid] = entry
    track_strategy(sid, 'Pivot SuperTrend', f"{params.get('asset','BTC')} Pivot+ST 0DTE", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_pivot_st_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/pivot-st/stop', methods=['POST'])
@login_required
def pivot_st_stop():
    sid = request.json.get('sid')
    e = pivot_st_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[pivot_st_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/pivot-st/stream/<sid>')
@login_required
def pivot_st_stream(sid):
    e = pivot_st_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/pivot-st/status/<sid>')
@login_required
def pivot_st_status(sid):
    e = pivot_st_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, days_traded=0, trade_log=[], legs=[])
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l.get('symbol', ''), 'strike': l.get('strike', ''), 'type': l.get('type', ''),
            'side': l.get('side', ''), 'size': l.get('size', 0), 'entry_price': round(l.get('entry_price', 0), 4),
            'mark_price': mark, 'pnl': pnl,
            'signal': l.get('signal', ''),
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 4),
        cumulative_pnl=round(s.cumulative_pnl, 4),
        days_traded=s.total_days_traded,
        today_trades=s.today_trade_count,
        max_trades=s.max_trades,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
        pivot=round(s._pivot, 0) if s._pivot else None,
        r1=round(s._r1, 0) if s._r1 else None,
        s1=round(s._s1, 0) if s._s1 else None,
        st_direction='bullish' if s._st_direction == 1 else 'bearish' if s._st_direction == -1 else None,
    )


# ── Portfolio Strangle (0DTE 3-entry) Routes ──


def run_portfolio_strangle(sid, params):
    entry = portfolio_strangle_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.portfolio_strangle import PortfolioStrangle
        # Parse entry_times from params
        entry_times_raw = params.get('entry_times', ['9:15', '10:20', '11:15'])
        entry_times = []
        for t in entry_times_raw:
            parts = t.split(':')
            entry_times.append((int(parts[0]), int(parts[1])))

        skip_days_raw = params.get('skip_weekdays', [4, 6])
        skip_days = [int(d) for d in skip_days_raw]

        s = PortfolioStrangle(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 30)),
            sl_pct=float(params.get('sl_pct', 300)) / 100,
            recost_entries=int(params.get('recost_entries', 1)),
            otm_index=int(params.get('otm_index', 5)),
            entry_times=entry_times,
            exit_hour=int(params.get('exit_hour', 17)),
            exit_minute=int(params.get('exit_minute', 29)),
            monitor_interval=int(params.get('monitoring_interval', 10)),
            skip_weekdays=skip_days,
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        import strategy.portfolio_strangle as _ps_mod
        _orig_sleep = _ps_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 4))
                except Exception:
                    pass
        _ps_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _ps_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=round(pnl, 4),
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] Portfolio Strangle {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] Portfolio Strangle {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/portfolio-strangle/start', methods=['POST'])
@login_required
def portfolio_strangle_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    portfolio_strangle_strategies[sid] = entry
    track_strategy(sid, 'Portfolio Strangle', f"{params.get('asset','BTC')} 0DTE Portfolio",
                   current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_portfolio_strangle, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/portfolio-strangle/stop', methods=['POST'])
@login_required
def portfolio_strangle_stop():
    sid = request.json.get('sid')
    e = portfolio_strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[portfolio_strangle_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/portfolio-strangle/stream/<sid>')
@login_required
def portfolio_strangle_stream(sid):
    e = portfolio_strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/portfolio-strangle/status/<sid>')
@login_required
def portfolio_strangle_status(sid):
    e = portfolio_strangle_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, days_traded=0, trade_log=[], legs=[])
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'size': l['size'], 'entry_price': round(l['entry_price'], 4),
            'mark_price': mark, 'pnl': pnl,
            'stopped': l.get('stopped', False),
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 4),
        cumulative_pnl=round(s.cumulative_pnl, 4),
        session_pnl=round(s._pnl, 4),
        days_traded=s.total_days_traded,
        trade_log=s.trade_log[-20:],
        legs=enriched_legs,
    )


# ── Hybrid Switch BTST Strategy Routes ──


def run_hybrid_strategy(sid, params):
    entry = hybrid_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return
    try:
        from strategy.hybrid_switch import HybridSwitch
        s = HybridSwitch(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 1)),
            buy_multiplier=int(params.get('buy_multiplier', 10)),
            sell_sl_pct=float(params.get('sell_sl_pct', 200)) / 100,
            buy_sl_pct=float(params.get('buy_sl_pct', 50)) / 100,
            trail_points=float(params.get('trail_points', 10)),
            otm_index=int(params.get('otm_index', 5)),
            entry_hour=int(params.get('entry_hour', 19)),
            entry_minute=int(params.get('entry_minute', 15)),
            exit_hour=int(params.get('exit_hour', 17)),
            exit_minute=int(params.get('exit_minute', 15)),
            monitor_interval=int(params.get('monitoring_interval', 10)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return
        import strategy.hybrid_switch as _hs_mod
        _orig_sleep = _hs_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 2))
                    update_strategy_db(sid, pnl=round(s.pnl, 2), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _hs_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _hs_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 2)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] Hybrid Switch {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] Hybrid Switch {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/hybrid/start', methods=['POST'])
@login_required
def hybrid_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': True, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    hybrid_strategies[sid] = entry
    track_strategy(sid, 'Hybrid Switch', f"{params.get('asset','BTC')} Hybrid BTST", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_hybrid_strategy, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/hybrid/stop', methods=['POST'])
@login_required
def hybrid_stop():
    sid = request.json.get('sid')
    e = hybrid_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy']._running = False
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[hybrid_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/hybrid/stream/<sid>')
@login_required
def hybrid_stream(sid):
    e = hybrid_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    history = e.get('log_history', [])
    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/hybrid/status/<sid>')
@login_required
def hybrid_status(sid):
    e = hybrid_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    if not e['running']:
        return jsonify(running=False)
    s = e.get('strategy')
    if not s:
        return jsonify(running=True, total_pnl=0, cumulative_pnl=0, days_traded=0, trade_log=[], legs=[])
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        if not l.get('active', False):
            continue
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'size': l['size'], 'entry_price': round(l['entry_price'], 2),
            'mark_price': mark, 'pnl': pnl,
            'role': l.get('role', ''), 'active': True,
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        total_pnl=round(s.pnl, 2),
        cumulative_pnl=round(s.cumulative_pnl, 2),
        session_pnl=round(s._pnl, 4),
        days_traded=s.total_days_traded,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── Weekly Delta Neutral Strategy Routes ──


def run_weekly_dn(sid, params):
    entry = weekly_dn_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.weekly_delta_neutral import WeeklyDeltaNeutral
        s = WeeklyDeltaNeutral(
            asset=params.get('asset', 'BTC'),
            target_delta=float(params.get('target_delta', 0.20)),
            delta_tolerance=float(params.get('delta_tolerance', 0.05)),
            lot_size=int(params.get('lot_size', 100)),
            premium_threshold=float(params.get('premium_threshold', 40)) / 100,
            tp_percent=float(params.get('tp_percent', 70)) / 100,
            sl_percent=float(params.get('sl_percent', 70)) / 100,
            max_adjustments=int(params.get('max_adjustments', 5)),
            monitoring_interval=int(params.get('monitoring_interval', 5)),
            expiry_week=int(params.get('expiry_week', 3)),
            start_day=params.get('start_day', 'friday'),
            entry_hour=int(params.get('entry_hour', 21)),
            entry_minute=int(params.get('entry_minute', 0)),
        )
        entry['strategy'] = s
        entry['running'] = True
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return
        # Wrap sleep to persist state periodically
        import strategy.weekly_delta_neutral as _wdn_mod
        _orig_sleep = _wdn_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    update_strategy_db(sid, pnl=round(s.pnl, 2),
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'weeks_traded': s.weeks_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _wdn_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _wdn_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 2)
            weeks = strategy.weeks_traded if strategy else 0
            record_end(sid, pnl, weeks)
            update_tracked(sid, status='completed', pnl=pnl,
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] Weekly DN {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] Weekly DN {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/weekly-dn/start', methods=['POST'])
@login_required
def weekly_dn_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    weekly_dn_strategies[sid] = entry
    track_strategy(sid, 'Weekly DN', f"{params.get('asset','BTC')} Weekly Delta Neutral", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_weekly_dn, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/weekly-dn/stop', methods=['POST'])
@login_required
def weekly_dn_stop():
    sid = request.json.get('sid')
    e = weekly_dn_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        e['strategy'].close_all()
    return jsonify(status="stopping")


@app.route('/api/weekly-dn/stream/<sid>')
@login_required
def weekly_dn_stream(sid):
    e = weekly_dn_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/weekly-dn/status/<sid>')
@login_required
def weekly_dn_status(sid):
    e = weekly_dn_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)

    # Active sessions with live P&L
    active_sessions = []
    for strat in s._active_strategies:
        sess_id = getattr(strat, '_session_id', '?')
        active_sessions.append({
            'session_id': sess_id,
            'expiry': strat.expiry_date,
            'pnl': round(strat.total_pnl, 2),
            'adjustments': strat.adjustment_count,
            'call_strike': strat.call_position.get('strike_price') if strat.call_position else None,
            'put_strike': strat.put_position.get('strike_price') if strat.put_position else None,
            'status': 'running',
        })

    return jsonify(
        running=True,
        cumulative_pnl=round(s.cumulative_pnl, 2),
        current_pnl=round(s.pnl, 2),
        weeks_traded=s.weeks_traded,
        entry_time=f"{s.entry_hour}:{s.entry_minute:02d}",
        start_day=s.start_day.title(),
        expiry_week=s.expiry_week,
        tp_percent=int(s.tp_percent * 100),
        sl_percent=int(s.sl_percent * 100),
        trade_log=s.trade_log[-10:],
        sessions=s.sessions[-20:],
        active_sessions=active_sessions,
        active_count=len(active_sessions),
    )


# ── EMA Credit Spread Strategy Routes ──


def run_ema_spread(sid, params):
    entry = ema_spread_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.ema_credit_spread import EMACreditSpread
        print(f"[EMA Spread] Params received: entry_hour={params.get('entry_hour')}, entry_minute={params.get('entry_minute')}")
        s = EMACreditSpread(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 100)),
            sell_delta=float(params.get('sell_delta', 0.20)),
            buy_delta=float(params.get('buy_delta', 0.10)),
            ema_period=int(params.get('ema_period', 14)),
            tp_pct=float(params.get('tp_pct', 90)) / 100,
            sl_pct=float(params.get('sl_pct', 100)) / 100,
            monitor_interval=int(params.get('monitoring_interval', 30)),
            entry_hour=int(params.get('entry_hour', 18)),
            entry_minute=int(params.get('entry_minute', 30)),
            min_expiry_days=int(params.get('min_expiry_days', 8)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Wrap sleep for PnL snapshots
        import strategy.ema_credit_spread as _ecs_mod
        _orig_sleep = _ecs_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 4))
                    update_strategy_db(sid, pnl=round(s.pnl, 4), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _ecs_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _ecs_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=round(pnl, 2),
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] EMA Spread {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] EMA Spread {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/ema-spread/start', methods=['POST'])
@login_required
def ema_spread_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    ema_spread_strategies[sid] = entry
    track_strategy(sid, 'EMA Spread', f"{params.get('asset','BTC')} EMA Credit Spread", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_ema_spread, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/ema-spread/stop', methods=['POST'])
@login_required
def ema_spread_stop():
    sid = request.json.get('sid')
    e = ema_spread_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[ema_spread_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/ema-spread/stream/<sid>')
@login_required
def ema_spread_stream(sid):
    e = ema_spread_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/ema-spread/status/<sid>')
@login_required
def ema_spread_status(sid):
    e = ema_spread_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)
    pnl_pct = (s._pnl / s.net_premium * 100) if s.net_premium > 0 else 0
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'delta': l['delta'], 'size': l['size'],
            'entry_price': round(l['entry_price'], 4),
            'mark_price': mark, 'pnl': pnl,
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        cumulative_pnl=round(s.cumulative_pnl, 4),
        today_pnl=round(s._pnl, 4),
        session_pnl=round(s._pnl, 4),
        net_premium=round(s.net_premium, 4),
        pnl_pct=round(pnl_pct, 1),
        days_traded=s.total_days_traded,
        entry_time=f"{s.entry_hour}:{s.entry_minute:02d}",
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── EMA Credit Spread Scheduled Strategy Routes (selected-weekday variant) ──


def run_ema_spread_scheduled(sid, params):
    entry = ema_spread_scheduled_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.ema_credit_spread_scheduled import EMACreditSpreadScheduled
        _td = params.get('trading_days', [0, 1, 2, 3, 4])
        if isinstance(_td, str):
            _td = [int(x) for x in _td.split(',') if x.strip() != '']
        print(f"[EMA Spread Scheduled] Params received: entry_hour={params.get('entry_hour')}, entry_minute={params.get('entry_minute')}, trading_days={_td}")
        s = EMACreditSpreadScheduled(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 100)),
            sell_delta=float(params.get('sell_delta', 0.20)),
            buy_delta=float(params.get('buy_delta', 0.10)),
            ema_period=int(params.get('ema_period', 14)),
            tp_pct=float(params.get('tp_pct', 90)) / 100,
            sl_pct=float(params.get('sl_pct', 100)) / 100,
            monitor_interval=int(params.get('monitoring_interval', 5)),
            entry_hour=int(params.get('entry_hour', 18)),
            entry_minute=int(params.get('entry_minute', 30)),
            min_expiry_days=int(params.get('min_expiry_days', 8)),
            trading_days=_td,
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        s._user_id = uid
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Wrap sleep for PnL snapshots
        import strategy.ema_credit_spread_scheduled as _ess_mod
        _orig_sleep = _ess_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 4))
                    update_strategy_db(sid, pnl=round(s.pnl, 4), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trading_days': _td,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _ess_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _ess_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=round(pnl, 2),
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] EMA Spread Scheduled {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] EMA Spread Scheduled {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/ema-spread-scheduled/start', methods=['POST'])
@login_required
def ema_spread_scheduled_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    ema_spread_scheduled_strategies[sid] = entry
    track_strategy(sid, 'EMA Spread Scheduled', f"{params.get('asset','BTC')} EMA Spread (Scheduled)", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_ema_spread_scheduled, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/ema-spread-scheduled/stop', methods=['POST'])
@login_required
def ema_spread_scheduled_stop():
    sid = request.json.get('sid')
    e = ema_spread_scheduled_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[ema_spread_scheduled_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/ema-spread-scheduled/stream/<sid>')
@login_required
def ema_spread_scheduled_stream(sid):
    e = ema_spread_scheduled_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/ema-spread-scheduled/status/<sid>')
@login_required
def ema_spread_scheduled_status(sid):
    e = ema_spread_scheduled_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)
    pnl_pct = (s._pnl / s.net_premium * 100) if s.net_premium > 0 else 0
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'delta': l['delta'], 'size': l['size'],
            'entry_price': round(l['entry_price'], 4),
            'mark_price': mark, 'pnl': pnl,
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        cumulative_pnl=round(s.cumulative_pnl, 4),
        today_pnl=round(s._pnl, 4),
        session_pnl=round(s._pnl, 4),
        net_premium=round(s.net_premium, 4),
        pnl_pct=round(pnl_pct, 1),
        days_traded=s.total_days_traded,
        entry_time=f"{s.entry_hour}:{s.entry_minute:02d}",
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── EMA Credit Spread V2 Strategy Routes (two-tier TP1/TP2/SL1/SL2) ──


def run_ema_spread_v2(sid, params):
    entry = ema_spread_v2_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.ema_credit_spread_v2 import EMACreditSpreadV2
        print(f"[EMA Spread V2] Params received: entry_hour={params.get('entry_hour')}, entry_minute={params.get('entry_minute')}")
        s = EMACreditSpreadV2(
            asset=params.get('asset', 'BTC'),
            lot_size=int(params.get('lot_size', 100)),
            sell_delta=float(params.get('sell_delta', 0.20)),
            buy_delta=float(params.get('buy_delta', 0.10)),
            ema_period=int(params.get('ema_period', 14)),
            tp1_pct=float(params.get('tp1_pct', 50)) / 100,
            tp2_pct=float(params.get('tp2_pct', 90)) / 100,
            sl1_pct=float(params.get('sl1_pct', 90)) / 100,
            sl2_pct=float(params.get('sl2_pct', 150)) / 100,
            monitor_interval=int(params.get('monitoring_interval', 30)),
            entry_hour=int(params.get('entry_hour', 18)),
            entry_minute=int(params.get('entry_minute', 30)),
            min_expiry_days=int(params.get('min_expiry_days', 8)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Wrap sleep for PnL snapshots
        import strategy.ema_credit_spread_v2 as _ecs2_mod
        _orig_sleep = _ecs2_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 4))
                    update_strategy_db(sid, pnl=round(s.pnl, 4), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_days_traded': s.total_days_traded,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _ecs2_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _ecs2_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, getattr(strategy, 'total_days_traded', 0))
            update_tracked(sid, status='completed', pnl=round(pnl, 2),
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] EMA Spread V2 {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] EMA Spread V2 {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/ema-spread-v2/start', methods=['POST'])
@login_required
def ema_spread_v2_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    ema_spread_v2_strategies[sid] = entry
    track_strategy(sid, 'EMA Spread V2', f"{params.get('asset','BTC')} EMA Credit Spread V2", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_ema_spread_v2, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/ema-spread-v2/stop', methods=['POST'])
@login_required
def ema_spread_v2_stop():
    sid = request.json.get('sid')
    e = ema_spread_v2_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[ema_spread_v2_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/ema-spread-v2/stream/<sid>')
@login_required
def ema_spread_v2_stream(sid):
    e = ema_spread_v2_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/ema-spread-v2/status/<sid>')
@login_required
def ema_spread_v2_status(sid):
    e = ema_spread_v2_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)
    pnl_pct = (s._pnl / s.net_premium * 100) if s.net_premium > 0 else 0
    profile_id = e.get('profile_id')
    uid = e.get('user_id')
    enriched_legs = []
    for l in s.legs:
        mark, pnl = _enrich_leg(l, getattr(s, 'asset', 'BTC'), profile_id=profile_id, user_id=uid)
        enriched_legs.append({
            'symbol': l['symbol'], 'strike': l['strike'], 'type': l['type'],
            'side': l['side'], 'delta': l['delta'], 'size': l['size'],
            'entry_price': round(l['entry_price'], 4),
            'mark_price': mark, 'pnl': pnl,
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        cumulative_pnl=round(s.cumulative_pnl, 4),
        today_pnl=round(s._pnl, 4),
        session_pnl=round(s._pnl, 4),
        net_premium=round(s.net_premium, 4),
        pnl_pct=round(pnl_pct, 1),
        days_traded=s.total_days_traded,
        entry_time=f"{s.entry_hour}:{s.entry_minute:02d}",
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── EMA Trend Follower Strategy Routes ──


def run_ema_trend(sid, params):
    entry = ema_trend_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.ema_trend_follower import EmaTrendFollower

        def _bool(v, default):
            if v is None:
                return default
            if isinstance(v, str):
                return v.strip().lower() in ('1', 'true', 'yes', 'on', 'paper')
            return bool(v)

        s = EmaTrendFollower(
            top_n=int(params.get('top_n', 10)),
            notional_usd=float(params.get('notional_usd', 500)),
            ema_fast=int(params.get('ema_fast', 10)),
            ema_slow=int(params.get('ema_slow', 30)),
            refresh_interval=int(params.get('refresh_interval', 300)),
            risk_per_atr_usd=float(params.get('risk_per_atr_usd', 25)),
            max_gross_usd=float(params.get('max_gross_usd', 7500)),
            allow_shorts=_bool(params.get('allow_shorts'), True),
            btc_regime=_bool(params.get('btc_regime'), True),
            dry_run=_bool(params.get('dry_run'), True),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        s._user_id = uid
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Wrap sleep for periodic PnL snapshots (mirrors EMA Spread)
        import strategy.ema_trend_follower as _etf_mod
        _orig_sleep = _etf_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            try:
                save_pnl_snapshot(uid, sid, round(s.pnl, 4))
            except Exception:
                pass
        _etf_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _etf_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, getattr(strategy, 'total_trades', 0))
            update_tracked(sid, status='completed', pnl=round(pnl, 2),
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] EMA Trend {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] EMA Trend {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/ema-trend/start', methods=['POST'])
@login_required
def ema_trend_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    ema_trend_strategies[sid] = entry
    track_strategy(sid, 'EMA Trend', f"Top-{params.get('top_n', 10)} Daily EMA Trend Follower", current_user_id(), details={**params, 'profile_id': profile_id, 'strategy_version': 'daily_ema_v2'})
    entry['thread'] = threading.Thread(target=run_ema_trend, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/ema-trend/stop', methods=['POST'])
@login_required
def ema_trend_stop():
    sid = request.json.get('sid')
    e = ema_trend_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[ema_trend_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/ema-trend/stream/<sid>')
@login_required
def ema_trend_stream(sid):
    e = ema_trend_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/ema-trend/status/<sid>')
@login_required
def ema_trend_status(sid):
    e = ema_trend_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)
    # Price against the strategy's own broker (not the request default/testnet).
    try:
        from config import set_thread_credentials
        if getattr(s, '_api_key', None):
            set_thread_credentials(s._api_key, s._api_secret, getattr(s, '_broker', None))
        elif getattr(s, '_broker', None):
            from config import set_thread_broker
            set_thread_broker(s._broker)
    except Exception:
        pass
    from api.pricing import get_futures_prices_bulk as _gfpb
    _marks = _gfpb([l['symbol'] for l in s.legs])
    enriched_legs = []
    for l in s.legs:
        _md = _marks.get(l['symbol'])
        _mark = _md['mark_price'] if _md and _md.get('mark_price') else l['entry_price']
        _sign = 1 if l.get('side', 'buy') == 'buy' else -1
        _lp = _sign * (_mark - l['entry_price']) * l['size'] * l.get('contract_value', 0)
        enriched_legs.append({
            'symbol': l['symbol'], 'coin': l.get('coin', ''),
            'type': 'long' if l.get('side', 'buy') == 'buy' else 'short',
            'side': l.get('side', 'buy'), 'size': l['size'],
            'entry_price': round(l['entry_price'], 6),
            'mark_price': round(_mark, 6), 'pnl': round(_lp, 4),
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        cumulative_pnl=round(s.cumulative_pnl, 4),
        session_pnl=round(s.pnl, 4),
        open_positions=len(s.legs),
        total_trades=s.total_trades,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── Dual Momentum Basket Strategy Routes ──


def run_dual_momentum(sid, params):
    entry = dual_momentum_strategies[sid]
    uid = entry['user_id']
    if not _setup_strategy_thread(entry):
        entry['log_queue'].put("__STOPPED__")
        return

    try:
        from strategy.dual_momentum_basket import DualMomentumBasket
        s = DualMomentumBasket(
            top_n=int(params.get('top_n', 10)),
            notional_usd=float(params.get('notional_usd', 10)),
            run_hours=tuple(params.get('run_hours', (6, 18))),
            rotate_on_runs=params.get('rotate_on_runs', 'all'),
            dry_run=bool(params.get('dry_run', False)),
            tp_pct=float(params.get('tp_pct', 0.10)),
            sl_pct=float(params.get('sl_pct', 0.05)),
            min_oi_change_pct=float(params.get('min_oi_change_pct', 10.0)),
            price_check_interval=int(params.get('price_check_interval', 60)),
        )
        s._log_queue = entry['log_queue']
        s._log_history = entry['log_history']
        s._sid = sid
        import config as _cfg
        s._api_key = _cfg.get_api_key()
        s._api_secret = _cfg.get_api_secret()
        s._broker = getattr(_cfg._thread_local, 'broker', 'demo')
        s._user_id = uid
        entry['strategy'] = s
        entry['running'] = True
        record_start(sid, params, user_id=uid)
        if not s.initialize():
            entry['log_queue'].put("✗ Init failed")
            entry['running'] = False
            entry['log_queue'].put("__STOPPED__")
            return

        # Wrap sleep for periodic PnL snapshots + DB persistence (mirrors EMA Spread)
        import strategy.dual_momentum_basket as _dmb_mod
        _orig_sleep = _dmb_mod.time.sleep
        _tick = [0]
        def _snap_sleep(secs):
            _orig_sleep(secs)
            _tick[0] += 1
            if _tick[0] % 6 == 0:
                try:
                    save_pnl_snapshot(uid, sid, round(s.pnl, 4))
                    update_strategy_db(sid, pnl=round(s.pnl, 4), legs=s.legs,
                        details={**params, 'profile_id': entry.get('profile_id'),
                                 'cumulative_pnl': s.cumulative_pnl,
                                 'total_trades': s.total_trades,
                                 'trade_log': s.trade_log[-50:]})
                except Exception:
                    pass
        _dmb_mod.time.sleep = _snap_sleep
        try:
            s.monitor()
        finally:
            _dmb_mod.time.sleep = _orig_sleep
    except Exception as e:
        entry['log_queue'].put(f"❌ Error: {e}")
    finally:
        strategy = entry.get('strategy')
        if strategy and not strategy._running:
            pnl = round(strategy.cumulative_pnl, 4)
            record_end(sid, pnl, getattr(strategy, 'total_trades', 0))
            update_tracked(sid, status='completed', pnl=round(pnl, 2),
                           exit_reason='intentional_close')
        elif not strategy:
            logger.warning(f"[deploy] Dual Momentum {sid} — thread exited without strategy object, keeping status 'running'")
        else:
            logger.warning(f"[deploy] Dual Momentum {sid} — thread exited unexpectedly, keeping status 'running' for re-resume")
        _teardown_strategy_thread(entry)


@app.route('/api/dual-momentum/start', methods=['POST'])
@login_required
def dual_momentum_start():
    params = request.json
    profile_id = params.pop('profile_id', None)
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    sid = str(uuid.uuid4())[:8]
    entry = {'thread': None, 'strategy': None, 'log_queue': queue.Queue(maxsize=500), 'log_history': [],
             'running': False, 'params': params, 'user_id': current_user_id(), 'profile_id': profile_id}
    dual_momentum_strategies[sid] = entry
    track_strategy(sid, 'Dual Momentum', f"Top-{params.get('top_n', 10)} Dual Momentum Basket", current_user_id(), details={**params, 'profile_id': profile_id})
    entry['thread'] = threading.Thread(target=run_dual_momentum, args=(sid, params), daemon=True)
    entry['thread'].start()
    return jsonify(status="started", sid=sid)


@app.route('/api/dual-momentum/stop', methods=['POST'])
@login_required
def dual_momentum_stop():
    sid = request.json.get('sid')
    e = dual_momentum_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    if e.get('strategy'):
        try:
            from config import set_thread_credentials
            profile_id = e.get('profile_id')
            if profile_id:
                api_key, api_secret, _, broker = get_profile_creds(profile_id)
                if api_key:
                    set_thread_credentials(api_key, api_secret, broker)
            e['strategy'].close_all()
        except Exception as ex:
            logger.error(f"[dual_momentum_stop] {sid} error: {ex}")
    return jsonify(status="stopping")


@app.route('/api/dual-momentum/stream/<sid>')
@login_required
def dual_momentum_stream(sid):
    e = dual_momentum_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e['log_queue']
    def generate():
        while True:
            try:
                msg = q.get(timeout=30)
                if msg == "__STOPPED__":
                    yield f"event: stopped\ndata: done\n\n"
                    break
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield f": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/dual-momentum/status/<sid>')
@login_required
def dual_momentum_status(sid):
    e = dual_momentum_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(running=False)
    s = e.get('strategy')
    if not e['running'] or not s:
        return jsonify(running=False)
    # Price against the strategy's own broker (not the request default/testnet).
    try:
        from config import set_thread_credentials
        if getattr(s, '_api_key', None):
            set_thread_credentials(s._api_key, s._api_secret, getattr(s, '_broker', None))
        elif getattr(s, '_broker', None):
            from config import set_thread_broker
            set_thread_broker(s._broker)
    except Exception:
        pass
    from api.pricing import get_futures_prices_bulk as _gfpb
    _marks = _gfpb([l['symbol'] for l in s.legs])
    enriched_legs = []
    for l in s.legs:
        _md = _marks.get(l['symbol'])
        _mark = _md['mark_price'] if _md and _md.get('mark_price') else l['entry_price']
        _sign = 1 if l.get('side', 'buy') == 'buy' else -1
        _lp = _sign * (_mark - l['entry_price']) * l['size'] * l.get('contract_value', 0)
        enriched_legs.append({
            'symbol': l['symbol'], 'coin': l.get('coin', ''),
            'type': 'long' if l.get('side', 'buy') == 'buy' else 'short',
            'side': l.get('side', 'buy'), 'size': l['size'],
            'entry_price': round(l['entry_price'], 6),
            'mark_price': round(_mark, 6), 'pnl': round(_lp, 4),
            'product_id': l.get('product_id'),
        })
    return jsonify(
        running=True,
        cumulative_pnl=round(s.cumulative_pnl, 4),
        session_pnl=round(s.pnl, 4),
        open_positions=len(s.legs),
        total_trades=s.total_trades,
        trade_log=s.trade_log[-10:],
        legs=enriched_legs,
    )


# ── Option Chain Routes ──

DELTA_ASSETS = {'BTC', 'ETH'}

def _use_groww_for_nse(profile_id):
    """If the selected profile is a Groww profile, set thread credentials so
    api.groww uses its (TOTP) login, and return True. Otherwise False (use NSE)."""
    from config import set_thread_credentials
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if broker == 'groww' and api_key:
        set_thread_credentials(api_key, api_secret, 'groww')
        return True
    return False


@app.route('/api/expiries')
@login_required
def api_expiries():
    asset = request.args.get('asset', 'BTC')
    if asset in DELTA_ASSETS:
        from api.chain import get_expiries
        from config import set_thread_credentials, BROKERS
        import config as _cfg
        profile_id = request.args.get('profile_id')
        api_key, api_secret, _, broker = get_profile_creds(profile_id)
        # Crypto (BTC/ETH) options are Delta Exchange only. A non-Delta broker
        # (e.g. Groww) has no /v2/products path and 404s, so never route a Delta
        # asset through it — coerce to a Delta environment. Prefer live if the
        # Delta module is the live endpoint, else fall back to demo/testnet.
        delta_brokers = {'delta_exchange', 'demo'}
        if broker not in delta_brokers:
            broker = 'delta_exchange' if api_key else 'demo'
        if api_key:
            set_thread_credentials(api_key, api_secret, broker)
        else:
            set_thread_credentials('', '', broker)
        base = getattr(_cfg, 'BASE_URL', '')
        live = 'testnet' not in base and 'demo' not in base
        return jsonify(expiries=get_expiries(asset), source='Delta Exchange',
                       endpoint=base, live=live)
    groww_err = None
    if _use_groww_for_nse(request.args.get('profile_id')):
        from api.groww import get_groww_expiries
        try:
            gw_exp = get_groww_expiries(asset)
        except Exception as e:
            logger.warning(f"Groww expiries failed for {asset}, falling back to NSE: {e}")
            gw_exp = []
        if gw_exp:
            return jsonify(expiries=gw_exp, source='Groww',
                           endpoint='groww.in', live=True)
        groww_err = f'Groww returned no {asset} expiries (token expired/invalid? check the Groww profile)'
    from api.nse import get_nse_expiries
    nse_exp = get_nse_expiries(asset, fallback=False)
    if not nse_exp:
        return jsonify(expiries=[], source='NSE', endpoint='nseindia.com', live=False,
                       error=(groww_err + '; ' if groww_err else '') + 'NSE option chain unreachable')
    return jsonify(expiries=nse_exp, source='NSE',
                   endpoint='nseindia.com', live=True)


@app.route('/api/chain')
@login_required
def api_chain():
    asset = request.args.get('asset', 'BTC')
    expiry = request.args.get('expiry', '')
    if not expiry:
        return jsonify(error="expiry required"), 400
    if asset in DELTA_ASSETS:
        from api.chain import get_option_chain_full
        from config import set_thread_credentials
        profile_id = request.args.get('profile_id')
        api_key, api_secret, _, broker = get_profile_creds(profile_id)
        # Delta assets must use a Delta broker — never a Groww profile (no chain path).
        if broker not in ('delta_exchange', 'demo'):
            broker = 'delta_exchange' if api_key else 'demo'
        if api_key:
            set_thread_credentials(api_key, api_secret, broker)
        else:
            set_thread_credentials('', '', broker)
        chain, spot, exp = get_option_chain_full(expiry, asset)
    else:
        from api.nse import get_nse_chain
        try:
            chain = None
            if _use_groww_for_nse(request.args.get('profile_id')):
                from api.groww import get_groww_chain
                try:
                    chain, spot, exp = get_groww_chain(asset, expiry)
                except Exception as e:
                    logger.warning(f"Groww chain failed for {asset} {expiry}, falling back to NSE: {e}")
                    chain = None
            if not chain:
                chain, spot, exp = get_nse_chain(asset, expiry)
        except Exception as e:
            logger.error(f"NSE chain error: {e}")
            return jsonify(error=str(e)), 500
    if chain is None:
        return jsonify(error="No data for this expiry"), 500
    return jsonify(chain=chain, spot_price=spot, expiry=exp)


@app.route('/api/proxy-pcr')
@login_required
def api_proxy_pcr():
    """Live proxy PCR (top-10 put OI / top-10 call OI around ATM) + history."""
    from api.proxy_pcr import snapshot, start_sampler
    start_sampler()
    try:
        hours = max(1, min(72, float(request.args.get('hours', 24))))
    except ValueError:
        hours = 24
    return jsonify(snapshot(hours))


@app.route('/api/proxy-pcr/calc')
@login_required
def api_proxy_pcr_calc():
    """On-demand proxy PCR with strike breakdown.
    ?symbol=NIFTY|BANKNIFTY|SENSEX|BTC|ETH  &source=auto|nse|groww  &window=10 &top=10
    """
    from api.proxy_pcr import calculate
    symbol = request.args.get('symbol', 'NIFTY').upper()
    source = request.args.get('source', 'auto').lower()
    if source not in ('auto', 'nse', 'groww'):
        return jsonify(error='source must be auto, nse or groww'), 400
    try:
        window = max(1, min(30, int(request.args.get('window', 10))))
        top = max(1, min(30, int(request.args.get('top', 10))))
        return jsonify(calculate(symbol, source, window, top))
    except ValueError:
        return jsonify(error='window/top must be integers'), 400
    except Exception as e:
        return jsonify(error=str(e), symbol=symbol), 502


@app.route('/api/sector-scanner')
@login_required
def api_sector_scanner():
    """NSE sectoral indices ranked by % change, breadth, FII/DII and market status."""
    from api.sector_scanner import get_sectors
    try:
        return jsonify(get_sectors())
    except Exception as e:
        logger.error(f"Sector scanner error: {e}")
        return jsonify(error=str(e)), 502


@app.route('/api/sector-scanner/stocks')
@login_required
def api_sector_scanner_stocks():
    """Constituents of one sector with VWAP / ORB / relative volume / OI build-up checks.
    ?index=NIFTY METAL
    """
    from api.sector_scanner import get_sector_stocks
    index = (request.args.get('index') or '').strip()
    if not index:
        return jsonify(error='index is required'), 400
    try:
        return jsonify(get_sector_stocks(index))
    except ValueError as e:
        return jsonify(error=str(e)), 404
    except Exception as e:
        logger.error(f"Sector scanner stocks error ({index}): {e}")
        return jsonify(error=str(e), index=index), 502


@app.route('/api/sector-scanner/news')
@login_required
def api_sector_scanner_news():
    """Indian market headlines (ET, Mint, BS, NDTV Profit, BusinessLine, Moneycontrol) + NSE filings, graded."""
    from api.stock_news import get_board
    sort = request.args.get('sort', 'impact')
    if sort not in ('impact', 'latest'):
        return jsonify(error='sort must be impact or latest'), 400
    try:
        return jsonify(get_board(sort=sort))
    except Exception as e:
        logger.error(f"Sector scanner news error: {e}")
        return jsonify(error=str(e)), 502


@app.route('/api/sector-scanner/stock-news')
@login_required
def api_sector_scanner_stock_news():
    """Graded headlines + NSE filings (last 3 days) for one NSE symbol. ?symbol=RELIANCE&name=Reliance Industries"""
    from api.stock_news import by_symbol
    symbol = (request.args.get('symbol') or '').strip().upper()
    if not symbol:
        return jsonify(error='symbol is required'), 400
    name = (request.args.get('name') or '').strip()
    try:
        return jsonify(dict(by_symbol([symbol], extra={symbol: name} if name else None)[symbol], symbol=symbol))
    except Exception as e:
        logger.error(f"Sector scanner stock news error ({symbol}): {e}")
        return jsonify(error=str(e)), 502


@app.route('/api/crypto-scanner')
@login_required
def api_crypto_scanner():
    """Delta crypto perps grouped into sectors (Delta tags) ranked by 24h move, breadth, majors, movers."""
    from api.crypto_scanner import get_overview
    try:
        return jsonify(get_overview())
    except Exception as e:
        logger.error(f"Crypto scanner error: {e}")
        return jsonify(error=str(e)), 502


@app.route('/api/crypto-scanner/coins')
@login_required
def api_crypto_scanner_coins():
    """Coins of one crypto sector with VWAP / RVOL / OI build-up / funding checks. ?sector=Layer 1"""
    from api.crypto_scanner import get_sector_coins
    sector = (request.args.get('sector') or '').strip()
    if not sector:
        return jsonify(error='sector is required'), 400
    try:
        return jsonify(get_sector_coins(sector))
    except ValueError as e:
        return jsonify(error=str(e)), 404
    except Exception as e:
        logger.error(f"Crypto scanner coins error ({sector}): {e}")
        return jsonify(error=str(e), sector=sector), 502


@app.route('/api/crypto-scanner/news')
@login_required
def api_crypto_scanner_news():
    """Graded crypto headlines (RSS) + Upbit listing/delisting notices, newest first."""
    from api.crypto_scanner import get_news
    try:
        return jsonify(get_news())
    except Exception as e:
        logger.error(f"Crypto scanner news error: {e}")
        return jsonify(error=str(e)), 502


@app.route('/api/crypto-scanner/coin-news')
@login_required
def api_crypto_scanner_coin_news():
    """Headlines, upcoming CoinMarketCal events and listing notices for one coin. ?ticker=SOL"""
    from api.crypto_scanner import get_coin_news
    ticker = (request.args.get('ticker') or '').strip()
    if not ticker:
        return jsonify(error='ticker is required'), 400
    try:
        return jsonify(get_coin_news(ticker))
    except ValueError as e:
        return jsonify(error=str(e)), 404
    except Exception as e:
        logger.error(f"Crypto scanner coin news error ({ticker}): {e}")
        return jsonify(error=str(e)), 502


# ── Option Replay (real Groww historical 1-minute option candles) ──

def _replay_client():
    """Groww client for the replay, from ?profile_id= or the user's first Groww profile."""
    from api.option_replay import ReplayError
    from api.groww import _get_client
    from config import set_thread_credentials
    pid = request.args.get('profile_id') or (request.get_json(silent=True) or {}).get('profile_id')
    prof = get_profile(int(pid), current_user_id()) if pid else None
    if not prof:
        prof = next((p for p in get_profiles(current_user_id()) if p.get('broker') == 'groww'), None)
        prof = get_profile(int(prof['id']), current_user_id()) if prof else None
    if not prof or prof.get('broker') != 'groww':
        raise ReplayError('Add a Groww profile (Broker page) — the replay uses Groww historical data.',
                          code='no_groww_profile', status=424)
    set_thread_credentials(prof['api_key'], prof['api_secret'], 'groww')
    return _get_client()


def _replay_error(e):
    from api.option_replay import ReplayError
    if isinstance(e, ReplayError):
        return jsonify(error=str(e), code=e.code), e.status
    logger.error(f"Option replay error: {e}")
    return jsonify(error=str(e), code='error'), 500


@app.route('/api/option-replay/meta')
@login_required
def api_option_replay_meta():
    from api.option_replay import INDICES
    return jsonify(indices=INDICES, open='09:15', close='15:30',
                   source='Groww historical 1-minute candles (real trades, incl. expired contracts, from 2020)')


@app.route('/api/option-replay/chain')
@login_required
def api_option_replay_chain():
    """Option chain at a past moment. ?symbol=NIFTY&date=2025-10-27&time=10:30[&expiry=2025-10-28&width=10]"""
    from datetime import date as _date
    from api.option_replay import chain, parse_hhmm
    try:
        client = _replay_client()
        day = _date.fromisoformat(request.args['date'])
        minute = parse_hhmm(request.args.get('time', '09:20'))
        width = max(2, min(int(request.args.get('width', 10)), 30))
        return jsonify(chain(client, request.args.get('symbol', 'NIFTY'), day, minute,
                             request.args.get('expiry') or None, width))
    except (KeyError, ValueError) as e:
        return jsonify(error=f'bad parameter: {e}', code='bad_request'), 400
    except Exception as e:
        return _replay_error(e)


@app.route('/api/option-replay/quote', methods=['POST'])
@login_required
def api_option_replay_quote():
    """Prices of position legs at a past moment. Body: {date, time, legs:[{symbol,gsym,strike,type,expiry}]}"""
    from datetime import date as _date
    from api.option_replay import quote, parse_hhmm
    body = request.get_json(silent=True) or {}
    try:
        client = _replay_client()
        legs = body.get('legs') or []
        if len(legs) > 50:
            return jsonify(error='too many legs (max 50)', code='bad_request'), 400
        return jsonify(quotes=quote(client, legs, _date.fromisoformat(body['date']), parse_hhmm(body['time'])))
    except (KeyError, ValueError) as e:
        return jsonify(error=f'bad parameter: {e}', code='bad_request'), 400
    except Exception as e:
        return _replay_error(e)


@app.route('/api/option-replay/day')
@login_required
def api_option_replay_day():
    """Next / previous trading day from real index candles. ?symbol=NIFTY&date=2025-10-27&dir=1"""
    from datetime import date as _date
    from api.option_replay import step_day
    try:
        client = _replay_client()
        d = step_day(client, request.args.get('symbol', 'NIFTY').upper(),
                     _date.fromisoformat(request.args['date']), 1 if int(request.args.get('dir', 1)) > 0 else -1)
        return jsonify(date=d.isoformat() if d else None)
    except (KeyError, ValueError) as e:
        return jsonify(error=f'bad parameter: {e}', code='bad_request'), 400
    except Exception as e:
        return _replay_error(e)


def _make_leg_closed_cb(sid):
    """Persist a per-leg SL/TP exit: drop the leg from the saved open legs and keep the realized P&L,
    so a restart resumes only the legs that are still open."""
    def cb(mon, leg, reason, leg_pnl):
        with _state_lock:
            tr = all_tracked.get(sid)
            det = dict(tr.get('details', {})) if tr else {}
        det['legs'] = [{k: v for k, v in l.items()} for l in mon.legs]
        det['realized_pnl'] = round(mon.realized_pnl, 4)
        det['closed_legs'] = list(mon.closed_legs)
        update_tracked(sid, legs=det['legs'], details=det, pnl=round(mon.current_pnl, 2))
    return cb


@app.route('/api/place-legs', methods=['POST'])
@login_required
@credits_required('place_legs')
def api_place_legs():
    """Place multiple option legs and optionally start monitoring."""
    from api.orders import place_order
    from config import set_thread_credentials
    data = request.json
    api_key, api_secret, pname, broker = get_profile_creds(data.get('profile_id'))
    if not api_key:
        return jsonify(error="No API profile selected or keys not configured"), 400
    set_thread_credentials(api_key, api_secret, broker)

    legs = data.get('legs', [])
    max_profit = float(data.get('max_profit', 0) or 0)
    max_loss = float(data.get('max_loss', 0) or 0)
    # Risk like the Strategy Builder: whole-trade TP/SL as an amount or as % of the net premium,
    # plus per-leg SL/TP as % of each leg's entry premium (default for all legs, per-leg override).
    risk_in = data.get('risk') or {}
    risk_mode = risk_in.get('mode', 'amount')
    trade_tp_pct = float(risk_in.get('target_pct') or 0)
    trade_sl_pct = float(risk_in.get('sl_pct') or 0)
    leg_sl_pct = float(risk_in.get('leg_sl_pct') or 0)
    leg_tp_pct = float(risk_in.get('leg_tp_pct') or 0)
    if min(trade_tp_pct, trade_sl_pct, leg_sl_pct, leg_tp_pct) < 0:
        return jsonify(error='TP / SL values cannot be negative'), 400

    results = []
    placed_legs = []
    for leg in legs:
        result = place_order(leg['product_id'], leg['symbol'], int(leg['size']), leg['side'])
        ok = result is not None
        results.append({'symbol': leg['symbol'], 'side': leg['side'], 'size': leg['size'], 'success': ok})
        if ok:
            placed_legs.append({
                'product_id': leg['product_id'], 'symbol': leg['symbol'],
                'type': leg.get('type', ''), 'strike': leg.get('strike', ''),
                'side': leg['side'], 'size': int(leg['size']),
                'entry_price': float(leg.get('mark', 0)),
                'sl_pct': leg.get('sl_pct'), 'tp_pct': leg.get('tp_pct'),
            })
            position_tracker.open(current_user_id(), leg['product_id'], leg['symbol'],
                type=leg.get('type', ''), strike=leg.get('strike', ''),
                side=leg['side'], size=int(leg['size']),
                entry_price=float(leg.get('mark', 0)),
                asset=data.get('asset', 'BTC'), source='Option Chain')

    # Always track the strategy
    asset = data.get('asset', 'BTC')
    sid = str(uuid.uuid4())[:8]
    if placed_legs and risk_mode == 'pct':
        from strategy.builder_common import premium_targets
        from config import get_contract_value as _gcv
        _net, max_profit, max_loss = premium_targets(placed_legs, _gcv(asset), trade_tp_pct, trade_sl_pct)
    if placed_legs:
        leg_names = ', '.join(l['symbol'] for l in placed_legs[:3])
        track_strategy(sid, 'Option Chain', f"{asset} {leg_names}", current_user_id(),
                       details={'legs': placed_legs, 'max_profit': max_profit, 'max_loss': max_loss, 'asset': asset,
                                'profile_id': data.get('profile_id'), 'leg_sl_pct': leg_sl_pct,
                                'leg_tp_pct': leg_tp_pct, 'realized_pnl': 0.0,
                                'risk': {'mode': risk_mode, 'target_pct': trade_tp_pct, 'sl_pct': trade_sl_pct}})
        record_start(sid, {
            'asset': asset, 'source': 'Option Chain',
            'legs': len(placed_legs), 'max_profit': max_profit, 'max_loss': max_loss,
            'expiry_date': data.get('expiry', ''),
            'lot_size': placed_legs[0]['size'] if placed_legs else 0,
            'leg_details': ', '.join(f"{l['side'].upper()} {l.get('type','')} {l.get('strike','')}" for l in placed_legs[:4]),
        }, user_id=current_user_id())

    # Start monitor if ANY trade-level or per-leg TP/SL is set and all orders succeeded
    has_leg_limits = leg_sl_pct > 0 or leg_tp_pct > 0 or any(
        float(l.get('sl_pct') or 0) > 0 or float(l.get('tp_pct') or 0) > 0 for l in placed_legs)
    monitor_id = None
    if (max_profit > 0 or max_loss > 0 or has_leg_limits) and placed_legs and all(r['success'] for r in results):
        from strategy.monitor import StrategyMonitor
        from config import get_contract_value
        mon = StrategyMonitor(
            legs=placed_legs, max_profit=max_profit, max_loss=max_loss,
            asset=asset, lot_size=get_contract_value(asset),
            leg_sl_pct=leg_sl_pct, leg_tp_pct=leg_tp_pct,
            on_leg_closed=_make_leg_closed_cb(sid),
        )
        mon.user_id = current_user_id()
        mon.sid = sid
        mon.profile_id = data.get('profile_id')
        monitor_id = sid
        active_monitors[monitor_id] = {'monitor': mon, 'user_id': current_user_id(), 'profile_id': data.get('profile_id')}
        mon.on_complete = lambda pnl, reason: (update_tracked(sid, status='completed', pnl=round(pnl, 2)), record_end(sid, pnl, 0))
        mon.start()
    elif placed_legs and not (max_profit > 0 or max_loss > 0 or has_leg_limits):
        # No monitor — mark as completed immediately (manual trade)
        update_tracked(sid, status='open (no monitor)')

    return jsonify(results=results, monitor_id=monitor_id)


@app.route('/api/positions')
@login_required
def api_positions():
    """Return open option positions with live mark prices."""
    import re
    from api.positions import get_positions
    from config import set_thread_credentials
    api_key, api_secret, _, broker = get_profile_creds(request.args.get('profile_id'))
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    set_thread_credentials(api_key, api_secret, broker)

    positions = get_positions()

    # Fetch live tickers for mark prices
    mark_prices = {}
    try:
        import requests as req
        import config as cfg
        from auth import get_headers
        path = '/v2/tickers'
        qs = '?contract_types=call_options,put_options'
        headers = get_headers('GET', path, qs)
        resp = req.get(f'{cfg.BASE_URL}{path}{qs}', headers=headers, timeout=10)
        if resp.ok:
            for t in resp.json().get('result', []):
                mark_prices[t.get('product_id')] = float(t.get('mark_price', 0))
    except Exception:
        pass

    result = []
    for p in positions:
        size = int(p.get('size', 0))
        if size == 0:
            continue
        sym = p.get('product_symbol', '')
        m = re.match(r'^(C|P)-(\w+)-(\d+)-\d+$', sym)
        opt_type = 'call' if (m and m.group(1) == 'C') else 'put' if m else 'unknown'
        strike = m.group(3) if m else '0'
        side = 'sell' if size < 0 else 'buy'
        pid = p.get('product_id')
        entry = float(p.get('entry_price', 0))
        mark = mark_prices.get(pid, entry)
        # contract_value: BTC options = 0.001, ETH options = 0.01
        asset = m.group(2) if m else 'BTC'
        from config import get_contract_value
        cv = get_contract_value(asset)
        direction = 1 if side == 'buy' else -1
        pnl = direction * (mark - entry) * abs(size) * cv
        result.append({
            'symbol': sym, 'product_id': pid, 'type': opt_type,
            'strike': strike, 'side': side, 'size': abs(size),
            'entry_price': entry, 'mark_price': mark,
            'pnl': round(pnl, 2), 'asset': asset,
        })
    return jsonify(positions=result)



@app.route('/api/close-position', methods=['POST'])
@login_required
def api_close_position():
    """Close a single position leg."""
    from api.orders import place_order
    from config import set_thread_credentials
    data = request.json or {}
    for field in ('side', 'product_id', 'symbol', 'size'):
        if field not in data:
            return jsonify(error=f"Missing required field: {field}"), 400
    try:
        size = int(data['size'])
    except (ValueError, TypeError):
        return jsonify(error="size must be an integer"), 400
    if data['side'] not in ('buy', 'sell'):
        return jsonify(error="side must be 'buy' or 'sell'"), 400
    api_key, api_secret, _, broker = get_profile_creds(data.get('profile_id'))
    if not api_key:
        return jsonify(error="No API profile selected"), 400
    set_thread_credentials(api_key, api_secret, broker)
    close_side = 'buy' if data['side'] == 'sell' else 'sell'
    result = place_order(data['product_id'], data['symbol'], size, close_side)
    if result is not None:
        position_tracker.close(current_user_id(), data['product_id'])
        # Also try closing on peer
        if PEER_PORT:
            try:
                import requests as req
                token = request.headers.get('Authorization', '').replace('Bearer ', '')
                req.post(f'http://127.0.0.1:{PEER_PORT}/api/close-position',
                         json=data, headers={'Authorization': f'Bearer {token}'}, timeout=5)
            except Exception:
                pass
    return jsonify(success=result is not None)

@app.route('/api/monitor/<mid>')
@login_required
def api_monitor_status(mid):
    entry = active_monitors.get(mid)
    if entry and entry['user_id'] == current_user_id():
        return jsonify(**entry['monitor'].get_status())
    if PEER_PORT:
        try:
            import requests as req
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            r = req.get(f'http://127.0.0.1:{PEER_PORT}/api/monitor/{mid}',
                        headers={'Authorization': f'Bearer {token}'}, timeout=3)
            if r.ok: return jsonify(r.json())
        except Exception: pass
    return jsonify(error="Not found"), 404


@app.route('/api/monitor/<mid>/stop', methods=['POST'])
@login_required
def api_monitor_stop(mid):
    entry = active_monitors.get(mid)
    if not entry or entry['user_id'] != current_user_id():
        if PEER_PORT:
            try:
                import requests as req
                token = request.headers.get('Authorization', '').replace('Bearer ', '')
                r = req.post(f'http://127.0.0.1:{PEER_PORT}/api/monitor/{mid}/stop',
                             headers={'Authorization': f'Bearer {token}'}, timeout=10)
                if r.ok: return jsonify(r.json())
            except Exception: pass
        return jsonify(error="Not found"), 404
    from config import set_thread_credentials
    api_key, api_secret, _, broker = get_profile_creds(entry.get('profile_id'))
    if api_key:
        set_thread_credentials(api_key, api_secret, broker)
    entry['monitor'].stop()
    return jsonify(status="stopped")


# ── Chart Routes ──

@app.route('/api/chart-data')
@login_required
def api_chart_data():
    from api.chart import get_candles, detect_structure, calc_indicators
    symbol = request.args.get('symbol', 'NIFTY')
    interval = request.args.get('interval', '1h')
    indicators = request.args.get('indicators', '').split(',') if request.args.get('indicators') else []
    candles = get_candles(symbol, interval)
    if not candles:
        return jsonify(error='Failed to fetch data'), 500
    structure = detect_structure(candles)
    ind_data = calc_indicators(candles, indicators) if indicators else {}
    return jsonify(candles=candles, indicators=ind_data, **structure)


# ── Strategy Builder Routes ──

builder_scheduler_strategies = {}  # sid -> {strategy, thread, running, user_id, ...}


def _deploy_builder_recurring(data, asset):
    """Start a recurring BuilderScheduler for this builder config."""
    from strategy.builder_scheduler import BuilderScheduler
    uid = current_user_id()
    profile_id = data.get('profile_id')
    sid = str(uuid.uuid4())[:8]

    sched = BuilderScheduler(config=data, asset=asset, profile_id=profile_id)
    sched._sid = sid
    sched._user_id = uid
    sched._log_queue = queue.Queue(maxsize=500)
    sched._log_history = []
    import config as _cfg
    # Resolve credentials + broker from the profile explicitly (do NOT rely on
    # thread-local defaults, which fall back to 'demo'/testnet and would route
    # a live strategy's orders to the testnet endpoint).
    p_key, p_secret, _pname, p_broker = get_profile_creds(profile_id)
    sched._api_key = p_key or _cfg.get_api_key()
    sched._api_secret = p_secret or _cfg.get_api_secret()
    sched._broker = p_broker or getattr(_cfg._thread_local, 'broker', '') or 'demo'
    # Mark running BEFORE registering so a dashboard poll between registration
    # and initialize() (on the worker thread) can't see _running=False and
    # mark the strategy completed.
    sched._running = True

    entry = {'strategy': sched, 'thread': None, 'running': True,
             'user_id': uid, 'profile_id': profile_id, 'params': data,
             'log_queue': sched._log_queue, 'log_history': sched._log_history}
    builder_scheduler_strategies[sid] = entry
    track_strategy(sid, 'Strategy Builder (Recurring)', data.get('name', 'Unnamed'),
                   uid, details=data)

    def _run():
        try:
            sched.initialize()
            sched.monitor()
        except Exception as e:
            logger.error(f"[builder-sched] {sid} error: {e}")
        finally:
            entry['running'] = False
            update_tracked(sid, status='completed', pnl=round(sched.cumulative_pnl, 2))

    entry['thread'] = threading.Thread(target=_run, daemon=True)
    entry['thread'].start()
    update_tracked(sid, status='running')
    return jsonify(status='deployed', sid=sid, recurring=True)


@app.route('/api/strategy-builder/stop-recurring', methods=['POST'])
@login_required
def api_stop_builder_recurring():
    sid = request.json.get('sid')
    e = builder_scheduler_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    try:
        profile_id = e.get('profile_id')
        if profile_id:
            p = get_profile(int(profile_id), e['user_id'])
            if p:
                from config import set_thread_credentials
                set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
        e['strategy'].close_all()
    except Exception as ex:
        logger.error(f"[builder-sched stop] {sid}: {ex}")
    e['running'] = False
    return jsonify(status='stopped')


@app.route('/api/strategy-builder/status/<sid>')
@login_required
def api_builder_recurring_status(sid):
    e = builder_scheduler_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return jsonify(error="Not found"), 404
    strat = e.get('strategy')
    if not strat:
        return jsonify(running=False)
    # Price against the strategy's broker so running PnL isn't frozen at entry.
    try:
        from config import set_thread_credentials, set_thread_broker
        if getattr(strat, '_api_key', None):
            set_thread_credentials(strat._api_key, strat._api_secret, getattr(strat, '_broker', None))
        elif getattr(strat, '_broker', None):
            set_thread_broker(strat._broker)
    except Exception:
        pass
    data = strat.status()
    data['running'] = e.get('running', False) and data.get('running', False)
    return jsonify(data)


def _builder_broker_option_positions(e, strat):
    """Live broker option positions for this builder's profile + asset, annotated with
    who owns them (this strategy / another tracked strategy / nobody)."""
    import re
    from api.positions import get_positions
    from config import set_thread_credentials
    api_key, api_secret, _, broker = get_profile_creds(e.get('profile_id'))
    if api_key:
        set_thread_credentials(api_key, api_secret, broker)
    elif getattr(strat, '_api_key', None):
        set_thread_credentials(strat._api_key, strat._api_secret, getattr(strat, '_broker', None))
    positions = get_positions()
    if positions is None:
        return None
    mine = strat.owned_product_ids()
    tracked = {p.product_id: (p.source or 'tracked') for p in position_tracker.get_user_positions(e['user_id'])}
    for sid2, e2 in builder_scheduler_strategies.items():             # other recurring builders
        s2 = e2.get('strategy')
        if s2 is not None and s2 is not strat and e2.get('running'):
            for pid in s2.owned_product_ids():
                tracked.setdefault(pid, f'Strategy Builder (Recurring) {sid2}')
    asset = (strat.asset or 'BTC').upper()
    out = []
    for p in positions:
        size = int(p.get('size', 0) or 0)
        sym = p.get('product_symbol', '') or ''
        m = re.match(r'^(C|P)-(\w+)-(\d+)-(\d{6})$', sym)
        if size == 0 or not m or m.group(2).upper() != asset:
            continue
        pid = p.get('product_id')
        owner = 'this strategy' if pid in mine else tracked.get(pid)
        out.append({'product_id': pid, 'symbol': sym, 'type': 'call' if m.group(1) == 'C' else 'put',
                    'strike': m.group(3), 'side': 'sell' if size < 0 else 'buy', 'size': abs(size),
                    'entry_price': float(p.get('entry_price', 0) or 0),
                    'expiry': f'{m.group(4)[0:2]}-{m.group(4)[2:4]}-20{m.group(4)[4:6]}',
                    'owner': owner, 'adoptable': owner is None})
    return out


@app.route('/api/strategy-builder/orphans/<sid>')
@login_required
def api_builder_recurring_orphans(sid):
    """Broker option positions that could be re-attached to this recurring builder."""
    e = builder_scheduler_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id() or not e.get('strategy'):
        return jsonify(error="Not found"), 404
    rows = _builder_broker_option_positions(e, e['strategy'])
    if rows is None:
        return jsonify(error="Could not fetch broker positions"), 502
    return jsonify(positions=rows)


@app.route('/api/strategy-builder/adopt/<sid>', methods=['POST'])
@login_required
def api_builder_recurring_adopt(sid):
    """Re-attach selected broker legs to this recurring builder (no orders are placed).
    Body: {product_ids: [...]}. Legs are grouped into one position per expiry and get the
    strategy's TP/SL monitor + square-off/expiry watcher."""
    e = builder_scheduler_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id() or not e.get('strategy'):
        return jsonify(error="Not found"), 404
    strat = e['strategy']
    if not (e.get('running') and strat._running):
        return jsonify(error="Strategy is not running"), 400
    wanted = {int(x) for x in (request.json or {}).get('product_ids', []) if str(x).isdigit()}
    if not wanted:
        return jsonify(error="No positions selected"), 400
    rows = _builder_broker_option_positions(e, strat)
    if rows is None:
        return jsonify(error="Could not fetch broker positions"), 502
    picked = [r for r in rows if r['product_id'] in wanted]
    blocked = [r['symbol'] for r in picked if not r['adoptable']]
    if blocked:
        return jsonify(error=f"Already owned by a strategy: {', '.join(blocked)}"), 409
    if len(picked) != len(wanted):
        return jsonify(error="Some selected positions are no longer open on the broker"), 409
    by_expiry = {}
    for r in picked:
        by_expiry.setdefault(r['expiry'], []).append(
            {k: r[k] for k in ('product_id', 'symbol', 'type', 'strike', 'side', 'size', 'entry_price')})
    ids = []
    for expiry, legs in by_expiry.items():
        eid = strat.adopt_positions(legs, expiry=expiry)
        if eid:
            ids.append(eid)
    logger.info(f"[builder-sched adopt] {sid}: re-attached {len(picked)} legs as entries {ids}")
    return jsonify(status='adopted', entries=ids, legs=len(picked))


@app.route('/api/strategy-builder/stream/<sid>')
@login_required
def api_builder_recurring_stream(sid):
    e = builder_scheduler_strategies.get(sid)
    if not e or e.get('user_id') != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    q = e.get('log_queue')
    history = e.get('log_history', [])

    def generate():
        for msg in list(history):
            yield f"data: {msg}\n\n"
        if q is None:
            return
        while True:
            try:
                msg = q.get(timeout=30)
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield ": heartbeat\n\n"
    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/strategy-builder/save', methods=['POST'])
@login_required
def api_save_strategy_builder():
    data = request.json
    data['user_id'] = current_user_id()
    sid = str(uuid.uuid4())[:8]
    saved = getattr(app, '_saved_strategies', {})
    saved[sid] = data
    app._saved_strategies = saved
    return jsonify(status='saved', sid=sid)


def _deploy_builder_groww(data, asset, legs_cfg, broker):
    """Place Strategy Builder legs on NSE/BSE options through the Groww API.

    Resolves expiry/strikes from the Groww chain, sends BUY legs first, records a
    leg only after Groww confirms it EXECUTED, then arms a TP/SL StrategyMonitor
    (Groww marks + Groww close orders) from the net premium.
    """
    from api.groww import get_groww_expiries, get_groww_chain
    from strategy.builder_common import resolve_builder_expiry, premium_targets
    from strategy import groww_exec
    from strategy.monitor import StrategyMonitor

    if broker != 'groww':
        return jsonify(error=f"{asset} orders need a Groww profile (selected broker: {broker})"), 400

    expiries = get_groww_expiries(asset)
    if not expiries:
        return jsonify(error="Could not fetch Groww expiries"), 500
    expiry = resolve_builder_expiry(data.get('expiry', 'weekly'), expiries)
    if not expiry:
        return jsonify(error="Could not resolve expiry"), 500
    chain, spot, _ = get_groww_chain(asset, expiry)
    if not chain or not spot:
        return jsonify(error="Failed to fetch Groww option chain"), 500

    execu = data.get('execution', {}) or {}
    lots_per_leg = int(execu.get('lots', 1))
    product = groww_exec.broker_product(execu)
    square_off_at = None
    if product == 'MIS':
        # Intraday: same-day square-off at the configured time (capped at the MIS cutoff).
        from datetime import datetime as _dt
        from strategy.builder_scheduler import _parse_hhmm
        hh, mm = groww_exec.intraday_squareoff(*_parse_hhmm(execu.get('square_off', '15:15'), 15, 15))
        now = _dt.now(groww_exec.IST)
        square_off_at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now >= square_off_at:
            return jsonify(error=f"Intraday (MIS) square-off {hh:02d}:{mm:02d} IST has already passed today; "
                                 f"use Overnight (NRML) or deploy earlier"), 400
    placed_legs, results, err = groww_exec.place_legs(legs_cfg, chain, spot, asset, lots_per_leg,
                                                      product=product)
    if err:
        return jsonify(error=err), 400
    if not placed_legs:
        return jsonify(error="All orders failed", results=results), 500
    for l in placed_legs:
        position_tracker.open(current_user_id(), l['product_id'], l['symbol'], type=l['type'],
                              strike=l['strike'], side=l['side'], size=l['size'],
                              entry_price=l['entry_price'], asset=asset, source='Strategy Builder')

    failed = any(not r['success'] for r in results)
    lot_size = groww_exec.lot_size_for(asset)
    sid = str(uuid.uuid4())[:8]
    data['legs'] = placed_legs
    data['asset'] = asset
    data['lot_size'] = lot_size
    record_start(sid, {
        'asset': asset, 'source': 'Strategy Builder', 'name': data.get('name', 'Unnamed'),
        'legs': len(placed_legs), 'expiry_date': expiry, 'lot_size': lot_size,
        'leg_details': ', '.join(f"{l['side'].upper()} {l.get('type','')} {l.get('strike','')}" for l in placed_legs[:4]),
    }, user_id=current_user_id())

    risk = data.get('risk', {})
    _sl, _tp = risk.get('sl_pct', None), risk.get('target_pct', None)
    sl_pct = float(100 if _sl is None else _sl)
    tgt_pct = float(50 if _tp is None else _tp)
    net, max_profit, max_loss = premium_targets(placed_legs, groww_exec.GROWW_CONTRACT_VALUE, tgt_pct, sl_pct)
    data['net_premium'] = round(net, 4)
    data['max_profit'] = max_profit
    data['max_loss'] = max_loss
    data['product'] = product
    data['square_off_at'] = square_off_at.isoformat() if square_off_at else None
    track_strategy(sid, 'Strategy Builder', data.get('name', 'Unnamed'), current_user_id(), details=data)

    monitor_id = None
    # A partial fill leaves an unhedged structure: do not auto-manage it.
    from strategy.builder_common import has_leg_limits
    _leg_lim = has_leg_limits(placed_legs)
    if not failed and (max_profit > 0 or max_loss > 0 or _leg_lim or square_off_at):
        _HUGE = 1e12
        mon = StrategyMonitor(legs=placed_legs,
                              max_profit=max_profit if max_profit > 0 else _HUGE,
                              max_loss=max_loss if max_loss > 0 else _HUGE,
                              asset=asset, lot_size=groww_exec.GROWW_CONTRACT_VALUE, broker='groww',
                              on_leg_closed=_make_leg_closed_cb(sid), square_off_at=square_off_at)
        mon.user_id = current_user_id()
        mon.sid = sid
        mon.profile_id = data.get('profile_id')
        monitor_id = sid
        active_monitors[monitor_id] = {'monitor': mon, 'user_id': current_user_id(), 'profile_id': data.get('profile_id')}
        mon.on_complete = lambda pnl, reason: (update_tracked(sid, status='completed', pnl=round(pnl, 2)), record_end(sid, pnl, 0))
        mon.start()
        update_tracked(sid, status='running')
    else:
        update_tracked(sid, status='open (partial - check Groww)' if failed else 'open (no monitor)')

    resp = dict(status='partial' if failed else 'deployed', sid=sid, results=results, monitor_id=monitor_id)
    if failed:
        resp['warning'] = 'Some legs failed; open legs remain on Groww and are NOT monitored. Review positions.'
    return jsonify(resp)


@app.route('/api/strategy-builder/deploy', methods=['POST'])
@login_required
@credits_required('deploy_builder')
def api_deploy_strategy_builder():
    from api.chain import get_option_chain_full, get_expiries
    from api.orders import place_order
    from config import set_thread_credentials
    from strategy.monitor import StrategyMonitor

    data = request.json
    api_key, api_secret, pname, broker = get_profile_creds(data.get('profile_id'))
    if not api_key:
        return jsonify(error="No API profile selected or keys not configured"), 400
    set_thread_credentials(api_key, api_secret, broker)

    asset = data.get('underlying', 'BTC')
    legs_cfg = data.get('legs', [])
    if not legs_cfg:
        return jsonify(error="No legs defined"), 400

    # NSE/BSE underlyings are traded through Groww (Delta has no such products).
    if asset not in DELTA_ASSETS:
        if data.get('recurring'):
            if broker != 'groww':
                return jsonify(error=f"{asset} orders need a Groww profile (selected broker: {broker})"), 400
        else:
            return _deploy_builder_groww(data, asset, legs_cfg, broker)

    # Recurring mode: hand the whole config to the BuilderScheduler, which opens
    # the strategy on the configured weekdays/time (and days-before-expiry) and
    # repeats — instead of placing legs once right now.
    if data.get('recurring'):
        return _deploy_builder_recurring(data, asset)

    # Resolve expiry — supports logical types (weekly/next_weekly/monthly/
    # next_monthly) via the shared resolver, a literal DD-MM-YYYY, or the legacy
    # current_week/next_week/current_month/next_month keys.
    from api.expiry_resolver import resolve_expiry, EXPIRY_TYPES
    expiry_key = data.get('expiry', 'weekly')
    expiries = get_expiries(asset)
    if not expiries:
        return jsonify(error="Could not fetch expiries"), 500
    _legacy = {'current_week': 'weekly', 'next_week': 'next_weekly',
               'current_month': 'monthly', 'next_month': 'next_monthly'}
    expiry_key = _legacy.get(expiry_key, expiry_key)
    if expiry_key in EXPIRY_TYPES:
        expiry = resolve_expiry(expiry_key, expiries)
    elif expiry_key in expiries:
        expiry = expiry_key  # literal date
    else:
        expiry = expiries[0]
    if not expiry:
        return jsonify(error=f"Could not resolve expiry '{expiry_key}'"), 500

    # Fetch chain
    chain, spot, _ = get_option_chain_full(expiry, asset)
    if not chain or not spot:
        return jsonify(error="Failed to fetch option chain"), 500

    # Build sorted strike list and find ATM index
    strikes = [float(row['strike']) for row in chain]
    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))

    # Resolve each leg to a real option
    import re
    from strategy.builder_common import leg_limits
    results = []
    placed_legs = []
    lots_per_leg = int(data.get('execution', {}).get('lots', 1))
    for leg in legs_cfg:
        opt_type = 'call' if leg['type'] == 'CE' else 'put'
        strike_key = leg.get('strike', 'ATM')
        if leg.get('strike_mode') == 'delta':
            from api.delta_finder import find_target_delta_options
            tgt = abs(float(leg.get('target_delta', 0.20)))
            bc, bp = find_target_delta_options(chain, tgt, tolerance=float(leg.get('delta_tolerance', 0.10)))
            best = bc if opt_type == 'call' else bp
            if not best or not best.get('product_id'):
                results.append({'strike': f'delta {tgt}', 'type': leg['type'], 'success': False, 'error': 'No delta match'})
                continue
            opt = {'product_id': best.get('product_id'), 'symbol': best.get('symbol', ''),
                   'strike': best.get('strike_price'), 'mark_price': best.get('mark_price', 0)}
        else:
            m = re.match(r'(ATM|OTM|ITM)(\d*)', strike_key)
            offset = 0
            if m:
                offset = int(m.group(2)) if m.group(2) else 0
                if m.group(1) == 'OTM':
                    offset = offset if opt_type == 'call' else -offset
                elif m.group(1) == 'ITM':
                    offset = -offset if opt_type == 'call' else offset
            idx = max(0, min(atm_idx + offset, len(chain) - 1))
            opt = chain[idx].get(opt_type)
            if not opt or not opt.get('product_id'):
                results.append({'strike': strike_key, 'type': leg['type'], 'success': False, 'error': 'No option found'})
                continue

        size = int(leg.get('lots', 1)) * lots_per_leg
        order = place_order(opt['product_id'], opt['symbol'], size, leg['side'])
        ok = order is not None
        results.append({'symbol': opt['symbol'], 'side': leg['side'], 'size': size, 'success': ok})
        if ok:
            from api.orders import order_fill_price
            mark = float(opt.get('mark_price', 0) or 0)
            fill = order_fill_price(order, fallback=mark)       # executed price, not the mark
            results[-1]['fill_price'] = fill
            placed_legs.append({
                'product_id': opt['product_id'], 'symbol': opt['symbol'],
                'type': leg['type'], 'strike': opt['strike'],
                'side': leg['side'], 'size': size,
                'entry_price': fill, 'entry_mark': mark, **leg_limits(leg),
            })
            position_tracker.open(current_user_id(), opt['product_id'], opt['symbol'],
                type=leg['type'], strike=opt['strike'],
                side=leg['side'], size=size,
                entry_price=fill,
                asset=asset, source='Strategy Builder')

    if not placed_legs:
        return jsonify(error="All orders failed", results=results), 500

    sid = str(uuid.uuid4())[:8]
    data['legs'] = placed_legs  # overwrite abstract config with actual placed legs (with product_id)
    record_start(sid, {
        'asset': asset, 'source': 'Strategy Builder',
        'name': data.get('name', 'Unnamed'), 'legs': len(placed_legs),
        'expiry_date': expiry,
        'lot_size': lots_per_leg,
        'leg_details': ', '.join(f"{l['side'].upper()} {l.get('type','')} {l.get('strike','')}" for l in placed_legs[:4]),
    }, user_id=current_user_id())

    # Start monitor if risk targets are set. Default TP 50% / SL 100% when the
    # config omits them (matches the builder UI); an explicit 0 disables.
    risk = data.get('risk', {})
    _sl = risk.get('sl_pct', None)
    _tp = risk.get('target_pct', None)
    sl_pct = float(100 if _sl is None else _sl)
    tgt_pct = float(50 if _tp is None else _tp)
    lot_sizes = {'BTC': 0.001, 'ETH': 0.01}
    lot_size = lot_sizes.get(asset, 0.001)
    # TP / SL = target% / sl% of the NET premium (sell - buy) at the executed prices
    from strategy.builder_common import premium_targets
    net_premium, max_profit, max_loss = premium_targets(placed_legs, lot_size, tgt_pct, sl_pct)
    data['net_premium'] = round(net_premium, 4)

    data['max_profit'] = max_profit
    data['max_loss'] = max_loss
    data['asset'] = asset
    data['lot_size'] = lot_size
    track_strategy(sid, 'Strategy Builder', data.get('name', 'Unnamed'), current_user_id(), details=data)

    monitor_id = None
    # Arm the monitor when the overall TP/SL or ANY leg's own SL/TP is set. The overall
    # TP/SL then covers the whole trade, including P&L already booked by closed legs.
    from strategy.builder_common import has_leg_limits
    if max_profit > 0 or max_loss > 0 or has_leg_limits(placed_legs):
        mon = StrategyMonitor(
            legs=placed_legs, max_profit=max_profit, max_loss=max_loss,
            asset=asset, lot_size=lot_size,
            on_leg_closed=_make_leg_closed_cb(sid),
        )
        mon.user_id = current_user_id()
        mon.sid = sid
        mon.profile_id = data.get('profile_id')
        monitor_id = sid
        active_monitors[monitor_id] = {'monitor': mon, 'user_id': current_user_id(), 'profile_id': data.get('profile_id')}
        mon.on_complete = lambda pnl, reason: (update_tracked(sid, status='completed', pnl=round(pnl, 2)), record_end(sid, pnl, 0))
        mon.start()
        update_tracked(sid, status='running')
    else:
        update_tracked(sid, status='open (no monitor)')

    return jsonify(status='deployed', sid=sid, results=results, monitor_id=monitor_id)


@app.route('/api/strategy-builder/paper-trade', methods=['POST'])
@login_required
@credits_required('paper_trade')
def api_paper_trade_strategy_builder():
    data = request.json
    sid = str(uuid.uuid4())[:8]
    track_strategy(sid, 'Strategy Builder (Paper)', data.get('name', 'Unnamed'), current_user_id(), details=data)
    update_tracked(sid, status='paper')
    return jsonify(status='paper', sid=sid)


# ── Credits API ──

@app.route('/api/credits')
@login_required
def api_credits():
    creds = get_user_credits(current_user_id())
    return jsonify(creds or {})


@app.route('/api/credits/history')
@login_required
def api_credits_history():
    return jsonify(history=get_credit_history(current_user_id()))


@app.route('/api/credits/costs')
@login_required
def api_credit_costs():
    return jsonify(costs=CREDIT_COSTS)


# ── Admin Routes ──

@app.route('/api/admin/users')
@login_required
@admin_required
def api_admin_users():
    return jsonify(users=get_all_users())


@app.route('/api/admin/stats')
@login_required
@admin_required
def api_admin_stats():
    conn = get_db()
    total = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
    creds = conn.execute('SELECT COALESCE(SUM(credits_remaining),0), COALESCE(SUM(credits_used),0) FROM user_credits').fetchone()
    plans_count = conn.execute('SELECT COUNT(*) FROM plans').fetchone()[0]
    conn.close()
    return jsonify(total_users=total, credits_available=creds[0], credits_used=creds[1], plans_count=plans_count)


@app.route('/api/admin/plans')
@login_required
@admin_required
def api_admin_plans():
    return jsonify(plans=get_all_plans())


@app.route('/api/admin/add-credits', methods=['POST'])
@login_required
@admin_required
def api_admin_add_credits():
    d = request.json
    uid = d.get('user_id')
    amount = int(d.get('amount', 0))
    desc = d.get('description', 'Admin grant')
    if not uid or amount == 0:
        return jsonify(error='user_id and amount required'), 400
    add_credits(uid, amount, desc)
    return jsonify(status='ok')


@app.route('/api/admin/set-plan', methods=['POST'])
@login_required
@admin_required
def api_admin_set_plan():
    d = request.json
    if not set_user_plan(d.get('user_id'), d.get('plan_id')):
        return jsonify(error='Invalid plan'), 400
    return jsonify(status='ok')


@app.route('/api/admin/set-admin', methods=['POST'])
@login_required
@admin_required
def api_admin_set_admin():
    d = request.json
    set_admin(d.get('user_id'), d.get('is_admin', False))
    return jsonify(status='ok')


@app.route('/api/admin/enabled-strategies')
@login_required
@admin_required
def api_admin_get_enabled():
    from models import get_setting
    import json as _json
    val = get_setting('enabled_strategies')
    return jsonify(enabled=_json.loads(val) if val else None)


@app.route('/api/admin/enabled-strategies', methods=['POST'])
@login_required
@admin_required
def api_admin_set_enabled():
    from models import set_setting
    import json as _json
    enabled = request.json.get('enabled')
    set_setting('enabled_strategies', _json.dumps(enabled))
    return jsonify(status='ok')


@app.route('/api/enabled-strategies')
def api_public_enabled():
    from models import get_setting
    import json as _json
    val = get_setting('enabled_strategies')
    return jsonify(enabled=_json.loads(val) if val else None)


@app.route('/api/admin/user-history/<int:uid>')
@login_required
@admin_required
def api_admin_user_history(uid):
    return jsonify(history=get_credit_history(uid, 100))


# ── Unified Strategy Tracker API ──

@app.route('/api/tracked-positions')
@login_required
def api_tracked_positions():
    """Return all positions — from broker + position tracker, deduplicated."""
    from api.live_pnl import compute_live_legs
    uid = current_user_id()

    # 1. Get positions from broker API if profile provided (and reconcile)
    broker_positions = []
    profile_id = request.args.get('profile_id', '')
    if profile_id:
        import re
        from api.positions import get_positions
        from config import set_thread_credentials
        api_key, api_secret, _, broker = get_profile_creds(profile_id)
        if api_key:
            set_thread_credentials(api_key, api_secret, broker)
            positions = get_positions()
            # Reconcile: remove tracked positions that broker says are closed
            if positions is not None:
                position_tracker.reconcile_with_broker(uid, positions)
            for p in (positions or []):
                size = int(p.get('size', 0))
                if size == 0:
                    continue
                sym = p.get('product_symbol', '')
                m = re.match(r'^(C|P)-(\w+)-(\d+)-\d+$', sym)
                if m:
                    opt_type = 'call' if m.group(1) == 'C' else 'put'
                    strike = m.group(3)
                    asset = m.group(2)
                else:
                    opt_type = 'futures'
                    strike = '0'
                    asset = 'BTC' if 'BTC' in sym else 'ETH' if 'ETH' in sym else 'BTC'
                side = 'sell' if size < 0 else 'buy'
                pid = p.get('product_id')
                entry = float(p.get('entry_price', 0))
                broker_positions.append({
                    'product_id': pid, 'symbol': sym, 'type': opt_type,
                    'strike': strike, 'side': side, 'size': abs(size),
                    'entry_price': entry, 'asset': asset, 'source': 'Broker',
                })

    # 2. Get positions from tracker (after reconciliation removed stale ones)
    tracked = position_tracker.to_list(uid, refresh=True)

    # 3. Merge: broker positions + tracked (dedup by product_id)
    seen = set()
    merged = []
    for p in tracked:
        if p.get('product_id'):
            seen.add(p['product_id'])
        merged.append(p)
    for p in broker_positions:
        if p.get('product_id') not in seen:
            merged.append(p)

    # 3b. Merge positions from peer (old) instance
    if PEER_PORT:
        try:
            import requests as req
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            r = req.get(f'http://127.0.0.1:{PEER_PORT}/api/tracked-positions',
                        headers={'Authorization': f'Bearer {token}'}, params={'profile_id': profile_id}, timeout=3)
            if r.ok:
                for p in r.json().get('positions', []):
                    pid = p.get('product_id')
                    if pid and pid not in seen:
                        seen.add(pid)
                        p['_peer'] = True
                        merged.append(p)
        except Exception:
            pass

    # 4. Compute live prices for all
    if merged:
        from api.pricing import get_current_price
        for p in merged:
            if p.get('current_mark') and p.get('current_pnl') is not None:
                continue  # already has live data from tracker
            pid = p.get('product_id')
            asset = p.get('asset', 'BTC')
            if pid:
                try:
                    data = get_current_price(pid, asset)
                    if data and data.get('mark_price'):
                        mark = float(data['mark_price'])
                        entry = float(p.get('entry_price', 0))
                        lot_size = 0.01 if asset == 'ETH' else 0.001
                        d = 1 if p.get('side') == 'buy' else -1
                        p['current_mark'] = round(mark, 2)
                        p['mark_price'] = round(mark, 2)
                        p['current_pnl'] = round(d * (mark - entry) * int(p.get('size', 0)) * lot_size, 2)
                        p['pnl'] = p['current_pnl']
                except Exception:
                    pass

    total_pnl = sum(p.get('current_pnl') or p.get('pnl') or 0 for p in merged)
    return jsonify(positions=merged, total_pnl=round(total_pnl, 2))

@app.route('/api/tracker/strategies')
@login_required
def api_tracker_list():
    return jsonify(strategies=registry.all_statuses(current_user_id()))

@app.route('/api/tracker/<sid>')
@login_required
def api_tracker_detail(sid):
    s = registry.get(sid)
    if s and s.user_id == current_user_id():
        return jsonify(**s.get_status())
    # Fallback: old strategies dict
    e = strategies.get(sid)
    if e and e.get('user_id') == current_user_id():
        strat = e.get('strategy')
        return jsonify(sid=sid, source='AlgoX DN', name=e.get('params', {}).get('asset', 'BTC'),
            user_id=e['user_id'], status='running' if e.get('running') else 'completed',
            running=e.get('running', False), pnl=round(strat.total_pnl, 2) if strat else 0,
            legs=[], logs=[], details=e.get('params', {}))
    return jsonify(error='Not found'), 404

@app.route('/api/tracker/<sid>/logs')
@login_required
def api_tracker_logs(sid):
    last = int(request.args.get('last', 100))
    # Check unified tracker first
    s = registry.get(sid)
    if s and s.user_id == current_user_id():
        return jsonify(sid=sid, logs=s.get_logs(last), running=s.running, pnl=s.current_pnl, status=s.status)
    # Fallback: check old strategies dict (Delta Neutral strategies)
    e = strategies.get(sid)
    if e and e.get('user_id') == current_user_id():
        logs = list(e.get('log_history', []))
        strat = e.get('strategy')
        pnl = round(strat.total_pnl, 2) if strat else 0
        return jsonify(sid=sid, logs=logs[-last:], running=e.get('running', False), pnl=pnl, status='running' if e.get('running') else 'completed')
    # Check new strategy dicts
    for dct in (iv_crush_strategies, call_ratio_strategies, oi_strategies, weekly_dn_strategies, ema_spread_strategies, ema_spread_scheduled_strategies, ema_spread_v2_strategies, ema_trend_strategies, dual_momentum_strategies, strangle_strategies, nse_strangle_strategies, nse_ema_strategies, nse_dn_strategies, nse_dual_momentum_strategies, nse_sector_options_strategies, crypto_futures_strategies, portfolio_strangle_strategies, hybrid_strategies, pivot_st_strategies, builder_scheduler_strategies):
        e = dct.get(sid)
        if e and e.get('user_id') == current_user_id():
            logs = list(e.get('log_history', []))
            return jsonify(sid=sid, logs=logs[-last:], running=e.get('running', False), pnl=0, status='running' if e.get('running') else 'completed')
    # Check active monitors (Option Chain / Strategy Builder)
    m = active_monitors.get(sid)
    if m and m.get('user_id') == current_user_id():
        mon = m['monitor']
        st = mon.get_status()
        return jsonify(sid=sid, logs=st.get('logs', [])[-last:], running=mon.running, pnl=round(mon.current_pnl, 2), status='running' if mon.running else 'completed')
    # Proxy to peer
    if PEER_PORT:
        try:
            import requests as req
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            r = req.get(f'http://127.0.0.1:{PEER_PORT}/api/tracker/{sid}/logs',
                        headers={'Authorization': f'Bearer {token}'}, params={'last': last}, timeout=3)
            if r.ok:
                return jsonify(r.json())
        except Exception:
            pass
    return jsonify(error='Not found'), 404

@app.route('/api/tracker/<sid>/close', methods=['POST'])
@login_required
def api_tracker_close(sid):
    s = registry.get(sid)
    if s and s.user_id == current_user_id():
        s.close()
        return jsonify(status='closed', pnl=s.current_pnl)
    # Fallback: old strategies dict
    e = strategies.get(sid)
    if e and e.get('user_id') == current_user_id() and e.get('strategy'):
        e['strategy'].running = False
        e['strategy'].close_all_positions()
        return jsonify(status='closed')
    # New strategy dicts
    for dct in (iv_crush_strategies, call_ratio_strategies, oi_strategies, weekly_dn_strategies, ema_spread_strategies, ema_spread_scheduled_strategies, ema_spread_v2_strategies, ema_trend_strategies, dual_momentum_strategies, strangle_strategies, nse_strangle_strategies, nse_ema_strategies, nse_dn_strategies, nse_dual_momentum_strategies, nse_sector_options_strategies, crypto_futures_strategies, portfolio_strangle_strategies, hybrid_strategies, pivot_st_strategies, builder_scheduler_strategies):
        e = dct.get(sid)
        if e and e.get('user_id') == current_user_id() and e.get('strategy'):
            e['strategy'].close_all()
            return jsonify(status='closed')
    # Proxy to peer
    if PEER_PORT:
        try:
            import requests as req
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            r = req.post(f'http://127.0.0.1:{PEER_PORT}/api/tracker/{sid}/close',
                         headers={'Authorization': f'Bearer {token}'}, timeout=10)
            if r.ok:
                return jsonify(r.json())
        except Exception:
            pass
    return jsonify(error='Not found'), 404

@app.route('/api/tracker/close-all', methods=['POST'])
@login_required
def api_tracker_close_all():
    count = registry.close_all(current_user_id())
    return jsonify(closed=count)

@app.route('/api/tracker/deploy', methods=['POST'])
@login_required
def api_tracker_deploy():
    """Create and start monitoring a strategy from any source."""
    from config import set_thread_credentials
    data = request.json or {}
    api_key, api_secret, _, broker = get_profile_creds(data.get('profile_id'))
    if not api_key:
        return jsonify(error='No API profile selected'), 400
    set_thread_credentials(api_key, api_secret, broker)

    lot_sizes = {'BTC': 0.001, 'ETH': 0.01}
    asset = data.get('asset', 'BTC')

    strat = TrackedStrategy(
        source=data.get('source', 'Manual'),
        name=data.get('name', f"{asset} Strategy"),
        user_id=current_user_id(),
        legs=data.get('legs', []),
        asset=asset,
        lot_size=lot_sizes.get(asset, 0.001),
        max_profit=float(data.get('max_profit', 0)),
        max_loss=float(data.get('max_loss', 0)),
        profile_id=data.get('profile_id'),
        interval=int(data.get('interval', 10)),
        details=data.get('details', {}),
    )

    def on_done(pnl, reason):
        update_tracked(strat.sid, status='completed', pnl=round(pnl, 2))
        record_end(strat.sid, pnl, strat.adjustment_count)

    strat.on_complete = on_done
    registry.register(strat)
    track_strategy(strat.sid, strat.source, strat.name, current_user_id(), details=strat.details)
    record_start(strat.sid, data, user_id=current_user_id())
    strat.start_monitoring()

    return jsonify(sid=strat.sid, status='running')


# ── Futures Signal Auto-Trade ──



@app.route('/api/futures-signal/start', methods=['POST'])
@login_required
def futures_signal_start():
    from strategy.futures_signal_trader import FuturesSignalTrader

    params = request.json or {}
    profile_id = params.get('profile_id')
    api_key, api_secret, _, broker = get_profile_creds(profile_id)
    if not api_key:
        return jsonify(error="No API profile selected"), 400

    signal_key = params.get('signal_key')
    if not signal_key:
        return jsonify(error="No signal_key provided"), 400

    sid = str(uuid.uuid4())[:8]
    trader = FuturesSignalTrader(
        signal_key=signal_key,
        asset=params.get('asset', 'BTC'),
        timeframe=params.get('timeframe', '15m'),
        lots=int(params.get('lots', 1)),
        scan_interval=int(params.get('scan_interval', 60)),
        max_trades_per_day=int(params.get('max_trades_per_day', 3)),
        api_key=api_key, api_secret=api_secret, broker=broker,
        profile_id=profile_id,
    )
    trader.sid = sid
    trader.start()

    _futures_traders[sid] = {'trader': trader, 'user_id': current_user_id()}
    track_strategy(sid, 'Futures Signal', f"{params.get('asset','BTC')} {signal_key} {params.get('timeframe','15m')}", current_user_id(), details=params)

    return jsonify(status='started', sid=sid)


@app.route('/api/futures-signal/stop', methods=['POST'])
@login_required
def futures_signal_stop():
    sid = (request.json or {}).get('sid')
    entry = _futures_traders.get(sid)
    if not entry or entry['user_id'] != current_user_id():
        return jsonify(error="Not found"), 404
    entry['trader'].stop()
    return jsonify(status='stopped')


@app.route('/api/futures-signal/status')
@login_required
def futures_signal_status():
    user_id = current_user_id()
    active = []
    for sid, entry in _futures_traders.items():
        if entry['user_id'] == user_id:
            active.append({'sid': sid, **entry['trader'].status})
    return jsonify(traders=active)


@app.route('/api/futures-signal/logs/<sid>')
@login_required
def futures_signal_logs(sid):
    entry = _futures_traders.get(sid)
    if not entry or entry['user_id'] != current_user_id():
        return jsonify(logs=[], running=False)
    trader = entry['trader']
    st = trader.status
    return jsonify(logs=trader.trade_log[-50:], running=trader.running, scan_count=trader._scan_count,
                   **{k: st[k] for k in ('trades_today', 'max_trades_per_day', 'closed_trades', 'wins', 'losses',
                                         'cumulative_pnl', 'open_pnl', 'total_pnl', 'total_fees', 'last_mark',
                                         'legs', 'signal_key', 'asset', 'timeframe', 'lots')})


@app.route('/api/futures-signal/stream/<sid>')
@login_required
def futures_signal_stream(sid):
    import queue as _q
    entry = _futures_traders.get(sid)
    if not entry or entry['user_id'] != current_user_id():
        return Response("data: Not found\n\n", mimetype='text/event-stream')
    trader = entry['trader']

    def generate():
        last_count = 0
        while trader.running:
            sc = trader._scan_count
            if sc > last_count:
                last_count = sc
                msg = f"[Scan #{sc}] {trader.signal_key} {trader.asset} {trader.timeframe} | Trades: {trader.trades_today}/{trader.max_trades_per_day}"
                if trader.trade_log:
                    t = trader.trade_log[-1]
                    msg += f" | Last: {t['side'].upper()} @ {t['price']} {'✓' if t['success'] else '✗'}"
                yield f"data: {msg}\n\n"
            time.sleep(5)
        yield f"event: stopped\ndata: done\n\n"

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


# ── Serve React Frontend (catch-all — must be last) ──

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_react(path):
    dist = os.path.join(app.root_path, 'frontend', 'dist')
    if path and os.path.exists(os.path.join(dist, path)):
        return send_from_directory(dist, path)
    return send_from_directory(dist, 'index.html')


if __name__ == '__main__':
    app.run(host='0.0.0.0', debug=False, port=5000)
