"""Per-leg SL / TP for the Strategy Builder.

A leg with its own sl_pct / tp_pct is closed on its own when hit; legs without one are only
covered by the overall trade TP/SL. The overall TP/SL keeps running on the whole trade
(P&L already booked by closed legs + open legs). Square-off must only close legs still open.
"""
from unittest.mock import patch

import pytest

from strategy.builder_common import leg_limits, has_leg_limits
from strategy.builder_scheduler import BuilderScheduler
from strategy.monitor import StrategyMonitor

CV = 0.001
SELL_CE = {'product_id': 1, 'symbol': 'C-BTC-90000-301026', 'type': 'CE', 'strike': 90000,
           'side': 'sell', 'size': 10, 'entry_price': 100.0, 'sl_pct': 50.0, 'tp_pct': None}
SELL_PE = {'product_id': 2, 'symbol': 'P-BTC-70000-301026', 'type': 'PE', 'strike': 70000,
           'side': 'sell', 'size': 10, 'entry_price': 100.0, 'sl_pct': None, 'tp_pct': None}


def test_leg_limits_blank_means_not_defined():
    assert leg_limits({'sl_pct': '', 'tp_pct': None}) == {'sl_pct': None, 'tp_pct': None}
    assert leg_limits({}) == {'sl_pct': None, 'tp_pct': None}
    assert leg_limits({'sl_pct': 0, 'tp_pct': -5}) == {'sl_pct': None, 'tp_pct': None}
    assert leg_limits({'sl_pct': '40', 'tp_pct': 80}) == {'sl_pct': 40.0, 'tp_pct': 80.0}
    assert not has_leg_limits([SELL_PE]) and has_leg_limits([SELL_CE, SELL_PE])


def _monitor(marks, max_profit=1e12, max_loss=1e12, **kw):
    """Run exactly one monitor tick against fixed marks; orders recorded, not sent."""
    orders = []
    mon = StrategyMonitor(legs=[dict(SELL_CE), dict(SELL_PE)], max_profit=max_profit,
                          max_loss=max_loss, asset='BTC', lot_size=CV, interval=0, **kw)
    mon.running = True
    ticks = {'n': 0}

    def fake_sleep(_):
        ticks['n'] += 1
        if ticks['n'] > 1:
            mon.running = False
    with patch('strategy.monitor.time.sleep', fake_sleep), \
         patch('strategy.monitor.get_current_price', lambda pid, a: {'mark_price': marks[pid]}), \
         patch('strategy.monitor.place_order', lambda *a: orders.append(a) or {'id': 1}):
        mon._monitor_loop()
    return mon, orders


def test_leg_with_sl_closes_alone_and_other_leg_stays():
    closed = []
    # CE sold @100 now 160: +60% against -> its 50% SL hits. PE has no own SL.
    mon, orders = _monitor({1: 160.0, 2: 40.0},
                           on_leg_closed=lambda m, leg, r, p: closed.append((leg['symbol'], r, p)))
    assert orders == [(1, 'C-BTC-90000-301026', 10, 'buy')]
    assert [l['product_id'] for l in mon.legs] == [2]
    assert closed == [('C-BTC-90000-301026', 'leg_sl', pytest.approx(-0.6))]
    # overall P&L = booked CE loss + open PE gain
    assert mon.realized_pnl == pytest.approx(-0.6)
    assert mon.current_pnl == pytest.approx(-0.6 + 0.6)


def test_leg_without_limit_is_not_closed_individually():
    # PE moved +200% against, but it has no own SL; overall SL disabled -> nothing closes.
    mon, orders = _monitor({1: 100.0, 2: 300.0})
    assert orders == [] and len(mon.legs) == 2


def test_overall_sl_still_closes_whole_trade():
    # Neither leg hits its own limit, but the overall SL of $1 is hit -> close all.
    mon, orders = _monitor({1: 140.0, 2: 170.0}, max_loss=1.0)
    assert mon.exit_reason == 'max_loss'
    assert sorted(o[0] for o in orders) == [1, 2]


def test_overall_tp_counts_booked_leg_pnl():
    # CE stops out (-0.6 booked); PE profit 0.9 -> total 0.3 >= TP 0.25 -> close remaining PE only.
    mon, orders = _monitor({1: 160.0, 2: 10.0}, max_profit=0.25)
    assert mon.exit_reason == 'max_profit'
    assert orders == [(1, 'C-BTC-90000-301026', 10, 'buy'), (2, 'P-BTC-70000-301026', 10, 'buy')]


# ── recurring scheduler ────────────────────────────────────────────────────────

def _sched():
    s = BuilderScheduler(config={'legs': [], 'execution': {'square_off': '15:15'},
                                 'risk': {'target_pct': 50, 'sl_pct': 100}}, asset='BTC')
    s._sid, s._user_id, s._running, s._cv = 'abc', 7, True, CV
    return s


@pytest.fixture
def no_db():
    with patch('models.update_strategy_db'), patch('api.position_tracker.position_tracker'):
        yield


def test_scheduler_leg_close_updates_position(no_db):
    s = _sched()
    legs = [dict(SELL_CE), dict(SELL_PE)]
    s._open_positions = [{'entry_id': 1, 'expiry': '30-10-2026', 'legs': legs,
                          'max_profit': 0.1, 'max_loss': 0.2, 'realized_pnl': 0.0}]
    s._on_leg_closed(1, legs[0], 'leg_sl', -0.6)
    pos = s._open_positions[0]
    assert [l['product_id'] for l in pos['legs']] == [2]
    assert pos['realized_pnl'] == pytest.approx(-0.6)
    with patch.object(s, '_mark', return_value=100.0):
        st = s.status()
    assert st['running_pnl'] == pytest.approx(-0.6)
    assert st['closed_legs'][0]['reason'] == 'leg_sl'


def test_square_off_closes_only_open_legs_and_books_total(no_db):
    s = _sched()
    legs = [dict(SELL_PE)]                                   # CE already closed on its own SL
    s._open_positions = [{'entry_id': 1, 'expiry': '30-10-2026', 'legs': legs,
                          'realized_pnl': -0.6}]
    orders = []
    from datetime import datetime, timedelta
    past = datetime.now() - timedelta(minutes=1)
    with patch.object(s, '_resolve_exit_target', return_value=(past.astimezone(), 'test')), \
         patch('strategy.builder_scheduler.time.sleep'), \
         patch.object(s, '_mark', return_value=40.0), \
         patch('api.orders.place_order', lambda *a: orders.append(a)):
        s._expiry_exit_watch(1, [dict(SELL_CE), dict(SELL_PE)], '30-10-2026', None)
    assert orders == [(2, 'P-BTC-70000-301026', 10, 'buy')]   # CE NOT closed again
    assert s.cumulative_pnl == pytest.approx(-0.6 + 0.6)
    assert s._open_positions == []


def test_rearm_uses_frozen_targets_and_realized(no_db):
    s = _sched()
    pos = {'entry_id': 1, 'expiry': '30-10-2026', 'legs': [dict(SELL_PE)],
           'max_profit': 0.5, 'max_loss': 1.0, 'realized_pnl': -0.6}
    with patch.object(StrategyMonitor, 'start'), patch('threading.Thread'), \
         patch.object(s, '_contract_value', return_value=CV):
        s._rearm_position(pos)
    mon = s._monitors[-1]
    assert (mon.max_profit, mon.max_loss, mon.realized_pnl) == (0.5, 1.0, -0.6)


def test_recurring_groww_chain_called_with_symbol_then_expiry(monkeypatch):
    """Regression: the scheduler called get_groww_chain(expiry, symbol) (Delta order) ->
    'Invalid expiry format: BANKNIFTY' and every recurring NSE entry was skipped."""
    import api.groww as gw
    calls = []
    s = BuilderScheduler(config={'legs': [], 'expiry': 'weekly'}, asset='BANKNIFTY')
    s._broker = 'groww'
    s._print = lambda *_: None
    monkeypatch.setattr(gw, 'get_groww_expiries', lambda a: ['25-01-2027'])
    monkeypatch.setattr(gw, 'get_groww_chain', lambda *a: calls.append(a) or (None, None, None))
    s._run_one_entry()
    assert calls == [('BANKNIFTY', '25-01-2027')]
