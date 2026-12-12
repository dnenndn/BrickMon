"""B2 Mouleuse / malaxeur: motor loads and currents are recorded and can be plotted by their PLC address
(the Courbes page used to find only trend keys), and any other analog address added on the Courbes page is recorded."""
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, Snap, T0  # noqa: E402
from test_web_speed import client  # noqa: E402
from core import addr as A  # noqa: E402


def real(s, ad, v):
    a = A.parse(ad)
    s._b(a)[a.byte:a.byte + 4] = struct.pack('>f', v)
    return s


def test_loads_are_trend_points(tmp_path):
    e = engine(tmp_path, 'B2/mouleuse')
    tp = {v[0]: k for k, v in e.M['trend_points'].items()}
    for ad in ('DB21.DBD132', 'DB22.DBD132', 'DB30.DBD40', 'DB30.DBD0'):
        assert ad in tp


def test_curves_find_a_trend_point_by_its_address(tmp_path):
    e = engine(tmp_path, 'B2/mouleuse')
    s = Snap(T0)
    real(s, 'DB22.DBD132', 87.5)
    e._trends(s.build(T0))
    e.hist.flush()
    j = client(e).get(f'/api/trend?tags=DB22.DBD132&from={T0 - 10}&to={T0 + 10}').get_json()
    assert j['DB22.DBD132'] and j['DB22.DBD132'][0][1] == 87.5


def test_unknown_analog_address_is_recorded_after_it_is_asked(tmp_path):
    e = engine(tmp_path, 'B2/mouleuse')
    c = client(e)
    j = c.get(f'/api/trend?tags=DB23.DBD14&from={T0 - 10}&to={T0 + 10}').get_json()
    assert j['DB23.DBD14'] == []
    assert 'DB23.DBD14' in e.user_trends and e.user_trends['DB23.DBD14'] == 'real'   # REAL in the DB declaration
    assert '23' in e.db_ranges['fast'] or '23' in e.db_ranges['slow']
    s = Snap(T0 + 20)
    real(s, 'DB23.DBD14', 12.25)
    e._trends(s.build(T0 + 20))
    e.hist.flush()
    j = c.get(f'/api/trend?tags=DB23.DBD14&from={T0}&to={T0 + 30}').get_json()
    assert j['DB23.DBD14'][0][1] == 12.25


def test_overview_lists_the_key_values(tmp_path):
    e = engine(tmp_path, 'B2/mouleuse')
    s = Snap(T0)
    real(s, 'DB21.DBD132', 150.0)
    e.snap = s.build(T0)
    e._trends(e.snap)
    kv = client(e).get('/api/overview').get_json()['key_values']
    d = {x['addr']: x for x in kv}
    assert d['DB21.DBD132']['value'] == 150.0 and d['DB21.DBD132']['key']
