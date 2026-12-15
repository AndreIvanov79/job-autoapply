"""Public job-board APIs of applicant tracking systems: Greenhouse, Lever, Ashby.

These endpoints are published by the ATS vendors for exactly this purpose — showing a company's open jobs on
other sites — and need no login or key:
  Greenhouse  https://boards-api.greenhouse.io/v1/boards/<board>/jobs?content=true
  Lever       https://api.lever.co/v0/postings/<company>?mode=json      (EU: api.eu.lever.co)
  Ashby       https://api.ashbyhq.com/posting-api/job-board/<board>?includeCompensation=true
They are used as vacancy sources (SOURCES=greenhouse:gitlab,…) and to find the original posting of a vacancy
when the company is known (finder.ats_lookup).
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timezone

import httpx

log = logging.getLogger("ats")

UA = "job-autoapply/1.0 (open-source job application assistant)"
KINDS = ("greenhouse", "lever", "ashby")


def html_to_text(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div)\s*/?>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "• ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def _ts(value) -> float:
    """ISO date or epoch milliseconds → epoch seconds (0 if unknown)."""
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _job(kind: str, board: str, jid, title, url, apply_url, location, text, published, company="") -> dict:
    return {"kind": kind, "board": board, "id": str(jid), "title": (title or "").strip(), "url": url or "",
            "apply_url": apply_url or url or "", "location": location or "", "text": text or "",
            "company": company or board, "published": _ts(published)}


async def greenhouse(client: httpx.AsyncClient, board: str) -> list[dict]:
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", params={"content": "true"})
    if r.status_code == 404:
        return []
    r.raise_for_status()
    return [_job("greenhouse", board, j.get("id"), j.get("title"), j.get("absolute_url"), j.get("absolute_url"),
                 (j.get("location") or {}).get("name"), html_to_text(j.get("content") or ""),
                 j.get("first_published") or j.get("updated_at"), j.get("company_name") or "")
            for j in r.json().get("jobs") or []]


async def lever(client: httpx.AsyncClient, site: str) -> list[dict]:
    data = None
    for host in ("api.lever.co", "api.eu.lever.co"):
        r = await client.get(f"https://{host}/v0/postings/{site}", params={"mode": "json"})
        if r.status_code == 404:
            continue
        r.raise_for_status()
        data = r.json()
        break
    out = []
    for j in data or []:
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append((lst.get("text") or "") + "\n" + html_to_text(lst.get("content") or ""))
        parts.append(j.get("additionalPlain") or "")
        cat = j.get("categories") or {}
        out.append(_job("lever", site, j.get("id"), j.get("text"), j.get("hostedUrl"), j.get("applyUrl"),
                        cat.get("location") or ", ".join(cat.get("allLocations") or []),
                        "\n".join(p for p in parts if p.strip()), j.get("createdAt")))
    return out


async def ashby(client: httpx.AsyncClient, board: str) -> list[dict]:
    r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{board}",
                         params={"includeCompensation": "true"})
    if r.status_code == 404:
        return []
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs") or []:
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (remote)".strip()
        out.append(_job("ashby", board, j.get("id"), j.get("title"), j.get("jobUrl"), j.get("applyUrl"), loc,
                        j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or ""),
                        j.get("publishedAt")))
    return out


FETCH = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}


def client(timeout: float = 20) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers={"User-Agent": UA})


async def jobs(kind: str, board: str) -> list[dict]:
    async with client() as c:
        return await FETCH[kind](c, board)


def slug_candidates(company: str) -> list[str]:
    """Board names an ATS would likely use for a company: "Acme Labs, Inc." → acmelabs, acme-labs, acme."""
    name = re.sub(r"(?i)\b(inc|llc|ltd|gmbh|corp|corporation|company|co|s\.?a|b\.?v|plc|ag|oy|ab)\b\.?", " ",
                  company or "")
    words = re.findall(r"[a-z0-9]+", name.lower())
    if not words:
        return []
    out = ["".join(words), "-".join(words), words[0]]
    return [s for s in dict.fromkeys(out) if len(s) >= 2]


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", (s or "").lower()) if len(w) > 1}


def title_similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


async def lookup(company: str, title: str, min_similarity: float = 0.5) -> list[dict]:
    """Open jobs of the company on public ATS boards whose title resembles `title`.
    → search-result-like dicts {"title", "url", "snippet", "ats": True}, best first."""
    slugs = slug_candidates(company)
    if not slugs:
        return []
    found: list[tuple[float, dict]] = []
    async with client(15) as c:
        async def one(kind, slug):
            try:
                return await FETCH[kind](c, slug)
            except Exception as e:
                log.debug("%s/%s: %s", kind, slug, e)
                return []
        results = await asyncio.gather(*(one(k, s) for k in KINDS for s in slugs))
    seen = set()
    for lst in results:
        for j in lst:
            sim = title_similarity(title, j["title"]) if title else 0.0
            if j["url"] in seen or (title and sim < min_similarity):
                continue
            seen.add(j["url"])
            found.append((sim, {"title": f"{j['title']} — {j['company']} ({j['kind']})", "url": j["url"],
                                "snippet": f"{j['location']} · {j['text'][:200]}", "ats": True}))
    found.sort(key=lambda x: -x[0])
    if found:
        log.info("ATS lookup %r / %r: %d matching jobs", company, title, len(found))
    return [f for _, f in found[:6]]


def now() -> float:
    return datetime.now(timezone.utc).timestamp()
