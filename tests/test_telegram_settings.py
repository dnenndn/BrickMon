"""Telegram on/off per kind of message from the BrickMon app, and an alert when the kiln push rate is changed in the PLC."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tests'))
from core.notify import Notifier  # noqa: E402
from test_dryer import Snap, engine, T0  # noqa: E402


def notifier(tmp_path, **kw):
    return Notifier({'telegram': {'bot_token': 'x', 'chat_ids': [1]}, 'start_worker': False,
                     'settings_path': str(tmp_path / 'telegram_settings.json'), **kw})


def test_categories_follow_the_switches_saved_from_the_app(tmp_path):
    n = notifier(tmp_path)
    assert 'telegram' in n.channels_for('alert', 'PILLAR_INCOMPLETE', 'warning')
    assert 'telegram' not in n.channels_for('alert', 'A012', 'critical')           # default: PLC alarms off
    n.settings.save({'pillar': False, 'critical': True, 'shift_report': False})
    assert 'telegram' not in n.channels_for('alert', 'PILLAR_INCOMPLETE', 'warning')
    assert 'telegram' in n.channels_for('alert', 'A012', 'critical')
    assert 'telegram' not in n.channels_for('report', None, 'info', category='shift_report')
    assert 'telegram' in n.channels_for('report', None, 'info', category='weekly_ai')
    n2 = notifier(tmp_path)                                                         # another machine reads the same file
    assert 'telegram' in n2.channels_for('alert', 'A012', 'critical')


def test_health_and_push_rate_have_their_own_switch(tmp_path):
    n = notifier(tmp_path)
    assert Notifier.category('HBLO:VA1', 'warning') == 'health'
    assert Notifier.category('KPUSHSET', 'warning') == 'push_setting'
    assert 'telegram' in n.channels_for('alert', 'KPUSHSET', 'warning')            # on by default


class Rec:
    def __init__(self):
        self.sent = []

    def alert(self, title, body, severity='critical', key=None):
        self.sent.append((key, title))

    def report(self, *a, **k):
        pass


def test_kiln_push_rate_change_in_the_plc_is_notified_once(tmp_path):
    e = engine(tmp_path, 'FOUR1')
    e.notifier = Rec()
    P = e.M['kiln']['pusher']
    s = Snap(T0).word(P['wagons_day_x10'], 480)
    e.kiln.update(s.build(T0))
    e.kiln.update(s.build(T0 + 1))
    assert e.notifier.sent == []                     # first reading = reference, no alert
    s.word(P['wagons_day_x10'], 500)
    e.kiln.update(s.build(T0 + 2))
    e.kiln.update(s.build(T0 + 3))
    assert len(e.notifier.sent) == 1
    key, title = e.notifier.sent[0]
    assert key.startswith('KPUSHSET') and '48' in title and '50' in title and '10:00' in title and '9:36' in title


def test_switches_from_the_app_need_the_maintenance_pin_and_are_audited(tmp_path):
    from web.server import create_app
    e = engine(tmp_path, 'FOUR1')
    n = notifier(tmp_path)
    ctx = {'engine': e, 'model': e.model, 'hist': e.hist, 'plc': None, 'force': None,
           'cfg': dict(e.cfg, security={'pins': {'maintenance': '2222'}}), 'id': 'FOUR1', 'name': 'Four1', 'notifier': n}
    c = create_app(ctx).test_client()
    cats = {x['key']: x['enabled'] for x in c.get('/api/notify/telegram-settings').get_json()['categories']}
    assert cats['pillar'] and not cats['critical']
    assert c.post('/api/notify/telegram-settings', json={'pillar': False}).status_code == 403
    j = c.post('/api/notify/telegram-settings', json={'pillar': False}, headers={'X-PIN': '2222'}).get_json()
    assert {x['key']: x['enabled'] for x in j['categories']}['pillar'] is False
    assert 'telegram' not in n.channels_for('alert', 'PILLAR_INCOMPLETE', 'warning')
    e.hist.flush()
    assert e.hist.db.execute("SELECT COUNT(*) FROM audit WHERE action='telegram settings'").fetchone()[0] == 1
