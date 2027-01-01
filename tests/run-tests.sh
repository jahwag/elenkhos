#!/usr/bin/env bash
# Tests for hooks/auto-self-review.py. Usage: tests/run-tests.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
python3 -I "$here/test_auto_self_review.py"
python3 -I "$here/test_codex.py"
