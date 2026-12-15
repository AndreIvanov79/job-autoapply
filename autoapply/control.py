"""Commands and buttons of the control bot (a mixin of App)."""
from __future__ import annotations

import asyncio
import html
import logging

from telethon import Button

from .agent import Job, Outcome
from .config import set_env_var
from .i18n import available, lang, set_lang, t
from .sites import site_of
from .sources import extract_urls

log = logging.getLogger("control")


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


HELP = """<b>Commands</b>
/status — today's summary
/queue — what is queued and what waits for approval
/pause, /resume — pause and resume
/threshold 75 — the score from which applications are prepared automatically
/sources — where vacancies come from; /backfill 20 — re-read the last N messages of the Telegram sources
/apply &lt;link or vacancy text&gt; — apply to any vacancy
/login &lt;link&gt; — open a site in the bot's window to log in
/retry ID, /skip ID — retry or skip a vacancy
/restart — restart the bot (code updates are also picked up by themselves when the bot is free)
/find ID — search the web for the original posting and show what was found
/linkedin — take your LinkedIn profile link from the bot's browser into profile.yaml
/agent_mode — who applies: the bot itself (bot) or Claude via MCP (external)
/sites — sites the bot does not visit; /skipsite hh.ru and /unskip hh.ru — add or remove
/lang en|ru — interface language

You can also just forward a vacancy here: the bot will prepare an application."""


class ControlMixin:
    def mode_buttons(self):
        return [[Button.inline(("✅ " if self.mode == "bot" else "") + t("🤖 bot — the bot applies itself"),
                               "modebot:0")],
                [Button.inline(("✅ " if self.mode == "external" else "") + t("🧠 external — Claude works"),
                               "modeext:0")]]

    # ================= messages and commands of the owner =================
    async def on_owner_message(self, event):
        msg = event.message
        text = (msg.message or "").strip()
        if msg.reply_to and msg.reply_to.reply_to_msg_id in self.pending_replies:
            fut = self.pending_replies[msg.reply_to.reply_to_msg_id]
            if not fut.done():
                fut.set_result(text)
            await event.reply(t("👌 Got it"))
            return
        if msg.fwd_from or (text and not text.startswith("/") and extract_urls(msg)):
            await self.ingest_manual(text, extract_urls(msg))
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd in ("/start", "/help"):
            await event.reply(t(HELP))
        elif cmd == "/status":
            await event.reply(self.status_text())
        elif cmd == "/pause":
            self.paused = True
            await event.reply(t("⏸ Paused. New vacancies are scored, but no applications are prepared. "
                                "/resume — continue."))
        elif cmd == "/resume":
            self.paused = False
            await event.reply(t("▶️ Resuming."))
        elif cmd == "/threshold":
            if arg.isdigit():
                self.apply_threshold = max(0, min(100, int(arg)))
                await event.reply(t("Threshold: {n} (until restart; permanently — in config.yaml)",
                                    n=self.apply_threshold))
            else:
                await event.reply(t("Current threshold: {n}", n=self.apply_threshold))
        elif cmd == "/backfill":
            n = int(arg) if arg.isdigit() else 20
            count = 0
            for src in self.sources:
                try:
                    count += await src.backfill(n)
                except Exception as e:
                    log.warning("backfill %s: %s", src.name, e)
            await event.reply(t("Processed {n} messages.", n=count))
        elif cmd == "/sources":
            lines = [f"• {esc(s.describe())}" for s in self.sources]
            await event.reply(t("Vacancy sources:") + "\n" + ("\n".join(lines) or "—") + "\n\n"
                              + t("Change them with SOURCES in .env (see README) and /restart."))
        elif cmd == "/apply":
            if not arg:
                await event.reply(t("Send: /apply link-or-vacancy-text"))
            else:
                await self.ingest_manual(arg, extract_urls(msg))
        elif cmd == "/login":
            if not arg.startswith("http"):
                await event.reply(t("Send: /login https://site"))
                return
            await self.open_for_login(arg)
            await event.reply(t("Opened in the bot's window. Log in — the session is kept in the bot's profile."))
        elif cmd == "/restart":
            await self.restart(t("by the /restart command"))
        elif cmd == "/find":
            if not arg.strip().lstrip("#").isdigit():
                await event.reply(t("Send the vacancy number: /find 27"))
                return
            await event.reply(t("🔎 Searching for the original… (up to a minute)"))
            await event.reply(await self.find_report(int(arg.strip().lstrip("#"))))
        elif cmd == "/linkedin":
            await event.reply(await self.detect_linkedin())
        elif cmd in ("/agent_mode", "/agent-mode", "/agentmode", "/mode"):
            if arg:
                await event.reply(await self.set_mode(arg))
            else:
                await event.reply(
                    t("Current mode: <b>{mode}</b>.\n🤖 <b>bot</b> — the bot scores vacancies and applies itself "
                      "(the model from .env).\n🧠 <b>external</b> — the bot only collects vacancies, Claude does the "
                      "work via MCP.\nThe choice is saved to .env.", mode=self.mode), buttons=self.mode_buttons())
        elif cmd == "/lang":
            if arg and arg.lower() in available():
                set_lang(arg.lower())
                try:
                    set_env_var("UI_LANG", lang())
                except Exception as e:
                    log.warning("UI_LANG not written to .env: %s", e)
                await event.reply(t("Language: {lang}", lang=lang()))
            else:
                await event.reply(t("Languages: {langs}. Now: {lang}. Example: /lang ru",
                                    langs=", ".join(available()), lang=lang()))
        elif cmd == "/queue":
            await event.reply(self.queue_text())
        elif cmd == "/sites":
            sk = self.skip_sites
            lines = [f"• {esc(d)} (config.yaml)" for d in sk.configured] + [f"• {esc(d)}" for d in sk.learned]
            await event.reply(t("Not visiting:") + "\n" + "\n".join(lines) if lines else
                              t("The skip list is empty. Add: /skipsite hh.ru"))
        elif cmd == "/skipsite":
            added = self.skip_sites.add(arg) if arg else None
            await event.reply(t("🚫 Not visiting {site} any more.", site=esc(added)) if added else
                              t("Send: /skipsite hh.ru (the sites the bot needs cannot be skipped)"))
        elif cmd == "/unskip":
            if self.skip_sites.remove(arg):
                await event.reply(t("✅ Visiting {site} again.", site=esc(arg)))
            elif arg and self.skip_sites.match(arg):
                await event.reply(t("{site} is set in config.yaml (apply.skip_domains) — remove it there.",
                                    site=esc(arg)))
            else:
                await event.reply(t("This site is not in the list. /sites — the list."))
        elif cmd in ("/skip", "/retry") and arg.isdigit():
            await self.decide(cmd[1:], int(arg))
            await event.reply(t("OK"))
        else:
            await event.reply(t(HELP))

    def status_text(self) -> str:
        st = self.db.stats()
        today, total = st["today"], st["total"]
        u = self.llm.usage
        state = t("⏸ Paused") if self.paused else (t("🙋 Waiting for you (I'll help now)") if self.holding
                                                    else t("▶️ Working"))
        return (
            state + (" · " + t("external mode (an agent works via MCP)") if self.external else "") + "\n"
            + t("Today: sent {applied}, awaiting approval {awaiting}, queued {queued}, skipped {skipped}, "
                "errors {failed}", applied=today.get("applied", 0), awaiting=total.get("awaiting_approval", 0),
                queued=total.get("queued", 0), skipped=today.get("skipped", 0), failed=today.get("failed", 0)) + "\n"
            + t("Sent in total: {applied}, manually: {manual}", applied=total.get("applied", 0),
                manual=total.get("manual", 0)) + "\n"
            + t("Threshold: {apply}, notify from {notify}, daily limit: {limit}", apply=self.apply_threshold,
                notify=self.notify_threshold, limit=self.cfg.matching.daily_limit) + "\n"
            + t("AI since start: {calls} requests, {inp}k/{out}k tokens", calls=u["calls"], inp=u["input"] // 1000,
                out=u["output"] // 1000)
            + (f", ≈${u['cost']:.2f}" if u["cost"] else "")
            + "".join("\n  " + t("{model}: {inp}k in / {out}k out", model=esc(m), inp=i // 1000, out=o // 1000)
                      for m, (i, o) in u.get("by_model", {}).items())
        )

    def queue_text(self) -> str:
        rows = self.db.by_status("awaiting_approval", "preparing", "searching", "needs_human", "queued", limit=30)
        if not rows:
            return t("The queue is empty.")
        icons = {"awaiting_approval": "🟢", "preparing": "⏳", "searching": "🔎", "needs_human": "🙋", "queued": "🕒"}
        return "\n".join(f"{icons.get(r['status'], '•')} #{r['id']} {r['score']} · {esc(r['title'])}" for r in rows)

    # ================= buttons =================
    async def on_callback(self, event):
        action, _, sid = event.data.decode().partition(":")
        vid = int(sid)
        labels = {"approve": t("✅ Sending…"), "skip": t("⏭ Skipped"), "manual": t("🖐 You do it"),
                  "cont": t("▶️ Continuing"), "force": t("▶️ Queued"), "retry": t("🔁 Queued"),
                  "tgsend": t("✅ Sending…"), "mark": t("✅ Marked"), "tgedit": t("✏️ Waiting for the new text"),
                  "hold": t("🙋 Waiting for you"), "skipsite": t("🚫 Site skipped"), "hlogin": t("🔑 Opening hirify"),
                  "release": t("▶️ Continuing"), "modebot": t("🤖 Switching to bot"),
                  "modeext": t("🧠 Switching to external"), "restart": t("♻️ Restarting")}
        await event.answer(labels.get(action, t("OK")))
        try:
            m = await event.get_message()
            await m.edit(m.text + f"\n\n<b>→ {labels.get(action, action)}</b>", buttons=None)
        except Exception:
            pass
        await self.decide(action, vid)

    async def decide(self, action: str, vid: int):
        if action == "restart":
            await self.restart(t("by the button"))
            return
        if action in ("modebot", "modeext"):
            await self.notify(await self.set_mode("bot" if action == "modebot" else "external"))
            return
        if action == "hlogin":
            self.hold()
            await self.open_for_login("https://hirify.me/")
            await self.notify(t("🔑 Opened hirify.me in the bot's window. Log in and press \"Done\" — the bot waits "
                                "while you log in."),
                              buttons=[Button.inline(t("✅ Done, continue"), "release:0")])
            return
        if action == "release":
            self.release()
            self._hirify_login_warned = False  # if the login failed — remind again
            await self.notify(t("▶️ Resuming."))
            return
        v = self.db.get(vid)
        if not v:
            return
        job = self.jobs.get(vid)
        if action == "approve":
            if job and not job.current_page():  # the browser window was closed — the filled form is gone
                await self.close_job(vid)
                job = None
                self.db.update(vid, status="queued", note="forced: the form was lost, filling it again")
                await self.enqueue(vid, urgent=True)
                await self.notify(t("🔄 #{vid}: the browser window was closed and the filled form is gone. Filling it "
                                    "again and sending it for confirmation once more.", vid=vid))
                return
            if not job:
                await self.notify(t("The session of vacancy #{vid} is lost (restart?).", vid=vid),
                                  buttons=[Button.inline(t("🔁 Prepare again"), f"retry:{vid}")])
                return
            self.db.update(vid, status="submitting")
            asyncio.create_task(self._run_and_handle(job, self.agent.submit(job)))
        elif action == "cont":
            self.release()
            if v["status"] in ("applied", "already", "awaiting_approval", "submitting", "preparing"):
                await self.notify(t("#{vid} is already in progress ({status}).", vid=vid, status=v["status"])
                                  if v["status"] in ("preparing", "submitting") else
                                  t("#{vid} is already processed ({status}).", vid=vid, status=v["status"]))
                return
            if vid in self._human_jobs:
                self._human_jobs.remove(vid)
            self.db.update(vid, status="queued")
            await self.enqueue(vid, urgent=True)  # the tab is alive — the agent continues from the same place
            if self.current_vid not in (None, vid):
                await self.notify(t("▶️ #{vid}: I'll continue right after the current vacancy #{cur}.", vid=vid,
                                    cur=self.current_vid))
        elif action == "hold":
            self.hold()
            page = job.current_page() if job else None
            if page:
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
            minutes = self.cfg.apply.hold_min or 15
            await self.notify(
                t("🙋 Waiting for you (up to {minutes} min).", minutes=minutes)
                + (" " + t("The vacancy tab is in front.") if page else "") + " "
                + t("Do what is needed in the bot's window and press \"Continue\"."),
                buttons=[[Button.inline(t("▶️ Continue"), f"cont:{vid}")],
                         [Button.inline(t("🖐 I'll finish it"), f"manual:{vid}"),
                          Button.inline(t("⏭ Skip"), f"skip:{vid}")]])
        elif action == "skip":
            self.db.update(vid, status="skipped", note=t("skipped manually"))
            self._forget_human(vid)
            await self.close_job(vid)
        elif action == "manual":
            self.db.update(vid, status="manual")
            self._forget_human(vid)
            page = job.current_page() if job else None
            if page:
                await page.bring_to_front()
                self.jobs.pop(vid, None)  # the tab is yours now, the bot does not touch it
            else:
                url = self.job_url(vid)
                if url.startswith("http"):
                    await self.open_for_login(url)
            await self.notify(t("🖐 #{vid}: the tab is open in the bot's window. Press the button when you've sent it.",
                                vid=vid),
                              buttons=[Button.inline(t("✅ Sent"), f"mark:{vid}")])
        elif action == "skipsite":
            site = ((v.get("verdict") or {}).get("problem_site")) or site_of(self.job_url(vid))
            added = self.skip_sites.add(site) if site else None
            if not added:
                await self.notify(t("{site} cannot be skipped — the bot does not work without it.", site=esc(site)))
                return
            if v["status"] in ("needs_human", "failed", "queued", "skipped"):
                self.db.update(vid, status="manual", note=t("site {site} skipped", site=added))
            self._forget_human(vid)
            await self.close_job(vid)
            await self.notify(t("🚫 Not visiting {site} any more: such vacancies will come as a link, without "
                                "wasting time. Undo — /unskip {site}", site=esc(added)))
        elif action in ("force", "retry"):
            await self.close_job(vid)
            self._forget_human(vid, release=False)
            self.db.update(vid, status="queued", note="forced")
            await self.enqueue(vid, urgent=True)
        elif action == "mark":
            self.db.update(vid, status="applied")
            await self.mark_applied(v)
            await self.close_job(vid)
        elif action == "tgsend":
            await self._send_tg(vid)
        elif action == "tgedit":
            msg = await self.notify(t("Send the new message text for #{vid} as a reply to this message.", vid=vid))
            text = await self._wait_reply(msg.id, timeout=3600)
            if text:
                self.db.update(vid, tg_message=text)
                if job:
                    job.docs["tg_message"] = text
                    await self.send_tg_approval(job, Outcome("telegram", target=v["target"]))

    async def _run_and_handle(self, job: Job, coro):
        from .app import VacancyTimeout

        try:
            out = await self.limited(job.vid, coro)
        except VacancyTimeout as e:
            out = Outcome("failed", reason=t("submitting did not finish in {minutes} min — check the tab yourself "
                                             "(the \"I'll finish it\" button)", minutes=f"{e.minutes:g}"))
        except Exception as e:
            log.exception("agent failed")
            out = Outcome("failed", reason=t("error: {msg}", msg=e))
        await self.handle_outcome(job, out)

    async def _send_tg(self, vid: int):
        v = self.db.get(vid)
        job = self.jobs.get(vid)
        text = (job.docs.get("tg_message") if job else None) or v["tg_message"]
        path = (job.docs.get("resume_path") if job else None) or v["tailored_path"]
        try:
            ent = await self.user.get_entity(v["target"])
            await self.user.send_message(ent, text)
            if path:
                await self.user.send_file(ent, path, force_document=True)
            self.db.update(vid, status="applied")
            await self.mark_applied(v)
            await self.notify(t("✅ Sent in Telegram to {to}: {head}", to=esc(v["target"]), head=self.head(v)))
        except Exception as e:
            log.exception("tg send failed")
            self.db.update(vid, status="failed", note=f"TG: {e}")
            await self.notify(t("❌ Could not send to {to}: {e}", to=esc(v["target"]), e=esc(e)))
        await self.close_job(vid)

