"""SQLite storage: one small file on your own disk."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
    created_at TEXT NOT NULL,
    aka TEXT NOT NULL DEFAULT '',     -- other names they go by, comma-separated ("EJ, Elmer")
    -- identity anchors
    phonetic TEXT,                    -- how to say it ("TAH-rah")
    hook TEXT,                        -- a memory hook ("rhymes with far-ah, red beanie")
    how_met TEXT,
    photo TEXT,                       -- a file name under <data>/photos
    -- name-lock recall (SM-2, lightly): ease, interval in days, successful reviews in a row
    recall_strength REAL NOT NULL DEFAULT 2.5,
    recall_interval REAL NOT NULL DEFAULT 0,
    recall_reps INTEGER NOT NULL DEFAULT 0,
    last_recalled_at TEXT,
    next_review_at TEXT,
    birthday TEXT,                    -- YYYY-MM-DD, or --MM-DD when the year isn't known
    imported_from TEXT,               -- 'contacts' when they came from an address book
    external_id TEXT                  -- the address book's id, so a re-import updates instead of duplicating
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
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'fact' CHECK (kind IN ('fact', 'cue', 'arc'))  -- cue: how they look or feel; arc: a life chapter
);
CREATE TABLE IF NOT EXISTS follow_ups (
    id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    moment_id INTEGER REFERENCES moments(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    due TEXT,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'ask' CHECK (kind IN ('ask', 'shared', 'favor'))  -- thoughtful threads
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

-- People know people: directed edges ("Jordan knows Pranav", "Priya was introduced by Devin").
CREATE TABLE IF NOT EXISTS person_links (
    id INTEGER PRIMARY KEY,
    from_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    to_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('introduced_by', 'knows', 'collaborates_with')),
    moment_id INTEGER REFERENCES moments(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    UNIQUE (from_id, to_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_links_to ON person_links(to_id);

-- What an address book knows: phones, emails, addresses, notes. Kept apart from what you noted.
CREATE TABLE IF NOT EXISTS contact_fields (
    id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('phone', 'email', 'address', 'url', 'social', 'note', 'date', 'related')),
    label TEXT,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cf_person ON contact_fields(person_id);

-- Pets matter to people. They live in their own table, so a dog named Miso is never mistaken
-- for a person: never in recall, never nudged, never a node among humans. owner_id NULL: yours.
CREATE TABLE IF NOT EXISTS pets (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER REFERENCES people(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    species TEXT,
    notes TEXT,
    birthday TEXT,
    moment_id INTEGER REFERENCES moments(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pets_owner ON pets(owner_id);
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

SCHEMA_VERSION = 4


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


PEOPLE_V3 = [
    ("aka", "TEXT NOT NULL DEFAULT ''"),
    ("phonetic", "TEXT"), ("hook", "TEXT"), ("how_met", "TEXT"), ("photo", "TEXT"),
    ("recall_strength", "REAL NOT NULL DEFAULT 2.5"), ("recall_interval", "REAL NOT NULL DEFAULT 0"),
    ("recall_reps", "INTEGER NOT NULL DEFAULT 0"), ("last_recalled_at", "TEXT"), ("next_review_at", "TEXT"),
    ("birthday", "TEXT"), ("imported_from", "TEXT"), ("external_id", "TEXT"),
]
EDITABLE = ("phonetic", "hook", "how_met", "relation", "circle", "birthday")
LINK_KINDS = ("introduced_by", "knows", "collaborates_with")


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.tx() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'moments'").fetchone():
                _add_column_if_missing(db, "moments", "place_id", "INTEGER REFERENCES places(id) ON DELETE SET NULL")
                for column, decl in PEOPLE_V3:
                    _add_column_if_missing(db, "people", column, decl)
                _add_column_if_missing(db, "facts", "kind", "TEXT NOT NULL DEFAULT 'fact'")
                _add_column_if_missing(db, "follow_ups", "kind", "TEXT NOT NULL DEFAULT 'ask'")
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
            row = match_person(db, name)
        return dict(row) if row else None

    def add_aka(self, person_id: int, name: str) -> None:
        """Remember another name someone goes by."""
        with self.tx() as db:
            row = db.execute("SELECT name, aka FROM people WHERE id = ?", (person_id,)).fetchone()
            names = akas(row["aka"])
            if name.strip() and name.lower() != row["name"].lower() and name.lower() not in map(str.lower, names):
                db.execute("UPDATE people SET aka = ? WHERE id = ?", (", ".join([*names, name.strip()]), person_id))

    def rename_person(self, person_id: int, new_name: str) -> int:
        """Call someone by a new name; the old one stays as a nickname, so old notes still find them.

        If the new name already belongs to someone else, they were the same person all along:
        merge the two, keeping every moment, fact, follow-up and place. Returns the surviving id.
        """
        with self.tx() as db:
            me = db.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
            other = db.execute(
                "SELECT * FROM people WHERE id != ? AND lower(name) = lower(?) ORDER BY id LIMIT 1",
                (person_id, new_name.strip()),
            ).fetchone()
            keep = other["id"] if other else person_id
            names = akas(me["aka"]) + [me["name"]] + (akas(other["aka"]) if other else [])
            if other:
                for table in ("facts", "follow_ups", "person_places", "contact_fields"):
                    db.execute(f"UPDATE {table} SET person_id = ? WHERE person_id = ?", (keep, person_id))
                db.execute("UPDATE pets SET owner_id = ? WHERE owner_id = ?", (keep, person_id))
                db.execute(
                    """UPDATE OR IGNORE moment_people SET person_id = ? WHERE person_id = ?""", (keep, person_id))
                for col in ("from_id", "to_id"):
                    db.execute(f"UPDATE OR IGNORE person_links SET {col} = ? WHERE {col} = ?", (keep, person_id))
                db.execute("DELETE FROM person_links WHERE from_id = to_id")
                for col in ("phonetic", "hook", "how_met", "photo", "birthday", "external_id"):
                    db.execute(f"UPDATE people SET {col} = coalesce({col}, ?) WHERE id = ?", (me[col], keep))
                circles = ["acquaintance", "friend", "close", "family"]
                closest = max(me["circle"], other["circle"], key=lambda c: circles.index(c) if c in circles else 0)
                db.execute("UPDATE people SET circle = ?, relation = coalesce(relation, ?) WHERE id = ?",
                           (closest, me["relation"], keep))
                db.execute("DELETE FROM people WHERE id = ?", (person_id,))
            final = new_name.strip() if not other else other["name"]
            seen, kept = {final.lower()}, []
            for n in names:
                if n.lower() not in seen:
                    seen.add(n.lower())
                    kept.append(n)
            db.execute("UPDATE people SET name = ?, aka = ? WHERE id = ?", (final, ", ".join(kept), keep))
        return keep

    def add_person(self, db: sqlite3.Connection, name: str, relation: str | None, circle: str, origin: int) -> int:
        # A new name comes back for recall a day later, while it can still be saved.
        now = datetime.now(timezone.utc)
        cur = db.execute(
            """INSERT INTO people (name, relation, circle, origin_moment_id, created_at, next_review_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (name.strip(), relation, circle, origin, utcnow(), (now + timedelta(days=1)).isoformat(timespec="seconds")),
        )
        return cur.lastrowid

    def update_person(self, person_id: int, **fields) -> None:
        sets = {k: (v.strip() or None) if isinstance(v, str) else v for k, v in fields.items() if k in EDITABLE}
        if not sets:
            return
        with self.tx() as db:
            db.execute(f"UPDATE people SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", [*sets.values(), person_id])

    def set_photo(self, person_id: int, filename: str | None) -> str | None:
        """Point a person at a new photo file; returns the old file name so it can be removed."""
        with self.tx() as db:
            old = db.execute("SELECT photo FROM people WHERE id = ?", (person_id,)).fetchone()
            db.execute("UPDATE people SET photo = ? WHERE id = ?", (filename, person_id))
        return old["photo"] if old else None

    def add_fact(self, person_id: int, text: str, kind: str = "fact", moment_id: int | None = None,
                 db: sqlite3.Connection | None = None) -> int:
        sql = "INSERT INTO facts (person_id, moment_id, text, created_at, kind) VALUES (?, ?, ?, ?, ?)"
        args = (person_id, moment_id, text.strip(), utcnow(), kind)
        if db is not None:
            return db.execute(sql, args).lastrowid
        with self.tx() as conn:
            return conn.execute(sql, args).lastrowid

    def remove_from_moment(self, moment_id: int, person_id: int) -> None:
        """Beet heard a name that wasn't there: take them off this moment, and out of your
        garden entirely if this moment is the only reason they're in it."""
        with self.tx() as db:
            db.execute("DELETE FROM moment_people WHERE moment_id = ? AND person_id = ?", (moment_id, person_id))
            for table in ("facts", "follow_ups", "person_places"):
                db.execute(f"DELETE FROM {table} WHERE moment_id = ? AND person_id = ?", (moment_id, person_id))
            db.execute("DELETE FROM pets WHERE moment_id = ? AND owner_id = ?", (moment_id, person_id))
            db.execute("DELETE FROM person_links WHERE moment_id = ? AND (from_id = ? OR to_id = ?)",
                       (moment_id, person_id, person_id))
            db.execute(
                """DELETE FROM people WHERE id = ? AND origin_moment_id = ?
                   AND NOT EXISTS (SELECT 1 FROM moment_people WHERE person_id = ?)""",
                (person_id, moment_id, person_id),
            )

    # ── pets & address-book fields ───────────────────────────────────────

    def add_pet(self, db: sqlite3.Connection, owner_id: int | None, name: str, species: str | None = None,
                notes: str | None = None, moment_id: int | None = None, birthday: str | None = None) -> int:
        """Remember a pet once per owner; a second mention fills in what was missing."""
        row = db.execute(
            "SELECT id FROM pets WHERE owner_id IS ? AND lower(name) = lower(?)", (owner_id, name.strip())
        ).fetchone()
        if row:
            db.execute("""UPDATE pets SET species = coalesce(species, ?), notes = coalesce(notes, ?),
                          birthday = coalesce(birthday, ?) WHERE id = ?""", (species, notes, birthday, row["id"]))
            return row["id"]
        return db.execute(
            "INSERT INTO pets (owner_id, name, species, notes, birthday, moment_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (owner_id, name.strip(), species, notes, birthday, moment_id, utcnow()),
        ).lastrowid

    def companions(self, person_id: int) -> list[dict]:
        """People who share moments with someone, most shared first: who a misread 'person' belongs to."""
        with self.tx() as db:
            return [dict(r) for r in db.execute(
                """SELECT p.id, p.name, COUNT(*) AS shared FROM moment_people a
                   JOIN moment_people b ON a.moment_id = b.moment_id AND b.person_id != a.person_id
                   JOIN people p ON p.id = b.person_id WHERE a.person_id = ?
                   GROUP BY p.id ORDER BY shared DESC, p.name""", (person_id,))]

    def person_to_pet(self, person_id: int, owner_id: int | None, species: str | None = None) -> int:
        """Beet took a pet for a person. Make them a pet (keeping what you noted as the pet's notes),
        and take the person away. Moments stay; they just no longer list a person who wasn't one."""
        with self.tx() as db:
            me = db.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
            if not me:
                raise KeyError(person_id)
            notes = "; ".join(r["text"] for r in db.execute(
                "SELECT text FROM facts WHERE person_id = ? ORDER BY id", (person_id,))) or None
            pet = self.add_pet(db, owner_id if owner_id != person_id else None, me["name"], species, notes,
                               birthday=me["birthday"])
            db.execute("UPDATE pets SET moment_id = NULL WHERE id = ?", (pet,))
            db.execute("UPDATE pets SET owner_id = ? WHERE owner_id = ?", (owner_id, person_id))  # its own "pets"
            db.execute("DELETE FROM people WHERE id = ?", (person_id,))
        return pet

    def pets(self, owner_id: int | None = None, everyone: bool = False) -> list[dict]:
        sql = "SELECT pets.*, people.name AS owner FROM pets LEFT JOIN people ON people.id = pets.owner_id"
        args: tuple = ()
        if not everyone:
            sql += " WHERE pets.owner_id IS ?"
            args = (owner_id,)
        with self.tx() as db:
            return [dict(r) for r in db.execute(sql + " ORDER BY pets.name", args)]

    def contact_fields(self, person_id: int) -> list[dict]:
        with self.tx() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM contact_fields WHERE person_id = ? ORDER BY kind, id", (person_id,))]

    def delete_row(self, table: str, row_id: int) -> None:
        if table not in ("facts", "follow_ups", "person_links", "person_places", "pets", "contact_fields"):
            raise ValueError(table)
        with self.tx() as db:
            db.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))

    # ── people know people ───────────────────────────────────────────────

    def add_link(self, db: sqlite3.Connection, from_id: int, to_id: int, kind: str, moment_id: int | None = None) -> int | None:
        if from_id == to_id or kind not in LINK_KINDS:
            return None
        if kind == "knows":  # knowing is mutual: store it once, whichever way round
            existing = db.execute(
                "SELECT id FROM person_links WHERE kind = 'knows' AND ((from_id = ? AND to_id = ?) OR (from_id = ? AND to_id = ?))",
                (from_id, to_id, to_id, from_id),
            ).fetchone()
            if existing:
                return existing["id"]
        cur = db.execute(
            "INSERT OR IGNORE INTO person_links (from_id, to_id, kind, moment_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (from_id, to_id, kind, moment_id, utcnow()),
        )
        if cur.lastrowid and cur.rowcount:
            return cur.lastrowid
        row = db.execute("SELECT id FROM person_links WHERE from_id = ? AND to_id = ? AND kind = ?",
                         (from_id, to_id, kind)).fetchone()
        return row["id"] if row else None

    def links(self, person_id: int | None = None) -> list[dict]:
        """Person↔person edges with both names, optionally only those touching one person."""
        sql = """SELECT l.*, a.name AS from_name, b.name AS to_name FROM person_links l
                 JOIN people a ON a.id = l.from_id JOIN people b ON b.id = l.to_id"""
        args: tuple = ()
        if person_id is not None:
            sql += " WHERE l.from_id = ? OR l.to_id = ?"
            args = (person_id, person_id)
        with self.tx() as db:
            return [dict(r) for r in db.execute(sql + " ORDER BY l.id", args)]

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

    def facts(self, person_id: int, kind: str | None = None) -> list[dict]:
        with self.tx() as db:
            rows = db.execute(
                "SELECT * FROM facts WHERE person_id = ? AND (? IS NULL OR kind = ?) ORDER BY created_at DESC, id DESC",
                (person_id, kind, kind),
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
            db.execute("DELETE FROM pets WHERE moment_id = ?", (moment_id,))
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
    ) -> int:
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
                return existing["id"]
        return db.execute(
            """INSERT INTO person_places (person_id, place_id, moment_id, relation_type, occurred_at,
                   routine_window, notes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (person_id, place_id, moment_id, relation_type, occurred_at, routine_window, notes, utcnow()),
        ).lastrowid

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
                """SELECT pl.id AS place_id, MAX(e.id) AS tie_id, pl.name, pl.category, pl.latitude, pl.longitude, e.relation_type,
                          COUNT(*) AS times, MAX(e.occurred_at) AS last_at, MAX(e.routine_window) AS routine_window,
                          MAX(e.visibility) AS visibility
                   FROM person_places e JOIN places pl ON pl.id = e.place_id
                   WHERE e.person_id = ? GROUP BY pl.id, e.relation_type ORDER BY last_at DESC""",
                (person_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def akas(value: str | None) -> list[str]:
    return [a.strip() for a in (value or "").split(",") if a.strip()]


def match_person(db: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """The person called `name`, by their name first, then by a nickname."""
    name = name.strip()
    row = db.execute("SELECT * FROM people WHERE lower(name) = lower(?) ORDER BY id LIMIT 1", (name,)).fetchone()
    if row:
        return row
    for row in db.execute("SELECT * FROM people WHERE aka != '' ORDER BY id"):
        if name.lower() in (a.lower() for a in akas(row["aka"])):
            return row
    return None


def _add_column_if_missing(db: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if columns and column not in columns:  # a missing table is created whole by SCHEMA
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
    if version < 3:
        # v3: identity anchors, recall state, typed facts and threads, person↔person links.
        # Everyone you already know joins the recall rotation gently: due now, oldest first.
        db.execute("UPDATE people SET next_review_at = created_at WHERE next_review_at IS NULL")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
