default: qa

uv_run := if path_exists(".venv/bin/python") == "true" { "uv run --no-sync --frozen" } else { "uv run --frozen" }
py_jobs := env("CALIBRE_CORE_PY_JOBS", "2")

# --- QA (quality assurance) -------------------------------------------------------

# The gate: every check at once, every failure named. Each PID is waited on by itself (a bare
# `wait` returns only the last job's status); `failed` is a string because macOS bash 3.2 errors
# on an empty array under `set -u`. The gate never rewrites files: `just fix` is the fixer.
# Why it is shaped this way: docs/history/concurrent-qa-gate.md.
[group('quality assurance')]
[doc("the gate: every offline check at once, every failure named")]
qa:
    #!/usr/bin/env bash
    set -uo pipefail
    names=(lint fmt-check types layers complexity dead deps spell secrets test)
    logs=$(mktemp -d "${TMPDIR:-/tmp}/calibre-core-qa.XXXXXX")
    trap 'rm -rf "$logs"' EXIT
    echo "== qa: ${#names[@]} checks, concurrent (${names[*]}); output replayed in that order =="
    pids=()
    for name in "${names[@]}"; do
        just "$name" >"$logs/$name.out" 2>&1 &
        pids+=("$!")
    done
    failed=""
    for i in "${!pids[@]}"; do
        wait "${pids[$i]}" || failed="$failed ${names[$i]}"
    done
    for name in "${names[@]}"; do cat "$logs/$name.out"; echo ""; done
    if [ -n "$failed" ]; then
        echo "QA FAILED:$failed"
        exit 1
    fi
    echo "QA passed: ${names[*]}."

[group('quality assurance')]
[doc("supply-chain CVE audit of production Python dependencies (online, standalone from offline `just qa`)")]
qa-sec *args:
    @echo "== uv audit (prod) =="
    uv audit --locked --no-dev {{args}}

[group('quality assurance')]
[doc("ruff check, no fixes")]
lint:
    @echo "== ruff check =="
    {{uv_run}} ruff check .

[group('quality assurance')]
[doc("ruff format --check: the tree stays formatted (fix with `just fix`)")]
fmt-check:
    @echo "== ruff format --check =="
    {{uv_run}} ruff format --check .

[group('quality assurance')]
[doc("ty strict type check of src/ (pinned in the dev group)")]
types:
    @echo "== ty =="
    {{uv_run}} ty check src/

[group('quality assurance')]
[doc("import-linter DDD layer & purity contracts (.importlinter)")]
layers:
    @echo "== import-linter =="
    {{uv_run}} lint-imports --config .importlinter

[group('quality assurance')]
[doc("complexipy cognitive complexity ceiling (<= 15) over src/")]
complexity:
    @echo "== complexipy =="
    {{uv_run}} complexipy src --max-complexity-allowed 15

[group('quality assurance')]
[doc("vulture dead-code scan")]
dead:
    @echo "== vulture =="
    {{uv_run}} vulture && echo "no dead Python"

[group('quality assurance')]
[doc("deptry dependency hygiene scan (DEP001-DEP004) over src/")]
deps:
    @echo "== deptry =="
    {{uv_run}} deptry src

# tests/ is included: the test names and docstrings carry the reasoning, so a typo there is a
# typo in the record.
[group('quality assurance')]
[doc("codespell over source, tests and README")]
spell:
    @echo "== codespell =="
    {{uv_run}} codespell src/ scripts/ tests/ README.md

[group('quality assurance')]
[doc("gitleaks offline secret scan over the working tree (.gitleaks.toml)")]
secrets:
    @echo "== gitleaks =="
    gitleaks dir --no-banner --config .gitleaks.toml .

[group('quality assurance')]
[doc("pytest with branch + statement coverage floor enforcement (>= 85%)")]
coverage *args:
    @echo "== coverage =="
    {{uv_run}} pytest -n {{py_jobs}} --dist worksteal --cov=calibre_core --cov-report=term-missing:skip-covered {{args}}

# Lockfile consistency: catches pyproject/uv.lock drift (a dependency bumped without
# re-locking). Online CVE scanning lives in `just qa-sec` (standalone from offline `just qa`).
# History: docs/history/cve-scanning.md.
[group('quality assurance')]
[doc("lockfile consistency check (`uv lock --check`)")]
audit:
    uv lock --check

# --- tests ------------------------------------------------------------------------

[group('test')]
[doc("pytest, the whole offline socket-blocked suite in parallel (`-n 0` for one process)")]
test *args:
    @echo "== pytest =="
    {{uv_run}} pytest -n {{py_jobs}} --dist worksteal {{args}}

[group('test')]
[doc("Z3 SMT proofs and Hypothesis property verification suite (also run by `just qa`)")]
verify *args:
    @echo "== verification (Z3 + Hypothesis) =="
    {{uv_run}} pytest -n 0 tests/test_formal_properties.py {{args}}

[group('test')]
[doc("fast inner-loop check: ruff + ty + targeted pytest (-n 0)")]
check-fast *tests:
    @echo "== check-fast =="
    {{uv_run}} ruff check .
    {{uv_run}} ty check src/
    {{uv_run}} pytest -n 0 {{tests}}

# The `pdf` extra path: `toc`'s outline write and `audit`'s ISBN scan import
# pymupdf inside the function, so a base-install run silently skips them. pymupdf
# is in the dev group, so plain `just test` already covers both -- this proves the
# EXTRA resolves, which is what a consumer installs.
[group('test')]
[doc("prove the optional `pdf` extra resolves and passes pytest")]
test-pdf:
    uv run --extra pdf pytest

# --- dev --------------------------------------------------------------------------

[group('dev')]
[doc("format the tree in place with ruff")]
fmt:
    {{uv_run}} ruff format .

# Fixers: opt-in, never part of qa.
[group('dev')]
[doc("rewrite in place: ruff check --fix, then ruff format")]
fix:
    {{uv_run}} ruff check --fix .
    {{uv_run}} ruff format .

# Install git hooks with prek (Rust drop-in for pre-commit).
[group('dev')]
[doc("install pre-commit and pre-push git hooks via prek")]
setup-hooks:
    prek install -f

[group('dev')]
[doc("delete local tooling caches and __pycache__")]
clean:
    rm -rf .pytest_cache .ruff_cache .ty_cache .import_linter_cache .grimp_cache .complexipy_cache
    find . -type d -name "__pycache__" -exec rm -rf {} +
    find . -type f -name "*.pyc" -delete
