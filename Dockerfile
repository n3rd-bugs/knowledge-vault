# Knowledge Vault HTTP services (kb-mcp / kb-rest / kb-web) — one image, command selects the app.
# The worker/consolidator stay on the host (systemd) — they need ~/kb and the GPU.
FROM python:3.12-slim

# uv for fast, reproducible installs (matches the host toolchain).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# age provides `age-keygen`, which the owner-only web backup-setup surface runs
# in-container to generate the recovery keypair (kbcore.offsite_config). The
# encryption itself runs HOST-side in scripts/offsite.sh. Placed before the deps
# copy so it stays layer-cached across source changes.
RUN apt-get update \
    && apt-get install -y --no-install-recommends age \
    && rm -rf /var/lib/apt/lists/*

# Install deps first (layer-cached), then the source. --no-dev: no pytest/ruff in the image.
# The cache mount keeps what uv has downloaded, the build backend too, for the next build.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

# vendor has the vocabulary that kbcore.chunk loads at import. It was downloaded here in every
# build until 2026-12-26, when that took two minutes on a busy line.
COPY src ./src
COPY vendor ./vendor
COPY PLAN.md ./
# The services run as KB_UID, not as root. COPY keeps the checkout's modes, so a repository
# cloned under a strict umask gave an image whose code they could not read (2026-12-21).
RUN chmod -R a+rX src vendor PLAN.md pyproject.toml uv.lock
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

# The running containers have no external DNS, so the vocabulary has to load without a network.
RUN --network=none python -c "import kbcore.chunk"

# Container-private bind is deliberate and safe (only the tunnel on kbnet + published
# loopback ports reach it); gate it behind the explicit override so the default
# host posture still refuses 0.0.0.0.
ENV KB_BIND=0.0.0.0 \
    KB_ALLOW_ANY_BIND=true

# Overridden per-service in docker-compose (kbmcp.server / kbrest.server / kbweb.server).
CMD ["python", "-m", "kbmcp.server"]
