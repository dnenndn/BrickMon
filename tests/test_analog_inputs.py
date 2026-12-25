"""Analog input words (IW/ID tags, dryer probe raw inputs, drive speed/current words) are numbers, not sensors:
their bits are not written to the event log and not counted as sensor actuations. Dryer probe reading errors
raise an alert when they repeat."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap, T0  # noqa: E402


def test_dryer_analog_bytes_found(tmp_path):
    e = engine(tmp_path, 'DRY_B2')
    assert {100, 101, 126, 127, 148, 149, 150, 151} <= e.analog_in
    assert 8 not in e.analog_in and 2 not in e.analog_in          # gas meter pulses, burner status bits


def test_byte_with_a_used_bool_tag_is_not_analog(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    e.model.base.setdefault('xref_read', {})['I102.2'] = [{'block': 'FC1', 'net': 1}]
    assert 102 not in e._analog_in_bytes()


def test_drive_speed_words_analog_status_word_not(tmp_path):
    e = engine(tmp_path, 'B2/dechargeur')
    assert {310, 311, 315} <= e.analog_in and not ({308, 309} & e.analog_in)
    assert 1 not in e.analog_in


def test_analog_bits_not_logged_nor_counted(tmp_path):
    e = engine(tmp_path, 'DRY_B2')
    a = Snap(T0).bit('I101.0', 0).bit('I8.2', 0).build(T0)
    b = Snap(T0 + 1).bit('I101.0', 1).bit('I8.2', 1).build(T0 + 1)
    e._log_changes(a, b)
    e._maintenance(b, a)
    e.hist.flush()
    tags = [r[0] for r in e.hist.db.execute('SELECT t.addr FROM events e JOIN tags t ON t.id=e.tag')]
    assert 'I8.2' in tags and 'I101.0' not in tags
    assert e.counters.get('in:I8.2:ops') == 1 and not e.counters.get('in:I101.0:ops')


def test_repeated_probe_errors_raise_one_alert(tmp_path):
    e = engine(tmp_path, 'DRY_B2')
    p = [s for s in e.dryer.sensors() if s['key'] == 'P1'][0]
    t = T0
    e.dryer.update(Snap(t).bit(p['err'], 0).build(t)); t += 30
    for i in range(20):
        e.dryer.update(Snap(t).bit(p['err'], 1).build(t)); t += 30
        e.dryer.update(Snap(t).bit(p['err'], 0).build(t)); t += 30
    keys = [k for k in e.active if k.startswith('DRYERR')]
    assert keys == ['DRYERR:P1']
    n = e.hist.db.execute("SELECT COUNT(*) FROM alarms WHERE key='DRYERR:P1'").fetchone()[0]
    for i in range(5):
        e.dryer.update(Snap(t).bit(p['err'], 1).build(t)); t += 30
        e.dryer.update(Snap(t).bit(p['err'], 0).build(t)); t += 30
    e.hist.flush()
    assert e.hist.db.execute("SELECT COUNT(*) FROM alarms WHERE key='DRYERR:P1'").fetchone()[0] == max(n, 1)
