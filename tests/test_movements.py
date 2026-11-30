"""Movement finder: valve output → end-of-travel sensor pairs (B3 naming + PLC time-out blocks)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from movements import build_cylinders, name_pairs, plc_timeout_movements  # noqa: E402


def bit(a):
    return {'t': 'bit', 'a': a}


def AND(*c):
    return {'t': 'and', 'c': list(c)}


def OR(*c):
    return {'t': 'or', 'c': list(c)}


def NOT(e):
    return {'t': 'not', 'e': e}


BARRIER = {'Q77.0': {'name': '1LSU BARRIERA CENTR.'}, 'I53.5': {'name': '1KSU BARRIERA CENTR.'},
           'Q77.1': {'name': '1LGIU BARRIERA CENTR.'}, 'I53.6': {'name': '1KGIU BARRIERA CENTR.'}}


def test_name_pair_both_directions():
    [m] = build_cylinders(name_pairs(BARRIER), [])
    assert (m['Q_UP']['addr'], m['I_UP']['addr'], m['Q_DN']['addr'], m['I_DN']['addr']) == ('Q77.0', 'I53.5', 'Q77.1', 'I53.6')
    assert m['source'] == 'name' and m['confirmed'] is True and m['timeout_s'] == 5.0


def test_single_direction_pair():
    [m] = build_cylinders(name_pairs({'Q80.6': {'name': '4LAP_PINZA 1'}, 'I80.0': {'name': '4KAP_PINZA 1'}}), [])
    assert m['Q_UP']['addr'] == 'Q80.6' and m['I_UP']['addr'] == 'I80.0' and m['Q_DN'] is None


def test_punctuation_does_not_break_a_pair():
    [m] = build_cylinders(name_pairs({'Q78.5': {'name': '2LGIU PAL.PROGR'}, 'I61.4': {'name': '2KGIU_PAL.PROGR'}}), [])
    assert m['Q_DN']['addr'] == 'Q78.5' and m['I_DN']['addr'] == 'I61.4'


def test_inputs_and_outputs_must_have_the_right_area():
    assert name_pairs({'M5.0': {'name': '1LSU X'}, 'I1.0': {'name': '1KSU X'}}) == []


def barrier_timeout_model():
    return {'symbols': {'Q51.2': {'name': '1LSU BARRIERA SEZIONATRICE'}, 'Q51.3': {'name': '1LGIU BARRIERA SEZIONATRICE'},
                        'I53.5': {'name': '1KSU BARRIERA CENTR.'}, 'I53.6': {'name': '1KGIU BARRIERA CENTR.'}},
            'calls': [{'callee_id': 'FC176', 'caller': 'FC16', 'net': 6,
                       'params': {'VAL_SET': '100', 'ON_TIMER': 'M1217.5'},
                       'pin_exprs': {'SET': AND(bit('M11.0'), OR(AND(bit('Q51.2'), NOT(bit('I53.5'))),
                                                                 AND(bit('Q51.3'), NOT(bit('I53.6')))), bit('M1.3'))}}]}


def test_plc_timeout_gives_limit_and_disabled_flag():
    ms = plc_timeout_movements(barrier_timeout_model())
    assert {(m['valve'], m['sensor']) for m in ms} == {('Q51.2', 'I53.5'), ('Q51.3', 'I53.6')}
    assert all(m['timeout_s'] == 10.0 and m['plc_timeout_disabled'] and m['alarm'] == 'M1217.5' for m in ms)


def test_plc_timeout_merges_into_name_pair():
    model = barrier_timeout_model()
    model['symbols'].update(BARRIER)
    model['calls'][0]['pin_exprs']['SET'] = AND(OR(AND(bit('Q77.0'), NOT(bit('I53.5'))), AND(bit('Q77.1'), NOT(bit('I53.6')))))
    [m] = build_cylinders(name_pairs(BARRIER), plc_timeout_movements(model))
    assert m['timeout_s'] == 10.0 and m['plc_timeout_disabled'] is False and m['source'] == 'name'
    assert 'FC16' in m['timeout_src']


def test_plc_only_movement_becomes_its_own_entry():
    cyl = build_cylinders([], plc_timeout_movements(barrier_timeout_model()))
    assert len(cyl) == 1 and cyl[0]['source'] == 'plc_timeout'
    assert (cyl[0]['Q_UP']['addr'], cyl[0]['Q_DN']['addr']) == ('Q51.2', 'Q51.3')
    assert len({c['index'] for c in cyl}) == len(cyl)


# ---------------------------------------------------------------------------------- B3 profile (extractor)
import json  # noqa: E402
import subprocess  # noqa: E402

import pytest  # noqa: E402

B3_MODEL = ROOT / 'app' / 'machines' / 'B3' / 'dechargeur' / 'model_base.json'


@pytest.fixture(scope='module')
def b3_machine(tmp_path_factory):
    out = tmp_path_factory.mktemp('b3m') / 'machine.json'
    subprocess.run([sys.executable, str(ROOT / 'tools' / 'extract_b3.py'), '--model', str(B3_MODEL), '--out', str(out)],
                   check=True, capture_output=True, cwd=ROOT / 'tools')
    return json.loads(out.read_text(encoding='utf-8'))


def test_b3_has_its_movements(b3_machine):
    cyl = b3_machine['cylinders']
    directions = sum(bool(c['Q_UP']) + bool(c['Q_DN']) for c in cyl)
    assert directions >= 31       # 31 name pairs; one entry holds both directions of an axis
    assert all(c['Q_UP'] or c['Q_DN'] for c in cyl)
    assert all(c['confirmed'] or c.get('conflict') for c in cyl)    # unconfirmed only when names and PLC disagree
    assert len({c['index'] for c in cyl}) == len(cyl)


def test_b3_lists_switched_off_plc_timeouts(b3_machine):
    off = [c for c in b3_machine['cylinders'] if c['plc_timeout_disabled']]
    titles = [f['title'] for f in b3_machine['findings']]
    assert off and any('PLC movement time-outs are switched off' in t for t in titles)


# ---------------------------------------------------------------------------------- real FC176 wiring
def real_fc176(valves, sensors, off=True):
    v_up, v_dn = valves
    s_up, s_dn = sensors
    e = AND(OR(AND(bit('M11.0'), bit(v_up)), AND(bit('M11.0'), bit(v_dn)),
               AND(bit('M11.0'), NOT(bit(s_up)), NOT(bit(s_dn)))), *([bit('M1.3')] if off else []))
    return {'callee_id': 'FC176', 'caller': 'FC16', 'net': 7, 'params': {'VAL_SET': '100', 'ON_TIMER': 'M1217.6'},
            'pin_exprs': {'SET': e}}


def test_real_fc176_structure_pairs_by_direction():
    S = {'Q77.0': {'name': '1LSU BARRIERA CENTR.'}, 'Q77.1': {'name': '1LGIU BARRIERA CENTR.'},
         'I53.5': {'name': '1KSU BARRIERA CENTR.'}, 'I53.6': {'name': '1KGIU BARRIERA CENTR.'}}
    ms = plc_timeout_movements({'symbols': S, 'calls': [real_fc176(('Q77.0', 'Q77.1'), ('I53.6', 'I53.5'))]})
    assert {(m['valve'], m['sensor']) for m in ms} == {('Q77.0', 'I53.5'), ('Q77.1', 'I53.6')}
    assert all(m['plc_timeout_disabled'] for m in ms)


def test_names_and_plc_disagree_gives_unconfirmed_movement():
    S = dict(BARRIER)
    S.update({'I53.7': {'name': '1KSU BARRIERA SELEZIONATRICE'}, 'I54.0': {'name': '1KGIU BARRIERA SELEZIONATRICE'}})
    plc = plc_timeout_movements({'symbols': S, 'calls': [real_fc176(('Q77.0', 'Q77.1'), ('I53.7', 'I54.0'))]})
    [m] = build_cylinders(name_pairs(S), plc)
    assert m['confirmed'] is False and 'I53.7' in m['conflict'] and 'I53.5' in m['conflict']


def test_b3_lists_name_program_conflicts(b3_machine):
    conflicts = [c for c in b3_machine['cylinders'] if c.get('conflict')]
    titles = [f['title'] for f in b3_machine['findings']]
    assert not conflicts or any('names and the PLC program disagree' in t for t in titles)
