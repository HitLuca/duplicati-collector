FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY app ./app

ARG PUID=1000
ARG PGID=1000
RUN groupadd -g ${PGID} collector && useradd -u ${PUID} -g collector -m collector && mkdir /data && chown collector:collector /data
USER collector

ENV DATA_DIR=/data PORT=8080
EXPOSE 8080
VOLUME /data

CMD [".venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
