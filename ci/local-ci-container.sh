#!/usr/bin/env bash
# Runs inside the container started by ci/run-local.sh. Mirrors .github/workflows/ci.yml.
set -euo pipefail

JOBS=("$@"); [[ ${#JOBS[@]} -eq 0 ]] && JOBS=(all)
want() { [[ " ${JOBS[*]} " == *" all "* || " ${JOBS[*]} " == *" $1 "* ]]; }

# Fresh copy of the working tree (like actions/checkout), without host-only artifacts.
WORK=$HOME/work
rm -rf "$WORK"; mkdir -p "$WORK"
tar -C /src --exclude=.venv --exclude=__pycache__ --exclude='*.egg-info' \
    --exclude=build --exclude=dist --exclude=.pytest_cache --exclude=.mypy_cache \
    --exclude=.ruff_cache --exclude=.coverage -cf - . | tar -C "$WORK" -xf -
cd "$WORK"
git config --global --add safe.directory "$WORK"

declare -A RESULT
ORDER=()
step() {  # step <name> <cmd...>
  local name=$1; shift
  ORDER+=("$name")
  echo; echo "::: $name"
  # Separate bash process: `set -e` is ignored for functions called from an `if`.
  if bash -e -c '"$@"' _ "$@"; then RESULT[$name]=PASS; else RESULT[$name]=FAIL; return 1; fi
}

venv() {  # venv <dir> <python-version>
  uv venv --seed --quiet --python "$2" "$1"
}

job_lint() (
  set -e; venv "$HOME/venvs/lint" 3.12; . "$HOME/venvs/lint/bin/activate"
  python -m pip install -q -e ".[dev]"
  ruff check src tests
  mypy
)

job_test() (  # job_test <py>
  set -e; venv "$HOME/venvs/test-$1" "$1"; . "$HOME/venvs/test-$1/bin/activate"
  python -m pip install -q -e ".[dev]"
  python -m pytest --cov --cov-report=term-missing
)

job_min_deps() (
  set -e; venv "$HOME/venvs/min" 3.11; . "$HOME/venvs/min/bin/activate"
  python -m pip install -q -c ci/constraints-min.txt -e ".[dev]"
  python -m pytest
)

job_package() (
  set -e; venv "$HOME/venvs/pkg" 3.12; . "$HOME/venvs/pkg/bin/activate"
  python -m pip install -q build
  python -m build
  export RUNNER_TEMP; RUNNER_TEMP=$(mktemp -d)
  python -m venv "$RUNNER_TEMP/clean"
  "$RUNNER_TEMP/clean/bin/pip" install -q dist/*.whl
  expected=$(python -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])")
  actual=$("$RUNNER_TEMP/clean/bin/rca" --version)
  echo "expected $expected, got: $actual"
  test "$actual" = "remote-code-assistant $expected"
  "$RUNNER_TEMP/clean/bin/rca" --help > /dev/null
)

export -f venv job_lint job_test job_min_deps job_package

rc=0
want lint     && { step lint job_lint || rc=1; }
if want test; then
  for py in $PYTHONS; do step "test (py$py)" job_test "$py" || rc=1; done
fi
want min-deps && { step "test (min deps)" job_min_deps || rc=1; }
if want package; then
  if [[ " ${JOBS[*]} " == *" all "* && $rc -ne 0 ]]; then
    echo; echo "::: package skipped (needs lint, test, min-deps to pass)"
  else
    step package job_package || rc=1
  fi
fi

echo; echo "=============== SUMMARY ==============="
for n in "${ORDER[@]}"; do printf '%-20s %s\n' "$n" "${RESULT[$n]}"; done
exit $rc
