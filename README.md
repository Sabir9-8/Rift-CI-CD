# Autonomous CI/CD Healing Agent (Rift-CI-CD)

An autonomous multi-agent Python CI/CD remediation service built on **LangGraph**, **Express + BullMQ + SQLite WAL**, and a **React 19** live-streaming dashboard. It ingests manual run requests or signed GitHub CI failure webhooks, inspects real `.github/workflows` and `pyproject.toml` configurations, executes tests inside an isolated sandbox (`local_venv` on Render or `--network=none` Docker containers), applies verified multi-file LLM/ruff patches, and creates policy-gated Pull Requests.

---

## Multi-Agent & Control Plane Architecture

```mermaid
flowchart TD
    UI["React 19 Dashboard (SSE Stream)"] -->|"Bearer Auth + POST /api/runs"| API["Express Control Plane"]
    Webhook["GitHub Webhooks (workflow_run / check_suite)"] -->|"HMAC SHA-256"| API
    API -->|"Enqueue (run_id)"| Queue["BullMQ + Redis"]
    API <-->|"SQLite WAL (/var/data/rift)"| DB["Persistent Run Store"]
    Queue --> Worker["Python Worker (rift.cli + LangGraph)"]

    subgraph LangGraph["5-Node LangGraph Remediation Loop"]
        Analyzer["1. RepoAnalyzerAgent\n(Permission Check, Clone, CI Parse)"] --> Runner["2. TestDiscoveryAgent\n(SandboxDriver: pytest / ruff / mypy)"]
        Runner -->|"Failed & Iter < Max"| Classifier["3. FailureClassifierAgent\n(JUnit XML, Tracebacks, Ruff, Mypy)"]
        Classifier --> Fixer["4. CodeRepairAgent\n(Ruff Safe Fix + Multi-File Diff + Rollback)"]
        Fixer --> Runner
        Runner -->|"Passed or Max Iter"| Publisher["5. GitPublishAgent\n(Strict PR Policy, Ephemeral Auth, Cleanup)"]
    end

    Worker --> LangGraph
```

---

## Key Capabilities & Safety Policies

* **Sandbox Adapter (`SANDBOX_DRIVER`):**
  * `local_venv` *(Render default)*: per-run isolated `.rift-venv` (`uv` / `venv`), scrubbed child environment (zero tokens/API keys), `setrlimit` caps, and process-group teardown on timeout/cancellation.
  * `docker`: ephemeral `--network=none`, `--read-only`, `--cap-drop=ALL`, non-root containers using `docker/sandbox.Dockerfile`.
* **CI-Aware Discovery & Diff Repairs:** Parses `.github/workflows/*.y*ml`, `pyproject.toml`, `pytest.ini`, `tox.ini`, and `requirements*.txt`; classifies failures from JUnit XML, pytest tracebacks, `ruff` JSON, and `mypy`; applies `ruff --fix` (safe rules) and multi-file search/replace or unified-diff edits (`google-genai` / `openai>=1.0.0`) gated by AST syntax and regression checks.
* **Git & PR Governance (`branch_mode`, `pr_policy`):**
  * Default `branch_mode=per_run` creates `rift/fix-<run_id[:8]>` branches without `--force` (`hackathon` opt-in creates `TEAM_LEADER_AI_Fix`).
  * Default `pr_policy=strict` pushes and creates PRs only when checks pass (`draft_on_fail` opt-in opens Draft PRs).
  * Ephemeral `http.extraheader` git auth never persists tokens to `.git/config`, and workspaces clean up automatically in `finally`.

---

## Local Development Setup

### Prerequisites
* **Node.js:** 20+
* **Python:** 3.11+ (`uv` optional for faster isolated sandbox venvs)
* **Git:** Installed and available in `PATH`

### 1. Install Dependencies
```bash
# Python dependencies (use a virtualenv)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Backend & Frontend dependencies
cd backend && npm ci
cd ../frontend && npm ci
cd ..
```

### 2. Configure `backend/.env`
Copy [backend/.env.example](file:///Users/mdsabir/Rift-CI-CD/backend/.env.example) to `backend/.env` (gitignored) and set at minimum `RIFT_API_KEY` (or `RIFT_ALLOW_UNAUTHENTICATED_DEV=true` for local dev only) plus optional `GITHUB_TOKEN`, `GEMINI_API_KEY` / `OPENAI_API_KEY`, and `REDIS_URL` (leave empty locally to use the bounded in-memory queue fallback).

### 3. Run Locally
```bash
# Terminal 1 - Backend
cd backend && node server.js

# Terminal 2 - Frontend
cd frontend && npm run dev
```
Open `http://localhost:5173`, enter your `Rift API Key` (matching `RIFT_API_KEY`), and submit a GitHub repository URL.

---

## Verification & Testing

```bash
# Python unit & regression suites
python3 -m pytest tests/ -v

# Backend API security, concurrency, SQLite, SSE, and webhook tests
cd backend && npm test

# Frontend lint and production build
cd frontend && npm run lint && npm run build
```

See [DEPLOY.md](file:///Users/mdsabir/Rift-CI-CD/DEPLOY.md) for Render Blueprint (`render.yaml`) and Docker deployment instructions.
