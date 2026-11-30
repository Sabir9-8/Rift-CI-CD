# Ephemeral Python Execution Sandbox Image (for SANDBOX_DRIVER=docker)
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv pytest ruff mypy

RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/sh sandbox \
    && mkdir -p /workspace /rift-venv \
    && chown -R sandbox:sandbox /workspace /rift-venv

WORKDIR /workspace
USER sandbox

ENV HOME=/tmp \
    TMPDIR=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
