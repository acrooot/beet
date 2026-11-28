"""SQLite storage: one small file on your own disk."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .geo import bounding_box, haversine_km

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
    place_id INTEGER REFERENCES places(id) ON DELETE SET NULL,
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

-- Spatiotemporal graph: places are nodes; person_places are typed, timestamped edges.
CREATE TABLE IF NOT EXISTS places (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    formatted_address TEXT,
    latitude REAL,
    longitude REAL,
    category TEXT NOT NULL DEFAULT 'other',
    external_place_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_places_name ON places(lower(name));
CREATE INDEX IF NOT EXISTS idx_places_lat_lng ON places(latitude, longitude);
CREATE TABLE IF NOT EXISTS person_places (
    id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    place_id INTEGER NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    moment_id INTEGER REFERENCES moments(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL CHECK (relation_type IN ('MET_AT', 'LIVES_IN', 'FREQUENTS', 'WORKED_AT')),
    occurred_at TEXT NOT NULL,
    routine_window TEXT,
    notes TEXT,
    visibility TEXT NOT NULL DEFAULT 'PRIVATE' CHECK (visibility IN ('PRIVATE', 'MUTUAL', 'PUBLIC')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pp_place ON person_places(place_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_pp_person ON person_places(person_id);
"""

# An R*Tree mirrors every geocoded place so bounding-box lookups are logarithmic.
RTREE = """
CREATE VIRTUAL TABLE IF NOT EXISTS places_rtree USING rtree(id, min_lat, max_lat, min_lng, max_lng);
CREATE TRIGGER IF NOT EXISTS places_rtree_insert AFTER INSERT ON places WHEN new.latitude IS NOT NULL BEGIN
    INSERT OR REPLACE INTO places_rtree VALUES (new.id, new.latitude, new.latitude, new.longitude, new.longitude);
END;
CREATE TRIGGER IF NOT EXISTS places_rtree_update AFTER UPDATE OF latitude, longitude ON places BEGIN
    DELETE FROM places_rtree WHERE id = old.id;
    INSERT INTO places_rtree SELECT new.id, new.latitude, new.latitude, new.longitude, new.longitude
        WHERE new.latitude IS NOT NULL;
END;
CREATE TRIGGER IF NOT EXISTS places_rtree_delete AFTER DELETE ON places BEGIN
    DELETE FROM places_rtree WHERE id = old.id;
END;
"""

SCHEMA_VERSION = 2


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.tx() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'moments'").fetchone():
                _add_column_if_missing(db, "moments", "place_id", "INTEGER REFERENCES places(id) ON DELETE SET NULL")
            db.executescript(SCHEMA)
            try:
                db.executescript(RTREE)
                self.has_rtree = True
            except sqlite3.OperationalError:  # SQLite built without R*Tree: the B-tree index still works
                self.has_rtree = False
            _migrate(db)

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

    # ── places & the person↔place graph ─────────────────────────────────

    def place(self, place_id: int) -> dict | None:
        with self.tx() as db:
            row = db.execute("SELECT * FROM places WHERE id = ?", (place_id,)).fetchone()
        return dict(row) if row else None

    def find_place(self, name: str | None = None, external_id: str | None = None) -> dict | None:
        with self.tx() as db:
            row = None
            if external_id:
                row = db.execute("SELECT * FROM places WHERE external_place_id = ?", (external_id,)).fetchone()
            if not row and name:
                row = db.execute(
                    "SELECT * FROM places WHERE lower(name) = lower(?) ORDER BY latitude IS NULL, id LIMIT 1",
                    (name.strip(),),
                ).fetchone()
        return dict(row) if row else None

    def add_place(
        self, name: str, category: str = "other", formatted_address: str | None = None,
        latitude: float | None = None, longitude: float | None = None, external_place_id: str | None = None,
    ) -> int:
        with self.tx() as db:
            return db.execute(
                """INSERT INTO places (name, formatted_address, latitude, longitude, category, external_place_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (name.strip(), formatted_address, latitude, longitude, category, external_place_id, utcnow()),
            ).lastrowid

    def set_place_location(self, place_id: int, **fields) -> None:
        allowed = {"formatted_address", "latitude", "longitude", "category", "external_place_id"}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not updates:
            return
        with self.tx() as db:
            db.execute(
                f"UPDATE places SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
                (*updates.values(), place_id),
            )

    def places(self, geocoded: bool | None = None) -> list[dict]:
        sql = "SELECT * FROM places"
        if geocoded is True:
            sql += " WHERE latitude IS NOT NULL"
        elif geocoded is False:
            sql += " WHERE latitude IS NULL"
        with self.tx() as db:
            return [dict(r) for r in db.execute(sql + " ORDER BY name")]

    def places_within(self, lat: float, lng: float, radius_km: float) -> list[dict]:
        """Geocoded places within `radius_km`, nearest first, each with `distance_km`."""
        box = bounding_box(lat, lng, radius_km)
        with self.tx() as db:
            candidates: list[sqlite3.Row] = []
            for lo, hi in box.lng_ranges():
                if self.has_rtree:
                    sql = """SELECT p.* FROM places_rtree r JOIN places p ON p.id = r.id
                             WHERE r.min_lat >= ? AND r.max_lat <= ? AND r.min_lng >= ? AND r.max_lng <= ?"""
                else:
                    sql = """SELECT * FROM places WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?"""
                candidates += db.execute(sql, (box.min_lat, box.max_lat, lo, hi)).fetchall()
        found = []
        for row in candidates:
            d = haversine_km(lat, lng, row["latitude"], row["longitude"])
            if d <= radius_km:
                found.append({**dict(row), "distance_km": round(d, 3)})
        return sorted(found, key=lambda p: p["distance_km"])

    def add_edge(
        self, db: sqlite3.Connection, person_id: int, place_id: int, relation_type: str, occurred_at: str,
        moment_id: int | None = None, routine_window: str | None = None, notes: str | None = None,
    ) -> None:
        """Record a person↔place edge. Encounters (MET_AT) accumulate; standing relations
        (LIVES_IN, FREQUENTS, WORKED_AT) are kept once and refreshed."""
        if relation_type != "MET_AT":
            existing = db.execute(
                "SELECT id FROM person_places WHERE person_id = ? AND place_id = ? AND relation_type = ?",
                (person_id, place_id, relation_type),
            ).fetchone()
            if existing:
                db.execute(
                    """UPDATE person_places SET occurred_at = ?, routine_window = COALESCE(?, routine_window),
                       notes = COALESCE(?, notes) WHERE id = ?""",
                    (occurred_at, routine_window, notes, existing["id"]),
                )
                return
        db.execute(
            """INSERT INTO person_places (person_id, place_id, moment_id, relation_type, occurred_at,
                   routine_window, notes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (person_id, place_id, moment_id, relation_type, occurred_at, routine_window, notes, utcnow()),
        )

    def edges_at(self, place_ids: list[int]) -> list[dict]:
        """Every person↔place edge touching these places, with the person attached."""
        if not place_ids:
            return []
        marks = ",".join("?" * len(place_ids))
        with self.tx() as db:
            rows = db.execute(
                f"""SELECT e.*, p.name AS person_name, p.relation, p.circle,
                           (SELECT COUNT(*) FROM moment_people mp WHERE mp.person_id = p.id) AS moments
                    FROM person_places e JOIN people p ON p.id = e.person_id
                    WHERE e.place_id IN ({marks}) ORDER BY e.occurred_at DESC""",
                place_ids,
            ).fetchall()
        return [dict(r) for r in rows]

    def person_places(self, person_id: int) -> list[dict]:
        """A person's places, one row per (place, relation), most recent first."""
        with self.tx() as db:
            rows = db.execute(
                """SELECT pl.id AS place_id, pl.name, pl.category, pl.latitude, pl.longitude, e.relation_type,
                          COUNT(*) AS times, MAX(e.occurred_at) AS last_at, MAX(e.routine_window) AS routine_window,
                          MAX(e.visibility) AS visibility
                   FROM person_places e JOIN places pl ON pl.id = e.place_id
                   WHERE e.person_id = ? GROUP BY pl.id, e.relation_type ORDER BY last_at DESC""",
                (person_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def _add_column_if_missing(db: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    if column not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate(db: sqlite3.Connection) -> None:
    """Bring older databases up to SCHEMA_VERSION. Each step is idempotent."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version < 2:
        # v2: free-text moment places become Place nodes, and every person at a moment gets a MET_AT edge.
        now = utcnow()
        for (name,) in db.execute(
            "SELECT DISTINCT place FROM moments WHERE place IS NOT NULL AND place != '' AND place_id IS NULL"
        ).fetchall():
            row = db.execute("SELECT id FROM places WHERE lower(name) = lower(?)", (name,)).fetchone()
            place_id = row[0] if row else db.execute(
                "INSERT INTO places (name, created_at) VALUES (?, ?)", (name, now)
            ).lastrowid
            db.execute("UPDATE moments SET place_id = ? WHERE lower(place) = lower(?) AND place_id IS NULL", (place_id, name))
        db.execute(
            """INSERT INTO person_places (person_id, place_id, moment_id, relation_type, occurred_at, created_at)
               SELECT mp.person_id, m.place_id, m.id, 'MET_AT', m.occurred_at, ?
               FROM moments m JOIN moment_people mp ON mp.moment_id = m.id
               WHERE m.place_id IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM person_places e WHERE e.moment_id = m.id AND e.person_id = mp.person_id)""",
            (now,),
        )
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
