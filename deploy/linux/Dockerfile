FROM ghcr.io/astral-sh/uv:0.12.5 AS uv
FROM python:3.13-slim AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /opt/anydoor/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache --no-python-downloads

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 ANYDOOR_BIND=0.0.0.0 ANYDOOR_DATABASE_URL=sqlite+aiosqlite:////data/catalog.db
WORKDIR /opt/anydoor/backend
RUN groupadd --gid 10001 anydoor && useradd --uid 10001 --gid 10001 --no-create-home anydoor && install -d -o anydoor -g anydoor -m 750 /data /data/files /data/logs /backups
COPY --from=dependencies /opt/anydoor/backend/.venv ./.venv
COPY backend/app ./app
COPY backend/migrations ./migrations
COPY backend/alembic.ini ./
COPY frontend/dist ../frontend/dist/
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
ENTRYPOINT ["/opt/anydoor/backend/.venv/bin/python", "-m", "app.serve"]
