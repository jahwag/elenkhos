#!/usr/bin/env bash
# Table-driven tests for hooks/readonly-guard.py. Usage: tests/run-guard-tests.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
python3 -I "$here/guard_test_runner.py" "$here/../hooks/readonly-guard.py" "$here"
python3 -I "$here/test_auto_self_review.py"
