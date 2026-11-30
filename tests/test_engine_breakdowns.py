"""Engine: explanation stored at stop begin, movement time-out upgrades the stop, live messages for long fault stops."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_engine_movements import movement, make_engine  # noqa: E402
from core.engine import Engine  # noqa: E402
from core.historian import Historian  # noqa: E402
from core.logic import LogicModel  # noqa: E402

T0 = 1_764_400_000.0


class RecNotifier:
    def __init__(self):
        self.calls = []

    def alert(self, title, body, severity='critical', key=None):
        self.calls.append({'title': title, 'body': body, 'severity': severity, 'key': key})

    def report(self, *a, **k):
        pass


def eng_with(tmp_path, moves=None):
    e = make_engine(tmp_path, moves if moves is not None else [movement(900)])
    e.notifier = RecNotifier()
    e.cfg['name'] = 'B3 test'
    return e


def grp(e, n):
    return [g for g in e.groups() if g['n'] == n][0]


def fault_stop(e, n, t, key='ALL.001', text='Emergency stop zone'):
    e._stop_begin(grp(e, n), t, 'FAULT')
    sid = e.open_stops[n]
    e.hist.execute("UPDATE stops SET kind='fault', cause_key=?, cause_text=? WHERE id=?", (key, text, sid))
    e.explain_stop(sid, t)
    return sid


def end_stop(e, n, t):
    e._stop_end(n, t)


def stopped_msgs(e):
    return [c for c in e.notifier.calls if c['key'] and c['key'].startswith('BD') and not c['key'].startswith('BDEND')]


def test_stop_with_timed_out_movement_becomes_fault(tmp_path):
    e = eng_with(tmp_path)
    e.cyl_timeouts[(900, 'UP')] = 1
    e._stop_begin(grp(e, 1), T0, 'STOPPED')
    e.hist.flush()
    row = e.hist.db.execute('SELECT id, kind, cause_key FROM stops').fetchone()
    assert row[1] == 'fault' and row[2] == 'CYL900UP'
    data = json.loads(e.hist.db.execute('SELECT data FROM breakdowns WHERE stop_id=?', (row[0],)).fetchone()[0])
    assert data['cause_type'] == 'movement' and 'test move' in data['text']


def test_live_after_threshold_once(tmp_path):
    e = eng_with(tmp_path)
    fault_stop(e, 1, T0)
    e._breakdown_live(T0 + 599)
    assert stopped_msgs(e) == []
    e._breakdown_live(T0 + 601)
    assert len(stopped_msgs(e)) == 1 and stopped_msgs(e)[0]['severity'] == 'breakdown'
    e._breakdown_live(T0 + 700)
    assert len(stopped_msgs(e)) == 1


def test_short_stop_sends_nothing(tmp_path):
    e = eng_with(tmp_path)
    fault_stop(e, 1, T0)
    end_stop(e, 1, T0 + 300)
    e._breakdown_live(T0 + 700)
    assert e.notifier.calls == []


def test_running_again_message(tmp_path):
    e = eng_with(tmp_path)
    fault_stop(e, 1, T0)
    e._breakdown_live(T0 + 601)
    end_stop(e, 1, T0 + 900)
    ends = [c for c in e.notifier.calls if (c['key'] or '').startswith('BDEND')]
    assert len(ends) == 1 and 'running again after 15 min' in ends[0]['title']


def test_non_fault_never_live(tmp_path):
    e = eng_with(tmp_path)
    e._stop_begin(grp(e, 1), T0, 'MANUAL')
    e._stop_begin(grp(e, 2), T0, 'STOPPED')
    e._breakdown_live(T0 + 1200)
    assert e.notifier.calls == []


def test_restart_no_resend(tmp_path):
    e = eng_with(tmp_path)
    sid = fault_stop(e, 1, T0)
    e._breakdown_live(T0 + 601)
    e.hist.flush()
    e2 = Engine(e.cfg, LogicModel(tmp_path / 'm'), None, Historian(tmp_path / 'var' / 't.db'), RecNotifier())
    e2.open_stops[1] = sid
    e2._breakdown_live(T0 + 900)
    assert e2.notifier.calls == []


def test_two_groups_one_message(tmp_path):
    e = eng_with(tmp_path)
    fault_stop(e, 1, T0)
    fault_stop(e, 2, T0 + 20, key='ALL.002', text='Paddle L1 fault')
    e._breakdown_live(T0 + 601)
    e._breakdown_live(T0 + 621)
    m = stopped_msgs(e)
    assert len(m) == 1
    assert 'Also stopped' in m[0]['body'] and grp(e, 2)['title'] in m[0]['body']


def test_explain_stop_holds_the_historian_lock(tmp_path):
    """explain_stop is also called from web threads: every use of the shared connection must hold hist.lock."""
    e = eng_with(tmp_path)
    sid = fault_stop(e, 1, T0)
    real = e.hist.db
    lock = e.hist.lock

    class Guard:
        def execute(self, *a, **k):
            assert lock._is_owned(), 'shared connection used without hist.lock'
            return real.execute(*a, **k)

        def __getattr__(self, n):
            return getattr(real, n)
    e.hist.db = Guard()
    e.explain_stop(sid, T0 + 30)
    e._breakdown_live(T0 + 700)
    e._stop_end(1, T0 + 800)
