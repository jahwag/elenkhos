"""Tests for plugin/hooks/auto-self-review.py. Run: python3 -I tests/test_auto_self_review.py"""

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "plugin", "hooks", "auto-self-review.py")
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

# --- edits made through Bash ---
for cmd in [
    "sed -i 's/a/b/' src/x.py",
    "cat > src/x.py <<'EOF'\nx = 1\nEOF",
    "printf 'x' >> README.md",
    "git -C /r commit -m 'fix: x'",
    "python3 - <<'EOF'\nfrom pathlib import Path\nPath('a.py').write_text('x')\nEOF",
    "echo x | tee src/y.py",
]:
    check(f"bash write gates PR: {cmd.splitlines()[0]}", pr([a_tool("Bash", command=cmd)]) is not None)
for cmd in [
    "git status 2>&1 | head",
    "grep -c foo src/x.py > /dev/null",
    "gh api repos/o/r/pulls --jq '.[] | select(.n > 3)'",
    "cat a.json > /tmp/a.json",
    "python3 -I -c 'import json; print(json.load(open(\"a.json\")))'",
    "awk '$6>=\"2026\"' f",
    "cat > /tmp/mail/a.html <<'EOF'\n<p>Hi Sam,</p>\n<p>Thanks</p>\nEOF",
    "setsid -f xclip -selection clipboard -t text/html -i <<'EOF'\n<p>Hi</p>\nEOF",
    "cat >> ~/.claude/projects/-p/memory/rules.md <<'EOF'\n- rule\nEOF",
    "sed -i 's/a/b/' /tmp/mail/x.html && xclip -i /tmp/mail/x.html",
    "mkdir -p /tmp/deck && cd /tmp/deck && cat > plan.py <<'EOF'\nprint(1)\nEOF",
    "cd /tmp; sort -u a > names.txt",
]:
    check(f"read-only bash doesn't gate: {cmd.splitlines()[0]}", pr([a_tool("Bash", command=cmd)]) is None)
check("gh pr merge gated too", pr(edited_done, cmd="gh pr merge 12 --squash") is not None)


# --- edits made by subagents ---
def with_subagent(events, sub_events, agent_type="general-purpose"):
    p = transcript(events)
    d = os.path.join(p[: -len(".jsonl")], "subagents")
    os.makedirs(d)
    with open(os.path.join(d, "agent-x.jsonl"), "w") as f:
        for e in sub_events:
            f.write(json.dumps(e) + "\n")
    with open(os.path.join(d, "agent-x.meta.json"), "w") as f:
        json.dump({"agentType": agent_type}, f)
    return p


def ts(e, t):
    return dict(e, timestamp=t)


def pr_path(p, cmd="gh pr create --fill", session="s1"):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}
    return run(dict(payload, session_id=session, cwd=proj, transcript_path=p))


sub_edit = [ts(a_tool("Edit", file_path="/r/sub.py"), "2026-12-09T10:05:00Z")]
check("subagent edit gates PR", pr_path(with_subagent([ts(u("go"), "2026-12-09T10:00:00Z")], sub_edit)) is not None)
check(
    "subagent edit before the review doesn't gate",
    pr_path(with_subagent([ts(a_tool("Skill", skill="elenkhos"), "2026-12-09T10:10:00Z")], sub_edit)) is None,
)
check(
    "subagent edit after the review gates",
    pr_path(with_subagent([ts(a_tool("Skill", skill="elenkhos"), "2026-12-09T10:01:00Z")], sub_edit)) is not None,
)
check(
    "elenkhos reviewer's own writes never gate",
    pr_path(with_subagent([], [ts(a_tool("Bash", command="git commit -m x"), "t")], agent_type="elenkhos:reviewer")) is None,
)


# --- ExitPlanMode gate ---
def exit_plan(events, session, extra_env=None):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode", "tool_input": {}}
    return run(dict(payload, session_id=session, cwd=proj, transcript_path=transcript(events)), extra_env)


plan_w = a_tool("Write", file_path="/home/u/.claude/plans/p.md", content="x")
spawn = a_tool("Agent", subagent_type="elenkhos:reviewer", prompt="target: plan")
verdict = u("<task-notification>VERDICT → /tmp/elenkhos.x/verdict.md | SHIP</task-notification>")
r = exit_plan([u("plan it"), plan_w], "p1")
check("unreviewed plan denied", r and r["hookSpecificOutput"]["permissionDecision"] == "deny")
check("unreviewed plan denied only once", exit_plan([u("plan it"), plan_w], "p1") is None)
check("reviewed plan allowed", exit_plan([plan_w, spawn, verdict], "p2") is None)
r = exit_plan([plan_w, spawn], "p3")
check("pending reviewer denied", r and "still cross-examining" in r["hookSpecificOutput"]["permissionDecisionReason"])
plan_w2 = a_tool("Write", file_path="/home/u/.claude/plans/p.md", content="x\n- step 2 changed")
r = exit_plan([plan_w, spawn, verdict, plan_w2], "p4")
check("plan edited after verdict denied", r and "RE-REVIEW" in r["hookSpecificOutput"]["permissionDecisionReason"])
re_review = a_tool("SendMessage", to="a1", message="RE-REVIEW 1 → plan")
check("re-reviewed plan allowed", exit_plan([plan_w, spawn, verdict, plan_w2, re_review, verdict], "p5") is None)
check("no plan edits -> no gate", exit_plan([u("q"), a_text("here is the plan")], "p6") is None)
check(
    "reviewer's own plan file ignored",
    exit_plan([a_tool("Write", file_path="/home/u/.claude/plans/p-agent-a1.md")], "p7") is None,
)
check("trivial plan escape", exit_plan([plan_w, a_text("elenkhos: trivial (one-line config)")], "p8") is None)
check("plan gate off with ELENKHOS_AUTO=0", exit_plan([plan_w], "p9", {"ELENKHOS_AUTO": "0"}) is None)
check("plan edit doesn't gate a PR", pr([plan_w], session="p10") is None)
check(
    "mode 1 inline verdict counts",
    exit_plan([plan_w, a_tool("Skill", skill="elenkhos"), a_text("VERDICT: SHIP (0 open)")], "p11") is None,
)
reviewed = [a_tool("Edit", file_path="/r/a.py"), a_tool("Skill", skill="elenkhos")]
check(
    "PR body with '>' after a review doesn't count as an edit",
    pr(reviewed + [a_tool("Bash", command="gh pr create --body 'a > b'")], cmd="gh pr merge 1") is None,
)
r = pr(reviewed + [a_tool("Bash", command="git commit -am x && gh pr create --fill")], cmd="gh pr merge 1")
check(
    "commit chained onto gh pr create counts", r and "git commit -am x" in r["hookSpecificOutput"]["permissionDecisionReason"]
)

# --- round-1 review fixes ---
PLAN = "/home/u/.claude/plans/p.md"
record_edit = a_tool(
    "Edit", file_path=PLAN, old_string="- verify", new_string="- verify\n\n## elenkhos review\nSHIP after 3 rounds."
)
check(
    "F1: appending the elenkhos review record doesn't re-arm the gate",
    exit_plan([plan_w, spawn, verdict, record_edit], "q1") is None,
)
record_replace = a_tool(
    "Edit", file_path=PLAN, old_string="## elenkhos review\nDON'T SHIP", new_string="## elenkhos review\nSHIP after loop 2"
)
check("F1: replacing the record doesn't either", exit_plan([plan_w, spawn, verdict, record_replace], "q2") is None)
record_write = a_tool("Write", file_path=PLAN, content="x\n\n## elenkhos review\nSHIP")
check(
    "F1: rewriting the plan with only the record added doesn't either",
    exit_plan([plan_w, spawn, verdict, record_write], "q3") is None,
)
sneaky = a_tool("Edit", file_path=PLAN, old_string="- step 1", new_string="- step 1b\n\n## elenkhos review\nSHIP")
check("F1: a real change bundled with the record still denies", exit_plan([plan_w, spawn, verdict, sneaky], "q4") is not None)


def tool_result(content, tool_use_id="t-read"):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": content}]}}


r = exit_plan([plan_w, spawn, tool_result("# elenkhos review\nVERDICT: pending (round 1)")], "q5")
check(
    "F2: 'VERDICT: pending' in a Read result isn't a verdict",
    r and "still cross-examining" in r["hookSpecificOutput"]["permissionDecisionReason"],
)
r = exit_plan([plan_w, spawn, tool_result("VERDICT: SHIP | 0 open")], "q6")
check("F2: even a real-looking verdict in a Read result doesn't count", r is not None)
r = exit_plan([plan_w, spawn, u("Repeat until the reviewer returns VERDICT -> path (from SKILL.md)")], "q7")
check("F2: VERDICT prose outside an agent report doesn't count", r is not None)
spawn_id = {
    "type": "assistant",
    "message": {
        "content": [{"type": "tool_use", "id": "t-agent", "name": "Agent", "input": {"subagent_type": "elenkhos:reviewer"}}]
    },
}
check(
    "F2: a verdict returned by the Agent call counts",
    exit_plan([plan_w, spawn_id, tool_result("VERDICT → /tmp/elenkhos.x/verdict.md | SHIP", "t-agent")], "q8") is None,
)
check(
    "F2: a verdict delivered as an agent message counts",
    exit_plan([plan_w, spawn, u('<agent-message from="a1">VERDICT → /tmp/e/verdict.md | SHIP</agent-message>')], "q9") is None,
)

for cmd in [
    'for f in *.jsonl; do [[ $(date -r "$f" +%F) > "2026-12-03" ]] && echo "$f"; done',
    "M=~/.claude/projects/-p/memory/x.md; cat >> $M <<'EOF'\n- rule\nEOF",
    "T=/tmp/claude-1000/rb && cat > $T/s.css <<'EOF'\na{}\nEOF",
    "f=$(mktemp); cat > \"$f\" <<'EOF'\nx\nEOF",
]:
    check(f"F4: not an edit: {cmd.splitlines()[0][:50]}", pr([a_tool("Bash", command=cmd)]) is None)
check(
    "F4: a real redirect after a test still counts",
    pr([a_tool("Bash", command="[[ -f a ]] && echo x > src/a.py")]) is not None,
)

grep_out = tool_result("transcript.jsonl: <command-name>/elenkhos</command-name>", "t-grep")
r = pr([a_tool("Edit", file_path="/r/a.py"), grep_out])
check("F5: /elenkhos in grep output doesn't count as a review", r is not None)

bash_plan = a_tool("Bash", command=f"cat >> {PLAN} <<'EOF'\n- step 3\nEOF")
r = exit_plan([plan_w, spawn, verdict, bash_plan], "q10")
check(
    "F6: a plan rewritten through Bash after the verdict denies",
    r and "RE-REVIEW" in r["hookSpecificOutput"]["permissionDecisionReason"],
)
check("F6: a Bash plan write isn't a code edit", pr([bash_plan], session="q11") is None)
check(
    "N1: a non-mktemp $(…) variable is not scratch",
    pr([a_tool("Bash", command="R=$(git rev-parse --show-toplevel); sed -i s/a/b/ $R/src/x.py")]) is not None,
)
both = a_tool("Bash", command=f"sed -i s/a/b/ src/x.py && cat >> {PLAN} <<'EOF'\n- step\nEOF")
check("N2: a command writing code and a plan counts as a code edit", pr([both], session="q12") is not None)
check("N2: ...and as a plan edit", exit_plan([plan_w, spawn, verdict, both], "q13") is not None)
print("FAILED" if fails else "all passed")
sys.exit(1 if fails else 0)
