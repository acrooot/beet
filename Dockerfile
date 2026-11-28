FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv

WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY beet ./beet

# The database and key live on a mounted volume at /data.
ENV PATH=/opt/venv/bin:$PATH BEET_DATA_DIR=/data BEET_HOST=0.0.0.0 BEET_PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-m", "beet"]
