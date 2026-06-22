# Search Typeahead — application image.
# Single-stage, slim Python base. PostgreSQL and the Redis cache nodes run as
# separate containers (see docker-compose.yml); this image is ONLY the FastAPI app.
FROM python:3.12-slim

# - PYTHONUNBUFFERED: logs (the [startup]/[db]/[cache] lines) stream immediately.
# - PYTHONDONTWRITEBYTECODE: no stray .pyc in the container layer.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install deps first (their own layer) so code edits don't bust the pip cache.
# psycopg2-binary ships a wheel, so no build toolchain / libpq-dev is needed.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# App code + the committed dataset (auto-seeded into PostgreSQL on first boot).
COPY backend/ ./backend/
COPY frontend/ ./frontend/
COPY data/search_queries_export.csv ./data/search_queries_export.csv

EXPOSE 8000

# 0.0.0.0 so the port is reachable from outside the container.
CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000"]
