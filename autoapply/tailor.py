"""Tailoring the resume to the vacancy, the cover letter and the Telegram message."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .i18n import lang_name
from .i18n import t as tr
from .llm import LLM
from .resumes import Resume

TEMPLATES = Path(__file__).parent / "templates"
_env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))

LABELS = {
    "en": dict(summary="Summary", skills="Skills", experience="Experience", projects="Projects",
               education="Education", certifications="Certifications", languages="Languages"),
    "ru": dict(summary="О себе", skills="Навыки", experience="Опыт работы", projects="Проекты",
               education="Образование", certifications="Сертификаты", languages="Языки"),
    "uk": dict(summary="Про себе", skills="Навички", experience="Досвід роботи", projects="Проєкти",
               education="Освіта", certifications="Сертифікати", languages="Мови"),
    "ro": dict(summary="Despre mine", skills="Competențe", experience="Experiență", projects="Proiecte",
               education="Educație", certifications="Certificări", languages="Limbi"),
}


def render_resume_html(rdata: dict, language: str = "en") -> str:
    labels = LABELS.get((language or "en")[:2].lower(), LABELS["en"])
    return _env.get_template("resume.html").render(r=rdata, L=labels)

HONESTY = """STRICT HONESTY RULES (most important):
- Use ONLY facts present in the ORIGINAL RESUME, the CANDIDATE PROFILE and LEARNED ANSWERS. Never add employers,
  job titles, dates, degrees, certifications, technologies, metrics, numbers or achievements that are not there.
- You MAY: rewrite the headline and summary toward the vacancy; reorder sections, skills and bullets so the most
  relevant come first; rephrase a bullet with the vacancy's terminology only when it describes the SAME thing;
  shorten or drop irrelevant bullets and old details; regroup skills.
- Keep employers, titles and employment dates exactly as in the original. Prefer shortening old jobs to deleting them.
- If the vacancy asks for something the candidate lacks, do NOT pretend; just emphasise adjacent real experience."""

SYSTEM_FULL = f"""You tailor a candidate's resume and write application texts for a specific vacancy.
{HONESTY}

Resume: fits 1-2 A4 pages; same language as the original resume.
cover_letter: in the vacancy's language, 120-200 words, concrete (2-3 matching experiences/results from the resume),
  no clichés ("I am writing to express my interest", "passionate", "dynamic team"), no flattery; signed with the name.
tg_message: a short Telegram message to the recruiter in the vacancy's language: greeting; which vacancy;
  2-3 concrete lines why the candidate fits (stack, years, a real result); "CV attached"; polite closing.
  At most ~600 characters, plain text, no hashtags, at most one emoji.
changes: 1-3 short bullets IN {{LANG}} describing what you changed in the resume.

Return ONE JSON object:
{{"resume": {{
   "name": "", "headline": "", "contacts": ["email", "phone", "city", "links..."],
   "summary": "",
   "skills": [{{"group": "", "items": "comma separated"}}],
   "experience": [{{"title": "", "company": "", "location": "", "period": "", "bullets": [""]}}],
   "projects": [{{"name": "", "period": "", "description": "", "bullets": [""]}}],
   "education": [{{"degree": "", "school": "", "period": "", "details": ""}}],
   "certifications": [""],
   "languages": "",
   "extra_sections": [{{"heading": "", "items": [""]}}]
 }},
 "cover_letter": "", "tg_message": "", "email_subject": "", "changes": [""]}}"""

SYSTEM_LETTERS = f"""You write application texts for a specific vacancy based on the candidate's resume.
{HONESTY}

cover_letter: in the vacancy's language, 120-200 words, concrete (2-3 matching experiences/results from the resume),
  no clichés, no flattery; signed with the name.
tg_message: a short Telegram message to the recruiter in the vacancy's language: greeting; which vacancy;
  2-3 concrete lines why the candidate fits; "CV attached"; polite closing. At most ~600 characters, plain text.
Return ONE JSON object: {{"cover_letter": "", "tg_message": "", "email_subject": ""}}"""


def _context(resume: Resume, vacancy_text: str, profile_text: str, answers_text: str) -> str:
    return (
        f"ORIGINAL RESUME ({resume.name}):\n{resume.text[:16000]}\n\n"
        f"CANDIDATE PROFILE:\n{profile_text or '(none)'}\n\n"
        f"LEARNED ANSWERS:\n{answers_text or '(none)'}\n\n"
        f"VACANCY:\n{vacancy_text[:10000]}"
    )


def _digits(text: str) -> set[str]:
    return set(re.findall(r"\d+", text.replace(" ", "").replace(" ", "")))


def fact_warnings(original: str, data: dict) -> list[str]:
    """A simple check: does the tailored resume contain companies or numbers the original does not have?"""
    warn: list[str] = []
    norm = lambda s: re.sub(r"\s+", " ", (s or "").lower()).strip()  # noqa: E731
    orig = norm(original)
    for exp in data.get("experience", []) or []:
        comp = norm(exp.get("company"))
        if comp and comp not in orig and comp.split(" ")[0] not in orig:
            warn.append(tr("the company \"{company}\" is not in the original resume", company=exp.get("company")))
    orig_digits = _digits(original)
    texts = [data.get("summary", ""), data.get("headline", "")]
    for exp in data.get("experience", []) or []:
        texts += exp.get("bullets", []) or []
    for pr in data.get("projects", []) or []:
        texts += [pr.get("description", "")] + (pr.get("bullets", []) or [])
    new_nums = set()
    for t in texts:
        for tok in re.findall(r"\d[\d\s.,]*\s*(?:%|\+|k|K|x|×)?", t or ""):
            core = re.sub(r"\D", "", tok)
            if len(core) >= 2 or "%" in tok or "x" in tok.lower() or "×" in tok:
                if core and core not in orig_digits:
                    new_nums.add(tok.strip())
    if new_nums:
        warn.append(tr("numbers that are not in the original: {nums}", nums=", ".join(sorted(new_nums)[:8])))
    return warn


def output_name(cfg_name: str, profile: dict, resume: Resume, suffix: str = ".pdf") -> str:
    """The file name the employer sees. suffix — the extension (an untailored DOCX resume stays .docx)."""
    if cfg_name:
        stem = re.sub(r"\.(pdf|docx)$", "", cfg_name, flags=re.I)
    elif profile.get("full_name_latin") or profile.get("full_name"):
        name = profile.get("full_name_latin") or profile["full_name"]
        stem = re.sub(r"[^\w\-]+", "_", name, flags=re.U).strip("_") + "_CV"
    else:
        stem = resume.path.stem
    return stem + suffix


async def prepare_documents(
    llm: LLM,
    renderer,  # an object with async render_pdf(html, path)
    resume: Resume,
    vacancy_text: str,
    profile: dict,
    profile_text: str,
    answers_text: str,
    tailor: bool,
    out_dir: Path,
    file_name: str = "",
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = _context(resume, vacancy_text, profile_text, answers_text)
    suffix = ".pdf" if tailor else resume.path.suffix.lower()
    resume_path = out_dir / output_name(file_name, profile, resume, suffix)
    result: dict = {"tailored": False, "changes": [], "warnings": []}

    if tailor:
        data = await llm.json("smart", SYSTEM_FULL.replace("{LANG}", lang_name().upper()), ctx, max_tokens=8000)
        rdata = data.get("resume") or {}
        if not rdata.get("name"):
            rdata["name"] = profile.get("full_name", "")
        html = render_resume_html(rdata, resume.summary.get("language", "en"))
        await renderer.render_pdf(html, resume_path)
        result.update(tailored=True, changes=data.get("changes", []),
                      warnings=fact_warnings(resume.text + "\n" + profile_text + "\n" + answers_text, rdata),
                      resume_json=rdata)
    else:
        data = await llm.json("smart", SYSTEM_LETTERS, ctx, max_tokens=2500)
        shutil.copyfile(resume.path, resume_path)

    cover = (data.get("cover_letter") or "").strip()
    cover_path = out_dir / "Cover_Letter.pdf"
    if cover:
        html = _env.get_template("letter.html").render(text=cover, name=profile.get("full_name", ""))
        await renderer.render_pdf(html, cover_path)
    result.update(
        resume_path=str(resume_path),
        cover_letter=cover,
        cover_letter_path=str(cover_path) if cover else "",
        tg_message=(data.get("tg_message") or "").strip(),
        email_subject=(data.get("email_subject") or "").strip(),
    )
    return result
