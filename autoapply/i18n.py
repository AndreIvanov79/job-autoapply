"""Interface language for Telegram messages and button labels.

Strings in the code are English; translations live in ``autoapply/locales/<lang>.json`` as
``{"English text {name}": "Translated text {name}"}``. Missing translations fall back to English.

The language is chosen with ``UI_LANG`` in .env (``en`` / ``ru``) or ``ui.lang`` in config.yaml and can be
switched at runtime with the ``/lang`` command.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("i18n")

LOCALES = Path(__file__).resolve().parent / "locales"
LANG_NAMES = {"en": "English", "ru": "Russian"}

_lang = "en"
_catalog: dict[str, str] = {}
_extra: dict[str, dict[str, str]] = {}  # translations registered by plugins: lang → {msgid: text}


def available() -> list[str]:
    return ["en"] + sorted(p.stem for p in LOCALES.glob("*.json"))


def set_lang(lang: str | None) -> str:
    """Switches the interface language; unknown languages fall back to English."""
    global _lang, _catalog
    lang = (lang or "en").strip().lower()[:5] or "en"
    if lang != "en" and not (LOCALES / f"{lang}.json").exists():
        log.warning("no translation for UI language %r — using English", lang)
        lang = "en"
    catalog = {}
    if lang != "en":
        try:
            catalog = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
        except Exception as e:  # a broken translation file must not stop the bot
            log.warning("cannot read %s.json: %s — using English", lang, e)
            lang = "en"
    _lang, _catalog = lang, {**_extra.get(lang, {}), **catalog}
    return lang


def add_translations(lang: str, mapping: dict[str, str]) -> None:
    """Lets plugins ship their own translations."""
    _extra.setdefault(lang, {}).update(mapping)
    if lang == _lang:
        _catalog.update({k: v for k, v in mapping.items() if k not in _catalog})


def lang() -> str:
    return _lang


def lang_name() -> str:
    """Language name for LLM prompts ("write the reason in Russian")."""
    return LANG_NAMES.get(_lang, "English")


def t(msg: str, /, **kw) -> str:
    """Translates a message and fills ``{placeholders}``."""
    text = _catalog.get(msg, msg)
    if kw:
        try:
            return text.format(**kw)
        except (KeyError, IndexError, ValueError):
            return msg.format(**kw)  # a translation with a wrong placeholder must not crash the bot
    return text


def init_from_config(cfg) -> str:
    ui = cfg.get("ui") or {}
    return set_lang(os.environ.get("UI_LANG") or ui.get("lang") or "en")
