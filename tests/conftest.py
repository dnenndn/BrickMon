import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))


@pytest.fixture(autouse=True)
def _plant_power_reset():
    """The plant power watch is shared by all engines of a process: start every test with an empty one."""
    from core.plantpower import PLANT
    PLANT.reset()
    yield
    PLANT.reset()
