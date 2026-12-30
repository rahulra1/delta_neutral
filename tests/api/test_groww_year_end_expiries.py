"""Regression: in the last days of a year get_groww_expiries() returned [] .

On 23 Dec 2026 only one NIFTY expiry (29 Dec) is left in 2026, so the code asked Groww for next
year's expiries. Groww answers "Year cannot be in the future", the exception escaped and the whole
call returned [] -> recurring Strategy Builder runs logged "Could not resolve expiry" and entered
nothing. Next-year dates are now best effort (get_expiries, else a contracts probe).
"""
from datetime import datetime
from unittest.mock import patch

import pytest

from api import groww as G

IST = G.IST


class FakeClient:
    """Groww SDK stand-in: 2026 expiries only, 2027 rejected, contracts exist for 2027 Tuesdays."""
    def __init__(self, contracts_for, reject_year=True, fail_contracts=False):
        self.contracts_for = set(contracts_for)
        self.reject_year = reject_year
        self.fail_contracts = fail_contracts
        self.contract_calls = []

    def get_expiries(self, exchange, underlying_symbol, year, month=None):
        if year > 2026:
            if self.reject_year:
                raise Exception('Year cannot be in the future')
            return {'expiries': ['2027-01-05', '2027-01-12']}
        return {'expiries': ['2026-12-08', '2026-12-15', '2026-12-22', '2026-12-29']}

    def get_contracts(self, exchange, underlying_symbol, expiry_date):
        self.contract_calls.append(expiry_date)
        if self.fail_contracts:
            raise Exception('Rate limit has breached for your request')
        return {'contracts': ['x'] if expiry_date in self.contracts_for else []}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    G._next_year_cache.clear()
    monkeypatch.setattr(G.time, 'sleep', lambda s: None)


def run(client, today=datetime(2026, 12, 23, 9, 30, tzinfo=IST)):
    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return today
    with patch.object(G, '_get_client', return_value=client), patch.object(G, 'datetime', FakeDT):
        return G.get_groww_expiries('NIFTY')


def test_year_end_keeps_this_year_and_finds_next_year():
    c = FakeClient({'2027-01-05', '2027-01-12', '2027-01-19', '2027-01-26', '2027-02-02'})
    out = run(c)
    assert out[:2] == ['29-12-2026', '05-01-2027']
    assert '26-01-2027' in out                           # needed to resolve the January monthly


def test_works_when_groww_allows_next_year():
    out = run(FakeClient(set(), reject_year=False))
    assert out == ['29-12-2026', '05-01-2027', '12-01-2027']


def test_holiday_shift_uses_previous_day():
    # 12 Jan has no contracts, the series moved to Monday 11 Jan
    out = run(FakeClient({'2027-01-05', '2027-01-11'}))
    assert '11-01-2027' in out and '12-01-2027' not in out


def test_probe_failure_still_returns_this_years_expiries():
    c = FakeClient(set(), fail_contracts=True)
    assert run(c) == ['29-12-2026']                       # before the fix: []
    assert len(c.contract_calls) == 2                     # one retry, then stops
    assert run(c) == ['29-12-2026'] and len(c.contract_calls) == 2   # 1-min negative cache


def test_probe_is_cached_and_bounded():
    c = FakeClient(set())
    run(c)
    n = len(c.contract_calls)
    assert n <= 10
    run(c)
    assert len(c.contract_calls) == n                     # second call served from the 30 min cache


def test_mid_year_unchanged():
    c = FakeClient(set())
    class C2(FakeClient):
        def get_expiries(self, exchange, underlying_symbol, year, month=None):
            return {'expiries': ['2026-06-02', '2026-06-09', '2026-06-16']}
    out = run(C2(set()), today=datetime(2026, 6, 1, 9, 30, tzinfo=IST))
    assert out == ['02-06-2026', '09-06-2026', '16-06-2026'] and not c.contract_calls


def test_after_last_expiry_of_year_still_finds_next_year():
    """30 Dec: the last 2026 expiry (29 Dec) is past, so no future 2026 date is left.
    Before the fix the probe had no anchor and returned [] (Jan 5 never showed)."""
    c = FakeClient({'2027-01-05', '2027-01-12', '2027-01-19', '2027-01-25', '2027-02-02'})
    out = run(c, today=datetime(2026, 12, 30, 9, 30, tzinfo=IST))
    assert out[0] == '05-01-2027'
    assert '25-01-2027' in out                           # Republic Day shift, Jan monthly


def test_monthly_only_index_after_last_expiry_of_year():
    """BANKNIFTY has monthly expiries only: on 30 Dec the January monthly must be found."""
    class Monthly(FakeClient):
        def get_expiries(self, exchange, underlying_symbol, year, month=None):
            if year > 2026:
                raise Exception('Year cannot be in the future')
            return {'expiries': ['2026-10-27', '2026-11-24', '2026-12-29']}
    out = run(Monthly({'2027-01-25'}), today=datetime(2026, 12, 30, 9, 30, tzinfo=IST))
    assert out == ['25-01-2027']
