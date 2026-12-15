"""The Telegram bot: the user's account (Telethon userbot) reads the vacancy sources, the control bot talks to you."""
from __future__ import annotations

import asyncio
import html
import io
import itertools
import json
import logging
import os
import random
import re
import time
from datetime import date
from urllib.parse import quote_plus, urlparse

from telethon import Button, TelegramClient, events, types

from .agent import Job, Outcome
from .browser import RateLimited
from .config import ROOT, Config, set_env_var, set_yaml_field
from .contacts import POST_RE, has_contacts, merge_contacts, parse_contacts
from .control import ControlMixin
from .core import Core
from .filters import quick_exclude
from .finder import TG_POST_RE, SourceFinder, best_query, report_text
from .hirify import reveal_on_page
from .i18n import t
from .resumes import discover
from .sites import host_of, site_of
from .sources import Item, Source, build_sources, extract_urls
from .tglogin import login_user

log = logging.getLogger("app")

PAYWALL_STATUSES = ("locked",)  # contacts are behind the source's paid subscription
LOGIN_STATUSES = ("login",)


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def first_line(text: str) -> str:
    for line in (text or "").splitlines():
        line = re.sub(r"[*_`#]+", "", line).strip()
        if line:
            return line[:120]
    return ""


PID_FILE = ROOT / "data" / "bot.pid"


def bot_running() -> dict | None:
    """Is the bot running (./run.sh)? → {"pid", "mode"} or None."""
    try:
        info = json.loads(PID_FILE.read_text())
        os.kill(int(info["pid"]), 0)
        return info
    except Exception:
        return None


class VacancyTimeout(Exception):
    def __init__(self, minutes: float):
        super().__init__(f"did not finish in {minutes:g} min")
        self.minutes = minutes


class App(ControlMixin, Core):
    def __init__(self, cfg: Config):
        super().__init__(cfg)
        # (priority, order, id): 0 — what you asked for with a button, 1 — the normal queue
        self.queue: asyncio.PriorityQueue[tuple[int, int, int]] = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self.current_vid: int | None = None
        self._asking: set[int] = set()  # vacancies waiting for your answer (this time does not count for timeouts)
        self._human_jobs: list[int] = []  # "needs help": their tabs stay open
        self._hold_task: asyncio.Task | None = None
        self._hirify_login_warned = False
        self.worker_task: asyncio.Task | None = None
        self._browser_retried: set[int] = set()
        self._rl_count: dict[int, int] = {}  # how many times a vacancy hit a 429
        self._rl_told: dict[str, float] = {}  # when a 429 of a site was last reported
        self._searches: dict[int, asyncio.Task] = {}  # vacancies whose original the search model looks for
        self._search_sem = asyncio.Semaphore(2)
        self._main_task: asyncio.Task | None = None
        self.restart_requested = False
        self.paused = False
        self.pending_replies: dict[int, asyncio.Future] = {}
        self.owner_id: int | None = None
        self.sources: list[Source] = []
        self.user = TelegramClient(str(cfg.path("telegram.session")), cfg.tg_api_id, cfg.tg_api_hash)
        self.bot = TelegramClient(str(cfg.path("telegram.bot_session")), cfg.tg_api_id, cfg.tg_api_hash)
        self.bot.parse_mode = "html"
        self._limit_notified = ""

    async def enqueue(self, vid: int, urgent: bool = False):
        await self.queue.put((0 if urgent else 1, next(self._seq), vid))

    # ---------- "🙋 I'll help now": the bot freezes so tabs do not jump while you work in its window ----------
    @property
    def holding(self) -> bool:
        return not self.human_clear.is_set()

    def hold(self, minutes: float | None = None):
        minutes = float(minutes if minutes is not None else (self.cfg.apply.hold_min or 15))
        self.human_clear.clear()
        if self._hold_task:
            self._hold_task.cancel()

        async def auto_release():
            await asyncio.sleep(minutes * 60)
            self._hold_task = None
            if self.holding:
                self.human_clear.set()
                await self.notify(t("▶️ {minutes} min passed — resuming work.", minutes=f"{minutes:g}"))

        self._hold_task = asyncio.create_task(auto_release())

    def release(self):
        if self._hold_task:
            self._hold_task.cancel()
            self._hold_task = None
        self.human_clear.set()

    # ================= start =================
    async def login(self):
        """Telegram login: your account (code or QR) + the control bot."""
        me = await login_user(self.user, str(self.cfg.telegram.phone or ""), ROOT / "data")
        if getattr(me, "bot", False):
            raise SystemExit(t("data/userbot.session is logged in as a bot, but your account is needed. "
                               "Delete data/userbot.session and start again."))
        await self.bot.start(bot_token=self.cfg.tg_bot_token)
        return me

    async def run(self):
        if not (self.cfg.tg_api_id and self.cfg.tg_api_hash and self.cfg.tg_bot_token):
            raise SystemExit(t("Fill in TG_API_ID, TG_API_HASH and TG_BOT_TOKEN in .env"))
        self._main_task = asyncio.current_task()
        try:
            me = await self.login()
            warnings = await self.start_core()
            await self._serve(me, warnings)
        except asyncio.CancelledError:
            if not self.restart_requested:
                raise
        finally:
            try:
                if bot_running() and json.loads(PID_FILE.read_text())["pid"] == os.getpid():
                    PID_FILE.unlink()
            except Exception:
                pass
            if self.worker_task:
                self.worker_task.cancel()
            await self.stop_core()
            for client in (self.user, self.bot):
                try:
                    await client.disconnect()
                except Exception:
                    pass

    async def _serve(self, me, warnings: list[str]):
        self.owner_id = me.id
        self.sources = build_sources(self)
        for src in self.sources:
            await src.start()
            if src.error:
                warnings.append(f"{src.name}: {src.error}")
        bot_me = await self.bot.get_me()
        flag = ROOT / "data" / ".bot_started"
        if not flag.exists():  # the bot can write to you only after your /start
            await self.user.send_message(bot_me.username, "/start")
            flag.write_text("1")
        self._register()

        restored = 0
        if not self.external:  # in external mode the agent works through the queue via MCP, not the bot
            for v in self.db.by_status("queued", "preparing", "awaiting_approval", "submitting", "searching", limit=500):
                self.db.update(v["id"], status="queued")
                await self.enqueue(v["id"])
                restored += 1
        # "needs help" ones are not re-queued: the bot would get stuck again. They wait for "Continue".
        waiting = [] if self.external else self.db.by_status("needs_human", limit=100)

        names = ", ".join(esc(s.name) for s in self.sources) or "—"
        if self.external:
            text = t("🤖 Started in <b>external</b> mode (AGENT_MODE=external in .env): collecting vacancies from "
                     "{sources} and sending the Telegram applications the agent prepared. Claude/Codex scores and "
                     "applies via MCP — the bot itself does not apply in this mode.\nResumes in the folder: "
                     "{resumes} (the agent reads them). Waiting for the agent: {waiting}.\nFor the bot to apply "
                     "itself with the model from .env, set AGENT_MODE=bot (or /agent_mode bot).",
                     sources=names, resumes=self.count_resumes(), waiting=len(self.db.by_status("new", limit=500)))
        else:
            text = t("🤖 Started. Resumes: {resumes}. Threshold: {threshold}. Sources: {sources}.",
                     resumes=len(self.resumes.items), threshold=self.apply_threshold, sources=names)
        if self.hooks.names:
            text += "\n" + t("Plugins: {names}", names=esc(", ".join(self.hooks.names)))
        if restored:
            text += "\n" + t("Re-queued after the restart: {n}.", n=restored)
        if waiting:
            text += "\n" + t("Waiting for your help (the bot leaves them, the rest go on): {ids}. Retry — /retry ID, "
                             "drop — /skip ID.", ids=", ".join(f"#{v['id']}" for v in waiting[:15]))
        if warnings:
            text += "\n⚠️ " + "\n⚠️ ".join(esc(w) for w in warnings)
        await self.notify(text)
        log.info("ready. control bot: @%s", bot_me.username)
        print(f"Bot started ({'external mode: an agent does the work via MCP' if self.external else 'bot mode'}). "
              f"Control it in Telegram: @{bot_me.username}. Stop: Ctrl+C.")
        self._write_pid()
        asyncio.create_task(self.code_watch_loop())
        if any(s.polling for s in self.sources):
            asyncio.create_task(self.sources_loop())
        if not self.external:
            self.worker_task = asyncio.create_task(self.worker())
            if not self.profile.get("linkedin_url"):
                asyncio.create_task(self.detect_linkedin(quiet=True))
        await asyncio.gather(self.outbox_loop(), self.user.run_until_disconnected(), self.bot.run_until_disconnected())

    async def sources_loop(self):
        """Polls API / RSS / channel sources on their intervals."""
        next_at: dict[str, float] = {}
        await asyncio.sleep(10)
        while True:
            for src in [s for s in self.sources if s.polling]:
                if time.monotonic() < next_at.get(src.name, 0):
                    continue
                next_at[src.name] = time.monotonic() + max(120.0, src.interval)
                try:
                    items = await src.poll()
                except Exception as e:
                    log.warning("source %s: %s", src.name, e)
                    continue
                if items:
                    log.info("source %s: %d new", src.name, len(items))
                for item in items:
                    try:
                        await self.ingest_item(src, item)
                    except Exception:
                        log.exception("ingest %s", src.name)
            await asyncio.sleep(30)

    async def detect_linkedin(self, quiet: bool = False) -> str:
        """Takes your LinkedIn profile link from the bot's browser (where you are logged in) into profile.yaml."""
        if self.external:
            return t("The bot's browser is not running (external mode) — the agent can take the link, or put it "
                     "into profile.yaml yourself.")
        await asyncio.sleep(5 if quiet else 0)
        page = None
        try:
            page = await self.browser.new_page()
            await page.goto("https://www.linkedin.com/in/me/", wait_until="domcontentloaded", timeout=45000)
            for _ in range(10):
                if re.search(r"linkedin\.com/in/(?!me/?$)[^/?#]+", page.url):
                    break
                await asyncio.sleep(1)
            m = re.search(r"https://[\w.]*linkedin\.com/in/(?!me/?(?:[?#]|$))[^/?#]+", page.url)
        except Exception as e:
            log.warning("LinkedIn: %s", e)
            m = None
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass
        if not m:
            return t("Did not work: the bot's browser is not logged in to LinkedIn. Log in "
                     "(/login https://www.linkedin.com/login) and repeat /linkedin.")
        url = re.sub(r"https://[\w.]*linkedin\.com", "https://www.linkedin.com", m.group(0)) + "/"
        set_yaml_field(self.cfg.path("profile_file"), "linkedin_url", url)
        self.maybe_reload_profile()
        log.info("LinkedIn: %s", url)
        if quiet:
            await self.notify(t("🔗 Took your LinkedIn link from the bot's browser and saved it to profile.yaml: "
                                "{url}", url=esc(url)))
        return t("🔗 Saved to profile.yaml: {url}", url=esc(url))

    # ================= code updates: restart without you =================
    WATCH = ("autoapply/*.py", "autoapply/*/*.py", "autoapply/locales/*.json", "private/*/*.py", "plugins/*/*.py",
             "requirements.txt", "config.yaml")

    def code_signature(self) -> tuple:
        files = sorted(p for pattern in self.WATCH for p in ROOT.glob(pattern))
        return tuple((str(p), p.stat().st_mtime) for p in files if p.exists())

    def busy_reason(self) -> str:
        if self.current_vid is not None:
            return t("preparing application #{vid}", vid=self.current_vid)
        if self._asking:
            return t("waiting for your answer to a form question")
        if self.db.by_status("submitting", limit=1):
            return t("submitting an application")
        if self.pending_approvals():
            return t("applications are waiting for your \"Send\"")
        if self._human_jobs:
            return t("\"needs help\" tabs are open")
        if self._searches:
            return t("the search model is looking for originals ({n})", n=len(self._searches))
        return ""

    async def code_watch_loop(self):
        """The bot's code was updated — restart as soon as the bot is free."""
        start = self.code_signature()
        told = ""
        while True:
            await asyncio.sleep(20)
            try:
                if self.code_signature() == start:
                    continue
            except Exception:
                continue
            await asyncio.sleep(5)  # files may still be being written
            busy = self.busy_reason()
            if not busy:
                await self.restart(t("the bot's code was updated"))
                return
            if busy != told:
                told = busy
                await self.notify(t("♻️ The bot's code was updated. I'll restart myself when I'm free (now: {busy}).",
                                    busy=busy),
                                  buttons=[Button.inline(t("♻️ Restart now"), "restart:0")])

    async def restart(self, why: str = ""):
        log.info("restarting: %s", why)
        try:
            await self.notify(t("♻️ Restarting") + (f" ({why})" if why else "") + "…")
        except Exception:
            pass
        self.restart_requested = True
        if self._main_task:
            self._main_task.cancel()

    def _write_pid(self):
        PID_FILE.write_text(json.dumps({"pid": os.getpid(), "mode": "external" if self.external else "bot"}))

    # ================= working mode: bot ⇄ external =================
    @property
    def mode(self) -> str:
        return "external" if self.external else "bot"

    async def set_mode(self, mode: str) -> str:
        """Switches the mode at runtime and stores it in .env (AGENT_MODE)."""
        mode = (mode or "").strip().lower()
        if mode not in ("bot", "external"):
            return t("Modes: <code>bot</code> or <code>external</code>.")
        if mode == self.mode:
            return t("Already in <b>{mode}</b> mode.", mode=mode)
        if mode == "bot":
            self.cfg["agent"]["mode"] = "bot"
            try:
                warnings = await self.resumes.load()
                if not self.browser.running:
                    await self.browser.start()
                    self.browser.page_listener = self._on_new_page
            except Exception as e:
                self.cfg["agent"]["mode"] = "external"
                busy = any(x in str(e) for x in ("ProcessSingleton", "SingletonLock", "already in use"))
                return (t("❌ Not switched: the bot's browser is open by the agent (Claude via MCP). Close that "
                          "browser window and repeat.") if busy else t("❌ Not switched: {e}", e=esc(e)))
            self.queue = asyncio.PriorityQueue()
            requeued = 0
            for v in self.db.by_status("queued", "preparing", "awaiting_approval", "submitting", "searching", limit=500):
                self.db.update(v["id"], status="queued")
                await self.enqueue(v["id"])
                requeued += 1
            fresh = [v["id"] for v in self.db.by_status("new", limit=300)]
            self.worker_task = asyncio.create_task(self.worker())
            if fresh:
                asyncio.create_task(self._route_many(fresh))
            self._save_mode("bot")
            text = t("🤖 <b>bot</b> mode: I score vacancies and prepare applications myself with the model from .env. "
                     "Resumes: {n}.", n=len(self.resumes.items))
            if fresh:
                text += "\n" + t("Scoring {n} vacancies that were waiting for the agent.", n=len(fresh))
            if requeued:
                text += "\n" + t("In the queue: {n}.", n=requeued)
            if warnings:
                text += "\n⚠️ " + "\n⚠️ ".join(esc(w) for w in warnings)
            return text
        # bot → external: stop the worker and give the browser to the agent
        self.cfg["agent"]["mode"] = "external"
        self.release()
        task, self.worker_task = self.worker_task, None
        if task:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.queue = asyncio.PriorityQueue()
        for vid in list(self.jobs):
            await self.close_job(vid)
        self._human_jobs.clear()
        handed = 0
        for v in self.db.by_status("queued", "preparing", "awaiting_approval", "submitting", "needs_human",
                                   limit=500):
            self.db.update(v["id"], status="new", note=t("handed to the agent"))
            handed += 1
        await self.browser.stop()  # the agent needs the browser profile
        self._save_mode("external")
        return (t("🧠 <b>external</b> mode: I collect vacancies and send the Telegram applications the agent "
                  "prepared. Claude (or Codex) scores and applies via MCP — ask it in the Claude app to \"process "
                  "the new vacancies\".")
                + ("\n" + t("Handed unfinished ones to the agent: {n}.", n=handed) if handed else ""))

    async def _route_many(self, vids: list[int]):
        for vid in vids:
            if self.external:
                return
            v = self.db.get(vid)
            if v and v["status"] == "new":
                try:
                    await self.route(vid)
                except Exception:
                    log.exception("route #%s", vid)

    def _save_mode(self, mode: str):
        self._write_pid()
        try:
            set_env_var("AGENT_MODE", mode)
        except Exception as e:
            log.warning("AGENT_MODE not written to .env: %s", e)

    def count_resumes(self):
        """How many resumes are in CV_PATH (without AI — for the external mode)."""
        try:
            groups, _ = discover(self.cfg.path("resumes.folder"),
                                 {self.cfg.path("resumes.output_folder"), ROOT / "data"})
            return len(groups)
        except Exception as e:
            log.warning("resumes: %s", e)
            return "?"

    async def outbox_loop(self):
        """Sends the Telegram messages that the agent queued via MCP."""
        while True:
            for item in self.db.outbox_pending():
                err = ""
                try:
                    await self.send_tg_direct(item["to_user"], item["text"], item["file"])
                except Exception as e:
                    err = str(e)[:300]
                    log.warning("outbox #%s: %s", item["id"], err)
                self.db.outbox_done(item["id"], err)
                v = self.db.get(item["vacancy_id"]) if item["vacancy_id"] else None
                if v and not err:
                    self.db.update(v["id"], status="applied", channel="telegram", target=item["to_user"])
                    await self.mark_applied(v)
                head = self.head(v) if v else ""
                await self.notify(t("✉️ The agent sent an application to {to}: {head}", to=esc(item["to_user"]),
                                    head=head) if not err else
                                  t("❌ The agent could not send to {to}: {err}", to=esc(item["to_user"]), err=esc(err)))
            await asyncio.sleep(5)

    async def send_tg_direct(self, to_user: str, text: str, file: str = ""):
        ent = await self.user.get_entity(to_user)
        if not isinstance(ent, types.User) or ent.bot:
            raise ValueError(t("{to} is not a personal account", to=to_user))
        await self.user.send_message(ent, text)
        if file and os.path.exists(file):
            await self.user.send_file(ent, file, force_document=True)

    def _register(self):
        @self.bot.on(events.NewMessage(incoming=True))
        async def _cmd(event):
            if event.sender_id != self.owner_id:
                return
            try:
                await self.on_owner_message(event)
            except Exception as e:
                log.exception("command failed")
                await event.reply(t("Error: {e}", e=esc(e)))

        @self.bot.on(events.CallbackQuery())
        async def _cb(event):
            if event.sender_id != self.owner_id:
                return
            try:
                await self.on_callback(event)
            except Exception as e:
                log.exception("callback failed")
                await event.answer(t("Error: {e}", e=e)[:190], alert=True)

    # ================= notifications =================
    async def notify(self, text: str, buttons=None, file=None, reply_to=None):
        if len(text) > 4000:
            text = text[:3990] + "…"
        if file is not None:
            return await self.bot.send_file(self.owner_id, file, caption=text[:1000] if text else None,
                                            buttons=buttons, force_document=True)
        return await self.bot.send_message(self.owner_id, text, buttons=buttons, link_preview=False,
                                           reply_to=reply_to)

    def head(self, v: dict) -> str:
        score = v.get("score")
        title = esc(v.get("title") or t("Vacancy"))
        company = esc(v.get("company") or "")
        s = f"<b>{score}/100 · {title}</b>" if score is not None else f"<b>{title}</b>"
        if company:
            s += f" — {company}"
        return s + f"  <i>#{v['id']}</i>"

    def vacancy_url(self, v: dict) -> str:
        verdict = v.get("verdict") or {}
        return (verdict.get("apply_url") or (v.get("meta") or {}).get("url")
                or (v["urls"][0] if v.get("urls") else ""))

    # ================= incoming vacancies =================
    def source_for(self, v: dict | None) -> Source | None:
        name = (v or {}).get("source")
        return next((s for s in self.sources if s.name == name), None)

    async def ingest_item(self, source: Source, item: Item, forced: bool = False) -> int | None:
        urls = list(dict.fromkeys(([item.url] if item.url else []) + list(item.urls or [])))
        meta = {**item.meta, **({"url": item.url} if item.url else {})}
        vid = self.db.add_vacancy(item.tg_msg_id, item.full_text(), urls, source=source.name, ext_id=item.ext_id,
                                  meta=meta)
        if vid is None:
            return None
        await self.route(vid, forced)
        return vid

    async def ingest_manual(self, text: str, urls: list[str]):
        vid = self.db.add_vacancy(None, text, urls, source="manual")
        await self.notify(t("Got vacancy #{vid}, scoring…", vid=vid))
        await self.route(vid, forced=True)

    async def route(self, vid: int, forced=False):
        if self.external:  # an external agent scores and applies via MCP
            v = self.db.get(vid)
            self.db.update(vid, title=first_line(v["raw_text"]), note=t("waiting for the agent"))
            log.info("#%s saved for the agent: %s", vid, first_line(v["raw_text"]))
            if forced:
                await self.notify(t("📥 Vacancy #{vid} saved — the agent (Claude/Codex via MCP) will process it.",
                                    vid=vid))
            return
        self.maybe_reload_profile()
        if not forced:  # an excluded stack/industry is visible from the title and tags — no AI needed
            reason = quick_exclude(self.db.get(vid)["raw_text"], self.cfg)
            if reason:
                self.db.update(vid, status="skipped", note=t("excluded: {reason}", reason=reason))
                log.info("#%s excluded (%s): %s", vid, reason, first_line(self.db.get(vid)["raw_text"]))
                return
        try:
            verdict = await self.score(vid)
        except Exception as e:
            log.exception("score failed")
            self.db.update(vid, status="failed", note=t("scoring error: {e}", e=e))
            await self.notify(t("❌ Could not score vacancy #{vid}: {e}", vid=vid, e=esc(e)))
            return
        v = self.db.get(vid)
        dup = self.db.find_duplicate(v["dedupe_key"], vid)
        if dup and not forced:
            self.db.update(vid, status="skipped", note=t("duplicate of #{id}", id=dup["id"]))
            return
        if verdict.get("excluded") and not forced:  # never offered — silently
            self.db.update(vid, status="skipped", note=t("excluded: {reason}", reason=verdict["excluded"]))
            log.info("#%s excluded (%s): %s", vid, verdict["excluded"], verdict.get("title"))
            return
        score = verdict["score"]
        why = esc(verdict.get("reasons", ""))
        if forced or score >= self.apply_threshold:
            self.db.update(vid, status="queued")
            await self.enqueue(vid, urgent=forced)
            if self.cfg.matching.notify_queued or forced:
                await self.notify(f"🔎 {self.head(v)}\n{why}\n" + t("Queued for preparing an application."),
                                  buttons=[Button.inline(t("⏭ Skip"), f"skip:{vid}")])
        elif score >= self.notify_threshold:
            self.db.update(vid, status="notified")
            gaps = "; ".join(verdict.get("gaps", [])[:4])
            url = self.vacancy_url(v)
            await self.notify(
                f"🟡 {self.head(v)}\n{why}" + ("\n" + t("Gaps: {gaps}", gaps=esc(gaps)) if gaps else ""),
                buttons=[[Button.inline(t("▶️ Apply anyway"), f"force:{vid}"),
                          Button.inline(t("⏭ Skip"), f"skip:{vid}")]]
                + ([[Button.url(t("Open"), url)]] if url.startswith("http") else []),
            )
        else:
            self.db.update(vid, status="skipped", note=t("low score: {reasons}", reasons=verdict.get("reasons", "")))
            log.info("#%s skipped (%s): %s", vid, score, verdict.get("title"))

    # ================= the work loop =================
    def pending_approvals(self) -> int:
        return len(self.db.by_status("awaiting_approval", limit=100))

    async def worker(self):
        cap = int(self.cfg.apply.max_pending_approvals)
        limit = int(self.cfg.matching.daily_limit)
        while True:
            _, _, vid = await self.queue.get()
            told = False
            while self.paused or self.pending_approvals() >= cap:
                if not self.paused and not told:
                    told = True
                    await self.notify(t("⏸ {cap} applications are waiting for your decision (\"Send\" or \"Skip\") — "
                                        "I'll start the next one as soon as you decide at least one. /queue — the list.",
                                        cap=cap))
                await asyncio.sleep(3)
            await self.human_clear.wait()
            while self.db.applied_today() >= limit:
                today = date.today().isoformat()
                if self._limit_notified != today:
                    self._limit_notified = today
                    await self.notify(t("⏸ The daily limit of {limit} applications is reached, I'll continue tomorrow.",
                                        limit=limit))
                await asyncio.sleep(900)
            v = self.db.get(vid)
            if not v or v["status"] != "queued":
                continue
            await self.wait_rate_limits()  # a site asked for a pause — wait it out first
            self.current_vid = vid
            try:
                await self.limited(vid, self.process(vid))
            except VacancyTimeout as e:
                await self.on_timeout(vid, e.minutes)
            except RateLimited as e:
                await self.on_rate_limited(vid, e)
            except Exception as e:
                if self.browser.is_closed_error(e) and await self.retry_after_browser_close(vid):
                    continue
                log.exception("process failed")
                url = self.job_url(vid)
                self.db.update(vid, status="failed", note=str(e)[:500])
                await self.notify(f"❌ {self.head(self.db.get(vid))}\n"
                                  + t("Error: {e}", e=esc(str(e)[:500])) + "\n" + t("Moving on."),
                                  buttons=self.problem_buttons(vid, url, retry=True))
                await self.close_job(vid)
            finally:
                self.current_vid = None

    # ---------- a site answers "429 Too Many Requests" ----------
    async def wait_rate_limits(self):
        for host in list(self.browser.host_gap):
            left = self.browser.cooldown(host)
            if left > 0:
                log.info("%s asked for a pause — waiting %d s before the next vacancy", host, left)
                await asyncio.sleep(left + random.uniform(2, 8))

    async def on_rate_limited(self, vid: int, e: RateLimited):
        """The vacancy is not lost: it goes back to the queue and continues after the pause (from the same place
        if the tab with the filled form is alive). This is reported once, not for every vacancy."""
        n = self._rl_count[vid] = self._rl_count.get(vid, 0) + 1
        if n > 6:
            self.db.update(vid, status="failed", note=t("{host} keeps answering 429", host=e.host))
            await self.notify(f"❌ {self.head(self.db.get(vid))}\n"
                              + t("{host} answered \"429 Too Many Requests\" 6 times in a row. Put this vacancy "
                                  "aside.", host=esc(e.host)),
                              buttons=self.problem_buttons(vid, self.job_url(vid), retry=True))
            await self.close_job(vid)
            return
        self.db.update(vid, status="queued", note=t("waiting: {host} asks for a pause (429)", host=e.host))
        log.info("#%s: %s answered 429 — retrying in %d s", vid, e.host, e.wait)
        now = time.monotonic()
        if now - self._rl_told.get(e.host, -1e9) > 1800:
            self._rl_told[e.host] = now
            await self.notify(t("⏳ {host} answered \"429 Too Many Requests\" (the bot came too often). Nothing is "
                                "lost: pausing ~{minutes} min, visiting less often and continuing from the same "
                                "place.", host=esc(e.host), minutes=max(1, round(e.wait / 60))))

        async def later():
            await asyncio.sleep(e.wait + random.uniform(3, 10))
            cur = self.db.get(vid)
            if cur and cur["status"] == "queued":
                await self.enqueue(vid, urgent=True)

        asyncio.create_task(later())

    async def limited(self, vid: int, coro):
        """Works on the vacancy for at most apply.vacancy_timeout_min minutes.
        Time the bot waits for you (a form question, "I'll help now") does not count."""
        limit = float(self.cfg.apply.vacancy_timeout_min or 0) * 60
        task = asyncio.ensure_future(coro)
        if limit <= 0:
            return await task
        used, last = 0.0, time.monotonic()
        try:
            while True:
                await asyncio.wait({task}, timeout=1)
                now = time.monotonic()
                if not self.holding and vid not in self._asking:
                    used += now - last
                last = now
                if task.done():
                    return task.result()
                if used >= limit:
                    log.warning("#%s: did not finish in %s min — skipping", vid, limit / 60)
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                    raise VacancyTimeout(limit / 60)
        except asyncio.CancelledError:
            task.cancel()
            raise

    def job_url(self, vid: int) -> str:
        job = self.jobs.get(vid)
        page = job.current_page() if job else None
        if page is not None and page.url.startswith("http"):
            return page.url
        v = self.db.get(vid)
        return self.vacancy_url(v) if v else ""

    def problem_buttons(self, vid: int, url: str, retry: bool = False, manual: bool = False) -> list:
        """Buttons under a problem message: retry, do it yourself, skip this site from now on, open."""
        rows = []
        first = []
        if retry:
            first.append(Button.inline(t("🔁 Retry"), f"retry:{vid}"))
        if manual:
            first.append(Button.inline(t("🖐 I'll finish it"), f"manual:{vid}"))
        if first:
            rows.append(first)
        site = site_of(url) if url.startswith("http") else ""
        if site and self.skip_sites.can_skip(site) and not self.skip_sites.match(site):
            v = self.db.get(vid)
            verdict = (v or {}).get("verdict") or {}
            if verdict.get("problem_site") != site:
                verdict["problem_site"] = site
                self.db.update(vid, verdict=verdict)
            rows.append([Button.inline(t("🚫 Never visit {site}", site=site), f"skipsite:{vid}")])
        if url.startswith("http"):
            rows.append([Button.url(t("Open"), url)])
        return rows or None

    async def on_timeout(self, vid: int, minutes: float):
        url = self.job_url(vid)
        host = host_of(url)
        self.db.update(vid, status="failed", note=t("did not finish in {minutes} min ({host})",
                                                    minutes=f"{minutes:g}", host=host))
        await self.notify(
            f"⏱ {self.head(self.db.get(vid))}\n"
            + t("Did not make it in {minutes} min ({host} is slow or the agent got stuck) — skipped it, moving on.",
                minutes=f"{minutes:g}", host=esc(host) or t("the site")),
            buttons=self.problem_buttons(vid, url, retry=True, manual=True))
        await self.close_job(vid)

    async def process(self, vid: int):
        self.maybe_reload_profile()
        v = self.db.get(vid)
        job = self.jobs.get(vid)
        if job and job.stage == "search_done":  # the search model answered — decide where to apply
            self.db.update(vid, status="preparing")
            self.active_job = job
            job.browser_gen = self.browser.restarts
            await self.route_decide(job, **job.ctx)
            return
        if job and job.stage and job.current_page():  # "▶️ Continue": the tab is still open — from the same place
            self.db.update(vid, status="preparing")
            self.active_job = job
            if job.stage == "contacts":
                await self.route_contacts(job)
            else:
                await self.handle_outcome(job, await self.agent.run(job))
            return
        if job:
            await self.close_job(vid)
        url = self.vacancy_url(v)
        site = self.skip_sites.match(url) if url.startswith("http") else None
        if site:
            self.db.update(vid, status="manual", note=t("site {site} is in the skip list", site=site))
            await self.notify(f"🖐 {self.head(v)}\n"
                              + t("The link leads to {site}, which is in the skip list — apply yourself if "
                                  "interested.", site=esc(site)), buttons=[[Button.url(t("Open"), url)]])
            return
        forced = v["source"] == "manual" or (v["note"] or "").startswith("forced")
        reason = "" if forced else quick_exclude(v["raw_text"], self.cfg)
        if reason:  # queued before this exclusion appeared
            self.db.update(vid, status="skipped", note=t("excluded: {reason}", reason=reason))
            log.info("#%s excluded (%s)", vid, reason)
            return
        self.db.update(vid, status="preparing")
        job, skip_reason = await self.build_job(vid, forced=forced)
        if job is None and skip_reason.startswith("🚫"):  # exclusions (stack, industry) — silently
            self.db.update(vid, status="skipped", note=skip_reason[2:].strip())
            log.info("#%s %s", vid, skip_reason)
            await self.close_job(vid)
            return
        if job is None:
            self.db.update(vid, status="skipped", note=skip_reason)
            scam = skip_reason.startswith("⛔")  # hirify's scam warning — no "apply anyway" button
            await self.notify(f"{'' if scam else '⏭ '}{self.head(self.db.get(vid))}\n{esc(skip_reason)}",
                              buttons=None if scam else [Button.inline(t("▶️ Apply anyway"), f"force:{vid}")])
            await self.close_job(vid)
            return
        await self.route_contacts(job)

    async def route_contacts(self, job: Job):
        """Where to apply: a Telegram contact, a link from the source or the original posting found on the web."""
        vid = job.vid
        v = self.db.get(vid)
        verdict = v["verdict"]
        job.stage = "contacts"
        contacts = parse_contacts(verdict.get("contact") or "", [])
        # 1) the source's own way to show contacts (e.g. hirify's "Show contacts" button in Telegram)
        src = self.source_for(v)
        revealed = await src.reveal_contacts(v) if src else None
        if revealed:
            contacts = merge_contacts(revealed, contacts)
            verdict["revealed"] = revealed
            job.vacancy_text += "\n\nCONTACTS FROM THE SOURCE BOT:\n" + revealed["raw"][:1500]
        # 2) the vacancy page on hirify → "Contacts" → "Links to apply"
        page_status = ""
        page = job.current_page()
        if not has_contacts(contacts) and page and "hirify.me" in page.url:
            res = job.ctx.pop("hirify", None) or await reveal_on_page(page)  # usually checked in build_job already
            if res["status"] in ("none", "login") and self.browser.cooldown(page.url) > 0:
                # contacts did not show because of a 429 — that is not "no contacts": retry after the pause
                raise RateLimited(site_of(page.url), self.browser.cooldown(page.url))
            page_status = res["status"]
            verdict["hirify_contacts"] = {"status": res["status"], "raw": res["raw"][:1000], **res["contacts"]}
            self.db.update(vid, verdict=verdict)
            if res["status"] == "ok":
                contacts = merge_contacts(contacts, res["contacts"])
                job.vacancy_text += "\n\nCONTACTS FROM THE VACANCY PAGE:\n" + res["raw"][:1500]
            elif res["status"] == "login":
                await self.warn_hirify_login()
            elif res["status"] == "scam":
                self.db.update(vid, status="skipped", note=t("hirify: scammers in the source channel"))
                await self.notify(f"⛔ {self.head(v)}\n" + t("hirify warns that the source channel of this vacancy "
                                                            "has scammers. Not applying."))
                await self.close_job(vid)
                return
        # 2b) links to Telegram channel posts — read the post and take the recruiter's contact from it
        if contacts.get("posts") and not (contacts["tg"] or contacts["emails"]):
            contacts = await self.expand_tg_posts(contacts, job)
        # 3) the original posting on the web
        walled = page_status in PAYWALL_STATUSES + LOGIN_STATUSES
        mode = self.cfg.finder.mode
        need_search = mode == "always" or (mode == "missing" and (walled or not has_contacts(contacts)))
        if walled and not self.hooks.search_when_paywalled:
            need_search = False  # the public version respects the source's paywall / login
        original = None
        if need_search:
            original = verdict.get("original")  # already found with /find — do not search twice
            if not original:
                try:  # the main search; the search model (if set) runs below, in the background
                    original = await self.finder.find(job.vacancy_text, title=verdict.get("title") or "",
                                                      company=verdict.get("company") or "", use_model=False)
                except Exception as e:
                    log.warning("finder: %s", e)
                verdict["original"] = {k: x for k, x in original.items() if k != "page_text"} if original else None
                verdict["original_search"] = self.finder.last_report
        self.db.update(vid, verdict=verdict)
        if need_search and not original and self.finder.has_model and not has_contacts(contacts):
            # the search model is slow — do not hold the queue: search in the background, the vacancy comes back
            await self.start_model_search(job, verdict, contacts, page_status)
            return
        await self.route_decide(job, contacts, page_status, original)

    async def route_decide(self, job: Job, contacts: dict, hirify_status: str, original: dict | None):
        """Contacts and (if found) the original are known — choose where to apply."""
        vid = job.vid
        verdict = self.db.get(vid)["verdict"]
        mode = self.cfg.finder.mode
        if original and TG_POST_RE.match(original.get("url") or ""):
            # the original is a Telegram channel post: take the recruiter's contact from it
            contacts = await self.expand_tg_posts(merge_contacts(contacts, {"posts": [original["url"]]}), job)
            await self.use_original(job, verdict, original)
            original = None
        if original:  # the original's data (link, company, text, contacts) — for whoever writes the application
            found_contacts = await self.use_original(job, verdict, original)
            extra = " ".join(x for k, x in found_contacts.items() if k in ("email", "telegram"))
            if extra:
                contacts = merge_contacts(contacts, parse_contacts(extra, []))
        self.db.update(vid, verdict=verdict)
        job.vacancy = self.db.get(vid)

        tg_ok = bool(contacts["tg"]) and self.cfg.apply.telegram_contacts
        start_url = original["url"] if original else (contacts["urls"][0] if contacts["urls"] else "")
        prefer_tg = self.cfg.apply.prefer == "telegram" and not (original and mode == "always")
        if tg_ok and (prefer_tg or not start_url):
            await self.handle_outcome(job, Outcome("telegram", target=contacts["tg"][0]))
            return
        skipped = self.skip_sites.match(start_url) if start_url else None
        if skipped:
            await self.handle_outcome(job, Outcome(
                "manual", reason=t("the application is on {site}, which is in the skip list. Link: {url}",
                                   site=skipped, url=start_url)))
            return
        if start_url:
            page = job.current_page() or await self.browser.new_page()
            if page not in job.pages:
                job.pages.append(page)
            src = "found the original posting" if original else "the source gave an application link"
            job.history.append(f"{src}: {start_url}")
            before = page.url
            try:
                await page.goto(start_url, wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                log.warning("goto %s: %s", start_url, e)
                if page.url in (before, "about:blank", "") or page.url.startswith("chrome-error"):
                    await self.handle_outcome(job, Outcome(
                        "failed", reason=t("site {host} does not open ({error}) — skipped it, moving on",
                                           host=host_of(start_url), error=str(e).splitlines()[0][:120])))
                    return
        elif contacts["emails"]:
            await self.handle_outcome(job, Outcome("email", target=contacts["emails"][0]))
            return
        elif hirify_status in PAYWALL_STATUSES:
            if self.hooks.search_when_paywalled:
                await self.handle_outcome(job, self.not_found_outcome(verdict, t("Contacts on hirify are Plus-only")))
            else:
                await self.handle_outcome(job, self.paywall_outcome(job))
            return
        elif hirify_status in LOGIN_STATUSES:
            await self.handle_outcome(job, Outcome(
                "manual", retry=True,
                reason=t("hirify shows contacts only after logging in. Log in to hirify in the bot's window and "
                         "press \"Retry\".")))
            return
        if not job.pages and verdict.get("apply_url"):  # the tab was closed during the search — open it again
            page = await self.browser.new_page()
            job.pages.append(page)
            try:
                await page.goto(verdict["apply_url"], wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                log.warning("goto %s: %s", verdict["apply_url"], e)
        if not job.pages:
            await self.handle_outcome(job, Outcome("failed", reason=t("no link and no contact")))
            return
        job.stage = "agent"
        out = await self.agent.run(job)
        page = job.current_page()
        if (out.kind in ("failed", "human") and re.search(r"\bplus\b", out.reason or "", re.I)
                and page and "hirify" in page.url and not original):
            out = (self.not_found_outcome(verdict, t("Contacts on hirify are Plus-only"))
                   if self.hooks.search_when_paywalled else self.paywall_outcome(job))
        await self.handle_outcome(job, out)

    def paywall_outcome(self, job: Job) -> Outcome:
        """The source keeps the contacts behind its paid subscription: the bot does not try to get around it."""
        return Outcome("manual", reason=t("hirify shows the contacts of this vacancy only with a paid Plus "
                                          "subscription. If you have Plus, log in to hirify in the bot's window and "
                                          "press \"Retry\"; otherwise skip it."), retry=True)

    async def expand_tg_posts(self, contacts: dict, job: Job) -> dict:
        """t.me/channel/123 links are posts, not people: read the post with your account and take the contact."""
        for link in (contacts.get("posts") or [])[:3]:
            m = POST_RE.match(link)
            if not m:
                continue
            channel, mid = m.group(1), int(m.group(2))
            try:
                msg = await self.user.get_messages(channel, ids=mid)
            except Exception as e:
                log.info("post %s not read: %s", link, e)
                continue
            if not msg or not (msg.message or "").strip():
                continue
            found = parse_contacts(msg.message, extract_urls(msg), ignore_usernames=("hirifyme_bot", channel))
            found["posts"] = []
            contacts = merge_contacts(contacts, found)
            job.vacancy_text += f"\n\nTELEGRAM POST {link}:\n{msg.message[:1500]}"
            log.info("#%s post %s → %s", job.vid, link, {k: x for k, x in found.items() if x})
        return contacts

    async def start_model_search(self, job: Job, verdict: dict, contacts: dict, hirify_status: str):
        vid = job.vid
        job.stage = "searching"
        job.ctx = {"contacts": contacts, "hirify_status": hirify_status, "original": None}
        await self.close_job_pages(job)  # do not keep tabs while waiting for the answer
        self.db.update(vid, status="searching", note=t("the search model is looking for the original"))
        log.info("#%s: main search found nothing — the search model works in the background, next vacancy", vid)
        self._searches[vid] = asyncio.create_task(self._model_search_task(job, verdict))

    async def _model_search_task(self, job: Job, verdict: dict):
        vid = job.vid
        original, finder = None, None
        try:
            async with self._search_sem:
                finder = SourceFinder(self.llm, self.browser, self.cfg, self.hooks)  # its own report
                finder.last_report = json.loads(json.dumps(verdict.get("original_search") or {}))
                original = await finder.find_with_model(job.vacancy_text, title=verdict.get("title") or "")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("#%s search model: %s", vid, e)
        finally:
            self._searches.pop(vid, None)
        v = self.db.get(vid)
        if not v or v["status"] != "searching" or self.jobs.get(vid) is not job:
            return  # the vacancy was skipped or restarted meanwhile
        verdict = v["verdict"]
        if finder:
            verdict["original_search"] = finder.last_report
        verdict["original"] = {k: x for k, x in original.items() if k != "page_text"} if original else None
        job.ctx["original"] = original
        job.stage = "search_done"
        self.db.update(vid, verdict=verdict, status="queued", note="")
        log.info("#%s: the search model answered (%s) — continuing the vacancy", vid,
                 "found" if original else "not found")
        await self.enqueue(vid, urgent=True)

    async def find_report(self, vid: int) -> str:
        """/find ID: searches for the original posting and reports what was found (to check the search)."""
        v = self.db.get(vid)
        if not v:
            return t("There is no vacancy #{vid}.", vid=vid)
        verdict = v["verdict"] or {}
        if ((verdict.get("hirify_contacts") or {}).get("status") in PAYWALL_STATUSES
                and not self.hooks.search_when_paywalled):
            return t("#{vid}: hirify keeps the contacts of this vacancy behind Plus — the bot does not search for "
                     "a way around it.", vid=vid)
        text = v["raw_text"]
        hirify = next((u for u in v["urls"] or [] if "hirify" in u), "")
        if hirify:
            try:
                _, page = await self.finder.page_text(hirify)
                text += "\n\n--- VACANCY PAGE ---\n" + page[:9000]
            except Exception as e:
                log.warning("find: hirify page: %s", e)
        try:
            found = await self.finder.find(text, title=verdict.get("title") or "", company=verdict.get("company") or "")
        except Exception as e:
            return t("The search failed: {e}", e=esc(e))
        verdict["original"] = {k: x for k, x in found.items() if k != "page_text"} if found else None
        verdict["original_search"] = self.finder.last_report
        self.db.update(vid, verdict=verdict)
        out = f"#{vid} {esc(verdict.get('title') or '')}\n{esc(report_text(self.finder.last_report))}"
        if found:
            out += "\n\n" + t("✅ Original: {url}\nApply through it — /retry {vid}", url=esc(found["url"]), vid=vid)
        return out

    def not_found_outcome(self, verdict: dict, why: str) -> Outcome:
        """The original was not found: show what was searched and where, plus a button to search yourself."""
        rep = verdict.get("original_search") or {}
        text = (t("{why}, and the original posting was not found on the web.", why=why) + "\n"
                + (report_text(rep) or t("(the original search did not run)")))
        q = best_query(rep) or f'"{verdict.get("title") or ""}"'
        return Outcome("manual", reason=text, retry=True,
                       links=[(t("🔎 Search Google"), "https://www.google.com/search?q=" + quote_plus(q))])

    async def warn_hirify_login(self):
        """hirify asks to log in — offer it once per run without stopping the work."""
        if self._hirify_login_warned:
            return
        self._hirify_login_warned = True
        await self.notify(
            t("🔑 hirify does not show contacts without logging in. Moving on for now.\nFor the bot to see "
              "contacts, log in to hirify.me in the bot's window once (the session is kept). Press the button — "
              "the bot opens hirify and waits while you log in."),
            buttons=[Button.inline(t("🔑 Open hirify to log in"), "hlogin:0")])

    async def open_for_login(self, url: str):
        """Opens a site in the bot's window without waiting for it to load completely."""
        page = await self.browser.new_page()
        try:
            await page.goto(url, wait_until="commit", timeout=60000)
        except Exception as e:
            log.warning("open %s: %s", url, e)
        try:
            await page.bring_to_front()
        except Exception:
            pass
        return page

    async def mark_applied(self, v: dict):
        src = self.source_for(v)
        if src:
            await src.mark_applied(v)

    # ================= outcomes =================
    async def handle_outcome(self, job: Job, out: Outcome):
        vid = job.vid
        v = self.db.get(vid)
        kind = out.kind
        log.info("#%s → %s %s", vid, kind, out.reason or out.target)
        if kind in ("failed", "human") and self.browser_closed_during(job) \
                and await self.retry_after_browser_close(vid):
            return
        if kind != "human" and vid in self._human_jobs:
            self._human_jobs.remove(vid)
        if kind == "ready":
            self.db.update(vid, status="awaiting_approval", channel="site")
            await self.send_site_approval(job, out)
        elif kind == "telegram":
            await self.close_job_pages(job)
            if not self.cfg.apply.telegram_contacts:
                self.db.update(vid, status="manual", channel="telegram", target=out.target)
                await self.notify(f"✉️ {self.head(v)}\n" + t("Contact: {target} (automatic Telegram applications "
                                                             "are off)", target=esc(out.target)))
                return
            await self.send_tg_approval(job, out)
        elif kind == "email":
            await self.close_job_pages(job)
            self.db.update(vid, status="manual", channel="email", target=out.target)
            body = job.docs.get("cover_letter", "")
            subj = job.docs.get("email_subject") or v.get("title") or ""
            await self.notify(
                f"📧 {self.head(v)}\n" + t("Apply by email: <code>{to}</code>\nSubject: <code>{subject}</code>",
                                          to=esc(out.target), subject=esc(subj)) + f"\n\n{esc(body)}",
                buttons=[[Button.inline(t("✅ I sent it"), f"mark:{vid}"), Button.inline(t("⏭ Skip"), f"skip:{vid}")]],
            )
            await self.send_docs(job)
        elif kind == "human":  # do not wait: keep the tab and go on to the next vacancy
            self.db.update(vid, status="needs_human", note=out.reason)
            await self._keep_human_tab(vid)
            url = self.job_url(vid)
            if out.screenshot:
                await self.send_image(out.screenshot, t("The browser now"))
            btns = [[Button.inline(t("🙋 I'll help now"), f"hold:{vid}"), Button.inline(t("▶️ Continue"), f"cont:{vid}")],
                    [Button.inline(t("🖐 I'll finish it"), f"manual:{vid}"), Button.inline(t("⏭ Skip"), f"skip:{vid}")]]
            btns += [r for r in (self.problem_buttons(vid, url) or [])]
            await self.notify(
                f"🙋 {self.head(v)}\n" + t("Needs help: {reason}", reason=esc(out.reason)) + "\n\n"
                + t("The tab stays in the bot's window while I work on other vacancies. To help now press "
                    "\"🙋 I'll help now\" (I'll freeze so the tabs do not switch), do what is needed and press "
                    "\"▶️ Continue\"."),
                buttons=btns,
            )
        elif kind == "applied":
            self.db.update(vid, status="applied", note=out.reason)
            await self.mark_applied(v)
            if out.screenshot:
                await self.send_image(out.screenshot, t("Confirmation"))
            await self.notify(t("✅ Application sent: {head}", head=self.head(v)) + f"\n{esc(out.reason)}")
            await self.close_job(vid)
        elif kind == "already":
            self.db.update(vid, status="already", note=out.reason)
            await self.notify(t("ℹ️ Already applied: {head}", head=self.head(v)) + f"\n{esc(out.reason)}")
            await self.close_job(vid)
        elif kind == "manual":
            self.db.update(vid, status="manual", note=out.reason)
            url = self.job_url(vid)
            btns = []
            if out.retry:
                btns.append([Button.inline(t("🔁 Retry"), f"retry:{vid}")])
            if url.startswith("http"):
                btns.append([Button.url(t("Open"), url)])
            btns += [[Button.url(label, link)] for label, link in out.links]
            await self.notify(f"🖐 {self.head(v)}\n{esc(out.reason)}", buttons=btns or None)
            await self.send_docs(job)
            await self.close_job(vid)
        else:  # failed — report and go on, close the tab
            self.db.update(vid, status="failed", note=out.reason)
            url = self.job_url(vid)
            await self.notify(f"❌ {self.head(v)}\n{esc(out.reason)}",
                              buttons=self.problem_buttons(vid, url, retry=True, manual=True))
            if job.phase != "submit":  # after "Send" the tab stays — check whether the application went through
                await self.close_job(vid)

    def browser_closed_during(self, job: Job) -> bool:
        return self.browser.context is None or self.browser.restarts != job.browser_gen

    async def retry_after_browser_close(self, vid: int) -> bool:
        """The browser window was closed while the bot worked on a vacancy: reopen it and retry the vacancy
        (once). Site logins are kept in the browser profile."""
        if vid in self._browser_retried:
            return False
        self._browser_retried.add(vid)
        await self.close_job(vid)
        if vid in self._human_jobs:
            self._human_jobs.remove(vid)
        self.db.update(vid, status="queued", note="forced: retry after the browser was closed")
        await self.enqueue(vid, urgent=True)
        log.info("#%s: the browser was closed — retrying", vid)
        await self.notify(t("🔄 The bot's browser window was closed — reopening it (site logins are kept) and "
                            "retrying #{vid}.", vid=vid))
        return True

    def _forget_human(self, vid: int, release: bool = True):
        if vid in self._human_jobs:
            self._human_jobs.remove(vid)
            if release:
                self.release()

    async def _keep_human_tab(self, vid: int):
        """Keeps the tabs of the last apply.keep_human_tabs "needs help" vacancies open and closes older ones
        ("Continue" on those simply prepares the application again)."""
        self._human_jobs = [x for x in self._human_jobs if x in self.jobs and x != vid] + [vid]
        keep = max(1, int(self.cfg.apply.keep_human_tabs or 3))
        while len(self._human_jobs) > keep:
            await self.close_job(self._human_jobs.pop(0))
        if self.active_job and self.active_job.vid == vid:
            self.active_job = None  # new pop-ups no longer belong to this vacancy

    async def close_job_pages(self, job: Job):
        for p in job.pages:
            try:
                await p.close()
            except Exception:
                pass
        job.pages = []

    async def send_image(self, data: bytes, caption: str = "", as_document=False):
        bio = io.BytesIO(data)
        bio.name = "screenshot.jpg"
        await self.bot.send_file(self.owner_id, bio, caption=caption or None, force_document=as_document)

    async def send_docs(self, job: Job):
        path = job.docs.get("resume_path")
        if path:
            await self.bot.send_file(self.owner_id, path, force_document=True)

    def _docs_lines(self, job: Job) -> list[str]:
        d = job.docs
        lines = []
        if d.get("tailored"):
            lines.append(t("📄 Resume: {name} → <b>tailored</b>", name=esc(d.get("original_resume"))))
            for c in d.get("changes", [])[:3]:
                lines.append(f"   • {esc(c)}")
        else:
            lines.append(t("📄 Resume: {name} (unchanged)", name=esc(d.get("original_resume"))))
        for w in d.get("warnings", []):
            lines.append(t("⚠️ Check the resume: {w}", w=esc(w)))
        return lines

    async def send_site_approval(self, job: Job, out: Outcome):
        v = self.db.get(job.vid)
        verdict = v["verdict"]
        page = job.current_page()
        host = urlparse(page.url).hostname if page else ""
        if page:
            try:
                dialog = bool(job.last_obs and job.last_obs.dialog_text)
                h = await page.evaluate("document.documentElement.scrollHeight")
                full = not dialog and h <= 7000
                shot = await page.screenshot(type="jpeg", quality=70, full_page=full)
                await self.send_image(shot, t("The filled form ({host})", host=host), as_document=full and h > 2500)
            except Exception as e:
                log.warning("screenshot failed: %s", e)
        await self.send_docs(job)
        lines = [f"🟢 {self.head(v)}", f"🌐 {esc(host)}", f"💬 {esc(verdict.get('reasons', ''))}"]
        orig = verdict.get("original")
        if orig:
            lines.insert(2, t("🔎 Original found: {company} (confidence {conf}) — {reason}",
                              company=esc(orig.get("company")), conf=f"{float(orig.get('confidence', 0)):.0%}",
                              reason=esc(orig.get("reason"))))
        if verdict.get("gaps"):
            lines.append(t("➖ Gaps: {gaps}", gaps=esc("; ".join(verdict["gaps"][:4]))))
        lines += self._docs_lines(job)
        lines.append("\n<b>" + t("Filled in:") + "</b>\n" + esc((out.summary or "")[:1800]))
        lines.append("\n" + t("I'll press: \"{button}\"", button=esc(out.button)))
        await self.notify(
            "\n".join(lines),
            buttons=[[Button.inline(t("✅ Send"), f"approve:{job.vid}")],
                     [Button.inline(t("🖐 I'll finish it"), f"manual:{job.vid}"),
                      Button.inline(t("⏭ Skip"), f"skip:{job.vid}")]],
        )

    async def send_tg_approval(self, job: Job, out: Outcome):
        vid = job.vid
        v = self.db.get(vid)
        target = out.target.strip()
        m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,32})", target)
        username = "@" + m.group(1) if m else target
        try:
            ent = await self.user.get_entity(username)
            ok = isinstance(ent, types.User) and not ent.bot
        except Exception as e:
            ent, ok = None, False
            log.warning("resolve %s: %s", username, e)
        if not ok:
            self.db.update(vid, status="manual", channel="telegram", target=username)
            await self.notify(f"✉️ {self.head(v)}\n"
                              + t("Contact {user} is not a personal account or was not found — apply manually.",
                                  user=esc(username))
                              + "\n\n" + t("Draft:") + f"\n{esc(job.docs.get('tg_message', ''))}")
            await self.send_docs(job)
            return
        self.db.update(vid, status="awaiting_approval", channel="telegram", target=username)
        recent = self.db.contacted_recently(username)
        lines = [f"✉️ {self.head(v)}", t("Apply in Telegram: {user}", user=esc(username))]
        if recent:
            lines.append(t("⚠️ You already wrote to this contact on {date} (#{id} {title})",
                           date=esc(recent["applied_at"][:10]), id=recent["id"], title=esc(recent["title"])))
        lines.append(f"💬 {esc(v['verdict'].get('reasons', ''))}")
        lines += self._docs_lines(job)
        lines.append("\n<b>" + t("Message:") + f"</b>\n<blockquote>{esc(job.docs.get('tg_message', ''))}</blockquote>\n"
                     + t("+ the resume file"))
        await self.send_docs(job)
        await self.notify(
            "\n".join(lines),
            buttons=[[Button.inline(t("✅ Send in Telegram"), f"tgsend:{vid}")],
                     [Button.inline(t("✏️ Edit the text"), f"tgedit:{vid}"), Button.inline(t("⏭ Skip"), f"skip:{vid}")]],
        )

    # ================= questions to the user =================
    async def ask_user(self, job: Job, question: str) -> str | None:
        v = self.db.get(job.vid)
        msg = await self.notify(
            f"❓ {self.head(v)}\n{esc(question)}\n\n<i>"
            + t("Reply to this message. \"-\" — skip. I'll remember the answer for future forms.") + "</i>"
        )
        self._asking.add(job.vid)
        try:
            answer = await self._wait_reply(msg.id, timeout=int(self.cfg.apply.ask_user_timeout_min) * 60)
        finally:
            self._asking.discard(job.vid)
        if answer is None or answer.strip() in ("-", "—"):
            return None
        self.save_answer(question, answer.strip())
        return answer.strip()

    async def _wait_reply(self, msg_id: int, timeout: float | None = None) -> str | None:
        fut = asyncio.get_running_loop().create_future()
        self.pending_replies[msg_id] = fut
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self.pending_replies.pop(msg_id, None)
