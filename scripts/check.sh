#!/usr/bin/env bash
# Checks of the repository: scripts/check.sh [lint|tests|all]
set -euo pipefail

mode="${1:-all}"
case "$mode" in
  lint | tests | all) ;;
  *)
    echo "usage: scripts/check.sh [lint|tests|all]" >&2
    exit 2
    ;;
esac

unset CDPATH
cd "$(dirname "${BASH_SOURCE[0]}")/.."

step() {
  local name="$1" status
  shift
  if "$@"; then
    echo "ok    $name"
  else
    status=$?
    echo "FAIL  $name (exit $status)"
    exit "$status"
  fi
}

tests() {
  uv run --frozen pytest -q --cov || return
  echo "total coverage: $(uv run --frozen coverage report --format=total)%"
}

step "uv sync" uv sync --frozen
if [ "$mode" != tests ]; then
  step "ruff check" uv run --frozen ruff check .
  step "ruff format" uv run --frozen ruff format --check .
fi
if [ "$mode" != lint ]; then
  step "pytest + coverage" tests
fi
