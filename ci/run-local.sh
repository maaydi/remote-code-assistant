#!/usr/bin/env bash
# Run selected CI jobs locally, either with the project .venv or in Docker.
#
# Usage:  ci/run-local.sh [--local] [job ...]
#   jobs: lint | test | min-deps | package | all   (default: all)
#   --local: run lint/test with .venv/bin/python on this machine (all = lint + test)
#
# Env:    PYTHONS="3.11 3.12 3.13"   Python versions for the `test` job
#         NO_BUILD=1                 reuse the existing image (skip docker build)
#
# Not covered: the windows-latest leg of the test matrix (needs a Windows runner).
# Docker mode copies the working tree into the container (minus .venv and caches), so uncommitted changes are
# tested and nothing is written back to your checkout.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
IMAGE=rca-ci-local
LOCAL=0
if [[ "${1:-}" == "--local" ]]; then
  LOCAL=1
  shift
fi
JOBS=("$@"); [[ ${#JOBS[@]} -eq 0 ]] && JOBS=(all)

for job in "${JOBS[@]}"; do
  case "$job" in
    lint|test|min-deps|package|all) ;;
    *) echo "unknown job: $job (choose lint, test, min-deps, package, or all)" >&2; exit 2 ;;
  esac
done
if [[ ${#JOBS[@]} -gt 1 && " ${JOBS[*]} " == *" all "* ]]; then
  echo "all cannot be combined with individual jobs" >&2
  exit 2
fi

if [[ "$LOCAL" == 1 ]]; then
  if [[ ! -x .venv/bin/python ]]; then
    echo "local mode requires .venv/bin/python; create the project virtual environment first" >&2
    exit 2
  fi
  LOCAL_JOBS=()
  for job in "${JOBS[@]}"; do
    case "$job" in
      all)
        LOCAL_JOBS=(lint test)
        ;;
      lint|test) LOCAL_JOBS+=("$job") ;;
      *) echo "--local supports lint and test only (got: $job)" >&2; exit 2 ;;
    esac
  done

  PYTHON="$PWD/.venv/bin/python"
  rc=0
  for job in "${LOCAL_JOBS[@]}"; do
    echo; echo "::: $job (.venv)"
    if [[ "$job" == lint ]]; then
      if VENV_PYTHON="$PYTHON" bash -e -c '"$VENV_PYTHON" -m ruff check src tests && "$VENV_PYTHON" -m mypy'; then
        echo "lint: PASS"
      else
        echo "lint: FAIL"
        rc=1
      fi
    else
      if VENV_PYTHON="$PYTHON" bash -e -c '"$VENV_PYTHON" -m pytest --cov --cov-report=term-missing'; then
        echo "test: PASS"
      else
        echo "test: FAIL"
        rc=1
      fi
    fi
  done
  exit "$rc"
fi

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
RUN mkdir -p /home/runner/.cache /home/runner/.pythons && chown -R runner:runner /home/runner
USER runner
ENV UV_PYTHON_INSTALL_DIR=/home/runner/.pythons UV_LINK_MODE=copy
WORKDIR /home/runner
DOCKERFILE
fi

# Keep uv's Python downloads + pip cache between runs.
docker volume create rca-ci-cache >/dev/null
docker volume create rca-ci-cache-py >/dev/null

MSYS_NO_PATHCONV=1 docker run --rm -t \
  -e PYTHONS="${PYTHONS:-3.11 3.12 3.13}" \
  -e CI=true \
  -v "$PWD:/src:ro" \
  -v rca-ci-cache:/home/runner/.cache \
  -v rca-ci-cache-py:/home/runner/.pythons \
  "$IMAGE" bash -c 'set -euo pipefail; tr -d '\''\r'\'' < /src/ci/local-ci-container.sh | bash -s -- "$@"' rca-local-ci "${JOBS[@]}"
