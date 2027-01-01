#!/bin/sh
# Lint and types for the modules already rewritten (the rules and the LEGACY list are in
# pyproject.toml). Install once: .venv/bin/pip install ruff==0.17.8 mypy==2.5.0
cd "$(dirname "$0")/.." || exit 1
BIN="${LINT_BIN:-.venv/bin}"
"$BIN/ruff" check . && "$BIN/mypy" --python-executable "${PYTHON:-.venv/bin/python}"
