"""Smaller databases: trend deadband, downsampling of old trends, space given back to the disk, small diagnostic export."""
import io
import os
import sqlite3
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from core.historian import Historian, trend_should_store  # noqa: E402


def test_noise_is_not_stored_but_real_changes_and_a_heartbeat_are():
    rule = dict(band=None, rel=0.005, abs_=0.1, min_s=5, max_s=300)
    last = (0.0, 500.0)
    assert not trend_should_store(last, 1.0, 500.4, **rule)          # 0.4 < 0.5 % of 500 = 2.5
    assert not trend_should_store(last, 2.0, 504.0, **rule)          # real change, but < 5 s after the last point
    assert trend_should_store(last, 6.0, 504.0, **rule)
    assert trend_should_store(last, 1.0, 540.0, **rule)              # a big step (> 5 bands) is stored at once
    assert trend_should_store(last, 301.0, 500.0, **rule)            # heartbeat
    assert trend_should_store(None, 0.0, 1.0, **rule)
    exact = dict(rule, band=0)                                       # deadband 0 (counters): every change at once
    assert trend_should_store((0.0, 41.0), 1.0, 42.0, **exact) and not trend_should_store((0.0, 41.0), 1.0, 41.0, **exact)


def test_new_database_gives_space_back(tmp_path):
    h = Historian(tmp_path / 'a.db')
    assert h.db.execute('PRAGMA auto_vacuum').fetchone()[0] == 2     # incremental


def test_old_trend_is_thinned_to_one_point_per_minute(tmp_path):
    h = Historian(tmp_path / 'a.db')
    now = time.time()
    old = now - 20 * 86400
    rows = [(old + i, 1, float(i)) for i in range(600)] + [(now - 60 + i, 1, float(i)) for i in range(60)]
    h.db.executemany('INSERT INTO trend VALUES(?,?,?)', rows)
    h.db.commit()
    h.purge(60, 365, thin_after_days=7)
    n_old = h.db.execute('SELECT COUNT(*) FROM trend WHERE ts < ?', (now - 86400,)).fetchone()[0]
    n_new = h.db.execute('SELECT COUNT(*) FROM trend WHERE ts >= ?', (now - 86400,)).fetchone()[0]
    assert 10 <= n_old <= 11 and n_new == 60


def test_compact_tool_shrinks_an_old_database(tmp_path):
    from core.compact import compact
    p = tmp_path / 'old.db'
    c = sqlite3.connect(p)
    c.execute('CREATE TABLE trend(ts REAL, tag INTEGER, v REAL)')
    c.executemany('INSERT INTO trend VALUES(?,?,?)', [(i, 1, i * 1.5) for i in range(200000)])
    c.commit()
    c.execute('DELETE FROM trend WHERE ts > 1000')
    c.commit()
    c.close()
    before = os.path.getsize(p)
    r = compact(p)
    assert os.path.getsize(p) < before / 5 and r['auto_vacuum'] == 2


def test_diagnostic_export_is_small_and_has_the_production_signals(tmp_path):
    from test_dryer import engine
    from web.server import create_app
    e = engine(tmp_path, 'B2/dechargeur')
    now = time.time()
    e.hist.event(now - 100, 'M6.2', 1)
    e.hist.event(now - 90, 'M6.2', 0)
    e.hist.event(now - 80, 'Q2.1', 1)
    e.hist.event(now - 70, 'I0.0', 1)                                # not production related
    e.hist.execute('INSERT INTO production VALUES(?,?,?,?,?,?)', (now - 90, 'wagon', 'pillars', 1, '', None))
    e.hist.flush()
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'B2_DECH', 'name': 'B2', 'notifier': e.notifier}
    r = create_app(ctx).test_client().get('/api/diag/export?days=2')
    assert r.status_code == 200 and r.mimetype == 'application/zip'
    z = zipfile.ZipFile(io.BytesIO(r.data))
    names = set(z.namelist())
    assert {'production.csv', 'events.csv', 'counters.csv', 'pillars.csv', 'about.txt'} <= names
    ev = z.read('events.csv').decode()
    assert 'M6.2' in ev and 'Q2.1' in ev and 'I0.0' not in ev


def test_a_flashing_lamp_is_not_logged_once_detected(tmp_path):
    from test_dryer import engine, Snap, T0
    e = engine(tmp_path, 'B3/dechargeur')
    e.cfg.setdefault('logging', {})
    s = Snap(T0).bit('Q0.0', 0)
    prev = s.build(T0)
    e.toggle_window = T0
    for i in range(1, 2 * 60 * 3):                       # 3 minutes, 500 ms poll, lamp flashing at 1 Hz
        s.bit('Q0.0', (i // 1) % 2)
        cur = s.build(T0 + i * 0.5)
        e._log_changes(prev, cur)
        prev = cur
    e.hist.flush()
    n = e.hist.db.execute("SELECT COUNT(*) FROM events e JOIN tags t ON t.id=e.tag WHERE t.addr='Q0.0'").fetchone()[0]
    assert n < 150                                       # only the first minute, then suppressed


def test_compact_drops_flashing_bits_already_in_the_log(tmp_path):
    from core.compact import drop_flashing
    h = Historian(tmp_path / 'a.db')
    t0 = time.time() - 7200
    for i in range(7200):                                # 1 change per second for 2 h = 60 per minute
        h.event(t0 + i, 'Q0.0', i % 2)
    for i in range(20):
        h.event(t0 + i * 300, 'I1.0', i % 2)
    h.flush()
    r = drop_flashing(h.path, per_min=30)
    c = sqlite3.connect(h.path)
    left = dict(c.execute('SELECT t.addr, COUNT(*) FROM events e JOIN tags t ON t.id=e.tag GROUP BY t.addr').fetchall())
    assert left.get('Q0.0', 0) == 0 and left['I1.0'] == 20 and r['dropped'] == ['Q0.0']


def test_storage_top_signals(tmp_path):
    from test_dryer import engine
    from web.server import create_app
    e = engine(tmp_path, 'B3/dechargeur')
    now = time.time()
    for i in range(50):
        e.hist.event(now - 100 + i, 'Q0.0', i % 2)
    e.hist.event(now - 10, 'I1.0', 1)
    e.hist.flush()
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'B3_DECH', 'name': 'B3', 'notifier': e.notifier}
    j = create_app(ctx).test_client().get('/api/db/top?hours=24').get_json()
    assert j['events'][0]['addr'] == 'Q0.0' and j['events'][0]['rows'] == 50


def test_compact_reports_a_locked_file_and_goes_on(tmp_path, capsys):
    from core import compact as C
    a, b = tmp_path / 'a.db', tmp_path / 'b.db'
    for p in (a, b):
        c = sqlite3.connect(p)
        c.execute('CREATE TABLE t(x)')
        c.commit()
        c.close()
    hold = sqlite3.connect(a)
    hold.execute('BEGIN EXCLUSIVE')                     # BrickMon still running on a.db
    rc = C.main([str(a), str(b)], wait_s=0.2)
    out = capsys.readouterr().out
    hold.rollback()
    assert rc == 1 and 'still in use' in out and "'file': '" + str(b) in out
