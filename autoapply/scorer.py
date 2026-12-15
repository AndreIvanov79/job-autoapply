"""Scoring how well a vacancy fits the candidate and choosing the resume."""
from __future__ import annotations

import re

from .i18n import lang_name
from .llm import LLM

SYSTEM = """You are a career assistant that evaluates job vacancies for ONE specific candidate.
Decide how well the vacancy fits the candidate and which of the candidate's resumes fits best.

Scoring rubric (0-100):
- 90-100: near-perfect — core stack/skills, seniority, format and location all fit.
- 70-89: good — most must-haves are present, only minor gaps.
- 50-69: partial — notable gaps or unclear fit.
- 0-49: poor — different role/stack, seniority off by 2+ levels, or a hard blocker.
Hard blockers (score below 40): location/work-permit/citizenship requirements the candidate does not meet
according to the profile, onsite/relocation the candidate does not accept, a required language the candidate
lacks, salary clearly below the candidate's stated minimum, anything listed in the candidate's "avoid" notes.
Onsite/hybrid in another city or country than the candidate's location means relocation. If the profile accepts
relocation (even "depending on conditions"), it is NOT a blocker: add "relocation needed: <city, country>" to gaps.
EU citizenship in the profile means EU/EEA work-permit requirements are met.
Scam signs → score 0 and add a red flag: upfront payment or paid "training", "send passport/card details" before an
interview, crypto/investment schemes, reshipping or "task-based" earnings, MLM, vague unusually high pay for simple
work, a "recruiter" reachable only via an anonymous Telegram/WhatsApp account with no real company behind it.

Return ONE JSON object:
{
  "title": "vacancy title",
  "company": "company name or empty string if hidden",
  "score": 0-100,
  "resume": "exact file name of the best-fitting resume from the list",
  "tailor": true/false,   // true if tailoring the chosen resume (reordering, emphasis, summary) would clearly help
  "reasons": "1-2 sentences IN {LANG} on why this score",
  "gaps": ["IN {LANG}: requirements the candidate does not clearly meet"],
  "red_flags": ["IN {LANG}"],
  "apply_url": "the best link to start applying: the vacancy page (e.g. hirify.me/jobs/...) or the original posting; empty if none",
  "contact": "a Telegram @username or email of the recruiter if present in the text, else empty",
  "language": "language of the vacancy text: ru|en|uk|...",
  "excluded": ""   // a short reason IN {LANG} if a HARD EXCLUSION below applies, else empty
}
Choose the resume whose language matches the vacancy language when such a resume exists.
All free-text fields above that say IN {LANG} must be written in {LANG}."""

LINK_IGNORE = re.compile(r"(t\.me/hirifyme_bot|/settings|/filters|unsubscribe|/plus\b|utm_source=bot_menu)", re.I)


def build_user_prompt(vacancy_text: str, urls: list[str], catalog: str, profile_text: str, page_text: str = "") -> str:
    links = "\n".join(f"{i + 1}. {u}" for i, u in enumerate(u for u in urls if not LINK_IGNORE.search(u)))
    parts = [
        "CANDIDATE PROFILE AND PREFERENCES:\n" + (profile_text or "(not provided)"),
        "CANDIDATE RESUMES:\n" + catalog,
        "VACANCY (notification text):\n" + vacancy_text[:6000],
        "LINKS IN THE NOTIFICATION:\n" + (links or "(none)"),
    ]
    if page_text:
        parts.append("FULL TEXT OF THE VACANCY PAGE:\n" + page_text[:9000])
    return "\n\n".join(parts)


async def score_vacancy(llm: LLM, vacancy_text: str, urls: list[str], catalog: str, profile_text: str,
                        page_text: str = "", rules: str = "") -> dict:
    user = build_user_prompt(vacancy_text, urls, catalog, profile_text, page_text)
    system = SYSTEM.replace("{LANG}", lang_name().upper())
    verdict = await llm.json("fast", system + ("\n\n" + rules if rules else ""), user, max_tokens=1500)
    try:
        verdict["score"] = max(0, min(100, int(verdict.get("score", 0))))
    except (TypeError, ValueError):
        verdict["score"] = 0
    excluded = verdict.get("excluded")
    verdict["excluded"] = excluded.strip() if isinstance(excluded, str) and rules else ""
    if verdict["excluded"]:
        verdict["score"] = 0
    if not verdict.get("apply_url"):
        good = [u for u in urls if not LINK_IGNORE.search(u)]
        verdict["apply_url"] = good[0] if good else ""
    return verdict


def dedupe_key(verdict: dict, urls: list[str]) -> str:
    title = re.sub(r"\W+", " ", (verdict.get("title") or "").lower()).strip()
    company = re.sub(r"\W+", " ", (verdict.get("company") or "").lower()).strip()
    if company and "hidden" not in company and "скрыт" not in company:
        return f"{title}|{company}"
    url = verdict.get("apply_url") or (urls[0] if urls else "")
    return f"{title}|{url}" if title else ""
