"""COSMEC database growing: see what fills it (System page) and keep chatty bits out of the event log."""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine  # noqa: E402
from test_web_speed import client  # noqa: E402


def test_event_skip_ranges(tmp_path):
    e = engine(tmp_path, 'COSMEC')
    e.cfg['logging'] = {'event_skip': ['M200-M299', 'I3.0', 'DB190', 'Q5']}
    e._skip_rules = None
    assert e.skip_event('M250.3') and e.skip_event('M200.0') and e.skip_event('M299.7')
    assert not e.skip_event('M300.0') and not e.skip_event('M199.7')
    assert e.skip_event('I3.0') and not e.skip_event('I3.1')
    assert e.skip_event('DB190.DBX0.1') and not e.skip_event('DB197.DBX0.1')
    assert e.skip_event('Q5.4') and not e.skip_event('Q50.4')


def test_skipped_bits_are_not_written(tmp_path):
    from test_dryer import Snap
    e = engine(tmp_path, 'COSMEC')
    e.cfg['logging'] = {'event_skip': ['M400-M499']}
    e._skip_rules = None
    t = time.time()
    a = Snap(t).bit('M450.1', 0).bit('M50.1', 0).build(t)
    b = Snap(t + 1).bit('M450.1', 1).bit('M50.1', 1).build(t + 1)
    e._log_changes(a, b)
    e.hist.flush()
    tags = [r[0] for r in e.hist.db.execute('SELECT t.addr FROM events e JOIN tags t ON t.id=e.tag')]
    assert 'M50.1' in tags and 'M450.1' not in tags
    assert any(x[1] == 'M450.1' for x in e.event_ring)          # still in the flight recorder


def test_db_size_api_lists_top_event_tags(tmp_path):
    e = engine(tmp_path, 'COSMEC')
    now = time.time()
    for i in range(50):
        e.hist.event(now - i, 'M100.0', i % 2)
    for i in range(5):
        e.hist.event(now - i, 'I3.0', i % 2)
    e.hist.flush()
    j = client(e).get('/api/diag/dbsize').get_json()
    assert j['mb'] >= 0 and 'events' in j['tables']
    top = j['top']
    assert top[0]['addr'] == 'M100.0' and top[0]['per_day'] == 50 and top[1]['addr'] == 'I3.0'
    assert top[0]['name']                                       # symbol name from the model
    assert j['events_per_day'] == 55
