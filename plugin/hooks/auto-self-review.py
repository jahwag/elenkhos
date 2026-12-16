#!/usr/bin/env python3
"""elenkhos auto self-review gate (Stop + PreToolUse[Bash|ExitPlanMode] hook).

  * PreToolUse(Bash), on by default: `gh pr create` / `gh pr merge` / `glab mr create|merge` with
    unreviewed edits is denied with an instruction to run `/elenkhos --self` first.
  * PreToolUse(ExitPlanMode), on by default: denied once per plan revision when the plan was edited
    since the last elenkhos verdict, and once per reviewer while it hasn't returned a verdict.
  * Stop, opt-in (ELENKHOS_AUTO=1 or `<project>/.claude/elenkhos-auto`): if the main session
    edited files since its last elenkhos review and its final message claims the work is
    done/ready/fixed, block the stop once with the same instruction.
ELENKHOS_AUTO=0 turns all of them off. Nudges at most once per batch of edits; never loops
(honours stop_hook_active).

Edits are Write/Edit/MultiEdit/NotebookEdit calls, Bash commands that write files or history
(sed -i, redirects, tee, git commit, scripts that write), and the same in this session's
subagents (elenkhos reviewers excluded).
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
PR_GATE_RE = re.compile(r"(^|[;&|(]\s*|\s)(gh\s+pr\s+(create|merge)|glab\s+mr\s+(create|merge)|hub\s+pull-request)\b")
TRIVIAL_RE = re.compile(r"elenkhos:\s*trivial", re.I)
SKIP_PATH_RE = re.compile(r"(/\.claude/plans/|/\.claude/projects/.*/memory/|/elenkhos\.[^/]+/|/tmp/)")
PLAN_PATH_RE = re.compile(r"/\.claude/plans/(?![^/]*-agent-)[^/]+\.md$")
# A real verdict: the reviewer's handback line (`VERDICT → <path> | …`) or a verdict line naming one of
# the four outcomes. "VERDICT: pending", or prose that mentions VERDICT, doesn't count.
VERDICT_RE = re.compile(r"\bVERDICT\s*(→|->)|\bVERDICT:?\s*\**\s*(SHIP|FIX THEN RE-REVIEW|DON'T SHIP|BLOCKED)\b")
REVIEW_START_RE = re.compile(r"<command-name>/?(elenkhos:)?elenkhos</command-name>|^\s*/(elenkhos:)?elenkhos\b")
AGENT_REPORT_RE = re.compile(r"<task-notification>|<agent-message\b")
REVIEW_SECTION_RE = re.compile(r"^#+\s*elenkhos review\b", re.I | re.M)
REVIEWER = "elenkhos:reviewer"

# Bash commands that change files or history. Redirects into /tmp, /dev/null or an fd don't count,
# and neither do comparisons (`x > 3`, `>=`, `->`, `=>`).
_SAFE = r"(?!\s*(&|/dev/null|/tmp/|\$\{?TMPDIR|\"/tmp/|'/tmp/))"
BASH_WRITE_RE = re.compile(
    r"\bsed\s+(-[a-zA-Z]+\s+)*-[a-zA-Z]*i|\bperl\s+(-[a-zA-Z]+\s+)*-[a-zA-Z]*i"
    r"|\bgit\s+(-C\s+\S+\s+)?(commit|am|apply|cherry-pick|revert|rm|mv)\b"
    r"|\btee\s+(-a\s+)?" + _SAFE + r"[^\s|;&]"
    r"|(?<![0-9&>=<-])>>?(?!=)" + _SAFE + r"\s*[A-Za-z_./~$\"']"
)
# Inline/heredoc scripts count only when they write.
SCRIPT_RE = re.compile(r"\b(python3?|node|ruby)\b[^|;&]*(<<|\s-c\s|\s-e\s)")
SCRIPT_WRITE_RE = re.compile(
    r"write_text|\.write\(|writeFile|os\.replace|os\.rename|shutil\.(copy|move)|open\([^)]*['\"][wa]['\"+]"
)


def str_field(data: dict, key: str) -> str:
    v = data.get(key)
    return v if isinstance(v, str) else ""


def disabled() -> bool:
    return os.environ.get("ELENKHOS_AUTO") == "0"


def opted_in(data: dict) -> bool:
    """The opt-in Stop nudge. The PR and ExitPlanMode gates only need `not disabled()`."""
    if os.environ.get("ELENKHOS_AUTO") == "1":
        return True
    if disabled():
        return False
    for base in (os.environ.get("CLAUDE_PROJECT_DIR"), str_field(data, "cwd")):
        if base and "\0" not in base and (Path(base) / ".claude" / "elenkhos-auto").exists():
            return True
    return False


def state_file(session_id: str) -> Path:
    base = os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.expanduser("~/.claude/elenkhos-state")
    p = Path(base) / "auto"
    p.mkdir(parents=True, exist_ok=True)
    return p / (re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown") + ".json")


def load_state(session_id: str) -> dict:
    try:
        s = json.loads(state_file(session_id).read_text())
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def already_nudged(session_id: str, kind: str, key: str) -> bool:
    return load_state(session_id).get(kind) == key


def mark_nudged(session_id: str, kind: str, key: str) -> None:
    s = load_state(session_id)
    s[kind] = key
    state_file(session_id).write_text(json.dumps(s))


GIT_WRITE_RE = re.compile(r"\bgit\s+(-C\s+\S+\s+)?(commit|am|apply|cherry-pick|revert|rm|mv)\b")
HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.S)
QUOTED_RE = re.compile(r"(>\s*)?('[^']*'|\"(?:\\.|[^\"\\])*\")")
CD_RE = re.compile(r"(^|[;&|(]\s*)cd\s+([^\s;&|)]+)")
SEP_RE = re.compile(r"&&|\|\||[;|\n]")
TEST_RE = re.compile(r"\[\[.*?\]\]", re.S)  # `[[ a > b ]]` compares strings
ASSIGN_RE = re.compile(r"(?:^|[\s;&|(])([A-Za-z_]\w*)=(\"|')?(\$\(\s*mktemp\b[^)]*\)|[^\s;&|\"')]+)")
PLAN_IN_CMD_RE = re.compile(r"/\.claude/plans/(?![^/\s'\"]*-agent-)[^/\s'\"]+\.md")


def shell_only(cmd: str) -> str:
    """The command without heredoc bodies, quoted strings (HTML, jq and PR bodies are full of `>`) and
    `[[ … ]]` tests. Quoted redirect targets (`> "src/x"`) are kept."""
    s = HEREDOC_RE.sub(r"<<H\3", cmd)
    s = QUOTED_RE.sub(lambda m: m.group(0) if m.group(1) else "''", s)
    return TEST_RE.sub("[[ ]]", s)


def scratch_vars(cmd: str) -> set[str]:
    """Variables the command points at scratch space: `D=/tmp/x`, `f=$(mktemp …)`, `M=~/.claude/…/memory/x`."""
    out = set()
    for m in ASSIGN_RE.finditer(cmd):
        val = m.group(3)
        if re.match(r"\$\(\s*mktemp\b", val) or SKIP_PATH_RE.search(val.rstrip("/") + "/"):
            out.add(m.group(1))
    return out


def bash_write(cmd: str, plan: bool = False) -> str | None:
    """A short label for what this Bash command writes, or None if it looks read-only.
    With plan=True, only writes to a plan file count (they are plan edits, not code edits)."""
    sh = shell_only(cmd)
    cds = [(c.start(), c.group(2)) for c in CD_RE.finditer(sh)]
    svars = scratch_vars(cmd)

    def segment(m: re.Match) -> str:
        nxt = SEP_RE.search(sh, m.end())
        return sh[m.start() : nxt.start() if nxt else len(sh)]

    def scratch(m: re.Match) -> bool:
        """Writes in /tmp, plans or memory: the segment names such a path (directly or through a variable
        set to one), or the last `cd` went there."""
        seg = segment(m)
        if SKIP_PATH_RE.search(seg) or any(re.search(r"\$\{?" + v + r"\b", seg) for v in svars):
            return True
        where = [d for pos, d in cds if pos < m.start()]
        return bool(where) and bool(SKIP_PATH_RE.search(where[-1].rstrip("/") + "/"))

    if plan:
        m = next((m for m in BASH_WRITE_RE.finditer(sh) if PLAN_IN_CMD_RE.search(segment(m))), None)
        return " ".join(segment(m).split())[:40] if m else None

    found = None
    if PR_GATE_RE.search(sh):
        found = next((m for m in GIT_WRITE_RE.finditer(sh) if not scratch(m)), None)  # only chained commits
    else:
        found = next((m for m in BASH_WRITE_RE.finditer(sh) if not scratch(m)), None)
        if not found and SCRIPT_WRITE_RE.search(cmd) and not SKIP_PATH_RE.search(cmd):
            found = next((m for m in SCRIPT_RE.finditer(sh) if not scratch(m)), None)
    if not found:
        return None
    return " ".join(sh[found.start() : found.start() + 60].split())[:40]


def as_dict(x) -> dict:
    """Transcripts and payloads are external input: treat anything that isn't an object as empty."""
    return x if isinstance(x, dict) else {}


def text_of(content, results: bool = True) -> str:
    """Text of a message; with results=False, tool_result blocks (tool output) are left out."""
    if isinstance(content, str):
        return content
    out = []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            out.append(str(b.get("text", "")))
        elif b.get("type") == "tool_result" and results:
            out.append(text_of(b.get("content")))
    return " ".join(out)


def tool_edit(name: str, tin: dict) -> str | None:
    """The edited path (or a bash label) if this tool call changes files, else None."""
    if name in EDIT_TOOLS:
        path = str_field(tin, "file_path") or str_field(tin, "notebook_path")
        return path if path and not SKIP_PATH_RE.search(path) else None
    if name == "Bash":
        label = bash_write(str(tin.get("command", "")))
        if label:
            return "bash: " + label
    return None


class Scan:
    """What the transcript says about edits and reviews.

    Positions are "<timestamp>#<line>" keys, so main and subagent events order by time when the
    transcript has timestamps and by line otherwise.
    """

    def __init__(self) -> None:
        self.last_review = ""  # last review start or RE-REVIEW (clears code edits)
        self.edits: list[tuple[str, str]] = []
        self.last_text = ""
        self.last_verdict = ""
        self.last_spawn = ""  # last reviewer spawn or RE-REVIEW
        self.plan_edits: list[str] = []


def _key(e: dict, i: int) -> str:
    return f"{e.get('timestamp', '')}#{i:08d}"


def verdict_in(content, typed: str, agent_calls: set[str]) -> bool:
    """A verdict delivered by the reviewer: a task notification or agent message, or the result of an
    Agent/SendMessage call. Read and Bash results (review files, docs, greps) never count."""
    if AGENT_REPORT_RE.search(typed) and VERDICT_RE.search(typed):
        return True
    for b in content if isinstance(content, list) else []:
        if (
            isinstance(b, dict)
            and b.get("type") == "tool_result"
            and isinstance(b.get("tool_use_id"), str)
            and b["tool_use_id"] in agent_calls
            and VERDICT_RE.search(text_of(b.get("content")))
        ):
            return True
    return False


def without_review_section(text: str) -> str:
    """The plan without its `## elenkhos review` record (which runs to the next heading of the same level or EOF)."""
    m = REVIEW_SECTION_RE.search(text)
    if not m:
        return text.strip()
    level = len(text[m.start() :].split(None, 1)[0])
    nxt = re.compile(r"^#{1," + str(level) + r"}\s", re.M).search(text, m.end())
    return (text[: m.start()] + (text[nxt.start() :] if nxt else "")).strip()


def record_only(name: str, tin: dict, last_body: str | None) -> bool:
    """True when a plan edit only adds or replaces the `## elenkhos review` record the protocol asks for."""
    if name == "Write":
        return last_body is not None and without_review_section(str(tin.get("content", ""))) == last_body
    if name in ("Edit", "MultiEdit"):
        pairs = tin.get("edits") if name == "MultiEdit" else [tin]
        pairs = pairs if isinstance(pairs, list) else []
        for p in (as_dict(p) for p in pairs):
            old, new = str(p.get("old_string", "")), str(p.get("new_string", ""))
            # Adding or replacing the record, with the rest of the hunk unchanged.
            if not REVIEW_SECTION_RE.search(new) or without_review_section(new) != without_review_section(old):
                return False
        return bool(pairs)
    return False


def scan(transcript_path: str) -> Scan:
    s = Scan()
    agent_calls: set[str] = set()
    plan_bodies: dict[str, str] = {}
    try:
        f = open(transcript_path, encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return s
    with f:
        for i, line in enumerate(f):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("isSidechain"):
                continue
            k = _key(e, i)
            content = as_dict(e.get("message")).get("content")
            if e.get("type") == "user":
                typed = text_of(content, results=False)  # what the user (or harness) said, not tool output
                if REVIEW_START_RE.search(typed):
                    s.last_review, s.edits = k, []
                if s.last_spawn and verdict_in(content, typed, agent_calls):
                    s.last_verdict = k
                continue
            if e.get("type") != "assistant" or not isinstance(content, list):
                continue
            texts = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    texts.append(str(b.get("text", "")))
                elif b.get("type") == "tool_use":
                    name, tin = str(b.get("name", "")), as_dict(b.get("input"))
                    if name in ("Agent", "SendMessage") and isinstance(b.get("id"), str):
                        agent_calls.add(b["id"])
                    if name == "Skill" and re.search(r"(^|:)elenkhos$", str(tin.get("skill", ""))):
                        s.last_review, s.edits = k, []
                    elif name == "Agent" and str(tin.get("subagent_type", "")) == REVIEWER:
                        s.last_review, s.edits, s.last_spawn = k, [], k
                    elif name == "SendMessage" and str(tin.get("message", "")).lstrip().startswith("RE-REVIEW"):
                        s.last_review, s.edits, s.last_spawn = k, [], k  # the resumed reviewer re-checks the fixes
                    elif name in EDIT_TOOLS and PLAN_PATH_RE.search(str(tin.get("file_path", ""))):
                        path = str(tin.get("file_path"))
                        if not record_only(name, tin, plan_bodies.get(path)):
                            s.plan_edits.append(k)
                        if name == "Write":
                            plan_bodies[path] = without_review_section(str(tin.get("content", "")))
                    else:
                        # One Bash command can write both a plan and code; record each.
                        if name == "Bash" and bash_write(str(tin.get("command", "")), plan=True):
                            s.plan_edits.append(k)
                        path = tool_edit(name, tin)
                        if path:
                            s.edits.append((k, path))
            if texts:
                s.last_text = "\n".join(texts)
                # Mode 1 (no reviewer subagent since the review started): main writes the verdict itself.
                if s.last_review and s.last_spawn < s.last_review and VERDICT_RE.search(s.last_text):
                    s.last_verdict = k
    s.edits.extend(subagent_edits(transcript_path, s.last_review))
    s.edits.sort()
    return s


def subagent_edits(transcript_path: str, since: str) -> list[tuple[str, str]]:
    """Edits made by this session's subagents after `since` (elenkhos reviewers excluded)."""
    try:
        files = sorted((Path(transcript_path).with_suffix("") / "subagents").glob("*.jsonl"))
    except (OSError, TypeError, ValueError):
        return []
    since_ts = since.split("#", 1)[0]
    out: list[tuple[str, str]] = []
    for fp in files:
        try:
            meta = json.loads(fp.with_suffix(".meta.json").read_text())
        except (OSError, ValueError):
            meta = {}
        if isinstance(meta, dict) and meta.get("agentType") == REVIEWER:
            continue
        try:
            f = open(fp, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for i, line in enumerate(f):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    continue
                content = as_dict(e.get("message")).get("content")
                if e.get("type") != "assistant" or not isinstance(content, list):
                    continue
                ts = str(e.get("timestamp", ""))
                # After a review, only edits we can place after it count.
                if since and (not ts or not since_ts or ts <= since_ts):
                    continue
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        path = tool_edit(str(b.get("name", "")), as_dict(b.get("input")))
                        if path:
                            out.append((f"{ts}#{i:08d}", path))
    return out


def reason(edits) -> str:
    files = sorted({p for _, p in edits})
    shown = ", ".join(p if p.startswith("bash: ") else os.path.basename(p) for p in files[:6])
    shown += " ..." if len(files) > 6 else ""
    return (
        f"elenkhos auto self-review: this session changed {len(files)} file(s) ({shown}) since the last "
        "elenkhos review. Before reporting the work as done, or opening or merging a PR, run the elenkhos "
        "skill in self mode (`/elenkhos --self`) so an independent reviewer cross-examines it. A plan's SHIP "
        "does not cover the code built from it. If the change is genuinely trivial (typo, comment, docs "
        "wording), say `elenkhos: trivial` with a one-line reason instead."
    )


def deny(why: str) -> None:
    out = {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}
    }
    print(json.dumps(out))


def plan_gate(s: Scan, session: str) -> None:
    if TRIVIAL_RE.search(s.last_text):
        return
    if s.last_spawn and s.last_verdict < s.last_spawn:
        if not already_nudged(session, "plan_pending", s.last_spawn):
            mark_nudged(session, "plan_pending", s.last_spawn)
            deny(
                "elenkhos: a reviewer is still cross-examining (no VERDICT since it was spawned or last sent "
                "RE-REVIEW). Answer its open round and wait for the verdict before leaving plan mode."
            )
        return
    if not s.plan_edits or s.plan_edits[-1] < s.last_verdict:
        return
    if already_nudged(session, "plan_edit", s.plan_edits[-1]):
        return
    mark_nudged(session, "plan_edit", s.plan_edits[-1])
    if s.last_verdict:
        deny(
            "elenkhos: the plan changed after the last elenkhos verdict. Send the reviewer "
            "`RE-REVIEW <loop> → <plan file>` and get a verdict on the edited plan before leaving plan mode."
        )
    else:
        deny(
            "elenkhos: this plan hasn't been reviewed. Run the elenkhos skill on the plan file so an "
            "independent reviewer cross-examines it before you present it, or say `elenkhos: trivial` with "
            "a one-line reason."
        )


def command_of(data: dict) -> str:
    return str_field(as_dict(data.get("tool_input")), "command")


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(data, dict):  # malformed payload: never crash (a crash would fail the gate open)
        return 0
    if disabled():
        return 0
    event = data.get("hook_event_name")
    session = str_field(data, "session_id")
    transcript = str_field(data, "transcript_path")
    if data.get("agent_type"):  # subagents never gate
        return 0

    if event == "Stop":
        if data.get("stop_hook_active") or not opted_in(data):
            return 0
        s = scan(transcript)
        last_text = str_field(data, "last_assistant_message") or s.last_text
        if not s.edits or TRIVIAL_RE.search(last_text or "") or not DONE_RE.search(last_text or ""):
            return 0
        last_key = s.edits[-1][0]
        if already_nudged(session, "stop", last_key):
            return 0
        mark_nudged(session, "stop", last_key)
        print(json.dumps({"decision": "block", "reason": reason(s.edits)}))
        return 0

    if event != "PreToolUse":
        return 0
    tool = data.get("tool_name")
    if tool == "ExitPlanMode":
        plan_gate(scan(transcript), session)
    elif tool == "Bash" and PR_GATE_RE.search(command_of(data)):
        s = scan(transcript)
        if s.edits and not TRIVIAL_RE.search(s.last_text):
            deny(reason(s.edits))
    return 0


if __name__ == "__main__":
    sys.exit(main())
