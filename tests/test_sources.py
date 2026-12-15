import asyncio
import time
from types import SimpleNamespace

from autoapply.db import DB
from autoapply.sources import build_sources, parse_spec
from autoapply.sources.base import Item, Source
from autoapply.sources.web import AtsSource, PollingSource, parse_feed


def test_parse_spec():
    spec = ("hirify:@hirifyme_bot; telegram:@a,@b\nrss:https://x.com/a.rss?x=1,2 https://y.com/feed; "
            "greenhouse:gitlab, stripe; hh:text=python developer&area=1; # comment")
    out = parse_spec(spec)
    assert ("hirify", "@hirifyme_bot", {}) in out
    assert [t for k, t, _ in out if k == "telegram"] == ["@a", "@b"]
    assert [t for k, t, _ in out if k == "rss"] == ["https://x.com/a.rss?x=1,2", "https://y.com/feed"]
    assert [t for k, t, _ in out if k == "greenhouse"] == ["gitlab", "stripe"]
    assert [t for k, t, _ in out if k == "hh"] == ["text=python developer&area=1"]
    assert parse_spec([{"kind": "lever", "targets": ["a", "b"], "include": ["python"]}])[1] == \
        ("lever", "b", {"include": ["python"]})


def test_default_source_is_the_hirify_chat(cfg):
    app = SimpleNamespace(cfg=cfg)
    srcs = build_sources(app)
    assert [s.name for s in srcs] == ["hirify"]


def test_sources_from_env(make_cfg):
    cfg = make_cfg(env={"SOURCES": "telegram:@jobs; greenhouse:gitlab; rss:https://ex.com/f.xml; nope:x"})
    names = [s.name for s in build_sources(SimpleNamespace(cfg=cfg))]
    assert names == ["telegram:@jobs", "greenhouse:gitlab", "rss:ex.com/f.xml"]


def test_parse_feed():
    rss = ("<?xml version='1.0'?><rss version='2.0'><channel><item><title>Python Dev</title>"
           "<link>https://ex.com/j/1</link><guid>g1</guid><pubDate>Mon, 14 Dec 2026 10:00:00 +0000</pubDate>"
           "<description>&lt;p&gt;We need &lt;b&gt;Python&lt;/b&gt;&lt;/p&gt;</description></item></channel></rss>")
    atom = ("<feed xmlns='http://www.w3.org/2005/Atom'><entry><id>e1</id><title>QA</title>"
            "<link href='https://ex.com/2'/><updated>2026-12-10T10:00:00Z</updated><summary>Tests</summary></entry></feed>")
    a, = parse_feed(rss)
    assert a["id"] == "g1" and a["text"] == "We need Python" and a["published"] > 0
    b, = parse_feed(atom)
    assert b["url"] == "https://ex.com/2" and b["title"] == "QA"


def test_db_dedupe_and_migration(tmp_path):
    import sqlite3

    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE vacancies (id INTEGER PRIMARY KEY AUTOINCREMENT, tg_msg_id INTEGER UNIQUE, "
              "source TEXT DEFAULT 'hirify', received_at TEXT, raw_text TEXT, urls TEXT, title TEXT, company TEXT, "
              "dedupe_key TEXT, score INTEGER, verdict TEXT, resume_file TEXT, tailored_path TEXT, cover_letter TEXT, "
              "tg_message TEXT, channel TEXT, target TEXT, status TEXT DEFAULT 'new', note TEXT, updated_at TEXT, "
              "applied_at TEXT)")
    c.execute("INSERT INTO vacancies (tg_msg_id, raw_text, urls) VALUES (5, 'x', '[]')")
    c.commit()
    c.close()
    db = DB(p)
    assert db.get(1)["ext_id"] == "5" and db.get(1)["meta"] == {}
    assert db.add_vacancy(5, "x", []) is None  # the same hirify message
    assert db.add_vacancy(None, "y", [], source="rss:a", ext_id="g1")
    assert db.add_vacancy(None, "y", [], source="rss:a", ext_id="g1") is None
    assert db.add_vacancy(None, "y", [], source="rss:b", ext_id="g1")  # another source — another vacancy


class FakeBoard(PollingSource):
    kind = "fake"

    def __init__(self, app, items):
        super().__init__(app, "board", {"max_new_per_poll": 2, "include": ["python"]})
        self.items = items

    async def fetch(self):
        return self.items


def test_polling_source_filters_and_caps(cfg, tmp_path, monkeypatch):
    import autoapply.sources.base as base

    monkeypatch.setattr(base, "STATE_FILE", tmp_path / "state.json")
    db = DB(tmp_path / "s.db")
    app = SimpleNamespace(cfg=cfg, db=db)
    now = time.time()
    items = [Item(ext_id=str(i), text="text", title=f"Python dev {i}", published=now - i * 3600) for i in range(5)]
    items.append(Item(ext_id="java", text="text", title="Java dev", published=now))
    items.append(Item(ext_id="old", text="text", title="Python old", published=now - 40 * 86400))
    src = FakeBoard(app, items)
    first = asyncio.run(src.poll())
    assert [i.ext_id for i in first] == ["0", "1"]  # newest two; the rest of the backlog is marked as seen
    second = asyncio.run(src.poll())  # not ingested yet → offered again, the backlog is not
    assert [i.ext_id for i in second] == ["0", "1"]
    assert db.seen("fake:board", "4") and not db.seen("fake:board", "java")


def test_ats_source_items(cfg, monkeypatch):
    from autoapply import ats

    async def fake_jobs(kind, board):
        return [{"kind": kind, "board": board, "id": "1", "title": "QA Engineer", "url": "https://x/1",
                 "apply_url": "https://x/1/apply", "location": "Remote", "text": "Do QA", "company": board,
                 "published": time.time()}]

    monkeypatch.setattr(ats, "jobs", fake_jobs)
    src = AtsSource(SimpleNamespace(cfg=cfg), "acme", {}, kind="lever")
    assert src.name == "lever:acme"
    items = asyncio.run(src.fetch())
    assert items[0].full_text().startswith("QA Engineer\nacme · Remote\nhttps://x/1")


def test_wanted_word_boundaries(cfg):
    src = Source(SimpleNamespace(cfg=cfg), "x", {"include": ["go"], "exclude": ["senior"]})
    assert src.wanted(Item(ext_id="1", text="", title="Go developer"))
    assert not src.wanted(Item(ext_id="2", text="", title="Google Ads manager"))
    assert not src.wanted(Item(ext_id="3", text="", title="Senior Go developer"))
