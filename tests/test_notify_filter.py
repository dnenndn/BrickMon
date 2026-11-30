"""Notifier: Telegram carries only pillar / breakdown / not-running alerts and reports; every send goes through the outbox."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core.notify import Notifier  # noqa: E402


def make(tmp_path, chats=(1,)):
    return Notifier({'outbox_path': str(tmp_path / 'ob.db'), 'start_worker': False,
                     'alert_channels': ['telegram', 'email'], 'warning_channels': ['telegram'],
                     'report_channels': ['email', 'telegram'],
                     'telegram': {'bot_token': 'x', 'chat_ids': list(chats)},
                     'email': {'smtp_host': 'h', 'to': ['a@b']}})


def test_pillar_breakdown_notrun_go_to_telegram(tmp_path):
    n = make(tmp_path)
    assert 'telegram' in n.channels_for('alert', 'PILLAR_INCOMPLETE', 'warning')
    assert 'telegram' in n.channels_for('alert', 'BD12', 'breakdown')
    assert 'telegram' in n.channels_for('alert', 'NOTRUN1764', 'info')


def test_other_alarm_not_to_telegram_but_email(tmp_path):
    n = make(tmp_path)
    assert n.channels_for('alert', 'PLC42', 'critical') == ['email']
    assert n.channels_for('alert', 'CYLSLOW3UP', 'warning') == []


def test_reports_to_telegram(tmp_path):
    assert set(make(tmp_path).channels_for('report', None, 'info')) == {'email', 'telegram'}


def test_enqueue_rows_per_chat(tmp_path):
    n = make(tmp_path, chats=(1, 2))
    n.alert('B3 stopped', 'text', severity='breakdown', key='BD1')
    rows = n.outbox.db.execute('SELECT channel, target FROM outbox ORDER BY id').fetchall()
    assert sorted(rows) == [('email', ''), ('telegram', '1'), ('telegram', '2')]


def test_report_with_attachment_round_trip(tmp_path):
    n = make(tmp_path)
    sent = []
    n._email = lambda subject, text, html=None, attachments=None: sent.append((subject, attachments))
    n._telegram_to = lambda chat, text: None
    n.report('Shift report', '<b>x</b>', 'summary', [('r.html', b'<b>x</b>', 'text/html')])
    n.flush()
    assert sent and sent[0][1] == [('r.html', b'<b>x</b>', 'text/html')]
    assert n.outbox.pending() == 0


def test_unconfigured_channel_not_queued(tmp_path):
    n = Notifier({'outbox_path': str(tmp_path / 'ob.db'), 'start_worker': False, 'alert_channels': ['telegram', 'email']})
    n.alert('t', 'b', severity='breakdown', key='BD2')
    assert n.outbox.pending() == 0


def test_test_message_goes_everywhere(tmp_path):
    assert set(make(tmp_path).channels_for('alert', 'TEST', 'critical')) == {'telegram', 'email'}
