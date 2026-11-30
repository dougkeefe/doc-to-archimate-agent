import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
sys.path.insert(0, str(TESTS))

SAMPLES = TESTS / "samples"
XSD = TESTS / "xsd" / "archimate3_Model.xsd"


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """LLM retries back off by sleeping; record the waits instead of waiting."""
    import archimport.llm

    waits: list[float] = []
    monkeypatch.setattr(archimport.llm, "_sleep", waits.append)
    monkeypatch.setattr(archimport.llm, "_warned_temperature", False)
    archimport.llm._UNSUPPORTED.clear()
    return waits
