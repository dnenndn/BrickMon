"""Weekly AI report: written late when the internet was down at the scheduled time; covers the scheduled week."""
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core.ai import Assistant  # noqa: E402

MON = datetime(2026, 11, 30, 7, 30)        # a Monday


def make(tmp_path, fail=False):
    a = Assistant([], {'ai': {'enabled': True, 'api_key': 'k', 'weekly_report': {'day': 'monday', 'time': '07:30'}}}, tmp_path)
    a.calls = []

    def fake(days=None, send=None, end=None):
        a.calls.append(end)
        if fail:
            raise OSError('no internet')
        return {'id': 1}
    a.weekly_report = fake
    return a


def test_due_after_scheduled_time_same_week(tmp_path):
    a = make(tmp_path)
    assert a.weekly_due(datetime(2026, 11, 30, 7, 29)) is None
    assert a.weekly_due(datetime(2026, 11, 30, 7, 31)) == MON


def test_still_due_next_day_if_not_done(tmp_path):
    assert make(tmp_path).weekly_due(datetime(2026, 12, 2, 10, 0)) == MON


def test_not_due_when_done(tmp_path):
    a = make(tmp_path)
    a.scheduler_tick(datetime(2026, 11, 30, 7, 31))
    assert a.weekly_due(datetime(2026, 12, 1, 9, 0)) is None
    assert len(a.calls) == 1


def test_failure_not_marked_done_and_retry_waits(tmp_path):
    a = make(tmp_path, fail=True)
    a.scheduler_tick(datetime(2026, 11, 30, 7, 31))
    a.scheduler_tick(datetime(2026, 11, 30, 7, 40))          # within retry_min = 15 → no new try
    assert len(a.calls) == 1
    a.scheduler_tick(datetime(2026, 11, 30, 7, 47))
    assert len(a.calls) == 2
    assert a.weekly_due(datetime(2026, 11, 30, 8, 0)) == MON


def test_period_ends_at_scheduled_time(tmp_path):
    a = make(tmp_path)
    a.scheduler_tick(datetime(2026, 12, 1, 14, 0))
    assert a.calls == [MON.timestamp()]
