"""Playwright: a persistent browser profile, page "observation" for the AI, PDF rendering."""
from __future__ import annotations

import asyncio
import base64
import glob
import logging
import os
import re
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path

from playwright.async_api import Frame, Page, async_playwright

from .sites import site_of

log = logging.getLogger("browser")

NO_DISPLAY = ("Missing X server", "without having a XServer", "platform failed to initialize",
              "cannot open display", "Can't open display")


def display_env() -> dict[str, str]:
    """If the process runs without DISPLAY (that is how the Claude app starts MCP servers: they get only
    HOME, PATH and a few other variables), find the desktop display itself: the X11/Xwayland socket and auth file."""
    if os.environ.get("DISPLAY"):
        return {}
    env: dict[str, str] = {}
    socks = sorted(glob.glob("/tmp/.X11-unix/X*"))
    if socks:
        env["DISPLAY"] = ":" + socks[0].rsplit("X", 1)[1]
    if not os.environ.get("XAUTHORITY"):
        uid = os.getuid()
        for pattern in (f"/run/user/{uid}/gdm/Xauthority", f"/run/user/{uid}/.mutter-Xwaylandauth.*",
                        f"/run/user/{uid}/xauth_*", str(Path.home() / ".Xauthority")):
            found = sorted(glob.glob(pattern))
            if found:
                env["XAUTHORITY"] = found[0]
                break
    if not os.environ.get("XDG_RUNTIME_DIR") and os.path.isdir(f"/run/user/{os.getuid()}"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    if not os.environ.get("WAYLAND_DISPLAY") and glob.glob(f"/run/user/{os.getuid()}/wayland-0"):
        env["WAYLAND_DISPLAY"] = "wayland-0"
    return env

OBSERVE_JS = r"""
(args) => {
  const prefix = args.prefix, maxEls = args.maxEls, textLimit = args.textLimit;
  document.querySelectorAll('[data-aa-id]').forEach(e => e.removeAttribute('data-aa-id'));
  const SEL = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],' +
    '[role=radio],[role=combobox],[role=option],[role=menuitem],[role=menuitemradio],[role=tab],[role=switch],' +
    '[role=textbox],[role=listbox],[contenteditable=""],[contenteditable="true"]';
  const vw = window.innerWidth, vh = window.innerHeight;
  const clean = (s, n) => (s || '').toString().replace(/\s+/g, ' ').trim().slice(0, n);
  const isVisible = (el) => {
    if (!el.isConnected) return false;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const labelOf = (el) => {
    let l = '';
    if (el.labels && el.labels.length) l = Array.from(el.labels).map(x => x.innerText).join(' ');
    if (!l && el.getAttribute('aria-label')) l = el.getAttribute('aria-label');
    if (!l && el.getAttribute('aria-labelledby')) {
      l = el.getAttribute('aria-labelledby').split(/\s+/)
        .map(id => { const n = document.getElementById(id); return n ? n.innerText : ''; }).join(' ');
    }
    if (!l) { const p = el.closest('label'); if (p) l = p.innerText; }
    if (!l && el.title) l = el.title;
    if (!l) {
      for (const s of [el.previousElementSibling, el.nextElementSibling]) {
        if (s && !s.matches('input,select,textarea')) {
          const t = clean(s.innerText, 100);
          if (t) { l = t; break; }
        }
      }
    }
    if (!l) {
      let p = el.parentElement, hops = 0;
      while (p && hops < 4 && !l) {
        const controls = p.querySelectorAll('input:not([type=hidden]),select,textarea,button').length;
        if (controls > 3) break;  // the whole form starts here — this is no longer a label
        const t = clean(p.innerText, 200);
        if (t && t.length < 160) l = t;
        p = p.parentElement; hops++;
      }
    }
    return clean(l, 140);
  };
  const filledCount = (c) => {
    let n = 0;
    c.querySelectorAll('input,textarea').forEach(f => {
      const t = (f.type || '').toLowerCase();
      if (['hidden','submit','button','image','reset','checkbox','radio','search'].includes(t)) return;
      if (t === 'file') { if (f.files && f.files.length) n++; return; }
      if ((f.value || '').trim()) n++;
    });
    return n;
  };
  const found = [], seen = new Set();
  const walk = (root) => {
    root.querySelectorAll(SEL).forEach(el => { if (!seen.has(el)) { seen.add(el); found.push(el); } });
    root.querySelectorAll('*').forEach(el => { if (el.shadowRoot) walk(el.shadowRoot); });
  };
  walk(document);
  const cand = [];
  found.forEach((el, idx) => {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && type === 'hidden') return;
    const isFile = tag === 'input' && type === 'file';
    let vis = isVisible(el);
    if (!vis && tag === 'input' && (type === 'radio' || type === 'checkbox') && el.labels && el.labels.length
        && isVisible(el.labels[0])) vis = true;
    if (!vis && !isFile) return;
    const r = el.getBoundingClientRect();
    const inView = r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
    const role = el.getAttribute('role') || '';
    const isField = ['input','select','textarea'].includes(tag) && !['submit','button','reset','image'].includes(type)
      || ['textbox','combobox','checkbox','radio','switch','listbox'].includes(role) || el.isContentEditable;
    const it = { tag, inView };
    if (type && tag === 'input') it.type = type;
    if (role) it.role = role;
    if (!isField) {
      it.text = clean(el.innerText || el.value || el.getAttribute('aria-label') || el.title ||
        (el.querySelector('img[alt]') || {}).alt || '', 100);
    } else {
      it.label = labelOf(el);
      if (el.name) it.name = clean(el.name, 40);
      if (el.placeholder) it.placeholder = clean(el.placeholder, 60);
      if (el.required || el.getAttribute('aria-required') === 'true') it.required = true;
      if (type === 'password') { it.password = true; it.filled = !!el.value; }
      else if (isFile) { it.files = el.files ? Array.from(el.files).map(f => f.name) : []; it.accept = el.accept || ''; }
      else if (['checkbox','radio'].includes(type) || ['checkbox','radio','switch'].includes(role)) {
        it.checked = (el.checked !== undefined) ? !!el.checked : el.getAttribute('aria-checked') === 'true';
      } else if (tag === 'select') {
        const o = el.options[el.selectedIndex];
        it.value = clean(o ? o.text : '', 60);
        it.options = Array.from(el.options).slice(0, 40).map(o => clean(o.text, 40));
        if (el.options.length > 40) it.more = el.options.length - 40;
      } else if (el.isContentEditable) it.value = clean(el.innerText, 200);
      else it.value = clean(el.value, 200);
      if (role === 'combobox' && el.getAttribute('aria-expanded') === 'true') it.expanded = true;
    }
    if (tag === 'a') { const h = el.getAttribute('href') || ''; if (!h.startsWith('javascript')) it.href = h.slice(0, 160); }
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') it.disabled = true;
    if (isFile && !isVisible(el)) it.hidden = true;
    const dlg = el.closest('[role=dialog],dialog,[aria-modal=true]');
    if (dlg) it.inDialog = true;
    const cont = el.closest('form') || dlg;
    if (cont) { it.inForm = true; it.filledAround = filledCount(cont); }
    if (!isField && !it.text && !it.href && !isFile) return;  // nameless icons
    let prio = (it.inDialog ? 0 : 3) + (isField ? 0 : 1) + (inView ? 0 : 2) + (tag === 'a' && !inView ? 2 : 0);
    cand.push({ el, it, idx, prio });
  });
  const keep = cand.slice().sort((a, b) => a.prio - b.prio || a.idx - b.idx).slice(0, maxEls);
  keep.sort((a, b) => a.idx - b.idx);
  const items = keep.map((c, n) => {
    const id = prefix + n;
    c.el.setAttribute('data-aa-id', id);
    c.it.id = id;
    return c.it;
  });
  const norm = (s) => (s || '').replace(/[ \t]+/g, ' ').replace(/\n\s*\n+/g, '\n').trim();
  let dialogText = '';
  const d = Array.from(document.querySelectorAll('[role=dialog],dialog[open],[aria-modal=true]')).find(isVisible);
  if (d) dialogText = norm(d.innerText).slice(0, 2500);
  return {
    items, dialogText, omitted: Math.max(0, cand.length - keep.length),
    text: norm(document.body ? document.body.innerText : '').slice(0, textLimit),
    scrollY: Math.round(window.scrollY), scrollHeight: document.documentElement.scrollHeight, vh,
  };
}
"""

OVERLAY_ADD_JS = r"""
() => {
  const box = document.createElement('div');
  box.id = '__aa_overlay';
  box.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647';
  document.querySelectorAll('[data-aa-id]').forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.bottom < 0 || r.top > innerHeight || r.width < 2) return;
    const o = document.createElement('div');
    o.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px;` +
      'outline:1px solid rgba(255,0,80,.65)';
    const t = document.createElement('div');
    t.textContent = el.getAttribute('data-aa-id');
    t.style.cssText = `position:fixed;left:${Math.max(0, r.left)}px;top:${Math.max(0, r.top - 11)}px;` +
      'font:bold 10px monospace;background:#ffe200;color:#000;padding:0 2px;line-height:11px';
    box.appendChild(o); box.appendChild(t);
  });
  document.documentElement.appendChild(box);
}
"""
OVERLAY_REMOVE_JS = "() => { const b = document.getElementById('__aa_overlay'); if (b) b.remove(); }"


@dataclass
class Observation:
    url: str
    title: str
    tabs: list[str]
    elements: dict[str, dict] = field(default_factory=dict)
    frames: dict[str, Frame] = field(default_factory=dict)
    text: str = ""
    dialog_text: str = ""
    screenshot_b64: str | None = None
    scroll: str = ""
    omitted: int = 0

    def render(self) -> str:
        lines = [f"URL: {self.url}", f"TITLE: {self.title}", "TABS:"] + self.tabs
        lines.append(f"SCROLL: {self.scroll}")
        lines.append("ELEMENTS:")
        for e in self.elements.values():
            lines.append(fmt_element(e))
        if self.omitted:
            lines.append(f"(+{self.omitted} less relevant elements not shown; scroll to see others)")
        if self.dialog_text:
            lines.append("OPEN DIALOG TEXT:\n" + self.dialog_text)
        lines.append("PAGE TEXT (truncated):\n" + self.text)
        return "\n".join(lines)


def fmt_element(e: dict) -> str:
    kind = e["tag"] + (f":{e['type']}" if e.get("type") else "") + (f"[{e['role']}]" if e.get("role") else "")
    p = [f"[{e['id']}]"]
    if e.get("inDialog"):
        p.append("(dialog)")
    p.append(kind)
    if e.get("text"):
        p.append(f'"{e["text"]}"')
    if e.get("label"):
        p.append(f'label="{e["label"]}"')
    if e.get("placeholder"):
        p.append(f'placeholder="{e["placeholder"]}"')
    if e.get("name") and not e.get("label"):
        p.append(f"name={e['name']}")
    if e.get("required"):
        p.append("*required")
    if "checked" in e:
        p.append("[x]" if e["checked"] else "[ ]")
    if e.get("password"):
        p.append("PASSWORD-FIELD" + (" (filled)" if e.get("filled") else ""))
    elif "value" in e:
        p.append(f'value="{e["value"]}"')
    if e.get("options"):
        p.append("options=" + " | ".join(e["options"]) + (f" (+{e['more']} more)" if e.get("more") else ""))
    if "files" in e:
        p.append(f"files={e['files']}" + (f" accept={e['accept']}" if e.get("accept") else "")
                 + (" (hidden file input)" if e.get("hidden") else ""))
    if e.get("expanded"):
        p.append("(expanded)")
    if e.get("href"):
        p.append(f"-> {e['href']}")
    if e.get("disabled"):
        p.append("(disabled)")
    if not e.get("inView"):
        p.append("(off-screen)")
    return " ".join(p)


class RateLimited(Exception):
    """A site asks to pause (HTTP 429). The bot waits and retries the vacancy itself."""

    def __init__(self, host: str, wait: float):
        super().__init__(f"{host} asks to pause (429), wait {int(wait)} s")
        self.host, self.wait = host, wait


class Browser:
    RATE_MIN_PAUSE = 60.0  # the first pause after a 429 if the site gave no Retry-After; then 2, 4… min
    def __init__(self, profile_dir: Path, headless: bool = False, channel: str = "", slow_mo: int = 100,
                 vision_marks: bool = True, host_gap: dict | None = None):
        self.profile_dir = profile_dir
        self.headless = headless
        self.channel = channel or None
        self.slow_mo = slow_mo
        self.vision_marks = vision_marks
        self.pw = None
        self.context = None
        self._pdf_browser = None
        self._headless_ctx = None
        self.page_listener = None  # async fn(page) — attaches new tabs to the job
        self.accept_confirms = False
        self.created_pages: set[Page] = set()  # tabs the bot opened itself (not pop-ups)
        self.fell_back_headless = False  # the window did not open (no display) — working without a window
        self.restarts = 0  # how many times the window was reopened after being closed
        self._stopping = False
        self._relaunch_lock = asyncio.Lock()
        # gentle mode for sites that limit the request rate (hirify answers 429):
        # at most one navigation per host_gap seconds, and after a 429 — a pause (Retry-After or 1→2→4… min)
        self.host_gap: dict[str, float] = {k.lower(): float(v) for k, v in (host_gap or {}).items() if v}
        self._host_next: dict[str, float] = {}
        self._host_block: dict[str, float] = {}
        self._host_backoff: dict[str, float] = {}
        self._host_last429: dict[str, float] = {}
        self.page_status: "weakref.WeakKeyDictionary[Page, int]" = weakref.WeakKeyDictionary()

    async def start_pw(self):
        """Only Playwright (for PDFs and background search), without the profile browser window."""
        if self.pw is None:
            self.pw = await async_playwright().start()

    async def start(self):
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        await self.start_pw()
        try:
            self.context = await self._launch(self.headless)
        except Exception as e:
            if self.headless or not any(x in str(e) for x in NO_DISPLAY):
                raise
            # no access to the display — use an invisible browser: the site logins in the profile are the same
            log.warning("No access to the display (%s) — starting the browser without a window (headless).", display_env() or "DISPLAY")
            self.headless = True
            self.fell_back_headless = True
            self.context = await self._launch(True)
        self.context.set_default_timeout(15000)
        if self.host_gap:
            hosts = "|".join(re.escape(h) for h in self.host_gap)
            await self.context.route(re.compile(rf"^https?://([^/]*\.)?({hosts})(:\d+)?(/|$)"), self._throttle_route)
        self.context.on("page", self._on_page)
        ctx = self.context
        self.context.on("close", lambda *_: self._on_context_closed(ctx))
        for p in self.context.pages:
            self._wire(p)

    def _on_context_closed(self, ctx):
        """The browser window was closed (or crashed). The profile with site logins is on disk — next time it is
        needed the bot simply opens the browser again."""
        if self._stopping or self.context is not ctx:
            return
        log.warning("The bot's browser window was closed — will reopen it when needed (site logins are kept)")
        self.context = None
        self.created_pages = set()

    @staticmethod
    def is_closed_error(e: BaseException) -> bool:
        s = str(e)
        return ("has been closed" in s or "Target closed" in s or "Browser closed" in s
                or "Connection closed" in s or type(e).__name__ == "TargetClosedError")

    async def ensure(self):
        """Makes sure the browser window is open: if it was closed, relaunch it with the same profile
        (cookies and site logins stay in the profile; the bot never stores or types passwords)."""
        if self.context is not None:
            return
        async with self._relaunch_lock:
            if self.context is not None:
                return
            last = None
            for attempt in range(8):
                try:
                    await self.start()
                    self.restarts += 1
                    log.info("The bot's browser reopened (attempt %d)", attempt + 1)
                    return
                except Exception as e:
                    last = e
                    msg = str(e)
                    if any(x in msg for x in ("ProcessSingleton", "SingletonLock", "already in use")):
                        await asyncio.sleep(1.5)  # the old browser process is still exiting
                        continue
                    if self.is_closed_error(e) or ("Playwright" in msg and "stopped" in msg):
                        try:  # Playwright itself died — start it again
                            await self.pw.stop()
                        except Exception:
                            pass
                        self.pw = self._pdf_browser = self._headless_ctx = None
                        await asyncio.sleep(1)
                        continue
                    raise
            raise RuntimeError(f"could not reopen the bot's browser: {last}")

    async def _launch(self, headless: bool):
        extra = {} if headless else display_env()
        return await self.pw.chromium.launch_persistent_context(
            str(self.profile_dir),
            headless=headless,
            channel=self.channel,
            slow_mo=self.slow_mo,
            viewport={"width": 1280, "height": 900},
            accept_downloads=True,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
            **({"env": {**os.environ, **extra}} if extra else {}),
        )

    async def stop(self):
        self._stopping = True
        for obj in (self.context, self._pdf_browser):
            try:
                if obj:
                    await obj.close()
            except Exception:
                pass
        if self.pw:
            try:
                await self.pw.stop()
            except Exception:
                pass
        # after stop() the browser can be started again with start()
        self.pw = self.context = self._pdf_browser = self._headless_ctx = None
        self.created_pages = set()
        self._stopping = False

    @property
    def running(self) -> bool:
        return self.context is not None

    def _wire(self, page: Page):
        page.on("dialog", lambda d: asyncio.ensure_future(self._on_dialog(d)))
        page.on("response", lambda r: self._on_response(page, r))

    # ---------- gentle mode: 429 "Too Many Requests" ----------
    async def _throttle_route(self, route):
        """Navigations to "gentle" sites — at most one per host_gap seconds (other requests are untouched)."""
        try:
            req = route.request
            if req.is_navigation_request() and req.frame.parent_frame is None:
                host = site_of(req.url)
                gap = self.host_gap.get(host, 0)
                now = time.monotonic()
                start = max(now, self._host_next.get(host, 0.0))
                self._host_next[host] = start + gap
                if start > now:
                    await asyncio.sleep(min(start - now, 25))  # not longer — the navigation would time out
        except Exception as e:
            log.debug("throttle: %s", e)
        try:
            await route.continue_()
        except Exception:
            pass

    def _on_response(self, page: Page, resp):
        try:
            main = resp.request.is_navigation_request() and resp.frame == page.main_frame
        except Exception:
            main = False
        status = resp.status
        if main:
            self.page_status[page] = status
        host = site_of(resp.url)
        if status == 429 and (main or host in self.host_gap):
            self.note_rate_limited(host, resp.headers.get("retry-after"))

    def note_rate_limited(self, host: str, retry_after=None):
        """A site answered 429: stay away for Retry-After seconds, without a hint — 1, 2, 4… min (up to 15)."""
        now = time.monotonic()
        if self._host_block.get(host, 0) > now + 5:
            return  # already pausing
        try:
            wait = float(retry_after)
        except (TypeError, ValueError):
            wait = 0.0
        # another 429 within 15 min of the previous one — twice as long a pause; long ago — from the minimum again
        recent = now - self._host_last429.get(host, -1e9) < 900
        backoff = min(max(self._host_backoff.get(host, 0.0) * 2 if recent else 0.0, self.RATE_MIN_PAUSE), 900.0)
        self._host_backoff[host] = backoff
        self._host_last429[host] = now
        wait = max(wait, backoff)
        self._host_block[host] = now + wait
        log.warning("%s answered 429 (too many requests) — pausing %d s", host, wait)

    def cooldown(self, host: str = "") -> float:
        """How many more seconds to wait before visiting the site (no host — the maximum over all sites)."""
        now = time.monotonic()
        if host:
            return max(0.0, self._host_block.get(site_of(host), 0.0) - now)
        return max([0.0] + [t - now for t in self._host_block.values()])

    async def looks_rate_limited(self, page: Page) -> bool:
        if self.page_status.get(page) == 429:
            return True
        try:
            if site_of(page.url) not in self.host_gap:
                return False
            title = (await page.title())[:200]
            body = (await page.inner_text("body", timeout=3000))[:600]
        except Exception:
            return False
        hit = re.search(r"\b429\b", title + " " + body) and re.search(
            r"too many requests|слишком много запросов|rate limit", title + " " + body, re.I)
        if hit:
            self.note_rate_limited(site_of(page.url))
        return bool(hit)

    async def check_page(self, page: Page):
        """Does the page show a 429? If the pause is over — reload; otherwise RateLimited (the bot waits itself
        without spending AI steps on "I'll wait another minute")."""
        if not await self.looks_rate_limited(page):
            return
        host = site_of(page.url)
        if self.cooldown(host) <= 0:
            try:
                await page.reload(wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(1.5)
            except Exception as e:
                log.info("reload after 429: %s", e)
            if not await self.looks_rate_limited(page):
                return
        raise RateLimited(host, max(self.cooldown(host), 30.0))

    async def _on_dialog(self, dialog):
        try:
            if dialog.type in ("alert", "beforeunload") or (dialog.type == "confirm" and self.accept_confirms):
                await dialog.accept()
            else:
                await dialog.dismiss()
        except Exception:
            pass

    def _on_page(self, page: Page):
        self._wire(page)
        if self.page_listener:
            asyncio.ensure_future(self.page_listener(page))

    async def new_page(self) -> Page:
        await self.ensure()
        try:
            page = await self.context.new_page()
        except Exception as e:
            if not self.is_closed_error(e):
                raise
            self.context = None  # closed just now — reopen and try again
            await self.ensure()
            page = await self.context.new_page()
        self.created_pages.add(page)
        return page

    async def _headless(self):
        if self._pdf_browser is not None and not self._pdf_browser.is_connected():
            self._pdf_browser = self._headless_ctx = None  # the background browser crashed — start a new one
        if self.pw is None:
            await self.start_pw()
        if self._pdf_browser is None:
            self._pdf_browser = await self.pw.chromium.launch(headless=True)
        return self._pdf_browser

    async def headless_context(self):
        """An invisible browser for search and checking pages (does not disturb the bot's window)."""
        if self._headless_ctx is None:
            b = await self._headless()
            ver = b.version.split(".")[0]
            self._headless_ctx = await b.new_context(
                user_agent=f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                           f"Chrome/{ver}.0.0.0 Safari/537.36",
                locale="en-US", viewport={"width": 1280, "height": 900},
            )
        return self._headless_ctx

    async def render_pdf(self, html: str, path: Path):
        page = await (await self._headless()).new_page()
        try:
            await page.set_content(html, wait_until="load")
            await page.pdf(path=str(path), format="A4", print_background=True, prefer_css_page_size=True)
        finally:
            await page.close()

    @staticmethod
    async def settle(page: Page):
        for state, t in (("domcontentloaded", 15000), ("networkidle", 3000)):
            try:
                await page.wait_for_load_state(state, timeout=t)
            except Exception:
                pass
        await asyncio.sleep(0.4)

    async def observe(self, page: Page, tabs: list[Page] | None = None, screenshot: bool = True) -> Observation:
        tabs = tabs or [page]
        tab_lines = []
        for i, t in enumerate(tabs):
            try:
                title = await t.title()
            except Exception:
                title = ""
            mark = " <- current" if t is page else ""
            tab_lines.append(f"  [{i}] {title[:60]} ({t.url[:100]}){mark}")
        obs = Observation(url=page.url, title=await page.title(), tabs=tab_lines)
        main = page.main_frame
        fi = 0
        for frame in page.frames:
            if frame.is_detached():
                continue
            is_main = frame is main
            if not is_main and (not frame.url or frame.url.startswith(("about:", "data:", "javascript:"))):
                continue
            prefix = "e" if is_main else f"f{fi}x"
            if not is_main:
                fi += 1
            try:
                res = await frame.evaluate(OBSERVE_JS, {"prefix": prefix, "maxEls": 180 if is_main else 80,
                                                        "textLimit": 6000 if is_main else 1500})
            except Exception as e:
                log.debug("frame %s: %s", frame.url, e)
                continue
            if not is_main and not res["items"]:
                continue
            for it in res["items"]:
                obs.elements[it["id"]] = it
                obs.frames[it["id"]] = frame
            obs.omitted += res.get("omitted", 0)
            if is_main:
                obs.text = res["text"]
                obs.dialog_text = res.get("dialogText", "")
                obs.scroll = f"y={res['scrollY']} of {res['scrollHeight']} (viewport {res['vh']})"
            else:
                obs.text += f"\n--- iframe {frame.url[:80]} ---\n{res['text']}"
        if screenshot:
            try:
                if self.vision_marks:
                    await main.evaluate(OVERLAY_ADD_JS)
                shot = await page.screenshot(type="jpeg", quality=55)
                obs.screenshot_b64 = base64.b64encode(shot).decode()
            except Exception as e:
                log.debug("screenshot: %s", e)
            finally:
                if self.vision_marks:
                    try:
                        await main.evaluate(OVERLAY_REMOVE_JS)
                    except Exception:
                        pass
        return obs

    @staticmethod
    def locator(obs: Observation, eid: str):
        frame = obs.frames.get(eid)
        if frame is None:
            return None
        return frame.locator(f'[data-aa-id="{eid}"]').first
