import time
import threading
import logging
from datetime import datetime
from api.pricing import get_current_price
from api.orders import place_order
from api.live_pnl import compute_leg_pnl
from config import get_contract_value

logger = logging.getLogger(__name__)


class StrategyMonitor:
    """Monitors a multi-leg option strategy and closes at max profit or max loss."""

    def __init__(self, legs, max_profit, max_loss, asset='BTC', lot_size=0.001, interval=10, on_complete=None,
                 broker=None, leg_sl_pct=0, leg_tp_pct=0, realized_pnl=0.0, on_leg_closed=None,
                 square_off_at=None):
        """
        legs: list of {product_id, symbol, type, strike, side, size, entry_price, sl_pct?, tp_pct?}
        max_profit / max_loss: absolute thresholds on the WHOLE trade (positive values, 0 = disabled)
        leg_sl_pct / leg_tp_pct: default per-leg SL / TP as % of that leg's entry premium (0 = disabled);
            a leg's own 'sl_pct' / 'tp_pct' overrides the default. A leg that hits its SL/TP is closed
            on its own and the rest of the trade keeps running. Its P&L is booked into realized_pnl.
        square_off_at: optional tz-aware datetime; all open legs are closed once it passes
            (Intraday / MIS positions).
        """
        _HUGE = 1e12
        self.legs = list(legs)                     # legs still OPEN
        self.closed_legs = []                      # legs closed individually: {symbol, pnl, reason}
        self.leg_sl_pct = float(leg_sl_pct or 0)
        self.leg_tp_pct = float(leg_tp_pct or 0)
        self.realized_pnl = float(realized_pnl or 0)
        self.on_leg_closed = on_leg_closed
        self._leg_view = []
        self.max_profit = abs(max_profit) if max_profit and abs(max_profit) > 0 else _HUGE
        self.max_loss = abs(max_loss) if max_loss and abs(max_loss) > 0 else _HUGE
        self.asset = asset
        self.lot_size = lot_size
        self.interval = interval
        self.on_complete = on_complete
        self.broker = broker
        self._groww = broker == 'groww'
        if self._groww:
            from strategy.groww_exec import GROWW_CONTRACT_VALUE
            self.lot_size = GROWW_CONTRACT_VALUE   # Groww leg size is already a quantity
        self._closing = False
        self._open_legs = list(self.legs)          # legs not yet confirmed closed (Groww)
        # Held while a single leg is being closed; an external closer (e.g. a square-off
        # watcher) takes it and sets running=False so a leg is never closed twice.
        self.exit_lock = threading.RLock()
        self.square_off_at = square_off_at

        self.running = False
        self.current_pnl = 0
        self.exit_reason = None
        self._lock = threading.Lock()
        self.log = []
        self.pnl_history = []         # [(iso_ts, pnl), ...]
        self._snap_counter = 0
        self.user_id = None
        self.sid = None
        self.profile_id = None

    def _log(self, msg):
        with self._lock:
            self.log.append(msg)
            if len(self.log) > 200:
                self.log = self.log[-200:]
        logger.info(msg)

    def start(self):
        self.running = True
        _fmt = lambda v, sign='': 'off' if v >= 1e11 else f"{sign}{v:.2f}"
        self._log(f"👁 Monitoring started | Trade TP: {_fmt(self.max_profit)} | Trade SL: {_fmt(self.max_loss, '-')} "
                  f"| Leg SL: {self.leg_sl_pct or 'off'}% | Leg TP: {self.leg_tp_pct or 'off'}%")
        threading.Thread(target=self._monitor_loop, daemon=True).start()

    def _monitor_loop(self):
        # Set API credentials for this thread so auto-close orders work
        if self.profile_id and self.user_id:
            try:
                from config import set_thread_credentials
                from models import get_profile
                p = get_profile(int(self.profile_id), self.user_id)
                if p:
                    set_thread_credentials(p['api_key'], p['api_secret'], p.get('broker'))
            except Exception:
                pass
        while self.running:
            time.sleep(self.interval)
            if not self.running:
                break
            try:
                if self._square_off_due():
                    with self.exit_lock:
                        if not self.running:
                            return
                        self.exit_reason = 'square_off'
                        self._log(f"⏰ Intraday square-off time {self.square_off_at.strftime('%H:%M')} reached. "
                                  f"Closing all legs...")
                        self._close_all()
                    if not self.running:
                        return
                    continue   # Groww: legs that failed to close are retried by the _closing path
                pnl = self.realized_pnl
                details = []
                leg_marks = []                 # (leg, mark, leg_pnl) for open legs with data
                all_legs_ok = True
                marks = None
                if self._groww:
                    from strategy.groww_exec import get_marks, market_open
                    if self._closing:
                        # A previous close was incomplete: retry only the open legs.
                        if market_open():
                            self._close_all()
                            if not self.running:
                                return
                        continue
                    marks = get_marks(self.legs)
                for leg in self.legs:
                    pid = leg.get('product_id')
                    if not pid:
                        all_legs_ok = False
                        details.append(f"{leg.get('symbol', '?')}: no product_id")
                        continue
                    if self._groww:
                        m = marks.get(leg.get('trading_symbol') or leg['symbol'])
                        data = {'mark_price': m} if m else None
                    else:
                        data = get_current_price(pid, self.asset)
                    if not data:
                        all_legs_ok = False
                        details.append(f"{leg.get('symbol', '?')}: no data")
                        continue
                    mark = data['mark_price']
                    leg_pnl = compute_leg_pnl(
                        float(leg.get('entry_price', 0)), mark,
                        int(leg.get('size', 0)), leg.get('side', 'sell'), self.lot_size
                    )
                    pnl += leg_pnl
                    leg_marks.append((leg, mark, leg_pnl))
                    details.append(f"{leg['symbol']}: ${mark:.2f} (pnl ${leg_pnl:.2f})")

                self.current_pnl = pnl
                now_iso = datetime.now().isoformat()
                with self._lock:
                    self.pnl_history.append((now_iso, round(pnl, 2)))
                    if len(self.pnl_history) > 500:
                        self.pnl_history = self.pnl_history[-500:]
                self._log(f"📊 PnL: ${pnl:.2f} | " + " | ".join(details))
                # Persist snapshot every 6 ticks
                self._snap_counter += 1
                if self._snap_counter % 6 == 0 and self.user_id and self.sid:
                    try:
                        from models import save_pnl_snapshot
                        save_pnl_snapshot(self.user_id, self.sid, round(pnl, 2))
                    except Exception:
                        pass

                # Skip exit checks if any leg had no data — P&L is incomplete
                if not all_legs_ok:
                    self._log("⚠ Skipping exit check — incomplete price data")
                    continue

                if self._groww and not market_open():
                    continue  # orders would be rejected outside the F&O session

                # Per-leg SL / TP: close just that leg, keep the rest of the trade running.
                if self._check_legs(leg_marks):
                    pnl = self.current_pnl
                    if not self.legs:
                        self.exit_reason = self.exit_reason or 'legs_closed'
                        self._finish()
                        return

                with self.exit_lock:
                    if not self.running:
                        return     # an external closer (square-off) owns the exit now
                    if pnl >= self.max_profit:
                        self.exit_reason = 'max_profit'
                        self._log(f"🎯 Max profit ${self.max_profit:.2f} reached! Closing all legs...")
                        self._close_all()
                        return
                    elif pnl <= -self.max_loss:
                        self.exit_reason = 'max_loss'
                        self._log(f"🛑 Max loss -${self.max_loss:.2f} hit! Closing all legs...")
                        self._close_all()
                        return

            except Exception as e:
                self._log(f"⚠ Monitor error: {e}")

    def _square_off_due(self):
        """True when the intraday square-off time has passed and closing orders can go out."""
        if self.square_off_at is None or self._closing:
            return False
        if datetime.now(self.square_off_at.tzinfo) < self.square_off_at:
            return False
        if self._groww:
            from strategy.groww_exec import market_open
            return market_open()
        return True

    def _leg_limits(self, leg):
        sl = leg.get('sl_pct')
        tp = leg.get('tp_pct')
        sl = self.leg_sl_pct if sl in (None, '') else float(sl)
        tp = self.leg_tp_pct if tp in (None, '') else float(tp)
        return sl or 0, tp or 0

    def _check_legs(self, leg_marks):
        """Close any open leg whose own SL / TP (% of its entry premium) is hit. True if one closed."""
        any_closed = False
        view = []
        for leg, mark, leg_pnl in leg_marks:
            entry = float(leg.get('entry_price') or 0)
            sl, tp = self._leg_limits(leg)
            # per-unit move in the leg's favour, as % of entry premium
            sign = 1 if leg.get('side') == 'buy' else -1
            move_pct = sign * (mark - entry) / entry * 100 if entry > 0 else 0
            view.append({'symbol': leg['symbol'], 'side': leg.get('side'), 'size': leg.get('size'),
                         'entry_price': round(entry, 2), 'mark': round(mark, 2), 'pnl': round(leg_pnl, 2),
                         'move_pct': round(move_pct, 1), 'sl_pct': sl, 'tp_pct': tp, 'status': 'open'})
            reason = None
            if sl > 0 and move_pct <= -sl:
                reason = 'leg_sl'
            elif tp > 0 and move_pct >= tp:
                reason = 'leg_tp'
            if not reason:
                continue
            with self.exit_lock:
                if not self.running:
                    break      # stopped by an external closer; it owns the remaining legs
                self._log(f"{'🛑' if reason == 'leg_sl' else '🎯'} {leg['symbol']} hit leg "
                          f"{'SL' if reason == 'leg_sl' else 'TP'} ({move_pct:+.1f}% vs "
                          f"{'-' + str(sl) if reason == 'leg_sl' else '+' + str(tp)}%). Closing this leg...")
                if self._close_leg(leg):
                    self.realized_pnl += leg_pnl
                    self.closed_legs.append({'symbol': leg['symbol'], 'pnl': round(leg_pnl, 2), 'reason': reason})
                    self.legs = [l for l in self.legs if l is not leg]
                    self._open_legs = [l for l in self._open_legs if l is not leg]
                    view[-1]['status'] = reason
                    any_closed = True
                    if self.on_leg_closed:
                        try:
                            self.on_leg_closed(self, leg, reason, leg_pnl)
                        except Exception as e:
                            self._log(f"⚠ leg-closed callback error: {e}")
                else:
                    self._log(f"⚠ Could not close {leg['symbol']}; will retry next tick")
        for c in self.closed_legs:
            view.append({'symbol': c['symbol'], 'pnl': c['pnl'], 'status': c['reason']})
        self._leg_view = view
        self.current_pnl = self.realized_pnl + sum(
            compute_leg_pnl(float(l.get('entry_price', 0)), m, int(l.get('size', 0)), l.get('side', 'sell'), self.lot_size)
            for l, m, _ in leg_marks if l in self.legs)
        return any_closed

    def _close_leg(self, leg):
        """Close one leg. True when the closing order went through."""
        if self._groww:
            from strategy.groww_exec import close_legs
            return not close_legs([leg], log=self._log)
        close_side = 'sell' if leg['side'] == 'buy' else 'buy'
        self._log(f"📝 {close_side.upper()} {leg['symbol']} x {leg['size']}")
        return place_order(leg['product_id'], leg['symbol'], leg['size'], close_side) is not None

    def _finish(self):
        self.running = False
        self._log(f"✅ All legs closed. Final PnL: {self.current_pnl:.2f} ({self.exit_reason})")
        if self.on_complete:
            self.on_complete(self.current_pnl, self.exit_reason)

    def _close_all(self):
        if self._groww:
            from strategy.groww_exec import close_legs
            self._closing = True
            self._open_legs = close_legs(self._open_legs, log=self._log)
            if self._open_legs:
                self._log(f"⚠ {len(self._open_legs)} leg(s) NOT closed on Groww; will retry "
                          f"while the market is open. Check Groww positions.")
                return
            self._finish()
            return
        for leg in list(self.legs):
            close_side = 'sell' if leg['side'] == 'buy' else 'buy'
            self._log(f"📝 {close_side.upper()} {leg['symbol']} x {leg['size']}")
            place_order(leg['product_id'], leg['symbol'], leg['size'], close_side)
        self._finish()

    def stop(self):
        """Manual stop — close everything."""
        if self.running:
            self._log("🛑 Manual stop — closing all legs...")
            self.exit_reason = self.exit_reason or 'manual'
            self._close_all()
        if not (self._groww and self._open_legs and self._closing):
            self.running = False   # Groww: keep retrying legs that failed to close

    def get_status(self):
        with self._lock:
            return {
                'running': self.running,
                'current_pnl': round(self.current_pnl, 2),
                'max_profit': round(self.max_profit, 2) if self.max_profit < 1e11 else 0,
                'max_loss': round(self.max_loss, 2) if self.max_loss < 1e11 else 0,
                'leg_sl_pct': self.leg_sl_pct, 'leg_tp_pct': self.leg_tp_pct,
                'realized_pnl': round(self.realized_pnl, 2),
                'leg_view': list(self._leg_view),
                'closed_legs': list(self.closed_legs),
                'exit_reason': self.exit_reason,
                'legs': [{
                    'symbol': l['symbol'], 'side': l['side'], 'size': l['size'],
                    'entry_price': round(l['entry_price'], 2),
                    'type': l.get('type', ''), 'strike': l.get('strike', ''),
                } for l in self.legs],
                'logs': list(self.log),
                'pnl_history': list(self.pnl_history[-500:]),
            }
