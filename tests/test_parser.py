"""Parser + evaluator self-tests:  python -m pytest tests  (or python tests/test_parser.py)"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'app'))
import stlparse as sp          # noqa: E402
from core import addr as A     # noqa: E402

SDF = '''"Start","E       0.0 ","BOOL      ","start button"
"Stop","E       0.1 ","BOOL      ","stop button NC"
"Motor","A       4.0 ","BOOL      ","motor contactor"
"Run","M      10.0 ","BOOL      ","run memory"
"Fault","M      10.1 ","BOOL      ",""
"Tmr","T      5   ","TIMER     ",""
'''

AWL = '''FUNCTION FC 1 : VOID
VERSION : 0.1
BEGIN
NETWORK
TITLE =latch
      U(    ;
      O     "Start";
      O     "Run";
      )     ;
      U     "Stop";
      UN    "Fault";
      =     "Run";
NETWORK
TITLE =and before or
      U     E      1.0;
      U     E      1.1;
      O     ;
      U     E      1.2;
      O     E      1.3;
      =     A      5.0;
NETWORK
TITLE =timer + temp
      U     "Run";
      =     L      0.0;
      U     L      0.0;
      L     S5T#3S;
      SE    "Tmr";
      U     "Tmr";
      =     "Motor";
NETWORK
TITLE =jump guard
      U     E      2.0;
      SPBN  M001;
      SET   ;
      S     M     11.0;
M001: NOP   0;
NETWORK
TITLE =compare
      L     MW    20;
      L     5;
      >=I   ;
      NOT   ;
      =     M     11.1;
END_FUNCTION
'''


def build():
    d = Path(tempfile.mkdtemp())
    (d / 's.sdf').write_text(SDF, encoding='utf-8')
    syms = sp.SymbolTable(d / 's.sdf')
    blk = sp.split_blocks(AWL)[0]
    ctx = sp.ParseCtx(syms, {}, {}, 'FC1')
    nets, assigns, reads, writes, calls = sp.analyse_block(blk, ctx)
    return {a['target']: a for a in assigns if not a.get('local')}, assigns


class FakeModel:
    """Minimal evaluator using core.logic.LogicModel.eval without files."""
    from core.logic import LogicModel
    eval = LogicModel.eval
    leaf_value = LogicModel.leaf_value
    timer_bit = LogicModel.timer_bit
    _timer_out = staticmethod(LogicModel._timer_out)
    operand_value = LogicModel.operand_value
    blockers = LogicModel.blockers

    def __init__(self, timer_cfg):
        self.timer_cfg = timer_cfg


def snap(values):
    s = A.Snapshot(0)
    for area in ('I', 'Q', 'M'):
        s.put(area, None, 0, bytes(64))
    s.put('T', None, 0, bytes(64))
    for k, v in values.items():
        a = A.parse(k)
        buf = bytearray(s.raw(a.area, None, a.byte, a.size))
        if a.kind == 'bit':
            buf[0] = (buf[0] | (1 << a.bit)) if v else (buf[0] & ~(1 << a.bit))
        else:
            buf = bytearray(int(v).to_bytes(2, 'big', signed=True))
        s.put(a.area, None, a.byte, bytes(buf))
    return s


def test_all():
    by, allx = build()
    fm = FakeModel({'T5': by['T5']})
    run = by['M10.0']['expr']
    assert fm.eval(run, snap({'I0.0': 1, 'I0.1': 1})) == 1
    assert fm.eval(run, snap({'I0.0': 1, 'I0.1': 1, 'M10.1': 1})) == 0
    assert fm.eval(run, snap({'I0.1': 1, 'M10.0': 1})) == 1          # self-hold
    bl = fm.blockers(run, snap({'I0.0': 1}), 1)
    assert [b['addr'] for b in bl] == ['I0.1'], bl                     # only the stop button blocks
    q = by['Q5.0']['expr']                                             # (I1.0&I1.1) | I1.2 | I1.3
    assert fm.eval(q, snap({'I1.0': 1})) == 0
    assert fm.eval(q, snap({'I1.0': 1, 'I1.1': 1})) == 1
    assert fm.eval(q, snap({'I1.2': 1})) == 1
    assert by['T5']['kind'] == 'SE' and by['T5']['preset'] == 'S5T#3S'
    assert fm.eval(by['T5']['expr'], snap({'M10.0': 1})) == 1          # temp L0.0 inlined
    assert by['M11.0']['kind'] == 'S' and by['M11.0']['guard'] is not None
    assert fm.eval(by['M11.0']['guard'], snap({'I2.0': 1})) == 1
    assert fm.eval(by['M11.0']['guard'], snap({})) == 0
    c = by['M11.1']['expr']
    assert fm.eval(c, snap({'MW20': 7})) == 0 and fm.eval(c, snap({'MW20': 2})) == 1
    # timer bit derived from input + remaining time
    s = snap({'M10.0': 1})
    assert fm.leaf_value('T5', s) == 1          # input on, remaining 0 -> elapsed
    s2 = snap({})
    assert fm.leaf_value('T5', s2) == 0
    print('all parser tests passed')


if __name__ == '__main__':
    test_all()
