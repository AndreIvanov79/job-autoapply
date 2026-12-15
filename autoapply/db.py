"""SQLite storage of vacancies, their statuses and the outgoing Telegram queue."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_msg_id     INTEGER UNIQUE,
    source        TEXT DEFAULT 'hirify',
    received_at   TEXT,
    raw_text      TEXT,
    urls          TEXT,
    title         TEXT,
    company       TEXT,
    dedupe_key    TEXT,
    score         INTEGER,
    verdict       TEXT,
    resume_file   TEXT,
    tailored_path TEXT,
    cover_letter  TEXT,
    tg_message    TEXT,
    channel       TEXT,
    target        TEXT,
    status        TEXT DEFAULT 'new',
    note          TEXT,
    updated_at    TEXT,
    applied_at    TEXT,
    ext_id        TEXT,
    meta          TEXT
);
CREATE INDEX IF NOT EXISTS idx_status ON vacancies(status);
CREATE TABLE IF NOT EXISTS outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vacancy_id  INTEGER,
    to_user     TEXT,
    text        TEXT,
    file        TEXT,
    status      TEXT DEFAULT 'pending',
    error       TEXT,
    created_at  TEXT,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_dedupe ON vacancies(dedupe_key);
"""
# columns added after the first release: (name, type)
MIGRATIONS = [("ext_id", "TEXT"), ("meta", "TEXT")]

# Statuses:
# new → scored → skipped | notified | queued → preparing → awaiting_approval → submitting
#   → applied | failed | manual | needs_human | already
ACTIVE = ("queued", "preparing", "awaiting_approval", "submitting", "needs_human")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(vacancies)")}
        for name, typ in MIGRATIONS:
            if name not in cols:
                self.conn.execute(f"ALTER TABLE vacancies ADD COLUMN {name} {typ}")
        # vacancies from the hirify bot stored before multi-source support: ext_id = Telegram message id
        self.conn.execute("UPDATE vacancies SET ext_id=CAST(tg_msg_id AS TEXT) "
                          "WHERE ext_id IS NULL AND tg_msg_id IS NOT NULL")
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_source_ext ON vacancies(source, ext_id)")

    def seen(self, source: str, ext_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM vacancies WHERE source=? AND ext_id=?",
                                 (source, str(ext_id))).fetchone() is not None

    def add_vacancy(self, tg_msg_id: int | None, text: str, urls: list[str], source: str = "hirify",
                    ext_id: str | None = None, meta: dict | None = None) -> int | None:
        """Stores a new vacancy. → its id, or None if this source already delivered it.
        tg_msg_id is only set for the hirify bot chat (its buttons are pressed later)."""
        if ext_id is None and tg_msg_id is not None:
            ext_id = str(tg_msg_id)
        if ext_id is not None and self.seen(source, ext_id):
            return None
        if tg_msg_id is not None and self.conn.execute(
                "SELECT 1 FROM vacancies WHERE tg_msg_id=?", (tg_msg_id,)).fetchone():
            return None
        try:
            cur = self.conn.execute(
                "INSERT INTO vacancies (tg_msg_id, source, ext_id, meta, received_at, raw_text, urls, status,"
                " updated_at) VALUES (?,?,?,?,?,?,?, 'new', ?)",
                (tg_msg_id, source, None if ext_id is None else str(ext_id),
                 json.dumps(meta or {}, ensure_ascii=False), now(), text, json.dumps(urls, ensure_ascii=False),
                 now()),
            )
        except sqlite3.IntegrityError:  # the same item arrived twice at the same moment
            return None
        self.conn.commit()
        return cur.lastrowid

    def get(self, vid: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM vacancies WHERE id=?", (vid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["urls"] = json.loads(d["urls"] or "[]")
        d["verdict"] = json.loads(d["verdict"] or "{}")
        d["meta"] = json.loads(d.get("meta") or "{}")
        return d

    def update(self, vid: int, **fields) -> None:
        if not fields:
            return
        for k in ("verdict", "urls", "meta"):
            if k in fields and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        fields["updated_at"] = now()
        if fields.get("status") == "applied":
            fields["applied_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE vacancies SET {cols} WHERE id=?", (*fields.values(), vid))
        self.conn.commit()

    def by_status(self, *statuses: str, limit: int = 50) -> list[dict]:
        q = ",".join("?" * len(statuses))
        rows = self.conn.execute(
            f"SELECT id FROM vacancies WHERE status IN ({q}) ORDER BY id LIMIT ?", (*statuses, limit)
        ).fetchall()
        return [self.get(r["id"]) for r in rows]

    def find_duplicate(self, key: str, exclude_id: int) -> dict | None:
        if not key:
            return None
        row = self.conn.execute(
            "SELECT id FROM vacancies WHERE dedupe_key=? AND id<>? AND status IN "
            "('applied','awaiting_approval','submitting','preparing','queued','manual') LIMIT 1",
            (key, exclude_id),
        ).fetchone()
        return self.get(row["id"]) if row else None

    def contacted_recently(self, target: str, days: int = 14) -> dict | None:
        since = (datetime.now() - timedelta(days=days)).isoformat()
        row = self.conn.execute(
            "SELECT id FROM vacancies WHERE lower(target)=lower(?) AND status='applied' AND applied_at>=?"
            " ORDER BY applied_at DESC LIMIT 1",
            (target, since),
        ).fetchone()
        return self.get(row["id"]) if row else None

    def applied_today(self) -> int:
        today = datetime.now().date().isoformat()
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM vacancies WHERE (status='applied' AND applied_at>=?)"
            " OR status IN ('awaiting_approval','submitting')",
            (today,),
        ).fetchone()
        return row["c"]

    # ---------- outgoing Telegram messages (sent by the running bot) ----------
    def outbox_add(self, vacancy_id: int | None, to_user: str, text: str, file: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO outbox (vacancy_id, to_user, text, file, status, created_at) VALUES (?,?,?,?, 'pending', ?)",
            (vacancy_id, to_user, text, file, now()))
        self.conn.commit()
        return cur.lastrowid

    def outbox_pending(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM outbox WHERE status='pending' ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def outbox_get(self, oid: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
        return dict(row) if row else None

    def outbox_done(self, oid: int, error: str = "") -> None:
        self.conn.execute("UPDATE outbox SET status=?, error=?, sent_at=? WHERE id=?",
                          ("failed" if error else "sent", error, now(), oid))
        self.conn.commit()

    def stats(self) -> dict:
        today = datetime.now().date().isoformat()
        rows = self.conn.execute("SELECT status, COUNT(*) c FROM vacancies GROUP BY status").fetchall()
        total = {r["status"]: r["c"] for r in rows}
        rows = self.conn.execute(
            "SELECT status, COUNT(*) c FROM vacancies WHERE updated_at>=? GROUP BY status", (today,)
        ).fetchall()
        return {"total": total, "today": {r["status"]: r["c"] for r in rows}}
