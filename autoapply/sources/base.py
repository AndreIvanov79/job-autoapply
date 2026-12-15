"""Vacancy sources: where the bot takes vacancies from.

Configured with SOURCES in .env (or `sources:` in config.yaml) — entries separated by ";" or new lines,
each "kind:target[,target…]":

  hirify:@hirifyme_bot                 the hirify.me Telegram bot (its messages, buttons and vacancy pages)
  telegram:@jobs_channel,@other_chat   any Telegram channels / chats you can read; AI picks out the vacancies
                                       (one post may hold several)
  rss:https://example.com/jobs.rss     RSS / Atom feeds of job boards
  greenhouse:gitlab,stripe             public job boards of companies on Greenhouse / Lever / Ashby
  lever:palantir   ashby:linear
  hh:text=python developer&area=1      hh.ru API (needs HH_ACCESS_TOKEN of a registered hh.ru application)

Without SOURCES the bot reads the hirify bot chat from telegram.source_chat (the behaviour of older versions).
Read sources' terms of use: the bot only reads what your accounts can read and only through official APIs/feeds.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..config import ROOT

if TYPE_CHECKING:  # pragma: no cover
    from ..app import App

log = logging.getLogger("sources")

STATE_FILE = ROOT / "data" / "sources_state.json"


@dataclass
class Item:
    """One vacancy from a source."""
    ext_id: str  # unique within the source
    text: str
    urls: list[str] = field(default_factory=list)
    title: str = ""
    company: str = ""
    url: str = ""  # the posting itself
    location: str = ""
    published: float = 0.0  # epoch seconds, 0 — unknown
    tg_msg_id: int | None = None  # the hirify bot message (its buttons are pressed later)
    meta: dict = field(default_factory=dict)

    def full_text(self) -> str:
        if not self.title:
            return self.text
        head = [self.title]
        sub = " · ".join(x for x in (self.company, self.location) if x)
        if sub:
            head.append(sub)
        if self.url:
            head.append(self.url)
        return "\n".join(head) + "\n\n" + self.text


class Source:
    kind = ""
    polling = False  # polled on a timer (API / RSS / channels) rather than pushed by Telegram events
    statuses_paywalled: tuple[str, ...] = ()  # page statuses meaning "contacts are behind the source's paywall"

    def __init__(self, app: "App", target: str, opts: dict | None = None):
        self.app = app
        self.target = target.strip()
        self.opts = opts or {}
        self.name = f"{self.kind}:{self.target}"
        self.error = ""
        f = app.cfg.get("source_filter") or {}
        self.include = [w.lower() for w in (self.opts.get("include") or f.get("include") or []) if w]
        self.exclude = [w.lower() for w in (self.opts.get("exclude") or f.get("exclude") or []) if w]
        self.max_age_days = float(self.opts.get("max_age_days") or f.get("max_age_days") or 14)
        self.max_new = int(self.opts.get("max_new_per_poll") or f.get("max_new_per_poll") or 20)
        self.interval = 60 * float(self.opts.get("interval_min") or f.get("poll_interval_min") or 30)

    def __repr__(self):
        return f"<{type(self).__name__} {self.name}>"

    # ---- lifecycle ----
    async def start(self) -> None:
        """Called once after Telegram login (resolve chats, register event handlers)."""

    async def poll(self) -> list[Item]:
        """New items since the last poll (polling sources)."""
        return []

    async def backfill(self, limit: int) -> int:
        """Re-reads the last `limit` messages (Telegram sources). → how many were taken."""
        return 0

    def describe(self) -> str:
        return self.name + (f" ⚠ {self.error}" if self.error else "")

    # ---- per-vacancy hooks (overridden by sources that support them) ----
    async def reveal_contacts(self, v: dict) -> dict | None:
        return None

    async def mark_applied(self, v: dict) -> None:
        return None

    # ---- helpers ----
    def wanted(self, item: Item) -> bool:
        """The keyword and age filter of source_filter."""
        hay = f"{item.title}\n{item.text}".lower()
        title = (item.title or item.text[:200]).lower()
        if self.include and not any(_word_in(w, title) or _word_in(w, hay[:3000]) for w in self.include):
            return False
        if self.exclude and any(_word_in(w, title) for w in self.exclude):
            return False
        if item.published and self.max_age_days and time.time() - item.published > self.max_age_days * 86400:
            return False
        return True

    def state(self) -> dict:
        return load_state().get(self.name, {})

    def save_state(self, **values) -> None:
        data = load_state()
        data.setdefault(self.name, {}).update(values)
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_FILE)


def _word_in(word: str, text: str) -> bool:
    return re.search(rf"(?<![\w+#]){re.escape(word)}(?![\w+#])", text) is not None


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def parse_spec(spec) -> list[tuple[str, str, dict]]:
    """SOURCES text or the config list → [(kind, target, options)]."""
    entries: list = []
    if isinstance(spec, str):
        entries = [e.strip() for e in re.split(r"[;\n]", spec) if e.strip() and not e.strip().startswith("#")]
    else:
        entries = list(spec or [])
    out = []
    for e in entries:
        opts: dict = {}
        if isinstance(e, dict):
            opts = {k: v for k, v in e.items() if k not in ("kind", "target", "targets")}
            kind = str(e.get("kind") or "").strip().lower()
            targets = e.get("targets") or e.get("target") or ""
            targets = targets if isinstance(targets, list) else [targets]
            out += [(kind, str(t).strip(), opts) for t in targets if str(t).strip()]
            continue
        kind, _, rest = str(e).partition(":")
        kind, rest = kind.strip().lower(), rest.strip()
        if not kind or not rest:
            log.warning("source %r: expected kind:target", e)
            continue
        if kind in ("hh",):  # a query string, one source
            targets = [rest]
        elif kind == "rss":  # URLs may contain commas: split only before the next URL
            targets = [x.strip() for x in re.split(r"[,\s]+(?=https?://)", rest) if x.strip()]
        else:
            targets = [x.strip() for x in rest.split(",") if x.strip()]
        out += [(kind, t, dict(opts)) for t in targets]
    return out
