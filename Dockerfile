FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY app ./app

# Install gosu for runtime UID/GID switching
RUN apt-get update && apt-get install -y --no-install-recommends gosu && rm -rf /var/lib/apt/lists/*

# Create collector user with default IDs (can be overridden at runtime via PUID/PGID)
RUN groupadd -g 1000 collector && useradd -u 1000 -g collector -m collector && mkdir /data && chown collector:collector /data

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ARG APP_VERSION
ENV DATA_DIR=/data PORT=8080 APP_VERSION=${APP_VERSION}
EXPOSE 8080
VOLUME /data

ENTRYPOINT ["/entrypoint.sh"]
CMD [".venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
