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
    return json.loads(p.stdout)["hookSpecificOutput"].get("permissionDecision", "allow")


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
            arg = arg.replace("\\n", "\n").replace("\\r", "\r")  # rows may encode newlines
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


# 5. regression: a NAMED reviewer reports its name as agent_type (observed "elenkhos-final"), and
#    any subagent in an armed session must be denied (never prompt the human).
def sub(cmd, agent, session):
    p = payload("Bash", cmd, False, session=session)
    p["agent_type"] = agent
    return run(p)


for agent in ("elenkhos-final", "elenkhos-self", "elenkhos:reviewer"):
    total += 1
    if sub("bash x.sh", agent, "unarmed-s") != "deny":
        fails += 1
        print(f"FAIL named reviewer {agent} not denied in unarmed session")
run({"hook_event_name": "UserPromptSubmit", "session_id": "armed-s", "prompt": "/elenkhos"})
for agent in ("Explore", "general-purpose", "my-review-bot"):
    total += 1
    if sub("bash x.sh", agent, "armed-s") != "deny":
        fails += 1
        print(f"FAIL subagent {agent} in armed session got a prompt, not deny")
    total += 1
    if sub(": elenkhos-guard-off", agent, "armed-s") != "deny":
        fails += 1
        print(f"FAIL subagent {agent} could disarm")
total += 1
if sub("bash x.sh", "Explore", "unarmed-s") != "allow":
    fails += 1
    print("FAIL unrelated subagent gated in unarmed session")
total += 1
if run(payload("Bash", "bash x.sh", False, session="armed-s")) != "ask":
    fails += 1
    print("FAIL main session in armed state should ask")

# 6. F8: a planted bare repo (textconv runs code) must be unreachable: by cwd, by cd, by walk-up
import shutil  # noqa: E402

br = tempfile.mkdtemp(prefix="elenkhos-bare-test-", dir=os.path.expanduser("~"))
try:
    subprocess.run(["git", "init", "-q", "--bare", os.path.join(br, "x.git")], check=True)
    work = os.path.join(br, "work")
    subprocess.run(["git", "init", "-q", work], check=True)

    def at(cmd, cwd):
        p = payload("Bash", cmd, True, session="f8")
        p["cwd"] = cwd
        return run(p)

    cases8 = [
        ("deny", "git log -p", os.path.join(br, "x.git")),
        ("deny", "git log -p", os.path.join(br, "x.git", "objects")),
        ("deny", "git log", os.path.join(br, "x.git", "refs")),
        ("deny", "cd x.git/refs && git log", br),
        ("deny", "cd x.git", br),
        ("allow", "git log -p", work),
        ("allow", "cd work && git log", br),
        ("deny", "cat x | tee out.txt", work),  # relative tee target resolved against payload cwd
    ]
    # F22 variants git itself accepts as a git dir but a naive HEAD+objects+refs test misses:
    # (a) HEAD + commondir pointing at a dir holding objects/refs; (b) refs as an executable FILE.
    cd_ = os.path.join(br, "cd")
    os.makedirs(os.path.join(br, "common", "objects"))
    os.makedirs(os.path.join(br, "common", "refs"))
    os.makedirs(cd_)
    with open(os.path.join(cd_, "HEAD"), "w") as f:
        f.write("ref: refs/heads/main\n")
    with open(os.path.join(cd_, "commondir"), "w") as f:
        f.write(os.path.join(br, "common") + "\n")
    rf = os.path.join(br, "reffile")
    os.makedirs(os.path.join(rf, "objects"))
    with open(os.path.join(rf, "HEAD"), "w") as f:
        f.write("ref: refs/heads/main\n")
    with open(os.path.join(rf, "refs"), "w") as f:
        f.write("")
    os.chmod(os.path.join(rf, "refs"), 0o755)
    for planted in (cd_, rf):
        disc = subprocess.run(["git", "-C", planted, "rev-parse", "--git-dir"], capture_output=True, text=True, check=False)
        total += 1
        if disc.returncode != 0:  # the test only proves something if git really discovers it
            fails += 1
            print(f"FAIL f22 setup: git does not treat {planted} as a git dir: {disc.stderr.strip()}")
        cases8 += [("deny", "git fetch", planted), ("deny", "cd " + os.path.basename(planted), br)]
    for want, cmd, cwd in cases8:
        total += 1
        got = at(cmd, cwd)
        if got != want:
            fails += 1
            print(f"FAIL f8         want={want:5} got={got:5} {cmd} (cwd={cwd})")
finally:
    shutil.rmtree(br, ignore_errors=True)

# 7. F11: arming answers with an ARMED confirmation the model can see
total += 1
r = subprocess.run(
    [sys.executable, "-I", guard],
    input=json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "arm-s",
            "tool_name": "Bash",
            "tool_input": {"command": ": elenkhos-guard-on"},
        }
    ),
    capture_output=True,
    text=True,
    env=env,
    check=False,
)
ctx = json.loads(r.stdout or "{}").get("hookSpecificOutput", {}).get("additionalContext", "")
if not ctx.startswith("elenkhos guard ARMED v"):
    fails += 1
    print(f"FAIL arming did not return the ARMED confirmation: {r.stdout!r}")

print(f"{total - fails}/{total} passed")
sys.exit(1 if fails else 0)
