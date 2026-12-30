FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim

# Without this, Python block-buffers stdout when it isn't a TTY (always true
# under docker, and doubly so wrapped in watchfiles' subprocess) instead of
# line-buffering it - `docker compose logs` then looks frozen on whatever the
# last flushed chunk was ("scrape_source"...) and dumps everything else in one
# burst once the buffer fills or the process exits. Doesn't affect Logfire's
# own cloud export (separate channel, unbuffered already) - only the raw
# console/`docker compose logs` view.
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# The default image is the production one: runtime dependencies only. docker-compose.override.yml
# (the dev setup, loaded automatically) passes an empty value to also install pytest/ruff/watchfiles.
ARG UV_SYNC_FLAGS="--no-dev"

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project ${UV_SYNC_FLAGS}

COPY app ./app
RUN uv sync --frozen ${UV_SYNC_FLAGS}

# Run the installed environment directly: `uv run` would re-sync (and fetch dev dependencies) on start.
ENV PATH="/app/.venv/bin:$PATH"

CMD ["python", "-m", "app.bot.main"]
