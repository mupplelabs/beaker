FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
  PYTHONUNBUFFERED=1 \
  DATA_DIR=/data \
  DATABASE_URL=sqlite+aiosqlite:////data/beaker.db

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY plugins ./plugins
COPY scripts ./scripts
COPY docs ./docs
COPY THIRD_PARTY_NOTICES.md README.md ./

RUN mkdir -p /data/uploads /data/backups /data/custom_themes/assets /data/custom_tools /data/custom_distributors

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')" || exit 1

CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
