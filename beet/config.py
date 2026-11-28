"""Settings, read once from the environment."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    token: str
    ai_enabled: bool
    model: str
    twilio_auth_token: str | None
    owner_phones: frozenset[str]
    sms_number: str | None
    tz: tzinfo
    host: str
    port: int
    demo: bool
    hosted: bool  # running on a server rather than your own computer
    # Geocoding: "nominatim" (default, no key) or "off". Keyed providers join as fallbacks.
    geocoder: str = "nominatim"
    nominatim_url: str | None = None
    geocode_contact: str | None = None
    mapbox_token: str | None = None
    google_places_key: str | None = None
    home: tuple[float, float] | None = None  # bias point for ambiguous place names
    # Who reads notes: "auto" (Claude if a key is set, else Ollama if configured, else offline),
    # "claude", "ollama" or "offline". The offline reader is always the fallback.
    reader: str = "auto"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str | None = None

    @property
    def user_agent(self) -> str:
        contact = f"; {self.geocode_contact}" if self.geocode_contact else ""
        return f"Beet/0.2 (+https://github.com/acrooot/beet{contact})"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "beet.db"

    @property
    def sms_enabled(self) -> bool:
        return bool(self.twilio_auth_token and self.owner_phones)


def normalize_phone(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 10:  # bare US number
        digits = "1" + digits
    return "+" + digits if digits else ""


def _persisted_token(data_dir: Path) -> str:
    path = data_dir / "token"
    if path.exists():
        return path.read_text().strip()
    token = secrets.token_urlsafe(24)
    path.write_text(token)
    path.chmod(0o600)
    return token


def load_settings() -> Settings:
    env = os.environ
    data_dir = Path(env.get("BEET_DATA_DIR") or Path.home() / ".beet").expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)

    has_claude_credentials = bool(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN"))
    tz_name = env.get("BEET_TZ")

    return Settings(
        data_dir=data_dir,
        token=env.get("BEET_TOKEN") or _persisted_token(data_dir),
        ai_enabled=has_claude_credentials and env.get("BEET_AI", "on") != "off",
        model=env.get("BEET_MODEL", "claude-opus-5-5"),
        twilio_auth_token=env.get("TWILIO_AUTH_TOKEN") or None,
        owner_phones=frozenset(
            normalize_phone(p) for p in env.get("BEET_OWNER_PHONES", "").split(",") if p.strip()
        ),
        sms_number=env.get("BEET_SMS_NUMBER") or None,
        tz=ZoneInfo(tz_name) if tz_name else datetime.now().astimezone().tzinfo,
        host=env.get("BEET_HOST", "127.0.0.1"),
        port=int(env.get("BEET_PORT", "8000")),
        demo=env.get("BEET_DEMO") == "1",
        hosted=bool(env.get("FLY_APP_NAME")),
        geocoder=env.get("BEET_GEOCODER", "nominatim").lower(),
        nominatim_url=env.get("BEET_NOMINATIM_URL") or None,
        geocode_contact=env.get("BEET_GEOCODE_CONTACT") or None,
        mapbox_token=env.get("BEET_MAPBOX_TOKEN") or None,
        google_places_key=env.get("BEET_GOOGLE_PLACES_KEY") or None,
        home=_parse_point(env.get("BEET_HOME")),
        reader=env.get("BEET_READER", "auto").lower(),
        ollama_url=env.get("BEET_OLLAMA_URL", "http://localhost:11434"),
        ollama_model=env.get("BEET_OLLAMA_MODEL") or None,
    )


def _parse_point(raw: str | None) -> tuple[float, float] | None:
    """"33.15,-117.35" → (33.15, -117.35); anything malformed is ignored."""
    try:
        lat, lng = (float(x) for x in (raw or "").split(","))
    except ValueError:
        return None
    return (lat, lng) if -90 <= lat <= 90 and -180 <= lng <= 180 else None
