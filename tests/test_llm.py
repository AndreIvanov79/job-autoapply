import asyncio

import pytest

from autoapply import cli_llm
from autoapply.llm import LLM, parse_json


def test_parse_json():
    assert parse_json("<think>hm</think>```json\n{\"a\": 1}\n```") == {"a": 1}
    assert parse_json("text {\"b\": [1, 2]} tail") == {"b": [1, 2]}


def test_routing_per_tier_and_providers(monkeypatch):
    llm = LLM({"fast": "qwen3.8-flash", "smart": "openrouter/anthropic/claude-sonnet-4.5",
               "agent": "ollama/qwen2.5vl", "fallback": "codex/"},
              api_base="https://dashscope.example/v1", api_key="k",
              endpoints={"smart": ("", "or-key")})
    name, kw = llm._route("qwen3.8-flash", "fast")
    assert name == "openai/qwen3.8-flash" and kw["api_base"] == "https://dashscope.example/v1" and kw["api_key"] == "k"
    name, kw = llm._route("openrouter/anthropic/claude-sonnet-4.5", "smart")
    assert name == "openrouter/anthropic/claude-sonnet-4.5" and kw == {"api_key": "or-key"}
    name, kw = llm._route("ollama/qwen2.5vl", "agent")
    assert name == "ollama_chat/qwen2.5vl" and kw["api_base"] == "http://localhost:11434"
    monkeypatch.setenv("OLLAMA_API_BASE", "http://gpu:11434")
    assert llm._route("ollama/qwen2.5vl", "agent")[1]["api_base"] == "http://gpu:11434"
    assert any("subscription CLI" in line for line in llm.describe())


def test_from_config_reads_tier_endpoints(make_cfg):
    cfg = make_cfg(env={"LLM_FAST_MODEL": "deepseek-chat", "LLM_FAST_API_BASE": "https://api.deepseek.com/v1",
                        "LLM_FAST_API_KEY": "ds", "LLM_FALLBACK_MODEL": "openai/gpt-5-mini"})
    llm = LLM.from_config(cfg)
    assert llm.models["fast"] == "deepseek-chat"
    assert llm._route("deepseek-chat", "fast")[1]["api_base"] == "https://api.deepseek.com/v1"
    assert llm.fallback == "openai/gpt-5-mini"


def test_fallback_on_subscription_limit():
    llm = LLM({"fast": "x", "smart": "claude-code/sonnet", "agent": "x", "fallback": "openai/gpt-5-mini"})
    calls = []

    async def fake_call(model, tier, *a):
        calls.append(model)
        if model.startswith("claude-code"):
            raise cli_llm.CliLimit("claude: 5-hour limit reached")
        return "ok"

    llm._call = fake_call
    assert asyncio.run(llm.chat("smart", "s", "u")) == "ok"
    assert asyncio.run(llm.chat("smart", "s", "u")) == "ok"
    assert calls == ["claude-code/sonnet", "openai/gpt-5-mini", "openai/gpt-5-mini"]  # the limited model is skipped


def test_no_fallback_raises():
    llm = LLM({"fast": "x", "smart": "y", "agent": "z"})

    async def boom(*a):
        raise RuntimeError("down")

    llm._call = boom
    with pytest.raises(RuntimeError):
        asyncio.run(llm.chat("fast", "s", "u"))


def test_cli_limit_detection():
    assert isinstance(cli_llm._fail("claude: Claude AI usage limit reached|1700000000"), cli_llm.CliLimit)
    assert isinstance(cli_llm._fail("claude: You've hit your 5-hour limit · resets 12:20pm (Europe/Bucharest)"),
                      cli_llm.CliLimit)
    assert isinstance(cli_llm._fail("codex: You've hit your usage limit. Try again later"), cli_llm.CliLimit)
    assert not isinstance(cli_llm._fail("codex: no answer (exit code 1)"), cli_llm.CliLimit)
    assert cli_llm.split_model("codex/") == ("codex", "")
    assert cli_llm.split_model("openai/gpt-5") is None
