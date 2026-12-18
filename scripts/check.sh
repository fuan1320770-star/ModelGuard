#!/usr/bin/env bash
# Run the same quality gates as CI before pushing (macOS / Linux / Git Bash).
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ -x "$root/.venv/bin/python" ]; then
    python_bin="$root/.venv/bin/python"
elif [ -x "$root/.venv/Scripts/python.exe" ]; then
    python_bin="$root/.venv/Scripts/python.exe"
else
    python_bin="python3"
fi

gate() {
    echo
    echo "==> $1"
    shift
    "$@"
}

cd "$root/backend"
gate "Ruff lint" "$python_bin" -m ruff check .
gate "Ruff format check" "$python_bin" -m ruff format --check .
gate "pytest" "$python_bin" -m pytest

cd "$root/frontend"
gate "Frontend lint, typecheck, tests and build" npm run check

if command -v docker >/dev/null 2>&1; then
    gate "actionlint" docker run --rm --mount "type=bind,source=$root,target=/repo" -w /repo rhysd/actionlint:latest
else
    echo
    echo "Docker not found; skipped actionlint."
fi

echo
echo "All local gates passed."
