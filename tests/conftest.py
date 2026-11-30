import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
sys.path.insert(0, str(TESTS))

SAMPLES = TESTS / "samples"
XSD = TESTS / "xsd" / "archimate3_Model.xsd"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """LLM retries back off with time.sleep; don't wait in tests."""
    import archimport.llm

    monkeypatch.setattr(archimport.llm.time, "sleep", lambda s: None)
    archimport.llm._NO_JSON_MODE.clear()
