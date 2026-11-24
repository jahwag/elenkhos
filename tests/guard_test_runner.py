"""Runs guard-cases.tsv (reviewer mode) and interactive-cases.tsv (armed main session)."""

import json
import os
import subprocess
import sys
import tempfile

guard, here = sys.argv[1], sys.argv[2]
state = tempfile.mkdtemp(prefix="elenkhos-guard-test-")
env = dict(os.environ, CLAUDE_PLUGIN_DATA=state)


def run(payload):
    p = subprocess.run([sys.executable, "-I", guard], input=json.dumps(payload), capture_output=True, text=True, env=env)
    if p.returncode != 0:
        return "error:" + p.stderr.strip()[-200:]
    if not p.stdout.strip():
        return "allow"
    return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"]


def payload(tool, arg, reviewer, session="test-session"):
    if tool == "Bash":
        name, tin = "Bash", {"command": arg}
    elif tool in ("Write", "Edit"):
        name, tin = tool, {"file_path": os.path.expanduser(arg), "content": "x", "old_string": "a", "new_string": "b"}
    else:
        name, tin = arg, {}
    p = {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": name, "tool_input": tin}
    if reviewer:
        p["agent_type"] = "elenkhos:reviewer"
    return p


def cases(fname):
    with open(os.path.join(here, fname)) as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            exp, tool, arg = line.split("\t", 2)
            yield exp, tool, arg


fails = total = 0
# 1. reviewer mode: block == deny
for exp, tool, arg in cases("guard-cases.tsv"):
    total += 1
    got = run(payload(tool, arg, True))
    want = "allow" if exp == "allow" else "deny"
    if got != want:
        fails += 1
        print(f"FAIL reviewer  want={want:5} got={got:5} {tool}: {arg}")

# 2. inactive session: everything allowed (guard inert)
for _exp, tool, arg in cases("guard-cases.tsv"):
    if tool == "Bash" and arg.startswith(": elenkhos-guard"):
        continue
    total += 1
    got = run(payload(tool, arg, False, session="inert-session"))
    if got != "allow":
        fails += 1
        print(f"FAIL inert     want=allow got={got:5} {tool}: {arg}")

# 3. armed via /elenkhos prompt, then interactive cases
run({"hook_event_name": "UserPromptSubmit", "session_id": "test-session", "prompt": "/elenkhos #12 --depth quick"})
for exp, tool, arg in cases("interactive-cases.tsv"):
    total += 1
    got = run(payload(tool, arg, False))
    if got != exp:
        fails += 1
        print(f"FAIL armed     want={exp:5} got={got:5} {tool}: {arg}")

# 4. disarm, then inert again; Skill call re-arms
run(payload("Bash", ": elenkhos-guard-off", False))
total += 1
if run(payload("Bash", "git push", False)) != "allow":
    fails += 1
    print("FAIL disarm did not deactivate guard")
run(
    {
        "hook_event_name": "PreToolUse",
        "session_id": "test-session",
        "tool_name": "Skill",
        "tool_input": {"skill": "elenkhos:elenkhos"},
    }
)
total += 1
if run(payload("Bash", "git push", False)) != "ask":
    fails += 1
    print("FAIL Skill call did not arm guard")
# other sessions unaffected
total += 1
p = payload("Bash", "git push", False)
p["session_id"] = "other"
if run(p) != "allow":
    fails += 1
    print("FAIL arming leaked into another session")

print(f"{total - fails}/{total} passed")
sys.exit(1 if fails else 0)
