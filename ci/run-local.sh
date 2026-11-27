#!/usr/bin/env bash
# Run the CI workflow (.github/workflows/ci.yml) locally on Ubuntu in Docker.
#
# Usage:  ci/run-local.sh [job ...]
#   jobs: lint | test | min-deps | package | all   (default: all)
#
# Env:    PYTHONS="3.11 3.12 3.13"   Python versions for the `test` job
#         NO_BUILD=1                 reuse the existing image (skip docker build)
#
# Not covered: the windows-latest leg of the test matrix (needs a Windows runner).
# Your working tree is copied into the container (minus .venv and caches), so
# uncommitted changes are tested and nothing is written back to your checkout.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
IMAGE=rca-ci-local

command -v docker >/dev/null || { echo "docker not found" >&2; exit 1; }

if [[ -z "${NO_BUILD:-}" ]]; then
  docker build -q -t "$IMAGE" - <<'DOCKERFILE'
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl tar \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
# Non-root, like the GitHub runner (root would hide file-permission failures).
RUN useradd -m runner
RUN mkdir -p /home/runner/.cache /home/runner/.pythons \n && chown -R runner:runner /home/runner
USER runner
ENV UV_PYTHON_INSTALL_DIR=/home/runner/.pythons UV_LINK_MODE=copy
WORKDIR /home/runner
DOCKERFILE
fi

# Keep uv's Python downloads + pip cache between runs.
docker volume create rca-ci-cache >/dev/null

MSYS_NO_PATHCONV=1 docker run --rm -t \
  -e PYTHONS="${PYTHONS:-3.11 3.12 3.13}" \
  -e CI=true \
  -v "$PWD:/src:ro" \
  -v rca-ci-cache:/home/runner/.cache \
  -v rca-ci-cache-py:/home/runner/.pythons \
  "$IMAGE" bash -c "tr -d '\r' < /src/ci/local-ci-container.sh | bash -s -- $*"
