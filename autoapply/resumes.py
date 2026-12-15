"""The resume library: a file or a folder (any depth), a cache of texts and short summaries.

CV_PATH may point to:
  • one resume file (PDF/DOCX/TXT/MD);
  • a folder — it is walked recursively. A handy layout: every resume in its own subfolder
      CV/
        AI-engineer/        Jane_Doe_CV.pdf  (+ a .docx of the same resume is fine)
        Java-backend/       Jane_Doe_CV.pdf
        Python-DE/          Jane_Doe_Lebenslauf.pdf
    The subfolder name also tells the model which vacancies the resume is for.
Files with the same name and different extensions in one folder are one resume (the PDF is sent);
copies like "CV__.pdf", "CV (1).pdf" too (the newest one is taken).
Cover letters, certificates, diplomas, photos etc. are filtered out.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader

from .llm import LLM
from .i18n import t as tr

log = logging.getLogger("resumes")

SUMMARY_PROMPT = """You summarize a candidate's document for a job-matching system.
Return JSON: {"is_resume": true/false (false if this is NOT a CV/resume, e.g. a cover letter, certificate, diploma,
reference letter, portfolio description), "language": "ru|en|...", "role": "main role/title",
"seniority": "junior|middle|senior|lead|...", "years": <total years of experience or null>,
"key_skills": ["up to 25 skills/technologies"], "domains": ["industries/domains"],
"summary": "2-3 sentences in English about strengths and focus"}.
Use only facts present in the document."""

# priority of the file that is sent to the employer
PRIORITY = {".pdf": 0, ".docx": 1, ".md": 2, ".txt": 3}
NOT_CV_NAME = re.compile(
    r"(cover|letter|сопровод|мотивац|motivation|certif|сертиф|diplom|диплом|photo|фото|avatar|"
    r"reference|рекомендац|transcript|приложение|invoice|счет|счёт)", re.I)
CV_NAME = re.compile(r"(cv|resume|résumé|резюме|curriculum)", re.I)
SKIP_DIRS = {"__pycache__", "node_modules", ".git", "tailored", "data", ".venv", "venv"}
MAX_DEPTH = 6


@dataclass
class Resume:
    path: Path            # the file that is sent (the PDF if there is one)
    key: str              # unique id: the path relative to CV_PATH, e.g. "AI-engineer/Jane_CV.pdf"
    text: str
    summary: dict
    folder: str = ""      # the subfolder relative to CV_PATH
    variants: list[str] = field(default_factory=list)  # other formats of the same resume

    @property
    def name(self) -> str:
        return self.key

    @property
    def filename(self) -> str:
        return self.path.name

    def catalog_entry(self) -> str:
        s = self.summary
        return (
            f"- file: {self.key}\n"
            + (f"  folder: {self.folder}\n" if self.folder else "")
            + f"  language: {s.get('language')}; role: {s.get('role')}; "
            f"seniority: {s.get('seniority')}; years: {s.get('years')}\n"
            f"  skills: {', '.join(s.get('key_skills', [])[:25])}\n"
            f"  domains: {', '.join(s.get('domains', []))}\n  summary: {s.get('summary', '')}"
        )


def docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        parts = [n for n in z.namelist()
                 if re.fullmatch(r"word/(document|header\d*|footer\d*)\.xml", n)]
        parts.sort(key=lambda n: (not n.endswith("document.xml"), n))
        xml = "\n".join(z.read(n).decode("utf-8", "ignore") for n in parts)
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
    text = html.unescape(re.sub(r"<[^>]+>", "", xml))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def extract_text(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".pdf":
        reader = PdfReader(str(path))
        return "\n".join((p.extract_text() or "") for p in reader.pages).strip()
    if suf == ".docx":
        return docx_text(path)
    return path.read_text(encoding="utf-8", errors="ignore").strip()


@dataclass
class _Group:
    folder: str
    files: list[Path]


def discover(root: Path, skip: set[Path] | None = None) -> tuple[list[_Group], list[str]]:
    """Finds resume candidates. → groups (one resume in several formats) and warnings."""
    warnings: list[str] = []
    skip = {p.resolve() for p in (skip or set())}
    if root.is_file():
        return [_Group("", [root])], warnings
    groups: dict[tuple[str, str], list[Path]] = {}
    root_depth = len(root.resolve().parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        d = Path(dirpath)
        depth = len(d.resolve().parts) - root_depth
        dirnames[:] = sorted(n for n in dirnames if not n.startswith(".") and n not in SKIP_DIRS
                             and (d / n).resolve() not in skip and depth < MAX_DEPTH)
        rel_dir = d.relative_to(root).as_posix() if d != root else ""
        for fn in sorted(filenames):
            p = d / fn
            suf = p.suffix.lower()
            if fn.startswith((".", "~$")):
                continue
            if suf in (".doc", ".odt", ".rtf", ".pages"):
                warnings.append(tr("{file}: cannot read the {fmt} format — save this resume as PDF or DOCX",
                                   file=f"{(rel_dir + '/' if rel_dir else '')}{fn}", fmt=suf))
                continue
            if suf not in PRIORITY:
                continue
            if NOT_CV_NAME.search(p.stem) and not CV_NAME.search(p.stem):
                continue
            groups.setdefault((rel_dir, base_stem(p.stem)), []).append(p)
    # within a group: the best format (PDF) first, among equal formats — the newest file
    out = [_Group(folder, sorted(files, key=lambda f: (PRIORITY[f.suffix.lower()], -f.stat().st_mtime)))
           for (folder, _), files in sorted(groups.items())]
    return out, warnings


def base_stem(stem: str) -> str:
    """"CV", "CV__", "CV (1)", "CV - copy" → one resume (copies and repeated downloads)."""
    s = stem.lower().strip()
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"\s*\(\d+\)$", "", s)
        s = re.sub(r"[\s_\-]*(copy|копия)(\s*\d+)?$", "", s)
        s = re.sub(r"[\s_\-.]+$", "", s)
    return s or stem.lower()


class ResumeLibrary:
    def __init__(self, path: Path, cache_file: Path, llm: LLM, skip: set[Path] | None = None):
        self.root = path
        self.cache_file = cache_file
        self.llm = llm
        self.skip = skip or set()
        self.items: dict[str, Resume] = {}
        self.excluded: list[str] = []

    @property
    def folder(self) -> Path:  # backward compatibility
        return self.root

    async def load(self) -> list[str]:
        """→ a list of warnings."""
        if not str(self.root) or not self.root.exists():
            raise FileNotFoundError(
                tr("No resumes found: {root}. Set the path to a file or folder in .env: CV_PATH=/path/to/CV",
                   root=self.root))
        groups, warnings = discover(self.root, self.skip)
        cache = {}
        if self.cache_file.exists():
            try:
                cache = json.loads(self.cache_file.read_text(encoding="utf-8"))
            except Exception:
                cache = {}
        sem = asyncio.Semaphore(4)
        seen: dict[str, str] = {}

        async def analyze(g: _Group):
            send = g.files[0]
            key = send.relative_to(self.root).as_posix() if self.root.is_dir() else send.name
            # the text comes from the first format that has it (a PDF may be a scan, then the DOCX)
            text, src = "", send
            for f in g.files:
                try:
                    t = extract_text(f)
                except Exception as e:
                    warnings.append(tr("{key}: cannot be read ({kind})", key=key, kind=type(e).__name__))
                    continue
                if len(t) >= 200:
                    text, src = t, f
                    break
                text = text or t
            if len(text) < 200:
                warnings.append(tr("{key}: almost no text (a scan?) — save a PDF with a text layer", key=key))
                if not text:
                    return None
            digest = hashlib.sha1(src.read_bytes()).hexdigest()
            if digest in seen:
                log.info("%s is a copy of %s, skipping", key, seen[digest])
                return None
            seen[digest] = key
            cached = cache.get(digest)
            if cached:
                summary = cached["summary"]
            else:
                async with sem:
                    summary = await self.llm.json("fast", SUMMARY_PROMPT, text[:15000], max_tokens=1200)
                cache[digest] = {"text": text, "summary": summary, "file": key}
                log.info("resume analysed: %s", key)
            if summary.get("is_resume") is False:
                self.excluded.append(key)
                return None
            return Resume(path=send, key=key, text=text, summary=summary, folder=g.folder,
                          variants=[f.name for f in g.files[1:]])

        results = await asyncio.gather(*(analyze(g) for g in groups))
        items = {r.key: r for r in results if r}
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        if self.excluded:
            warnings.append(tr("not resumes, skipped: {files}", files=", ".join(self.excluded)))
        if not items:
            raise RuntimeError(tr("No resumes (PDF/DOCX/TXT/MD) found in {root}", root=self.root))
        self.items = items
        return warnings

    def get(self, name: str | None) -> Resume:
        if name:
            if name in self.items:
                return self.items[name]
            low = name.strip().strip("/").lower()
            for k, v in self.items.items():
                if k.lower() == low:
                    return v
            for k, v in self.items.items():  # the model may have written only the file or folder name
                if low in k.lower() or k.lower() in low or (v.folder and v.folder.lower() in low):
                    return v
        return next(iter(self.items.values()))

    def catalog(self) -> str:
        return "\n".join(r.catalog_entry() for r in self.items.values())
