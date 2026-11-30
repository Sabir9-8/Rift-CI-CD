# RiftAgent Dockerfile (Render & Docker-compatible deployment)

# Node 22 LTS runtime source (required by better-sqlite3 >=22 & ioredis >=20)
FROM node:22-bookworm-slim AS node-runtime

# Build stage for frontend
FROM node:22-alpine AS frontend-builder

WORKDIR /app/frontend

COPY frontend/package*.json ./
COPY frontend/vite.config.js ./
COPY frontend/index.html ./
COPY frontend/eslint.config.js ./
COPY frontend/src ./src
COPY frontend/public ./public

RUN npm ci && npm run build

# Production stage (Python 3.11 + Node 22 LTS on Debian Bookworm)
FROM python:3.11-slim

COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Install git, curl, build tools (for native SQLite), gosu (privilege drop), and gh CLI
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl git ca-certificates gnupg make g++ gosu \
    && mkdir -p -m 755 /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
       > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy backend files & install deterministic dependencies
COPY backend/package*.json ./
COPY backend/server.js ./
COPY backend/middleware ./middleware
COPY backend/db ./db
COPY backend/queue ./queue
COPY backend/workers ./workers
COPY backend/routes ./routes
RUN npm ci --omit=dev

# Copy Python files & install dependencies + uv for fast isolated venvs
COPY requirements.txt .
COPY rift ./rift
RUN pip install --no-cache-dir -r requirements.txt uv

# Copy built frontend
COPY --from=frontend-builder /app/frontend/dist ./frontend/dist

# Non-root service user + runtime directories & entrypoint for Render Persistent Disk
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/sh appuser \
    && mkdir -p /var/data/rift /tmp/rift/runs \
    && chown -R appuser:appuser /app /var/data/rift /tmp/rift

COPY docker/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENV PORT=3002 \
    PYTHONPATH=. \
    NODE_ENV=production \
    SANDBOX_DRIVER=local_venv \
    PR_POLICY=strict \
    BRANCH_MODE=per_run \
    SQLITE_PATH=/var/data/rift/rift.db \
    RIFT_RUNS_DIR=/tmp/rift/runs

EXPOSE 3002

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["node", "server.js"]
