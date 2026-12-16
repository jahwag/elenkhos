"""Property-based fuzz tests for plugin/hooks/auto-self-review.py (Hypothesis).

The gate parses arbitrary Bash commands and hook payloads. A crash there makes the hook exit non-zero,
which Claude Code treats as a non-blocking error: the gate fails open. These properties throw generated
input at the parser and the entry point.

Run: pip install --require-hashes -r tests/requirements-fuzz.txt && python3 tests/fuzz_auto_self_review.py
"""

import atexit
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("auto_self_review", os.path.join(HERE, "..", "plugin", "hooks", "auto-self-review.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

tmp = tempfile.mkdtemp(prefix="elenkhos-fuzz-")
atexit.register(shutil.rmtree, tmp, ignore_errors=True)
os.environ["CLAUDE_PLUGIN_DATA"] = os.path.join(tmp, "data")
os.environ.pop("ELENKHOS_AUTO", None)

SETTINGS = settings(max_examples=int(os.environ.get("FUZZ_EXAMPLES", "2000")), deadline=None)

# Shell-flavoured text: plenty of the characters the regexes care about.
shell_text = st.text(
    alphabet=st.sampled_from(list("abcdefgisx/._-~$=\"' \t\n;&|()<>[]{}0123456789\\")) | st.characters(), max_size=200
)
json_scalar = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=40)
json_value = st.recursive(
    json_scalar, lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=12), c, max_size=4), max_leaves=12
)


@SETTINGS
@given(shell_text, st.booleans())
def bash_write_total(cmd, plan):
    """bash_write never raises and returns None or a short label."""
    r = hook.bash_write(cmd, plan=plan)
    assert r is None or (isinstance(r, str) and len(r) <= 40)


@SETTINGS
@given(st.text(alphabet=st.characters(blacklist_characters="'\n"), max_size=200))
def quoted_text_is_read_only(body):
    """Text inside single quotes is data, never a write (PR bodies, jq filters and HTML are full of `>`)."""
    assert hook.bash_write(f"echo '{body}'") is None


@SETTINGS
@given(st.lists(st.text(alphabet=st.characters(blacklist_characters="\n\r"), max_size=60), max_size=6))
def heredoc_body_is_read_only(lines):
    """A heredoc body fed to a read-only command never counts as a write."""
    lines = [ln for ln in lines if ln.strip() != "EOF"]
    cmd = "cat <<'EOF'\n" + "\n".join(lines) + "\nEOF"
    assert hook.bash_write(cmd) is None


@SETTINGS
@given(st.text(alphabet=st.characters(blacklist_characters="'\n"), max_size=80))
def real_write_survives_noise(noise):
    """A real in-place edit stays detected whatever read-only command precedes it."""
    assert hook.bash_write(f"echo '{noise}' && sed -i 's/a/b/' src/app.py") is not None


@SETTINGS
@given(json_value, st.text(max_size=40))
def tool_edit_total(command, name):
    """tool_edit never raises, whatever the tool input holds."""
    hook.tool_edit(name, {"command": command, "file_path": command if isinstance(command, str) else ""})


@SETTINGS
@given(json_value)
def text_of_total(content):
    assert isinstance(hook.text_of(content), str)


# Transcript lines: mostly well-shaped events with arbitrary values in every slot, plus junk lines.
TOOLS = ["Bash", "Edit", "Write", "MultiEdit", "Skill", "Agent", "SendMessage", "ExitPlanMode"]
tool_input = st.fixed_dictionaries(
    {},
    optional={
        "command": shell_text | json_value,
        "file_path": st.sampled_from(["/repo/x.py", "/home/u/.claude/plans/p.md"]) | json_value,
        "content": st.text(max_size=40) | json_value,
        "edits": st.lists(st.fixed_dictionaries({"old_string": json_value, "new_string": json_value}) | json_value, max_size=3)
        | json_value,
        "skill": st.sampled_from(["elenkhos", "elenkhos:elenkhos"]) | json_value,
        "subagent_type": st.just("elenkhos:reviewer") | json_value,
        "message": st.sampled_from(["RE-REVIEW 1 -> x"]) | json_value,
    },
)
block = st.fixed_dictionaries(
    {"type": st.sampled_from(["text", "tool_use", "tool_result"]) | json_value},
    optional={
        "text": st.sampled_from(["Done.", "VERDICT -> /tmp/v.md | SHIP", "elenkhos: trivial"]) | json_value,
        "name": st.sampled_from(TOOLS) | json_value,
        "input": tool_input | json_value,
        "id": st.sampled_from(["t1", "t2"]) | json_value,
        "tool_use_id": st.sampled_from(["t1", "t2"]) | json_value,
        "content": json_value,
    },
)
event = st.fixed_dictionaries(
    {"type": st.sampled_from(["user", "assistant"]) | json_value},
    optional={
        "message": st.fixed_dictionaries({"content": st.lists(block, max_size=4) | json_value}) | json_value,
        "timestamp": st.sampled_from(["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]) | json_value,
        "isSidechain": json_value,
    },
)
transcript_line = event.map(json.dumps) | json_value.map(json.dumps) | st.text(max_size=40)
counter = iter(range(10**9))


@settings(SETTINGS, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(transcript_line, max_size=12), st.lists(transcript_line, max_size=6))
def scan_total(lines, sub_lines):
    """scan() (main transcript plus subagent transcripts) never raises on any transcript content."""
    path = os.path.join(tmp, f"t{next(counter)}.jsonl")
    with open(path, "w") as f:
        f.write("\n".join(lines))
    sub = os.path.join(path[: -len(".jsonl")], "subagents")
    os.makedirs(sub)
    with open(os.path.join(sub, "agent-a.jsonl"), "w") as f:
        f.write("\n".join(sub_lines))
    s = hook.scan(path)
    assert all(isinstance(p, str) for _, p in s.edits)
    with redirect_stdout(io.StringIO()):
        hook.plan_gate(s, "fuzz")


EDITED = os.path.join(tmp, "edited.jsonl")
with open(EDITED, "w") as f:
    f.write(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/x.py"}}]},
            }
        )
    )
    f.write("\n" + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Done, ready."}]}}))


@settings(SETTINGS, suppress_health_check=[HealthCheck.too_slow])
@given(
    st.one_of(
        json_value,
        st.fixed_dictionaries(
            {
                "hook_event_name": st.sampled_from(["PreToolUse", "Stop", "PostToolUse"]) | json_value,
                "tool_name": st.sampled_from(["Bash", "ExitPlanMode", "Edit"]) | json_value,
                "tool_input": st.fixed_dictionaries({"command": st.sampled_from(["gh pr create --fill", "ls"]) | json_value})
                | json_value,
                "session_id": st.text(max_size=10) | json_value,
                "transcript_path": st.sampled_from([EDITED, os.path.join(tmp, "missing.jsonl")]) | json_value,
            },
            optional={
                "cwd": st.sampled_from([tmp, "/nonexistent", "a\0b"]) | json_value,
                "last_assistant_message": st.sampled_from(["Done.", "elenkhos: trivial"]) | json_value,
                "stop_hook_active": json_value,
                "agent_type": json_value,
            },
        ),
    ),
    st.sampled_from([None, "1", "0"]),
)
def main_total(payload, auto):
    """The hook entry point never raises on any JSON payload (Stop opted in or not), and prints nothing
    or one JSON object."""
    old = sys.stdin, os.environ.get("ELENKHOS_AUTO")
    sys.stdin = io.StringIO(json.dumps(payload))
    if auto is not None:
        os.environ["ELENKHOS_AUTO"] = auto
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            assert hook.main() == 0
    finally:
        sys.stdin = old[0]
        os.environ.pop("ELENKHOS_AUTO", None)
        if old[1] is not None:
            os.environ["ELENKHOS_AUTO"] = old[1]
    if out.getvalue().strip():
        json.loads(out.getvalue())


if __name__ == "__main__":
    fails = 0
    for t in (
        bash_write_total,
        quoted_text_is_read_only,
        heredoc_body_is_read_only,
        real_write_survives_noise,
        tool_edit_total,
        text_of_total,
        scan_total,
        main_total,
    ):
        try:
            t()
            print("ok   " + t.__name__)
        except Exception as e:  # noqa: BLE001 - report every property, then fail
            fails += 1
            print(f"FAIL {t.__name__}: {type(e).__name__}: {e}")
    sys.exit(1 if fails else 0)
