import logging

import pytest

from archimport.__main__ import main
from archimport.config import ConfigError, load_config

BASE = {"LLM_BASE_URL": "http://localhost:11434/v1/", "LLM_MODEL": "llama3.1:70b"}


def test_defaults():
    cfg = load_config(BASE)
    assert cfg.base_url == "http://localhost:11434/v1"
    assert (cfg.temperature, cfg.timeout_s, cfg.json_mode, cfg.chunk_chars) == (0.0, 120.0, True, 12000)
    assert cfg.api_key == ""


def test_optional_values():
    cfg = load_config({**BASE, "LLM_TEMPERATURE": "0.2", "LLM_TIMEOUT_S": "300",
                       "LLM_JSON_MODE": "false", "CHUNK_CHARS": "8000", "LLM_API_KEY": "s3cret"})
    assert (cfg.temperature, cfg.timeout_s, cfg.json_mode, cfg.chunk_chars) == (0.2, 300.0, False, 8000)


@pytest.mark.parametrize("missing", ["LLM_BASE_URL", "LLM_MODEL"])
def test_missing_required(missing):
    env = dict(BASE)
    del env[missing]
    with pytest.raises(ConfigError, match=missing):
        load_config(env)


@pytest.mark.parametrize("name,value", [("CHUNK_CHARS", "abc"), ("CHUNK_CHARS", "10"),
                                         ("LLM_JSON_MODE", "maybe"), ("LLM_TIMEOUT_S", "0")])
def test_bad_values(name, value):
    with pytest.raises(ConfigError, match=name):
        load_config({**BASE, name: value})


def test_dry_run_does_not_need_llm_settings():
    assert load_config({}, require_llm=False).chunk_chars == 12000


def test_api_key_never_in_repr():
    cfg = load_config({**BASE, "LLM_API_KEY": "s3cret-token"})
    assert "s3cret-token" not in repr(cfg)
    assert "s3cret-token" not in str(cfg)


def test_cli_missing_env_exits_1(tmp_path, capsys):
    assert main(["tests/samples", "--out", str(tmp_path)], env={}) == 1
    err = capsys.readouterr().err
    assert "LLM_BASE_URL" in err and "LLM_MODEL" in err


def test_cli_missing_input_exits_1(tmp_path):
    assert main([str(tmp_path / "nope"), "--out", str(tmp_path)], env=BASE) == 1


def test_cli_bad_aliases_file_exits_1(tmp_path):
    assert main(["tests/samples", "--aliases", str(tmp_path / "nope.csv"), "--out", str(tmp_path)], env=BASE) == 1


def test_discover_skips_hidden_and_lock_files(tmp_path):
    from archimport.__main__ import discover

    (tmp_path / "sub").mkdir()
    (tmp_path / ".cache").mkdir()
    for name in ["a.docx", "sub/b.PDF", "~$a.docx", ".hidden.pdf", ".cache/c.pdf", "notes.txt"]:
        (tmp_path / name).write_bytes(b"")
    assert [name for _, name in discover([str(tmp_path)])] == ["a.docx", "sub/b.PDF"]


def test_discover_rejects_unsupported_file(tmp_path):
    from archimport.__main__ import discover

    f = tmp_path / "x.doc"
    f.write_bytes(b"")
    with pytest.raises(ConfigError, match="unsupported"):
        discover([str(f)])
