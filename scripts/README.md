# Scripts

Utility scripts for local development, frontend bundling, and release
verification. Run all scripts from the repository root (each script resolves
`ROOT_DIR` relative to itself).

## Setup & bundling

| Script | Purpose |
| --- | --- |
| `bootstrap.sh` | Create `.venv` (Python 3.11+), install the editable backend package (`pip install -e .`), and install `frontend/` npm dependencies. |
| `build_frontend.py` | Build the React Workbench (`npm run build`) and sync `frontend/dist/` into `backend/agent_mission_control/static/ui/`. Pass `--copy-only` to sync an existing build without re-running `npm run build`. |

## Local development servers

| Script | Purpose |
| --- | --- |
| `dev-start.sh` | Start both the FastAPI backend (`AMC_PORT`, default `8000`) and Vite frontend (`AMC_UI_PORT`, default `5173`) with prerequisite checks, auto-bootstrap, free-port selection, health checks, and `.run/*.pid` tracking. |
| `dev-status.sh` | Check running services tracked in `.run/*.pid` and probe the backend (`/api/health`) and frontend endpoints. |
| `dev-stop.sh` | Stop services tracked in `.run/*.pid` and remove the `.run/` directory. |
| `dev-backend.sh` | Run the FastAPI backend (`agent_mission_control.api.app:app`) directly in the foreground on `127.0.0.1:8000` with `--reload`. |
| `dev-frontend.sh` | Run the Vite dev server directly in the foreground on `127.0.0.1:5173`. |
| `dev-static.sh` | Run the FastAPI backend (`agent_mission_control.api.app:app`) on `127.0.0.1:8000` with `--reload` to serve the bundled Workbench UI from `backend/agent_mission_control/static/ui/` (run `python3 scripts/build_frontend.py` first). |

## Verification

| Script | Purpose |
| --- | --- |
| `verify.sh` | Run `python -m compileall backend/agent_mission_control` and `npm run build` in `frontend/`. |
| `smoke_wheel.py` | Verify a built `agent-mission-control` wheel in an isolated venv with `node`/`npm` stripped from `PATH`, confirming bundled UI assets, `amc --help`, `amc doctor`, `amc start`/`status`/`stop`, `/api/health`, `/`, and `/api/config/storage`. |
