"""Which kinds of message go to Telegram – switched on/off from the BrickMon app (System page), saved in
var/telegram_settings.json and shared by every machine. Defaults come from config.toml [notify] telegram_alerts."""
import json
import os
import threading

CATEGORIES = [  # (key, label, default on)
    ('pillar', 'Pillars: pushed short, abandoned, recipe (B2, B3)', True),
    ('breakdown', 'Breakdowns: stopped by a fault for more than 10 min, and restart', True),
    ('not_running', 'Machine not running for 20 min, and running again', True),
    ('push_setting', 'Kiln push rate changed in the PLC (cars per day)', True),
    ('critical', 'All critical PLC alarms (many messages)', False),
    ('warning', 'All PLC warnings (very many messages)', False),
    ('health', 'Equipment health: drive warnings, burner lock-outs, probes, servos, pusher', False),
    ('shift_report', 'Shift report at each shift change', True),
    ('weekly_ai', 'Weekly AI analysis of the plant', True),
]


class TelegramSettings:
    def __init__(self, path=None, base=None):
        self.path = path
        self.lock = threading.Lock()
        legacy = ('pillar', 'breakdown', 'not_running', 'critical', 'warning', 'health')   # set by [notify] telegram_alerts
        base = list(base) if base is not None else [k for k, _, on in CATEGORIES if on and k in legacy]
        self.defaults = {k: (k in base) if k in legacy else on for k, _, on in CATEGORIES}
        self._cache, self._mtime = None, None

    def load(self):
        out = dict(self.defaults)
        if self.path and os.path.exists(self.path):
            try:
                m = os.path.getmtime(self.path)
                if m != self._mtime:
                    with open(self.path, encoding='utf-8') as f:
                        self._cache, self._mtime = json.load(f), m
                out.update({k: bool(v) for k, v in (self._cache or {}).items() if k in out})
            except (OSError, ValueError):
                pass
        return out

    def enabled(self, cat):
        return self.load().get(cat, False)

    def save(self, changes):
        with self.lock:
            cur = self.load()
            cur.update({k: bool(v) for k, v in changes.items() if k in cur})
            if self.path:
                tmp = self.path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(cur, f, indent=1)
                os.replace(tmp, self.path)
                self._mtime = None
            return cur

    def listing(self):
        cur = self.load()
        return [{'key': k, 'label': lab, 'enabled': cur[k], 'default': self.defaults[k]} for k, lab, _ in CATEGORIES]
