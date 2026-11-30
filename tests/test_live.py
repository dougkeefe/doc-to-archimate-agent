"""Opt-in: run against a real model, configured the same way as the CLI. Costs money on hosted APIs.

    ANTHROPIC_API_KEY=... pytest -m live
    OPENAI_API_KEY=... LLM_MODEL=<model id> pytest -m live
    LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=llama3.1:70b pytest -m live
"""

import json
import os

import pytest
from lxml import etree

from archimport.__main__ import main
from conftest import SAMPLES, XSD

pytestmark = pytest.mark.live


@pytest.mark.skipif(
    not any(os.environ.get(v) for v in ("LLM_PROVIDER", "LLM_BASE_URL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")),
    reason="no LLM configured (set ANTHROPIC_API_KEY, OPENAI_API_KEY + LLM_MODEL, or LLM_BASE_URL + LLM_MODEL)",
)
def test_live_samples(tmp_path):
    code = main([str(SAMPLES), "Live test", "--home", str(tmp_path)])
    assert code in (0, 2)
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(etree.parse(str(tmp_path / "live-test.xml")))
    totals = json.loads((tmp_path / ".live-test" / "run.json").read_text())["totals"]
    assert totals["chunks"] > totals["chunks_failed"]

    # A rerun on unchanged documents hits the cache and makes no calls
    assert main([str(SAMPLES), "Live test", "--home", str(tmp_path)]) == code
    assert json.loads((tmp_path / ".live-test" / "run.json").read_text())["totals"]["llm_calls"] == 0
