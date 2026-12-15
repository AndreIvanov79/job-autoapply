"""App logic with Telegram, the browser and AI replaced by fakes."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from autoapply.agent import Job, Outcome
from autoapply.sources.base import Item, Source


class FakePage:
    def __init__(self, url):
        self.url = url
        self.closed = False

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    async def bring_to_front(self):
        pass


@pytest.fixture
def app(cfg):
    from autoapply.app import App

    a = App(cfg)
    a.sent = []

    async def send_message(chat, text, **kw):
        a.sent.append(text)
        return SimpleNamespace(id=len(a.sent))

    a.bot.send_message = send_message
    a.owner_id = 1
    return a


def make_job(app, status, url="https://hirify.me/jobs/1"):
    vid = app.db.add_vacancy(10, "Python Developer\nBy filter", [url])
    app.db.update(vid, verdict={"title": "Python Developer", "score": 80}, title="Python Developer", score=80)
    job = Job(vid=vid, vacancy=app.db.get(vid), vacancy_text="Python Developer", profile_text="", answers_text="",
              resume_text="", docs={})
    job.pages.append(FakePage(url))
    job.ctx["hirify"] = {"status": status, "contacts": {"tg": [], "emails": [], "urls": []}, "raw": ""}
    app.jobs[vid] = job
    return vid, job


def test_paywall_is_respected_without_plugin(app):
    calls = []

    async def find(*a, **k):
        calls.append(1)

    app.finder.find = find
    vid, job = make_job(app, "locked")
    asyncio.run(app.route_contacts(job))
    v = app.db.get(vid)
    assert calls == []  # no search around the paywall
    assert v["status"] == "manual" and "Plus" in v["note"]


def test_paywall_search_with_plugin(app):
    calls = []

    async def find(*a, **k):
        calls.append(k)
        return None

    app.finder.find = find
    app.hooks.search_when_paywalled = True
    vid, job = make_job(app, "locked")
    asyncio.run(app.route_contacts(job))
    assert calls and app.db.get(vid)["status"] == "manual"
    assert "original posting was not found" in app.db.get(vid)["note"]


def test_missing_contacts_trigger_search(app):
    calls = []

    async def find(*a, **k):
        calls.append(k)
        return None

    async def run(job):
        return Outcome("failed", reason="nothing")

    app.finder.find = find
    app.agent.run = run
    vid, job = make_job(app, "none", url="https://example.com/job/1")
    job.ctx.pop("hirify")
    asyncio.run(app.route_contacts(job))
    assert calls and calls[0]["title"] == "Python Developer"


class FakeSource(Source):
    kind = "fake"


def test_ingest_item_routes_and_excludes(app):
    async def score(vid, page_text=""):
        verdict = {"score": 90, "title": "Python dev", "reasons": "fits", "excluded": ""}
        app.db.update(vid, verdict=verdict, score=90, title="Python dev", dedupe_key=f"k{vid}")
        return verdict

    app.score = score
    src = FakeSource(app, "x")
    vid = asyncio.run(app.ingest_item(src, Item(ext_id="1", text="Backend", title="Senior PHP Developer")))
    assert app.db.get(vid)["status"] == "skipped"  # excluded by the title, without AI
    vid2 = asyncio.run(app.ingest_item(src, Item(ext_id="2", text="Django, FastAPI", title="Python developer",
                                                 url="https://jobs.lever.co/a/2")))
    v2 = app.db.get(vid2)
    assert v2["status"] == "queued" and v2["source"] == "fake:x" and v2["meta"]["url"] == "https://jobs.lever.co/a/2"
    assert asyncio.run(app.ingest_item(src, Item(ext_id="2", text="dup"))) is None
    assert app.vacancy_url(v2) == "https://jobs.lever.co/a/2"


def test_telegram_channel_split(app):
    from autoapply.sources.telegram import TelegramChannelSource

    async def fake_json(tier, system, user, **kw):
        return {"vacancies": [{"title": "QA", "company": "A", "text": "QA engineer needed", "contact": "@hr_a"},
                              {"title": "Dev", "company": "B", "text": "Python dev needed", "contact": ""}]}

    app.llm.json = fake_json
    src = TelegramChannelSource(app, "@jobs")
    src.username = "jobs"
    msg = SimpleNamespace(id=7, chat_id=-100, date=None, message="", reply_markup=None,
                          get_entities_text=lambda: [])
    items = asyncio.run(src.split(msg, "digest"))
    assert [i.ext_id for i in items] == ["-100:7:0", "-100:7:1"]
    assert "@hr_a" in items[0].text and items[0].url == "https://t.me/jobs/7"


def test_worker_requeues_after_429(app):
    from autoapply.browser import RateLimited

    calls = []

    async def process(vid):
        calls.append((vid, time.monotonic()))
        if vid == a and len([c for c in calls if c[0] == a]) == 1:
            app.browser.note_rate_limited("hirify.me", 1)
            raise RateLimited("hirify.me", 1)
        app.db.update(vid, status="applied")

    app.process = process
    app.browser.RATE_MIN_PAUSE = 1.0
    a = app.db.add_vacancy(1, "A", [])
    b = app.db.add_vacancy(2, "B", [])

    async def main():
        for v in (a, b):
            app.db.update(v, status="queued")
            await app.enqueue(v)
        w = asyncio.create_task(app.worker())
        for _ in range(100):
            if app.db.get(a)["status"] == "applied" and app.db.get(b)["status"] == "applied":
                break
            await asyncio.sleep(0.1)
        w.cancel()

    asyncio.run(main())
    assert app.db.get(a)["status"] == "applied" and app.db.get(b)["status"] == "applied"
    assert len([t for t in app.sent if "429" in t]) == 1
