"""SQLite storage: one small file on your own disk."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    relation TEXT,
    circle TEXT NOT NULL DEFAULT 'acquaintance',
    origin_moment_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS moments (
    id INTEGER PRIMARY KEY,
    raw TEXT NOT NULL,
    summary TEXT NOT NULL,
    place TEXT,
    occurred_at TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS moment_people (
    moment_id INTEGER NOT NULL REFERENCES moments(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    PRIMARY KEY (moment_id, person_id)
);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    moment_id INTEGER REFERENCES moments(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS follow_ups (
    id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    moment_id INTEGER REFERENCES moments(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    due TEXT,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snoozes (
    key TEXT PRIMARY KEY,
    until TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mp_person ON moment_people(person_id);
CREATE INDEX IF NOT EXISTS idx_moments_time ON moments(occurred_at);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.tx() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
            db.commit()
        finally:
            db.close()

    # ── people ──────────────────────────────────────────────────────────

    def people(self) -> list[dict]:
        with self.tx() as db:
            rows = db.execute(
                """
                SELECT p.*, COUNT(mp.moment_id) AS moments, MAX(m.occurred_at) AS last_seen
                FROM people p
                LEFT JOIN moment_people mp ON mp.person_id = p.id
                LEFT JOIN moments m ON m.id = mp.moment_id
                GROUP BY p.id
                ORDER BY last_seen DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def person(self, person_id: int) -> dict | None:
        return next((p for p in self.people() if p["id"] == person_id), None)

    def find_person(self, name: str) -> dict | None:
        with self.tx() as db:
            row = db.execute(
                "SELECT * FROM people WHERE lower(name) = lower(?) ORDER BY id LIMIT 1", (name.strip(),)
            ).fetchone()
        return dict(row) if row else None

    def add_person(self, db: sqlite3.Connection, name: str, relation: str | None, circle: str, origin: int) -> int:
        cur = db.execute(
            "INSERT INTO people (name, relation, circle, origin_moment_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (name.strip(), relation, circle, origin, utcnow()),
        )
        return cur.lastrowid

    def forget_person(self, person_id: int) -> None:
        """Erase a person, what you noted about them, and moments that were only about them."""
        with self.tx() as db:
            db.execute(
                """
                DELETE FROM moments WHERE id IN (
                    SELECT moment_id FROM moment_people GROUP BY moment_id
                    HAVING COUNT(*) = 1 AND MAX(person_id) = ?
                )
                """,
                (person_id,),
            )
            db.execute("DELETE FROM people WHERE id = ?", (person_id,))

    def facts(self, person_id: int) -> list[dict]:
        with self.tx() as db:
            rows = db.execute(
                "SELECT * FROM facts WHERE person_id = ? ORDER BY created_at DESC", (person_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ── moments ─────────────────────────────────────────────────────────

    def moments(self, limit: int = 30, person_id: int | None = None) -> list[dict]:
        with self.tx() as db:
            if person_id is None:
                rows = db.execute(
                    "SELECT * FROM moments ORDER BY occurred_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT m.* FROM moments m JOIN moment_people mp ON mp.moment_id = m.id
                    WHERE mp.person_id = ? ORDER BY m.occurred_at DESC LIMIT ?
                    """,
                    (person_id, limit),
                ).fetchall()
            moments = [dict(r) for r in rows]
            for m in moments:
                m["people"] = [
                    dict(r)
                    for r in db.execute(
                        """
                        SELECT p.id, p.name FROM people p JOIN moment_people mp ON mp.person_id = p.id
                        WHERE mp.moment_id = ? ORDER BY p.name
                        """,
                        (m["id"],),
                    )
                ]
        return moments

    def moment_times(self, person_id: int) -> list[str]:
        with self.tx() as db:
            rows = db.execute(
                """
                SELECT m.occurred_at FROM moments m JOIN moment_people mp ON mp.moment_id = m.id
                WHERE mp.person_id = ? ORDER BY m.occurred_at
                """,
                (person_id,),
            ).fetchall()
        return [r[0] for r in rows]

    def last_moment(self) -> dict | None:
        with self.tx() as db:
            row = db.execute("SELECT * FROM moments ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def undo_moment(self, moment_id: int) -> None:
        """Remove a moment and anyone who only exists because of it."""
        with self.tx() as db:
            db.execute("DELETE FROM people WHERE origin_moment_id = ?", (moment_id,))
            db.execute("DELETE FROM moments WHERE id = ?", (moment_id,))

    # ── follow-ups & snoozes ────────────────────────────────────────────

    def follow_ups(self, person_id: int | None = None, open_only: bool = True) -> list[dict]:
        sql = "SELECT f.*, p.name AS person FROM follow_ups f JOIN people p ON p.id = f.person_id WHERE 1=1"
        args: list = []
        if open_only:
            sql += " AND f.done = 0"
        if person_id is not None:
            sql += " AND f.person_id = ?"
            args.append(person_id)
        sql += " ORDER BY f.due IS NULL, f.due, f.id"
        with self.tx() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def complete_follow_up(self, follow_up_id: int) -> None:
        with self.tx() as db:
            db.execute("UPDATE follow_ups SET done = 1 WHERE id = ?", (follow_up_id,))

    def snooze(self, key: str, until: str) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO snoozes (key, until) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET until = excluded.until",
                (key, until),
            )

    def snoozed_until(self, key: str) -> str | None:
        with self.tx() as db:
            row = db.execute("SELECT until FROM snoozes WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
