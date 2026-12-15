"""Lists the interface messages (t("…") calls) and checks the translation catalogs.

    python tools/i18n_check.py            # report missing / unused / broken entries for every locale
    python tools/i18n_check.py --missing ru   # print the missing msgids of one locale as JSON (to translate)
"""
from __future__ import annotations

import ast
import json
import string
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FUNCS = {"t", "tr"}


def msgids(paths=None) -> dict[str, str]:
    """{msgid: "file:line"} for every t("…")/tr("…") call with a literal (or a module-level constant) argument."""
    out: dict[str, str] = {}
    for p in paths or sorted((ROOT / "autoapply").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        consts = {n.targets[0].id: n.value.value for n in tree.body
                  if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                  and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCS
                    and node.args):
                continue
            a = node.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                out.setdefault(a.value, f"{p.relative_to(ROOT)}:{node.lineno}")
            elif isinstance(a, ast.Name) and a.id in consts:
                out.setdefault(consts[a.id], f"{p.relative_to(ROOT)}:{node.lineno}")
    return out


def fields(s: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(s) if f}


def main() -> int:
    ids = msgids()
    locales = sorted((ROOT / "autoapply" / "locales").glob("*.json"))
    if len(sys.argv) > 2 and sys.argv[1] == "--missing":
        cat = json.loads((ROOT / "autoapply" / "locales" / f"{sys.argv[2]}.json").read_text(encoding="utf-8"))
        print(json.dumps({k: "" for k in ids if k not in cat}, ensure_ascii=False, indent=1))
        return 0
    bad = 0
    for loc in locales:
        cat = json.loads(loc.read_text(encoding="utf-8"))
        missing = [k for k in ids if k not in cat]
        unused = [k for k in cat if k not in ids]
        broken = [k for k, v in cat.items() if k in ids and fields(k) != fields(v)]
        print(f"{loc.name}: {len(ids)} messages, missing {len(missing)}, unused {len(unused)}, "
              f"placeholder mismatch {len(broken)}")
        for k in missing[:50]:
            print("  missing:", ids[k], repr(k[:90]))
        for k in broken:
            print("  placeholders differ:", repr(k[:90]))
        bad += len(missing) + len(broken)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
