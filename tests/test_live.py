"""Opt-in: run against a real OpenAI-compatible server.

    LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=llama3.1:70b pytest -m live
"""

import json
import os

import pytest
from lxml import etree

from archimport.__main__ import main
from conftest import SAMPLES, XSD

pytestmark = pytest.mark.live


@pytest.mark.skipif(not (os.environ.get("LLM_BASE_URL") and os.environ.get("LLM_MODEL")),
                    reason="LLM_BASE_URL and LLM_MODEL not set")
def test_live_samples(tmp_path):
    code = main([str(SAMPLES), "--out", str(tmp_path), "--model-name", "Live test"])
    assert code in (0, 2)
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(etree.parse(str(tmp_path / "model.xml")))
    totals = json.loads((tmp_path / "run.json").read_text())["totals"]
    assert totals["chunks_ok"] > 0

    # A rerun on unchanged documents hits the cache and makes no calls
    assert main([str(SAMPLES), "--out", str(tmp_path), "--model-name", "Live test"]) == code
    assert json.loads((tmp_path / "run.json").read_text())["totals"]["llm_calls"] == 0
