"""End-to-end check of the Option Chain terminal monitor + DB persistence.

Runs /api/place-legs against a throw-away SQLite file (ALGOX_DB_PATH), with orders and prices mocked:
  place-legs -> DB row -> per-leg SL closes one leg -> DB updated -> simulated restart resumes the
  remaining legs with their limits and realized P&L -> per-leg override fires -> trade completes in DB.

Run:  python tests/strategy/test_option_chain_monitor_persistence.py   (exits 1 on any failure)
"""
import json
import os
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
DB = os.path.join(tempfile.mkdtemp(), 'algox_test.db')
os.environ['ALGOX_DB_PATH'] = DB


def main():
    import models
    models.init_db()
    import app as A
    A._db_resumed = True                      # no automatic resume / samplers on the first request
    import strategy.monitor as M
    import api.orders

    real_sleep = time.sleep
    M.time = type('T', (), {'sleep': staticmethod(lambda x: real_sleep(0.05)), 'time': time.time})
    orders = []
    api.orders.place_order = M.place_order = \
        lambda pid, sym, size, side, **k: orders.append((sym, side, size)) or {'id': 1}
    marks = {1: 100.0, 2: 50.0, 3: 20.0}
    M.get_current_price = lambda pid, asset: {'mark_price': marks[int(pid)]}
    A.deduct_credits = lambda *a, **k: (True, 0)

    con = sqlite3.connect(DB)
    con.execute("INSERT INTO users (id, username, password_hash) VALUES (1,'t','x')")
    con.execute("INSERT INTO profiles (id,user_id,name,api_key,api_secret,broker) "
                "VALUES (1,1,'p','k','s','delta_exchange')")
    con.commit()
    con.close()

    c = A.app.test_client()
    H = {'Authorization': 'Bearer ' + A._make_token(1)}
    bad = []

    def check(name, cond):
        print(('PASS ' if cond else 'FAIL ') + name)
        if not cond:
            bad.append(name)

    def db():
        k = sqlite3.connect(DB)
        k.row_factory = sqlite3.Row
        rows = [dict(x) for x in k.execute('select * from live_strategies').fetchall()]
        k.close()
        return rows

    body = {'asset': 'BTC', 'profile_id': 1, 'max_profit': 0, 'max_loss': 0,
            'risk': {'mode': 'pct', 'target_pct': 50, 'sl_pct': 100, 'leg_sl_pct': 50, 'leg_tp_pct': 0},
            'legs': [{'product_id': 1, 'symbol': 'C-A', 'size': 10, 'side': 'sell', 'type': 'call', 'strike': 1, 'mark': 100.0},
                     {'product_id': 2, 'symbol': 'P-B', 'size': 10, 'side': 'buy', 'type': 'put', 'strike': 2, 'mark': 50.0, 'sl_pct': 20},
                     {'product_id': 3, 'symbol': 'P-C', 'size': 10, 'side': 'sell', 'type': 'put', 'strike': 3, 'mark': 20.0}]}
    r = c.post('/api/place-legs', json=body, headers=H)
    sid = (r.get_json() or {}).get('monitor_id')
    check('place-legs ok and monitor started', r.status_code == 200 and bool(sid))
    net = (100 + 20 - 50) * 10 * 0.001                       # BTC contract value 0.001

    rows = db()
    check('one live_strategies row, running', len(rows) == 1 and rows[0]['status'] == 'running')
    det = json.loads(rows[0]['details'])
    check('trade TP/SL derived from % of net premium and saved',
          abs(det['max_profit'] - net * 0.5) < 1e-9 and abs(det['max_loss'] - net) < 1e-9)
    check('risk settings saved', det['risk'] == {'mode': 'pct', 'target_pct': 50.0, 'sl_pct': 100.0}
          and det['leg_sl_pct'] == 50)
    legs_db = json.loads(rows[0]['legs'])
    check('3 legs saved with per-leg override', len(legs_db) == 3 and legs_db[1]['sl_pct'] == 20)
    st = c.get(f'/api/monitor/{sid}', headers=H).get_json()
    check('/api/monitor reports limits', st.get('running') and st['leg_sl_pct'] == 50)

    orders.clear()                                           # drop the 3 entry orders
    marks[3] = 32.0                                          # sell leg +60% against it -> default 50% SL
    real_sleep(0.6)
    check('only the SL leg was closed', orders == [('P-C', 'buy', 10)])
    row = db()[0]
    det = json.loads(row['details'])
    check('closed leg removed from saved legs', [l['symbol'] for l in json.loads(row['legs'])] == ['C-A', 'P-B'])
    check('realized pnl + closed leg saved',
          abs(det['realized_pnl'] + 0.12) < 1e-9 and det['closed_legs'][0]['reason'] == 'leg_sl')
    check('pnl column updated, status still running', abs(row['pnl'] + 0.12) < 1e-6 and row['status'] == 'running')

    # ---- simulated backend restart ----
    A.active_monitors[sid]['monitor'].running = False
    real_sleep(0.3)
    A.active_monitors.clear()
    A.all_tracked.clear()
    orders.clear()
    A._resume_db_strategies()
    real_sleep(0.4)
    m = (A.active_monitors.get(sid) or {}).get('monitor')
    check('monitor resumed after restart', m is not None)
    if m:
        check('resumed with only the open legs', [l['symbol'] for l in m.legs] == ['C-A', 'P-B'])
        check('resumed realized pnl', abs(m.realized_pnl + 0.12) < 1e-9 and abs(m.current_pnl + 0.12) < 1e-6)
        check('resumed leg limits + per-leg override', m.leg_sl_pct == 50 and m.legs[1].get('sl_pct') == 20)
        check('resumed trade TP/SL', abs(m.max_loss - net) < 1e-9 and abs(m.max_profit - net * 0.5) < 1e-9)
        check('closed leg not re-ordered on resume', orders == [])
        marks[2] = 39.0                                      # buy leg -22% -> its own 20% SL
        real_sleep(0.6)
        check('per-leg override closes P-B', orders == [('P-B', 'sell', 10)])
        marks[1] = 20.0                                      # sell leg +80 pts in favour -> trade TP (0.35) hit
        real_sleep(0.6)
        row = db()[0]
        check('trade completed in DB', row['status'] == 'completed' and m.exit_reason == 'max_profit')
        check('final pnl saved', abs(row['pnl'] - m.current_pnl) < 1e-6)
        print('final:', row['status'], row['pnl'], m.exit_reason, orders)
    print('FAILED: %s' % bad if bad else 'ALL OK')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
