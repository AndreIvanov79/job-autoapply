"""Parsing recruiter contacts: Telegram usernames, emails, links to the original posting."""
from __future__ import annotations

import re
from urllib.parse import urlparse

# @user or t.me/user (but not t.me/channel/123 — that is a post link, see POST_RE)
TG_RE = re.compile(r"(?:(?<![\w.])@|t(?:elegram)?\.me/)([A-Za-z][A-Za-z0-9_]{3,31})\b(?!/\d)")
# "telegram: user" (but not "telegram: https://…" nor "telegram: Link to post")
TG_LABEL_RE = re.compile(r"(?:telegram|телеграм|tg)\s*:\s*@?(?!https?\b|link\b|ссылк)([A-Za-z][A-Za-z0-9_]{3,31})\b(?![:/.])",
                         re.I)
POST_RE = re.compile(r"https?://t(?:elegram)?\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/(\d+)")
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
SERVICE_TG = {"joinchat", "share", "addlist", "proxy", "s", "c", "iv", "socks"}
AGGREGATOR_HOSTS = ("t.me", "telegram.me", "hirify.me")


def parse_contacts(text: str, urls: list[str], ignore_usernames=("hirifyme_bot",)) -> dict:
    """{"tg": ["@user"], "emails": [...], "urls": [links not to t.me/hirify], "posts": [Telegram channel post links]}"""
    ignore = {u.lower() for u in ignore_usernames}
    text = text or ""
    emails = list(dict.fromkeys(EMAIL_RE.findall(text)))
    email_users = {e.split("@")[0].lower() for e in emails}
    tg: list[str] = []
    candidates = [m.group(1) for m in TG_LABEL_RE.finditer(text)]
    for src in [text] + list(urls):
        candidates += [m.group(1) for m in TG_RE.finditer(src)]
    for name in candidates:
        low = name.lower()
        if low in ignore or low.startswith("hirify") or low in email_users or low.endswith("bot") or low in SERVICE_TG:
            continue
        if "@" + name not in tg and "@" + low not in {t.lower() for t in tg}:
            tg.append("@" + name)
    posts = list(dict.fromkeys(m.group(0) for src in [text] + list(urls) for m in POST_RE.finditer(src)))
    # links written as plain text (e.g. "url: https://…" without an <a> tag)
    urls = list(urls) + [u.rstrip(".,;:") for u in URL_RE.findall(text)]
    links = []
    for u in urls:
        host = (urlparse(u).hostname or "").lower()
        if host and not host.endswith(AGGREGATOR_HOSTS) and u not in links and not u.startswith("mailto:"):
            links.append(u)
    for u in urls:
        if u.startswith("mailto:"):
            e = u[7:].split("?")[0]
            if e and e not in emails:
                emails.append(e)
    return {"tg": tg, "emails": emails, "urls": links, "posts": posts}


def merge_contacts(*items: dict | None) -> dict:
    out = {"tg": [], "emails": [], "urls": [], "posts": []}
    for it in items:
        if not it:
            continue
        for k in out:
            for v in it.get(k, []):
                if v not in out[k]:
                    out[k].append(v)
    return out


def has_contacts(c: dict | None) -> bool:
    return bool(c and (c.get("tg") or c.get("emails") or c.get("urls")))
