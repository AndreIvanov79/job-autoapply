"""Loading config.yaml + .env with sensible defaults."""
from __future__ import annotations

import copy
import os
import re
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict = {
    "ui": {
        "lang": "en",  # language of Telegram messages: en | ru (UI_LANG in .env wins)
    },
    # where vacancies come from; SOURCES in .env wins. Empty → the hirify bot chat (telegram.source_chat).
    # Entries: "kind:target[,target…]", e.g. "telegram:@jobs_channel", "rss:https://…/feed.xml",
    # "greenhouse:gitlab,stripe", "lever:netflix", "ashby:linear", "hh:text=python&area=1" — see README.
    "sources": [],
    "source_filter": {
        # for API/RSS sources: a title or text must contain one of these words (empty — anything)
        "include": [],
        "exclude": [],  # …and none of these
        "max_age_days": 14,  # ignore postings older than this
        "max_new_per_poll": 20,  # at most this many new vacancies per source per poll
        "poll_interval_min": 30,  # how often API/RSS sources are polled
    },
    "telegram": {
        "source_chat": "hirifyme_bot",  # the hirify bot chat (used when no sources are configured)
        "session": "data/userbot",
        "bot_session": "data/controlbot",
        "phone": "",
        # how the hirify bot marks a vacancy (text of its messages; the bot writes in Russian)
        "vacancy_marker": "По фильтру",
        "vacancy_buttons": "Подробнее|Показать контакт|Сохранить отклик",
        # hirify service messages that are not vacancies (regular expression)
        "not_vacancy": r"компания-источник|подходят вакансии:\s*\d",
        # press "Show contacts" under a vacancy and take the recruiter's contact from the reply
        "reveal_contacts": True,
        "contacts_button": "контакт",
        # after sending, press "Save application" so it is also marked in hirify
        "mark_applied": False,
        "applied_button": "Сохранить отклик",
    },
    "llm": {
        # OpenAI-compatible server (Qwen/DashScope, DeepSeek, vLLM, LM Studio…). Empty — models with a provider
        # prefix ("anthropic/…", "openai/…", "gemini/…", "openrouter/…", "ollama/…") go to their providers.
        # Per-tier servers: LLM_FAST_API_BASE / LLM_FAST_API_KEY etc. in .env.
        "api_base": "",
        "fast_model": "qwen3.8-flash",   # scoring, original search, resume summaries
        "smart_model": "qwen3.7-plus",   # resume tailoring, cover letters
        "agent_model": "qwen3.7-plus",   # drives the browser; must understand images if vision: true
        # used when the main model hits a usage limit / quota / is unavailable (e.g. a subscription limit)
        "fallback_model": "",
        "vision": True,
        "thinking": False,  # Qwen thinking mode (enable_thinking): slower and more expensive
        "extra_body": {},   # any extra request parameters
        "max_tokens": 4000,
    },
    "resumes": {
        "folder": "~/CV",  # overridden by CV_PATH in .env; a file or a folder
        "tailor": "auto",  # auto | always | never
        "output_folder": "data/tailored",
        "file_name": "",  # file name when sending, default "<First_Last>_CV.pdf"
    },
    "matching": {
        "apply_threshold": 70,
        "notify_threshold": 50,
        "daily_limit": 25,
        "rescore_with_page": True,
        "notify_queued": True,
        # never offered (skipped silently)
        "exclude_stacks": [],  # main stack, e.g. [php, go]
        "js_only_requires": [],  # JS/TS-only roles (Node, React, Angular…) only together with e.g. [java, python]
        "js_only_applies_to_qa": False,  # also exclude QA roles whose tests are JS/TS-only (Playwright, Cypress)
        "exclude_industries": [],  # e.g. [gaming, crypto]
    },
    "apply": {
        "max_pending_approvals": 3,
        "telegram_contacts": True,
        "prefer": "telegram",  # when there is both a Telegram contact and a link: telegram | site
        "linkedin": "skip",  # allow | skip — LinkedIn's terms forbid automation, see README
        "skip_domains": [],
        "one_click_domains": ["hh.ru", "hh.kz", "hh.uz", "rabota.by", "hirify.me",
                              "career.habr.com", "superjob.ru", "getmatch.ru"],
        "ask_user_timeout_min": 60,
        # how many minutes the bot may spend on one vacancy (not counting waiting for your answers),
        # then it skips it and takes the next one; 0 — no limit
        "vacancy_timeout_min": 8,
        "keep_human_tabs": 3,  # how many "needs help" tabs stay open while the bot works on
        "hold_min": 15,  # how long the bot pauses after "🙋 I'll help now"
    },
    "browser": {
        "profile_dir": "data/browser-profile",
        "headless": False,
        "channel": "",  # "" = bundled Chromium, "chrome" = installed Google Chrome
        "max_steps": 45,
        "slow_mo_ms": 120,
        "vision_marks": True,
        # sites that answer "429 Too Many Requests": at most one navigation per N seconds;
        # after a 429 the bot pauses and retries the vacancy later
        "host_min_interval": {"hirify.me": 20},
    },
    "finder": {
        # search the web for the original posting when the source gave no contact or link:
        # missing — only then; always — always look for the original first; never
        "mode": "missing",
        "provider": "auto",  # auto | brave | tavily | <plugin provider>
        "min_confidence": 0.65,
        "extra_exclude_domains": [],
        "ats_lookup": True,  # look the company up on public Greenhouse/Lever/Ashby job boards
        # optional model with built-in web search (key only in .env: SEARCH_LLM_API_KEY). Empty — skipped.
        "search_model": "",  # overridden by SEARCH_LLM_MODEL
        "search_api_base": "",  # overridden by SEARCH_LLM_API_BASE
        "search_timeout_s": 150,
    },
    "agent": {
        # bot — the bot scores vacancies, tailors resumes and fills forms itself (models from llm);
        # external — the bot only collects vacancies and sends queued Telegram messages,
        #            the work is done by an external agent (Claude, Codex, …) via the MCP server: ./run.sh mcp
        "mode": "bot",
    },
    "plugins": {
        "enabled": True,  # load plugins from ./private and ./plugins (AUTOAPPLY_PLUGINS=off disables)
    },
    "profile_file": "profile.yaml",
    "answers_file": "data/answers.yaml",
    "db_file": "data/autoapply.db",
    "log_file": "data/autoapply.log",
}


class Node(dict):
    """dict with attribute access: cfg.llm.fast_model."""

    def __getattr__(self, key):
        try:
            value = self[key]
        except KeyError as e:
            raise AttributeError(key) from e
        return Node(value) if isinstance(value, dict) else value


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def resolve_path(p: str | os.PathLike) -> Path:
    path = Path(os.path.expanduser(str(p)))
    return path if path.is_absolute() else (ROOT / path)


class Config(Node):
    @property
    def tg_api_id(self) -> int:
        return int(os.environ.get("TG_API_ID") or 0)

    @property
    def tg_api_hash(self) -> str:
        return os.environ.get("TG_API_HASH", "")

    @property
    def tg_bot_token(self) -> str:
        return os.environ.get("TG_BOT_TOKEN", "")

    @property
    def llm_api_key(self) -> str:
        return os.environ.get("LLM_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or ""

    def path(self, dotted: str) -> Path:
        node = self
        for part in dotted.split("."):
            node = node[part]
        return resolve_path(node)


def load_config(path: str | os.PathLike = "config.yaml") -> Config:
    load_dotenv(ROOT / ".env")
    cfg_path = resolve_path(path)
    user = {}
    if cfg_path.exists():
        user = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg = Config(_merge(DEFAULTS, user))
    _apply_env(cfg)
    (ROOT / "data").mkdir(exist_ok=True)
    from .i18n import init_from_config

    init_from_config(cfg)
    return cfg


def set_env_var(name: str, value: str, path: Path | None = None):
    """Writes NAME=value to .env: replaces the NAME=… line (also a commented one) or appends it.
    Other lines and comments are kept."""
    path = path or ROOT / ".env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    rx = re.compile(rf"^\s*#?\s*{re.escape(name)}\s*=")
    active = [i for i, line in enumerate(lines) if rx.match(line) and not line.lstrip().startswith("#")]
    commented = [i for i, line in enumerate(lines) if rx.match(line) and line.lstrip().startswith("#")]
    target = active[0] if active else (commented[0] if commented else None)
    if target is None:
        lines.append(f"{name}={value}")
    else:
        lines[target] = f"{name}={value}"
        for i in active[1:]:  # duplicates below the first line would override the value
            lines[i] = "# " + lines[i]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)
    os.environ[name] = value


# .env wins over config.yaml: variable → (section, key)
ENV_OVERRIDES = {
    "CV_PATH": ("resumes", "folder"),
    "LLM_API_BASE": ("llm", "api_base"),
    "LLM_FAST_MODEL": ("llm", "fast_model"),
    "LLM_SMART_MODEL": ("llm", "smart_model"),
    "LLM_AGENT_MODEL": ("llm", "agent_model"),
    "LLM_FALLBACK_MODEL": ("llm", "fallback_model"),
    "AGENT_MODE": ("agent", "mode"),
    "UI_LANG": ("ui", "lang"),
    "FINDER_MODE": ("finder", "mode"),
    "BROWSER_HEADLESS": ("browser", "headless"),
}


def _apply_env(cfg: dict) -> None:
    for var, (section, key) in ENV_OVERRIDES.items():
        value = (os.environ.get(var) or "").strip().strip('"').strip("'")
        if value:
            cfg[section][key] = value.lower() in ("1", "true", "yes", "да") if key == "headless" else value
    if cfg["finder"].get("mode") == "locked":  # old name of "missing"
        cfg["finder"]["mode"] = "missing"
    if not cfg["llm"].get("agent_model"):
        cfg["llm"]["agent_model"] = cfg["llm"]["smart_model"]


def load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


IDENTITY_KEYS = ("full_name", "full_name_latin", "email", "phone", "telegram", "linkedin_url", "github_url",
                 "portfolio_url", "preferences")


def _is_placeholder(key: str, value, template: dict) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    v = value.strip()
    if "example.com" in v or "your_username" in v or re.fullmatch(r"\+?\d*\s*\.\.\.", v):
        return True
    lines = [x.strip() for x in v.splitlines() if x.strip()]
    if lines and all(re.fullmatch(r"[^:]{1,40}:\s*\.\.\.", x) for x in lines):  # "Looking for: ..."
        return True
    t = template.get(key)
    return key in IDENTITY_KEYS and isinstance(t, str) and t.strip() == v


def clean_profile(profile: dict) -> tuple[dict, list[str]]:
    """Drops values left over from the template (the example name, you@example.com, "Looking for: ...") so that
    they never get into application forms. → (clean profile, list of placeholder fields)."""
    template = load_yaml(ROOT / "profile.example.yaml")
    clean, bad = {}, []
    for k, v in (profile or {}).items():
        if _is_placeholder(k, v, template):
            bad.append(k)
        else:
            clean[k] = v
    return clean, bad


def set_yaml_field(path: Path, key: str, value: str):
    """Changes one top-level field of a YAML file, keeping comments and other lines."""
    import json

    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    rx = re.compile(rf"^{re.escape(key)}\s*:")
    new = f"{key}: {json.dumps(value, ensure_ascii=False)}"
    for i, line in enumerate(lines):
        if rx.match(line):
            lines[i] = new
            break
    else:
        lines.append(new)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def dump_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
