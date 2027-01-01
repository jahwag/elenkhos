"""Codex 0.180 hook. A PR can only publish a commit that an isolated reviewer's final line SHIPs."""

import json
import os
import re
import runpy
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

# Share Claude's detectors without putting the working directory on sys.path under python -I.
common = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("auto-self-review.py"))))
# Codex encrypts the spawn message before hooks see it. The task name and fork mode stay readable.
REVIEW_TASK = re.compile(r"elenkhos_review(?:_\w+)?")
SHA = r"([0-9a-f]{40}|[0-9a-f]{64})"
SHIP = re.compile(r"VERDICT → /\S*/elenkhos\.[A-Za-z0-9]+/verdict\.md \| SHIP " + SHA)
# Approval needs the exact line. A refusal counts whatever surrounds it.
REFUSAL = re.compile(rf"VERDICT\s*(?:→|->|:).*?(?:FIX THEN RE-REVIEW|DON['’]T SHIP|BLOCKED)\b(?:.*?\b{SHA}\b)?")
# reviewers: task -> [edit count, time] at spawn. approved: commit -> when its review started.
DEFAULTS = {"revision": 0, "reviewed": 0, "reminded": 0, "reviewers": {}, "approved": {}, "rejected": ""}
SPAWNS = {"spawn_agent", "collaborationspawn_agent", "collaboration.spawn_agent"}
PATCH_PATH = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M)
REPO_FLAG = r"(?:\s+(?:-R\s*|--repo(?:=|\s+))\S+)?"
PR_COMMAND = re.compile(
    rf"""(?:^|[\s;&|('"/])(?:(?P<tool>gh|glab){REPO_FLAG}\s+(?:pr|mr){REPO_FLAG}\s+(?P<verb>create|merge)"""
    r"|hub\s+pull-request)\b"
)
# What names the published commit. Short flags can be combined with boolean ones (`-dH branch`).
REV_FLAG = {
    ("gh", "create"): r"--head[=\s]\s*|-[defw]*H[=\s]?\s*",
    ("gh", "merge"): r"--match-head-commit[=\s]\s*",
    ("glab", "create"): r"--source-branch[=\s]\s*|-[fwy]*s[=\s]?\s*",
    ("glab", "merge"): r"--sha[=\s]\s*",
    (None, None): r"--head[=\s]\s*|-h[=\s]?\s*",
}
CHDIR = re.compile(r"(?<![\w./-])(?:cd|pushd|popd)(?![\w./-])")
REASON = (
    "Elenkhos requires an independent SHIP on the exact commit this publishes. Commit your work, "
    "run $elenkhos --self with a fresh isolated code reviewer, answer its rounds and wait for SHIP. "
    "A new commit needs a new review. Run PR commands separately from writes. Create the PR from the worktree "
    "that has the commit, or with --head <branch>. Merge with --match-head-commit <full SHA> (glab: --sha)."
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
    """Each command to inspect, with the shell text before it."""
    yield "", cmd
    # Double quotes allow command substitution. Look at the command before the
    # first closing parenthesis even when a nested substitution computes a flag.
    executable = re.sub(r"'[^']*'", "''", common.HEREDOC_RE.sub(r"<<H\3", cmd))
    for match in re.finditer(r"(?:\$\(|`)([^)`]+)", executable):
        yield executable[: match.start()] + "(", match[1]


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


def flatten(cmd: str) -> str:
    """One line of shell words. Prose in quotes is blanked, quoted plain words keep their value."""

    def word(m: re.Match) -> str:
        return (m[1] or "") + (m[2][1:-1] if re.fullmatch(r"[\w./:@+-]+", m[2][1:-1]) else "''")

    return common.QUOTED_RE.sub(word, common.HEREDOC_RE.sub(r"<<H\3", cmd)).replace("\n", ";")


def resolve(where: str, rev: str) -> tuple[str, int]:
    """The full SHA and commit time, or an empty SHA when Git can't tell."""
    if rev.startswith("-"):
        return "", 0
    cmd = ["git", "-C", where, "rev-list", "-1", "--timestamp", rev + "^{commit}", "--"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, ValueError, subprocess.SubprocessError):
        out = []
    return (out[1], int(out[0])) if len(out) == 2 else ("", 0)


def published(source: str, cwd: str) -> list[tuple[str, str, int]]:
    """The directory, commit and commit time behind each PR command."""
    out = []
    for before, cmd in shell_commands(source):
        flat = flatten(cmd)
        for match in PR_COMMAND.finditer(flat):
            # A `cd` in a closed subshell or substitution does not move this command.
            path, outer = re.sub(r"`[^`]*`", "", flatten(before) + flat[: match.start()]).replace("`", "("), ""
            while path != outer:
                path, outer = re.sub(r"\([^()]*\)", "", path), path
            followed = [os.path.expanduser(cd[2]) for cd in common.CD_RE.finditer(path)]
            where = os.path.join(cwd, *followed)
            end = common.SEP_RE.search(flat, match.end())
            args = flat[match.end() : end.start() if end else None]
            revs = re.findall(rf"(?:^|\s)(?:{REV_FLAG[match['tool'], match['verb']]})([^\s)]+)", args)
            if len(CHDIR.findall(path)) > len(followed) or (match["verb"] == "merge" and not revs):
                # Local HEAD says nothing about the PR being merged. The flag makes the host check it.
                out.append((where, "", 0))
            else:
                # gh accepts owner:branch for a fork.
                out.append((where, *resolve(where, revs[-1].split(":")[-1] if revs else "HEAD")))
    return out


def patched(data: dict) -> bool:
    result = data.get("tool_response")
    if isinstance(result, dict):
        return result.get("exit_code", 0) == 0 and result.get("success") is not False
    return not (isinstance(result, str) and result.startswith("Exit code: ") and not result.startswith("Exit code: 0\n"))


def reviewer_task(data: dict, state: dict) -> tuple[str, bool]:
    """The registered task behind this agent, and whether it opened the reviewer instructions."""
    agent = common.str_field(data, "agent_id")
    if not agent or agent == data["session_id"]:
        return "", False
    # Spawn returns a task path and stop a thread UUID. Codex's own child transcript links them.
    # Tool calls in it are readable even though the brief is not.
    try:
        with open(common.str_field(data, "agent_transcript_path"), encoding="utf-8", errors="replace") as f:
            entry = common.as_dict(json.loads(f.readline()))
            meta = common.as_dict(entry.get("payload"))
            task = common.str_field(meta, "agent_path")
            if (
                entry.get("type") != "session_meta"
                or meta.get("id") != agent
                or meta.get("parent_thread_id") != data["session_id"]
                or task not in state["reviewers"]
            ):
                return "", False
            for line in f:
                if "agents/reviewer.md" in line:
                    payload = common.as_dict(common.as_dict(json.loads(line)).get("payload"))
                    if payload.get("type") in {"custom_tool_call", "function_call"}:
                        return task, True
            return task, False
    except (OSError, ValueError):
        return "", False


def record_verdict(data: dict, state: dict) -> None:
    message = common.str_field(data, "last_assistant_message").strip()
    if "VERDICT" not in message:
        return
    task, instructed = reviewer_task(data, state)
    if not task:
        return
    ship = SHIP.fullmatch(message)
    refusal = REFUSAL.search(message)
    if refusal:
        # Without a commit it could be about any of them.
        state["approved"] = {c: t for c, t in state["approved"].items() if refusal[1] and c != refusal[1]}
    elif not ship:
        state["rejected"] = (
            f"{task} did not end with exactly `VERDICT → <round dir>/verdict.md | SHIP <full commit SHA>`. "
            "Ask it for that line alone."
        )
    elif not instructed:
        state["rejected"] = f"{task} never opened agents/reviewer.md. Spawn a reviewer with the full brief."
    else:
        revision, started = state["reviewers"][task]
        state["rejected"] = ""
        state["approved"][ship[1]] = started
        state["reviewed"] = max(state["reviewed"], revision)


def update(data: dict, state: dict, commits: list[tuple[str, str, int]], write: bool) -> str | None:
    """Record the event. Returns why to deny a PR command or send a reminder."""
    event = data.get("hook_event_name")
    tool = common.str_field(data, "tool_name")
    revision = state["revision"]
    if commits:
        if write:
            # The commit checked here would not be the one that gets published.
            return REASON
        # A pristine session isn't gated. An explicit code review starts gating even when
        # the branch was written before this session began.
        if not revision and not state["reviewers"]:
            return None
        for where, commit, committed in commits:
            if not commit:
                return f"Could not tell which commit this publishes from {where}. {REASON}"
            if commit not in state["approved"]:
                return " ".join(filter(None, [f"{commit[:12]} in {where} has no SHIP.", state["rejected"], REASON]))
            if committed > state["approved"][commit]:
                return f"{commit[:12]} in {where} was committed after its review started. {REASON}"
    elif event == "SubagentStop":
        record_verdict(data, state)
    elif event == "Stop":
        message = common.str_field(data, "last_assistant_message")
        if (
            revision > state["reviewed"]
            and state["reminded"] != revision
            and not data.get("stop_hook_active")
            and not data.get("agent_id")
            and common.opted_in(data)
            and common.DONE_RE.search(message)
            and not common.TRIVIAL_RE.search(message)
        ):
            state["reminded"] = revision
            return REASON
    elif tool in SPAWNS:
        args = common.as_dict(data.get("tool_input"))
        task = common.str_field(args, "task_name")
        isolated = args.get("fork_turns") == "none" and not data.get("agent_id")
        if event == "PreToolUse" and isolated and REVIEW_TASK.fullmatch(task):
            state["reviewers"][f"/root/{task}"] = [revision, time.time()]
            state["rejected"] = ""
    elif write and (event == "PreToolUse" if tool == "Bash" else event == "PostToolUse" and patched(data)):
        # Bash counts from the start. It reports no exit status, and a child can commit and keep running.
        state["revision"] = revision + 1
    return None


def handle(data: dict, commits: list[tuple[str, str, int]], write: bool) -> str | None:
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
        stored = json.loads(row[0]) if row else {"revision": 0}
        if not isinstance(stored, dict) or type(stored.get("revision")) is not int:
            raise ValueError("Invalid Elenkhos session state")
        # Fields from an older hook version have other types or names. They never carry an approval over.
        state = {k: stored[k] if type(stored.get(k)) is type(v) else v for k, v in DEFAULTS.items()}
        action = update(data, state, commits, write)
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
    commits = []
    write = False
    if data.get("tool_name") == "Bash":
        if data.get("hook_event_name") != "PreToolUse":
            return
        source = shell_source(common.command_of(data))
        for _, cmd in shell_commands(source):
            write = write or shell_write(cmd)
            if not commits and PR_COMMAND.search(common.shell_only(cmd)):
                cwd = common.str_field(data, "cwd")
                commits = published(source, cwd) or [(cwd, "", 0)]
        if not commits and not write:
            return
    elif data.get("tool_name") == "apply_patch":
        write = any(not common.SKIP_PATH_RE.search(p) for p in PATCH_PATH.findall(common.command_of(data)))
    try:
        action = handle(data, commits, write)
    except (OSError, ValueError, sqlite3.Error) as exc:
        error = f"Elenkhos could not read or record review state: {exc}"
        if commits:
            common.deny(error)
        else:
            print(json.dumps({"systemMessage": error}))
        return
    if action and commits:
        common.deny(action)
    elif action:
        print(json.dumps({"decision": "block", "reason": action}))


if __name__ == "__main__":
    main()
