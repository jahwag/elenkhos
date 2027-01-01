"""Codex 0.180 hook. Only a registered reviewer's SubagentStop can approve a revision."""

import json
import os
import re
import runpy
import shlex
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

# Share Claude's detectors without putting the working directory on sys.path under python -I.
common = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("auto-self-review.py"))))
REVIEWER = Path(__file__).resolve().parents[1] / "agents/reviewer.md"
BRIEF = re.compile(
    r"Elenkhos code review\nRound dir: (/[^\n]*/elenkhos\.[a-zA-Z0-9]+)\n"
    rf"Read and follow {re.escape(str(REVIEWER))}\nTarget: whole branch vs [^\n]+\n"
)
SPAWNS = {"spawn_agent", "collaborationspawn_agent", "collaboration.spawn_agent"}
PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
REPO_FLAG = r"(?:\s+(?:-R\s*|--repo(?:=|\s+))\S+)?"
PR_COMMAND = re.compile(
    rf"""(?:^|[\s;&|('"/])(?:(?:gh|glab){REPO_FLAG}\s+(?:pr|mr){REPO_FLAG}\s+(?:create|merge)|hub\s+pull-request)\b"""
)
REASON = (
    "Elenkhos requires an independent SHIP on this revision. Run $elenkhos --self "
    "with a fresh isolated code reviewer, answer its rounds and wait for SHIP. "
    "After any edit or commit, start a new review. Run PR commands separately from writes."
)


SHELL = r"\b(?:ba|da|z|k)?sh\b"
SHELL_STRING = re.compile(SHELL + r"""\s+-\w*c\s+(['"])(.*?)\1""", re.S)
SHELL_DOC = re.compile(SHELL + r"[^;&|\n]*$")
GIT_EDIT = re.compile(
    r"\bgit\s+(?:(?:-c\s+\S+|--\S+|-C\s+(?P<repo>\S+))\s+)*"
    r"(?P<verb>commit|am|apply|cherry-pick|revert|rm|mv|merge|rebase|pull|reset|restore|checkout|switch|clean"
    r"|stash(?:\s+(?:push|pop|apply|save|branch))?(?!\s+(?:list|show)\b))(?=$|[\s;&|)])"
)


def shell_source(cmd: str) -> str:
    """Expose shell -c and shell heredocs before stripping quoted data and other heredocs."""
    cmd = cmd.replace("\\\n", "")
    cmd = SHELL_STRING.sub(r"(\2)", cmd)

    def heredoc(m: re.Match) -> str:
        if SHELL_DOC.search(cmd, 0, m.start()):
            return "\n" + m.group(0).split("\n", 1)[1]
        return m.group(0)

    return common.HEREDOC_RE.sub(heredoc, cmd)


def file_command(cmd: str) -> bool:
    """Common file operations outside the redirect, script and git heuristics."""
    scratch = False
    variables = common.scratch_vars(cmd)
    for part in common.SEP_RE.split(common.HEREDOC_RE.sub(r"<<H\3", cmd)):
        if not re.match(r"\s*(?:cd|cp|mv|rm|touch)\s", part):
            continue
        try:
            tool, *args = shlex.split(part)
        except ValueError:
            continue
        paths = [arg for arg in args if not arg.startswith("-")]
        if tool == "cd":
            scratch = bool(paths and common.SKIP_PATH_RE.search(paths[-1].rstrip("/") + "/"))
            continue
        for path in paths[-1:] if tool == "cp" else paths:
            if any(re.match(r"\$\{?" + name + r"\b", path) for name in variables):
                continue
            if not common.SKIP_PATH_RE.search(path) and (not scratch or path.startswith("/")):
                return True
    return False


def shell_commands(cmd: str):
    yield cmd
    # Double quotes allow command substitution. Look at the command before the
    # first closing parenthesis even when a nested substitution computes a flag.
    executable = re.sub(r"'[^']*'", "''", common.HEREDOC_RE.sub(r"<<H\3", cmd))
    for match in re.finditer(r"(?:\$\(|`)([^)`]+)", executable):
        yield match[1]


# A scratch log is not the target of an earlier redirect or in-place edit.
SCRATCH_LOG = re.compile(r""">>?\s*(?:"/tmp/[^"]*"|'/tmp/[^']*'|/tmp/[^\s;&|<>]+)""")


def shell_write(cmd: str) -> bool:
    cmd = SCRATCH_LOG.sub(">/dev/null", cmd)
    # Git changes its repo even if the input patch, message or output lives under /tmp.
    sh = common.shell_only(cmd)
    for match in GIT_EDIT.finditer(sh):
        end = common.SEP_RE.search(sh, match.end())
        args = sh[match.end() : end.start() if end else None].split()
        options = set(args[: args.index("--")] if "--" in args else args)
        if match["verb"] == "apply":
            if options & {"--check", "--stat", "--numstat", "--summary"} and "--apply" not in options:
                continue
        elif "--dry-run" in options or (match["verb"] in {"rm", "mv", "clean"} and "-n" in options):
            continue
        repo = match["repo"]
        if repo:
            if not common.SKIP_PATH_RE.search(repo.rstrip("/") + "/"):
                return True
        elif common.bash_write(sh[: match.start()] + "git commit"):
            return True
    # Git was checked above. Keep the shared detector from counting Git dry runs.
    cmd = GIT_EDIT.sub("git status", cmd)
    # Claude ignores redirects on PR invocations. Check other commands in the same call too.
    return bool(common.bash_write(PR_COMMAND.sub(" publish", cmd))) or file_command(cmd)


def written(data: dict, write: bool) -> bool:
    result = data.get("tool_response")
    if isinstance(result, dict) and (result.get("exit_code", 0) != 0 or result.get("success") is False):
        return False
    if data.get("tool_name") == "apply_patch":
        if isinstance(result, str) and result.startswith("Exit code: ") and not result.startswith("Exit code: 0\n"):
            return False
    # 0.180 Bash returns raw output, even for a nonzero exit. Never interpret stdout as status.
    return write


def reviewer_matches(data: dict, review: dict) -> bool:
    agent = common.str_field(data, "agent_id")
    if not agent or agent == data["session_id"]:
        return False
    if review.get("agent_id"):
        return agent == review["agent_id"]

    # Multi-agent v2 returns a task path from spawn, but a thread UUID at stop.
    # Only use the header of Codex's own child transcript, never its conversation.
    path = common.str_field(data, "agent_transcript_path")
    if not review.get("task_name") or not path:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            entry = common.as_dict(json.loads(f.readline()))
    except (OSError, ValueError):
        return False
    meta = common.as_dict(entry.get("payload"))
    return (
        entry.get("type") == "session_meta"
        and meta.get("id") == agent
        and meta.get("parent_thread_id") == data["session_id"]
        and meta.get("agent_path") == review["task_name"]
    )


def register(data: dict, state: dict) -> None:
    args = common.as_dict(data.get("tool_input"))
    call = common.str_field(data, "tool_use_id")
    if data.get("agent_id") or not call or args.get("fork_turns") != "none":
        return
    match = BRIEF.match(common.str_field(args, "message"))
    if not match:
        return
    directory = match[1]
    if data["hook_event_name"] == "PreToolUse":
        # Capture the revision before dispatch. An intervening write clears this registration.
        state["approved"] = False
        state["review"] = {"call": call, "directory": directory, "revision": state["revision"]}
    elif data["hook_event_name"] == "PostToolUse":
        review = state.get("review", {})
        if review.get("call") != call or review.get("directory") != directory:
            return
        response = data.get("tool_response")
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except ValueError:
                return
        result = common.as_dict(response)
        task = common.str_field(args, "task_name")
        if task and result.get("task_name") == f"/root/{task}":
            review["task_name"] = result["task_name"]
        elif common.str_field(result, "agent_id"):
            review["agent_id"] = result["agent_id"]


def update(data: dict, state: dict, pr: bool, write: bool) -> str | None:
    event = data.get("hook_event_name")
    revision = state["revision"]
    call = [common.str_field(data, "agent_id"), common.str_field(data, "tool_use_id")]
    queue = "patches" if data.get("tool_name") == "apply_patch" else "pending"
    pending = state.get(queue, [])
    if pr:
        if pending:
            return "waiting"
        # PostToolUse would be too late for a write and publish in the same shell call.
        # A pristine session has no approval field. Explicit code review starts
        # gating even when the branch was written before this session began.
        if not state.get("approved", revision == 0) or state.get("patches") or write:
            return "deny"
    elif event == "SubagentStop":
        review = state.get("review", {})
        if review.get("revision") == revision and reviewer_matches(data, review):
            message = common.str_field(data, "last_assistant_message").strip()
            if message.startswith("VERDICT"):
                state["approved"] = message == f"VERDICT → {review['directory']}/verdict.md | SHIP"
                if state["approved"]:
                    # Verification failures have no post event. Only a fresh reviewer
                    # can clear these reservations. A later successful post still invalidates.
                    state.pop("patches", None)
                del state["review"]
    elif event == "Stop":
        message = common.str_field(data, "last_assistant_message")
        if (
            revision
            and not state.get("approved")
            and state.get("reminded") != revision
            and not data.get("stop_hook_active")
            and not data.get("agent_id")
            and common.opted_in(data)
            and common.DONE_RE.search(message)
            and not common.TRIVIAL_RE.search(message)
        ):
            state["reminded"] = revision
            return "remind"
    elif common.str_field(data, "tool_name") in SPAWNS:
        register(data, state)
    elif event == "PreToolUse" and write:
        # A child can commit and keep running before the parent's next command.
        if queue == "patches":
            state.pop("review", None)
        if call not in pending:
            state[queue] = [*pending, call]
    elif event == "PostToolUse":
        if call in pending:
            pending.remove(call)
        if written(data, write):
            state.pop("review", None)
            state["approved"] = False
            state["revision"] = revision + 1
    return None


def handle(data: dict, pr: bool, write: bool) -> str | None:
    session = common.str_field(data, "session_id")
    base = os.environ.get("PLUGIN_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not session or not base:
        raise ValueError("Missing Codex session_id or PLUGIN_DATA")
    Path(base).mkdir(parents=True, exist_ok=True)
    # Serialize read-modify-write across the parent and all children sharing this session.
    with closing(sqlite3.connect(Path(base) / "codex.db")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        row = db.execute("SELECT state FROM sessions WHERE id = ?", (session,)).fetchone()
        state = json.loads(row[0]) if row else {"revision": 0}
        if not isinstance(state, dict) or type(state.get("revision")) is not int:
            raise ValueError("Invalid Elenkhos session state")
        action = update(data, state, pr, write)
        encoded = json.dumps(state)
        if not row or encoded != row[0]:
            db.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?)", (session, encoded))
        return action


def main() -> None:
    if common.disabled():
        return
    try:
        data = common.as_dict(json.load(sys.stdin))
    except ValueError:
        return
    pr = write = False
    if data.get("tool_name") == "Bash":
        for cmd in shell_commands(shell_source(common.command_of(data))):
            if data.get("hook_event_name") == "PreToolUse" and PR_COMMAND.search(common.shell_only(cmd)):
                pr = True
            write = write or shell_write(cmd)
        if not pr and not write:
            return
    elif data.get("tool_name") == "apply_patch":
        write = any(not common.SKIP_PATH_RE.search(p) for p in PATCH_PATH.findall(common.command_of(data)))
    try:
        action = handle(data, pr, write)
    except (OSError, ValueError, sqlite3.Error) as exc:
        error = f"Elenkhos could not read or record review state: {exc}"
        if pr:
            common.deny(error)
        else:
            print(json.dumps({"systemMessage": error}))
        return
    if action == "waiting":
        common.deny("Wait for pending shell writes to finish before review. " + REASON)
    elif action == "deny":
        common.deny(REASON)
    elif action == "remind":
        print(json.dumps({"decision": "block", "reason": REASON}))


if __name__ == "__main__":
    main()
