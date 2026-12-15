"""The vacancy page on hirify.me: the "Contacts" button → "Links to apply".

Statuses: ok — contacts received; login — hirify asks to log in; locked — contacts are available only with a paid
hirify Plus subscription (the bot respects that and does not try to get around it); scam — hirify warns that the
source channel of the vacancy has scammers (the bot never opens such contacts); none — nothing found.
"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

from playwright.async_api import Page

from .contacts import has_contacts, parse_contacts

log = logging.getLogger("hirify")

BUTTON_RE = re.compile(r"^\s*(показать\s+контакты|контакты|show\s+contacts|contacts)\b", re.I)
LINKS_RE = re.compile(r"(ссылки\s+для\s+отклика|links?\s+(to|for)\s+appl|apply\s+links|контакты\s+для\s+отклика)", re.I)
PLUS_RE = re.compile(r"(нужен\s+plus|купить\s+plus|plus\s+(is\s+)?required|buy\s+plus|get\s+plus|только\s+(в|с|по)\s+(подписк|plus))", re.I)
LOGIN_RE = re.compile(r"(create\s+an\s+account|log\s*in|sign\s*(in|up)|войдите|войти|авторизу|зарегистр|создайте\s+аккаунт)", re.I)
# hirify's notice "Do not log in with your accounts… at the employer's request" is NOT a request to log in to hirify
SAFETY_RE = re.compile(r"(?im)^.*\b(do\s+not|don'?t|never|не)\s+(log\s*in|sign\s*in|входите|авторизуйтесь|send|share|"
                       r"отправляйте|сообщайте)\b.*$")
# hirify's window "Scammers appear in this Telegram channel … Got it, show contacts": the vacancy comes from a
# channel with scammers. The bot never opens such contacts and does not apply.
SCAM_RE = re.compile(r"(scammers?\s+(appear|are\s+(found|present|active))|got\s+it,?\s*show\s+contacts|"
                     r"мошенник\w*\s+(появляются|встречаются|есть|замечены)|в\s+этом\s+канале\s+(встречаются|есть)\s+мошенн|"
                     r"понятно,?\s*показать\s+контакты)", re.I)
PLUS_ONLY = "page: contacts / apply links only with hirify Plus"
SOURCE_RE = re.compile(r"(?:source\s+channel|канал[-\s]источник)\s*:\s*(.+)", re.I)


ORIGINAL_RE = re.compile(r"^\s*(Оригинал|Original|Оригинальный текст)\s*$", re.I)


async def show_original(page) -> bool:
    """By default hirify shows a summary written by its AI; switch to "Original" to get the posting's own text
    (better for scoring and for the cover letter). → True if switched."""
    try:
        cand = page.locator("button, [role=tab], [role=button], a, label, span, div").filter(has_text=ORIGINAL_RE)
        for i in range(min(await cand.count(), 8)):
            el = cand.nth(i)
            if not await el.is_visible():
                continue
            txt = (await el.inner_text(timeout=2000)).strip()
            if not ORIGINAL_RE.match(txt):
                continue
            before = len(await page.inner_text("body"))
            await el.click(timeout=4000)
            await asyncio.sleep(1.5)
            after = len(await page.inner_text("body"))
            log.info("switched to the original vacancy text (%d → %d chars)", before, after)
            return True
    except Exception as e:
        log.info("could not switch to \"Original\": %s", str(e).splitlines()[0][:150])
    return False


def asks_login(text: str) -> bool:
    return bool(LOGIN_RE.search(SAFETY_RE.sub("", text or "")))

# Text and links of all open dialogs (hirify uses Radix: role=dialog, data-state=open)
DIALOG_JS = r"""
() => {
  const clean = s => (s || '').replace(/[ \t]+/g, ' ').replace(/\n\s*\n+/g, '\n').trim();
  const vis = el => { const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const dlgs = [...document.querySelectorAll('[role=dialog],dialog[open],[aria-modal=true]')].filter(vis);
  return {
    text: dlgs.map(d => clean(d.innerText)).join('\n---\n').slice(0, 4000),
    links: dlgs.flatMap(d => [...d.querySelectorAll('a[href]')].map(a => a.href)),
  };
}
"""


async def reveal_on_page(page: Page) -> dict:
    """→ {"status": ok|login|locked|scam|none, "contacts": {...}, "raw": text} (statuses: see the module doc)."""
    result = {"status": "none", "contacts": {"tg": [], "emails": [], "urls": []}, "raw": ""}
    try:
        before = set(await page.eval_on_selector_all("a[href]", "els => els.map(a => a.href)"))
        plus_before = len(PLUS_RE.findall(await page.inner_text("body")))
        buttons = page.locator("button, a, [role=button]").filter(has_text=re.compile(r"контакт|contact", re.I))
        target = None
        for i in range(await buttons.count()):
            b = buttons.nth(i)
            try:
                if await b.is_visible() and BUTTON_RE.search(await b.inner_text()):
                    target = b
                    break
            except Exception:
                continue
        if target is None:
            body = await page.inner_text("body")
            if PLUS_RE.search(body):
                result.update(status="locked", raw=PLUS_ONLY)
            return result
        await target.scroll_into_view_if_needed(timeout=4000)
        await target.click(timeout=6000)
        info = {"text": "", "links": []}
        for _ in range(16):
            await asyncio.sleep(0.5)
            info = await page.evaluate(DIALOG_JS)
            if (LINKS_RE.search(info["text"]) or PLUS_RE.search(info["text"]) or SCAM_RE.search(info["text"])
                    or asks_login(info["text"])):
                break
        if SCAM_RE.search(info["text"]):
            src = SOURCE_RE.search(info["text"])
            result.update(status="scam", raw=info["text"][:2000], source=(src.group(1).strip()[:120] if src else ""))
            try:
                await page.keyboard.press("Escape")  # never press "Got it, show contacts"
            except Exception:
                pass
            log.info("hirify: scam warning for the source channel%s — skipping",
                     f" ({result['source']})" if result.get("source") else "")
            return result
        after = await page.eval_on_selector_all("a[href]", "els => els.map(a => a.href)")
        new_links = [u for u in after if u not in before]
        own_host = urlparse(page.url).hostname or ""
        links = [u for u in dict.fromkeys(info["links"] + new_links) if (urlparse(u).hostname or "") != own_host]
        text = info["text"]
        result["raw"] = text[:2000]
        contacts = parse_contacts(text, links)
        found = has_contacts(contacts) or bool(contacts.get("posts"))
        if LINKS_RE.search(text) and found:
            result.update(status="ok", contacts=contacts)
        elif PLUS_RE.search(text):
            result["status"] = "locked"
        elif found:
            result.update(status="ok", contacts=contacts)
        elif asks_login(text):
            result["status"] = "login"
        else:
            # the "Plus required" box is sometimes not a dialog but a block on the page — compare with the page before
            body = await page.inner_text("body")
            if len(PLUS_RE.findall(body)) > plus_before:
                result.update(status="locked", raw=(text or PLUS_ONLY)[:2000])
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
    except Exception as e:
        log.warning("hirify contacts: %s", e)
        result["raw"] = f"error: {e}"
    log.info("hirify contacts: %s %s", result["status"], {k: v for k, v in result["contacts"].items() if v})
    return result
