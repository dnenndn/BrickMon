"""Wagon position at the shift start, and the finish time of every pillar in the shift report."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_engine_movements import make_engine  # noqa: E402
from test_wagon_offset import snap  # noqa: E402
from core import report  # noqa: E402

T = 1_764_400_000.0


def test_shift_change_records_wagon_position(tmp_path):
    e = make_engine(tmp_path, [])
    p = e.pillars
    e.snap = snap(41)                      # 1 pillar already on the wagon → the pair goes to positions 2 and 3
    p._track_wagon_code(e.snap)
    p.shift_change({'start': T - 28800, 'end': T}, {'start': T, 'end': T + 28800})
    rec = e.hist.kv_get(f'pillar_shift@{int(T)}')
    assert rec['begin_wagon'] == {'slots': [2, 3], 'per_wagon': 3, 'source': 'PLC'}
    old = e.hist.kv_get(f'pillar_shift@{int(T - 28800)}')
    assert old['end_wagon']['slots'] == [2, 3]


def _pd(items, shifts=None):
    return {'unit': 'pillar pair', 'per_unit': 2, 'items': items, 'shifts': shifts or {}, 'counts': {'full': len(items)},
            'pillars_complete': 2 * len(items), 'median_fill_s': 600, 'signals': {}}


def test_report_lists_each_finished_pillar_with_time_and_position():
    it = {'id': 1, 'start': T + 60, 'end': T + 900, 'layers': 10, 'target': 10, 'status': 'complete', 'category': 'full',
          'per_unit': 2, 'fill_s': 840, 'wagon_slots': [{'wagon': 0, 'slot': 2}, {'wagon': 0, 'slot': 3}],
          'crossed': 0, 'layer_ts': [], 'cross_at': None, 'fill_in_window_s': 840}
    html = report.pillar_table(_pd([it]))
    from datetime import datetime
    assert datetime.fromtimestamp(T + 900).strftime('%H:%M:%S') in html
    assert '2 + 3' in html and '10/10' in html


def test_report_shows_position_at_shift_start():
    shifts = {int(T): {'begin': None, 'begin_wagon': {'slots': [1], 'per_wagon': 3, 'source': 'count'}}}
    txt = report.shift_start_position(_pd([], shifts), T)
    assert txt and '1' in txt and '3' in txt


def test_shift_start_position_falls_back_to_first_pillar():
    it = {'start': T + 60, 'end': T + 900, 'wagon_slots': [{'wagon': 0, 'slot': 3}], 'status': 'complete'}
    txt = report.shift_start_position(_pd([it]), T)
    assert '3' in txt


def test_pillar_query_gives_wagon_size_for_the_production_page(tmp_path):
    e = make_engine(tmp_path, [])
    assert e.pillars.query(T - 3600, T)['per_wagon'] == 3
