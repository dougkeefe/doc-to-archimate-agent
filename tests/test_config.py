import logging

import pytest

from archimport.__main__ import main
from archimport.config import ConfigError, load_config

BASE = {"LLM_BASE_URL": "http://localhost:11434/v1/", "LLM_MODEL": "llama3.1:70b"}


def test_defaults():
    cfg = load_config(BASE)
    assert cfg.base_url == "http://localhost:11434/v1"
    assert cfg.provider == "openai-compatible"
    assert (cfg.temperature, cfg.timeout_s, cfg.json_mode, cfg.chunk_chars) == (0.0, 300.0, True, 12000)
    assert (cfg.max_tokens, cfg.effort, cfg.concurrency, cfg.temperature_set) == (16000, "", 1, False)
    assert cfg.api_key == ""


def test_optional_values():
    cfg = load_config({**BASE, "LLM_TEMPERATURE": "0.2", "LLM_TIMEOUT_S": "300",
                       "LLM_JSON_MODE": "false", "CHUNK_CHARS": "8000", "LLM_API_KEY": "s3cret",
                       "LLM_MAX_TOKENS": "4000", "LLM_EFFORT": "High", "LLM_CONCURRENCY": "8"})
    assert (cfg.temperature, cfg.timeout_s, cfg.json_mode, cfg.chunk_chars) == (0.2, 300.0, False, 8000)
    assert (cfg.max_tokens, cfg.effort, cfg.concurrency, cfg.temperature_set) == (4000, "high", 8, True)


def test_local_server_model_may_be_left_out():
    # the CLI then asks the server for its model (llm.list_models)
    assert load_config({"LLM_BASE_URL": "http://localhost:11434/v1"}).model == ""


def test_nothing_configured():
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY, OPENAI_API_KEY, or LLM_BASE_URL"):
        load_config({"LLM_MODEL": "m"})


def test_openai_compatible_needs_base_url():
    with pytest.raises(ConfigError, match="LLM_BASE_URL"):
        load_config({"LLM_PROVIDER": "openai-compatible", "LLM_MODEL": "m"})


# ---------------------------------------------------------------- providers


def test_anthropic_from_its_key():
    cfg = load_config({"ANTHROPIC_API_KEY": "sk-ant"})
    assert cfg.provider == "anthropic"
    assert cfg.base_url == "https://api.anthropic.com/v1"
    assert cfg.model == "claude-sonnet-5-5"
    assert cfg.api_key == "sk-ant"


def test_openai_from_its_key():
    cfg = load_config({"OPENAI_API_KEY": "sk-oa"})
    assert (cfg.provider, cfg.base_url, cfg.model, cfg.api_key) == (
        "openai", "https://api.openai.com/v1", "gpt-6.1-sol", "sk-oa")
    assert load_config({"OPENAI_API_KEY": "sk-oa", "LLM_MODEL": "some-model"}).model == "some-model"


@pytest.mark.parametrize("env,expected", [
    ({"ANTHROPIC_API_KEY": "k"}, (600_000, 4, 64_000)),
    ({"OPENAI_API_KEY": "k"}, (600_000, 4, 64_000)),
    ({"LLM_BASE_URL": "http://localhost:11434/v1"}, (12_000, 1, 16_000)),
    ({"ANTHROPIC_API_KEY": "k", "CHUNK_CHARS": "9000", "LLM_CONCURRENCY": "2"}, (9000, 2, 64_000)),
])
def test_provider_dependent_defaults(env, expected):
    cfg = load_config(env)
    assert (cfg.chunk_chars, cfg.concurrency, cfg.max_tokens) == expected


def test_dry_run_uses_the_providers_chunk_size():
    assert load_config({"ANTHROPIC_API_KEY": "k"}, require_llm=False).chunk_chars == 600_000


def test_anthropic_key_wins_over_openai_key_when_inferring():
    assert load_config({"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o"}).provider == "anthropic"


def test_base_url_means_openai_compatible_and_hosted_keys_are_not_sent_there():
    cfg = load_config({**BASE, "ANTHROPIC_API_KEY": "sk-ant", "OPENAI_API_KEY": "sk-oa"})
    assert cfg.provider == "openai-compatible"
    assert cfg.api_key == ""


def test_explicit_provider_with_base_url_override_and_llm_api_key():
    cfg = load_config({"LLM_PROVIDER": "Anthropic", "LLM_BASE_URL": "https://gateway.example/v1/",
                       "LLM_API_KEY": "tok", "ANTHROPIC_API_KEY": "ignored", "LLM_MODEL": "claude-opus-5-5"})
    assert (cfg.provider, cfg.base_url, cfg.api_key, cfg.model) == (
        "anthropic", "https://gateway.example/v1", "tok", "claude-opus-5-5")


@pytest.mark.parametrize("provider,key_var", [("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY")])
def test_hosted_provider_needs_a_key(provider, key_var):
    with pytest.raises(ConfigError, match=key_var):
        load_config({"LLM_PROVIDER": provider, "LLM_MODEL": "m"})


def test_unknown_provider():
    with pytest.raises(ConfigError, match="LLM_PROVIDER"):
        load_config({**BASE, "LLM_PROVIDER": "gemini"})


@pytest.mark.parametrize("name,value", [("CHUNK_CHARS", "abc"), ("CHUNK_CHARS", "10"),
                                         ("LLM_JSON_MODE", "maybe"), ("LLM_TIMEOUT_S", "0"),
                                         ("LLM_CONCURRENCY", "0"), ("LLM_CONCURRENCY", "33"),
                                         ("LLM_MAX_TOKENS", "10"), ("LLM_EFFORT", "extreme")])
def test_bad_values(name, value):
    with pytest.raises(ConfigError, match=name):
        load_config({**BASE, name: value})


def test_dry_run_does_not_need_llm_settings():
    assert load_config({}, require_llm=False).chunk_chars == 12000


def test_api_key_never_in_repr():
    for cfg in (load_config({**BASE, "LLM_API_KEY": "s3cret-token"}),
                load_config({"ANTHROPIC_API_KEY": "s3cret-token"})):
        assert "s3cret-token" not in repr(cfg)
        assert "s3cret-token" not in str(cfg)


def test_cli_missing_env_exits_1(tmp_path, capsys):
    assert main(["tests/samples", "--home", str(tmp_path)], env={}) == 1
    err = capsys.readouterr().err
    assert "ANTHROPIC_API_KEY" in err and "OPENAI_API_KEY" in err and "LLM_BASE_URL" in err


def test_cli_missing_input_exits_1(tmp_path):
    assert main([str(tmp_path / "nope"), "--home", str(tmp_path)], env=BASE) == 1


def test_cli_bad_aliases_file_exits_1(tmp_path):
    assert main(["tests/samples", "--aliases", str(tmp_path / "nope.csv"), "--home", str(tmp_path)], env=BASE) == 1


def test_discover_skips_hidden_and_lock_files(tmp_path):
    from archimport.__main__ import discover

    (tmp_path / "sub").mkdir()
    (tmp_path / ".cache").mkdir()
    for name in ["a.docx", "sub/b.PDF", "~$a.docx", ".hidden.pdf", ".cache/c.pdf", "notes.txt"]:
        (tmp_path / name).write_bytes(b"")
    assert [name for _, name in discover([str(tmp_path)])] == ["a.docx", "b.PDF"]


def test_discover_names_documents_by_file_name_unless_they_clash(tmp_path):
    from archimport.__main__ import discover

    for name in ["x/design.docx", "y/design.docx", "y/other.pdf"]:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(b"")
    assert [n for _, n in discover([str(tmp_path)])] == ["other.pdf", "x/design.docx", "y/design.docx"]
    assert [n for _, n in discover([str(tmp_path / "y" / "other.pdf")])] == ["other.pdf"]


def test_discover_rejects_unsupported_file(tmp_path):
    from archimport.__main__ import discover

    f = tmp_path / "x.doc"
    f.write_bytes(b"")
    with pytest.raises(ConfigError, match="unsupported"):
        discover([str(f)])
