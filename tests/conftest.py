import os
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENV_PREFIXES = ("LLM_", "SEARCH_LLM_", "SOURCES", "BRAVE_", "TAVILY_", "UI_LANG", "AGENT_MODE", "AUTOAPPLY_PLUGINS",
                "CV_PATH", "HH_", "OLLAMA_", "OPENROUTER_", "FINDER_MODE", "DASHSCOPE_API_KEY", "TG_")


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Tests never read the developer's .env and never load local plugins unless they ask for it."""
    for k in list(os.environ):
        if k.startswith(ENV_PREFIXES):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AUTOAPPLY_PLUGINS", "off")
    import autoapply.config as config
    import autoapply.i18n as i18n
    import autoapply.plugins as plugins

    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    plugins._HOOKS = None
    i18n.set_lang("en")
    yield
    plugins._HOOKS = None
    i18n.set_lang("en")


@pytest.fixture
def make_cfg(tmp_path, monkeypatch):
    def make(extra: dict | None = None, env: dict | None = None):
        from autoapply.config import load_config

        cv = tmp_path / "cv"
        cv.mkdir(exist_ok=True)
        monkeypatch.setenv("TG_API_ID", "1")
        monkeypatch.setenv("TG_API_HASH", "x")
        monkeypatch.setenv("TG_BOT_TOKEN", "x")
        monkeypatch.setenv("CV_PATH", str(cv))
        for k, v in (env or {}).items():
            monkeypatch.setenv(k, v)
        data = {
            "db_file": str(tmp_path / "t.db"), "log_file": str(tmp_path / "t.log"),
            "answers_file": str(tmp_path / "answers.yaml"), "profile_file": str(tmp_path / "profile.yaml"),
            "telegram": {"session": str(tmp_path / "u"), "bot_session": str(tmp_path / "b")},
            "matching": {"exclude_stacks": ["php", "go"], "js_only_requires": ["java", "python"],
                         "exclude_industries": ["gaming", "crypto"]},
            "llm": {"api_base": "http://llm.invalid/v1"},
        }
        for k, v in (extra or {}).items():
            if isinstance(v, dict) and isinstance(data.get(k), dict):
                data[k].update(v)
            else:
                data[k] = v
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        return load_config(path)
    return make


@pytest.fixture
def cfg(make_cfg):
    return make_cfg()
