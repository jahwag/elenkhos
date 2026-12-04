"""Tests for hooks/auto-self-review.py. Run: python3 -I tests/test_auto_self_review.py"""

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "hooks", "auto-self-review.py")
tmp = tempfile.mkdtemp(prefix="elenkhos-auto-test-")
proj = os.path.join(tmp, "proj")
os.makedirs(os.path.join(proj, ".claude"))
env = dict(os.environ, CLAUDE_PLUGIN_DATA=os.path.join(tmp, "data"), CLAUDE_PROJECT_DIR=proj)
env.pop("ELENKHOS_AUTO", None)


def a_text(t):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}


def a_tool(name, **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}


def u(t):
    return {"type": "user", "message": {"content": t}}


def transcript(events):
    fd, p = tempfile.mkstemp(dir=tmp, suffix=".jsonl")
    with os.fdopen(fd, "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    return p


def run(payload, extra_env=None):
    e = dict(env, **(extra_env or {}))
    r = subprocess.run([sys.executable, "-I", HOOK], input=json.dumps(payload), capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout) if r.stdout.strip() else None


def stop(events, session="s1", **kw):
    return run({"hook_event_name": "Stop", "session_id": session, "cwd": proj, "transcript_path": transcript(events), **kw})


def pr(events, cmd="gh pr create --fill", session="s1"):
    return run(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "session_id": session,
            "cwd": proj,
            "transcript_path": transcript(events),
        }
    )


edited_done = [u("implement x"), a_tool("Edit", file_path="/repo/app/x.py"), a_text("Done, it's ready for review.")]
fails = 0


def check(name, cond):
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += not cond


check("Stop inert when not opted in", stop(edited_done, session="a") is None)
r = pr(edited_done, session="a")
check("PR gate on by default", r and r["hookSpecificOutput"]["permissionDecision"] == "deny")
r = run(
    {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "gh pr create --fill"},
        "session_id": "a",
        "cwd": proj,
        "transcript_path": transcript(edited_done),
    },
    {"ELENKHOS_AUTO": "0"},
)
check("ELENKHOS_AUTO=0 turns the default PR gate off", r is None)
open(os.path.join(proj, ".claude", "elenkhos-auto"), "w").close()
r = stop(edited_done, session="b")
check("blocks done-claim after edits", r and r["decision"] == "block" and "x.py" in r["reason"])
check("nudges only once per batch", stop(edited_done, session="b") is None)
check(
    "re-nudges after new edits",
    stop(edited_done + [a_tool("Write", file_path="/repo/y.py"), a_text("Fixed, all set.")], session="b") is not None,
)
check("honours stop_hook_active", stop(edited_done, session="c", stop_hook_active=True) is None)
check("no edits -> no block", stop([u("q"), a_text("Done.")], session="d") is None)
check(
    "no done-claim -> no block",
    stop([a_tool("Edit", file_path="/r/a.py"), a_text("Which approach do you prefer?")], session="e") is None,
)
check(
    "review after edits clears",
    stop([a_tool("Edit", file_path="/r/a.py"), a_tool("Skill", skill="elenkhos:elenkhos"), a_text("Done.")], session="f")
    is None,
)
check(
    "/elenkhos slash command clears",
    stop([a_tool("Edit", file_path="/r/a.py"), u("<command-name>/elenkhos</command-name>"), a_text("Done.")], session="g")
    is None,
)
check(
    "plan/tmp edits ignored",
    stop([a_tool("Write", file_path="/home/u/.claude/plans/p.md"), a_text("Done.")], session="h") is None,
)
check(
    "trivial escape",
    stop([a_tool("Edit", file_path="/r/README.md"), a_text("Done. elenkhos: trivial (typo)")], session="i") is None,
)
check(
    "subagent never gated",
    run(
        {
            "hook_event_name": "Stop",
            "session_id": "j",
            "cwd": proj,
            "agent_type": "x",
            "transcript_path": transcript(edited_done),
        }
    )
    is None,
)
r = pr(edited_done)
check("gh pr create denied with unreviewed edits", r and r["hookSpecificOutput"]["permissionDecision"] == "deny")
check("gh pr create allowed after review", pr(edited_done + [a_tool("Skill", skill="elenkhos")]) is None)
check(
    "RE-REVIEW after fix edits clears the gate",
    pr(
        [
            a_tool("Edit", file_path="/r/a.py"),
            a_tool("Skill", skill="elenkhos:elenkhos"),
            a_tool("Edit", file_path="/r/a.py"),
            a_tool("SendMessage", to="elenkhos-x", message="RE-REVIEW 1 -> abc123"),
        ]
    )
    is None,
)
check(
    "fix edits after a review still gate",
    pr([a_tool("Skill", skill="elenkhos"), a_tool("Edit", file_path="/r/a.py")]) is not None,
)
check("other bash untouched", pr(edited_done, cmd="gh pr view 1") is None)
check(
    "ELENKHOS_AUTO=0 overrides file",
    run(
        {"hook_event_name": "Stop", "session_id": "k", "cwd": proj, "transcript_path": transcript(edited_done)},
        {"ELENKHOS_AUTO": "0"},
    )
    is None,
)
print("FAILED" if fails else "all passed")
sys.exit(1 if fails else 0)
