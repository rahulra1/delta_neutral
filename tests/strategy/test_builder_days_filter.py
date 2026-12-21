"""Strategy Builder recurring schedule: weekday + days-to-expiry entry filter.

  - no weekday selected      -> every trading day (Mon-Fri NSE/BSE, all 7 crypto)
  - days_before_expiry_entry -> enter ONLY when exactly N days to expiry (0 = expiry day);
                                trading days for NSE/BSE, calendar days for crypto
  - blank days_before_expiry -> no expiry filter, only the weekdays apply
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest  # noqa: E402

from strategy.builder_scheduler import BuilderScheduler  # noqa: E402


def make(days=None, dte=None, asset='NIFTY'):
    execu = {'days_before_expiry_entry': '' if dte is None else dte}
    if days is not None:
        execu['days'] = days
    return BuilderScheduler(config={'execution': execu, 'legs': []}, asset=asset)


def test_no_days_selected_means_every_trading_day():
    assert make(days=[]).days == [0, 1, 2, 3, 4]
    assert make(days=[]).days_all
    assert make(days=[], asset='BTC').days == list(range(7))


def test_selected_days_kept():
    s = make(days=[1, 3])
    assert s.days == [1, 3] and not s.days_all


def test_blank_dte_is_no_filter():
    assert make(days=[1]).days_before_entry is None


def test_trading_day_count_nse():
    s = make()
    # expiry Tue 2026-12-22
    assert s._days_to_expiry('22-12-2026', today=date(2026, 12, 22)) == 0
    assert s._days_to_expiry('22-12-2026', today=date(2026, 12, 21)) == 1   # Mon
    assert s._days_to_expiry('22-12-2026', today=date(2026, 12, 18)) == 2   # Fri (weekend skipped)
    # expiry Mon 2026-12-28: 1 trading day before = Fri 25th
    assert s._days_to_expiry('28-12-2026', today=date(2026, 12, 25)) == 1


def test_calendar_day_count_crypto():
    s = make(asset='BTC')
    assert s._days_to_expiry('28-12-2026', today=date(2026, 12, 25)) == 3


@pytest.mark.parametrize('dte_today,need,enters', [(0, 0, True), (1, 0, False), (2, 1, False), (1, 1, True)])
def test_entry_gate_is_exact(monkeypatch, dte_today, need, enters):
    """The gate passes only on the exact day; a passing gate reaches the chain fetch."""
    import api.chain as chain
    s = make(days=[], dte=need, asset='BTC')
    msgs = []
    s._print = msgs.append
    monkeypatch.setattr(chain, 'get_expiries', lambda asset: ['22-12-2026'])
    monkeypatch.setattr(chain, 'get_option_chain_full', lambda e, a: (None, None, None))
    monkeypatch.setattr(s, '_days_to_expiry', lambda e, today=None: dte_today)
    s._run_one_entry()
    reached_chain = any('Chain fetch failed' in m for m in msgs)
    assert reached_chain == enters, msgs
