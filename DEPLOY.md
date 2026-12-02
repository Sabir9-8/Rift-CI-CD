# RiftAgent Deployment Configuration (Render Production Architecture)

## Overview

Rift-CI-CD runs as a decoupled remediation service:
- **Frontend (`riftagent-frontend`):** React 19 + Vite static SPA consuming `POST /api/runs` and live SSE `/api/runs/:runId/events`.
- **Backend Control Plane & Worker (`riftagent-backend`):** Express API + in-container BullMQ worker backed by **Render Key Value (Redis)** and a **SQLite WAL database** on a Render Persistent Disk (`/var/data/rift`).
- **Execution Sandbox (`SANDBOX_DRIVER`):** Uses `local_venv` by default on Render (isolated per-run `.rift-venv`, scrubbed environment, `ulimit` and process-group teardown), or `docker` (`--network=none` ephemeral containers via `docker/sandbox.Dockerfile`) on Docker-capable VMs.

---

## Option 1: Render Blueprint (`render.yaml`) [Recommended]

1. Deploy directly from [render.yaml](file:///Users/mdsabir/Rift-CI-CD/render.yaml):
   - **`riftagent-redis`** (`type: keyvalue`, `maxmemoryPolicy: noeviction`, internal-only `ipAllowList: []`) automatically supplies `REDIS_URL` for BullMQ and SSE Pub/Sub.
   - **`riftagent-backend`** (`runtime: docker` using [Dockerfile](file:///Users/mdsabir/Rift-CI-CD/Dockerfile), providing **Node 22 LTS + Python 3.11 + `uv` + `gh`**, with Persistent Disk `rift-data` mounted at `/var/data/rift`, `healthCheckPath: /api/health`, and `docker-entrypoint.sh` ensuring writable disk permissions before dropping to non-root `appuser`):
     - `NODE_ENV=production`
     - `PORT=3002`
     - `PYTHONPATH=.`
     - `SANDBOX_DRIVER=local_venv`
     - `PR_POLICY=strict` *(skips PR creation if tests fail; set `draft_on_fail` to open Draft PRs)*
     - `BRANCH_MODE=per_run` *(creates `rift/fix-<run_id>` branches without `--force`; set `hackathon` for `TEAM_LEADER_AI_Fix`)*
     - `SQLITE_PATH=/var/data/rift/rift.db`
     - `RIFT_RUNS_DIR=/tmp/rift/runs`
     - `WORKER_CONCURRENCY=2`
     - `ALLOWED_ORIGINS=https://rift-ci-cd-backend.onrender.com,https://rift-ci-cd-sigma.vercel.app,https://riftagent-frontend.onrender.com`
     - `RIFT_API_KEY` *(strong random Bearer token required for `/api/runs*`)*
     - `REDIS_URL` *(wired automatically from `riftagent-redis`; or set `RIFT_ALLOW_MEMORY_QUEUE_PROD=true` and `SQLITE_PATH=/tmp/rift/rift.db` when running on Render free tier without Redis/Disk)*
     - `GITHUB_TOKEN`, `GITHUB_WEBHOOK_SECRET`, `GEMINI_API_KEY`, `OPENAI_API_KEY` *(optional secrets via Render Environment)*
   - **`riftagent-frontend`** (Static Site with `/* -> /index.html` SPA rewrite for `/dashboard`):
     - `VITE_API_URL=https://rift-ci-cd-backend.onrender.com`

---

## Option 2: All-in-One Docker Deployment

Build and run the production service container (non-root `appuser` with Node, Python, `uv`, and `gh`):

```bash
docker build -t riftagent:prod .
docker run -p 3002:3002 \
  -v rift_data:/var/data/rift \
  -e RIFT_API_KEY=change-me \
  -e REDIS_URL=redis://host.docker.internal:6379 \
  -e ALLOWED_ORIGINS=http://localhost:3002 \
  -e GITHUB_TOKEN=your_pat \
  -e GEMINI_API_KEY=your_key \
  riftagent:prod
```

If running on a Docker-enabled host where you also want `SANDBOX_DRIVER=docker` (`--network=none` ephemeral containers), build the sandbox image:

```bash
docker build -f docker/sandbox.Dockerfile -t riftagent-sandbox:latest .
```

---

## Environment Variables Reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `PORT` | Yes | `3002` | Express HTTP port |
| `RIFT_API_KEY` | Yes (prod) | — | Bearer / `X-API-Key` secret guarding API routes |
| `REDIS_URL` | Yes (prod) | — | Redis URL for BullMQ queue & SSE Pub/Sub |
| `SQLITE_PATH` | Yes | `/var/data/rift/rift.db` | SQLite WAL file path on Render Persistent Disk |
| `ALLOWED_ORIGINS` | Yes (prod) | — | Comma-separated CORS origin allowlist |
| `ALLOWED_REPO_OWNERS` | Recommended | — | Optional GitHub owner allowlist for multi-tenant safety |
| `SANDBOX_DRIVER` | No | `local_venv` | `local_venv` (Render default) or `docker` |
| `PR_POLICY` | No | `strict` | `strict` (PR only when tests pass) or `draft_on_fail` |
| `BRANCH_MODE` | No | `per_run` | `per_run` (`rift/fix-<id>`) or `hackathon` |
| `GITHUB_WEBHOOK_SECRET` | Optional | — | HMAC SHA-256 secret for `POST /api/webhooks/github` |
| `GITHUB_TOKEN` | Optional | — | GitHub token (`repo` scope) for cloning & PR creation |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` | Optional | — | LLM provider keys (`google-genai` / `openai>=1.0.0`) |

---

## GitHub Webhook Configuration

Point repository `workflow_run` / `check_suite` webhooks to:
- **Payload URL:** `https://<your-backend-host>/api/webhooks/github`
- **Content type:** `application/json`
- **Secret:** Value matching `GITHUB_WEBHOOK_SECRET`

Rift verifies `X-Hub-Signature-256`, ignores its own `rift/fix-*` and `*_AI_Fix` branches, and deduplicates runs by `(repo_url, head_sha)`.
