"""HTTP surface: the web app, a JSON API (also used by the iOS Shortcut), and the SMS webhook."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .brain import Brain, ago, rhythm_days, stage
from .config import Settings, load_settings, normalize_phone
from .parse import ClaudeReader
from .store import Store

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


def create_app(settings: Settings | None = None, reader: ClaudeReader | None = None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings.db_path)
    if reader is None and settings.ai_enabled:
        reader = ClaudeReader(settings.model)
    brain = Brain(store, settings.tz, reader)

    app = FastAPI(title="Beet", docs_url=None, redoc_url=None)
    app.state.brain = brain
    app.state.settings = settings

    def authorized(request: Request) -> None:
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
            "relation": p["relation"],
            "circle": p["circle"],
            "moments": p["moments"],
            "emoji": emoji,
            "stage": label,
            "last_seen": p["last_seen"],
            "last_seen_ago": ago(p["last_seen"], now),
        }

    def state() -> dict:
        now = brain.now()
        n = brain.nudge()
        return {
            "nudge": n and {"key": n.key, "line": n.line, "sub": n.sub, "person_id": n.person_id,
                            "done_label": "Done" if n.follow_up_id else "Reached out"},
            "people": [person_view(p, now) for p in store.people()],
            "moments": store.moments(limit=40),
            "channels": {"ai": brain.reader is not None, "sms": settings.sms_enabled,
                         "sms_number": settings.sms_number, "hosted": settings.hosted},
        }

    @app.get("/api/state", dependencies=[Depends(authorized)])
    def get_state() -> dict:
        return state()

    @app.post("/api/log", dependencies=[Depends(authorized)])
    def post_log(body: LogIn) -> dict:
        source = body.source if body.source in ("web", "shortcut") else "web"
        reply = brain.handle(body.text, source)
        return {"reply": reply.text, "kind": reply.kind, "person_ids": reply.person_ids, "state": state()}

    @app.get("/api/people/{person_id}", dependencies=[Depends(authorized)])
    def get_person(person_id: int) -> dict:
        p = store.person(person_id)
        if not p:
            raise HTTPException(404, "Not in your garden")
        now = brain.now()
        usual = rhythm_days(store.moment_times(person_id))
        return {
            **person_view(p, now),
            "facts": store.facts(person_id),
            "follow_ups": store.follow_ups(person_id),
            "timeline": store.moments(limit=100, person_id=person_id),
            "rhythm_days": round(usual) if usual else None,
        }

    @app.delete("/api/people/{person_id}", dependencies=[Depends(authorized)])
    def forget(person_id: int) -> dict:
        store.forget_person(person_id)
        return state()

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
