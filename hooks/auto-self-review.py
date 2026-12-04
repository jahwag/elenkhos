#!/usr/bin/env python3
"""elenkhos auto self-review gate (Stop + PreToolUse[Bash] hook).

  * PreToolUse(Bash), on by default: `gh pr create` / `glab mr create` with unreviewed edits is
    denied with an instruction to run `/elenkhos --self` first.
  * Stop, opt-in (ELENKHOS_AUTO=1 or `<project>/.claude/elenkhos-auto`): if the main session
    edited files since its last elenkhos review and its final message claims the work is
    done/ready/fixed, block the stop once with the same instruction.
ELENKHOS_AUTO=0 turns both off. Nudges at most once per batch of edits; never loops
(honours stop_hook_active).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
DONE_RE = re.compile(
    r"\b(done|finished|complete(d)?|ready|implemented|all set|works now|is working|fixed|"
    r"ready (for|to) (review|merge|ship|open)|opened (a |the )?(pr|pull request)|good to go|lgtm)\b",
    re.I,
)
PR_CREATE_RE = re.compile(r"(^|[;&|]\s*|\s)(gh\s+pr\s+create|glab\s+mr\s+create|hub\s+pull-request)\b")
TRIVIAL_RE = re.compile(r"elenkhos:\s*trivial", re.I)
SKIP_PATH_RE = re.compile(r"(/\.claude/plans/|/\.claude/projects/.*/memory/|/elenkhos\.[^/]+/|/tmp/)")


def disabled() -> bool:
    return os.environ.get("ELENKHOS_AUTO") == "0"


def opted_in(data: dict) -> bool:
    """The opt-in Stop nudge. The PR-create gate only needs `not disabled()`."""
    if os.environ.get("ELENKHOS_AUTO") == "1":
        return True
    if disabled():
        return False
    for base in (os.environ.get("CLAUDE_PROJECT_DIR"), data.get("cwd")):
        if base and (Path(base) / ".claude" / "elenkhos-auto").exists():
            return True
    return False


def state_file(session_id: str) -> Path:
    base = os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.expanduser("~/.claude/elenkhos-state")
    p = Path(base) / "auto"
    p.mkdir(parents=True, exist_ok=True)
    return p / (re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown") + ".json")


def scan(transcript_path: str):
    """Return (index_of_last_review, [(index, path) edits after it], last_assistant_text)."""
    last_review = -1
    edits: list[tuple[int, str]] = []
    last_text = ""
    try:
        f = open(transcript_path, encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return last_review, edits, last_text
    with f:
        for i, line in enumerate(f):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("isSidechain"):
                continue
            msg = e.get("message") or {}
            content = msg.get("content")
            if e.get("type") == "user":
                text = (
                    content
                    if isinstance(content, str)
                    else " ".join(
                        b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"
                    )
                )
                if re.search(r"<command-name>/?(elenkhos:)?elenkhos</command-name>|^\s*/(elenkhos:)?elenkhos\b", text or ""):
                    last_review, edits = i, []
                continue
            if e.get("type") != "assistant" or not isinstance(content, list):
                continue
            texts = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    texts.append(b.get("text", ""))
                elif b.get("type") == "tool_use":
                    name, tin = b.get("name", ""), b.get("input") or {}
                    if name == "Skill" and re.search(r"(^|:)elenkhos$", str(tin.get("skill", ""))):
                        last_review, edits = i, []
                    elif name == "Agent" and str(tin.get("subagent_type", "")) == "elenkhos:reviewer":
                        last_review, edits = i, []
                    elif name == "SendMessage" and str(tin.get("message", "")).lstrip().startswith("RE-REVIEW"):
                        last_review, edits = i, []  # the resumed reviewer re-checks the fixes
                    elif name in EDIT_TOOLS:
                        path = tin.get("file_path") or tin.get("notebook_path") or ""
                        if path and not SKIP_PATH_RE.search(path):
                            edits.append((i, path))
            if texts:
                last_text = "\n".join(texts)
    return last_review, edits, last_text


def already_nudged(session_id: str, last_edit_idx: int) -> bool:
    try:
        return json.loads(state_file(session_id).read_text()).get("nudged_at_edit", -1) >= last_edit_idx
    except (OSError, ValueError):
        return False


def mark_nudged(session_id: str, last_edit_idx: int) -> None:
    state_file(session_id).write_text(json.dumps({"nudged_at_edit": last_edit_idx}))


def reason(edits) -> str:
    files = sorted({p for _, p in edits})
    shown = ", ".join(os.path.basename(p) for p in files[:6]) + (" ..." if len(files) > 6 else "")
    return (
        f"elenkhos auto self-review: this session changed {len(files)} file(s) ({shown}) since the last "
        "elenkhos review. Before reporting the work as done or opening a PR, run the elenkhos skill in "
        "self mode (`/elenkhos --self`) so an independent reviewer cross-examines it. If the change is "
        "genuinely trivial (typo, comment, docs wording), say `elenkhos: trivial` with a one-line reason "
        "instead."
    )


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if disabled():
        return 0
    event = data.get("hook_event_name")
    session = data.get("session_id", "")
    if data.get("agent_type"):  # subagents never gate
        return 0

    if event == "Stop":
        if data.get("stop_hook_active") or not opted_in(data):
            return 0
        _, edits, last_text = scan(data.get("transcript_path", ""))
        last_text = data.get("last_assistant_message") or last_text
        if not edits or TRIVIAL_RE.search(last_text or "") or not DONE_RE.search(last_text or ""):
            return 0
        last_idx = edits[-1][0]
        if already_nudged(session, last_idx):
            return 0
        mark_nudged(session, last_idx)
        print(json.dumps({"decision": "block", "reason": reason(edits)}))
        return 0

    if event == "PreToolUse" and data.get("tool_name") == "Bash":
        cmd = (data.get("tool_input") or {}).get("command", "")
        if not PR_CREATE_RE.search(cmd):
            return 0
        _, edits, last_text = scan(data.get("transcript_path", ""))
        if not edits or TRIVIAL_RE.search(last_text or ""):
            return 0
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason(edits),
                    }
                }
            )
        )
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
