"""Logic shared by the Telegram bot and the MCP server: scoring, documents, running the browser agent."""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

import yaml

from . import plugins
from .agent import ApplyAgent, Job
from .browser import Browser, RateLimited
from .config import ROOT, Config, clean_profile, dump_yaml, load_yaml
from .db import DB
from .llm import LLM
from .resumes import ResumeLibrary
from .scorer import dedupe_key, score_vacancy
from .filters import scorer_rules
from .finder import SourceFinder
from .hirify import reveal_on_page, show_original
from .i18n import t
from .sites import SkipSites
from .tailor import prepare_documents

log = logging.getLogger("core")


def setup_logging(cfg: Config):
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
        fh = logging.FileHandler(cfg.path("log_file"), encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    for noisy in ("telethon", "LiteLLM", "litellm", "httpx", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _clean(d):
    if isinstance(d, dict):
        return {k: _clean(v) for k, v in d.items() if v not in (None, "", [], {})}
    return d


class Core:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.hooks = plugins.load(cfg)
        self.db = DB(cfg.path("db_file"))
        self.llm = LLM.from_config(cfg)
        self.resumes = ResumeLibrary(cfg.path("resumes.folder"), ROOT / "data" / "resume_cache.json", self.llm,
                                     skip={cfg.path("resumes.output_folder"), ROOT / "data"})
        self.browser = Browser(
            cfg.path("browser.profile_dir"), bool(cfg.browser.headless), cfg.browser.channel,
            int(cfg.browser.slow_mo_ms), bool(cfg.browser.vision_marks),
            host_gap=dict(cfg.browser.get("host_min_interval") or {}),
        )
        self.finder = SourceFinder(self.llm, self.browser, cfg, self.hooks)  # finds original postings
        self.skip_sites = SkipSites(cfg.apply.skip_domains, ROOT / "data" / "skip_domains.txt")
        self.agent = ApplyAgent(self.llm, self.browser, cfg, self.ask_user, self.wait_human_clear, self.skip_sites)
        self.jobs: dict[int, Job] = {}
        self.active_job: Job | None = None
        self.human_clear = asyncio.Event()
        self.human_clear.set()
        self.apply_threshold = int(cfg.matching.apply_threshold)
        self.notify_threshold = int(cfg.matching.notify_threshold)
        self.profile: dict = {}
        self.profile_placeholders: list[str] = []
        self.answers: dict = {}

    # ---------- candidate data ----------
    def load_profile(self):
        path = self.cfg.path("profile_file")
        self.profile, self.profile_placeholders = clean_profile(load_yaml(path))
        self.answers = load_yaml(self.cfg.path("answers_file"))
        self._profile_mtime = path.stat().st_mtime if path.exists() else 0

    def maybe_reload_profile(self) -> bool:
        """profile.yaml changed while the bot runs — re-read it without a restart."""
        path = self.cfg.path("profile_file")
        mtime = path.stat().st_mtime if path.exists() else 0
        if mtime == getattr(self, "_profile_mtime", None):
            return False
        try:
            self.load_profile()
        except Exception as e:
            log.warning("profile.yaml not read: %s", e)
            self._profile_mtime = mtime
            return False
        log.info("profile.yaml reloaded")
        return True

    def profile_warning(self) -> str:
        if self.profile_placeholders:
            return t("profile.yaml still has template values ({fields}) — the bot ignores them and uses the resume. "
                     "Fill in profile.yaml.", fields=", ".join(self.profile_placeholders))
        if not self.profile:
            return t("profile.yaml is empty — forms will be filled from the resume only")
        return ""

    @property
    def profile_text(self) -> str:
        return yaml.safe_dump(_clean(self.profile), allow_unicode=True, sort_keys=False).strip()

    @property
    def answers_text(self) -> str:
        if not self.answers:
            return ""
        return yaml.safe_dump(self.answers, allow_unicode=True, sort_keys=False).strip()

    def save_answer(self, question: str, answer: str):
        self.answers[question] = answer
        dump_yaml(self.cfg.path("answers_file"), self.answers)
        for job in self.jobs.values():
            job.answers_text = self.answers_text

    # ---------- lifecycle ----------
    @property
    def external(self) -> bool:
        return str(self.cfg.agent.mode).lower() == "external"

    async def start_core(self) -> list[str]:
        setup_logging(self.cfg)
        self.load_profile()
        if self.external:  # an external agent works via MCP — the bot needs neither models nor the browser
            return []
        warnings = await self.resumes.load()
        if self.profile_warning():
            warnings.append(self.profile_warning())
        if self.finder.search_model_warning:
            warnings.append(self.finder.search_model_warning)
        warnings += [t("plugin not loaded: {error}", error=e) for e in self.hooks.errors]
        await self.browser.start()
        self.browser.page_listener = self._on_new_page
        return warnings

    async def stop_core(self):
        await self.browser.stop()

    async def _on_new_page(self, page):
        await asyncio.sleep(0.3)
        if page in self.browser.created_pages:
            return
        opener = None
        try:
            opener = await page.opener()
        except Exception:
            pass
        for job in self.jobs.values():
            if opener is not None and opener in job.pages:
                if page not in job.pages:
                    job.pages.append(page)
                return
        if self.active_job and page not in self.active_job.pages:
            self.active_job.pages.append(page)

    async def wait_human_clear(self):
        await self.human_clear.wait()

    async def ask_user(self, job: Job, question: str) -> str | None:  # overridden by the interfaces
        return None

    # ---------- scoring ----------
    async def score(self, vid: int, page_text: str = "") -> dict:
        v = self.db.get(vid)
        verdict = await score_vacancy(self.llm, v["raw_text"], v["urls"], self.resumes.catalog(),
                                      self.profile_text, page_text, rules=scorer_rules(self.cfg))
        resume = self.resumes.get(verdict.get("resume"))
        verdict["resume"] = resume.name
        self.db.update(vid, verdict=verdict, score=verdict["score"], title=verdict.get("title", ""),
                       company=verdict.get("company", ""), resume_file=resume.name,
                       dedupe_key=dedupe_key(verdict, v["urls"]))
        return verdict

    # ---------- preparing a job ----------
    async def build_job(self, vid: int, forced: bool = False) -> tuple[Job | None, str]:
        """Opens the vacancy, re-scores it by the full page if needed, prepares the documents.
        → (job, "") or (None, the reason to skip)."""
        v = self.db.get(vid)
        verdict = v["verdict"] or await self.score(vid)
        await self.browser.ensure()  # the window may have been closed — it reopens with the same logins
        job = Job(vid=vid, vacancy=v, vacancy_text=v["raw_text"], profile_text=self.profile_text,
                  answers_text=self.answers_text, resume_text="", docs={})
        job.browser_gen = self.browser.restarts
        self.jobs[vid] = job
        self.active_job = job

        url = verdict.get("apply_url") or ""
        page_text = ""
        if url:
            page = await self.browser.new_page()
            job.pages.append(page)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await self.browser.settle(page)
                # "429 Too Many Requests": do not score an error page — wait and retry
                await self.browser.check_page(page)
                if "hirify.me" in page.url:
                    await show_original(page)  # the posting's own text rather than hirify's AI summary
                page_text = (await page.inner_text("body"))[:12000]
            except RateLimited:
                raise
            except Exception as e:
                log.warning("[%s] page did not open %s: %s", vid, url, e)
                if page.url in ("about:blank", "") or page.url.startswith("chrome-error"):
                    # the site does not answer at all — do not spend AI on documents, skip the vacancy
                    raise RuntimeError(t("site {host} does not open ({error})", host=urlparse(url).hostname,
                                         error=str(e).splitlines()[0][:150])) from None

        if page_text and len(page_text) > 400 and self.cfg.matching.rescore_with_page:
            new = await self.score(vid, page_text)
            old_score = verdict.get("score")
            verdict.update({k: new[k] for k in ("score", "reasons", "gaps", "red_flags", "resume", "tailor")
                            if k in new})
            if not verdict.get("title"):
                verdict["title"] = new.get("title", "")
            self.db.update(vid, verdict=verdict)
            if not forced and new.get("excluded"):  # the full text shows an excluded stack/industry
                return None, "🚫 " + t("excluded: {reason}", reason=new["excluded"])
            if not forced and verdict["score"] < self.notify_threshold:
                return None, t("after reading the full vacancy the score is {old} → {new}: {reasons}",
                               old=old_score, new=verdict["score"], reasons=verdict.get("reasons", ""))
        if page_text:
            job.vacancy_text = v["raw_text"] + "\n\n--- VACANCY PAGE ---\n" + page_text[:9000]
        page = job.current_page()
        if page and "hirify.me" in page.url:
            res = await reveal_on_page(page)  # contacts are needed later; this also shows hirify's scam warning
            if res["status"] in ("none", "login") and self.browser.cooldown(page.url) > 0:
                raise RateLimited(urlparse(page.url).hostname or "hirify.me", self.browser.cooldown(page.url))
            job.ctx["hirify"] = res
            verdict["hirify_contacts"] = {"status": res["status"], "raw": res["raw"][:1000], **res["contacts"]}
            self.db.update(vid, verdict=verdict)
            if res["status"] == "scam":
                return None, "⛔ " + t("hirify warns that the source channel of this vacancy has scammers{source}. "
                                       "Not applying.", source=f" ({res['source']})" if res.get("source") else "")

        await self.make_docs(job, verdict)
        return job, ""

    async def make_docs(self, job: Job, verdict: dict):
        """Resume (tailored if needed), cover letter and Telegram message — from job.vacancy_text."""
        vid = job.vid
        resume = self.resumes.get(verdict.get("resume"))
        mode = self.cfg.resumes.tailor
        tailor = mode == "always" or (mode == "auto" and bool(verdict.get("tailor")))
        docs = await prepare_documents(
            self.llm, self.browser, resume, job.vacancy_text, self.profile, self.profile_text,
            self.answers_text, tailor, self.cfg.path("resumes.output_folder") / str(vid),
            self.cfg.resumes.file_name,
        )
        docs["original_resume"] = resume.name
        job.docs = docs
        job.resume_text = resume.text
        job.vacancy = self.db.get(vid)
        self.db.update(vid, tailored_path=docs["resume_path"], cover_letter=docs["cover_letter"],
                       tg_message=docs["tg_message"], resume_file=resume.name)

    async def use_original(self, job: Job, verdict: dict, original: dict) -> dict:
        """The original posting was found: its data goes to whoever writes the application and fills the form — into
        the vacancy text (seen by the agent and by resume tailoring) and the vacancy card; the letter is rewritten
        if the company was unknown before. → contacts from the original page (if the search model found any)."""
        company = (original.get("company") or "").strip()
        known = (verdict.get("company") or "").strip()
        # "Hirify Global", "Company hidden" etc. are not the employer
        had_company = bool(known) and not re.search(r"hirify|hidden|скрыт|confidential|не указан|unknown", known, re.I)
        via = {"search_model": "by the search model", "ats": "on the company's job board"}.get(original.get("via"),
                                                                                                 "by web search")
        lines = [f"--- ORIGINAL POSTING (found {via}) ---",
                 f"URL: {original.get('url')}"]
        if original.get("page") and original["page"] != original.get("url"):
            lines.append(f"Page: {original['page']}")
        for label, key in (("Company", "company"), ("Title", "title"), ("Location", "location"),
                           ("Search notes", "notes")):
            if original.get(key):
                lines.append(f"{label}: {original[key]}")
        contacts = original.get("contacts") or {}
        if contacts:
            lines.append("Contacts on the original page: " + ", ".join(f"{k}: {v}" for k, v in contacts.items()))
        if original.get("page_text"):
            lines.append("Original posting text:\n" + original["page_text"][:3500])
        # at the start: the agent sees the first ~7000 characters of the vacancy text
        job.vacancy_text = "\n".join(lines) + "\n--- END ORIGINAL ---\n\n" + job.vacancy_text
        job.history.append(f"original posting: {original.get('url')}" + (f" — {company}" if company else ""))
        if company and not had_company:
            verdict["company"] = company
            self.db.update(job.vid, verdict=verdict, company=company)
            try:  # the letter and the message can now name the company
                await self.make_docs(job, verdict)
            except Exception as e:
                log.warning("[%s] documents not rewritten for the original: %s", job.vid, e)
        return contacts

    async def close_job(self, vid: int):
        job = self.jobs.pop(vid, None)
        if self.active_job is job:
            self.active_job = None
        if job:
            for p in job.pages:
                try:
                    if not p.is_closed():
                        await p.close()
                except Exception:
                    pass
