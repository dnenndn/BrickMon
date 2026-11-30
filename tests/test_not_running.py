"""Machine not running for 20 min (any reason): one message, then one when it runs again."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_engine_breakdowns import T0, eng_with, fault_stop  # noqa: E402
from core import addr as A  # noqa: E402


def snap(t, valid=True):
    s = A.Snapshot(t)
    if valid:
        s.put('M', None, 0, bytes(400))
    return s


def idle(e, t, running=False, valid=True):
    for g in e.groups():
        e.group_state[g['n']] = 'RUN' if running else 'STOPPED'
    e._idle_update(snap(t, valid), t)
    e._not_running_check(t)


def msgs(e, prefix):
    return [c for c in e.notifier.calls if (c['key'] or '').startswith(prefix)]


def test_message_after_20_min_once(tmp_path):
    e = eng_with(tmp_path)
    idle(e, T0, running=True)
    idle(e, T0 + 10)
    idle(e, T0 + 10 + 1199)
    assert msgs(e, 'NOTRUN') == []
    idle(e, T0 + 10 + 1201)
    idle(e, T0 + 10 + 1500)
    m = [c for c in msgs(e, 'NOTRUN') if not c['key'].startswith('NOTRUNEND')]
    assert len(m) == 1 and 'not running for 20 min' in m[0]['title'] and m[0]['severity'] == 'info'


def test_running_again_message(tmp_path):
    e = eng_with(tmp_path)
    idle(e, T0, running=True)
    idle(e, T0 + 10)
    idle(e, T0 + 1300)
    idle(e, T0 + 1810, running=True)
    end = msgs(e, 'NOTRUNEND')
    assert len(end) == 1 and 'running again after 30 min' in end[0]['title']


def test_short_idle_nothing(tmp_path):
    e = eng_with(tmp_path)
    idle(e, T0, running=True)
    idle(e, T0 + 10)
    idle(e, T0 + 600)
    idle(e, T0 + 700, running=True)
    idle(e, T0 + 3000, running=True)
    assert msgs(e, 'NOTRUN') == []


def test_no_plc_data_not_idle(tmp_path):
    e = eng_with(tmp_path)
    idle(e, T0, running=True)
    idle(e, T0 + 10, valid=False)
    idle(e, T0 + 3000, valid=False)
    assert msgs(e, 'NOTRUN') == []


def test_skipped_when_breakdown_announced(tmp_path):
    e = eng_with(tmp_path)
    idle(e, T0, running=True)
    idle(e, T0 + 10)
    fault_stop(e, 1, T0 + 10)
    e._breakdown_live(T0 + 700)
    assert msgs(e, 'BD')
    idle(e, T0 + 1300)
    idle(e, T0 + 2000, running=True)
    assert msgs(e, 'NOTRUN') == []
