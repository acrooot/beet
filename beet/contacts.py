"""Bringing in an address book: Apple Contacts (and anything else that exports vCard).

In Contacts on a Mac: select All Contacts, ⌘A, then File → Export → Export vCard…. On
iCloud.com, select all and choose Export vCard. The result is one .vcf file.

Import is two steps. `preview` reads the file and says what would happen, touching nothing.
`apply` does it. Either way, what you wrote yourself always wins: an import fills empty
fields and adds new phone numbers or addresses, but never overwrites a name, a hook or a
note you made in Beet. Re-importing the same file updates people instead of duplicating them.

Pets get their own table. Apple Contacts has no pet field, so people keep them in a few
places: a related name labelled "dog" or "pet", a note like "Dog: Miso", or a whole card
called "Miso (dog)". All three become pets, never people.
"""

from __future__ import annotations

import base64
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from .store import Store, match_person, utcnow

PET_WORDS = (
    "pet dog puppy pup cat kitten kitty bunny rabbit horse pony parrot bird budgie hamster gerbil "
    "guinea pig ferret turtle tortoise lizard gecko snake fish goldfish chicken goat pig cow"
).split()
_PET_RE = "|".join(sorted({w for w in PET_WORDS} | {"guinea pig"}, key=len, reverse=True))
_APPLE_LABEL = re.compile(r"_\$!<(.+?)>!\$_")
_NOTE_PET = re.compile(rf"\b({_PET_RE})s?\s*(?::|-|named|called)\s*([A-Z][\w'’-]+(?:\s*(?:,|and|&)\s*[A-Z][\w'’-]+)*)", re.I)
_CARD_PET = re.compile(rf"^(.+?)\s*[\(\[]\s*({_PET_RE})\s*[\)\]]$", re.I)


@dataclass
class Card:
    name: str
    nickname: str | None = None
    uid: str | None = None
    org: str | None = None
    title: str | None = None
    birthday: str | None = None
    note: str | None = None
    photo: tuple[str, bytes] | None = None  # (extension, bytes)
    fields: list[tuple[str, str | None, str]] = field(default_factory=list)  # (kind, label, value)
    homes: list[dict] = field(default_factory=list)  # parsed addresses: street, city, region, ...
    pets: list[tuple[str, str | None]] = field(default_factory=list)  # (name, species)
    is_pet: str | None = None  # this whole card is a pet: its species


# ── reading vCard ───────────────────────────────────────────────────────

def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw.strip():
            lines.append(raw)
    return lines


def _unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _split(value: str, sep: str = ";") -> list[str]:
    """Split on unescaped separators, then unescape each part."""
    return [_unescape(p) for p in re.split(rf"(?<!\\){re.escape(sep)}", value)]


def _label(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _APPLE_LABEL.match(raw)
    return (m.group(1) if m else raw).strip().lower() or None


def _birthday(value: str, params: dict) -> str | None:
    v = value.strip()
    if m := re.match(r"^(\d{4})-?(\d{2})-?(\d{2})", v):
        year, month, day = m.groups()
        # Apple writes 1604 when you leave the year out.
        if year == "1604" or params.get("x-apple-omit-year"):
            return f"--{month}-{day}"
        return f"{year}-{month}-{day}"
    if m := re.match(r"^--(\d{2})-?(\d{2})", v):
        return f"--{m.group(1)}-{m.group(2)}"
    return None


def parse_vcards(text: str) -> list[Card]:
    cards: list[Card] = []
    props: list[tuple[str | None, str, dict, str]] = []
    inside = False
    for line in _unfold(text):
        upper = line.upper()
        if upper.startswith("BEGIN:VCARD"):
            inside, props = True, []
            continue
        if upper.startswith("END:VCARD"):
            inside = False
            if card := _card(props):
                cards.append(card)
            continue
        if not inside or ":" not in line:
            continue
        head, value = line.split(":", 1)
        parts = head.split(";")
        group, _, name = parts[0].rpartition(".")
        params: dict[str, str] = {}
        for p in parts[1:]:
            k, _, v = p.partition("=")
            k = k.lower()
            params[k] = f"{params[k]},{v}".lower() if k in params else (v or k).lower()
        props.append((group or None, name.upper(), params, value))
    return cards


def _card(props: list[tuple[str | None, str, dict, str]]) -> Card | None:
    labels = {g: _label(v) for g, n, _, v in props if n == "X-ABLABEL" and g}
    get = lambda key: next((v for _, n, _, v in props if n == key), None)  # noqa: E731
    n = get("N")
    fn = _unescape(get("FN") or "").strip()
    if not fn and n:
        family, given, *rest = _split(n) + ["", ""]
        fn = " ".join(x for x in (given, family) if x).strip()
    org_raw = get("ORG")
    org = (_split(org_raw)[0].strip() or None) if org_raw else None
    if not fn:
        fn = org or ""
    if not fn:
        return None
    card = Card(name=fn, org=org)
    card.uid = (get("UID") or "").strip() or None
    card.nickname = (_unescape(get("NICKNAME") or "").split(",")[0].strip() or None)
    card.title = _unescape(get("TITLE") or "").strip() or None

    for group, name, params, value in props:
        label = labels.get(group) or _type_label(params)
        if name == "BDAY":
            card.birthday = _birthday(value, params)
        elif name == "TEL":
            card.fields.append(("phone", label, value.strip()))
        elif name == "EMAIL":
            card.fields.append(("email", label, value.strip()))
        elif name == "URL":
            card.fields.append(("url", label, _unescape(value).strip()))
        elif name in ("X-SOCIALPROFILE", "IMPP"):
            card.fields.append(("social", label or params.get("type"), _unescape(value).strip()))
        elif name == "ADR":
            box, ext, street, city, region, code, country = (_split(value) + [""] * 7)[:7]
            address = ", ".join(x.strip() for x in (street.replace("\n", ", "), city, f"{region} {code}".strip(), country) if x.strip())
            if address:
                card.fields.append(("address", label, address))
                card.homes.append({"label": label, "street": street.strip(), "city": city.strip(),
                                   "region": region.strip(), "country": country.strip(), "full": address})
        elif name == "NOTE":
            card.note = _unescape(value).strip() or None
        elif name == "X-ABDATE":
            card.fields.append(("date", label, value.strip()))
        elif name == "X-ABRELATEDNAMES":
            related = _unescape(value).strip()
            if label and any(w == label or label.endswith(" " + w) for w in PET_WORDS):
                card.pets.append((related, None if label == "pet" else label))
            else:
                card.fields.append(("related", label, related))
        elif name == "PHOTO":
            card.photo = _photo(value, params)

    if card.note:  # "Dog: Miso", "cats named Luna and Sol"
        for m in _NOTE_PET.finditer(card.note):
            species = m.group(1).lower()
            for pet in re.split(r"\s*(?:,|and|&)\s*", m.group(2)):
                if pet and pet.lower() not in {p[0].lower() for p in card.pets}:
                    card.pets.append((pet, None if species == "pet" else species))
    if m := _CARD_PET.match(card.name):  # a whole card for a pet: "Miso (dog)"
        card.name, species = m.group(1).strip(), m.group(2).lower()
        card.is_pet = "pet" if species == "pet" else species
    return card


def _type_label(params: dict) -> str | None:
    types = [t for t in params.get("type", "").split(",") if t and t not in ("pref", "internet", "voice", "x400")]
    return types[0] if types else None


def _photo(value: str, params: dict) -> tuple[str, bytes] | None:
    try:
        if value.startswith("data:"):
            head, _, b64 = value.partition(",")
            kind = head[5:].split(";")[0]
        else:
            b64, kind = value, "image/" + params.get("type", "jpeg").split(",")[0]
        data = base64.b64decode(re.sub(r"\s+", "", b64), validate=False)
    except (ValueError, TypeError):
        return None
    ext = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp"}.get(kind.lower())
    if not ext or not data or len(data) > 2_000_000:
        return None
    return ext, data


# ── importing ───────────────────────────────────────────────────────────

def _match(db, card: Card):
    if card.uid:
        row = db.execute("SELECT * FROM people WHERE external_id = ?", (card.uid,)).fetchone()
        if row:
            return row
    return match_person(db, card.name) or (match_person(db, card.nickname) if card.nickname else None)


def _relation(card: Card) -> str | None:
    if card.title and card.org:
        return f"{card.title} at {card.org}"
    return card.title or card.org


def preview(store: Store, cards: list[Card]) -> dict:
    with store.tx() as db:
        humans = [c for c in cards if not c.is_pet]
        matched = [c.name for c in humans if _match(db, c)]
    pets = [(p, c.name) for c in humans for p, _ in c.pets] + [(c.name, None) for c in cards if c.is_pet]
    return {
        "cards": len(cards),
        "new": len(humans) - len(matched),
        "matched": len(matched),
        "pets": [{"name": p, "owner": o} for p, o in pets],
        "birthdays": sum(bool(c.birthday) for c in humans),
        "addresses": sum(len(c.homes) for c in humans),
        "photos": sum(bool(c.photo) for c in humans),
        "notes": sum(bool(c.note) for c in humans),
        "sample": [c.name for c in humans[:12]],
        "matched_sample": matched[:12],
    }


def apply(store: Store, cards: list[Card], photos_dir: Path | None = None) -> dict:
    """Bring the cards in. Returns counts, and the place ids that still need coordinates."""
    created = updated = pets = fields = 0
    now = utcnow()
    for card in cards:
        with store.tx() as db:
            if card.is_pet:  # a card for your own pet
                store.add_pet(db, None, card.name, card.is_pet, card.note, birthday=card.birthday)
                pets += 1
                continue
            row = _match(db, card)
            if row:
                pid = row["id"]
                updated += 1
                db.execute(
                    """UPDATE people SET relation = coalesce(relation, ?), birthday = coalesce(birthday, ?),
                       external_id = coalesce(external_id, ?) WHERE id = ?""",
                    (_relation(card), card.birthday, card.uid, pid),
                )
            else:
                pid = db.execute(
                    """INSERT INTO people (name, relation, circle, created_at, birthday, imported_from, external_id)
                       VALUES (?, ?, 'acquaintance', ?, ?, 'contacts', ?)""",
                    (card.name, _relation(card), now, card.birthday, card.uid),
                ).lastrowid
                created += 1
            if card.nickname:
                aka = db.execute("SELECT name, aka FROM people WHERE id = ?", (pid,)).fetchone()
                names = [a.strip() for a in (aka["aka"] or "").split(",") if a.strip()]
                if card.nickname.lower() != aka["name"].lower() and card.nickname.lower() not in map(str.lower, names):
                    db.execute("UPDATE people SET aka = ? WHERE id = ?", (", ".join([*names, card.nickname]), pid))
            have = {(r["kind"], r["value"].lower()) for r in db.execute(
                "SELECT kind, value FROM contact_fields WHERE person_id = ?", (pid,))}
            extra = [("note", "from contacts", card.note)] if card.note else []
            for kind, label, value in card.fields + extra:
                if (kind, value.lower()) not in have:
                    db.execute("INSERT INTO contact_fields (person_id, kind, label, value, created_at) VALUES (?, ?, ?, ?, ?)",
                               (pid, kind, label, value, now))
                    have.add((kind, value.lower()))
                    fields += 1
            for name, species in card.pets:
                store.add_pet(db, pid, name, species)
                pets += 1
            # Where they live becomes a place: the city, so you can see who's in Santa Clara.
            for home in card.homes:
                if not home["city"] or (home["label"] or "home") not in ("home", "other", "main"):
                    continue
                town = ", ".join(x for x in (home["city"], home["region"]) if x)
                place = db.execute("SELECT id FROM places WHERE lower(name) = lower(?)", (town,)).fetchone()
                place_id = place["id"] if place else db.execute(
                    "INSERT INTO places (name, formatted_address, category, created_at) VALUES (?, ?, 'area', ?)",
                    (town, ", ".join(x for x in (home["city"], home["region"], home["country"]) if x), now),
                ).lastrowid
                if not db.execute("SELECT 1 FROM person_places WHERE person_id = ? AND place_id = ? AND relation_type = 'LIVES_IN'",
                                  (pid, place_id)).fetchone():
                    db.execute("""INSERT INTO person_places (person_id, place_id, relation_type, occurred_at, notes, created_at)
                                  VALUES (?, ?, 'LIVES_IN', ?, 'from contacts', ?)""", (pid, place_id, now, now))
            has_photo = db.execute("SELECT photo FROM people WHERE id = ?", (pid,)).fetchone()["photo"]
        if card.photo and photos_dir and not has_photo:
            photos_dir.mkdir(parents=True, exist_ok=True)
            fname = f"{pid}-{secrets.token_hex(4)}.{card.photo[0]}"
            (photos_dir / fname).write_bytes(card.photo[1])
            store.set_photo(pid, fname)
    return {"created": created, "updated": updated, "pets": pets, "fields": fields}
