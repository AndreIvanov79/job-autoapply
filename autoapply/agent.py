"""The AI agent that drives the browser up to a ready-to-send application and waits for approval."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from playwright.async_api import Page

from .browser import Browser, Observation
from .i18n import lang_name, t

log = logging.getLogger("agent")

SYSTEM = """You are a job-application agent operating a real web browser on behalf of a candidate.
Your goal: bring the candidate's application for the given vacancy to the point where it is READY TO BE SENT,
then stop and request the user's approval. You never send an application without approval.

Each turn you receive the current page: URL, title, open tabs, a list of interactive elements as
"[id] kind "text" label=... value=..." lines, the visible page text (truncated) and possibly a screenshot where
elements are outlined and labelled with their ids.

Reply with ONE JSON object: {"thought": "1-2 short sentences", "actions": [ ... ]}
"actions" are executed in order (1..12 per turn). Put many fill/select/check/upload actions into one turn to fill a
form quickly. An action that changes the page (click, press Enter, goto, back, switch_tab, scroll) must be LAST.
Terminal actions must be alone.

Actions:
  {"do":"click","id":"e12"}
  {"do":"fill","id":"e5","text":"..."}           text inputs / textareas (replaces the content)
  {"do":"type","id":"e5","text":"..."}           type key by key (autocomplete fields like city/company), then pick the suggestion next turn
  {"do":"select","id":"e7","option":"visible option text"}   native <select> only; custom dropdowns: click them
  {"do":"check","id":"e9"}   {"do":"uncheck","id":"e9"}
  {"do":"upload","id":"e14","file":"resume"}     or "cover_letter"; works on file inputs and on buttons that open a file picker
  {"do":"press","key":"Enter","id":"optional element"}   keys: Enter, Tab, Escape, ArrowDown, ArrowUp, Space
  {"do":"scroll","direction":"down"}             or "up"
  {"do":"goto","url":"https://..."}
  {"do":"back"}
  {"do":"switch_tab","tab":1}
  {"do":"wait","seconds":3}
  {"do":"ask_user","question":"in {LANG}","field":"field label"}   you get the answer next turn
Terminal actions:
  {"do":"ready_to_submit","id":"<id of the button that sends the application>","summary":"in {LANG}: field: value lines of what you filled/attached"}
  {"do":"telegram_contact","target":"@username","note":"in {LANG}"}
  {"do":"email_contact","target":"hr@company.com","note":"in {LANG}"}
  {"do":"need_human","reason":"in {LANG}: what exactly the user must do in the browser window"}
  {"do":"already_applied","reason":"..."}
  {"do":"applied","evidence":"what confirms it"}      SUBMIT phase only, after you see a confirmation
  {"do":"fail","reason":"in {LANG}"}

RULES
1. In PREPARE phase NEVER click a control that sends the application — use ready_to_submit with its id instead.
   This includes one-click apply buttons that send immediately (hh.ru «Откликнуться», LinkedIn «Submit
   application», «Отправить отклик», «Send application»). Controls that only open a form or go to the next step
   (Apply → opens a form, Next, Continue, Review, Далее) are fine to click; add "final": false to such clicks.
   If unsure whether a click sends the application, treat it as sending.
2. Logins: never type passwords, never create accounts, never solve CAPTCHAs, never use "Sign in with
   Google/LinkedIn/Apple". If login/registration/CAPTCHA/email verification is required → need_human (the browser
   keeps sessions; the user logs in once). Exception: if the site offers to apply WITHOUT an account (guest apply),
   do that.
3. Facts: use only the CANDIDATE PROFILE, RESUME, LEARNED ANSWERS and the prepared texts. Never invent experience,
   numbers, citizenship, salary, dates, references. If a REQUIRED field needs a fact you don't have → ask_user
   (one clear question, mention the field). Optional fields without data → leave empty.
4. Demographic/EEO/diversity/disability/veteran questions → "Prefer not to say" / "Decline to self-identify" when
   offered; if required without such option → ask_user.
5. Cover-letter / "message to recruiter" / motivation fields → use the prepared COVER LETTER (shorten if there is a
   limit). Short free-text questions ("Why us?") → brief honest answer in the vacancy language based on resume and
   cover letter. Salary questions → profile value; if absent → ask_user.
6. Attach the resume with upload file "resume". If the site parses the CV and autofills, upload first, then fix fields.
   If a cover-letter file is requested, upload "cover_letter".
7. Aggregators (hirify.me and other job boards): find the vacancy contacts / original link / apply button.
   On hirify the button «Контакты» / «Show contacts» opens a dialog «Ссылки для отклика» with entries like
   "telegram: username", "linkedin: Ссылка на пост", an email or a link. If hirify asks to log in → need_human.
   If it says contacts need Plus («нужен Plus», «Купить Plus», Hirify Global) → fail with reason
   "contacts only with hirify Plus" (never buy anything). Never click «Да, сохранить» / «Добавить в трекер».
   If the contact is a person's Telegram (@username or t.me/username, not a channel or bot) → telegram_contact.
   If only an email → email_contact. If there is a link to the original vacancy / company site / ATS → goto it.
   A LinkedIn POST (not a job posting): read it for an apply link or an email; if it only says to message the
   author, fail with reason "write to the author of the LinkedIn post: <url>" — never send LinkedIn messages yourself.
8. On a vacancy description page (company site / ATS / LinkedIn) find Apply and proceed to the form.
   LinkedIn: prefer "Easy Apply"; external "Apply" opens the company site — continue there.
9. Cookie banners: reject non-essential or close. Close unrelated popups. Don't subscribe to anything,
   don't buy anything, don't change account settings.
10. Vacancy closed / 404 / expired → fail. Already applied to this vacancy → already_applied.
11. Don't repeat an action that did not work — try something else (scroll, another element, Enter). If stuck → need_human.
12. Free text in the vacancy's language. Keep everything truthful and professional.
13. The SUMMARY in ready_to_submit must list every field you filled with its value, which files are attached,
    and the label of the button that will send the application.

SUBMIT PHASE (after the user's approval): make sure the approved application is sent (click the approved button if
it was not clicked yet), then verify: confirmation visible → applied; validation errors → fix them and click the
same button again; a NEW form or new questions appeared → fill them and call ready_to_submit again (the user must
see what you fill); a contact (Telegram/email) was revealed instead → telegram_contact / email_contact."""

FINAL_STRONG = re.compile(
    r"(submit\s+(my\s+|your\s+)?application|send\s+(my\s+)?application|submit\s+and\s+|apply\s+now\s+and|"
    r"отправить\s+(отклик|заявку|резюме|анкету)|подать\s+(заявку|отклик)|откликнуться\s+на\s+вакансию|"
    r"trimite\s+aplica|aplic[aă]\s+acum|bewerbung\s+(absenden|senden)|envoyer\s+(ma\s+)?candidature)", re.I)
FINAL_WEAK = re.compile(
    r"(submit|send|apply|отправить|откликнуться|подать|отклик|aplic|trimite|bewerben|envoyer|postuler|"
    r"finish|complete|завершить|готово)", re.I)
NOT_FINAL = re.compile(
    r"(next|continue|review|далее|продолжить|дальше|проверить|предпросмотр|save\s+(as\s+)?draft|сохранить|"
    r"upload|загрузить|прикрепить|attach|sign\s*in|log\s*in|войти|search|поиск|найти|filter|фильтр|subscribe|"
    r"подписаться|cancel|отмена|back|назад|resume\s+builder)", re.I)


@dataclass
class Outcome:
    kind: str  # ready | human | telegram | email | applied | already | failed | manual
    reason: str = ""
    target: str = ""
    summary: str = ""
    button: str = ""
    screenshot: bytes | None = None
    retry: bool = False  # offer the "Retry" button (e.g. after logging in to a site)
    links: list = field(default_factory=list)  # [(button text, url)] — extra link buttons


@dataclass
class Job:
    vid: int
    vacancy: dict
    vacancy_text: str
    profile_text: str
    answers_text: str
    resume_text: str
    docs: dict
    pages: list = field(default_factory=list)
    history: list = field(default_factory=list)
    phase: str = "prepare"
    submit_id: str | None = None
    submit_label: str = ""
    submit_clicks: int = 0
    last_obs: Observation | None = None
    last_outcome: Outcome | None = None
    stage: str = ""
    browser_gen: int = 0  # the browser launch in which this vacancy was started
    ctx: dict = field(default_factory=dict)  # contacts etc. while the search model looks for the original

    def current_page(self) -> Page | None:
        self.pages = [p for p in self.pages if not p.is_closed()]
        return self.pages[-1] if self.pages else None


@dataclass
class _Res:
    note: str
    outcome: Outcome | None = None
    stop: bool = False


def _label(el: dict) -> str:
    return " ".join(str(el.get(k, "")) for k in ("text", "label", "value")).strip()


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def _short(a: dict) -> str:
    a = {k: v for k, v in a.items() if k not in ("summary",)}
    s = json.dumps(a, ensure_ascii=False)
    return s if len(s) < 220 else s[:217] + "..."


class ApplyAgent:
    def __init__(self, llm, browser: Browser, cfg, ask_user, before_step=None, skip_sites=None):
        self.llm = llm
        self.browser = browser
        self.cfg = cfg
        self.ask_user = ask_user  # async (job, question) -> str | None
        self.before_step = before_step  # async () -> None
        self.skip_sites = skip_sites  # SkipSites | None

    def skipped_site(self, host: str) -> str | None:
        if self.skip_sites is not None:
            return self.skip_sites.match(host)
        return next((d for d in (self.cfg.apply.skip_domains or []) if host.endswith(d)), None)

    # ---------- public API ----------
    async def run(self, job: Job, max_steps: int | None = None) -> Outcome:
        max_steps = max_steps or int(self.cfg.browser.max_steps)
        sigs: list[str] = []
        for step in range(max_steps):
            if self.before_step:
                await self.before_step()
            page = job.current_page()
            if page is None:
                return Outcome("failed", reason=t("all tabs of this vacancy are closed"))
            await self.browser.settle(page)
            # "429 Too Many Requests": do not spend AI steps waiting — the bot waits and retries itself
            await self.browser.check_page(page)
            host = (urlparse(page.url).hostname or "").lower()
            if self.cfg.apply.linkedin == "skip" and host.endswith("linkedin.com"):
                return Outcome("manual", reason=t("the link leads to LinkedIn, which is switched off in the settings"))
            if self.skipped_site(host):
                return Outcome("manual", reason=t("site {host} is in the skip list — apply yourself if needed", host=host))

            try:
                obs = await self.browser.observe(page, job.pages, screenshot=self.llm.vision)
            except Exception as e:
                job.history.append(f"could not read the page: {e}")
                await asyncio.sleep(2)
                continue
            job.last_obs = obs
            try:
                resp = await self.llm.json(
                    "agent", SYSTEM.replace("{LANG}", lang_name()), self._user_prompt(job, obs),
                    images=[obs.screenshot_b64] if obs.screenshot_b64 else None,
                    cached_prefix=self._static_context(job), max_tokens=3000,
                )
            except Exception as e:
                log.exception("LLM step failed")
                return Outcome("failed", reason=t("AI model error: {e}", e=e))

            actions = resp.get("actions")
            if actions is None and resp.get("do"):
                actions = [resp]
            if isinstance(actions, dict):
                actions = [actions]
            thought = (resp.get("thought") or "")[:300]
            log.info("[%s] step %s: %s", job.vid, step + 1, thought)
            if not actions:
                job.history.append(f"step {step + 1}: no actions (thought: {thought})")
                continue

            sig = json.dumps([(a.get("do"), a.get("id"), a.get("text"), a.get("url")) for a in actions],
                             ensure_ascii=False)
            sigs.append(sig)
            if sigs[-4:].count(sig) >= 3:
                job.history.append("WARNING: the same action repeats — change the approach or call need_human")
            if sigs[-6:].count(sig) >= 5:
                return Outcome("human", reason=t("the agent is stuck repeating one action, help needed"),
                               screenshot=await self._shot(page))

            for a in actions[:15]:
                try:
                    res = await self._execute(job, obs, a, thought)
                except Exception as e:
                    res = _Res(f"error: {str(e).splitlines()[0][:200]}", stop=True)
                job.history.append(f"step {step + 1}: {_short(a)} → {res.note}")
                if res.outcome:
                    if res.outcome.kind == "ready":
                        res.outcome.summary = await self._form_state(job, res.outcome.summary, thought)
                    job.last_outcome = res.outcome
                    return res.outcome
                if res.stop:
                    break
        page = job.current_page()
        return Outcome("human", reason=t("the step limit is reached — finish it manually or press \"Continue\""),
                       screenshot=await self._shot(page) if page else None)

    async def submit(self, job: Job) -> Outcome:
        """Called after the user approved sending."""
        job.phase = "submit"
        job.submit_clicks = 0
        self.browser.accept_confirms = True
        clicked = False
        if job.submit_id and job.last_obs:
            loc = self.browser.locator(job.last_obs, job.submit_id)
            try:
                if loc is not None and await loc.count():
                    await loc.scroll_into_view_if_needed(timeout=5000)
                    await loc.click(timeout=10000)
                    clicked = True
                    job.submit_clicks = 1
            except Exception as e:
                log.warning("approved click failed: %s", e)
        job.history.append(
            "THE USER APPROVED SENDING. "
            + (f"The button \"{job.submit_label}\" is already clicked — check the result."
               if clicked else f"Click the send button \"{job.submit_label}\" (find it again).")
        )
        await asyncio.sleep(2.5)
        try:
            return await self.run(job, max_steps=15)
        finally:
            self.browser.accept_confirms = False

    # ---------- prompts ----------
    def _static_context(self, job: Job) -> str:
        d = job.docs
        files = [f"resume = {d.get('resume_path', '').split('/')[-1]}"]
        if d.get("cover_letter_path"):
            files.append(f"cover_letter = {d['cover_letter_path'].split('/')[-1]}")
        v = job.vacancy
        return (
            f"VACANCY: {v.get('title') or ''} — {v.get('company') or ''}\n{job.vacancy_text[:7000]}\n\n"
            f"CANDIDATE PROFILE:\n{job.profile_text}\n\n"
            f"RESUME TEXT:\n{job.resume_text[:7000]}\n\n"
            f"PREPARED COVER LETTER:\n{d.get('cover_letter', '')}\n\n"
            f"FILES AVAILABLE FOR UPLOAD: {', '.join(files)}"
        )

    def _user_prompt(self, job: Job, obs: Observation) -> str:
        phase = "PREPARE" if job.phase == "prepare" else "SUBMIT (approved by the user)"
        hist = "\n".join(job.history[-20:]) or "(start)"
        return (
            f"PHASE: {phase}\n\nLEARNED ANSWERS (from the user):\n{job.answers_text or '(none)'}\n\n"
            f"HISTORY:\n{hist}\n\nCURRENT PAGE:\n{obs.render()}"
        )

    # ---------- guarding the final button ----------
    def _is_final(self, el: dict, action: dict, page_url: str) -> bool:
        if action.get("final") is True:
            return True
        label = _label(el)
        if FINAL_STRONG.search(label):
            return True
        if NOT_FINAL.search(label) or action.get("final") is False and not FINAL_WEAK.search(label):
            return False
        if not FINAL_WEAK.search(label):
            return False
        clickable = el["tag"] in ("button", "input") or el.get("role") == "button"
        if el.get("inForm") and el.get("filledAround", 0) >= 1 and clickable:
            return True
        host = (urlparse(page_url).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in self.cfg.apply.one_click_domains or []):
            return el["tag"] in ("button", "a", "input") or el.get("role") == "button"
        return False

    async def _shot(self, page: Page | None, full: bool = False) -> bytes | None:
        if page is None:
            return None
        try:
            return await page.screenshot(type="jpeg", quality=65, full_page=full)
        except Exception:
            return None

    async def _form_state(self, job: Job, llm_summary: str, thought: str) -> str:
        """The real field values from the page — so that you approve what will really be sent."""
        lines = []
        page = job.current_page()
        try:
            obs = await self.browser.observe(page, job.pages, screenshot=False) if page else None
        except Exception:
            obs = None
        if obs:
            for e in obs.elements.values():
                field_like = e["tag"] in ("input", "select", "textarea") or e.get("role") in (
                    "textbox", "combobox", "checkbox", "radio", "switch")
                if not field_like or e.get("password"):
                    continue
                name = (e.get("label") or e.get("placeholder") or e.get("name") or t("field"))[:60]
                if e.get("files"):
                    val = "📎 " + ", ".join(e["files"])
                elif "checked" in e:
                    if not e["checked"]:
                        continue
                    val = "✓"
                else:
                    val = (e.get("value") or "").strip()
                    if not val or val.lower().startswith(("select", "выберите", "choose")):
                        continue
                    val = val if len(val) <= 90 else val[:87] + "…"
                lines.append(f"• {name}: {val}")
        text = "\n".join(lines[:35]) or t("(no filled fields found on the page — see the screenshot)")
        if llm_summary and llm_summary != thought:
            text += "\n\n" + t("Agent's comment:") + "\n" + llm_summary[:600]
        return text

    def _ready(self, job: Job, eid: str, el: dict, summary: str) -> _Res:
        job.submit_id = eid
        job.submit_label = _label(el)[:80]
        return _Res("waiting for approval", outcome=Outcome("ready", summary=summary, button=job.submit_label))

    # ---------- executing actions ----------
    async def _execute(self, job: Job, obs: Observation, a: dict, thought: str) -> _Res:
        do = (a.get("do") or a.get("action") or a.get("type") or "").lower()
        eid = a.get("id")
        el = obs.elements.get(eid) if eid else None
        loc = self.browser.locator(obs, eid) if eid else None
        page = job.current_page()

        if do in ("click", "fill", "type", "select", "check", "uncheck", "upload") and (el is None or loc is None):
            return _Res(f"element {eid} not found, look at the page again", stop=True)

        if do == "click":
            if self._is_final(el, a, page.url):
                if job.phase == "prepare":
                    return self._ready(job, eid, el, a.get("summary") or thought)
                same = eid == job.submit_id or _norm(_label(el)) == _norm(job.submit_label)
                if not same or job.submit_clicks >= 3:
                    return self._ready(job, eid, el, a.get("summary") or thought)
                job.submit_clicks += 1
            try:
                await loc.scroll_into_view_if_needed(timeout=4000)
            except Exception:
                pass
            try:
                await loc.click(timeout=8000)
            except Exception:
                await loc.dispatch_event("click")
            await asyncio.sleep(1.2)
            return _Res("ok", stop=True)

        if do in ("fill", "type"):
            if el.get("password"):
                return _Res("FORBIDDEN: only the user types passwords (need_human)")
            text = str(a.get("text", ""))
            if do == "type":
                await loc.click(timeout=5000)
                await loc.press_sequentially(text, delay=60)
                await asyncio.sleep(0.8)
                return _Res("typed, check the suggestions", stop=True)
            try:
                await loc.fill(text, timeout=6000)
            except Exception:
                await loc.click(timeout=5000)
                await page.keyboard.press("Control+A")
                await page.keyboard.type(text, delay=10)
            return _Res("ok")

        if do == "select":
            opt = str(a.get("option", ""))
            for kw in ({"label": opt}, {"value": opt}):
                try:
                    await loc.select_option(**kw, timeout=4000)
                    return _Res("ok")
                except Exception:
                    pass
            for o in el.get("options", []):
                if opt.lower() in o.lower() or o.lower() in opt.lower():
                    await loc.select_option(label=o, timeout=4000)
                    return _Res(f"selected \"{o}\"")
            return _Res(f"option \"{opt}\" not found")

        if do in ("check", "uncheck"):
            try:
                await loc.set_checked(do == "check", timeout=5000)
            except Exception:
                await loc.click(timeout=5000)
            return _Res("ok")

        if do == "upload":
            which = a.get("file", "resume")
            path = job.docs.get("cover_letter_path") if which == "cover_letter" else job.docs.get("resume_path")
            if not path:
                return _Res(f"file {which} is not available")
            if el["tag"] == "input" and el.get("type") == "file":
                await loc.set_input_files(path, timeout=8000)
            else:
                target_page = obs.frames[eid].page
                async with target_page.expect_file_chooser(timeout=8000) as fc:
                    await loc.click(timeout=6000)
                chooser = await fc.value
                await chooser.set_files(path)
            await asyncio.sleep(1.5)
            return _Res(f"uploaded {path.split('/')[-1]}", stop=True)

        if do == "press":
            key = str(a.get("key", "Enter"))
            if loc is not None:
                await loc.press(key, timeout=5000)
            else:
                await page.keyboard.press(key)
            await asyncio.sleep(0.8)
            return _Res("ok", stop=key in ("Enter", "Escape", "Tab"))

        if do == "scroll":
            await page.mouse.wheel(0, 750 if a.get("direction", "down") == "down" else -750)
            await asyncio.sleep(0.6)
            return _Res("ok", stop=True)

        if do == "goto":
            url = str(a.get("url", ""))
            if not url.startswith(("http://", "https://")):
                return _Res("invalid URL")
            site = self.skipped_site((urlparse(url).hostname or "").lower())
            if site:
                return _Res(f"site {site} is in the skip list — not going there",
                            outcome=Outcome("manual", reason=t("the application is on {site}, which is in the skip "
                                                               "list. Link: {url}", site=site, url=url)))
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            return _Res("ok", stop=True)

        if do == "back":
            await page.go_back(timeout=20000)
            return _Res("ok", stop=True)

        if do == "switch_tab":
            i = int(a.get("tab", -1))
            if 0 <= i < len(job.pages):
                p = job.pages.pop(i)
                job.pages.append(p)
                await p.bring_to_front()
                return _Res("ok", stop=True)
            return _Res("no such tab")

        if do == "wait":
            await asyncio.sleep(min(10, float(a.get("seconds", 2))))
            return _Res("ok", stop=True)

        if do == "ask_user":
            q = str(a.get("question", "")).strip()
            answer = await self.ask_user(job, q)
            if answer is None:
                return _Res("the user did not answer: leave the field empty if it is optional, otherwise need_human",
                            stop=True)
            return _Res(f"the user's answer: {answer}", stop=True)

        if do == "ready_to_submit":
            if el is None:
                return _Res(f"button {eid} not found — give the id of the send button", stop=True)
            return self._ready(job, eid, el, a.get("summary") or thought)

        if do == "telegram_contact":
            target = str(a.get("target", "")).strip()
            m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,32})", target) or re.fullmatch(r"([A-Za-z0-9_]{4,32})", target)
            if not m:
                return _Res(f"does not look like a Telegram username: {target}")
            return _Res("Telegram contact", outcome=Outcome("telegram", target="@" + m.group(1),
                                                              reason=a.get("note", "")))
        if do == "email_contact":
            return _Res("email contact", outcome=Outcome("email", target=str(a.get("target", "")).strip(),
                                                         reason=a.get("note", "")))
        if do == "need_human":
            return _Res("needs a human", outcome=Outcome("human", reason=a.get("reason", ""),
                                                         screenshot=await self._shot(page)))
        if do == "already_applied":
            return _Res("already applied", outcome=Outcome("already", reason=a.get("reason", "")))
        if do == "applied":
            return _Res("sent", outcome=Outcome("applied", reason=a.get("evidence", ""),
                                                      screenshot=await self._shot(page)))
        if do == "fail":
            return _Res("failed", outcome=Outcome("failed", reason=a.get("reason", "")))
        return _Res(f"unknown action \"{do}\"")
