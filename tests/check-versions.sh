#!/usr/bin/env bash
# Fails if plugin.json, marketplace.json and the latest CHANGELOG release disagree on the version.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -I - <<'PY'
import json, re, sys
p = json.load(open("plugin/.claude-plugin/plugin.json"))["version"]
m = json.load(open(".claude-plugin/marketplace.json"))
mp = [x["version"] for x in m["plugins"] if x["name"] == "elenkhos"][0]
mm = m["metadata"]["version"]
c = re.search(r"^## \[(\d+\.\d+\.\d+)\]", open("CHANGELOG.md").read(), re.M).group(1)
vals = {"plugin.json": p, "marketplace plugins[]": mp, "marketplace metadata": mm, "CHANGELOG": c}
print(vals)
sys.exit(0 if len(set(vals.values())) == 1 else 1)
PY
