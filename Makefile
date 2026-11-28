# The virtualenv and your data live outside iCloud Drive (~/.beet), so nothing
# about the people in your life syncs anywhere you didn't choose.
export UV_PROJECT_ENVIRONMENT := $(HOME)/.beet/venv
export UV_PYTHON := 3.12

.PHONY: dev demo test tunnel

dev:            ## Run Beet on http://localhost:8000
	uv run --env-file-if-exists .env python -m beet

demo:           ## Run a sample garden on :8001 (separate data, for screenshots)
	BEET_DATA_DIR=$(HOME)/.beet/demo BEET_DEMO=1 BEET_PORT=8001 uv run python -m beet

test:
	uv run pytest -q

tunnel:         ## Give Beet a public https URL so your phone can reach it
	cloudflared tunnel --url http://localhost:8000
