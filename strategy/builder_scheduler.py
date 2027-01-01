"""Recurring scheduler for the visual Strategy Builder.

The one-shot builder deploy places legs once, immediately. This scheduler instead
RUNS the same builder config on a repeating schedule:

  - only on the configured weekdays (execution.days: int list, Mon=0..Sun=6).
    No days selected (empty list) = every day (Mon-Fri for NSE/BSE, all 7 for crypto),
  - at the configured entry time (execution.square_off is the exit time; entry
    time comes from the first time-based entry condition, else 09:20 IST),
  - optionally only on the day that is EXACTLY `days_before_expiry_entry` days before
    the resolved expiry (0 = expiry day only). Blank = no expiry-day filter.
    For NSE/BSE the count is in trading days (Sat/Sun skipped), for crypto calendar days.
    When both weekdays and days-before-expiry are set, a day must satisfy both,
  - each entry's position is handed to a StrategyMonitor for TP/SL, and is also
    force-closed at the square-off time or when within `days_before_expiry_exit`
    days of expiry.

It reuses strategy.builder_common for expiry + strike resolution so behavior
matches the one-shot deploy exactly.
"""

import sys
import time
import logging
import threading
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


def _parse_hhmm(s, default_h, default_m):
    try:
        h, m = str(s).split(':')
        return int(h), int(m)
    except (ValueError, AttributeError, TypeError):
        return default_h, default_m


def _expiry_from_symbol(symbol):
    """Delta option symbol 'C-BTC-80000-301026' -> expiry 'DD-MM-YYYY' ('30-10-2026'), else None."""
    try:
        ddmmyy = str(symbol).split('-')[-1]
        if len(ddmmyy) == 6 and ddmmyy.isdigit():
            return f'{ddmmyy[0:2]}-{ddmmyy[2:4]}-20{ddmmyy[4:6]}'
    except Exception:
        pass
    return None


class BuilderScheduler:
    """Repeating executor for a Strategy Builder config."""

    def __init__(self, config, asset='BTC', profile_id=None):
        self.config = config or {}
        self.asset = asset
        self.profile_id = profile_id
        self.legs_cfg = self.config.get('legs', [])
        self.expiry_key = self.config.get('expiry', 'weekly')

        execu = self.config.get('execution', {}) or {}
        days = execu.get('days', [0, 1, 2, 3, 4])
        if not isinstance(days, list):
            days = [0, 1, 2, 3, 4]
        days = sorted({int(d) for d in days if str(d).lstrip('-').isdigit() and 0 <= int(d) <= 6})
        # No weekday selected = run on every day the market trades.
        self.days_all = not days
        self.days = days or (list(range(7)) if self._is_crypto(asset) else [0, 1, 2, 3, 4])
        self.lots_per_leg = int(execu.get('lots', 1) or 1)
        self.exit_hour, self.exit_minute = _parse_hhmm(execu.get('square_off', '15:15'), 15, 15)
        self.days_before_entry = self._opt_int(execu.get('days_before_expiry_entry'))
        self.days_before_exit = self._opt_int(execu.get('days_before_expiry_exit'))
        # Product type (NSE/BSE via Groww only; Delta has no product concept).
        # Intraday (MIS) must be squared off the same day: cap the square-off at the
        # MIS cutoff and ignore "days before expiry to exit".
        from strategy.groww_exec import broker_product, intraday_squareoff
        self.product = 'NRML' if self._is_crypto(asset) else broker_product(execu)
        if self.intraday:
            self.exit_hour, self.exit_minute = intraday_squareoff(self.exit_hour, self.exit_minute)
            self.days_before_exit = None

        # Entry time from the first time-based entry condition, else 09:20.
        entry_time = '09:20'
        for c in self.config.get('entry_conditions', []) or []:
            if c.get('type') == 'time' and c.get('value'):
                entry_time = c['value']
                break
        self.entry_hour, self.entry_minute = _parse_hhmm(entry_time, 9, 20)

        risk = self.config.get('risk', {}) or {}
        # Default TP 50% / SL 100% of premium when the config OMITS them (matches
        # the builder UI defaults, so a position always has a risk exit). An
        # explicit 0 is respected as "disabled" (rely on square-off/expiry).
        _sl = risk.get('sl_pct', None)
        _tp = risk.get('target_pct', None)
        self.sl_pct = float(100 if _sl is None else _sl)
        self.target_pct = float(50 if _tp is None else _tp)
        self._cv = 0.001  # contract value; refreshed per entry from config

        self._running = False
        self._monitors = []           # active StrategyMonitor objects
        self._open_positions = []     # [{entry_id, expiry, legs:[...]}] currently live
        self._open_lock = threading.Lock()
        self.cumulative_pnl = 0.0
        self.total_entries = 0
        self.trade_log = []
        self._sid = None
        self._user_id = None
        self._log_queue = None
        self._log_history = None
        self._api_key = self._api_secret = self._broker = None

    @staticmethod
    def _is_crypto(asset):
        return str(asset or '').upper() in ('BTC', 'ETH')

    @staticmethod
    def _opt_int(v):
        if v in (None, ''):
            return None
        try:
            return int(v)
        except (ValueError, TypeError):
            return None

    @property
    def _groww(self):
        return self._broker == 'groww'

    @property
    def intraday(self):
        return self.product == 'MIS'

    def _mark(self, leg):
        """Current mark for a leg (Groww LTP or Delta price); falls back to entry."""
        try:
            if self._groww:
                from strategy.groww_exec import get_marks
                m = get_marks([leg]).get(leg.get('trading_symbol') or leg['symbol'])
                return m if m else leg['entry_price']
            from api.pricing import get_current_price
            data = get_current_price(leg['product_id'], self.asset)
            return data['mark_price'] if data else leg['entry_price']
        except Exception:
            return leg['entry_price']

    def _contract_value(self):
        if self._groww:
            from strategy.groww_exec import GROWW_CONTRACT_VALUE
            return GROWW_CONTRACT_VALUE
        from config import get_contract_value
        try:
            return get_contract_value(self.asset)
        except Exception:
            return 0.001

    # ── BaseStrategy-ish interface ──────────────────────────────────────

    def initialize(self):
        self._running = True
        # Credentials/broker are normally set at construction (from the deploying
        # request's profile). Only fall back to this thread's locals if they were
        # NOT pre-set — otherwise a fresh monitor thread (whose thread-locals are
        # empty) would clobber the correct broker and silently route orders to the
        # default 'demo'/testnet endpoint.
        from config import get_api_key, get_api_secret, _thread_local
        if not self._api_key:
            self._api_key = get_api_key()
        if not self._api_secret:
            self._api_secret = get_api_secret()
        if not self._broker:
            self._broker = getattr(_thread_local, 'broker', '')
        days_str = ','.join(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][d]
                            for d in self.days) + (' (all - none selected)' if self.days_all else '')
        self._print(f"[Builder Sched] {self.asset} | {len(self.legs_cfg)} legs | "
                    f"expiry={self.expiry_key} | days={days_str} | "
                    f"entry {self.entry_hour}:{self.entry_minute:02d} / "
                    f"exit {self.exit_hour}:{self.exit_minute:02d} IST | broker={self._broker or '(default)'}"
                    f"{'' if self._is_crypto(self.asset) else ' | product=' + self.product}")
        if self.intraday:
            self._print(f"[Builder Sched] Intraday (MIS): every position is squared off the same day at "
                        f"{self.exit_hour}:{self.exit_minute:02d} IST; no entries after that time")
            if (self.entry_hour, self.entry_minute) >= (self.exit_hour, self.exit_minute):
                self._print(f"[Builder Sched] ⚠ Entry {self.entry_hour}:{self.entry_minute:02d} is at/after the "
                            f"intraday square-off; no entries will be taken. Use Overnight (NRML) or an earlier entry.")
        if self.days_before_entry is not None:
            self._print(f"[Builder Sched] Enter only when exactly {self.days_before_entry} "
                        f"{'calendar' if self._is_crypto(self.asset) else 'trading'} day(s) to expiry"
                        f"{' (expiry day)' if self.days_before_entry == 0 else ''}")
        if self.days_before_exit is not None:
            self._print(f"[Builder Sched] Force exit within {self.days_before_exit}d of expiry")
        # Persist a fresh row at startup so the DB reflects a running strategy
        # even before the first entry (and after a resume) — like EMA Spread's
        # deploy-time row stays authoritative.
        self._persist_state()
        return True

    def monitor(self):
        self._apply_thread_context()
        while self._running:
            self._wait_for_next_entry()
            if not self._running:
                break
            # Keep the DB row + PnL snapshot fresh each cycle (even when flat),
            # so a long-running idle strategy stays current and resumable.
            self._persist_state()
            self._save_snapshot()
            now = datetime.now(IST)
            if now.weekday() not in self.days:
                continue
            try:
                self._run_one_entry()
            except Exception as e:
                logger.error("[Builder Sched] entry failed: %s", e)

    def _save_snapshot(self):
        """Write a PnL snapshot for the UI chart (best-effort, like EMA Spread)."""
        try:
            from models import save_pnl_snapshot
            if self._user_id and self._sid:
                save_pnl_snapshot(self._user_id, self._sid, round(self.pnl, 2))
        except Exception:
            pass

    def close_all(self):
        self._running = False
        for mon in list(self._monitors):
            try:
                mon.running = False
            except Exception:
                pass
        self._persist_state()

    @property
    def running_pnl(self):
        """Live P&L of currently-open positions: unrealized P&L of their open legs plus
        P&L already booked by legs that exited on their own SL/TP. Does NOT include
        cumulative P&L of fully closed positions."""
        total = 0.0
        with self._open_lock:
            positions = [p for p in self._open_positions]
        for pos in positions:
            total += float(pos.get('realized_pnl') or 0)
            for l in pos.get('legs', []):
                mark = self._mark(l)
                sign = 1 if l['side'] == 'sell' else -1
                total += sign * (l['entry_price'] - mark) * l['size'] * self._cv
        return total

    @property
    def pnl(self):
        """Total = realized cumulative + live running (unrealized)."""
        return self.cumulative_pnl + self.running_pnl

    def status(self):
        """Monitoring snapshot for the dashboard, with live per-leg marks/PnL."""
        with self._open_lock:
            positions = [dict(p) for p in self._open_positions]
        open_legs = []
        closed_legs = []
        running = 0.0
        for pos in positions:
            running += float(pos.get('realized_pnl') or 0)
            closed_legs += [{**c, 'entry_id': pos.get('entry_id')} for c in pos.get('closed_legs', [])]
            for l in pos.get('legs', []):
                mark = self._mark(l)
                sign = 1 if l['side'] == 'sell' else -1
                leg_pnl = sign * (l['entry_price'] - mark) * l['size'] * self._cv
                running += leg_pnl
                open_legs.append({**l, 'entry_id': pos.get('entry_id'),
                                  'expiry': pos.get('expiry'),
                                  'current_mark': round(mark, 4),
                                  'current_pnl': round(leg_pnl, 4)})
        running = round(running, 2)
        return {
            'running': self._running,
            'cumulative_pnl': round(self.cumulative_pnl, 2),
            'running_pnl': running,
            'total_pnl': round(self.cumulative_pnl + running, 2),
            'total_entries': self.total_entries,
            'open_positions': len(positions),
            'legs': open_legs,
            'closed_legs': closed_legs,
            'trade_log': self.trade_log[-20:],
            'expiry_type': self.expiry_key,
            'days': self.days,
        }

    # ── Core ────────────────────────────────────────────────────────────

    def _run_one_entry(self):
        from api.orders import place_order, order_fill_price
        from strategy.builder_common import (
            resolve_builder_expiry, resolve_leg_to_option, atm_index, premium_targets, leg_limits)
        from strategy.monitor import StrategyMonitor
        if self._groww:
            from api.groww import get_groww_expiries as get_expiries, get_groww_chain as get_option_chain_full
        else:
            from api.chain import get_option_chain_full, get_expiries

        expiries = get_expiries(self.asset)
        expiry = resolve_builder_expiry(self.expiry_key, expiries)
        if not expiry:
            self._print("[Builder Sched] Could not resolve expiry — skipping")
            return

        # Days-before-expiry ENTRY gate: enter ONLY on the day exactly N days before expiry.
        if self.days_before_entry is not None:
            dte = self._days_to_expiry(expiry)
            if dte is None or dte != self.days_before_entry:
                self._print(f"[Builder Sched] {dte}d to expiry {expiry} (need exactly "
                            f"{self.days_before_entry}) — not entering today")
                return

        # Delta: get_option_chain_full(expiry, asset); Groww: get_groww_chain(symbol, expiry).
        if self._groww:
            chain, spot, _ = get_option_chain_full(self.asset, expiry)
        else:
            chain, spot, _ = get_option_chain_full(expiry, self.asset)
        if not chain or not spot:
            self._print("[Builder Sched] Chain fetch failed — skipping")
            return
        atm_idx = atm_index(chain, spot)

        placed = []
        if self._groww:
            from strategy import groww_exec
            if self.intraday:
                now = datetime.now(IST)
                if (now.hour, now.minute) >= (self.exit_hour, self.exit_minute):
                    self._print(f"[Builder Sched] Intraday (MIS): past square-off "
                                f"{self.exit_hour}:{self.exit_minute:02d} — not entering today")
                    return
            placed, results, err = groww_exec.place_legs(
                self.legs_cfg, chain, spot, self.asset, self.lots_per_leg, log=self._print,
                product=self.product)
            if err:
                self._print(f"[Builder Sched] {err}")
                return
            if any(not r['success'] for r in results):
                # Partial structure: do not auto-manage; surface loudly.
                self._print(f"[Builder Sched] ⚠ Groww leg failed {results} — "
                            f"{len(placed)} filled leg(s) are OPEN and UNMONITORED; stopping scheduler")
                if placed:
                    self.total_entries += 1
                    with self._open_lock:
                        self._open_positions.append({'entry_id': self.total_entries,
                                                     'expiry': expiry, 'legs': placed,
                                                     'product': self.product,
                                                     'opened_on': datetime.now(IST).date().isoformat()})
                    self._track_legs(placed)
                self._running = False
                self._persist_state()
                return
        for leg in ([] if self._groww else self.legs_cfg):
            opt = resolve_leg_to_option(leg, chain, atm_idx)
            if not opt:
                self._print(f"[Builder Sched] No option for leg {leg} — skipping it")
                continue
            size = int(leg.get('lots', 1)) * self.lots_per_leg
            order = place_order(opt['product_id'], opt['symbol'], size, leg['side'])
            if order is None:
                self._print(f"[Builder Sched] Order FAILED {leg['side']} {opt['symbol']}")
                continue
            mark = float(opt.get('mark_price', 0) or 0)
            fill = order_fill_price(order, fallback=mark)
            self._print(f"[Builder Sched]   {leg['side'].upper()} {opt['symbol']} x{size} filled @ {fill:.2f} "
                        f"(mark {mark:.2f})")
            placed.append({'product_id': opt['product_id'], 'symbol': opt['symbol'],
                           'type': leg['type'], 'strike': opt['strike'],
                           'side': leg['side'], 'size': size,
                           'entry_price': fill, 'entry_mark': mark, **leg_limits(leg)})

        if not placed:
            self._print("[Builder Sched] No legs placed this cycle")
            return

        # TP / SL = target% / sl% of the NET premium at the executed prices. Frozen on
        # the position so a restart (or a leg closing on its own SL/TP) keeps the same
        # overall thresholds.
        cv = self._contract_value()
        self._cv = cv
        net, max_profit, max_loss = premium_targets(placed, cv, self.target_pct, self.sl_pct)

        self.total_entries += 1
        entry_id = self.total_entries
        pos = {'entry_id': entry_id, 'expiry': expiry, 'legs': placed,
               'max_profit': max_profit, 'max_loss': max_loss, 'realized_pnl': 0.0,
               'product': self.product, 'opened_on': datetime.now(IST).date().isoformat()}
        with self._open_lock:
            self._open_positions.append(pos)
        self._print(f"[Builder Sched] Entry #{entry_id}: {len(placed)} legs @ {expiry}")
        self._print(f"[Builder Sched] Net premium ${net:,.2f} (sell − buy, at fills) → "
                    f"TP ${max_profit:,.2f} ({self.target_pct}%) | SL −${max_loss:,.2f} ({self.sl_pct}%)")
        for l in placed:
            if l.get('sl_pct') or l.get('tp_pct'):
                self._print(f"[Builder Sched]   leg {l['symbol']}: SL {l.get('sl_pct') or 'off'}% / "
                            f"TP {l.get('tp_pct') or 'off'}% of its entry premium")

        # TP/SL monitor (overall + per-leg) and the square-off / expiry watcher.
        self._rearm_position(pos)
        self._persist_state()
        self._track_legs(placed)

    def _expiry_exit_watch(self, entry_id, placed, expiry, mon):
        from api.orders import place_order
        self._apply_thread_context()
        opened_at = datetime.now(IST)
        exit_target, rule = self._resolve_exit_target(opened_at, expiry)
        self._print(f"[Builder Sched] Position #{entry_id} exit at "
                    f"{exit_target.strftime('%Y-%m-%d %H:%M')} IST ({rule})")
        while self._running:
            time.sleep(30)
            if mon is not None and not getattr(mon, 'running', False):
                return  # monitor already closed via TP/SL (it books its own PnL)
            # If this position is no longer open (closed by TP/SL, another
            # watcher, or a duplicate loop), stop — do NOT place close orders.
            with self._open_lock:
                still_open = any(p.get('entry_id') == entry_id for p in self._open_positions)
            if not still_open:
                return
            if datetime.now(IST) < exit_target:
                continue

            # Stop the monitor first, under its exit lock, so an in-flight per-leg close
            # finishes (and updates the position) and no new one can start.
            if mon is not None:
                with mon.exit_lock:
                    mon.running = False
            # Atomically CLAIM the position so only one closer acts on it.
            with self._open_lock:
                pos = next((p for p in self._open_positions if p.get('entry_id') == entry_id), None)
                if pos is not None:
                    self._open_positions = [p for p in self._open_positions
                                            if p.get('entry_id') != entry_id]
            if pos is None:
                return  # someone else already closed it
            # Only the legs still OPEN (legs that hit their own SL/TP are already closed).
            placed = list(pos.get('legs', []))

            # Book realized PnL from current marks BEFORE closing, then close.
            realized = float(pos.get('realized_pnl') or 0)
            for l in placed:
                mark = self._mark(l)
                sign = 1 if l['side'] == 'sell' else -1
                realized += sign * (l['entry_price'] - mark) * l['size'] * self._cv
                if self._groww:
                    continue
                close_side = 'sell' if l['side'] == 'buy' else 'buy'
                try:
                    place_order(l['product_id'], l['symbol'], l['size'], close_side)
                except Exception as e:
                    logger.warning("[Builder Sched] close fail %s: %s", l['symbol'], e)
            if self._groww:
                from strategy.groww_exec import close_legs
                failed = close_legs(placed, log=self._print)
                if failed:
                    self._print(f"[Builder Sched] ⚠ {len(failed)} Groww leg(s) NOT closed at square-off "
                                f"({[l['symbol'] for l in failed]}) — close manually on Groww")
            if mon is not None:
                mon.running = False
            self._print(f"[Builder Sched] Force-closed {len(placed)} legs (square-off/expiry)")
            self._untrack_legs(placed)
            self._book_close(entry_id, realized, 'expiry_exit')
            return

    def _resolve_exit_target(self, opened_at, expiry):
        """When a position opened at `opened_at` must be force-closed.

        - days_before_expiry_exit set: exit on (expiry - N days) at the exit
          time. The position is held across days until then -- the square-off
          time is the time-of-day of that exit, not a daily close.
        - not set: daily square-off -- the next exit time after opening.
        An expiry-relative target that is already past at entry falls back to
        the daily rule (warned), so a position is never closed the instant it
        opens.
        """
        daily = opened_at.replace(hour=self.exit_hour, minute=self.exit_minute,
                                  second=0, microsecond=0)
        if daily <= opened_at:
            daily += timedelta(days=1)
        if self.days_before_exit is None:
            return daily, 'daily square-off'
        try:
            exp = datetime.strptime(expiry, '%d-%m-%Y').date()
        except (ValueError, TypeError):
            return daily, 'daily square-off (bad expiry)'
        target = datetime.combine(exp - timedelta(days=self.days_before_exit),
                                  datetime.min.time(), tzinfo=IST).replace(
            hour=self.exit_hour, minute=self.exit_minute)
        if target <= opened_at:
            self._print(f"[Builder Sched] ⚠ {self.days_before_exit}d-before-expiry exit "
                        f"({target.strftime('%Y-%m-%d %H:%M')}) already passed at entry — "
                        f"using daily square-off")
            return daily, 'daily square-off (expiry exit already passed)'
        return target, f'{self.days_before_exit}d before expiry {expiry}'

    def _on_position_closed(self, entry_id, pnl, reason):
        """Close callback for the TP/SL monitor. Atomically claims the position
        (so a racing watcher/duplicate can't double-book or double-close), then
        books the realized PnL."""
        with self._open_lock:
            pos = next((p for p in self._open_positions if p.get('entry_id') == entry_id), None)
            claimed = pos is not None
            if claimed:
                self._open_positions = [p for p in self._open_positions
                                        if p.get('entry_id') != entry_id]
        if not claimed:
            return  # already closed by the expiry watcher or a duplicate loop
        self._untrack_legs(pos.get('legs', []))
        self._book_close(entry_id, pnl, reason)

    def _untrack_legs(self, legs):
        try:
            from api.position_tracker import position_tracker
            if self._user_id is None:
                return
            for l in legs:
                position_tracker.close(self._user_id, l.get('product_id'))
        except Exception:
            pass

    def _book_close(self, entry_id, pnl, reason):
        """Book realized PnL, log, and persist. Caller must have already removed
        the position from _open_positions (the claim) to guarantee single-book."""
        # Drop any finished monitors so the active list stays clean.
        self._monitors = [m for m in self._monitors if getattr(m, 'running', False)]
        self.cumulative_pnl += (pnl or 0)
        self.trade_log.append({'ts': datetime.now(IST).isoformat(),
                               'entry_id': entry_id,
                               'pnl': round(pnl or 0, 2), 'reason': reason})
        self._print(f"[Builder Sched] Position #{entry_id} closed ({reason}) "
                    f"PnL ${pnl:+.2f} | Cum ${self.cumulative_pnl:+.2f}")
        self._persist_state()

    def _days_to_expiry(self, expiry, today=None):
        """Days from today to expiry: calendar days for crypto, trading days (Sat/Sun skipped)
        for NSE/BSE, so '1 day before' a Monday expiry is the Friday. 0 = expiry day."""
        try:
            exp = datetime.strptime(expiry, '%d-%m-%Y').date()
        except (ValueError, TypeError):
            return None
        today = today or datetime.now(IST).date()
        if self._is_crypto(self.asset) or exp <= today:
            return (exp - today).days
        n, d = 0, today
        while d < exp:
            d += timedelta(days=1)
            if d.weekday() < 5:
                n += 1
        return n

    # ── timing ──────────────────────────────────────────────────────────

    def _wait_for_next_entry(self):
        now = datetime.now(IST)
        entry_today = now.replace(hour=self.entry_hour, minute=self.entry_minute,
                                  second=0, microsecond=0)
        if now < entry_today and now.weekday() in self.days:
            target = entry_today
        else:
            # find the next allowed weekday at entry time
            for add in range(1, 8):
                cand = (now + timedelta(days=add)).replace(
                    hour=self.entry_hour, minute=self.entry_minute, second=0, microsecond=0)
                if cand.weekday() in self.days:
                    target = cand
                    break
            else:
                target = entry_today + timedelta(days=1)
        wait = (target - now).total_seconds()
        if wait > 60:
            dn = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][target.weekday()]
            self._print(f"[Builder Sched] Next entry: {target.strftime('%Y-%m-%d %H:%M')} IST ({dn}, {wait/3600:.1f}h)")
        self._interruptible_sleep(wait)

    def _interruptible_sleep(self, seconds):
        end = time.time() + seconds
        last_persist = time.time()
        while self._running and time.time() < end:
            time.sleep(min(30, end - time.time()))
            # Refresh the DB row + snapshot every ~15 min during a long idle wait
            # so a flat, waiting strategy keeps a current row (resumable + live PnL).
            if time.time() - last_persist >= 900:
                last_persist = time.time()
                try:
                    self._persist_state()
                    self._save_snapshot()
                except Exception:
                    pass

    # ── plumbing ────────────────────────────────────────────────────────

    def _apply_thread_context(self):
        try:
            from config import set_thread_credentials
            if self._api_key:
                set_thread_credentials(self._api_key, self._api_secret, self._broker)
        except Exception:
            pass
        try:
            if self._log_queue is not None:
                from app import LogCapture
                LogCapture._local.log_queue = self._log_queue
                LogCapture._local.log_history = self._log_history
        except Exception:
            pass

    # ── persistence ─────────────────────────────────────────────────────

    def _persist_state(self):
        """Save schedule config, realized cumulative PnL, trade log, and the
        currently-open positions to the DB row keyed by _sid, so a restart can
        resume monitoring open legs and keep booking into cumulative_pnl."""
        sid = getattr(self, '_sid', None)
        if not sid:
            # Fallback: discover our sid from the app registry (mirrors
            # EMACreditSpread) so persistence survives a missing _sid.
            try:
                from app import builder_scheduler_strategies
                for s_id, entry in builder_scheduler_strategies.items():
                    if entry.get('strategy') is self:
                        sid = s_id
                        self._sid = sid
                        break
            except Exception:
                pass
        if not sid:
            return
        try:
            from models import update_strategy_db
            with self._open_lock:
                open_positions = [dict(p) for p in self._open_positions]
            # Flatten open legs for the generic legs column / dashboard.
            flat_legs = []
            for p in open_positions:
                for l in p.get('legs', []):
                    flat_legs.append({**l, 'entry_id': p.get('entry_id'),
                                      'expiry': p.get('expiry')})
            details = {**self.config,
                       'cumulative_pnl': round(self.cumulative_pnl, 4),
                       'total_entries': self.total_entries,
                       'trade_log': self.trade_log[-200:],
                       'open_positions': open_positions}
            update_strategy_db(sid, details=details, legs=flat_legs,
                               pnl=round(self.cumulative_pnl, 4))
        except Exception as e:
            logger.warning("[Builder Sched] persist failed: %s", e)

    def restore_state(self, details=None, legs=None):
        """Rehydrate from a persisted DB row and re-attach a StrategyMonitor +
        expiry watcher to each previously-open position so TP/SL and the
        square-off/expiry exit resume after a restart."""
        details = details or {}
        self.cumulative_pnl = float(details.get('cumulative_pnl', 0) or 0)
        self.total_entries = int(details.get('total_entries', 0) or 0)
        self.trade_log = details.get('trade_log', []) or []
        restored = details.get('open_positions') or []
        today = datetime.now(IST).date().isoformat()
        stale = [p for p in restored if p.get('product') == 'MIS'
                 and (p.get('opened_on') or today) < today]
        if stale:
            # Intraday positions from an earlier session were auto-squared by the broker.
            # Do not re-arm them: a closing order now would open a fresh position.
            self._print(f"[Builder Sched] ⚠ Dropping {len(stale)} intraday (MIS) position(s) from a "
                        f"previous session (broker auto square-off). Their P&L is not booked; "
                        f"check Groww.")
            restored = [p for p in restored if p not in stale]
        with self._open_lock:
            self._open_positions = [dict(p) for p in restored]
        # Re-arm monitors/watchers for each restored open position.
        for pos in list(self._open_positions):
            try:
                self._rearm_position(pos)
            except Exception as e:
                logger.warning("[Builder Sched] re-arm failed for %s: %s",
                               pos.get('entry_id'), e)
            self._track_legs(pos.get('legs', []))
        self._print(f"[Builder Sched] Restored {len(self._open_positions)} open "
                    f"position(s) | Cum ${self.cumulative_pnl:+.2f}")
        return self

    def _track_legs(self, legs):
        """Register legs with the shared position tracker (dashboard positions view)."""
        try:
            from api.position_tracker import position_tracker
            if self._user_id is None:
                return
            have = {p.product_id for p in position_tracker.get_user_positions(self._user_id)}
            for l in legs:
                if l.get('product_id') in have:
                    continue
                position_tracker.open(self._user_id, l.get('product_id'), l.get('symbol', ''),
                                      type=l.get('type', ''), strike=str(l.get('strike', '')),
                                      side=l.get('side', ''), size=int(l.get('size', 0) or 0),
                                      entry_price=float(l.get('entry_price', 0) or 0),
                                      asset=self.asset, source='Strategy Builder (Recurring)',
                                      strategy_sid=self._sid or '')
        except Exception as e:
            logger.debug("[Builder Sched] position_tracker register failed: %s", e)

    def owned_product_ids(self):
        with self._open_lock:
            return {l.get('product_id') for p in self._open_positions for l in p.get('legs', [])}

    def adopt_positions(self, legs, expiry=None):
        """Attach EXISTING broker legs (e.g. orphaned after a restart) as one open position:
        re-arms TP/SL + square-off/expiry watcher exactly like a fresh entry. Places NO orders.
        legs: [{product_id, symbol, type, strike, side, size, entry_price}]"""
        legs = [dict(l) for l in legs if l.get('product_id')]
        if not legs:
            return None
        owned = self.owned_product_ids()
        legs = [l for l in legs if l['product_id'] not in owned]
        if not legs:
            return None
        if not expiry:
            expiry = _expiry_from_symbol(legs[0].get('symbol', ''))
        self.total_entries += 1
        entry_id = self.total_entries
        pos = {'entry_id': entry_id, 'expiry': expiry, 'legs': legs, 'adopted': True}
        with self._open_lock:
            self._open_positions.append(pos)
        self._print(f"[Builder Sched] 🔗 Re-attached {len(legs)} broker leg(s) as position #{entry_id} "
                    f"@ {expiry}: " + ', '.join(f"{l['side'].upper()} {l['symbol']} x{l['size']}" for l in legs))
        self._rearm_position(pos)
        self._track_legs(legs)
        self.trade_log.append({'time': datetime.now(IST).isoformat(), 'action': 'ADOPT',
                               'entry_id': entry_id, 'legs': [l['symbol'] for l in legs]})
        self._persist_state()
        return entry_id

    def _rearm_position(self, pos):
        """Create the TP/SL monitor + expiry watcher for an open position (fresh entry,
        restore after restart, or adopted broker legs).

        The monitor watches the overall trade TP/SL and, for legs that define their own
        sl_pct / tp_pct, closes just that leg when its limit is hit."""
        from strategy.monitor import StrategyMonitor
        from strategy.builder_common import premium_targets, has_leg_limits
        placed = pos.get('legs', [])
        expiry = pos.get('expiry')
        entry_id = pos.get('entry_id')
        if not placed:
            return
        cv = self._contract_value()
        self._cv = cv
        if pos.get('max_profit') is not None and pos.get('max_loss') is not None:
            max_profit, max_loss = float(pos['max_profit']), float(pos['max_loss'])
        else:   # older rows / adopted legs: derive from the legs
            _, max_profit, max_loss = premium_targets(placed, cv, self.target_pct, self.sl_pct)
        mon = None
        if max_profit > 0 or max_loss > 0 or has_leg_limits(placed):
            _HUGE = 1e12
            mon = StrategyMonitor(legs=placed,
                                  max_profit=max_profit if max_profit > 0 else _HUGE,
                                  max_loss=max_loss if max_loss > 0 else _HUGE,
                                  asset=self.asset, lot_size=cv, broker=self._broker,
                                  realized_pnl=float(pos.get('realized_pnl') or 0),
                                  on_leg_closed=lambda m, leg, reason, leg_pnl, eid=entry_id:
                                      self._on_leg_closed(eid, leg, reason, leg_pnl))
            mon.user_id = self._user_id
            mon.sid = self._sid
            mon.profile_id = self.profile_id
            mon.on_complete = lambda pnl, reason, eid=entry_id: self._on_position_closed(eid, pnl, reason)
            mon.start()
            self._monitors.append(mon)
        t = threading.Thread(target=self._expiry_exit_watch,
                             args=(entry_id, placed, expiry, mon), daemon=True)
        t.start()

    def _on_leg_closed(self, entry_id, leg, reason, leg_pnl):
        """A single leg hit its own SL/TP and was closed by the monitor: drop it from the
        open position and keep its P&L on the position (booked into cumulative P&L when
        the whole position closes), so square-off never re-closes it."""
        with self._open_lock:
            pos = next((p for p in self._open_positions if p.get('entry_id') == entry_id), None)
            if pos is None:
                return
            pos['legs'] = [l for l in pos.get('legs', []) if l.get('product_id') != leg.get('product_id')]
            pos['realized_pnl'] = float(pos.get('realized_pnl') or 0) + float(leg_pnl or 0)
            pos.setdefault('closed_legs', []).append(
                {'symbol': leg.get('symbol'), 'pnl': round(float(leg_pnl or 0), 2), 'reason': reason})
        self._untrack_legs([leg])
        self.trade_log.append({'ts': datetime.now(IST).isoformat(), 'entry_id': entry_id,
                               'action': 'LEG_EXIT', 'symbol': leg.get('symbol'),
                               'pnl': round(float(leg_pnl or 0), 2), 'reason': reason})
        self._print(f"[Builder Sched] Position #{entry_id}: {leg.get('symbol')} closed on its own "
                    f"{'SL' if reason == 'leg_sl' else 'TP'} | leg PnL ${leg_pnl:+.2f} | "
                    f"{len(pos['legs'])} leg(s) still open")
        self._persist_state()

    def _print(self, msg):
        print(msg)
        # When app.py installs LogCapture as stdout and this thread is bound to
        # our queue (via _apply_thread_context), print() above has ALREADY
        # routed the line into our log queue + history. Appending again here
        # was what made every "[Builder Sched]" line appear twice. Only append
        # manually when print() isn't captured for this strategy on this thread.
        cap = type(sys.stdout)
        local = getattr(cap, '_local', None)
        if cap.__name__ == 'LogCapture' and self._log_queue is not None \
                and getattr(local, 'log_queue', None) is self._log_queue:
            return
        try:
            if self._log_history is not None:
                self._log_history.append(msg)
                if len(self._log_history) > 500:
                    del self._log_history[:len(self._log_history) - 500]
            if self._log_queue is not None:
                self._log_queue.put_nowait(msg)
        except Exception:
            pass
