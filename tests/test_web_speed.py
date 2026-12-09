"""The Production page asks /api/report: it must not build the breakdown explanations (only the printed / sent reports
use them – 600 kB for one day on B3, and explaining old stops holds the database lock the PLC polling needs)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_dryer import engine, T0  # noqa: E402


def client(e):
    from web.server import create_app
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': e.cfg['id'], 'name': 'x', 'notifier': e.notifier}
    return create_app(ctx).test_client()


def test_report_api_skips_breakdown_explanations(tmp_path, monkeypatch):
    e = engine(tmp_path, 'B3/dechargeur')
    for i in range(5):
        e.hist.execute('INSERT INTO stops(grp, start, end, kind, cause_key, cause_text) VALUES(?,?,?,?,?,?)',
                       (1, T0 + i * 600, T0 + i * 600 + 120, 'fault', 'X', 'test stop'))
    e.hist.flush()
    called = []
    monkeypatch.setattr(e, 'explain_stop', lambda *a, **k: called.append(a) or {'text': 'lasted'})
    j = client(e).get(f'/api/report?from={T0 - 10}&to={T0 + 4000}').get_json()
    assert called == [] and 'breakdowns' not in j and len(j['stops']) == 5


def test_printed_report_still_explains_stops(tmp_path, monkeypatch):
    from core import report as R
    e = engine(tmp_path, 'B3/dechargeur')
    e.hist.execute('INSERT INTO stops(grp, start, end, kind, cause_key, cause_text) VALUES(?,?,?,?,?,?)',
                   (1, T0, T0 + 900, 'fault', 'X', 'test stop'))
    e.hist.flush()
    res = R.compute(e, T0 - 10, T0 + 4000)
    assert 'breakdowns' in res


def test_slow_requests_are_listed(tmp_path, monkeypatch):
    from web import server
    e = engine(tmp_path, 'B3/dechargeur')
    monkeypatch.setattr(server, 'SLOW_S', 0.0)
    server.SLOW.clear()
    client(e).get('/api/status')
    assert server.SLOW and server.SLOW[-1]['path'].endswith('/api/status')
