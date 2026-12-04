#!/usr/bin/env bash
set -euo pipefail
src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../_fixture/make-scope-fixture.sh"
bash "$src" feat/overbuilt
