"""Entry point: python -m autoapply <command>."""
from __future__ import annotations

import argparse
import asyncio
import sys

from .config import load_config
from .i18n import t


async def cmd_run(cfg) -> bool:
    """→ True if the bot asked for a restart (the code was updated or /restart)."""
    from .app import App

    app = App(cfg)
    await app.run()
    return app.restart_requested


def restart_process():
    """Starts the bot again the same way (through run.sh — it installs dependencies if they changed)."""
    import os
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    run_sh = root / "run.sh"
    args = sys.argv[1:]
    sys.stdout.flush()
    sys.stderr.flush()
    if run_sh.exists():
        os.execv("/bin/bash", ["bash", str(run_sh), *args])
    os.execv(sys.executable, [sys.executable, "-m", "autoapply", *args])


async def cmd_login(cfg):
    """Only the Telegram login (your account + the control bot)."""
    from .app import App

    if not (cfg.tg_api_id and cfg.tg_api_hash and cfg.tg_bot_token):
        raise SystemExit(t("Fill in TG_API_ID, TG_API_HASH and TG_BOT_TOKEN in .env"))
    app = App(cfg)
    try:
        me = await app.login()
        bot = await app.bot.get_me()
        name = " ".join(x for x in (me.first_name, me.last_name) if x) or me.username or me.id
        print("\n" + t("✅ Logged in: {name}. Control bot: @{bot}. Now start ./run.sh", name=name, bot=bot.username))
    finally:
        for c in (app.user, app.bot):
            try:
                await c.disconnect()
            except Exception:
                pass


DEFAULT_LOGIN_SITES = ["https://hirify.me/", "https://www.linkedin.com/login"]


async def cmd_browser(cfg, urls: list[str] | None = None):
    """Opens the bot's browser to log in to the sites once."""
    from .app import bot_running
    from .browser import Browser

    running = bot_running()
    if running and running.get("mode") != "external":
        raise SystemExit(t("The bot is running and keeps its browser itself. Log in right in its window or stop "
                           "the bot (Ctrl+C) and run this command again."))
    urls = urls or DEFAULT_LOGIN_SITES
    b = Browser(cfg.path("browser.profile_dir"), headless=False, channel=cfg.browser.channel, slow_mo=0)
    try:
        await b.start()
    except Exception as e:
        if "ProcessSingleton" in str(e) or "SingletonLock" in str(e) or "already in use" in str(e):
            raise SystemExit(t("The bot's browser profile is already open (the bot or the MCP server uses the "
                               "browser). Close that browser window and run again."))
        raise
    try:
        pages = list(b.context.pages)

        async def open_one(i: int, url: str):
            page = pages[0] if i == 0 and pages else await b.new_page()
            try:  # do not wait for the full load: a slow site simply finishes loading in its tab
                await page.goto(url, wait_until="commit", timeout=60000)
            except Exception as e:
                print("⚠ " + t("{url} did not open right away ({error}). The tab stays — reload it if needed.",
                               url=url, error=str(e).splitlines()[0][:80]))

        closed = asyncio.Event()
        b.context.on("close", lambda _: closed.set())
        tasks = [asyncio.ensure_future(open_one(i, u)) for i, u in enumerate(urls)]
        print(t("The bot's browser is open: {urls}", urls=", ".join(urls)))
        print(t("Log in to the sites you need. Sessions are kept in the bot's profile. Close the browser window "
                "when you are done."))
        await closed.wait()
        for task in tasks:
            task.cancel()
    finally:
        try:
            await b.stop()
        except Exception:
            pass


def _test_image(w: int = 48, h: int = 48, rgb=(220, 30, 30)) -> str:
    """A small red PNG to check that the agent model sees images."""
    import base64
    import struct
    import zlib

    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(kind: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + kind + d + struct.pack(">I", zlib.crc32(kind + d) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


async def cmd_check(cfg):
    from .core import Core, setup_logging
    from .sources import parse_spec, spec_from_config

    setup_logging(cfg)
    ok = True
    yes, no = t("yes"), t("NO — fill in .env")
    print(t("Telegram API: {v}", v=yes if cfg.tg_api_id and cfg.tg_api_hash else no))
    print(t("Bot token:    {v}", v=yes if cfg.tg_bot_token else no))
    core = Core(cfg)
    core.load_profile()
    warn = core.profile_warning()
    print("profile.yaml: " + ("⚠ " + warn if warn else t("filled in")))

    print("\n" + t("Sources:"))
    for kind, target, _ in parse_spec(spec_from_config(cfg)):
        print(f"  • {kind}: {target}")
    if core.hooks.names or core.hooks.errors:
        print(t("Plugins: {names}", names=", ".join(core.hooks.names) or "—"))
        for e in core.hooks.errors:
            ok = False
            print("  ⚠", e)
        for fn in core.hooks.checks:
            try:
                for line in fn(core) or []:
                    print("  ", line)
            except Exception as e:
                print("  ⚠", e)

    llm = core.llm
    print("\n" + t("AI models:"))
    for line in llm.describe():
        print("  " + line)
    failed = False
    for tier, what in (("fast", t("scoring")), ("smart", t("resume tailoring")), ("agent", t("browser"))):
        model = llm.models[tier]
        try:
            ans = await llm.chat(tier, "Reply with one word.", "Say OK", max_tokens=10)
            line = f"  {tier:5} {model}: {ans.strip()[:20]}"
            if tier == "agent" and llm.vision:
                color = await llm.chat("agent", "Answer with one English word.",
                                       "What is the main color of this image?", images=[_test_image()],
                                       max_tokens=10)
                if "red" in color.lower():
                    line += " · " + t("sees images")
                else:
                    ok = False
                    line += " · " + t("did not recognise the image (\"{answer}\") — a vision model is needed, or set "
                                      "llm.vision: false", answer=color.strip()[:20])
            print(line + f"   ({what})")
        except Exception as e:
            ok, failed = False, True
            print(f"  {tier:5} {model}: " + t("ERROR — {e}", e=str(e).splitlines()[0][:300]))
    if llm.fallback:
        try:
            ans = await llm._call(llm.fallback, "fallback", "Reply with one word.", "Say OK", None, 10, None)
            print(f"  fallback {llm.fallback}: {ans.strip()[:20]}")
        except Exception as e:
            print(f"  fallback {llm.fallback}: " + t("ERROR — {e}", e=str(e).splitlines()[0][:300]))
    if failed and llm.api_base:
        try:
            names = await llm.list_models()
            if names:
                print("  " + t("Models on the server (first 40): {names}", names=", ".join(names[:40])))
        except Exception as e:
            print("  " + t("(could not list the models: {e})", e=str(e).splitlines()[0][:150]))

    f = core.finder
    provs = f.providers()
    print("\n" + t("Original search: {providers}", providers=", ".join(provs) if provs else
                   t("no search provider (BRAVE_API_KEY / TAVILY_API_KEY) — only public ATS boards")))
    sm, warn = f.search_model, f.search_model_warning
    if sm:
        try:
            ans, urls = await sm.ask("Answer with one URL only.",
                                     "Find the official careers page of the company GitLab on the web.", max_tokens=200)
            print(t("Search model: {model} — answers: {answer}", model=sm.model,
                    answer=(ans.strip() or (urls or ["?"])[0])[:80])
                  + (" " + t("(sources: {n})", n=len(urls)) if urls else ""))
        except Exception as e:
            ok = False
            print(t("Search model: {model} — ERROR: {e}", model=sm.model, e=str(e).splitlines()[0][:250]))
    else:
        print(t("Search model:") + " " + (f"⚠ {warn}" if warn else t("not set (the step is skipped)")))

    print("\n" + t("Resumes ({path}):", path=cfg.path("resumes.folder")))
    try:
        warnings = await core.resumes.load()
        for r in core.resumes.items.values():
            s = r.summary
            extra = "  [" + t("also in the folder, unused: {files}", files=", ".join(r.variants)) + "]" \
                if r.variants else ""
            print(f"  • {r.key}{extra}: {s.get('role')} / {s.get('seniority')} / {s.get('language')}"
                  f" — {len(r.text)} " + t("chars"))
        for w in warnings:
            print("  ⚠", w)
    except Exception as e:
        ok = False
        print("  " + t("ERROR — {e}", e=e))
    print("\n" + (t("All good.") if ok else t("There are problems, see above.")))


async def cmd_try_url(cfg, url: str, text: str):
    """Debugging without Telegram: one application with confirmation in the console."""
    from .core import Core

    class ConsoleCore(Core):
        async def ask_user(self, job, question):
            ans = await asyncio.to_thread(input, f"\n❓ {question}\n" + t("(empty — skip) > "))
            ans = ans.strip()
            if ans:
                self.save_answer(question, ans)
            return ans or None

    core = ConsoleCore(cfg)
    for w in await core.start_core():
        print("⚠", w)
    try:
        vid = core.db.add_vacancy(None, text or f"Vacancy link: {url}", [url], source="cli")
        verdict = await core.score(vid)
        print("\n" + t("Score: {score}/100 — {title} — {reasons}", score=verdict["score"], title=verdict.get("title"),
                       reasons=verdict.get("reasons")))
        job, reason = await core.build_job(vid, forced=True)
        if job is None:
            print(reason)
            return
        d = job.docs
        print(t("Resume: {path} ({kind})", path=d["resume_path"],
                kind=t("tailored") if d.get("tailored") else t("original")))
        for c in d.get("changes", []):
            print("  •", c)
        for w in d.get("warnings", []):
            print("  ⚠", w)
        out = await core.agent.run(job)
        while True:
            print("\n=== " + t("Result: {kind} {target} {reason}", kind=out.kind, target=out.target, reason=out.reason))
            if out.kind == "ready":
                print(out.summary)
                print(t("Button: \"{button}\"", button=out.button))
                a = (await asyncio.to_thread(input, t("Send? [y — yes / n — no] > "))).strip().lower()
                if a == "y":
                    out = await core.agent.submit(job)
                    continue
                break
            if out.kind == "human":
                a = await asyncio.to_thread(input, t("Do what is needed in the browser and press Enter (s — stop) > "))
                if a.strip().lower() == "s":
                    break
                out = await core.agent.run(job)
                continue
            if out.kind in ("telegram", "email"):
                print(t("Message draft:") + "\n", d.get("tg_message") if out.kind == "telegram"
                      else d.get("cover_letter"))
            break
        await asyncio.to_thread(input, "\n" + t("Enter — close the browser"))
    finally:
        await core.stop_core()


def main():
    p = argparse.ArgumentParser(prog="autoapply", description="Job application assistant driven from Telegram")
    p.add_argument("--config", default="config.yaml")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("run", help="start the bot (default)")
    sub.add_parser("login", help="log in to Telegram (by code or QR code)")
    sub.add_parser("mcp", help="MCP server for Claude / Codex / Gemini (stdio)")
    br = sub.add_parser("browser", help="open the bot's browser to log in to sites")
    br.add_argument("urls", nargs="*", help="sites to open (default: hirify and LinkedIn)")
    sub.add_parser("check", help="check the settings, resumes and AI access")
    tu = sub.add_parser("try-url", help="debug an application to one vacancy without Telegram")
    tu.add_argument("url")
    tu.add_argument("--text", default="", help="the vacancy text, if any")
    args = p.parse_args()
    cmd = args.cmd or "run"
    if cmd == "mcp":  # stdout carries the MCP protocol — print nothing
        from .mcp_server import main as mcp_main

        mcp_main()
        return
    cfg = load_config(args.config)
    try:
        if cmd == "run":
            if asyncio.run(cmd_run(cfg)):
                print("\n♻️ " + t("Restarting…") + "\n", flush=True)
                restart_process()
        elif cmd == "login":
            asyncio.run(cmd_login(cfg))
        elif cmd == "browser":
            asyncio.run(cmd_browser(cfg, getattr(args, "urls", None)))
        elif cmd == "check":
            asyncio.run(cmd_check(cfg))
        elif cmd == "try-url":
            asyncio.run(cmd_try_url(cfg, args.url, args.text))
    except KeyboardInterrupt:
        print("\n" + t("Stopped."))
        sys.exit(0)


if __name__ == "__main__":
    main()
