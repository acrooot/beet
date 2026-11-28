"""`python -m beet` — start the server and print a one-click sign-in link."""

from __future__ import annotations

import logging

import uvicorn

from .app import create_app
from .config import load_settings
from .demo import seed_demo


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")
    settings = load_settings()
    app = create_app(settings)
    if settings.demo:
        seed_demo(app.state.brain)

    # The key rides in the URL fragment, which browsers never send to a server or tunnel.
    link = f"http://localhost:{settings.port}/#key={settings.token}"
    print(
        "\n  🌱 Beet is listening.\n"
        f"     Open: {link}\n"
        f"     Claude: {'on' if settings.ai_enabled else 'off (set ANTHROPIC_API_KEY in .env)'}"
        f" · SMS: {'on' if settings.sms_enabled else 'off'}"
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
