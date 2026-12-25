"""Kilns: pressure transmitters kept apart from the temperature probes of the same name (TIRO_1, TIRO_2, BOV_EXT),
wrong error counts reset, burner in a pulsing stage with no pulse alert, drive tripping again and again alert."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap  # noqa: E402

T0 = 1_766_600_000.0


def sens(e, key, pressure=False):
    lst = e.M['kiln']['pressures'] if pressure else e.M['kiln']['probes']
    return [s for s in lst if s['key'] == key][0]


def test_temperature_ok_pressure_in_error_counts_one_error(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    t_err, p_err = sens(e, 'TIRO_1')['err'], sens(e, 'TIRO_1', True)['err']
    for i in range(20):
        t = T0 + i
        e.kiln.update(Snap(t).bit(t_err, 0).bit(p_err, 0 if i == 0 else 1).build(t))
    c = e.counters
    assert c.get('kiln:probe:TIRO_1:errors', 0) == 0 and c['kiln:probe:P.TIRO_1:errors'] == 1
    cur = e.kiln.current(Snap(T0).bit(p_err, 1).build(T0))
    pt = [p for p in cur['pressures'] if p['key'] == 'TIRO_1'][0]
    assert pt['state'] == 'error' and pt['errors_total'] == 1


def test_fix_history_resets_mixed_error_counts(tmp_path):
    from core.reclass import kiln_probe_errors_reset
    e = engine(tmp_path, 'FOUR1')
    e.counters['kiln:probe:TIRO_1:errors'] = 732675
    e.counters['kiln:probe:ICV1:errors'] = 12
    e.hist.execute('INSERT INTO kiln_stats VALUES(?,?,?,?)', (T0, 'probe:TIRO_1', 'errors', 300))
    e.hist.execute('INSERT INTO kiln_stats VALUES(?,?,?,?)', (T0, 'probe:ICV1', 'errors', 2))
    e.hist.flush()
    r = kiln_probe_errors_reset(e, apply=True)
    assert {'TIRO_1', 'TIRO_2', 'BOV_EXT'} <= set(r) and 'ICV1' not in r
    assert e.counters['kiln:probe:TIRO_1:errors'] == 0 and e.counters['kiln:probe:ICV1:errors'] == 12
    left = e.hist.db.execute("SELECT key FROM kiln_stats WHERE metric='errors'").fetchall()
    assert left == [('probe:ICV1',)]


def test_burner_pulsing_without_pulse_alert(tmp_path):
    e = engine(tmp_path, 'FOUR2')
    b = [x for x in e.M['kiln']['burners'] if x['key'] == 'ICV8'][0]
    t = T0
    for i in range(370):
        e.kiln.update(Snap(t).word(b['stage'], 3).bit(b['pulse_valve'], 0).build(t)); t += 5
    assert 'KPULSE:ICV8' in e.active
    e.kiln.update(Snap(t).word(b['stage'], 3).bit(b['pulse_valve'], 1).build(t))
    assert e.kiln.pulse_wait.get('ICV8', 0) < 10          # reset by the pulse


def test_burner_continuous_is_no_alert(tmp_path):
    e = engine(tmp_path, 'FOUR2')
    b = [x for x in e.M['kiln']['burners'] if x['key'] == 'ICV8'][0]
    t = T0
    for i in range(400):
        e.kiln.update(Snap(t).word(b['stage'], 1).bit(b['pulse_valve'], 0).build(t)); t += 5
    assert 'KPULSE:ICV8' not in e.active


def test_drive_tripping_five_times_in_24h_alert(tmp_path):
    e = engine(tmp_path, 'FOUR2')
    for i in range(5):
        e._drive_trip('VT_ICV8', T0 + i * 3600)
    assert 'DRVTRIPS:VT_ICV8' in e.active
    n = len([1 for _ in range(3) if e._drive_trip('VT_ICV8', T0 + 6 * 3600)])
    e.hist.flush()
    assert e.hist.db.execute("SELECT COUNT(*) FROM alarms WHERE key='DRVTRIPS:VT_ICV8'").fetchone()[0] == 1 and n == 0
