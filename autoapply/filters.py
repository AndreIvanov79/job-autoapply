"""Vacancies that are never offered (skipped silently), configured in config.yaml → matching:
- exclude_stacks: the main stack is e.g. PHP or Go;
- js_only_requires: JavaScript/TypeScript-only roles (Node.js, React, Angular, Vue…) without e.g. Java or Python;
- exclude_industries: gaming (game dev, iGaming, casino, betting) and crypto (blockchain, Web3, DeFi, NFT).

Two layers: a quick check of the title and the "Skills: …" tags of the notification (no AI) and rules for the model
that scores the vacancy (it sees the full text and knows what is required and what is "nice to have").
"""
from __future__ import annotations

import re

from .i18n import lang_name, t

STACK_TAGS = {
    "php": {"php", "laravel", "symfony", "yii", "yii2", "wordpress", "drupal", "magento", "codeigniter", "zend",
            "bitrix", "битрикс", "1с-битрикс"},
    "go": {"go", "golang"},
}
STACK_TITLE = {
    "php": re.compile(r"(?<![\w-])(php|laravel|symfony|wordpress|drupal|magento|bitrix|битрикс)(?![\w-])", re.I),
    "go": re.compile(r"(?<![\w./-])(golang|go)(?![\w'’/-])", re.I),
}
STACK_NAMES = {"php": "PHP", "go": "Go"}

JS_TECH = {"javascript", "js", "typescript", "ts", "node", "node.js", "nodejs", "react", "react.js", "reactjs",
           "react native", "angular", "angularjs", "vue", "vue.js", "vuejs", "next.js", "nextjs", "nest.js",
           "nestjs", "nuxt", "nuxt.js", "svelte", "express", "express.js", "ember", "jquery", "redux", "remix",
           "deno", "bun", "electron", "rxjs", "ngrx", "vite", "webpack"}
LANG_FAMILY = {
    "java": {"java", "spring", "spring boot", "springboot", "kotlin", "j2ee", "java ee", "jvm", "hibernate", "quarkus",
             "micronaut"},
    "python": {"python", "django", "flask", "fastapi", "pandas", "pytorch", "tensorflow", "numpy", "celery",
               "airflow", "pyspark", "langchain"},
}
LANG_TITLE = {
    "java": re.compile(r"(?<![\w-])(java|kotlin|spring)(?![\w-]*script)", re.I),
    "python": re.compile(r"(?<![\w-])(python|django|fastapi|flask)(?![\w-])", re.I),
}

INDUSTRY_RE = {
    "gaming": re.compile(
        r"(?<![\w-])(game\s*dev\w*|gamedev|games?|gaming|igaming|i-gaming|casino|gambling|betting|sportsbook|"
        r"unity|unreal(\s+engine)?|esports?|геймдев|гейм\w*|игр(а|ы|у|ой|ам|ами|ах|овой|овая|овые|овых|ового|ов)?|"
        r"казино|гемблинг|беттинг|букмекер\w*)(?![\w-])", re.I),
    "crypto": re.compile(
        r"(?<![\w-])(crypto\w*|blockchain|web3|web\s*3\.0|defi|nft|bitcoin|ethereum|solana|solidity|"
        r"tokenomics|stablecoins?|крипт\w*|блокчейн\w*)(?![\w-])", re.I),
}
INDUSTRY_NAMES = {"gaming": "gaming", "crypto": "crypto"}
QA_TITLE = re.compile(r"(?<![\w-])(qa|sdet|aqa|test(ing|er|ers)?|quality|тестиров\w*|автотест\w*)(?![\w-])", re.I)
# "game" in these phrases is not about games
NOT_GAMING = re.compile(r"(game[\s-]?changer|game[\s-]?plan|gamification|go[\s-]to[\s-]market)", re.I)


def _rules(cfg) -> tuple[list[str], list[str], list[str]]:
    m = cfg.get("matching", {}) or {}
    stacks = [s.lower() for s in (m.get("exclude_stacks") or []) if s]
    js_need = [s.lower() for s in (m.get("js_only_requires") or []) if s]
    industries = [s.lower() for s in (m.get("exclude_industries") or []) if s]
    return stacks, js_need, industries


def _js_rule_for_qa(cfg) -> bool:
    return bool((cfg.get("matching", {}) or {}).get("js_only_applies_to_qa", False))


def skill_tags(text: str) -> set[str]:
    """Tags from a "Skills: python, react, …" line (hirify notifications)."""
    m = re.search(r"(?im)^\s*(навыки|skills)\s*:\s*(.+)$", text or "")
    if not m:
        return set()
    return {t.strip().lower() for t in m.group(2).split(",") if t.strip()}


def _head(text: str) -> str:
    """Title and header of the notification (first lines) — without the "nice to have" part of the description."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[:4])


def quick_exclude(text: str, cfg) -> str:
    """Quick check without AI. → a human-readable reason or an empty string."""
    stacks, js_need, industries = _rules(cfg)
    tags = skill_tags(text)
    head = _head(text)
    title = head.splitlines()[0] if head else ""
    if title.startswith("http"):  # a link instead of a title says nothing about the stack
        title = ""
    langs = {name for name, fam in LANG_FAMILY.items() if tags & fam or LANG_TITLE[name].search(title)}
    is_qa = bool(QA_TITLE.search(title))

    for st in stacks:
        if st not in STACK_TAGS or is_qa:  # the product stack does not matter for QA — the model decides from the text
            continue
        in_title = bool(STACK_TITLE[st].search(title))
        in_tags = bool(tags & STACK_TAGS[st])
        # PHP/Go without Java/Python next to it is the main stack; "Go/Java", "PHP/Python" — the model decides
        if (in_title or in_tags) and not langs:
            return t("stack {name}", name=STACK_NAMES.get(st, st))

    if js_need and tags & JS_TECH and not (langs & set(js_need)) and (not is_qa or _js_rule_for_qa(cfg)):
        return t("JavaScript/TypeScript-only stack, without {langs}", langs=t(" or ").join(n.capitalize() for n in js_need))

    probe = NOT_GAMING.sub(" ", head + "\n" + ", ".join(sorted(tags)))
    for ind in industries:
        rx = INDUSTRY_RE.get(ind)
        if rx and rx.search(probe):
            return t("industry {name}", name=INDUSTRY_NAMES.get(ind, ind))
    return ""


def scorer_rules(cfg) -> str:
    """The same rules in words — for the model that scores the vacancy by its full text."""
    stacks, js_need, industries = _rules(cfg)
    rules = []
    if stacks:
        names = ", ".join(STACK_NAMES.get(s, s.upper()) + (" (Golang)" if s == "go" else "") for s in stacks)
        rules.append(f"the role's main or required programming language/stack is {names} "
                     f"(a mention as optional/nice-to-have next to Java or Python is fine; for QA roles only if the "
                     f"tests themselves must be written in it)")
    if js_need:
        rules.append("the role is JavaScript/TypeScript-only (Node.js, React, Angular, Vue, Next.js, NestJS or other "
                     "JS frameworks) without " + " or ".join(n.capitalize() for n in js_need)
                     + " as a required/main language"
                     + (" — this includes test-automation roles written only in JS/TS; manual QA roles are not "
                        "affected" if _js_rule_for_qa(cfg) else
                        " — this applies to developer roles only; QA / test-automation roles are not affected"))
    names = {"gaming": "gaming (game development, game studios, iGaming, gambling, casino, betting)",
             "crypto": "crypto (cryptocurrency, blockchain, Web3, DeFi, NFT, crypto exchanges)"}
    if industries:
        rules.append("the employer's product or industry is " + " or ".join(names.get(i, i) for i in industries))
    if not rules:
        return ""
    return (f"HARD EXCLUSIONS set by the candidate — if ANY applies, set score to 0 and put a short reason in "
            f"{lang_name()} into \"excluded\" (e.g. \"stack PHP\", \"industry crypto\"); otherwise \"excluded\" "
            f"is an empty string:\n"
            + "\n".join(f"- {r}" for r in rules))
