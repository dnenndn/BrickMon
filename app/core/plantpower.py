"""Plant power events: two or more machines losing their CPU, a phase or a supply within a few minutes = one power
cut / dip on the plant, not a breakdown of each machine.

Every engine reports its "power" alarms here (PLC CPU not in RUN, phase / 24 V / 220 V / SITOP supply alarms, and the
alarm keys listed in [machines.power] alarms – e.g. the dryers' gas servo protection A001 that trips on a dip).
When machines of different PLCs report within [plant_power] window_s (300 s), one event is recorded in every involved
machine's database (kv 'power_events'), one message is sent, and their stops of that moment become 'power cut'.
"""
import re
import threading
import time
from collections import deque

RX = re.compile(r'CPU not in RUN|phase|24 ?V|220 ?V|SITOP|supply|alimentation|tension', re.I)


class PlantPower:
    def __init__(self):
        self.lock = threading.Lock()
        self.recent = deque()          # (ts, engine, text)
        self.event = None              # current event: {'start', 'end', 'machines': {id: [texts]}}
        self.window = 300.0

    def reset(self):
        with self.lock:
            self.recent.clear()
            self.event = None

    @staticmethod
    def is_power(eng, d):
        keys = set((eng.cfg.get('power') or {}).get('alarms') or [])
        if d.key in keys or d.key == 'SYS_CPU':
            return True
        if d.source == 'rule' and d.key.startswith(('KPULSE', 'DRVTRIPS', 'DRYERR', 'HSHORT')):
            return False
        return bool(RX.search(d.text or '')) and d.severity == 'critical'

    def report(self, eng, ts, text):
        mid = eng.cfg.get('id') or eng.machine_name()
        win = float((eng.cfg.get('plant_power') or {}).get('window_s', self.window))
        with self.lock:
            while self.recent and self.recent[0][0] < ts - win:
                self.recent.popleft()
            self.recent.append((ts, eng, text))
            plcs = {(e.cfg.get('plc') or {}).get('ip') or e.cfg.get('id') for _, e, _ in self.recent}
            if len(plcs) < 2:
                return None
            ev = self.event
            new = ev is None or ts - ev['end'] > win
            if new:
                ev = self.event = {'start': min(t for t, _, _ in self.recent), 'end': ts, 'machines': {}, 'engines': {}}
            ev['end'] = max(ev['end'], ts)
            for t, e, tx in self.recent:
                m = e.cfg.get('id') or e.machine_name()
                lst = ev['machines'].setdefault(m, [])
                if tx not in lst:
                    lst.append(tx)
                ev['engines'][m] = e
            engines = list(ev['engines'].values())
            snapshot = {'start': ev['start'], 'end': ev['end'], 'machines': {k: list(v) for k, v in ev['machines'].items()}}
        for e in engines:
            try:
                e.power_event(snapshot)
            except Exception:
                pass
        if new:
            try:
                names = ', '.join(sorted(snapshot['machines']))
                eng.notifier.alert('Plant power event', f'{time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snapshot["start"]))}: '
                                   f'{len(snapshot["machines"])} machines lost CPU / phase / supply at the same time ({names}). '
                                   'Their stops are recorded as power cut, not as breakdowns.', 'critical', key=f'PWR{int(ts)}')
            except Exception:
                pass
        return snapshot


PLANT = PlantPower()


def history_events(items, window=300.0):
    """items: (ts, machine id, plc ip, text) from the stored alarms of every machine. Returns the plant power events
    (2 PLCs or more within window) as {'start', 'end', 'machines': {id: [texts]}}."""
    out, cur = [], []
    for it in sorted(items):
        if cur and it[0] - cur[-1][0] > window:
            out.append(cur)
            cur = []
        cur.append(it)
    if cur:
        out.append(cur)
    evs = []
    for grp in out:
        if len({x[2] for x in grp}) < 2:
            continue
        m = {}
        for ts, mid, ip, tx in grp:
            if tx not in m.setdefault(mid, []):
                m[mid].append(tx)
        evs.append({'start': grp[0][0], 'end': grp[-1][0], 'machines': m})
    return evs
