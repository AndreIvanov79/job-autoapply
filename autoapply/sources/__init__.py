"""Vacancy sources — see base.py for the SOURCES format."""
from __future__ import annotations

import logging
import os

from .. import plugins
from .base import Item, Source, parse_spec
from .telegram import HirifySource, TelegramChannelSource, extract_urls
from .web import AtsSource, HhSource, RssSource

log = logging.getLogger("sources")

__all__ = ["Item", "Source", "build_sources", "parse_spec", "extract_urls", "HirifySource", "KINDS"]

KINDS = {
    "hirify": HirifySource,
    "telegram": TelegramChannelSource,
    "tg": TelegramChannelSource,
    "rss": RssSource,
    "hh": HhSource,
    "greenhouse": lambda app, target, opts: AtsSource(app, target, opts, kind="greenhouse"),
    "lever": lambda app, target, opts: AtsSource(app, target, opts, kind="lever"),
    "ashby": lambda app, target, opts: AtsSource(app, target, opts, kind="ashby"),
}


def spec_from_config(cfg) -> str | list:
    env = (os.environ.get("SOURCES") or "").strip()
    if env:
        return env
    if cfg.get("sources"):
        return cfg.get("sources")
    return f"hirify:{cfg.telegram.source_chat}"


def build_sources(app) -> list[Source]:
    kinds = {**KINDS, **plugins.get().source_kinds}
    out: list[Source] = []
    seen = set()
    for kind, target, opts in parse_spec(spec_from_config(app.cfg)):
        factory = kinds.get(kind)
        if factory is None:
            log.warning("unknown source kind %r (known: %s)", kind, ", ".join(sorted(kinds)))
            continue
        src = factory(app, target, opts)
        if src.name in seen:
            continue
        seen.add(src.name)
        out.append(src)
    return out
