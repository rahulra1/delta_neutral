"""BTST (buy today, sell tomorrow) index options — PAPER or LIVE on Groww.

Rules (identical to backtest/sensex_btst_itm_backtest.py):
  ENTRY  15:15 IST (entry window 15:15-15:25, retried every 20 s) on a trading day:
           index price at 15:15  >  today's OPEN   -> buy the ITM CALL
           otherwise                                -> buy the ITM PUT
         ITM strike = a multiple of `strike_step` (default 500):
           CALL = the highest multiple at/below the index price, PUT = the lowest multiple at/above it.
         Expiry = the nearest listed expiry with at least `min_dte` (default 8) calendar days left.
         Size = `lots` (default 5) x the contract's lot size from the Groww instruments list.
         FALLBACK (default ON, as in the backtest's --fallback both): if the rule's contract has not traded today
         (volume 0, so there is no real price), try the strikes 1, 2, 3 steps DEEPER in the money on the same expiry,
         then the same strike on the next two expiries; the first contract that traded today is bought.
  EXIT   09:18 IST on the NEXT trading day, LIMIT SELL at the best ask (see PRICES). No stop-loss / target.
  The instrument is selectable: NIFTY, BANKNIFTY, SENSEX, FINNIFTY, MIDCPNIFTY, BANKEX, NIFTYNXT50.

PRICES (the LTP of an option can sit far from where you can trade, e.g. LTP 1000 with bid 915 / ask 935). This
strategy trades PASSIVELY, at the opposite side of the book from a market order: it BUYS at the best BID and SELLS at
the best ASK.
  PAPER: BUY fills at the best bid, SELL at the best ask (the open position is marked at the ask).
  LIVE : LIMIT orders (NRML), never MARKET. BUY limit = best bid, SELL limit = best ask (tick rounded). A passive order
         is NOT guaranteed to fill: one that is not filled within ~15 s is cancelled and re-placed at the then-current
         bid / ask (BUY every 20 s until 15:25, SELL every cycle). `limit_buffer_pct` (default 0) moves the limit
         towards the other side by that % (BUY above the bid, SELL below the ask) and adds the same % on every retry
         (BUY capped at 2%, SELL at 5%). A PARTIAL fill is kept: a BUY records only the filled quantity, a SELL
         books the sold part and keeps retrying the rest.
dry_run=True (default) is paper. dry_run=False places REAL Groww orders; a BUY that is not filled is never recorded
and a SELL that is not completely filled keeps the remaining quantity open and is retried every cycle.
Realised P&L is after estimated Groww F&O charges (a partial SELL is charged brokerage again, a small overcount).
It reuses the lifecycle (timing, 09:18 exit, persistence, resume, manual stop) of NseScannerOvernight.
"""

import logging
import math
import time
from datetime import datetime, timedelta

from strategy.nse_scanner_overnight import ENTRY_WINDOW_MIN, NseScannerOvernight
from strategy.nse_sector_options import IST

logger = logging.getLogger(__name__)
TAG = '[BTST]'
INSTRUMENTS = ('NIFTY', 'BANKNIFTY', 'SENSEX', 'FINNIFTY', 'MIDCPNIFTY', 'BANKEX', 'NIFTYNXT50')
BSE_INSTRUMENTS = ('SENSEX', 'BANKEX')
TICK = 0.05                    # option tick size (Groww instruments list: 0.05)
BUY_MAX_BUFFER_PCT = 2.0       # a BUY limit never goes more than this above the best bid
SELL_MAX_BUFFER_PCT = 5.0      # a SELL limit never goes more than this below the best ask
ORDER_WAIT_S = 15              # wait this long for a limit order before cancelling it
CANCEL_SETTLE_S = 1.0          # after a cancel, let Groww settle before reading the final filled quantity


def _round_tick(price, up):
    """Round a price to the tick: up for a BUY limit, down for a SELL limit."""
    n = price / TICK
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(max(n, 1) * TICK, 2)


class NseBtst(NseScannerOvernight):
    def __init__(self, instrument='SENSEX', lots=5, strike_step=500, min_dte=8, max_premium=0.0,
                 entry_hour=15, entry_minute=15, exit_hour=9, exit_minute=18, trading_days=None,
                 monitor_interval=15, run_immediately=False, dry_run=True, stt_rate=0.001, fallback=True,
                 limit_buffer_pct=0.0):
        instrument = str(instrument or '').upper()
        if instrument not in INSTRUMENTS:
            raise ValueError(f"instrument must be one of {', '.join(INSTRUMENTS)}")
        super().__init__(max_trades=1, min_dte=min_dte, lots=lots, max_premium=max_premium,
                         entry_hour=entry_hour, entry_minute=entry_minute, exit_hour=exit_hour,
                         exit_minute=exit_minute, trading_days=trading_days, monitor_interval=monitor_interval,
                         run_immediately=run_immediately, dry_run=dry_run)
        self.instrument = instrument
        self.strike_step = max(1.0, float(strike_step))
        self.stt_rate = float(stt_rate)
        self.fallback = bool(fallback)
        self.limit_buffer_pct = max(0.0, float(limit_buffer_pct))
        self._buy_tries = {'day': None, 'n': 0}      # BUY attempts today (the limit buffer grows with each)
        self._base_params = {
            'mode': 'btst', 'instrument': self.instrument, 'lots': self.lots, 'strike_step': self.strike_step,
            'min_dte': self.min_dte, 'max_premium': self.max_premium,
            'entry_hour': self.entry_hour, 'entry_minute': self.entry_minute,
            'exit_hour': self.exit_hour, 'exit_minute': self.exit_minute,
            'trading_days': self.trading_days, 'monitoring_interval': self.monitor_interval,
            'run_immediately': self.run_immediately, 'dry_run': self.dry_run, 'stt_rate': self.stt_rate,
            'fallback': self.fallback, 'limit_buffer_pct': self.limit_buffer_pct,
        }

    # ------------------------------------------------------------------ lifecycle
    def initialize(self):
        self._running = True
        from config import get_api_key, get_api_secret, _thread_local
        self._api_key, self._api_secret = get_api_key(), get_api_secret()
        self._broker = getattr(_thread_local, 'broker', '')
        days = ','.join(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'][d] for d in self.trading_days)
        print(f"{TAG} Started [{self._mode}] {self.instrument} | entry {self.entry_hour:02d}:{self.entry_minute:02d} IST "
              f"-> exit next trading day {self.exit_hour:02d}:{self.exit_minute:02d} | days {days}")
        print(f"{TAG} {self.instrument} price at entry > today's open -> buy ITM CALL, else ITM PUT | strike multiple of "
              f"{self.strike_step:g} (CALL at/below, PUT at/above the price) | expiry >= {self.min_dte} days | "
              f"{self.lots} lot(s) | no SL / TP" + (" | RUN-NOW (test)" if self.run_immediately else ""))
        if self._broker != 'groww':
            if not self.dry_run:
                print(f"{TAG} ❌ LIVE mode needs a Groww profile (profile broker is '{self._broker}') — not starting")
                self._running = False
                return False
            print(f"{TAG} ⚠ Profile broker is '{self._broker}', not 'groww' — prices need a Groww profile")
        if not self.dry_run:
            print(f"{TAG} 🔴 LIVE MODE — real Groww LIMIT orders (NRML): BUY at the best BID, SELL at the best ASK "
                  f"(buffer {self.limit_buffer_pct:g}%, growing on each retry). Passive orders may not fill: a BUY that is "
                  f"not filled is retried until 15:25 then skipped; a SELL that is not filled keeps the position open and "
                  f"is retried every cycle.")
        else:
            print(f"{TAG} PAPER fills: BUY at the best bid, SELL at the best ask (not the last traded price)")
        open_legs = self._open_legs()
        if open_legs:
            print(f"{TAG} Resumed with {len(open_legs)} overnight position(s): "
                  + ', '.join(l['symbol'] for l in open_legs) + f" — selling at the next {self.exit_hour:02d}:"
                  f"{self.exit_minute:02d}")
        return True

    # ------------------------------------------------------------------ rules
    def direction(self, price, day_open):
        """CE when the price is above the day's open, else PE (same as the backtest)."""
        return 'CE' if price > day_open else 'PE'

    def itm_strike(self, price, kind):
        step = self.strike_step
        return float(math.floor(price / step) * step if kind == 'CE' else math.ceil(price / step) * step)

    def pick_contract(self, price, day_open, today=None):
        """The contract the rules call for. Returns (contract, None) or (None, reason).

        The rule's own contract is tried first. With `fallback`, if it has not traded today the next candidates
        are tried (deeper ITM strikes on the same expiry, then later expiries). A contract counts as tradeable
        only if Groww shows volume > 0 today (no real price otherwise: the LTP would be yesterday's)."""
        from api.groww import get_index_option_meta, get_option_quote
        kind = self.direction(price, day_open)
        strike = self.itm_strike(price, kind)
        meta = get_index_option_meta(self.instrument)
        if not meta:
            return None, f'no {self.instrument} options in the Groww instruments list'
        today = today or datetime.now(IST).date()
        exps = [e for e in meta['expiries']
                if (datetime.strptime(e, '%Y-%m-%d').date() - today).days >= self.min_dte]
        if not exps:
            return None, f'no expiry at least {self.min_dte} days away'
        deeper = -self.strike_step if kind == 'CE' else self.strike_step      # deeper ITM: lower CE / higher PE strike
        cands = [(exps[0], strike)]
        if self.fallback:
            cands += [(exps[0], strike + deeper * i) for i in (1, 2, 3)] + [(e, strike) for e in exps[1:3]]
        first_why = None
        for n, (expiry, k) in enumerate(cands):
            found = meta['contracts'].get((expiry, kind, float(k)))
            if not found:
                first_why = first_why or f'{self.instrument} {expiry} {k:g} {kind} is not listed'
                continue
            trading_symbol, lot_size = found
            qty = lot_size * self.lots
            try:
                q = get_option_quote(trading_symbol) or {}
            except Exception as e:                  # noqa: BLE001
                logger.warning("%s quote %s failed: %s", TAG, trading_symbol, e)
                q = {}
            ltp = float(q.get('ltp') or 0)
            if not ltp or not float(q.get('volume') or 0):
                first_why = first_why or f'{trading_symbol} has not traded today (no real price)'
                continue
            bid, ask = q.get('bid'), q.get('ask')
            buy_px = float(bid) if bid else ltp            # this strategy buys passively: at the best bid
            if self.max_premium > 0 and buy_px * qty > self.max_premium:
                first_why = first_why or f'premium Rs {buy_px * qty:,.0f} > max Rs {self.max_premium:,.0f}'
                continue
            return {'trading_symbol': trading_symbol, 'expiry': expiry, 'kind': kind, 'strike': float(k), 'ltp': ltp,
                    'bid': bid, 'ask': ask, 'price': buy_px,
                    'spot': float(price), 'day_open': float(day_open), 'lot_size': lot_size, 'qty': qty,
                    'fallback': n, 'rule_strike': strike, 'rule_expiry': exps[0], 'why_fallback': first_why if n else None
                    }, None
        return None, first_why or 'no tradeable contract'

    # ------------------------------------------------------------------ entry (15:15)
    def _scan_and_enter(self, now, force=False):
        today = now.strftime('%Y-%m-%d')
        if any(l['opened_at'][:10] < today for l in self._open_legs()):
            self._entered_day = today
            print(f"{TAG} {today} an earlier position is still open (exit pending) — no new entry today")
            self._persist_state()
            return
        if self._market_open() is False and not force:
            self._entered_day = today
            print(f"{TAG} {today} market is not open — no entry today")
            self._persist_state()
            return
        from api.groww import get_spot_price, get_index_ohlc
        window_over = now >= self._entry_time(now) + timedelta(minutes=ENTRY_WINDOW_MIN - 1)
        price = get_spot_price(self.instrument)
        ohlc = get_index_ohlc(self.instrument) or {}
        day_open = ohlc.get('open')
        if not price or not day_open:
            why = f"{self.instrument} price/open unavailable (price {price}, open {day_open})"
            contract = None
        else:
            contract, why = self.pick_contract(float(price), float(day_open), now.date())
        entered = []
        if contract:
            c = contract
            if not self.dry_run:
                n = self._next_buy_try(today)
                res = self._limit_order(c['trading_symbol'], c['qty'], 'BUY', n)
                if res['filled'] <= 0:
                    contract = None
                    why = f"LIVE buy not filled: {res['why']}"
                    print(f"{TAG} ✗ LIVE BUY {c['trading_symbol']} x{c['qty']} limit {res.get('limit')} (try {n + 1}) "
                          f"not filled: {res['why']} — not recorded, retrying")
                else:
                    if res['filled'] < c['qty']:
                        print(f"{TAG} ⚠ PARTIAL fill {res['filled']}/{c['qty']} — recording only the filled quantity")
                    c = dict(c, price=res['avg'], qty=res['filled'], order_id=res['oid'])
            if contract:
                self._enter_btst(c)
                entered.append(c['trading_symbol'])
                if not self.dry_run:
                    self._persist_state()
        if entered or force or window_over:
            self._entered_day = today
            if not entered:
                print(f"{TAG} No entry today: {why}")
        else:
            print(f"{TAG} Not entered yet ({why}) — retrying until "
                  f"{self._entry_time(now) + timedelta(minutes=ENTRY_WINDOW_MIN):%H:%M}")
        self._last_scan = {'time': now.isoformat(), 'day': today, 'picks': entered, 'instrument': self.instrument,
                           'price': price, 'open': day_open, 'skipped': [] if entered else [str(why)]}
        self._persist_state()

    def _enter_btst(self, c):
        now = datetime.now(IST)
        up = c['kind'] == 'CE'
        reason = (f"{self.instrument} {c['spot']:.2f} {'>' if up else '<='} open {c['day_open']:.2f} "
                  f"-> ITM {c['kind']} {c['strike']:g}")
        if c.get('fallback'):
            reason += (f" [fallback: rule contract {c['rule_expiry']} {c['rule_strike']:g} had no trade today"
                       f" -> {c['expiry']} {c['strike']:g}]")
        leg = {
            'symbol': c['trading_symbol'], 'underlying': self.instrument, 'type': 'call' if up else 'put',
            'strike': c['strike'], 'expiry': c['expiry'], 'side': 'buy', 'direction': 'LONG' if up else 'SHORT',
            'qty': c['qty'], 'size': self.lots, 'lot_size': c['lot_size'],
            'entry_price': c['price'], 'current_mark': c.get('ask') or c['ltp'], 'current_pnl': 0.0,
            'stock_entry': round(c['spot'], 2), 'stock_mark': round(c['spot'], 2), 'day_open': round(c['day_open'], 2),
            'sector': self.instrument, 'sector_pchg': round((c['spot'] / c['day_open'] - 1) * 100, 2),
            'setup': 'BTST', 'rank': 1, 'opened_at': now.isoformat(), 'stopped': False,
            'order_id': c.get('order_id'),
        }
        with self._legs_lock:
            self.legs = [l for l in self.legs if not l.get('stopped')] + [leg]
        if not any(t.get('date') == now.strftime('%Y-%m-%d') and t['action'] == 'BUY' for t in self.trade_log):
            self.total_days_traded += 1
        self.total_trades += 1
        self.trade_log.append({
            'ts': now.isoformat(), 'date': now.strftime('%Y-%m-%d'), 'action': 'BUY', 'symbol': c['trading_symbol'],
            'underlying': self.instrument, 'qty': c['qty'], 'price': round(c['price'], 2),
            'stock_price': round(c['spot'], 2), 'sector': self.instrument, 'reason': reason,
            'mode': self._mode, 'order_id': c.get('order_id'),
        })
        book = (f" | LTP {c['ltp']:.2f}, bid {c['bid']}, ask {c['ask']}" if c.get('ask') or c.get('bid') else '')
        print(f"{TAG} [{self._mode}] BUY {c['trading_symbol']} x{c['qty']} ({self.lots} lot) @ Rs {c['price']:.2f} = "
              f"Rs {c['price'] * c['qty']:,.0f}{' (filled)' if not self.dry_run else ' (best bid)'} | {reason} | "
              f"expiry {c['expiry']}{book}")

    # ------------------------------------------------------------------ marks / charges
    def _marks(self, leg):
        """(index price, option mark). The mark is the best ASK (where this strategy sells), or the LTP when
        there is no ask."""
        from api.groww import get_spot_price, get_option_quote
        spot = get_spot_price(self.instrument)
        q = get_option_quote(leg['symbol']) or {}
        opt = q.get('ask') or q.get('ltp')
        return (float(spot) if spot else None), (float(opt) if opt else None)

    # ------------------------------------------------------------------ LIVE limit orders
    def _next_buy_try(self, today):
        if self._buy_tries['day'] != today:
            self._buy_tries = {'day': today, 'n': 0}
        n = self._buy_tries['n']
        self._buy_tries['n'] += 1
        return n

    def _buffer_pct(self, side, attempt):
        cap = BUY_MAX_BUFFER_PCT if side == 'BUY' else SELL_MAX_BUFFER_PCT
        return min(self.limit_buffer_pct * (1 + attempt), max(cap, self.limit_buffer_pct))

    def _limit_order(self, trading_symbol, qty, side, attempt=0):
        """One LIMIT order at the live book: BUY at the best bid (+ buffer), SELL at the best ask (- buffer), tick rounded.

        Waits up to ORDER_WAIT_S for the fill, cancels what is left and reads the real filled quantity / average
        price from Groww. Returns {'filled': qty filled (0 = nothing), 'avg': fill price, 'oid', 'limit', 'why'}."""
        from api.groww import (cancel_order, confirm_order_filled, get_option_quote, get_order_detail,
                               place_order)
        out = {'filled': 0, 'avg': None, 'oid': None, 'limit': None, 'why': None}
        q = get_option_quote(trading_symbol) or {}
        ref = q.get('bid') if side == 'BUY' else q.get('ask')
        ref = ref or q.get('ltp')
        if not ref:
            out['why'] = 'no price in the order book'
            return out
        buf = self._buffer_pct(side, attempt) / 100.0
        limit = _round_tick(ref * (1 + buf), up=True) if side == 'BUY' else _round_tick(ref * (1 - buf), up=False)
        out['limit'] = limit
        resp = place_order(trading_symbol=trading_symbol, quantity=int(qty), transaction_type=side,
                           order_type='LIMIT', product='NRML', price=limit)
        if not isinstance(resp, dict) or resp.get('error'):
            out['why'] = (resp.get('error') if isinstance(resp, dict) else str(resp)) or 'order rejected'
            return out
        oid = resp.get('groww_order_id') or resp.get('growwOrderId')
        out['oid'] = oid
        filled, status = confirm_order_filled(oid, timeout=ORDER_WAIT_S)
        if not filled and not str(status).upper() in ('REJECTED', 'FAILED', 'CANCELLED'):
            try:
                cancel_order(oid)                    # stop what is still resting; a fill may still have happened
            except Exception:                        # noqa: BLE001
                pass
            time.sleep(CANCEL_SETTLE_S)
        detail = get_order_detail(oid) or {}
        try:
            fq = int(float(detail.get('filled_quantity') or 0))
        except (TypeError, ValueError):
            fq = 0
        if filled and fq == 0:                       # confirmed filled but no quantity in the detail -> trust the status
            fq = int(qty)
        out['filled'] = min(fq, int(qty))
        try:
            avg = float(detail.get('average_fill_price') or 0)
        except (TypeError, ValueError):
            avg = 0.0
        if out['filled'] > 0:
            out['avg'] = avg if avg > 0 else limit
            if avg <= 0:
                print(f"{TAG} ⚠ {side} {trading_symbol} filled (order {oid}) but Groww returned no average price — "
                      f"recorded at the limit price Rs {limit:.2f}; check the real price in Groww")
        else:
            out['why'] = f"order {oid} {status} at limit {limit:.2f} (book bid {q.get('bid')} / ask {q.get('ask')})"
        return out

    def _exit(self, leg, reason, opt=None):
        """Close the position. PAPER: sold at the best ask (`opt`, from _marks). LIVE: a LIMIT SELL at the best ask;
        whatever is filled is booked, the unsold remainder stays open (exit_pending) and is retried by the caller.
        Returns True once the whole position is closed."""
        if self.dry_run:
            px = opt or leg.get('current_mark') or leg['entry_price']
            return self._book_exit(leg, leg['qty'], px, reason, None, final=True)
        attempt = leg.get('exit_failures', 0)
        res = self._limit_order(leg['symbol'], leg['qty'], 'SELL', attempt)
        leg['exit_failures'] = attempt + 1
        if res['filled'] <= 0:
            leg['exit_pending'] = reason
            n = leg['exit_failures']
            if n in (1, 3) or n % 20 == 0:
                print(f"{TAG} 🚨 LIVE SELL {leg['symbol']} x{leg['qty']} ({reason}) limit {res.get('limit')} not filled "
                      f"(try {n}): {res['why']} — position still OPEN, retrying at the then-current ask"
                      + (" — CHECK GROWW MANUALLY" if n >= 3 else ""))
            self._persist_state()
            return False
        done = res['filled'] >= leg['qty']
        self._book_exit(leg, res['filled'], res['avg'], reason, res['oid'], final=done)
        if not done:
            leg['exit_pending'] = reason
            print(f"{TAG} ⚠ PARTIAL SELL {res['filled']} sold, {leg['qty']} still open — retrying the rest")
            self._persist_state()
        return done

    def _book_exit(self, leg, qty, px, reason, oid, final):
        """Book a (possibly partial) sale of `qty` at `px`. A partial sale shrinks the leg; the last one closes it."""
        gross = (px - leg['entry_price']) * qty
        fees = self._charges(leg['entry_price'] * qty, px * qty)
        net = gross - fees
        now = datetime.now(IST)
        with self._legs_lock:
            if final:
                leg.update(stopped=True, exit_price=round(px, 2), current_mark=round(px, 2), current_pnl=0.0,
                           exit_reason=reason, exit_order_id=oid, exit_pending=None)
            else:
                leg['qty'] -= qty
            self.cumulative_pnl += net
            self.total_charges += fees
        side = 1 if leg['type'] == 'call' else -1
        move = side * ((leg.get('stock_mark') or leg['stock_entry']) / leg['stock_entry'] - 1) * 100
        self.trade_log.append({
            'ts': now.isoformat(), 'date': now.strftime('%Y-%m-%d'), 'action': 'SELL', 'symbol': leg['symbol'],
            'underlying': leg['underlying'], 'qty': qty, 'price': round(px, 2), 'stock_price': leg.get('stock_mark'),
            'gross': round(gross, 2), 'charges': fees, 'pnl': round(net, 2),
            'reason': reason if final else f'{reason} (partial)', 'mode': self._mode, 'order_id': oid,
        })
        print(f"{TAG} [{self._mode}] SELL {leg['symbol']} x{qty} @ Rs {px:.2f}{' (best ask)' if self.dry_run else ''} | "
              f"{reason} | {leg['underlying']} {leg.get('stock_mark')} ({move:+.2f}% our way) | gross Rs {gross:+,.0f} - "
              f"charges Rs {fees:,.0f} = Rs {net:+,.0f} | cumulative Rs {self.cumulative_pnl:+,.0f}")
        self._persist_state()
        return True

    def _charges(self, buy_value, sell_value):
        """Groww F&O option round trip: Rs 20 per order, exchange transaction charge (BSE 0.0325%, NSE 0.03503%),
        SEBI, STT on the sell premium, stamp duty on the buy premium, 18% GST on brokerage + txn + SEBI."""
        brokerage = 40.0
        txn = (0.000325 if self.instrument in BSE_INSTRUMENTS else 0.0003503) * (buy_value + sell_value)
        sebi = 0.000001 * (buy_value + sell_value)
        stt = self.stt_rate * sell_value
        stamp = 0.00003 * buy_value
        return round(brokerage + txn + sebi + stt + stamp + 0.18 * (brokerage + txn + sebi), 2)
