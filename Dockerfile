FROM python:3.11-slim

WORKDIR /srv

COPY pyproject.toml ./
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./

RUN pip install --no-cache-dir .

# Cloud Run injects PORT; request timeout policy lives in Cloud Run config
# (120s request / 60s BigQuery, brief Section 5).
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}
