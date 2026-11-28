"""`python -m beet` starts the server and prints a one-click sign-in link.

`python -m beet geocode` resolves coordinates for any place still missing them
(for example, places carried over from before the places graph existed).

`python -m beet export [path.zip]` writes your life archive (JSON + a Markdown dossier per person).
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime

import uvicorn

from .app import create_app
from .config import load_settings
from .demo import seed_demo


def geocode() -> None:
    app = create_app(load_settings())
    resolver = app.state.brain.places
    if resolver.geocoder is None:
        sys.exit("Geocoding is off (BEET_GEOCODER=off).")
    pending = len(resolver.store.places(geocoded=False))
    print(f"Geocoding {pending} place(s)…", flush=True)
    print(f"Resolved {resolver.backfill()} of {pending}.", flush=True)


def export(path: str | None) -> None:
    from pathlib import Path

    from .archive import build_zip
    from .store import Store

    settings = load_settings()
    out = Path(path or f"beet-archive-{datetime.now():%Y-%m-%d}.zip").expanduser()
    out.write_bytes(build_zip(Store(settings.db_path), settings.data_dir / "photos"))
    print(f"Wrote {out} ({out.stat().st_size // 1024} KB).", flush=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")
    if sys.argv[1:] == ["geocode"]:
        return geocode()
    if sys.argv[1:2] == ["export"]:
        return export(sys.argv[2] if len(sys.argv) > 2 else None)

    settings = load_settings()
    app = create_app(settings)
    if settings.demo:
        seed_demo(app.state.brain)
    reader = app.state.brain.reader
    if hasattr(reader, "warm"):
        reader.warm()
    reader_label = f"{type(reader).__name__.removesuffix('Reader').lower()} ({reader.model})" if reader else \
        "offline rules (set ANTHROPIC_API_KEY or BEET_OLLAMA_MODEL for a model)"

    # The key rides in the URL fragment, which browsers never send to a server or tunnel.
    link = f"http://localhost:{settings.port}/#key={settings.token}"
    print(
        "\n  🌱 Beet is listening.\n"
        f"     Open: {link}\n"
        f"     Reader: {reader_label}\n"
        f"     SMS: {'on' if settings.sms_enabled else 'off'}"
        f" · Geocoding: {'off' if settings.geocoder == 'off' or settings.demo else 'on'}"
        f" · Data: {settings.db_path}\n",
        flush=True,
    )
    # Fly's proxy connects from its own network, so trust its forwarded headers when hosted.
    uvicorn.run(
        app, host=settings.host, port=settings.port, log_level="warning",
        proxy_headers=True, forwarded_allow_ips="*" if settings.hosted else "127.0.0.1",
    )


if __name__ == "__main__":
    main()
