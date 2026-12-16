# Production image for the Percival API and worker (design.md D10).
# The same image runs three roles, selected by the compose `command`:
#   API:     uvicorn percival.app:app --host 0.0.0.0 --port 8000  (default CMD)
#   worker:  arq percival.platform.queue.WorkerSettings
#   migrate: alembic upgrade head && python scripts/bootstrap_storage.py

FROM python:3.12-slim AS builder

WORKDIR /build
COPY pyproject.toml constraints.txt ./
COPY src ./src
# constraints.txt pins every dependency to the versions the test suite ran
# against; without it pip would install whatever is newest on build day.
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -c constraints.txt .

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

RUN useradd --create-home --shell /usr/sbin/nologin percival
WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
# Alembic + operational scripts run from the repo tree, not the installed
# package -- alembic.ini's script_location points at ./alembic.
COPY alembic.ini ./
COPY alembic ./alembic
COPY scripts ./scripts
COPY src ./src

USER percival
EXPOSE 8000

CMD ["uvicorn", "percival.app:app", "--host", "0.0.0.0", "--port", "8000"]
