"""Finding the original posting of a vacancy on the web (when a source re-posts it without a way to apply).

1) Source noise is removed from the text. Queries are exact phrases of the description ("full-text search"),
   plus the exact title.
2) Search goes through official search APIs only: Brave Search API (BRAVE_API_KEY) and Tavily (TAVILY_API_KEY).
   Plugins may add more providers (see plugins.py). With no provider configured this step is skipped.
3) When the company is known, its public Greenhouse / Lever / Ashby job boards are checked as well (ats.py).
4) AI ranks the results; the bot opens the candidates and checks that it is the same vacancy and it is open.
   Aggregator pages help to learn the company — then a second round of search uses its name.
5) Optional: a model with built-in web search (SEARCH_LLM_MODEL + SEARCH_LLM_API_KEY: Perplexity Sonar, OpenAI /
   Gemini / xAI search models, Qwen with enable_search…) looks for it in the background. Its links are checked too.
The search report (queries, results, checked pages) is kept in self.last_report and shown in Telegram.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from urllib.parse import urlparse

from . import ats, plugins
from .i18n import lang_name, t
from .llm import LLM, parse_json

log = logging.getLogger("finder")

RANK_PROMPT = """You are matching search results to a specific job vacancy.
Pick results that are most likely the SAME vacancy (same company, same role/title, compatible location/seniority),
preferring: the company's own careers page or ATS posting (greenhouse, lever, ashby, workable, applytojob,
smartrecruiters, recruitee, teamtailor, personio, bamboohr, breezy…) > LinkedIn job posting > other job boards.
Results marked [aggregator] only re-post vacancies: pick them only if nothing better exists, but DO use them to
learn the employer's name (titles/snippets like "Logo for Codekeeper", "... at Telnyx").
The site the vacancy text came from is an aggregator — never the employer.
Return JSON: {"company": "the employer name if the results reveal it, else empty",
 "candidates": [{"index": <number from the list>, "confidence": 0.0-1.0, "why": "short"}]}
(at most 4 candidates, best first; empty list if nothing fits)."""

VERIFY_PROMPT = """Compare the VACANCY with the PAGE (text of a web page found by search).
Return JSON: {"same_vacancy": true/false, "open": true/false/null, "confidence": 0.0-1.0,
"apply_url": "a direct application URL found on the page if it differs from the page itself, else empty",
"company": "", "reason": "1 sentence in {LANG}"}
same_vacancy is true only if it is clearly the same company and the same role (title may differ slightly).
The VACANCY text may come from an aggregator that hides the employer, so a missing company name there is not a
mismatch: compare the role, responsibilities, requirements, stack and location."""

SEARCH_MODEL_PROMPT = """You have live web search. Find the ORIGINAL publication of the job vacancy below.
The text was re-published by an aggregator — its pages are NEVER the answer. Search the web for exact phrases from
the description (full-text match: put distinctive sentences in quotes), the exact title, and details like product
names, location, stack.
Prefer the employer's own careers page or ATS posting (Greenhouse, Lever, Ashby, Workable, applytojob,
SmartRecruiters, Recruitee, Teamtailor, Personio, BambooHR, Breezy…), then LinkedIn Jobs, then other job boards.
Never invent URLs: give only URLs you actually saw in search results.
Reply with JSON only:
{"found": true/false,
 "url": "URL of the original posting",
 "apply_url": "direct application URL if different, else empty",
 "company": "", "title": "", "location": "",
 "contacts": {"email": "", "telegram": "", "recruiter": "", "linkedin": ""},
 "matching_quote": "a sentence from the found page that matches the vacancy text",
 "confidence": 0.0-1.0,
 "other_urls": ["other relevant postings of the same vacancy"],
 "notes": "1-2 sentences in {LANG}: how you found it and anything important for applying (deadline, questions)"}"""

# never the original: words in the host name and domains (exact or as a subdomain)
HARD_EXCLUDE_WORDS = ["hirify", "tgstat", "telemetr"]
HARD_EXCLUDE = ["t.me", "telegram.org", "telegram.me", "vk.com", "facebook.com", "youtube.com", "reddit.com",
                "instagram.com", "x.com", "twitter.com", "google.com", "bing.com", "duckduckgo.com", "yahoo.com",
                "brave.com", "wikipedia.org"]
# re-post other companies' vacancies: useful to learn the company and as a last resort (they link to the original)
AGGREGATORS = ["jooble", "adzuna", "careerjet", "jobrapido", "talent.com", "neuvoo", "jobgether", "remoterocketship",
               "jobicy", "workingnomads", "simplyhired", "ziprecruiter", "glassdoor", "builtin", "dynamitejobs",
               "wantapply", "tealhq", "jobera", "dailyremote", "remotive", "remotefront", "lucrezi", "vaia.com",
               "jobtarget", "profolio", "hirenata", "recruit.net", "aijobs", "hexjobs", "jobfluent", "djinni",
               "wearedevelopers", "outscal", "techstars", "getro", "himalayas", "remoteok", "weworkremotely",
               "indeed", "monster", "trabajo", "jobsora", "jobleads", "whatjobs", "talents.", "euremotejobs"]

# interface lines of aggregator pages and bots (menus, subscriptions, buttons) — not part of the vacancy
NOISE_RE = re.compile(r"(hirify|\bplus\b|подписк|по\s+фильтру|показать\s+контакт|контакты\b|show\s+contacts|"
                      r"\bmatch(es)?\b|log\s*in|sign\s*(in|up)|войти|зарегистр|cookie|©)", re.I)
GENERIC_LINE_RE = re.compile(r"^(about|о компании|requirements|требования|responsibilities|обязанности|benefits|"
                             r"what you will do|what we offer|мы предлагаем|условия|tl;dr|description|описание)\b", re.I)
TG_POST_RE = re.compile(r"https?://t(?:elegram)?\.me/(?:s/)?[A-Za-z][A-Za-z0-9_]{3,31}/\d+")


class SearchBlocked(Exception):
    """A search provider refuses the bot for a while (captcha, quota, rate limit)."""


CaptchaError = SearchBlocked  # old name, kept for plugins


def full_text_queries(text: str, n: int = 10) -> list[str]:
    """"Full-text" queries: the whole description is cut into verbatim phrases by sentence (long sentences into
    pieces of up to 24 words — search engines ignore more than ~32), each phrase in quotes. The most distinctive
    phrases go first, but the n queries cover all parts of the description."""
    body = text.split("--- VACANCY PAGE ---", 1)[-1]
    chunks = []
    for line in clean_vacancy_text(body).splitlines():
        line = re.sub(r"^[\s*•·\-–—\d.)]+", "", line).strip()
        for sent in re.split(r"(?<=[.!?;])\s+", line):
            sent = sent.strip(" .;:!?\"'«»")
            words = sent.split()
            if len(words) < 6 or GENERIC_LINE_RE.match(sent) or "http" in sent or "@" in sent:
                continue
            for i in range(0, len(words), 24):
                part = words[i:i + 24]
                if len(part) >= 6:
                    chunks.append(" ".join(part))
    chunks = list(dict.fromkeys(chunks))

    def score(c):  # long words, names and numbers set this vacancy apart
        return sum(1 for w in c.split() if len(w) > 6 or w[:1].isupper() or any(ch.isdigit() for ch in w))
    ranked = sorted(range(len(chunks)), key=lambda i: -score(chunks[i]))
    if len(chunks) > n:  # half — the most distinctive, the rest — evenly across the text
        best = ranked[: n // 2]
        rest = [i for i in range(len(chunks)) if i not in best]
        step = max(1, len(rest) // (n - len(best)))
        picked = best + rest[::step][: n - len(best)]
    else:
        picked = ranked
    return [f'"{chunks[i]}"' for i in picked]


def clean_vacancy_text(text: str) -> str:
    """Drops interface noise of the source (menus, subscriptions, buttons) — otherwise AI takes the aggregator
    for the employer."""
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if NOISE_RE.search(s) and len(s) < 140:
            continue
        s = re.sub(r"(?i)\bhirify(\s*global)?(\.(me|global))?\b", "", s).strip()
        if s:
            out.append(s)
    return "\n".join(out)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def urls_from_response(resp, text: str) -> list[str]:
    """Source links from a web-search model's answer (providers put them in different places)."""
    urls: list[str] = []

    def add(u):
        if isinstance(u, str) and u.startswith("http"):
            urls.append(u.rstrip(").,;]"))

    def get(obj, key):
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    try:
        for c in get(resp, "citations") or []:
            add(c if isinstance(c, str) else get(c, "url"))
        for r in get(resp, "search_results") or []:
            add(get(r, "url"))
        msg = resp.choices[0].message
        for a in get(msg, "annotations") or []:
            add(get(get(a, "url_citation") or {}, "url") or get(a, "url"))
        psf = get(msg, "provider_specific_fields") or {}
        for c in (psf.get("citations") or []) if isinstance(psf, dict) else []:
            add(c if isinstance(c, str) else get(c, "url"))
        for key in ("venice_parameters", "provider_specific_fields"):  # OpenAI-compatible servers with citations
            vp = get(resp, key) or {}
            for c in (vp.get("web_search_citations") or []) if isinstance(vp, dict) else []:
                add(get(c, "url"))
        for g in get(resp, "vertex_ai_grounding_metadata") or []:
            for ch in (g.get("groundingChunks") or []) if isinstance(g, dict) else []:
                add((ch.get("web") or {}).get("uri"))
    except Exception:
        pass
    for u in re.findall(r"https?://[^\s\"'<>)\]]+", text or ""):
        add(u)
    return list(dict.fromkeys(urls))


_urls_from_response = urls_from_response  # old name, kept for plugins


class SearchModel:
    """A model with web access: Perplexity Sonar, OpenAI / Anthropic / Gemini / xAI with web search, Qwen with
    enable_search, OpenRouter. Set in .env: SEARCH_LLM_MODEL, SEARCH_LLM_API_KEY, SEARCH_LLM_API_BASE."""

    def __init__(self, model: str, api_key: str, api_base: str = "", timeout: float = 150):
        self.model, self.key, self.base, self.timeout = model, api_key, api_base.rstrip("/"), timeout

    @classmethod
    def from_cfg(cls, cfg) -> tuple["SearchModel | None", str]:
        """→ (model or None, warning). Nothing set — the option is off, without warnings."""
        f = cfg.get("finder", {}) or {}
        model = (os.environ.get("SEARCH_LLM_MODEL") or f.get("search_model") or "").strip()
        key = (os.environ.get("SEARCH_LLM_API_KEY") or "").strip()
        base = (os.environ.get("SEARCH_LLM_API_BASE") or f.get("search_api_base") or "").strip()
        if not model and not key:
            return None, ""
        if not model:
            return None, t("SEARCH_LLM_API_KEY is set but SEARCH_LLM_MODEL is empty — the search model is off")
        if not key:
            return None, t("SEARCH_LLM_MODEL={model} is set but SEARCH_LLM_API_KEY is empty — the search model is off",
                           model=model)
        return cls(model, key, base, float(f.get("search_timeout_s") or 150)), ""

    async def ask(self, system: str, user: str, max_tokens: int = 1500) -> tuple[str, list[str]]:
        """→ (answer text, source links)."""
        return await self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                               max_tokens)

    def _plugin_params(self, force_search: bool) -> dict:
        extra: dict = {}
        for fn in plugins.get().model_request_params:
            try:
                extra.update(fn(self.base, force_search) or {})
            except Exception as e:
                log.debug("search model params plugin: %s", e)
        return extra

    @property
    def native_search(self) -> bool:
        """Whether the provider has built-in web search that a request parameter switches on."""
        base = self.base.lower()
        return (not self.base or any(x in base for x in ("dashscope", "aliyuncs", "openrouter"))
                or bool(self._plugin_params(True)))

    async def chat(self, messages: list[dict], max_tokens: int = 1500,
                   force_search: bool = False) -> tuple[str, list[str]]:
        import litellm

        kw = dict(messages=messages, api_key=self.key, timeout=self.timeout, max_tokens=max_tokens)
        base = self.base.lower()
        if self.base:  # an OpenAI-compatible server: DashScope (Qwen), OpenRouter, …
            kw.update(model="openai/" + self.model.removeprefix("openai/"), api_base=self.base)
            extra = self._plugin_params(force_search)
            if not extra and ("dashscope" in base or "aliyuncs" in base):
                extra = {"enable_search": True}
            elif not extra and "openrouter" in base:
                extra = {"plugins": [{"id": "web"}]}
            if extra:
                kw["extra_body"] = extra
        else:  # provider by prefix: perplexity/…, anthropic/…, gemini/…, openai/…, xai/…
            kw.update(model=self.model, web_search_options={"search_context_size": "high"})
        resp = await litellm.acompletion(**kw)
        text = resp.choices[0].message.content or ""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
        return text, urls_from_response(resp, text)


class SourceFinder:
    def __init__(self, llm: LLM, browser, cfg, hooks: plugins.Hooks | None = None):
        self.llm = llm
        self.browser = browser  # browser.headless_context() opens candidate pages
        self.cfg = cfg
        self.hooks = hooks or plugins.get()
        fcfg = cfg.get("finder", {}) or {}
        self.provider = fcfg.get("provider", "auto")
        self.min_conf = float(fcfg.get("min_confidence", 0.65))
        self.ats_lookup = bool(fcfg.get("ats_lookup", True))
        self.exclude = HARD_EXCLUDE + [d.lower().removeprefix("www.") for d in fcfg.get("extra_exclude_domains") or []]
        self.blocked_until: dict[str, float] = {}  # provider refused (captcha/quota) — leave it alone for a while
        self.last_report: dict = {}
        # optional fallback: a model with web search (not set in .env — the step is skipped)
        self.search_model, self.search_model_warning = SearchModel.from_cfg(cfg)
        if self.search_model_warning:
            log.warning(self.search_model_warning)

    # ---------- search ----------
    def builtin_providers(self) -> list[str]:
        return ((["brave"] if os.environ.get("BRAVE_API_KEY") else [])
                + (["tavily"] if os.environ.get("TAVILY_API_KEY") else []))

    def providers(self) -> list[str]:
        if self.provider != "auto":
            return [self.provider]
        return self.builtin_providers() + list(self.hooks.search_providers)

    @property
    def can_search(self) -> bool:
        return bool(self.providers())

    @property
    def has_model(self) -> bool:
        return bool(self.search_model) or self.hooks.model_finder is not None

    async def search(self, query: str) -> tuple[list[dict], str]:
        """→ (results, the provider that gave them)."""
        for prov in self.providers():
            if self.blocked_until.get(prov, 0) > time.time():
                continue
            fn = getattr(self, f"_search_{prov}", None)
            plugin_fn = self.hooks.search_providers.get(prov)
            if fn is None and plugin_fn is None:
                continue
            try:
                res = await (fn(query) if fn else plugin_fn(self, query))
            except SearchBlocked:
                log.warning("search provider %s refuses the bot — pausing it for 30 min", prov)
                self.blocked_until[prov] = time.time() + 1800
                self.last_report.setdefault("blocked", []).append(prov)
                continue
            except Exception as e:
                log.warning("search %s: %s", prov, str(e).splitlines()[0][:200])
                continue
            if res:
                return res, prov
        return [], ""

    async def _search_brave(self, query: str) -> list[dict]:
        import httpx

        key = os.environ.get("BRAVE_API_KEY")
        if not key:
            return []
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": 15},
                            headers={"X-Subscription-Token": key, "Accept": "application/json"})
            if r.status_code in (402, 429):
                raise SearchBlocked(f"brave: HTTP {r.status_code}")
            r.raise_for_status()
            return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("description", "")}
                    for x in r.json().get("web", {}).get("results", [])]

    async def _search_tavily(self, query: str) -> list[dict]:
        import httpx

        key = os.environ.get("TAVILY_API_KEY")
        if not key:
            return []
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post("https://api.tavily.com/search", headers={"Authorization": f"Bearer {key}"},
                             json={"query": query, "max_results": 10, "search_depth": "basic"})
            if r.status_code in (402, 429, 432, 433):
                raise SearchBlocked(f"tavily: HTTP {r.status_code}")
            r.raise_for_status()
            return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": (x.get("content") or "")[:300]}
                    for x in r.json().get("results", [])]

    async def page_text(self, url: str) -> tuple[str, str]:
        ctx = await self.browser.headless_context()
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=40000)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            return page.url, (await page.inner_text("body"))[:10000]
        finally:
            await page.close()

    def allowed(self, url: str) -> bool:
        host = _host(url)
        return (bool(host) and not any(w in host for w in HARD_EXCLUDE_WORDS)
                and not any(host == d or host.endswith("." + d) for d in self.exclude))

    _allowed = allowed  # old name, kept for plugins

    @staticmethod
    def is_aggregator(url: str) -> bool:
        host = _host(url)
        return any(x in host for x in AGGREGATORS)

    def new_report(self) -> dict:
        self.last_report = {"company": "", "confidence": 0.0, "queries": [], "results": 0, "checked": [],
                            "blocked": [], "found": None}
        return self.last_report

    # ---------- main entry ----------
    async def find(self, vacancy_text: str, title: str = "", company: str = "", use_model: bool = True) -> dict | None:
        """→ {"url", "page", "company", "confidence", "reason", "page_text", ...} or None.
        The report is in self.last_report."""
        text = clean_vacancy_text(vacancy_text)
        rep = self.new_report()
        found = None
        try:
            found = await self._find_by_search(text, title, company)
        except Exception as e:
            log.warning("original search failed: %s", str(e).splitlines()[0][:200])
            rep["error"] = str(e).splitlines()[0][:200]
        if not found and use_model and self.has_model:
            found = await self.find_with_model(vacancy_text, title)
        if found:
            found["queries"] = [q["q"] for q in rep["queries"]]
            rep["found"] = found["url"]
            rep["company"] = rep.get("company") or found.get("company") or ""
            log.info("original found: %s (%s)", found["url"], found.get("company"))
        else:
            log.info("original not found: %d queries, %d links, %d pages checked",
                     len(rep["queries"]), rep.get("results", 0), len(rep["checked"]))
        return found

    async def find_with_model(self, vacancy_text: str, title: str = "") -> dict | None:
        """Only the search-model step (the bot runs it in the background when the main search found nothing).
        self.last_report may be pre-filled with the main search report — the steps are appended to it."""
        rep = self.last_report
        for k, default in (("queries", []), ("checked", []), ("blocked", []), ("company", ""), ("found", None)):
            rep.setdefault(k, default)
        text = clean_vacancy_text(vacancy_text)
        if self.hooks.model_finder is not None:
            found = await self.hooks.model_finder(self, text, title)
        elif self.search_model:
            found = await self._find_by_search_model(text, title)
        else:
            found = None
        if found:
            rep["found"] = found["url"]
            log.info("original found by the search model: %s (%s)", found["url"], found.get("company"))
        return found

    async def _find_by_search(self, text: str, title: str, company: str = "") -> dict | None:
        """Full-text search: verbatim sentences of the description in quotes + the exact title."""
        rep = self.last_report
        title = (title or "").strip().strip('"')
        company = (company or "").strip()
        if company and re.search(r"hidden|скрыт|hirify|unknown|не указ", company, re.I):
            company = ""
        conf = 0.0
        results: list[dict] = []
        seen: set[str] = set()
        found, hint = None, ""
        if company and title and self.ats_lookup:  # the company is known — its public ATS boards first
            ats_hits = await self._ats(company, title)
            if ats_hits:
                self._add(ats_hits, results, seen)
                found, hint = await self.rank_and_verify(text, company, results)
                if found:
                    rep["results"] = len(results)
                    return found
        if not self.can_search:
            rep["note"] = t("no web search configured (BRAVE_API_KEY or TAVILY_API_KEY)")
            log.info("original search skipped: no search provider configured")
            return None
        queries = full_text_queries(text)
        if title:
            queries.insert(min(3, len(queries)), f'"{title}"' + (f" {company}" if company else ""))
        queries = list(dict.fromkeys(queries))[:11]
        log.info("searching for the original of %r by full text: up to %d phrases", title, len(queries))
        for i in range(0, len(queries), 3):  # 3 phrases at a time; stop as soon as the original is found
            first_new = len(results)
            await self.collect(queries[i:i + 3], results, seen)
            if len(results) > first_new:
                found, h = await self.rank_and_verify(text, company, results, start=first_new)
                hint = hint or h
                if found:
                    break
        if not found and hint and hint.lower() != company.lower() and "hirify" not in hint.lower():
            # an aggregator revealed the company — a second round with its name
            log.info("company from the search results: %s — searching again", hint)
            rep.update(company=hint, confidence=max(conf, 0.7))
            new_from = len(results)
            if title and self.ats_lookup:
                self._add(await self._ats(hint, title), results, seen)
            more = [f'"{title}" {hint}', f'{hint} careers {title}', f'{hint} jobs'] if title else [f"{hint} careers"]
            await self.collect(list(dict.fromkeys(more)), results, seen)
            found, _ = await self.rank_and_verify(text, hint, results, start=new_from)
        rep["results"] = len(results)
        if title:
            rep["title"] = title
        return found

    async def _ats(self, company: str, title: str) -> list[dict]:
        try:
            hits = await ats.lookup(company, title)
        except Exception as e:
            log.info("ATS lookup %s: %s", company, str(e).splitlines()[0][:150])
            return []
        self.last_report["queries"].append({"q": f"ATS: {company} / {title}", "provider": "ats", "n": len(hits)})
        return hits

    def _add(self, res: list[dict], results: list[dict], seen: set[str]) -> int:
        added = 0
        for r in res:
            u = r.get("url", "")
            key = u.split("#")[0].rstrip("/")
            if u.startswith("http") and key not in seen and self.allowed(u):
                seen.add(key)
                r["aggregator"] = self.is_aggregator(u)
                results.append(r)
                added += 1
        return added

    async def _find_by_search_model(self, text: str, title: str) -> dict | None:
        """One question to a web-search model; the bot then checks the links it gives."""
        sm = self.search_model
        srep = self.last_report["search_model"] = {"model": sm.model, "status": "", "url": "", "steps": 1}
        title = title or self.last_report.get("title", "")
        company = self.last_report.get("company") or ""
        user = (f"VACANCY TITLE: {title}\nEMPLOYER GUESS (may be wrong or empty): {company}\n\n"
                f"VACANCY TEXT:\n{text[:7000]}")
        phrases = full_text_queries(text, 3)
        if phrases:
            user += "\n\nEXACT SENTENCES TO SEARCH FIRST:\n" + "\n".join(phrases)
        log.info("asking the search model %s", sm.model)
        try:
            answer, cited = await asyncio.wait_for(
                sm.ask(SEARCH_MODEL_PROMPT.replace("{LANG}", lang_name()), user), timeout=max(sm.timeout, 60))
            data = parse_json(answer)
        except Exception as e:
            msg = (str(e).splitlines() or [""])[0][:200]
            msg = msg or (t("did not answer in time") if isinstance(e, asyncio.TimeoutError) else type(e).__name__)
            log.warning("search model %s: %s", sm.model, msg)
            srep["status"] = t("error: {msg}", msg=msg)
            return None
        return await self.verify_model_answer(text, company, data, cited, srep)

    async def verify_model_answer(self, text: str, company: str, data: dict, cited: list[str],
                                  srep: dict) -> dict | None:
        """Opens the links a search model gave and checks that it is the same open vacancy."""
        mconf = float(data.get("confidence") or 0)
        urls = [data.get("url"), data.get("apply_url"), *(data.get("other_urls") or []), *cited]
        urls = [u for u in dict.fromkeys(u for u in urls if isinstance(u, str) and u.startswith("http"))
                if self.allowed(u) or TG_POST_RE.match(u)]
        log.info("  search model: found=%s conf=%.2f company=%s links=%s — %s", data.get("found"), mconf,
                 data.get("company") or "?", urls[:5], (data.get("notes") or "")[:150])
        srep.update(url=data.get("url") or "", notes=(data.get("notes") or "")[:300])
        if not urls or (not data.get("found") and not cited):
            srep["status"] = t("not found")
            return None
        unopened = []
        for u in urls[:4]:
            try:
                final_url, page = await self.page_text(u)
            except Exception as e:
                log.info("  could not open %s: %s", u, str(e).splitlines()[0][:120])
                unopened.append(u)
                self.last_report["checked"].append({"url": u, "ok": False, "reason": t("did not open")})
                continue
            v = await self.verify(text, final_url, page)
            conf = float(v.get("confidence") or 0)
            ok = bool(v.get("same_vacancy")) and v.get("open") is not False and conf >= self.min_conf
            log.info("  candidate from the model %s: same=%s open=%s conf=%.2f — %s", final_url,
                     v.get("same_vacancy"), v.get("open"), conf, v.get("reason", ""))
            self.last_report["checked"].append({"url": final_url, "ok": ok, "reason": v.get("reason", ""),
                                                "open": v.get("open")})
            if not ok:
                continue
            apply_url = v.get("apply_url") or data.get("apply_url") or ""
            if not (apply_url.startswith("http") and self.allowed(apply_url)) or self.is_aggregator(apply_url):
                apply_url = ""
            if self.is_aggregator(final_url) and not apply_url:
                continue  # a re-post without a link to the original — keep looking among the model's links
            srep["status"] = t("found")
            self.last_report["company"] = v.get("company") or data.get("company") or company
            return self.model_result(apply_url or final_url, final_url, page, v.get("company") or data.get("company"),
                                     conf, v.get("reason", ""), data)
        # the page did not open for the bot (e.g. needs a login), but it is among the search sources and the model
        # is sure
        main = data.get("url") or ""
        if data.get("found") and mconf >= 0.85 and main in unopened and main in cited:
            srep["status"] = t("found (the bot could not open the page to check it)")
            return self.model_result(main, main, "", data.get("company"), mconf,
                                     t("found by the search model; the bot could not open the page to check it"), data)
        srep["status"] = t("suggested links, but they did not pass the check")
        return None

    async def verify(self, text: str, url: str, page: str) -> dict:
        return await self.llm.json("fast", VERIFY_PROMPT.replace("{LANG}", lang_name()),
                                   f"VACANCY:\n{text[:4000]}\n\nPAGE ({url}):\n{page}", max_tokens=500)

    @staticmethod
    def model_result(url, page_url, page_text, company, conf, reason, data) -> dict:
        contacts = {}
        low = (page_text or "").lower()
        for k, val in (data.get("contacts") or {}).items():
            # contacts are taken only if they really are on the found page
            if isinstance(val, str) and val.strip() and (not page_text or val.strip().lower().lstrip("@") in low):
                contacts[k] = val.strip()
        return {"url": url, "page": page_url, "company": company or "", "confidence": conf, "reason": reason,
                "via": "search_model", "page_text": (page_text or "")[:6000], "contacts": contacts,
                "notes": data.get("notes") or "", "title": data.get("title") or "",
                "location": data.get("location") or ""}

    _model_result = model_result  # old name, kept for plugins

    async def collect(self, queries: list[str], results: list[dict], seen: set[str]):
        for q in queries:
            res, prov = await self.search(q)
            added = self._add(res, results, seen)
            hosts = ", ".join(dict.fromkeys(_host(r["url"]) for r in res[:5]))
            log.info("  %r → %s: %d links, %d new (%s)", q, prov or "no provider", len(res), added, hosts)
            self.last_report["queries"].append({"q": q, "provider": prov, "n": len(res)})
            await asyncio.sleep(1.2)
            if len(results) >= 60:
                break

    _collect = collect

    async def rank_and_verify(self, text: str, company: str, results: list[dict], start: int = 0):
        """→ (the original found or None, the company name if the results revealed it)."""
        pool = results[start:] if start else results
        if not pool:
            return None, ""
        listing = "\n".join(
            f"[{i}]{' [aggregator]' if r.get('aggregator') else ''} {r['title']} — {r['url']}\n"
            f"    {r.get('snippet', '')[:220]}" for i, r in enumerate(pool))
        ranked = await self.llm.json(
            "fast", RANK_PROMPT,
            f"VACANCY (company guess: {company or 'unknown'}):\n{text[:4000]}\n\nSEARCH RESULTS:\n{listing}",
            max_tokens=800)
        hint = (ranked.get("company") or "").strip()
        cands = []
        for c in ranked.get("candidates") or []:
            try:
                cands.append(pool[int(c.get("index"))])
            except (TypeError, ValueError, IndexError, AttributeError):
                continue
        log.info("  AI candidates: %d%s", len(cands), f", company from the results: {hint}" if hint else "")
        # originals first, aggregators last (from them we take the "Apply" link to the original)
        cands.sort(key=lambda r: bool(r.get("aggregator")))
        for r in cands[:4]:
            try:
                final_url, page = await self.page_text(r["url"])
            except Exception as e:
                log.info("  could not open %s: %s", r["url"], str(e).splitlines()[0][:120])
                self.last_report["checked"].append({"url": r["url"], "ok": False, "reason": t("did not open")})
                continue
            v = await self.verify(text, final_url, page)
            conf = float(v.get("confidence") or 0)
            log.info("  candidate %s: same=%s open=%s conf=%.2f — %s", final_url, v.get("same_vacancy"), v.get("open"),
                     conf, v.get("reason", ""))
            ok = bool(v.get("same_vacancy")) and v.get("open") is not False and conf >= self.min_conf
            self.last_report["checked"].append({"url": final_url, "ok": ok, "reason": v.get("reason", ""),
                                                "open": v.get("open")})
            if not ok:
                hint = hint or ((v.get("company") or "") if v.get("same_vacancy") else "")
                continue
            apply_url = v.get("apply_url") or ""
            if r.get("aggregator") and not (apply_url.startswith("http") and not self.is_aggregator(apply_url)):
                # the same vacancy, but on an aggregator without a link to the original — remember the company
                hint = hint or v.get("company") or ""
                self.last_report["checked"][-1].update(
                    ok=False, reason=t("the same vacancy, but on a re-posting site — looking for the original"))
                continue
            url = apply_url if apply_url.startswith("http") and self.allowed(apply_url) else final_url
            return {"url": url, "page": final_url, "company": v.get("company") or company or hint,
                    "confidence": conf, "reason": v.get("reason", ""), "via": "ats" if r.get("ats") else "search",
                    "page_text": page[:6000]}, hint
        return None, hint

    _rank_and_verify = rank_and_verify


def report_text(rep: dict) -> str:
    """A short search report for Telegram."""
    if not rep:
        return ""
    lines = []
    comp = rep.get("company")
    lines.append(t("🔎 Searched the web for the original posting (company: {company}):", company=comp) if comp
                 else t("🔎 Searched the web for the original posting (company hidden):"))
    if rep.get("note"):
        lines.append("  " + rep["note"])
    qs = rep.get("queries") or []
    if qs:
        lines.append("  " + t("queries:") + " " + "; ".join(f"«{q['q']}» → {q['n']}" for q in qs[:6]))
    if rep.get("blocked"):
        lines.append("  ⚠ " + t("refused by:") + " " + ", ".join(dict.fromkeys(rep["blocked"])))
    if qs and not any(q["n"] for q in qs):
        lines.append("  ⚠ " + t("the search returned no links at all"))
    sm = rep.get("search_model")
    if sm:
        lines.append("  🤖 " + t("search model ({model}):", model=sm.get("model")) + f" {sm.get('status') or '—'}"
                     + (f" — {sm['notes']}" if sm.get("notes") else ""))
    checked = rep.get("checked") or []
    for c in checked[:4]:
        lines.append(f"  {'✅' if c.get('ok') else '✖'} {_host(c['url'])}: {c.get('reason') or ''}"[:200])
    if not checked and qs:
        lines.append("  " + t("no matching pages among {n} links", n=rep.get("results", 0)))
    return "\n".join(lines)


def best_query(rep: dict) -> str:
    qs = [q["q"] for q in (rep or {}).get("queries") or [] if not q["q"].startswith("ATS:")]
    return qs[0] if qs else ""
