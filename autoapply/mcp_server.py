"""MCP server: gives an external agent (Claude, Codex, Gemini CLI, …) the bot's data and actions.

Start: ./run.sh mcp (stdio). How to connect — see README, "Working through Claude/Codex (MCP)".

The agent scores vacancies, tailors resumes, finds contacts and fills forms itself; the server gives it:
  • the vacancies from the bot's database (and reads the hirify bot chat if the bot is not running);
  • the profile, resumes and learned answers;
  • rendering of the tailored resume and the letter to PDF;
  • the bot's browser (a profile with your site logins) with a guard: the final form submission only with
    user_approved_submit=true, i.e. after an explicit "yes" from the user in the chat;
  • sending an application in Telegram from your account — only with user_approved=true.
"""
from __future__ import annotations

import asyncio
import base64
import functools
import logging
import os
import re
import shutil
from pathlib import Path

from . import plugins
from .config import ROOT, clean_profile, dump_yaml, load_config, load_yaml
from .filters import scorer_rules

log = logging.getLogger("mcp")

try:  # mcp >= 2
    from mcp.server.mcpserver import Image, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer, Image  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

INSTRUCTIONS = """Tools of the job-autoapply bot: vacancies from its sources (Telegram, job boards, feeds), the
candidate's resumes and profile, document preparation, a browser with saved site logins, sending an application in
Telegram. The workflow is described in the job-autoapply skill (skills/job-autoapply/SKILL.md). Main rules:
never invent facts in resumes and forms; never type passwords or solve captchas — ask the user;
before the final submission of a form or a message to a recruiter, show the user what will be sent and get an
explicit "yes". Respect the sources' terms: never try to get around paywalls (e.g. hirify Plus)."""

STATUSES = ("new", "scored", "skipped", "notified", "queued", "preparing", "awaiting_approval", "submitting",
            "applied", "failed", "manual", "needs_human", "already")


class State:
    def __init__(self):
        self.cfg = load_config()
        from .db import DB

        self.hooks = plugins.load(self.cfg)

        self.db = DB(self.cfg.path("db_file"))
        self.browser = None
        self.pages: list = []
        self.obs = None
        self.lock = asyncio.Lock()
        self.pw_only = None

    # ---------- browser ----------
    async def ensure_browser(self):
        from .app import bot_running
        from .browser import Browser

        if self.browser and self.browser.context:
            return self.browser
        running = bot_running()
        if running and running.get("mode") != "external":
            raise RuntimeError("The bot runs in bot mode and uses the browser itself. Ask the user to switch it "
                               "with /agent_mode external in the bot chat — then the browser is free for the agent.")
        if self.browser:  # the window was closed — reopen it with the same profile (site logins are kept)
            await self.browser.ensure()
            self.pages = list(self.browser.context.pages)
            return self.browser
        c = self.cfg.browser
        self.browser = Browser(self.cfg.path("browser.profile_dir"), bool(c.headless), c.channel,
                               int(c.slow_mo_ms), bool(c.vision_marks),
                               host_gap=dict(c.get("host_min_interval") or {}))
        await self.browser.start()
        self.browser.page_listener = self._on_new_page
        self.pages = [p for p in self.browser.context.pages]
        return self.browser

    async def _on_new_page(self, page):
        if page not in self.pages:
            self.pages.append(page)

    async def open_tab(self, url: str):
        """A new tab (or the empty start tab if it is the only one) with the url."""
        b = await self.ensure_browser()
        self.pages = [p for p in self.pages if not p.is_closed()]
        blank = [p for p in self.pages if p.url in ("about:blank", "")]
        page = blank[0] if blank else await b.new_page()
        if page in self.pages:
            self.pages.remove(page)
        self.pages.append(page)
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        return page

    def page(self):
        self.pages = [p for p in self.pages if not p.is_closed()]
        if not self.pages:
            raise RuntimeError("No open tabs — call browser_open(url).")
        return self.pages[-1]

    async def pdf_renderer(self):
        if self.browser:
            return self.browser
        if self.pw_only is None:
            from .browser import Browser

            self.pw_only = Browser(self.cfg.path("browser.profile_dir"))
            await self.pw_only.start_pw()
        return self.pw_only

    # ---------- data ----------
    def profile(self) -> dict:
        return clean_profile(load_yaml(self.cfg.path("profile_file")))[0]

    def profile_placeholders(self) -> list[str]:
        return clean_profile(load_yaml(self.cfg.path("profile_file")))[1]

    def answers(self) -> dict:
        return load_yaml(self.cfg.path("answers_file"))

    def resume_groups(self):
        from .resumes import discover

        root = self.cfg.path("resumes.folder")
        if not root.exists():
            raise RuntimeError(f"CV_PATH not found: {root}. Set it in .env.")
        groups, warnings = discover(root, {self.cfg.path("resumes.output_folder"), ROOT / "data"})
        return root, groups, warnings


S: State | None = None


def st() -> State:
    global S
    if S is None:
        S = State()
    return S


def _short_vacancy(v: dict) -> dict:
    from .app import first_line

    return {"id": v["id"], "status": v["status"], "score": v["score"],
            "title": v["title"] or first_line(v["raw_text"]), "company": v["company"] or "",
            "received_at": v["received_at"], "links": [u for u in v["urls"] if u.startswith("http")][:3],
            "note": v["note"] or ""}


def _image(data: bytes) -> Image:
    return Image(data=data, format="jpeg")


async def _observe(screenshot: bool = True) -> list:
    s = st()
    page = s.page()
    await s.browser.settle(page)
    s.obs = await s.browser.observe(page, s.pages, screenshot=screenshot)
    out: list = [s.obs.render()]
    if await s.browser.looks_rate_limited(page):
        out.insert(0, f"⚠ The site answered 429 \"Too Many Requests\". Wait {int(s.browser.cooldown(page.url)) or 60} s, "
                      f"then open the page again. Do not repeat actions more often — the pause grows otherwise.")
    if screenshot and s.obs.screenshot_b64:
        out.append(_image(base64.b64decode(s.obs.screenshot_b64)))
    return out


server = MCPServer("job-autoapply", instructions=INSTRUCTIONS)


def _explain(e: Exception) -> str:
    msg = str(e).strip()
    if any(x in msg for x in ("ProcessSingleton", "SingletonLock", "already in use")):
        return ("The bot's browser profile is busy: a ./run.sh browser window is open or the bot runs in bot mode. "
                "Ask the user to close that browser window or to switch the bot: /agent_mode external.")
    from .browser import NO_DISPLAY

    if any(x in msg for x in NO_DISPLAY):
        return "The browser could not open a window: no access to the desktop display. Details in data/mcp.log."
    first = msg.splitlines()[0] if msg else ""
    return f"{type(e).__name__}: {first[:400]}" if first else type(e).__name__


def tool():
    """Like server.tool(), but the error text reaches the agent and the full traceback goes to data/mcp.log."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except ToolError:
                raise
            except Exception as e:
                log.exception("tool %s", fn.__name__)
                raise ToolError(_explain(e)) from e
        return server.tool()(wrapper)
    return deco


# ======================= vacancies =======================
@tool()
async def status() -> dict:
    """State: whether the bot runs and in which mode, vacancies by status, where the resumes are, whether the profile is filled."""
    from .app import bot_running

    s = st()
    running = bot_running()
    try:
        root, groups, _ = s.resume_groups()
        resumes = len(groups)
    except Exception as e:
        root, resumes = str(e), 0
    return {"bot_running": bool(running), "bot_mode": (running or {}).get("mode"),
            "vacancies_by_status": s.db.stats()["total"], "applied_today": s.db.applied_today(),
            "daily_limit": int(s.cfg.matching.daily_limit), "apply_threshold": int(s.cfg.matching.apply_threshold),
            "cv_path": str(root), "resume_count": resumes, "profile_filled": bool(s.profile())}


@tool()
async def sync_hirify(limit: int = 30) -> dict:
    """Fetch new vacancies from the hirify bot chat into the database. If the bot is running it does this itself
    (for all its sources) — then the new vacancies from the database are simply returned."""
    from telethon import TelegramClient

    from .app import bot_running
    from .sources.telegram import extract_urls, is_hirify_vacancy

    s = st()
    added = []
    if bot_running():
        note = "The bot is running and saves new vacancies itself."
    else:
        cfg = s.cfg
        client = TelegramClient(str(cfg.path("telegram.session")), cfg.tg_api_id, cfg.tg_api_hash)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram is not logged in — run ./run.sh login in a terminal")
            source = await client.get_input_entity(cfg.telegram.source_chat)
            async for m in client.iter_messages(source, limit=max(1, min(limit, 200))):
                if m.out or not is_hirify_vacancy(m, cfg):
                    continue
                vid = s.db.add_vacancy(m.id, m.message or "", extract_urls(m))
                if vid:
                    added.append(vid)
        finally:
            await client.disconnect()
        note = f"New vacancies added: {len(added)}."
    new = [_short_vacancy(v) for v in s.db.by_status("new", limit=50)]
    return {"note": note, "added_ids": added, "new_vacancies": new}


@tool()
async def list_vacancies(status: str = "new", limit: int = 20) -> list[dict]:
    """Vacancies by status (new, queued, awaiting_approval, applied, skipped, manual, failed, …).
    Several statuses — comma-separated."""
    sts = [x.strip() for x in status.split(",") if x.strip()] or ["new"]
    return [_short_vacancy(v) for v in st().db.by_status(*sts, limit=max(1, min(limit, 200)))]


@tool()
async def get_vacancy(vacancy_id: int) -> dict:
    """The full vacancy text, its source, links (a hirify.me/jobs/… page first if any), score, notes and prepared
    documents."""
    v = st().db.get(vacancy_id)
    if not v:
        raise ValueError(f"no vacancy #{vacancy_id}")
    hirify = [u for u in v["urls"] if "hirify.me/jobs/" in u]
    return {**_short_vacancy(v), "source": v["source"], "text": v["raw_text"], "all_links": v["urls"],
            "hirify_page": hirify[0] if hirify else "",
            "verdict": v["verdict"], "resume_file": v["resume_file"], "tailored_path": v["tailored_path"],
            "cover_letter": v["cover_letter"], "tg_message": v["tg_message"], "channel": v["channel"],
            "target": v["target"]}


@tool()
async def update_vacancy(vacancy_id: int, status: str | None = None, note: str | None = None,
                         score: int | None = None, title: str | None = None, company: str | None = None,
                         reasons: str | None = None) -> dict:
    """Record the result: a score (0-100), the reason, a status (skipped / manual / applied / failed / …)."""
    s = st()
    v = s.db.get(vacancy_id)
    if not v:
        raise ValueError(f"no vacancy #{vacancy_id}")
    fields: dict = {}
    if status:
        if status not in STATUSES:
            raise ValueError(f"status must be one of: {', '.join(STATUSES)}")
        fields["status"] = status
    for k, val in (("note", note), ("title", title), ("company", company)):
        if val is not None:
            fields[k] = val
    if score is not None:
        fields["score"] = max(0, min(100, int(score)))
    if reasons is not None or score is not None:
        verdict = v["verdict"] or {}
        if reasons is not None:
            verdict["reasons"] = reasons
        if score is not None:
            verdict["score"] = fields["score"]
        fields["verdict"] = verdict
    s.db.update(vacancy_id, **fields)
    return _short_vacancy(s.db.get(vacancy_id))


# ======================= candidate =======================
@tool()
async def get_profile() -> dict:
    """The candidate's profile (contacts, location, salary, preferences), learned answers to form questions
    and the settings: the apply threshold and the daily limit."""
    s = st()
    bad = s.profile_placeholders()
    return {"profile": s.profile(), "learned_answers": s.answers(),
            **({"ignored_template_fields": bad,
                "note": "These profile.yaml fields are template placeholders and are left out of profile. Take the "
                        "data from the resume; ask the user for what is missing there (save_answer)."} if bad else {}),
            "apply_threshold": int(s.cfg.matching.apply_threshold), "daily_limit": int(s.cfg.matching.daily_limit),
            "applied_today": s.db.applied_today(),
            "exclusions": (scorer_rules(s.cfg) + "\nNever offer such vacancies and never apply: "
                           "update_vacancy(status='skipped', note='excluded: …').") if scorer_rules(s.cfg) else ""}


@tool()
async def save_answer(question: str, answer: str) -> str:
    """Remember the user's answer to a form question (notice period, work permit, …)."""
    s = st()
    answers = s.answers()
    answers[question] = answer
    dump_yaml(s.cfg.path("answers_file"), answers)
    return "Saved."


@tool()
async def list_resumes() -> list[dict]:
    """All resumes from CV_PATH: key (the path inside the folder), subfolder, format, the start of the text."""
    from .resumes import extract_text

    import hashlib

    root, groups, warnings = st().resume_groups()
    out, seen = [], {}
    for g in groups:
        send = g.files[0]
        key = send.relative_to(root).as_posix() if root.is_dir() else send.name
        digest = hashlib.sha1(send.read_bytes()).hexdigest()
        if digest in seen:  # an exact copy of another file
            continue
        seen[digest] = key
        try:
            text = extract_text(send) or (extract_text(g.files[1]) if len(g.files) > 1 else "")
        except Exception as e:
            text = f"(cannot be read: {e})"
        out.append({"key": key, "folder": g.folder, "file": str(send), "chars": len(text),
                    "preview": re.sub(r"\s+", " ", text[:300])})
    if warnings:
        out.append({"warnings": warnings})
    return out


def _find_resume(key: str):
    root, groups, _ = st().resume_groups()
    for g in groups:
        k = g.files[0].relative_to(root).as_posix() if root.is_dir() else g.files[0].name
        if k == key or k.lower() == key.lower():
            return root, g, k
    raise ValueError(f"resume \"{key}\" not found — see list_resumes()")


@tool()
async def get_resume(key: str) -> dict:
    """The full text of a resume by its key from list_resumes()."""
    from .resumes import extract_text

    _, g, k = _find_resume(key)
    text = ""
    for f in g.files:
        text = extract_text(f)
        if len(text) >= 200:
            break
    return {"key": k, "file": str(g.files[0]), "text": text}


@tool()
async def prepare_documents(vacancy_id: int, resume_key: str, tailored_resume: dict | None = None,
                            cover_letter: str = "", tg_message: str = "") -> dict:
    """Prepare the application files in data/tailored/<id>/.
    tailored_resume — the tailored resume (only facts from the original!) as
      {"name","headline","contacts":[],"summary","skills":[{"group","items"}],
       "experience":[{"title","company","location","period","bullets":[]}],
       "projects":[{"name","period","description","bullets":[]}], "education":[{"degree","school","period","details"}],
       "certifications":[], "languages":"", "extra_sections":[{"heading","items":[]}]}
    Without tailored_resume the original file is sent. Returns the file paths and fact-check warnings."""
    from .resumes import Resume, extract_text
    from .tailor import _env, fact_warnings, output_name, render_resume_html

    s = st()
    v = s.db.get(vacancy_id)
    if not v:
        raise ValueError(f"no vacancy #{vacancy_id}")
    _, g, key = _find_resume(resume_key)
    src = g.files[0]
    text = extract_text(src)
    resume = Resume(path=src, key=key, text=text, summary={}, folder=g.folder)
    profile = s.profile()
    out_dir = s.cfg.path("resumes.output_folder") / str(vacancy_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    renderer = await s.pdf_renderer()
    warnings: list[str] = []
    if tailored_resume:
        if not tailored_resume.get("name"):
            tailored_resume["name"] = profile.get("full_name", "")
        lang = "ru" if re.search(r"[а-яё]", text[:2000], re.I) else "en"
        html = render_resume_html(tailored_resume, lang)
        path = out_dir / output_name(s.cfg.resumes.file_name, profile, resume, ".pdf")
        await renderer.render_pdf(html, path)
        answers = "\n".join(f"{q}: {a}" for q, a in s.answers().items())
        warnings = fact_warnings(text + "\n" + str(profile) + "\n" + answers, tailored_resume)
    else:
        path = out_dir / output_name(s.cfg.resumes.file_name, profile, resume, src.suffix.lower())
        shutil.copyfile(src, path)
    cover_path = ""
    if cover_letter.strip():
        html = _env.get_template("letter.html").render(text=cover_letter.strip(), name=profile.get("full_name", ""))
        cp = out_dir / "Cover_Letter.pdf"
        await renderer.render_pdf(html, cp)
        cover_path = str(cp)
    s.db.update(vacancy_id, resume_file=key, tailored_path=str(path), cover_letter=cover_letter,
                tg_message=tg_message)
    return {"resume_path": str(path), "cover_letter_path": cover_path, "tailored": bool(tailored_resume),
            "fact_warnings": warnings}


# ======================= Telegram =======================
@tool()
async def send_telegram_application(vacancy_id: int, to: str, text: str, attach_resume: bool = True,
                                    user_approved: bool = False) -> dict:
    """Send an application to a recruiter in Telegram from the user's account (text + the resume file from
    prepare_documents). Call with user_approved=true ONLY after you showed the user the recipient and the full text
    and they explicitly agreed in the chat."""
    from telethon import TelegramClient, types

    from .app import bot_running

    if not user_approved:
        return {"sent": False, "error": "First show the user the recipient, the text and the file and get an explicit "
                                        "\"yes\". Then repeat the call with user_approved=true."}
    s = st()
    v = s.db.get(vacancy_id)
    if not v:
        raise ValueError(f"no vacancy #{vacancy_id}")
    m = re.search(r"(?:t\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,31})$", to.strip())
    if not m:
        raise ValueError("to must be a Telegram username like @username")
    username = "@" + m.group(1)
    recent = s.db.contacted_recently(username)
    file = v["tailored_path"] if attach_resume else ""
    if attach_resume and not (file and os.path.exists(file)):
        raise ValueError("No resume file — call prepare_documents first.")
    if bot_running():
        oid = s.db.outbox_add(vacancy_id, username, text, file)
        for _ in range(30):
            await asyncio.sleep(1)
            item = s.db.outbox_get(oid)
            if item and item["status"] != "pending":
                return {"sent": item["status"] == "sent", "via": "bot", "error": item["error"] or "",
                        "warning": f"already wrote to {username} on {recent['applied_at'][:10]}" if recent else ""}
        return {"sent": None, "via": "bot", "note": "Queued for the bot, it sends within a minute."}
    cfg = s.cfg
    client = TelegramClient(str(cfg.path("telegram.session")), cfg.tg_api_id, cfg.tg_api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram is not logged in — run ./run.sh login in a terminal")
        ent = await client.get_entity(username)
        if not isinstance(ent, types.User) or ent.bot:
            raise ValueError(f"{username} is not a personal account, nothing was sent")
        await client.send_message(ent, text)
        if file:
            await client.send_file(ent, file, force_document=True)
    finally:
        await client.disconnect()
    s.db.update(vacancy_id, status="applied", channel="telegram", target=username, tg_message=text)
    return {"sent": True, "via": "direct",
            "warning": f"already wrote to {username} on {recent['applied_at'][:10]}" if recent else ""}


# ======================= browser =======================
@tool()
async def browser_open(url: str) -> list:
    """Open a page in a new tab of the bot's browser (its profile keeps the user's site logins).
    Returns the page elements with ids ([e12] …), the text and a screenshot with the ids labelled."""
    from .sites import SkipSites

    s = st()
    site = SkipSites(s.cfg.apply.skip_domains, ROOT / "data" / "skip_domains.txt").match(url)
    if site:
        return [f"The site {site} is in the skip list (the user asked not to go there). Do not open it: mark the "
                f"vacancy update_vacancy(status='manual', note='site {site} is skipped') and go on to the next one."]
    async with s.lock:
        note = ""
        try:
            await s.open_tab(url)
        except Exception as e:
            note = (f"⚠ The page did not load in 45 s ({str(e).splitlines()[0][:120]}). If the state below is empty "
                    f"too, the site is down: mark the vacancy update_vacancy(status='failed') and go on to the next "
                    f"one, do not wait.")
        out = await _observe()
        return ([note] if note else []) + out


@tool()
async def browser_observe(screenshot: bool = True) -> list:
    """The current tab: elements with ids, the page text and (optionally) a screenshot."""
    s = st()
    async with s.lock:
        await s.ensure_browser()
        return await _observe(screenshot)


@tool()
async def browser_screenshot(full_page: bool = False) -> list:
    """A screenshot of the current tab — e.g. to show the user the filled form before sending."""
    s = st()
    async with s.lock:
        await s.ensure_browser()
        data = await s.page().screenshot(type="jpeg", quality=70, full_page=full_page)
        return [f"URL: {s.page().url}", _image(data)]


@tool()
async def browser_act(actions: list[dict], vacancy_id: int | None = None,
                      user_approved_submit: bool = False) -> list:
    """Perform actions on the current page by element ids from the last browser_observe/browser_open.
    Actions: {"do":"click","id":"e12"} · {"do":"fill","id":"e5","text":"..."} · {"do":"type","id":"e5","text":"..."}
    · {"do":"select","id":"e7","option":"..."} · {"do":"check"|"uncheck","id":"e9"}
    · {"do":"upload","id":"e14","file":"resume"|"cover_letter"|"<path>"} (resume/cover_letter — from
      prepare_documents for vacancy_id) · {"do":"press","key":"Enter"} · {"do":"scroll","direction":"down"|"up"}
    · {"do":"goto","url":"..."} · {"do":"back"} · {"do":"switch_tab","tab":1} · {"do":"wait","seconds":2}
    A click that sends the application (Submit application, hh "Откликнуться", "Send") is blocked until
    user_approved_submit=true is passed — pass it only after the user's explicit consent.
    Passwords are never typed. Returns the result of every action and the new page state."""
    from .agent import ApplyAgent

    s = st()
    async with s.lock:
        b = await s.ensure_browser()
        if s.obs is None:
            await _observe(screenshot=False)
        guard = ApplyAgent(None, b, s.cfg, None)
        notes = []
        v = s.db.get(vacancy_id) if vacancy_id else None
        for a in actions[:20]:
            try:
                note, stop = await _act(s, guard, a, v, user_approved_submit)
            except Exception as e:
                note, stop = f"error: {str(e).splitlines()[0][:200]}", True
            notes.append(f"{a.get('do')} {a.get('id', '')}: {note}")
            if stop:
                break
        out = await _observe()
        return ["\n".join(notes)] + out


async def _act(s: State, guard, a: dict, v: dict | None, approved: bool) -> tuple[str, bool]:
    from .browser import Browser

    do = (a.get("do") or "").lower()
    obs = s.obs
    eid = a.get("id")
    el = obs.elements.get(eid) if eid else None
    loc = Browser.locator(obs, eid) if eid else None
    page = s.page()
    if do in ("click", "fill", "type", "select", "check", "uncheck", "upload") and (el is None or loc is None):
        return f"element {eid} not found — call browser_observe", True
    if do == "click":
        if guard._is_final(el, a, page.url) and not approved:
            return ("BLOCKED: this button sends the application. Show the user the form (browser_screenshot) and "
                    "what will be sent, get an explicit \"yes\", then repeat with user_approved_submit=true"), True
        try:
            await loc.scroll_into_view_if_needed(timeout=4000)
        except Exception:
            pass
        s.browser.accept_confirms = approved
        await loc.click(timeout=8000)
        await asyncio.sleep(1.2)
        return "ok", True
    if do in ("fill", "type"):
        if el.get("password"):
            return "only the user types passwords", True
        text = str(a.get("text", ""))
        if do == "type":
            await loc.click(timeout=5000)
            await loc.press_sequentially(text, delay=60)
            await asyncio.sleep(0.8)
            return "typed, check the suggestions", True
        await loc.fill(text, timeout=6000)
        return "ok", False
    if do == "select":
        opt = str(a.get("option", ""))
        for kw in ({"label": opt}, {"value": opt}):
            try:
                await loc.select_option(**kw, timeout=4000)
                return "ok", False
            except Exception:
                pass
        return f"option \"{opt}\" not found", False
    if do in ("check", "uncheck"):
        try:
            await loc.set_checked(do == "check", timeout=5000)
        except Exception:
            await loc.click(timeout=5000)
        return "ok", False
    if do == "upload":
        f = str(a.get("file", "resume"))
        if f in ("resume", "cover_letter"):
            if not v:
                return "file=resume/cover_letter needs vacancy_id", True
            f = v["tailored_path"] if f == "resume" else str(Path(v["tailored_path"] or "").parent / "Cover_Letter.pdf")
        allowed = [s.cfg.path("resumes.output_folder").resolve(), s.cfg.path("resumes.folder").resolve()]
        rp = Path(f).resolve()
        if not rp.exists() or not any(str(rp).startswith(str(x)) for x in allowed):
            return "the file must be in data/tailored or in the resume folder (CV_PATH)", True
        if el["tag"] == "input" and el.get("type") == "file":
            await loc.set_input_files(str(rp), timeout=8000)
        else:
            async with obs.frames[eid].page.expect_file_chooser(timeout=8000) as fc:
                await loc.click(timeout=6000)
            await (await fc.value).set_files(str(rp))
        await asyncio.sleep(1.5)
        return f"uploaded {rp.name}", True
    if do == "press":
        key = str(a.get("key", "Enter"))
        if loc is not None:
            await loc.press(key, timeout=5000)
        else:
            await page.keyboard.press(key)
        await asyncio.sleep(0.8)
        return "ok", key in ("Enter", "Escape", "Tab")
    if do == "scroll":
        await page.mouse.wheel(0, 750 if a.get("direction", "down") == "down" else -750)
        await asyncio.sleep(0.6)
        return "ok", True
    if do == "goto":
        url = str(a.get("url", ""))
        if not url.startswith(("http://", "https://")):
            return "invalid URL", True
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        return "ok", True
    if do == "back":
        await page.go_back(timeout=20000)
        return "ok", True
    if do == "switch_tab":
        i = int(a.get("tab", -1))
        if 0 <= i < len(s.pages):
            p = s.pages.pop(i)
            s.pages.append(p)
            await p.bring_to_front()
            return "ok", True
        return "no such tab", True
    if do == "wait":
        await asyncio.sleep(min(10, float(a.get("seconds", 2))))
        return "ok", True
    return f"unknown action \"{do}\"", True


@tool()
async def hirify_contacts(url: str = "") -> dict:
    """Open a hirify vacancy page (or use the current tab if url is empty) and press "Contacts": returns
    telegram/email/apply links, or status=login (log in to hirify) / locked (contacts only with the paid hirify Plus
    subscription) / scam (hirify warns that the source channel has scammers — do NOT apply:
    update_vacancy(status="skipped"))."""
    from .hirify import reveal_on_page

    s = st()
    async with s.lock:
        b = await s.ensure_browser()
        if url:
            await s.open_tab(url)
        page = s.page()
        await b.settle(page)
        res = await reveal_on_page(page)
        out = {"status": res["status"], **res["contacts"], "raw": res["raw"][:1500]}
        if res["status"] == "locked":
            out["note"] = ("Search the web for the original posting by the full vacancy text (allowed by a local "
                           "plugin)." if s.hooks.search_when_paywalled else
                           "The contacts are behind hirify's paid Plus subscription. Do not try to get around it: "
                           "tell the user and mark the vacancy update_vacancy(status='manual').")
        return out


@tool()
async def browser_close_tab() -> str:
    """Close the current tab of the bot's browser."""
    s = st()
    async with s.lock:
        p = s.page()
        await p.close()
        s.obs = None
        return f"Closed. Tabs left: {len([x for x in s.pages if not x.is_closed()])}"


def main():
    (ROOT / "data").mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, filename=str(ROOT / "data" / "mcp.log"), force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("telethon", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    server.run()
