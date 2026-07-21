# Percival

API-first clinical documentation & AI medical-scribe platform — Lonco Biotech SpA.

Transcribes clinic consultations (streaming or batch, Spanish-first), generates structured
clinical notes with full provenance to the source transcript, and maps consultation data
into client-defined report formats via API.

## Development

Requirements: Python 3.12+, Windows (portable dev stack) or Docker.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"

# Start local Postgres/Redis/MinIO (portable, no Docker/admin needed)
powershell -File scripts/devstack.ps1 up

# Run the API
.venv\Scripts\uvicorn percival.app:app --reload

# Tests / lint / types
.venv\Scripts\python -m pytest
.venv\Scripts\ruff check .
.venv\Scripts\mypy
```

Project specification lives in `openspec/` (proposal, design, capability specs, tasks).
Business docs in `docs/`.
