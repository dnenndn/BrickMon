"""Shift report: "Breakdowns explained" section and the optional AI notes."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_engine_breakdowns import T0, eng_with, fault_stop, end_stop  # noqa: E402
from core import breakdowns as B  # noqa: E402
from core import report as R  # noqa: E402


def two_causes(tmp_path):
    e = eng_with(tmp_path)
    fault_stop(e, 1, T0, key='ALL.001', text='Emergency stop zone')
    end_stop(e, 1, T0 + 300)
    fault_stop(e, 2, T0 + 1000, key='ALL.002', text='Paddle L1 fault')
    end_stop(e, 2, T0 + 2800)
    e.hist.flush()
    return e


def test_compute_has_groups(tmp_path):
    e = two_causes(tmp_path)
    res = R.compute(e, T0 - 60, T0 + 3600)
    g = res['breakdowns']['groups']
    assert len(g) == 2 and g[0]['key'] == 'ALL.002' and g[0]['min'] == 30.0
    assert all('id' in s for s in res['stops'])


def test_html_section_present(tmp_path):
    e = two_causes(tmp_path)
    res = R.compute(e, T0 - 60, T0 + 3600)
    html = R.render_html(res, 'T', 'site')
    assert 'Breakdowns explained' in html and 'Paddle L1 fault' in html and 'Check first' in html


def test_ai_notes_added(tmp_path, monkeypatch):
    e = two_causes(tmp_path)
    res = R.compute(e, T0 - 60, T0 + 3600)
    monkeypatch.setattr(B, 'AI_NOTES', lambda machine, groups: {'ALL.002': 'Likely air leak.'})
    B.add_ai_notes(res, 'B3 test', True)
    html = R.render_html(res, 'T', 'site')
    assert 'Likely air leak.' in html and '>AI<' in html


def test_ai_failure_safe(tmp_path, monkeypatch):
    e = two_causes(tmp_path)
    res = R.compute(e, T0 - 60, T0 + 3600)

    def boom(machine, groups):
        raise RuntimeError('no internet')
    monkeypatch.setattr(B, 'AI_NOTES', boom)
    B.add_ai_notes(res, 'B3 test', True)
    html = R.render_html(res, 'T', 'site')
    assert 'Breakdowns explained' in html and 'AI notes unavailable' in html


def test_ai_disabled(tmp_path, monkeypatch):
    e = two_causes(tmp_path)
    res = R.compute(e, T0 - 60, T0 + 3600)
    called = []
    monkeypatch.setattr(B, 'AI_NOTES', lambda m, g: called.append(1) or {})
    B.add_ai_notes(res, 'B3 test', False)
    assert called == []


def test_assistant_breakdown_notes_parses_json():
    from types import SimpleNamespace
    from core.ai import Assistant
    a = Assistant.__new__(Assistant)
    a.cfg = {'language': 'English'}
    sent = {}

    class Msgs:
        def create(self, **k):
            sent.update(k)
            return SimpleNamespace(content=[SimpleNamespace(type='text', text='```json\n{"ALL.002": "Likely air leak."}\n```')],
                                   usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason='end_turn')
    a._client = SimpleNamespace(messages=Msgs())
    a.model = lambda: 'm'
    out = a.breakdown_notes('B3', [{'key': 'ALL.002', 'cause': 'Paddle', 'n': 2, 'min': 30, 'text': 't', 'check': []}])
    assert out == {'ALL.002': 'Likely air leak.'}
    assert 'tools' not in sent and 'ALL.002' in sent['messages'][0]['content']


def test_explain_endpoint(tmp_path):
    from web.server import create_app
    e = two_causes(tmp_path)
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None, 'cfg': dict(e.cfg, security={}),
           'id': 'T', 'name': 'B3 test', 'notifier': e.notifier}
    c = create_app(ctx).test_client()
    sid = e.hist.db.execute('SELECT id FROM stops ORDER BY start DESC').fetchone()[0]
    r = c.get(f'/api/stops/{sid}/explain')
    assert r.status_code == 200 and 'Paddle L1 fault' in r.get_json()['text']
    assert c.get('/api/stops/99999/explain').status_code == 404
