# The public demo in one container: PostgreSQL, the models and the web app, on fictional data
# (src/job_radar/demo). Nothing private can enter it: .dockerignore lets only the code through.
#
#   docker build -f demo/Dockerfile -t job-radar-demo .
#   docker run --rm -p 127.0.0.1:7860:7860 job-radar-demo
FROM pgvector/pgvector:0.8.7-pg17-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-17-postgis-3 ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

# Hosts such as Hugging Face run containers as user 1000.
RUN useradd --create-home --uid 1000 demo && mkdir /app && chown demo /app
USER demo
WORKDIR /app
ENV PATH=/app/.venv/bin:/usr/lib/postgresql/17/bin:$PATH \
    PGDATA=/app/pgdata \
    DATABASE_URL=postgresql://demo@localhost/demo?host=/tmp \
    RADAR_MODELS_DIR=/app/models \
    PYTHONUNBUFFERED=1

COPY --chown=demo pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project --python 3.12 --no-cache
# The heavy layer: kept apart, so that changing the code does not download it again.
COPY --chown=demo demo/get_models.py ./
RUN python get_models.py

COPY --chown=demo src ./src
RUN uv sync --locked --no-dev --python 3.12 --no-cache
COPY --chown=demo demo/start.sh ./
RUN initdb --username=demo --auth=trust --encoding=UTF8 --locale=C.UTF-8 > /dev/null \
 && ./start.sh load
EXPOSE 7860
CMD ["./start.sh", "serve"]
