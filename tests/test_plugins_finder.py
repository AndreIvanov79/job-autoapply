import asyncio
import textwrap
from types import SimpleNamespace

from autoapply import ats, plugins
from autoapply.finder import SourceFinder, clean_vacancy_text, full_text_queries, report_text


PLUGIN = textwrap.dedent('''
    PLUGIN_NAME = "demo"

    async def demo_search(finder, query):
        return [{"title": "Python Developer at Acme", "url": "https://jobs.lever.co/acme/1", "snippet": query}]

    def register(hooks, cfg):
        hooks.search_providers["demo"] = demo_search
        hooks.search_when_paywalled = True
''')


def test_plugin_loading(tmp_path, monkeypatch, cfg):
    d = tmp_path / "demo"
    d.mkdir()
    (d / "__init__.py").write_text(PLUGIN)
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "__init__.py").write_text("raise RuntimeError('nope')")
    monkeypatch.setenv("AUTOAPPLY_PLUGINS", f"{d},{tmp_path / 'broken'}")
    monkeypatch.setattr(plugins, "PLUGIN_DIRS", ())
    hooks = plugins.load(cfg, force=True)
    assert hooks.names == ["demo"] and "demo" in hooks.search_providers and hooks.search_when_paywalled
    assert hooks.errors and "broken" in hooks.errors[0]


def test_plugins_off(cfg):
    hooks = plugins.load(cfg, force=True)
    assert hooks.names == [] and not hooks.search_providers


def test_full_text_queries():
    text = ("Senior Python Engineer\nWe build Acme Ledger, a real-time payments platform used by 300 banks in Europe.\n"
            "Requirements: Python 3.12, FastAPI, PostgreSQL and five years of backend experience in fintech.\n"
            "Show contacts\nhirify Plus")
    qs = full_text_queries(text, 4)
    assert qs and all(q.startswith('"') and q.endswith('"') for q in qs)
    assert any("Acme Ledger" in q for q in qs)
    assert "hirify" not in clean_vacancy_text(text).lower()


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def json(self, tier, system, user, **kw):
        self.calls.append(system[:30])
        if "matching search results" in system:
            return {"company": "Acme", "candidates": [{"index": 0, "confidence": 0.9}]}
        return {"same_vacancy": True, "open": True, "confidence": 0.9, "company": "Acme", "reason": "same"}


def test_finder_uses_plugin_provider_and_verifies(cfg, monkeypatch):
    hooks = plugins.Hooks()

    async def demo(finder, query):
        return [{"title": "Python Developer at Acme", "url": "https://jobs.lever.co/acme/1", "snippet": ""}]

    hooks.search_providers["demo"] = demo
    f = SourceFinder(FakeLLM(), SimpleNamespace(), cfg, hooks)

    async def page_text(url):
        return url, "Python developer at Acme, apply here"

    f.page_text = page_text
    text = "Python Developer\n" + "We are building a distributed ledger for payments across many European banks today."
    found = asyncio.run(f.find(text, title="Python Developer"))
    assert found and found["url"] == "https://jobs.lever.co/acme/1" and found["company"] == "Acme"
    assert "Acme" in report_text(f.last_report)


def test_finder_without_providers_only_checks_ats(cfg, monkeypatch):
    seen = {}

    async def lookup(company, title, **kw):
        seen["q"] = (company, title)
        return []

    monkeypatch.setattr(ats, "lookup", lookup)
    f = SourceFinder(FakeLLM(), SimpleNamespace(), cfg, plugins.Hooks())
    assert f.providers() == []
    assert asyncio.run(f.find("text", title="QA Engineer", company="Acme Inc.")) is None
    assert seen["q"] == ("Acme Inc.", "QA Engineer")
    assert "BRAVE_API_KEY" in f.last_report.get("note", "")


def test_builtin_providers_follow_keys(cfg, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "b")
    monkeypatch.setenv("TAVILY_API_KEY", "t")
    assert SourceFinder(FakeLLM(), None, cfg, plugins.Hooks()).providers() == ["brave", "tavily"]


def test_search_model_optional(cfg, make_cfg):
    f = SourceFinder(FakeLLM(), None, cfg, plugins.Hooks())
    assert f.search_model is None and f.search_model_warning == "" and not f.has_model
    half = make_cfg(env={"SEARCH_LLM_MODEL": "perplexity/sonar"})
    f = SourceFinder(FakeLLM(), None, half, plugins.Hooks())
    assert f.search_model is None and "SEARCH_LLM_API_KEY" in f.search_model_warning


def test_ats_helpers():
    assert ats.slug_candidates("Acme Labs, Inc.") == ["acmelabs", "acme-labs", "acme"]
    assert ats.title_similarity("Senior Python Engineer", "Python Engineer (Senior)") == 1.0
    assert ats.html_to_text("&lt;p&gt;Hi&lt;/p&gt;<ul><li>a</li></ul>").startswith("Hi")
