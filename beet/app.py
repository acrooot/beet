"""HTTP surface: the web app, a JSON API (also used by the iOS Shortcut), and the SMS webhook."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, Response as RawResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel, Field

from .brain import Brain, ago, rhythm_days, stage
from .config import Settings, load_settings, normalize_phone
from .geocode import Geocoder, build_geocoder
from .parse import ClaudeReader, OllamaReader
from .places import DEDUPE_RADIUS_KM, PlaceResolver
from .proximity import rank as proximity_rank
from . import contacts, radar, recall
from .archive import build_zip
from .store import Store, akas

log = logging.getLogger("beet.app")
STATIC = Path(__file__).parent / "static"
COOKIE = "beet_session"


def twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """Twilio's request signature: HMAC-SHA1 over the URL plus sorted POST params."""
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def public_url(request: Request) -> str:
    # Behind a tunnel the app sees http://localhost; Twilio signed the public URL.
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", request.url.netloc)
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{proto}://{host}{request.url.path}{query}"


class LogIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    source: str = "web"


class TokenIn(BaseModel):
    token: str


class PersonPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    phonetic: str | None = Field(None, max_length=120)
    hook: str | None = Field(None, max_length=280)
    how_met: str | None = Field(None, max_length=280)
    relation: str | None = Field(None, max_length=120)
    circle: Literal["family", "close", "friend", "acquaintance"] | None = None
    birthday: str | None = Field(None, pattern=r"^(\d{4}|-)-\d{2}-\d{2}$|^$")


class NoteIn(BaseModel):
    kind: Literal["cue", "fact", "arc", "ask", "shared", "favor", "pet"]
    text: str = Field(min_length=1, max_length=280)
    due: date | None = None


class LinkIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["introduced_by", "knows", "collaborates_with"]


class PhotoIn(BaseModel):
    data: str = Field(max_length=3_000_000)  # a data: URL, already downsized in the browser


class ToPetIn(BaseModel):
    owner_id: int | None = None  # None: your own pet
    species: str | None = Field(None, max_length=40)


class GradeIn(BaseModel):
    grade: Literal["blank", "slow", "instant"]


PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def choose_reader(settings: Settings) -> ClaudeReader | OllamaReader | None:
    """Pick the note reader. None means the offline reader, which is also every reader's fallback."""
    use_claude = settings.reader == "claude" or (settings.reader == "auto" and settings.ai_enabled)
    use_ollama = settings.reader == "ollama" or (settings.reader == "auto" and not use_claude and settings.ollama_model)
    if use_claude and settings.ai_enabled:
        return ClaudeReader(settings.model)
    if use_ollama:
        return OllamaReader(settings.ollama_model or "qwen2.5:3b", settings.ollama_url)
    return None


def create_app(
    settings: Settings | None = None, reader: ClaudeReader | None = None, geocoder: Geocoder | None = None
) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings.db_path)
    if reader is None:
        reader = choose_reader(settings)
    if geocoder is None and not settings.demo:
        geocoder = build_geocoder(settings.geocoder, settings.user_agent, settings.nominatim_url,
                                  settings.mapbox_token, settings.google_places_key)
    resolver = PlaceResolver(store, geocoder, settings.home)
    brain = Brain(store, settings.tz, reader, resolver)

    app = FastAPI(title="Beet", docs_url=None, redoc_url=None)
    app.state.brain = brain
    app.state.settings = settings

    def authorized(request: Request) -> None:
        if settings.demo:  # the shareable sample garden: no real data, so a plain link opens it
            return
        supplied = request.cookies.get(COOKIE) or ""
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            supplied = header[7:].strip()
        if not secrets.compare_digest(supplied.encode(), settings.token.encode()):
            raise HTTPException(401, "Sign in to Beet")

    # ── pages ────────────────────────────────────────────────────────

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest() -> FileResponse:
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    # ── session ──────────────────────────────────────────────────────

    @app.post("/api/login")
    def login(body: TokenIn, request: Request) -> Response:
        if not secrets.compare_digest(body.token.strip().encode(), settings.token.encode()):
            raise HTTPException(401, "That key doesn't match.")
        response = JSONResponse({"ok": True})
        response.set_cookie(
            COOKIE,
            settings.token,
            max_age=60 * 60 * 24 * 400,
            httponly=True,
            samesite="lax",
            secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
        )
        return response

    @app.post("/api/logout")
    def logout() -> Response:
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE)
        return response

    # ── state ────────────────────────────────────────────────────────

    def person_view(p: dict, now: datetime) -> dict:
        emoji, label = stage(p["moments"], p["circle"])
        return {
            "id": p["id"],
            "name": p["name"],
            "aka": akas(p.get("aka")),
            "relation": p["relation"],
            "circle": p["circle"],
            "moments": p["moments"],
            "emoji": emoji,
            "stage": label,
            "last_seen": p["last_seen"],
            "last_seen_ago": ago(p["last_seen"], now),
            "has_photo": bool(p.get("photo")),
            "hook": p.get("hook"),
            "phonetic": p.get("phonetic"),
            "birthday": p.get("birthday"),
            "imported": p.get("imported_from"),
        }

    def state() -> dict:
        now = brain.now()
        n = brain.nudge()
        return {
            "nudge": n and {"key": n.key, "line": n.line, "sub": n.sub, "person_id": n.person_id,
                            "done_label": "Done" if n.follow_up_id else "Reached out"},
            "people": [person_view(p, now) for p in store.people()],
            "moments": store.moments(limit=60),
            "recall_due": len(recall.due(store, limit=recall.DRILL_SIZE)),
            "pets": store.pets(everyone=True),
            "channels": {"ai": isinstance(brain.reader, ClaudeReader), "sms": settings.sms_enabled,
                         "local_model": brain.reader.model if isinstance(brain.reader, OllamaReader) else None,
                         "sms_number": settings.sms_number, "hosted": settings.hosted, "demo": settings.demo},
        }

    @app.get("/api/state", dependencies=[Depends(authorized)])
    def get_state() -> dict:
        return state()

    @app.post("/api/log", dependencies=[Depends(authorized)])
    def post_log(body: LogIn) -> dict:
        source = body.source if body.source in ("web", "shortcut") else "web"
        reply = brain.handle(body.text, source)
        return {"reply": reply.text, "kind": reply.kind, "person_ids": reply.person_ids,
                "moment_id": reply.moment_id, "extracted": reply.extracted, "state": state()}

    @app.get("/api/people/{person_id}", dependencies=[Depends(authorized)])
    def get_person(person_id: int) -> dict:
        p = store.person(person_id)
        if not p:
            raise HTTPException(404, "Not in your garden")
        now = brain.now()
        usual = rhythm_days(store.moment_times(person_id))
        facts = store.facts(person_id)
        return {
            **person_view(p, now),
            "how_met": p.get("how_met"),
            "cues": [f for f in facts if f["kind"] == "cue"],
            "facts": [f for f in facts if f["kind"] != "cue"],
            "links": [
                {"id": l["id"], "kind": l["kind"], "outgoing": l["from_id"] == person_id,
                 "other_id": l["to_id"] if l["from_id"] == person_id else l["from_id"],
                 "other": l["to_name"] if l["from_id"] == person_id else l["from_name"]}
                for l in store.links(person_id)
            ],
            "next_review_at": p.get("next_review_at"),
            "pets": store.pets(person_id),
            "companions": store.companions(person_id)[:6],
            "contact": store.contact_fields(person_id),
            "follow_ups": store.follow_ups(person_id),
            "timeline": store.moments(limit=100, person_id=person_id),
            "places": store.person_places(person_id),
            "rhythm_days": round(usual) if usual else None,
        }

    @app.post("/api/people/{person_id}/pet", dependencies=[Depends(authorized)])
    def make_pet(person_id: int, body: ToPetIn) -> dict:
        require_person(person_id)
        if body.owner_id is not None:
            require_person(body.owner_id)
        species = (body.species or "").strip().lower() or None
        pet = store.person_to_pet(person_id, body.owner_id, species)
        return {"pet_id": pet, "owner_id": body.owner_id, "state": state()}

    @app.delete("/api/people/{person_id}", dependencies=[Depends(authorized)])
    def forget(person_id: int) -> dict:
        store.forget_person(person_id)
        return state()

    def require_person(person_id: int) -> dict:
        p = store.person(person_id)
        if not p:
            raise HTTPException(404, "Not in your garden")
        return p

    @app.patch("/api/people/{person_id}", dependencies=[Depends(authorized)])
    def edit_person(person_id: int, body: PersonPatch) -> dict:
        p = require_person(person_id)
        fields = body.model_dump(exclude_unset=True)
        name = fields.pop("name", None)
        store.update_person(person_id, **fields)
        if name and name.strip() != p["name"]:
            person_id = store.rename_person(person_id, name.strip())
        return {"id": person_id, "state": state()}

    @app.post("/api/people/{person_id}/notes", dependencies=[Depends(authorized)])
    def add_note(person_id: int, body: NoteIn) -> dict:
        require_person(person_id)
        if body.kind == "pet":  # "Miso, dog" or "Miso (dog)"
            m = re.match(r"^\s*([^,(]+?)\s*(?:[,(]\s*([^)]+?)\s*\)?)?\s*$", body.text)
            name, species = (m.group(1), m.group(2)) if m else (body.text, None)
            with store.tx() as db:
                return {"id": store.add_pet(db, person_id, name, species.lower() if species else None), "table": "pets"}
        if body.kind in ("cue", "fact", "arc"):
            return {"id": store.add_fact(person_id, body.text, body.kind), "table": "facts"}
        with store.tx() as db:
            fid = db.execute(
                "INSERT INTO follow_ups (person_id, text, due, created_at, kind) VALUES (?, ?, ?, ?, ?)",
                (person_id, body.text.strip(), body.due.isoformat() if body.due else None,
                 datetime.now(timezone.utc).isoformat(timespec="seconds"), body.kind),
            ).lastrowid
        return {"id": fid, "table": "follow_ups"}

    @app.post("/api/people/{person_id}/links", dependencies=[Depends(authorized)])
    def add_link(person_id: int, body: LinkIn) -> dict:
        require_person(person_id)
        other = store.find_person(body.name)
        with store.tx() as db:
            other_id = other["id"] if other else store.add_person(db, body.name.strip(), None, "acquaintance", None)
            lid = store.add_link(db, person_id, other_id, body.kind)
        if lid is None:
            raise HTTPException(400, "Someone can't be linked to themself")
        return {"id": lid, "other_id": other_id}

    # One door for removing a single misread piece (a pill's ×), by kind.
    REMOVABLE = {"cue": "facts", "fact": "facts", "arc": "facts", "thread": "follow_ups",
                 "link": "person_links", "tie": "person_places", "pet": "pets", "contact": "contact_fields"}

    @app.delete("/api/{kind}/{row_id}", dependencies=[Depends(authorized)])
    def remove(kind: str, row_id: int) -> dict:
        if kind not in REMOVABLE:
            raise HTTPException(404, "Nothing like that to remove")
        store.delete_row(REMOVABLE[kind], row_id)
        return {"ok": True}

    @app.delete("/api/moments/{moment_id}/people/{person_id}", dependencies=[Depends(authorized)])
    def remove_from_moment(moment_id: int, person_id: int) -> dict:
        store.remove_from_moment(moment_id, person_id)
        return state()

    @app.delete("/api/moments/{moment_id}/place", dependencies=[Depends(authorized)])
    def remove_moment_place(moment_id: int) -> dict:
        with store.tx() as db:
            db.execute("DELETE FROM person_places WHERE moment_id = ? AND relation_type = 'MET_AT'", (moment_id,))
            db.execute("UPDATE moments SET place = NULL, place_id = NULL WHERE id = ?", (moment_id,))
        return state()

    # ── photos: kept beside the database, served only behind your key ─────

    photos = settings.data_dir / "photos"

    @app.post("/api/people/{person_id}/photo", dependencies=[Depends(authorized)])
    def set_photo(person_id: int, body: PhotoIn) -> dict:
        require_person(person_id)
        head, _, b64 = body.data.partition(",")
        kind = head.removeprefix("data:").removesuffix(";base64")
        if kind not in PHOTO_TYPES or not head.endswith(";base64"):
            raise HTTPException(415, "A JPEG, PNG or WebP image, please")
        try:
            raw = base64.b64decode(b64, validate=True)
        except ValueError:
            raise HTTPException(400, "That image didn't come through") from None
        if len(raw) > 2_000_000:
            raise HTTPException(413, "That image is too large")
        photos.mkdir(parents=True, exist_ok=True)
        name = f"{person_id}-{secrets.token_hex(4)}.{PHOTO_TYPES[kind]}"
        (photos / name).write_bytes(raw)
        old = store.set_photo(person_id, name)
        if old and (photos / old).is_file():
            (photos / old).unlink()
        return {"ok": True}

    @app.get("/api/people/{person_id}/photo", dependencies=[Depends(authorized)])
    def get_photo(person_id: int) -> FileResponse:
        p = require_person(person_id)
        if not p.get("photo") or not (photos / p["photo"]).is_file():
            raise HTTPException(404, "No photo")
        return FileResponse(photos / p["photo"], headers={"Cache-Control": "private, max-age=86400"})

    @app.delete("/api/people/{person_id}/photo", dependencies=[Depends(authorized)])
    def delete_photo(person_id: int) -> dict:
        require_person(person_id)
        old = store.set_photo(person_id, None)
        if old and (photos / old).is_file():
            (photos / old).unlink()
        return {"ok": True}

    # ── importing an address book ─────────────────────────────────────

    async def read_cards(request: Request) -> list:
        raw = await request.body()
        if len(raw) > 80_000_000:
            raise HTTPException(413, "That file is too large")
        text = raw.decode("utf-8", errors="replace")
        if "BEGIN:VCARD" not in text.upper():
            raise HTTPException(415, "That doesn't look like a vCard (.vcf) file")
        return contacts.parse_vcards(text)

    @app.post("/api/import/contacts/preview", dependencies=[Depends(authorized)])
    async def import_preview(request: Request) -> dict:
        return contacts.preview(store, await read_cards(request))

    @app.post("/api/import/contacts", dependencies=[Depends(authorized)])
    async def import_contacts(request: Request) -> dict:
        result = contacts.apply(store, await read_cards(request), photos)
        # New towns get coordinates in the background (Nominatim allows one lookup a second).
        if resolver.geocoder is not None and store.places(geocoded=False):
            threading.Thread(target=resolver.backfill, daemon=True).start()
        return {**result, "state": state()}

    # ── name-lock recall ──────────────────────────────────────────────

    @app.get("/api/recall", dependencies=[Depends(authorized)])
    def get_recall() -> dict:
        return {"cards": recall.drill(store)}

    @app.post("/api/recall/{person_id}", dependencies=[Depends(authorized)])
    def grade_recall(person_id: int, body: GradeIn) -> dict:
        require_person(person_id)
        return recall.grade(store, person_id, body.grade)

    # ── places & hours, the web, the archive ─────────────────────────

    @app.get("/api/radar", dependencies=[Depends(authorized)])
    def get_radar(at: datetime | None = None) -> dict:
        when = at.astimezone(settings.tz) if at and at.tzinfo else (at.replace(tzinfo=settings.tz) if at else brain.now())
        return radar.places_index(store, when)

    @app.get("/api/graph", dependencies=[Depends(authorized)])
    def get_graph() -> dict:
        return radar.graph(store)

    @app.get("/api/export", dependencies=[Depends(authorized)])
    def export() -> RawResponse:
        stamp = brain.now().strftime("%Y-%m-%d")
        return RawResponse(
            build_zip(store, photos), media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="beet-archive-{stamp}.zip"',
                     "Cache-Control": "no-store"},
        )

    @app.post("/api/nudge/{key}/{action}", dependencies=[Depends(authorized)])
    def nudge_action(key: str, action: str) -> dict:
        if action == "done":
            brain.complete(key)
        elif action == "later":
            brain.later(key)
        else:
            raise HTTPException(400, "Unknown action")
        return state()

    @app.post("/api/follow-ups/{follow_up_id}/done", dependencies=[Depends(authorized)])
    def follow_up_done(follow_up_id: int) -> dict:
        store.complete_follow_up(follow_up_id)
        return {"ok": True}

    # ── places & proximity ───────────────────────────────────────────

    @app.get("/api/places", dependencies=[Depends(authorized)])
    def list_places() -> dict:
        return {"places": store.places()}

    @app.get("/api/proximity", dependencies=[Depends(authorized)])
    def proximity(
        lat: float | None = Query(None, ge=-90, le=90),
        lng: float | None = Query(None, ge=-180, le=180),
        place_id: int | None = Query(None, ge=1),
        radius_km: float | None = Query(None, gt=0, le=500),
    ) -> dict:
        """People connected to an area, ranked by recency and frequency of ties there.

        Center on coordinates (`lat` + `lng`, default radius 5 km) or on a known place
        (`place_id`, default radius 100 m: that spot). A place never geocoded matches only itself.
        """
        radius_km = radius_km or (DEDUPE_RADIUS_KM if place_id is not None else 5.0)
        anchor = None
        if place_id is not None:
            anchor = store.place(place_id)
            if not anchor:
                raise HTTPException(404, "No such place")
            lat, lng = anchor["latitude"], anchor["longitude"]
        elif lat is None or lng is None:
            raise HTTPException(422, "Give lat and lng, or a place_id")

        if lat is None:  # an ungeocoded anchor: just that place
            nearby = [{**anchor, "distance_km": None}]
        else:
            nearby = store.places_within(lat, lng, radius_km)
            if anchor and not any(p["id"] == anchor["id"] for p in nearby):
                nearby.insert(0, {**anchor, "distance_km": 0.0})
        by_id = {p["id"]: p for p in nearby}
        people = proximity_rank(store.edges_at(list(by_id)), by_id, datetime.now(timezone.utc))
        for p in people:
            p["emoji"] = stage(p["moments"], p["circle"])[0]
        return {
            "center": {"lat": lat, "lng": lng, "place_id": place_id},
            "radius_km": radius_km,
            "places": nearby,
            "people": people,
        }

    # ── SMS (Twilio) ─────────────────────────────────────────────────

    @app.post("/sms", include_in_schema=False)
    async def sms(request: Request) -> Response:
        if not settings.sms_enabled:
            raise HTTPException(403, "SMS isn't configured")
        params = {k: str(v) for k, v in (await request.form()).items()}
        expected = twilio_signature(settings.twilio_auth_token, public_url(request), params)
        if not hmac.compare_digest(expected, request.headers.get("x-twilio-signature", "")):
            log.warning("Rejected SMS webhook with a bad signature")
            raise HTTPException(403, "Bad signature")
        if normalize_phone(params.get("From", "")) not in settings.owner_phones:
            log.warning("Ignored SMS from an unknown number")
            return Response(_twiml(None), media_type="application/xml")
        reply = brain.handle(params.get("Body", ""), "sms")
        return Response(_twiml(reply.text), media_type="application/xml")

    return app


def _twiml(message: str | None) -> str:
    body = f"<Message>{escape(message)}</Message>" if message else ""
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>'
