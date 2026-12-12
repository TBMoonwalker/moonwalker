#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV_DIR="$ROOT_DIR/.venv"
PYTHON_BIN="$VENV_DIR/bin/python"
FAILURES=0
RESULTS=()

source "$ROOT_DIR/scripts/node_runtime.sh"
check_frontend_runtime

if [ ! -x "$PYTHON_BIN" ]; then
    source "$ROOT_DIR/scripts/python_runtime.sh"
    bootstrap_python="$(find_python_runtime "$ROOT_DIR/.python-version")"
    "$bootstrap_python" -m venv "$VENV_DIR"
fi

"$ROOT_DIR/scripts/install_python_dependencies.sh" \
    "$PYTHON_BIN" \
    "$ROOT_DIR/backend/requirements-dev.txt"
"$PYTHON_BIN" -m pip check

npm --prefix "$ROOT_DIR/frontend" ci --ignore-scripts

run_step() {
    local name="$1"
    shift
    "$@"
    local status=$?
    if [ $status -eq 0 ]; then
        RESULTS+=("PASS: ${name}")
    else
        RESULTS+=("FAIL: ${name}")
        FAILURES=$((FAILURES + 1))
    fi
    return 0
}

set +e
run_step "Backend format (ruff format --check)" "$PYTHON_BIN" -m ruff format --check "$ROOT_DIR/backend"
run_step "Backend lint (ruff)" "$PYTHON_BIN" -m ruff check "$ROOT_DIR/backend"
run_step "Backend import sort (isort --check-only)" "$PYTHON_BIN" -m isort --profile black --check-only "$ROOT_DIR/backend"
run_step "Backend type check (mypy)" env MYPYPATH="$ROOT_DIR/backend" "$PYTHON_BIN" -m mypy --config-file "$ROOT_DIR/mypy.ini" "$ROOT_DIR/backend"
run_step "Guardrail: strategy/indicator + commented blocks" "$PYTHON_BIN" "$ROOT_DIR/scripts/check_backend_guardrails.py"
run_step "Dependency lock policy" "$PYTHON_BIN" "$ROOT_DIR/scripts/check_dependency_locks.py"
# Per-run isolated test artifacts: mktemp -d creates an unpredictable dir
# (no fixed /tmp path to collide with or have pre-planted); the EXIT trap
# removes it. Mirrors backend/tests/conftest.py's per-run temp-dir pattern.
# Check the scratch base BEFORE creating anything (a rejection must not leak
# a mktemp dir): the chars Tortoise's urlparse drops (# ? tab CR LF) would
# truncate or rewrite the SQLite path. These lines run under `set +e`, so
# failures exit explicitly instead of falling back to root-level paths.
case "${TMPDIR:-/tmp}" in
    *'#'*|*'?'*|*$'\t'*|*$'\r'*|*$'\n'*)
        echo "❌ TMPDIR contains characters SQLite URLs cannot carry (# ? TAB CR LF); refusing." >&2
        exit 1
        ;;
esac
TEST_DB_DIR=$(mktemp -d "${TMPDIR:-/tmp}/moonwalker-test.XXXXXX") || {
    echo "❌ Cannot create the per-run test directory; check TMPDIR." >&2
    exit 1
}
# Arm cleanup before anything can fail past this point: bash skips the EXIT
# trap on untrapped fatal signals, and a failed resolution below must not
# leak the dir. Exit with the conventional signal status so an interrupted
# run stays red. SIGKILL is inherently uncleanable.
trap 'rm -rf "$TEST_DB_DIR"' EXIT
trap 'rm -rf "$TEST_DB_DIR"; exit 130' INT
trap 'rm -rf "$TEST_DB_DIR"; exit 143' TERM
trap 'rm -rf "$TEST_DB_DIR"; exit 129' HUP
# Resolve to the physical path: a TMPDIR traversing a symlink followed by `..`
# would otherwise make lexical consumers (coverage.py) and the filesystem
# disagree. CDPATH is cleared: bash's cd echoes a directory it found via
# CDPATH, which would corrupt the captured path. The temp var keeps the
# mktemp-era value for the traps if resolution fails.
_CI_RESOLVED=$(CDPATH='' cd -P "$TEST_DB_DIR" && pwd -P) || {
    echo "❌ Cannot resolve the per-run test directory physically." >&2
    exit 1
}
TEST_DB_DIR=$_CI_RESOLVED
BACKEND_COVERAGE_JSON="$TEST_DB_DIR/backend-coverage.json"
# The scratch path must resolve to the exact directory we created: the pinned
# parser can rewrite a URL built from a hostile TMPDIR (e.g. @ [ ] trigger
# userinfo quoting); refuse anything that does not resolve exactly.
TEST_DB_URL="sqlite://$TEST_DB_DIR/test.sqlite"
if ! "$PYTHON_BIN" -c "
import sys
from tortoise.backends.base.config_generator import expand_db_url
sys.exit(0 if expand_db_url(sys.argv[1])['credentials']['file_path'] == sys.argv[2] else 1)
" "$TEST_DB_URL" "$TEST_DB_DIR/test.sqlite"; then
    echo "❌ The SQLite URL does not resolve to the per-run scratch directory; refusing." >&2
    exit 1
fi
run_step "Backend tests + coverage (pytest)" env \
    MOONWALKER_DB_URL="$TEST_DB_URL" \
    COVERAGE_FILE="$TEST_DB_DIR/.coverage" \
    PYTEST_ASYNCIO_MODE=auto \
    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    "$PYTHON_BIN" "$ROOT_DIR/scripts/run_pytest.py" \
    -p pytest_asyncio.plugin \
    -p pytest_cov.plugin \
    --cov-branch \
    --cov="$ROOT_DIR/backend" \
    --cov-report="term:skip-covered" \
    --cov-report="json:$BACKEND_COVERAGE_JSON" \
    "$ROOT_DIR/backend/tests"
run_step "Backend coverage ratchet" \
    "$PYTHON_BIN" \
    "$ROOT_DIR/scripts/check_coverage_thresholds.py" \
    "$BACKEND_COVERAGE_JSON"
run_step "Frontend type check (vue-tsc)" npm --prefix "$ROOT_DIR/frontend" run type-check
run_step "Frontend legacy + rendered tests" npm --prefix "$ROOT_DIR/frontend" run test
run_step "Frontend coverage ratchet" npm --prefix "$ROOT_DIR/frontend" run test:coverage
if [ -L "$ROOT_DIR/frontend/dist" ]; then
    echo "❌ frontend/dist is a symlink. Aborting CI build." >&2
    echo "   Refusing to build into an external directory (Vite would empty its target)." >&2
    exit 1
fi
run_step "Frontend build (vite)" npm --prefix "$ROOT_DIR/frontend" run build-only
if [ "${MOONWALKER_RUN_E2E:-0}" = "1" ]; then
    run_step "Frontend dry-run E2E (Playwright)" \
        npm --prefix "$ROOT_DIR/frontend" run test:e2e
else
    RESULTS+=("SKIP: Frontend dry-run E2E (set MOONWALKER_RUN_E2E=1)")
fi
# Time-boxed audit exemption (2026-12-11, see TODOS.md "orjson 3.13.0"):
# orjson 3.13.0 carries four unpatched advisories with no fixed upstream
# release, and ccxt 4.5.96 hard-requires orjson, so the pin cannot leave
# the lock. The runtime is mitigated instead: meteorjson[orjson] installs
# a startup import hook that redirects every `import orjson` (including
# ccxt's) to Trail of Bits' patched fork, making the pinned orjson binary
# unreachable at runtime. These ignores cover only the four known orjson
# advisory IDs; every other vulnerability still fails the gate. Review on
# any of: upstream orjson ships fixes, ccxt drops orjson, or the fork's
# maintenance window closes (2027-05-31). If OSV publishes additional
# orjson advisory IDs, extend this list only after re-verifying the
# runtime mitigation still covers them.
run_step "Python dependency audit" \
    "$PYTHON_BIN" -m pip_audit \
    --disable-pip \
    --progress-spinner off \
    --strict \
    --ignore-vuln PYSEC-2026-4403 \
    --ignore-vuln PYSEC-2026-4404 \
    --ignore-vuln PYSEC-2026-4405 \
    --ignore-vuln PYSEC-2026-4406 \
    --requirement "$ROOT_DIR/backend/requirements-dev.txt"
run_step "npm vulnerability audit" npm --prefix "$ROOT_DIR/frontend" audit --audit-level=high
run_step "npm registry signatures" npm --prefix "$ROOT_DIR/frontend" audit signatures
set -e

echo "-----"
echo "CI Summary"
for line in "${RESULTS[@]}"; do
    echo "$line"
done
echo "-----"

if [ $FAILURES -gt 0 ]; then
    echo "${FAILURES} check(s) failed."
    exit 1
fi

echo "All checks passed."
exit 0
