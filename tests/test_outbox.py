"""Outbox: outgoing messages survive internet and PC outages."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core.outbox import Outbox  # noqa: E402

T = 1_764_400_000.0


class Sender:
    def __init__(self, fail=False, fail_targets=()):
        self.fail, self.fail_targets, self.got = fail, set(fail_targets), []

    def __call__(self, target, payload, late):
        if self.fail or target in self.fail_targets:
            raise OSError('no internet')
        self.got.append((target, payload['text'], late))


def test_sent_once(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'telegram', '1', {'text': 'a'}, ts=T)
    s = Sender()
    ob.run_once({'telegram': s}, T + 1)
    ob.run_once({'telegram': s}, T + 100)
    assert s.got == [('1', 'a', '')] and ob.pending() == 0


def test_failure_retried_after_retry_s(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'telegram', '1', {'text': 'a'}, ts=T)
    ob.run_once({'telegram': Sender(fail=True)}, T + 1)
    s = Sender()
    ob.run_once({'telegram': s}, T + 30, retry_s=60)
    assert s.got == []
    ob.run_once({'telegram': s}, T + 62, retry_s=60)
    assert [g[1] for g in s.got] == ['a']


def test_order_kept_per_channel(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'telegram', '1', {'text': 'first'}, ts=T)
    ob.add('alert', 'telegram', '1', {'text': 'second'}, ts=T + 1)
    calls = []

    def flaky(target, payload, late):
        calls.append(payload['text'])
        raise OSError('down')
    ob.run_once({'telegram': flaky}, T + 2)
    assert calls == ['first']          # the second waits behind the first
    s = Sender()
    ob.run_once({'telegram': s}, T + 200)
    assert [g[1] for g in s.got] == ['first', 'second']


def test_other_channel_not_blocked(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'telegram', '1', {'text': 'a'}, ts=T)
    ob.add('alert', 'email', '', {'text': 'a'}, ts=T)
    mail = Sender()
    ob.run_once({'telegram': Sender(fail=True), 'email': mail}, T + 1)
    ob.run_once({'telegram': Sender(fail=True), 'email': mail}, T + 100)
    assert len(mail.got) == 1 and ob.pending() == 1


def test_per_chat_rows(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'telegram', '1', {'text': 'a'}, ts=T)
    ob.add('alert', 'telegram', '2', {'text': 'a'}, ts=T)
    s = Sender(fail_targets={'2'})
    ob.run_once({'telegram': s}, T + 1)
    s2 = Sender()
    ob.run_once({'telegram': s2}, T + 100)
    assert s.got == [('1', 'a', '')] and [g[0] for g in s2.got] == ['2']


def test_survives_reopen(tmp_path):
    Outbox(tmp_path / 'o.db').add('report', 'email', '', {'text': 'r'}, ts=T)
    ob = Outbox(tmp_path / 'o.db')
    assert ob.pending() == 1
    s = Sender()
    ob.run_once({'email': s}, T + 5)
    assert s.got[0][1] == 'r'


def test_alert_expires_report_not(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'email', '', {'text': 'old alert'}, ts=T)
    ob.add('report', 'email', '', {'text': 'old report'}, ts=T)
    s = Sender()
    r = ob.run_once({'email': s}, T + 49 * 3600, alert_max_h=48)
    assert [g[1] for g in s.got] == ['old report'] and r['expired'] == 1


def test_late_prefix(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'email', '', {'text': 'a'}, ts=T)
    s = Sender()
    ob.run_once({'email': s}, T + 3600)
    assert s.got[0][2].startswith('⏳ created') and 'sent' in s.got[0][2]


def test_unknown_channel_sender_missing_keeps_row(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'webhook', '', {'text': 'a'}, ts=T)
    ob.run_once({}, T + 1)
    assert ob.pending() == 1


def test_reads_hold_the_lock(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    real, lock = ob.db, ob.lock

    class Guard:
        def execute(self, *a, **k):
            assert lock._is_owned(), 'outbox connection used without its lock'
            return real.execute(*a, **k)

        def __getattr__(self, n):
            return getattr(real, n)
    ob.db = Guard()
    ob.pending()
    ob.oldest_pending()


def test_last_error_reported(tmp_path):
    ob = Outbox(tmp_path / 'o.db')
    ob.add('alert', 'telegram', '1', {'text': 'a'}, ts=T)
    ob.run_once({'telegram': Sender(fail=True)}, T + 1)
    e = ob.last_error()
    assert e['channel'] == 'telegram' and 'no internet' in e['error']
