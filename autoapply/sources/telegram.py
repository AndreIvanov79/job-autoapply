"""Telegram sources: the hirify bot chat and any channels / chats the user's account can read."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from telethon import events, types

from ..i18n import t
from .base import Item, Source

log = logging.getLogger("sources.telegram")

URL_RE = re.compile(r"(https?://[^\s<>\"')\]]+|(?:www\.)?[a-z0-9-]+\.(?:me|com|ru|io|org|net|ai|dev|co)/[^\s<>\"')\]]+)",
                    re.I)
FILTER_LABEL = re.compile(r"(по\s+фильтру|by\s+filter|filter)\s*:?\s*$", re.I)
JOB_HINT = re.compile(r"(vacanc|вакан|hiring|we are looking|we're looking|ищем|требуется|нужен|join (our|the) team|"
                      r"requirements|требования|responsibilit|обязанност|salary|зарплат|з/п|\bзп\b|опыт работы|"
                      r"experience|remote|удал[её]н|офис|#job|#вакансия|developer|engineer|разработчик|"
                      r"тестировщик|\bqa\b|аналитик|analyst|designer|дизайнер|manager|менеджер)", re.I)

SPLIT_PROMPT = """You read a post from a Telegram job channel. Find the job vacancies in it.
A post may contain one vacancy, several vacancies (a digest), or none (ads, news, CV of a candidate, memes,
service messages). Return JSON:
{"vacancies": [{"title": "job title", "company": "employer or empty", "text": "the full text of THIS vacancy copied
from the post (requirements, conditions, contacts, links)", "contact": "@username, email or link to apply, or empty"}]}
Return {"vacancies": []} if the post has no vacancy. Do not invent anything."""


def _buttons(msg):
    markup = getattr(msg, "reply_markup", None)
    for row in getattr(markup, "rows", []) or []:
        yield from row.buttons


def _button_url(b) -> str | None:
    # old Telethon: KeyboardButtonUrl.url; new: KeyboardInlineButton.type.url
    return getattr(b, "url", None) or getattr(getattr(b, "type", None), "url", None)


def button_texts(msg) -> list[str]:
    return [getattr(b, "text", "") or "" for b in _buttons(msg)]


def extract_urls(msg) -> list[str]:
    """Links of a message: from the text first (the vacancy title), then from the buttons.
    A link to the subscription filter itself ("By filter: Ai-java-python") is skipped."""
    urls: list[str] = []
    text = msg.message or ""
    try:
        from telethon.helpers import add_surrogate, del_surrogate

        sur = add_surrogate(text)
        for ent, txt in msg.get_entities_text():
            before = del_surrogate(sur[max(0, ent.offset - 40): ent.offset])
            if FILTER_LABEL.search(before):
                continue
            if isinstance(ent, types.MessageEntityTextUrl):
                urls.append(ent.url)
            elif isinstance(ent, types.MessageEntityUrl):
                urls.append(txt)
    except Exception:
        pass
    urls += URL_RE.findall(text)
    for b in _buttons(msg):
        u = _button_url(b)
        if u:
            urls.append(u)
    out = []
    for u in urls:
        u = u.strip().rstrip(".,;")
        if not u.startswith(("http://", "https://", "tg://")):
            u = "https://" + u
        if u not in out:
            out.append(u)
    return out


def find_button(msg, pattern: str):
    rx = re.compile(pattern, re.I)
    for row in (getattr(msg, "buttons", None) or []):
        for b in row:
            if rx.search(b.text or "") and b.data is not None:
                return b
    return None


def chat_ref(target: str):
    """'@name', 'name', 't.me/name' or a numeric id → what Telethon accepts."""
    s = target.strip()
    s = re.sub(r"^(https?://)?t(elegram)?\.me/", "", s).strip("/")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s.lstrip("@")


def is_hirify_vacancy(msg, cfg) -> bool:
    """A vacancy (not a hirify service message)?"""
    text = msg.message or ""
    skip = cfg.telegram.not_vacancy
    if skip and re.search(skip, text, re.I):  # "🏢 A new source company…" etc.
        return False
    marker = (cfg.telegram.vacancy_marker or "").lower()
    if marker and marker in text.lower():
        return True
    btn_re = re.compile(cfg.telegram.vacancy_buttons, re.I)
    if any(btn_re.search(x) for x in button_texts(msg)):
        return True
    return not marker and (len(text.strip()) >= 60 or bool(extract_urls(msg)))


class TelegramSource(Source):
    """Base for Telegram chats read by the user's account (Telethon userbot)."""

    def __init__(self, app, target, opts=None):
        super().__init__(app, target, opts)
        self.entity = None

    async def start(self) -> None:
        try:
            self.entity = await self.app.user.get_input_entity(chat_ref(self.target))
        except Exception as e:
            self.error = t("cannot open the chat: {e}", e=e)
            log.warning("%s: %s", self.name, e)


class HirifySource(TelegramSource):
    """The hirify.me bot: its messages are vacancies matched by your hirify filters."""
    kind = "hirify"
    statuses_paywalled = ("locked",)

    def __init__(self, app, target, opts=None):
        super().__init__(app, target, opts)
        self.name = "hirify"  # the name stored in the database since the first versions
        self._reveal_until = 0.0
        self._reveal_buffer: list = []

    def is_vacancy(self, msg) -> bool:
        return is_hirify_vacancy(msg, self.app.cfg)

    async def start(self) -> None:
        await super().start()
        if self.entity is None:
            return

        @self.app.user.on(events.NewMessage(chats=self.entity, incoming=True))
        async def _new(event):
            if time.monotonic() < self._reveal_until:  # hirify's answer to "Show contacts"
                self._reveal_buffer.append(event.message)
                return
            try:
                await self.take(event.message)
            except Exception:
                log.exception("hirify ingest failed")

    async def take(self, msg, forced: bool = False) -> int | None:
        if not self.is_vacancy(msg):
            log.info("hirify message %s is not a vacancy — skipping", msg.id)
            return None
        item = Item(ext_id=str(msg.id), text=msg.message or "", urls=extract_urls(msg), tg_msg_id=msg.id)
        return await self.app.ingest_item(self, item, forced=forced)

    async def backfill(self, limit: int) -> int:
        if self.entity is None:
            return 0
        count = 0
        async for m in self.app.user.iter_messages(self.entity, limit=limit):
            if m.out:
                continue
            count += 1
            await self.take(m)
        return count

    async def message(self, v: dict):
        if not v.get("tg_msg_id") or self.entity is None:
            return None
        try:
            return await self.app.user.get_messages(self.entity, ids=v["tg_msg_id"])
        except Exception as e:
            log.warning("get hirify message %s: %s", v["tg_msg_id"], e)
            return None

    async def reveal_contacts(self, v: dict) -> dict | None:
        """Presses "Show contacts" under the vacancy in the hirify chat and collects what the bot answered."""
        from ..contacts import parse_contacts

        cfg = self.app.cfg
        if not cfg.telegram.reveal_contacts:
            return None
        msg = await self.message(v)
        btn = find_button(msg, cfg.telegram.contacts_button) if msg else None
        if not btn:
            return None
        orig_urls = set(extract_urls(msg))
        texts, urls = [], []
        self._reveal_buffer = []
        self._reveal_until = time.monotonic() + 10
        try:
            ans = await btn.click()
            if ans is not None:
                texts.append(getattr(ans, "message", None) or "")
                if getattr(ans, "url", None):
                    urls.append(ans.url)
        except Exception as e:
            log.warning("\"Show contacts\" #%s: %s", v["id"], e)
            texts.append(f"(error: {e})")
        await asyncio.sleep(6)
        try:
            edited = await self.app.user.get_messages(self.entity, ids=msg.id)
            if edited and (edited.message != msg.message or set(extract_urls(edited)) != orig_urls):
                texts.append(edited.message or "")
                urls += [u for u in extract_urls(edited) if u not in orig_urls]
        except Exception:
            pass
        while time.monotonic() < self._reveal_until:
            await asyncio.sleep(0.5)
        buffered, self._reveal_buffer = self._reveal_buffer, []
        for m in buffered:
            reply_to = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
            if self.is_vacancy(m) and reply_to != msg.id and (m.message or "") != (msg.message or ""):
                asyncio.create_task(self.take(m))  # a new vacancy, not the answer to the button
                continue
            texts.append(m.message or "")
            urls += extract_urls(m)
        raw = "\n".join(x for x in texts if x).strip()
        found = parse_contacts(raw, urls)
        found["raw"] = raw or "(the hirify bot did not answer)"
        log.info("#%s contacts: %s", v["id"], {k: found[k] for k in ("tg", "emails", "urls")})
        return found

    async def mark_applied(self, v: dict) -> None:
        if not self.app.cfg.telegram.mark_applied:
            return
        msg = await self.message(v)
        btn = find_button(msg, self.app.cfg.telegram.applied_button) if msg else None
        if btn:
            try:
                await btn.click()
            except Exception as e:
                log.warning("\"Save application\" #%s: %s", v["id"], e)


class TelegramChannelSource(TelegramSource):
    """Any channel / group: new posts are polled; AI picks the vacancies out of each post."""
    kind = "telegram"
    polling = True

    def __init__(self, app, target, opts=None):
        super().__init__(app, target, opts)
        self.interval = 60 * float(self.opts.get("interval_min") or 10)
        self.username = ""

    async def start(self) -> None:
        await super().start()
        try:
            ent = await self.app.user.get_entity(self.entity) if self.entity is not None else None
            self.username = getattr(ent, "username", "") or ""
        except Exception:
            pass

    def post_link(self, msg_id: int) -> str:
        return f"https://t.me/{self.username}/{msg_id}" if self.username else ""

    async def poll(self) -> list[Item]:
        if self.entity is None:
            await self.start()
            if self.entity is None:
                return []
        st = self.state()
        last = int(st.get("last_id") or 0)
        first_run = not last
        msgs = []
        async for m in self.app.user.iter_messages(self.entity, limit=20 if first_run else 100, min_id=last):
            msgs.append(m)
        if not msgs:
            return []
        self.save_state(last_id=max(m.id for m in msgs))
        items: list[Item] = []
        for m in sorted(msgs, key=lambda x: x.id):
            text = (m.message or "").strip()
            if first_run and m.date and time.time() - m.date.timestamp() > 2 * 86400:
                continue  # first look at the channel: only the last two days
            if len(text) < 120 or not JOB_HINT.search(text):
                continue
            items += await self.split(m, text)
        return items

    async def split(self, msg, text: str) -> list[Item]:
        urls = extract_urls(msg)
        link = self.post_link(msg.id)
        published = msg.date.timestamp() if msg.date else 0.0
        try:
            data = await self.app.llm.json("fast", SPLIT_PROMPT, text[:8000], max_tokens=3000)
            vacs = [x for x in (data.get("vacancies") or []) if isinstance(x, dict) and (x.get("text") or "").strip()]
        except Exception as e:
            log.info("%s: could not split post %s (%s) — taking it whole", self.name, msg.id, e)
            vacs = [{"title": "", "company": "", "text": text}]
        items = []
        for i, x in enumerate(vacs):
            body = x["text"].strip()
            if x.get("contact") and x["contact"] not in body:
                body += f"\nContact: {x['contact']}"
            if link:
                body += f"\n\nTelegram post: {link}"
            items.append(Item(ext_id=f"{msg.chat_id}:{msg.id}:{i}", text=body, urls=urls,
                              title=(x.get("title") or "").strip(), company=(x.get("company") or "").strip(),
                              url=link, published=published,
                              meta={"chat": self.target, "msg_id": msg.id, "post": link}))
        return items

    async def backfill(self, limit: int) -> int:
        if self.entity is None:
            return 0
        count = 0
        async for m in self.app.user.iter_messages(self.entity, limit=limit):
            text = (m.message or "").strip()
            if len(text) < 120 or not JOB_HINT.search(text):
                continue
            for item in await self.split(m, text):
                count += 1
                await self.app.ingest_item(self, item)
        return count
