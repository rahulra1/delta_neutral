"""BTST index options (15:15 -> next day 09:18): the backtest rules, PAPER and LIVE, Groww fully mocked."""
import json
from datetime import date, datetime
from unittest import mock

import pytest

import strategy.nse_btst as bt
from strategy.nse_btst import NseBtst

IST = bt.IST
EXPIRIES = ['2026-12-10', '2026-12-17', '2026-12-24']
CONTRACTS = {(e, k, float(s)): (f"SENSEX{e[2:4]}{e[5:7]}{e[8:10]}{int(s)}{k}", 20)
             for e in EXPIRIES for k in ('CE', 'PE') for s in range(82000, 86001, 500)}
META = {'expiries': EXPIRIES, 'contracts': CONTRACTS}


@pytest.fixture(autouse=True)
def _no_sleep():
    with mock.patch.object(bt, 'CANCEL_SETTLE_S', 0):
        yield


def _s(**kw):
    s = NseBtst(**kw)
    s._running = True
    return s


class Broker:
    """Fake Groww: one order book + order outcomes. plan = list of ('full', avg) | ('none',) | ('partial', qty, avg)."""

    def __init__(self, bid=915.0, ask=935.0, ltp=1000.0, plan=None, traded=lambda sym: True):
        self.bid, self.ask, self.ltp, self.plan, self.traded = bid, ask, ltp, list(plan or []), traded
        self.orders, self.cancels, self.fills = [], [], {}

    def quote(self, sym):
        return {'ltp': self.ltp, 'volume': 100.0 if self.traded(sym) else 0.0, 'last_trade_time': 1,
                'bid': self.bid, 'ask': self.ask, 'bid_qty': 60, 'ask_qty': 60}

    def place_order(self, **kw):
        self.orders.append(kw)
        out = self.plan.pop(0) if self.plan else ('full', kw['price'])
        qty = kw['quantity']
        self.fills[f'O{len(self.orders)}'] = ((qty, out[1]) if out[0] == 'full' else
                                              (out[1], out[2]) if out[0] == 'partial' else (0, 0.0))
        return {'groww_order_id': f'O{len(self.orders)}'}

    def confirm(self, oid, timeout=20, poll_interval=2):
        q, _ = self.fills[oid]
        placed = self.orders[int(oid[1:]) - 1]['quantity']
        return (True, 'EXECUTED') if q == placed else (False, 'timeout:OPEN')

    def cancel(self, oid):
        self.cancels.append(oid)

    def detail(self, oid):
        q, px = self.fills[oid]
        return {'filled_quantity': q, 'average_fill_price': px}

    def __enter__(self):
        self.patches = [mock.patch('api.groww.get_option_quote', side_effect=self.quote),
                        mock.patch('api.groww.place_order', side_effect=self.place_order),
                        mock.patch('api.groww.confirm_order_filled', side_effect=self.confirm),
                        mock.patch('api.groww.cancel_order', side_effect=self.cancel),
                        mock.patch('api.groww.get_order_detail', side_effect=self.detail)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self.patches:
            p.stop()


def _scan(s, price, day_open, broker=None, now=None):
    now = now or datetime(2026, 12, 1, 15, 16, tzinfo=IST)
    broker = broker or Broker()
    with broker, mock.patch('api.groww.get_spot_price', return_value=price), \
            mock.patch('api.groww.get_index_ohlc', return_value={'open': day_open}), \
            mock.patch('api.groww.get_index_option_meta', return_value=META), \
            mock.patch.object(s, '_market_open', return_value=True):
        s._scan_and_enter(now)
    for leg in s.legs:                       # _enter_btst stamps the real clock; pin it to the simulated scan time
        leg['opened_at'] = now.isoformat()
    return broker


def _pick(s, broker, today=date(2026, 12, 1), price=84584.4, op=84358.28):
    with broker, mock.patch('api.groww.get_index_option_meta', return_value=META):
        return s.pick_contract(price, op, today)


# ------------------------------------------------------------------ rules
def test_direction_and_itm_strike():
    s = _s()
    assert s.direction(84584.4, 84358.28) == 'CE' and s.direction(83427.08, 84104.94) == 'PE'
    assert s.direction(100, 100) == 'PE'                       # equal -> PUT (as in the backtest)
    assert s.itm_strike(84584.4, 'CE') == 84500 and s.itm_strike(84584.4, 'PE') == 85000
    assert s.itm_strike(83427.08, 'PE') == 83500 and s.itm_strike(83893.06, 'CE') == 83500
    assert s.itm_strike(84000, 'CE') == 84000 and s.itm_strike(84000, 'PE') == 84000


def test_strike_step_is_configurable_and_instrument_validated():
    assert _s(instrument='NIFTY', strike_step=100).itm_strike(25876.85, 'CE') == 25800
    with pytest.raises(ValueError):
        NseBtst(instrument='TCS')
    p = _s(instrument='nifty')._base_params
    assert p['mode'] == 'btst' and p['instrument'] == 'NIFTY' and p['dry_run'] is True
    assert (p['lots'], p['min_dte'], p['strike_step'], p['exit_minute']) == (5, 8, 500, 18)
    assert p['limit_buffer_pct'] == 0.0


def test_expiry_is_nearest_with_at_least_8_days():
    s = _s()
    c, why = _pick(s, Broker(), date(2026, 12, 8))             # 12-17 is 9 days away, 12-10 is 2
    assert why is None and c['expiry'] == '2026-12-17' and c['kind'] == 'CE' and c['strike'] == 84500
    assert _pick(s, Broker(), date(2026, 12, 9))[0]['expiry'] == '2026-12-17'      # exactly 8 days
    c = _pick(s, Broker(), date(2026, 12, 10))[0]               # 7 days -> next one
    assert c['expiry'] == '2026-12-24' and c['qty'] == 100      # 5 lots x lot size 20
    assert 'no expiry' in _pick(s, Broker(), date(2026, 12, 17))[1]


def test_missing_strike_quote_and_premium_cap_use_the_bid():
    s = _s(max_premium=90000)
    _, why = _pick(s, Broker(bid=935.0, ask=945.0))             # 935 x 100 = 93,500 > 90,000
    assert 'premium' in why
    c, _ = _pick(s, Broker(bid=890.0, ask=900.0, ltp=2000.0))   # the cap tests the price paid (the bid), not the LTP
    assert c['price'] == 890.0
    with mock.patch('api.groww.get_index_option_meta', return_value=META):
        assert 'not listed' in _s().pick_contract(90000.0, 89000.0, date(2026, 12, 1))[1]
    with mock.patch('api.groww.get_index_option_meta', return_value=META), \
            mock.patch('api.groww.get_option_quote', return_value=None):
        assert 'has not traded' in _s(fallback=False).pick_contract(84584.4, 84358.28, date(2026, 12, 1))[1]


def test_price_is_the_bid_and_falls_back_to_ltp_without_a_bid():
    c, _ = _pick(_s(), Broker(bid=915.0, ask=935.0, ltp=1000.0))
    assert c['price'] == 915.0 and c['ask'] == 935.0 and c['ltp'] == 1000.0
    c, _ = _pick(_s(), Broker(bid=None, ask=None, ltp=1000.0))
    assert c['price'] == 1000.0


# ------------------------------------------------------------------ PAPER: bid in, ask out
def test_paper_buys_at_the_bid_places_no_orders_and_marks_at_the_ask():
    s = _s()
    b = _scan(s, 84584.4, 84358.28, Broker(bid=915.0, ask=935.0, ltp=1000.0))
    leg = s._open_legs()[0]
    assert b.orders == [] and leg['type'] == 'call' and leg['strike'] == 84500 and leg['qty'] == 100
    assert leg['entry_price'] == 915.0 and leg['current_mark'] == 935.0
    assert s._entered_day == '2026-12-01' and s.total_trades == 1
    assert s.trade_log[0]['mode'] == 'PAPER' and s.trade_log[0]['price'] == 915.0 and '>' in s.trade_log[0]['reason']


def test_paper_put_when_price_not_above_open():
    s = _s()
    _scan(s, 83427.08, 84104.94, Broker())
    leg = s._open_legs()[0]
    assert leg['type'] == 'put' and leg['strike'] == 83500 and leg['direction'] == 'SHORT'


def test_paper_exit_sells_at_the_ask_not_the_ltp():
    s = _s()
    _scan(s, 83427.08, 84104.94, Broker(bid=915.0, ask=935.0, ltp=1000.0))
    leg = s._open_legs()[0]
    leg['opened_at'] = datetime(2026, 12, 2, 15, 16, tzinfo=IST).isoformat()
    with Broker(bid=905.0, ask=925.0, ltp=990.0), mock.patch('api.groww.get_spot_price', return_value=84000.0), \
            mock.patch.object(s, '_market_open', return_value=True):
        s._exit_overnight(datetime(2026, 12, 3, 9, 18, 5, tzinfo=IST))
    assert leg['stopped'] and leg['exit_price'] == 925.0
    assert s.cumulative_pnl == pytest.approx((925.0 - 915.0) * 100 - s.total_charges)


# ------------------------------------------------------------------ LIVE BUY: limit orders
def test_live_buy_is_a_limit_order_at_the_best_bid_and_records_the_real_fill():
    s = _s(dry_run=False)
    b = _scan(s, 84584.4, 84358.28, Broker(bid=915.0, ask=935.0, ltp=1000.0, plan=[('full', 914.5)]))
    o = b.orders[0]
    assert o['order_type'] == 'LIMIT' and o['transaction_type'] == 'BUY' and o['product'] == 'NRML'
    assert o['price'] == 915.0 and o['quantity'] == 100                 # exactly the best bid (buffer 0)
    leg = s._open_legs()[0]
    assert s._mode == 'LIVE' and leg['entry_price'] == 914.5 and leg['order_id'] == 'O1'   # real average fill
    assert s.trade_log[0]['mode'] == 'LIVE' and b.cancels == []


def test_live_buy_not_filled_is_cancelled_not_recorded_and_replaced_at_the_current_bid():
    s = _s(dry_run=False)
    b = Broker(plan=[('none',), ('full', 915.0)])
    _scan(s, 84584.4, 84358.28, b)
    assert s._open_legs() == [] and s.total_trades == 0 and b.cancels == ['O1'] and s._entered_day is None
    b.bid, b.ask = 916.0, 936.0                                          # the book moved
    _scan(s, 84584.4, 84358.28, b)
    assert [o['price'] for o in b.orders] == [915.0, 916.0] and len(s._open_legs()) == 1


def test_buffer_moves_the_buy_limit_up_on_each_retry_when_configured():
    s = _s(dry_run=False, limit_buffer_pct=0.5)
    b = Broker(plan=[('none',), ('none',), ('full', 925.0)])
    for _ in range(3):
        _scan(s, 84584.4, 84358.28, b)
    assert [o['price'] for o in b.orders] == [919.6, 924.15, 928.75]       # bid x 1.005 / 1.010 / 1.015, up to the tick
    assert len(s._open_legs()) == 1


def test_live_buy_partial_fill_records_only_the_filled_quantity():
    s = _s(dry_run=False)
    b = _scan(s, 84584.4, 84358.28, Broker(plan=[('partial', 60, 915.0)]))
    leg = s._open_legs()[0]
    assert leg['qty'] == 60 and leg['entry_price'] == 915.0 and b.cancels == ['O1']
    assert s.trade_log[0]['qty'] == 60 and s._entered_day == '2026-12-01'


def test_buffer_grows_per_retry_and_is_capped():
    s = _s(limit_buffer_pct=0.5)
    assert [s._buffer_pct('BUY', n) for n in (0, 1, 2, 9, 20)] == [0.5, 1.0, 1.5, 2.0, 2.0]
    assert [s._buffer_pct('SELL', n) for n in (0, 1, 9, 10, 40)] == [0.5, 1.0, 5.0, 5.0, 5.0]
    assert [_s()._buffer_pct('BUY', n) for n in (0, 5)] == [0, 0]            # default 0: always exactly bid / ask
    assert bt._round_tick(939.675, up=True) == 939.7 and bt._round_tick(910.425, up=False) == 910.4
    assert bt._round_tick(1161.2, up=True) == 1161.2 and bt._round_tick(935.0, up=False) == 935.0


# ------------------------------------------------------------------ LIVE SELL
def _live_leg(s, qty=100, entry=936.0):
    leg = {'symbol': 'SENSEX26121084500CE', 'underlying': 'SENSEX', 'type': 'call', 'strike': 84500,
           'expiry': '2026-12-10', 'side': 'buy', 'direction': 'LONG', 'qty': qty, 'size': 5, 'lot_size': 20,
           'entry_price': entry, 'current_mark': entry, 'current_pnl': 0.0, 'stock_entry': 84584.4,
           'stock_mark': 84584.4, 'sector': 'SENSEX', 'sector_pchg': 0.3, 'setup': 'BTST', 'rank': 1,
           'opened_at': datetime(2026, 12, 1, 15, 16, tzinfo=IST).isoformat(), 'stopped': False}
    s.legs = [leg]
    return leg


def test_live_sell_is_a_limit_at_the_best_ask_and_replaced_at_the_current_ask_until_filled():
    s = _s(dry_run=False)
    leg = _live_leg(s)
    b = Broker(bid=915.0, ask=935.0, plan=[('none',), ('full', 936.0)])
    with b:
        assert s._exit(leg, 'next_day_0917') is False
        assert not leg['stopped'] and leg['exit_pending'] == 'next_day_0917' and leg['exit_failures'] == 1
        assert s.cumulative_pnl == 0 and b.cancels == ['O1']
        b.bid, b.ask = 913.0, 933.0                                       # the book moved down
        assert s._exit(leg, 'next_day_0917') is True
    assert [o['price'] for o in b.orders] == [935.0, 933.0]
    assert all(o['order_type'] == 'LIMIT' and o['transaction_type'] == 'SELL' for o in b.orders)
    assert leg['stopped'] and leg['exit_price'] == 936.0 and leg['exit_order_id'] == 'O2'
    assert s.cumulative_pnl == pytest.approx((936.0 - 936.0) * 100 - s.total_charges)


def test_buffer_moves_the_sell_limit_down_on_each_retry_when_configured():
    s = _s(dry_run=False, limit_buffer_pct=0.5)
    leg = _live_leg(s)
    b = Broker(bid=915.0, ask=935.0, plan=[('none',), ('none',), ('full', 930.0)])
    with b:
        for _ in range(3):
            s._exit(leg, 'next_day_0917')
    assert [o['price'] for o in b.orders] == [930.3, 925.65, 920.95] and leg['stopped']   # ask x 0.995 / 0.99 / 0.985, down to the tick


def test_live_sell_partial_books_the_sold_part_and_keeps_the_rest_open():
    s = _s(dry_run=False)
    leg = _live_leg(s)
    b = Broker(plan=[('partial', 40, 935.0), ('full', 934.0)])
    with b:
        assert s._exit(leg, 'next_day_0917') is False
        assert not leg['stopped'] and leg['qty'] == 60 and leg['exit_pending']
        first = s.cumulative_pnl
        assert first == pytest.approx((935.0 - 936.0) * 40 - s.total_charges)
        assert b.orders[0]['quantity'] == 100
        assert s._exit(leg, 'next_day_0917') is True
        assert b.orders[1]['quantity'] == 60                                 # only the remainder is sent
    assert leg['stopped'] and [t['qty'] for t in s.trade_log if t['action'] == 'SELL'] == [40, 60]
    assert s.trade_log[0]['reason'].endswith('(partial)')
    assert s.cumulative_pnl == pytest.approx((935.0 - 936.0) * 40 + (934.0 - 936.0) * 60 - s.total_charges)


def test_live_exit_never_waits_for_a_price_and_sells_even_without_ltp():
    s = _s(dry_run=False)
    _live_leg(s)
    b = Broker(plan=[('full', 935.0)])
    with b, mock.patch.object(s, '_market_open', return_value=True), \
            mock.patch('api.groww.get_spot_price', return_value=None):
        s._exit_overnight(datetime(2026, 12, 2, 9, 18, 5, tzinfo=IST))
    assert s._open_legs() == [] and b.orders[0]['transaction_type'] == 'SELL'


def test_no_book_price_means_no_order():
    s = _s(dry_run=False)
    leg = _live_leg(s)
    b = Broker(bid=None, ask=None, ltp=0.0)
    with b:
        assert s._exit(leg, 'manual_stop') is False
    assert b.orders == [] and not leg['stopped']


# ------------------------------------------------------------------ entry timing / data problems
def test_missing_data_retries_inside_window_then_gives_up():
    s = _s()
    with mock.patch('api.groww.get_spot_price', return_value=None), \
         mock.patch('api.groww.get_index_ohlc', return_value=None), \
         mock.patch.object(s, '_market_open', return_value=True):
        s._scan_and_enter(datetime(2026, 12, 1, 15, 16, tzinfo=IST))
        assert s._entered_day is None                                 # will retry
        s._scan_and_enter(datetime(2026, 12, 1, 15, 24, 30, tzinfo=IST))
        assert s._entered_day == '2026-12-01' and s._open_legs() == []


def test_market_closed_skips_the_day():
    s = _s()
    with mock.patch.object(s, '_market_open', return_value=False):
        s._scan_and_enter(datetime(2026, 12, 25, 15, 16, tzinfo=IST))
    assert s._entered_day == '2026-12-25' and s._open_legs() == []


def test_entry_window_starts_at_1515():
    s = _s()
    assert not s._entry_due(datetime(2026, 12, 1, 15, 14, 59, tzinfo=IST))     # Tuesday
    assert s._entry_due(datetime(2026, 12, 1, 15, 15, 0, tzinfo=IST))
    assert not _s()._entry_due(datetime(2026, 12, 5, 15, 16, tzinfo=IST))       # Saturday


def test_exit_not_before_0918_and_charges_match_the_backtest_formula():
    s = _s()
    leg = _live_leg(s)
    leg['opened_at'] = datetime(2026, 12, 2, 15, 16, tzinfo=IST).isoformat()
    assert not s._exit_due(datetime(2026, 12, 3, 9, 17, 30, tzinfo=IST))
    assert s._exit_due(datetime(2026, 12, 3, 9, 18, 0, tzinfo=IST))
    # backtest (backtest/sensex_btst_itm_backtest.py) 2026-12-02: buy 761.95 / sell 404.25 x100 -> charges 134.77
    assert round(s._charges(761.95 * 100, 404.25 * 100), 2) == 134.77


def test_bse_vs_nse_charges_differ_only_in_transaction_charge():
    bse, nse = _s(instrument='SENSEX'), _s(instrument='NIFTY')
    assert bse._charges(76195, 40425) < nse._charges(76195, 40425)
    assert bse._charges(0, 0) == nse._charges(0, 0) == pytest.approx(47.2)   # Rs 40 brokerage + 18% GST


# ------------------------------------------------------------------ fallback when the rule contract has not traded
def test_fallback_goes_deeper_itm_on_the_same_expiry_first():
    c, why = _pick(_s(), Broker(traded=lambda sym: '84500' not in sym))
    assert why is None and c['strike'] == 84000 and c['expiry'] == '2026-12-10' and c['fallback'] == 1
    assert c['rule_strike'] == 84500 and 'not traded' in c['why_fallback']
    c, _ = _pick(_s(), Broker(traded=lambda sym: '83500' not in sym), price=83427.08, op=84104.94)
    assert c['kind'] == 'PE' and c['strike'] == 84000 and c['fallback'] == 1


def test_fallback_then_later_expiries_and_order():
    c, _ = _pick(_s(), Broker(traded=lambda sym: sym.startswith('SENSEX261217')))
    assert c['expiry'] == '2026-12-17' and c['strike'] == 84500 and c['fallback'] == 4
    c, why = _pick(_s(), Broker(traded=lambda sym: False))
    assert c is None and 'has not traded today' in why


def test_fallback_can_be_switched_off_and_first_contract_wins_when_it_traded():
    c, why = _pick(_s(fallback=False), Broker(traded=lambda sym: '84500' not in sym))
    assert c is None and 'has not traded today' in why
    c, _ = _pick(_s(), Broker())
    assert c['fallback'] == 0 and c['strike'] == 84500 and c['why_fallback'] is None
    assert _s()._base_params['fallback'] is True and _s(fallback=False)._base_params['fallback'] is False


def test_fallback_respects_the_premium_cap_per_candidate():
    c, why = _pick(_s(max_premium=65000), Broker(ask=700.0))                 # 700 x 100 = 70,000 > cap everywhere
    assert c is None and 'premium' in why


def test_scan_enters_the_fallback_contract_and_logs_why():
    s = _s()
    _scan(s, 84584.4, 84358.28, Broker(traded=lambda sym: '84500' not in sym))
    leg = s._open_legs()[0]
    assert leg['strike'] == 84000 and s._entered_day == '2026-12-01'
    assert 'fallback' in s.trade_log[0]['reason'] and '84500' in s.trade_log[0]['reason']


# ------------------------------------------------------------------ server restart / resume
def _restart(first):
    """What the server does: the saved DB row (details + legs) -> app._build_sector_options(resume) -> restore_state."""
    import app
    saved = {}
    with mock.patch('models.update_strategy_db',
                    side_effect=lambda sid, details=None, legs=None, pnl=None, **k: saved.update(details=details, legs=legs)):
        first._sid = 'sid1'
        first._persist_state()
    details = json.loads(json.dumps(saved['details']))                         # DB round trip
    legs = json.loads(json.dumps(saved['legs']))
    s = app._build_sector_options(details, resume=True)
    s.restore_state(details=details, legs=legs)
    s._running = True
    return s


def test_restart_restores_position_and_exits_next_morning_with_a_limit_order():
    s = _s(instrument='SENSEX', dry_run=False, limit_buffer_pct=0.75)
    _scan(s, 84584.4, 84358.28, Broker(plan=[('full', 915.0)]))
    s2 = _restart(s)
    assert isinstance(s2, NseBtst) and s2.instrument == 'SENSEX' and s2._mode == 'LIVE' and s2.lots == 5
    assert s2.limit_buffer_pct == 0.75 and s2.fallback is True
    assert [l['symbol'] for l in s2._open_legs()] == [l['symbol'] for l in s._open_legs()]
    assert s2._entered_day == '2026-12-01' and s2.total_trades == 1
    b = Broker(bid=1190.0, ask=1200.0, plan=[('full', 1189.0)])
    with b, mock.patch.object(s2, '_market_open', return_value=True), \
            mock.patch('api.groww.get_spot_price', return_value=84000.0):
        s2._exit_overnight(datetime(2026, 12, 2, 9, 18, 5, tzinfo=IST))
    assert b.orders[0]['transaction_type'] == 'SELL' and b.orders[0]['price'] == 1191.0   # ask 1200 x 0.9925, to the tick
    assert s2._open_legs() == [] and s2.cumulative_pnl == pytest.approx((1189.0 - 915.0) * 100 - s2.total_charges)


def test_restart_after_0918_sells_as_soon_as_it_is_back():
    s = _s()
    _scan(s, 83427.08, 84104.94, Broker())
    s2 = _restart(s)
    assert not s2._exit_due(datetime(2026, 12, 2, 9, 10, tzinfo=IST))          # before 09:18: wait
    assert s2._exit_due(datetime(2026, 12, 2, 11, 0, tzinfo=IST))              # server was down at 09:18
    with Broker(bid=500.0, ask=510.0), mock.patch('api.groww.get_spot_price', return_value=84000.0), \
            mock.patch.object(s2, '_market_open', return_value=True):
        s2._exit_overnight(datetime(2026, 12, 2, 11, 0, tzinfo=IST))
    assert s2._open_legs() == [] and s2.trade_log[-1]['action'] == 'SELL' and s2.trade_log[-1]['price'] == 510.0


def test_restart_keeps_a_partially_sold_position_open_with_the_remaining_quantity():
    s = _s(dry_run=False)
    leg = _live_leg(s)
    with Broker(plan=[('partial', 40, 915.0)]):
        s._exit(leg, 'next_day_0917')
    s2 = _restart(s)
    assert [l['qty'] for l in s2._open_legs()] == [60] and s2.cumulative_pnl == pytest.approx(s.cumulative_pnl)


def test_restart_does_not_enter_twice_or_late():
    s = _s()
    _scan(s, 84584.4, 84358.28, Broker())                                       # entered 15:16
    s2 = _restart(s)
    assert not s2._entry_due(datetime(2026, 12, 1, 15, 20, tzinfo=IST))        # already entered today
    f2 = _restart(_s())                                                        # restart after the window, no entry yet
    assert not f2._entry_due(datetime(2026, 12, 1, 15, 40, tzinfo=IST)) and f2._entered_day == '2026-12-01'
    mid = _restart(_s())                                                       # restart inside the window: still enters
    assert mid._entry_due(datetime(2026, 12, 1, 15, 20, tzinfo=IST))
