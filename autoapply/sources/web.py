"""Sources polled over HTTP: RSS/Atom feeds, public ATS job boards, the hh.ru API."""
from __future__ import annotations

import logging
import os
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlparse

import httpx

from .. import ats
from ..i18n import t
from .base import Item, Source

log = logging.getLogger("sources.web")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child(el, *names):
    for c in el:
        if _local(c.tag) in names:
            return c
    return None


def _date(s: str) -> float:
    s = (s or "").strip()
    if not s:
        return 0.0
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        return ats._ts(s)


def parse_feed(xml_text: str) -> list[dict]:
    """RSS 2.0 / Atom → [{"id", "title", "url", "text", "published"}]."""
    root = ET.fromstring(xml_text)
    out = []
    entries = [e for e in root.iter() if _local(e.tag) in ("item", "entry")]
    for e in entries:
        title = (getattr(_child(e, "title"), "text", "") or "").strip()
        link_el = _child(e, "link")
        url = ""
        if link_el is not None:
            url = (link_el.get("href") or link_el.text or "").strip()
        body_el = _child(e, "encoded", "content", "description", "summary")
        text = ats.html_to_text(getattr(body_el, "text", "") or "")
        gid = (getattr(_child(e, "guid", "id"), "text", "") or url or title).strip()
        pub = _date(getattr(_child(e, "pubdate", "published", "updated", "date"), "text", "") or "")
        if title or text:
            out.append({"id": gid, "title": title, "url": url, "text": text, "published": pub})
    return out


class PollingSource(Source):
    polling = True

    async def fetch(self) -> list[Item]:
        raise NotImplementedError

    async def poll(self) -> list[Item]:
        try:
            items = await self.fetch()
            self.error = ""
        except Exception as e:
            self.error = str(e).splitlines()[0][:150] if str(e) else type(e).__name__
            log.warning("%s: %s", self.name, self.error)
            return []
        items = [i for i in items if self.wanted(i)]
        items.sort(key=lambda i: -i.published)
        fresh = [i for i in items if not self.app.db.seen(self.name, i.ext_id)]
        first_run = not self.state().get("polled")
        self.save_state(polled=True)
        if len(fresh) > self.max_new and first_run:
            # the first look at a board: take the newest ones, remember the rest as already seen
            for i in fresh[self.max_new:]:
                vid = self.app.db.add_vacancy(None, i.full_text(), i.urls, source=self.name, ext_id=i.ext_id,
                                              meta={"backlog": True})
                if vid:
                    self.app.db.update(vid, status="skipped", title=i.title, note=t("older posting (first poll)"))
        return fresh[: self.max_new]


class RssSource(PollingSource):
    kind = "rss"

    def __init__(self, app, target, opts=None):
        super().__init__(app, target, opts)
        self.name = "rss:" + (urlparse(target).hostname or target)[:60]
        if urlparse(target).path.strip("/"):
            self.name += "/" + urlparse(target).path.strip("/").split("/")[-1][:40]

    async def fetch(self) -> list[Item]:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": ats.UA}) as c:
            r = await c.get(self.target)
            r.raise_for_status()
        return [Item(ext_id=e["id"][:300], text=e["text"], urls=[e["url"]] if e["url"] else [], title=e["title"],
                     url=e["url"], published=e["published"]) for e in parse_feed(r.text)]


class AtsSource(PollingSource):
    """kind = greenhouse | lever | ashby; target — the board name from the company's jobs URL
    (boards.greenhouse.io/<board>, jobs.lever.co/<board>, jobs.ashbyhq.com/<board>)."""

    def __init__(self, app, target, opts=None, kind: str = "greenhouse"):
        self.kind = kind
        super().__init__(app, target, opts)

    async def fetch(self) -> list[Item]:
        jobs = await ats.jobs(self.kind, self.target)
        if not jobs:
            raise RuntimeError(t("no such board or no open jobs"))
        return [Item(ext_id=j["id"], text=j["text"], urls=[j["apply_url"] or j["url"]], title=j["title"],
                     company=j["company"], url=j["url"], location=j["location"], published=j["published"])
                for j in jobs]


class HhSource(PollingSource):
    """hh.ru vacancy search. Since 2026 hh.ru answers anonymous API requests with 403: register an application at
    https://dev.hh.ru and put its token into HH_ACCESS_TOKEN (and a contact into HH_USER_AGENT: "app/1.0 (mail)")."""
    kind = "hh"

    def __init__(self, app, target, opts=None):
        super().__init__(app, target, opts)
        self.params = dict(parse_qsl(target.lstrip("?"))) if "=" in target else {"text": target}
        self.name = "hh:" + (self.params.get("text") or target)[:50]

    async def fetch(self) -> list[Item]:
        token = os.environ.get("HH_ACCESS_TOKEN", "").strip()
        if not token:
            raise RuntimeError(t("HH_ACCESS_TOKEN is not set (hh.ru closed anonymous API access)"))
        ua = os.environ.get("HH_USER_AGENT", "").strip() or ats.UA
        params = {"per_page": 50, "order_by": "publication_time", **self.params}
        async with httpx.AsyncClient(timeout=30, headers={"HH-User-Agent": ua, "User-Agent": ua,
                                                          "Authorization": f"Bearer {token}"}) as c:
            r = await c.get("https://api.hh.ru/vacancies", params=params)
            if r.status_code == 403:
                raise RuntimeError(t("hh.ru refused access (403): check HH_ACCESS_TOKEN"))
            r.raise_for_status()
            data = r.json()
        items = []
        for v in data.get("items") or []:
            snip = v.get("snippet") or {}
            sal = v.get("salary") or {}
            salary = " – ".join(str(x) for x in (sal.get("from"), sal.get("to")) if x)
            text = "\n".join(x for x in (
                (f"Salary: {salary} {sal.get('currency') or ''}".strip() if salary else ""),
                ats.html_to_text(snip.get("requirement") or ""), ats.html_to_text(snip.get("responsibility") or ""),
                (v.get("schedule") or {}).get("name") or "") if x)
            items.append(Item(ext_id=str(v.get("id")), text=text, urls=[v.get("alternate_url") or ""],
                              title=v.get("name") or "", company=(v.get("employer") or {}).get("name") or "",
                              url=v.get("alternate_url") or "", location=(v.get("area") or {}).get("name") or "",
                              published=ats._ts(v.get("published_at") or "")))
        return items
