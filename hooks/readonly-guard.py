#!/usr/bin/env python3
"""elenkhos read-only guard (PreToolUse + UserPromptSubmit hook).

Inert unless a review is active:
  * reviewer mode: the tool call comes from the `elenkhos:reviewer` subagent
    (hook input `agent_type`). Anything not provably read-only is DENIED; the
    reviewer must relay the command to the main session instead.
  * interactive mode: the session has an armed marker (set by `/elenkhos`, a
    Skill call to elenkhos, or `: elenkhos-guard-on`; cleared by
    `: elenkhos-guard-off`; expires after 12h). Anything not provably
    read-only becomes ASK, so the human approves it.

Allowed calls produce no output (exit 0), so the user's normal permission
settings still apply. The guard never grants permission, it only narrows it.

This is a deny-by-default allowlist over shell syntax. It is a guard against
accidents and overreach, not a sandbox against a hostile process.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

MARKER_TTL_S = 12 * 3600
REVIEWER_AGENT_RE = re.compile(r"(^|:)elenkhos[-:]?reviewer$|^elenkhos:reviewer$")
SKILL_RE = re.compile(r"(^|:)elenkhos$")
ARM_CMD = ": elenkhos-guard-on"
DISARM_CMD = ": elenkhos-guard-off"


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
def state_dir() -> Path:
    base = os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.expanduser("~/.claude/elenkhos-state")
    p = Path(base) / "sessions"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_id(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")


def arm(session_id: str) -> None:
    (state_dir() / f"{_safe_id(session_id)}.json").write_text(
        json.dumps({"armed_at": time.time()})
    )


def disarm(session_id: str) -> None:
    try:
        (state_dir() / f"{_safe_id(session_id)}.json").unlink()
    except FileNotFoundError:
        pass


def is_armed(session_id: str) -> bool:
    f = state_dir() / f"{_safe_id(session_id)}.json"
    try:
        data = json.loads(f.read_text())
    except (FileNotFoundError, ValueError):
        return False
    if time.time() - float(data.get("armed_at", 0)) > MARKER_TTL_S:
        disarm(session_id)
        return False
    return True


# --------------------------------------------------------------------------
# path rules
# --------------------------------------------------------------------------
def tmp_roots() -> list[str]:
    roots = {"/tmp", os.path.realpath("/tmp")}
    t = os.environ.get("TMPDIR")
    if t:
        roots.add(t.rstrip("/"))
        roots.add(os.path.realpath(t))
    return [r.rstrip("/") for r in roots if r]


def in_round_dir(path: str) -> bool:
    """True if path is inside a `<tmp>/elenkhos.*` scratch directory."""
    if not path:
        return False
    rp = os.path.realpath(os.path.expanduser(path))
    for root in tmp_roots():
        prefix = root + "/elenkhos."
        if rp.startswith(prefix) and "/" in rp[len(prefix):]:
            return True
    return False


def in_plans_dir(path: str) -> bool:
    rp = os.path.realpath(os.path.expanduser(path or ""))
    plans = os.path.realpath(os.path.expanduser("~/.claude/plans"))
    return rp.startswith(plans + "/") and rp.endswith(".md")


def redirect_target_ok(target: str) -> bool:
    return target in ("/dev/null", "/dev/stdout", "/dev/stderr") or in_round_dir(target)


# --------------------------------------------------------------------------
# SQL / query checks
# --------------------------------------------------------------------------
SQL_READ_START = re.compile(r"^\s*(\(?\s*select|with|show|explain|describe|desc|values|table|\\d\w*|\\l|\\dt|pragma\s+table_info)\b", re.I)
SQL_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|merge|copy|call|do|vacuum|reindex|"
    r"cluster|lock|attach|detach|replace|upsert|rename|optimize|kill|system|set\s+role|"
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|setval|nextval|lo_import|lo_export|dblink\w*|"
    r"into\s+outfile|load_file|load\s+data)\b",
    re.I,
)


def sql_read_only(sql: str) -> bool:
    if not sql or not sql.strip():
        return False
    stmts = [s for s in re.split(r";", sql) if s.strip()]
    if not stmts:
        return False
    for s in stmts:
        st = s.strip()
        if st.startswith("."):  # sqlite dot-commands
            if not re.match(r"^\.(tables|schema|indexes|indices|headers|mode|width|dbinfo)\b", st):
                return False
            continue
        if not SQL_READ_START.match(st):
            return False
    # EXPLAIN ANALYZE <write> executes the write; WITH ... DELETE writes.
    return not SQL_WRITE_WORDS.search(sql)


MONGO_WRITE = re.compile(
    r"(?<![\w$])(insert\w*|update\w*|delete\w*|remove|drop\w*|replace\w*|rename\w*|create\w*|bulkWrite|"
    r"findAndModify|findOneAnd\w+|\$out|\$merge|eval|shutdown\w*|copyDatabase|runCommand|adminCommand)(?![\w$])"
)
MONGO_READ = re.compile(r"\b(find|findOne|aggregate|count|countDocuments|estimatedDocumentCount|distinct|getCollectionNames|stats|getIndexes|explain|show)\b")

REDIS_READ = {
    "get", "mget", "keys", "scan", "sscan", "hscan", "zscan", "ttl", "pttl", "type", "exists", "strlen",
    "hget", "hgetall", "hkeys", "hvals", "hlen", "hmget", "llen", "lrange", "lindex", "scard", "smembers",
    "sismember", "zcard", "zrange", "zrangebyscore", "zscore", "zrank", "info", "dbsize", "ping", "memory",
    "xlen", "xrange", "xrevrange", "xinfo", "pubsub", "slowlog", "client", "config",
}


# --------------------------------------------------------------------------
# bash
# --------------------------------------------------------------------------
class Verdict(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def bad(reason: str):
    raise Verdict(reason)


SEPARATORS = {";", "&&", "||", "|", "&", "|&", "\n"}
REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&", "<", "<<", "<<<", "<>"}

READ_UTILS = {
    "cat", "ls", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "ag", "jq", "yq", "diff", "cmp",
    "stat", "file", "date", "pwd", "echo", "printf", "true", "false", "which", "type", "command", "uname",
    "whoami", "id", "hostname", "sort", "uniq", "cut", "tr", "column", "nl", "basename", "dirname",
    "realpath", "readlink", "du", "df", "ps", "free", "uptime", "tree", "md5sum", "sha1sum", "sha256sum",
    "base64", "xxd", "od", "hexdump", "strings", "test", "[", "cd", "sleep", "comm", "paste", "fold",
    "rev", "tac", "expand", "fmt", "seq", "lsof", "ss", "netstat", "dig", "nslookup", "host", "ping",
    "openssl", "zcat", "gzip", "zgrep", "bzcat", "xzcat", "journalctl", "systemctl", "printenv", "getent",
    "nproc", "lscpu", "lsblk", "mount", "env", "time", "timeout", "nice", "xargs", "tee", "sed", "awk",
    "gawk", "find", "git", "gh", "curl", "wget", "ssh", "docker", "podman", "kubectl", "psql",
    "clickhouse-client", "clickhouse", "mysql", "sqlite3", "mongosh", "mongo", "redis-cli", "aws",
    "gcloud", "az", "hcloud", "wrangler", "terraform", "tofu", "stripe", "dmesg", "tar", "unzip", "npm",
    "pnpm", "yarn", "pip", "uv", "cargo", "go", "helm", "jj",
}

ALWAYS_DENIED_HEADS = {
    "sudo", "su", "doas", "eval", "exec", "source", ".", "bash", "sh", "zsh", "fish", "dash", "ksh",
    "python", "python3", "python2", "node", "deno", "bun", "ruby", "perl", "php", "lua", "osascript",
    "rm", "rmdir", "mv", "cp", "dd", "mkfs", "chmod", "chown", "chgrp", "ln", "touch", "mkdir",
    "truncate", "shred", "kill", "pkill", "killall", "reboot", "shutdown", "crontab", "at", "nohup",
    "screen", "tmux", "install", "patch", "rsync", "scp", "sftp", "make", "vi", "vim", "nano", "emacs",
}


def tokenize(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>")
    lex.whitespace_split = True
    lex.commenters = ""
    out = []
    for tok in lex:
        out.append(tok)
    return out


def split_segments(tokens: list[str]) -> list[list[str]]:
    segs, cur = [], []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in SEPARATORS:
            if cur:
                segs.append(cur)
            cur = []
        elif t in REDIRECTS or re.fullmatch(r"\d*(>>?|>&|<|&>>?)", t):
            op = t.lstrip("0123456789")
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if op in ("<<",):
                bad("heredocs are not allowed while a review is active")
            if op in ("<", "<<<"):
                i += 2
                continue
            if op == ">&" and re.fullmatch(r"\d+|-", nxt):
                i += 2
                continue
            if not redirect_target_ok(nxt):
                bad(f"output redirection to {nxt!r} (only /dev/null or the elenkhos round dir)")
            i += 2
            continue
        else:
            cur.append(t)
        i += 1
    if cur:
        segs.append(cur)
    return segs


def check_command_string(cmd: str, depth: int = 0) -> None:
    if depth > 4:
        bad("command nesting too deep")
    if cmd.strip() in ("", ":"):
        return
    if "$(" in cmd or "`" in cmd or "<(" in cmd or ">(" in cmd:
        bad("command substitution / process substitution")
    try:
        tokens = tokenize(cmd)
    except ValueError as e:
        bad(f"unparseable command ({e})")
    for seg in split_segments(tokens):
        check_segment(seg, depth)


def strip_prefixes(seg: list[str]) -> list[str]:
    """Drop leading VAR=x assignments and harmless wrappers (env/time/timeout/nice/command)."""
    i = 0
    while i < len(seg):
        t = seg[i]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", t):
            i += 1
            continue
        if t in ("env", "time", "nice", "command") and i + 1 < len(seg):
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
            continue
        if t == "timeout" and i + 1 < len(seg):
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
            if i < len(seg) and re.fullmatch(r"[\d.]+[smhd]?", seg[i]):
                i += 1
            continue
        break
    return seg[i:]


def opt_value(args: list[str], names: tuple[str, ...]) -> list[str]:
    """Collect values of options like -c X / --command=X / --command X."""
    vals = []
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                vals.append(args[i + 1])
            elif n.startswith("--") and a.startswith(n + "="):
                vals.append(a[len(n) + 1:])
            elif not n.startswith("--") and len(n) == 2 and a.startswith(n) and len(a) > 2 and not a.startswith("--"):
                vals.append(a[2:])
    return vals


def has_opt(args: list[str], *names: str) -> bool:
    for a in args:
        for n in names:
            if a == n or a.startswith(n + "="):
                return True
            if len(n) == 2 and not n.startswith("--") and a.startswith("-") and not a.startswith("--") and n[1] in a[1:] and len(a) <= 6:
                # combined short flags like -qO- / -it
                return True
    return False


def check_segment(seg: list[str], depth: int) -> None:
    seg = strip_prefixes(seg)
    if not seg:
        return
    head = os.path.basename(seg[0])
    args = seg[1:]
    if head == ":":
        return
    if head in ALWAYS_DENIED_HEADS:
        bad(f"`{head}` can execute or mutate arbitrarily")
    if head not in READ_UTILS:
        bad(f"`{head}` is not on the read-only allowlist")
    fn = HANDLERS.get(head)
    if fn:
        fn(args, depth)


# ---- per-command handlers -------------------------------------------------
def h_find(args, depth):
    for a in args:
        if a in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"):
            bad(f"find {a}")


def h_sed(args, depth):
    for a in args:
        if a.startswith("-i") or a.startswith("--in-place"):
            bad("sed -i edits files in place")
    scripts = opt_value(args, ("-e", "--expression")) or [a for a in args if not a.startswith("-")][:1]
    for s in scripts:
        if re.search(r"(^|[;}\s/])[wWe]\s", s + " ") or re.search(r"(^|;)\s*e\b", s):
            bad("sed w/e commands write files or execute")


def h_awk(args, depth):
    for a in args:
        if "system(" in a or re.search(r"[|>]", a) or "getline" in a:
            bad("awk with system()/pipes/redirection")
        if a in ("-i", "--include") or a.startswith("-f"):
            bad("awk program files")


def h_xargs(args, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in ("-I", "-n", "-P", "-d", "-L", "-s", "-E"):
            i += 1
        i += 1
    if i >= len(args):
        bad("xargs without a command")
    check_segment(args[i:], depth + 1)


def h_tee(args, depth):
    for a in args:
        if not a.startswith("-") and not redirect_target_ok(a):
            bad(f"tee writes to {a!r}")


GIT_READ = {
    "log", "show", "diff", "blame", "status", "fetch", "ls-files", "ls-tree", "ls-remote", "rev-parse",
    "rev-list", "grep", "cat-file", "describe", "shortlog", "show-ref", "for-each-ref", "merge-base",
    "name-rev", "whatchanged", "range-diff", "cherry", "count-objects", "check-ignore", "annotate",
}


def h_git(args, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in ("-C", "-c", "--git-dir", "--work-tree"):
            if args[i] == "-c":
                bad("git -c can set arbitrary config (e.g. core.pager, aliases)")
            i += 1
        i += 1
    if i >= len(args):
        return
    sub, rest = args[i], args[i + 1:]
    if sub in GIT_READ:
        if any(a.startswith("--output") or a == "-o" for a in rest):
            bad("git --output writes files")
        if sub == "fetch" and any(a in ("--prune", "-p", "--prune-tags") for a in rest):
            bad("git fetch --prune deletes refs")
        return
    if sub == "branch" and all(a.startswith("-") for a in rest) and not any(
        a in ("-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "-f", "--force", "-u", "--set-upstream-to", "--unset-upstream", "--edit-description") for a in rest
    ):
        return
    if sub == "tag" and (not rest or rest[0] in ("-l", "--list", "-n")):
        return
    if sub == "remote" and (not rest or rest[0] in ("-v", "show", "get-url")):
        return
    if sub == "stash" and rest[:1] in (["list"], ["show"]):
        return
    if sub == "worktree" and rest[:1] == ["list"]:
        return
    if sub == "config" and rest and rest[0] in ("--get", "--get-all", "--list", "-l", "--get-regexp"):
        return
    bad(f"git {sub} is not read-only")


GH_READ = {
    ("pr", "view"), ("pr", "diff"), ("pr", "checks"), ("pr", "list"), ("pr", "status"),
    ("issue", "view"), ("issue", "list"), ("issue", "status"), ("run", "view"), ("run", "list"),
    ("run", "watch"), ("repo", "view"), ("repo", "list"), ("release", "view"), ("release", "list"),
    ("workflow", "list"), ("workflow", "view"), ("auth", "status"), ("search", "code"), ("search", "issues"),
    ("search", "prs"), ("search", "repos"), ("search", "commits"), ("cache", "list"), ("label", "list"),
    ("secret", "list"), ("variable", "list"), ("ruleset", "list"), ("ruleset", "view"), ("browse", "-n"),
}


def h_gh(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        return
    if pos[0] == "api":
        methods = opt_value(args, ("-X", "--method"))
        if any(m.upper() not in ("GET", "HEAD") for m in methods):
            bad("gh api with a non-GET method")
        if has_opt(args, "-f", "-F", "--field", "--raw-field", "--input") and not any(m.upper() == "GET" for m in methods):
            bad("gh api with fields defaults to POST (add -X GET for query params)")
        if "graphql" in pos and re.search(r"\bmutation\b", " ".join(args)):
            bad("gh api graphql mutation")
        return
    if tuple(pos[:2]) in GH_READ:
        return
    bad(f"gh {' '.join(pos[:2])} is not read-only")


def h_curl(args, depth):
    for m in opt_value(args, ("-X", "--request")):
        if m.upper() not in ("GET", "HEAD", "OPTIONS"):
            bad(f"curl -X {m}")
    for a in args:
        if re.match(r"^--(data|json|form|upload-file|data-\w+)", a) or a in ("-d", "-F", "-T") or re.match(r"^-[a-zA-Z]*[dFT]", a) and not a.startswith("--"):
            # catch combined short flags like -sd
            if a.startswith("-") and not a.startswith("--") and not re.search(r"[dFT]", a[1:]):
                continue
            bad("curl with a request body / upload")
        if a in ("-O", "--remote-name", "--remote-name-all") or (a.startswith("-") and not a.startswith("--") and "O" in a[1:]):
            bad("curl -O writes files")
    for target in opt_value(args, ("-o", "--output")):
        if not redirect_target_ok(target):
            bad(f"curl -o {target!r}")


def h_wget(args, depth):
    outs = opt_value(args, ("-O", "--output-document"))
    if not outs or any(o not in ("-",) and not redirect_target_ok(o) for o in outs):
        bad("wget must write to stdout (-O -) or the round dir")
    if has_opt(args, "--post-data", "--post-file", "--method", "--body-data", "--body-file"):
        bad("wget with a request body")


SSH_OPTS_WITH_ARG = set("BbcDEeFIiJLlmOopQRSWw")


def h_ssh(args, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if any(c in "LRDW" for c in a[1:]):
            bad("ssh port forwarding")
        if len(a) == 2 and a[1] in SSH_OPTS_WITH_ARG:
            i += 1
        i += 1
    if i >= len(args):
        bad("ssh without a host")
    remote = args[i + 1:]
    if not remote:
        bad("interactive ssh session")
    check_command_string(" ".join(remote), depth + 1)


DOCKER_READ = {"ps", "logs", "inspect", "images", "top", "port", "version", "info", "stats", "events", "diff", "history"}


def h_docker(args, depth):
    pos_i = next((i for i, a in enumerate(args) if not a.startswith("-")), None)
    if pos_i is None:
        return
    sub, rest = args[pos_i], args[pos_i + 1:]
    if sub in DOCKER_READ:
        if sub == "stats" and "--no-stream" not in rest:
            bad("docker stats without --no-stream never exits")
        return
    if sub in ("container", "image", "volume", "network", "system") and rest[:1] and rest[0] in ("ls", "list", "inspect", "df", "logs"):
        return
    if sub == "compose":
        csub = next((a for a in rest if not a.startswith("-")), "")
        if csub in ("ps", "logs", "config", "ls", "images", "top", "version"):
            return
        bad(f"docker compose {csub} is not read-only")
    if sub == "exec":
        j = 0
        while j < len(rest) and rest[j].startswith("-"):
            if rest[j] in ("-u", "--user", "-e", "--env", "-w", "--workdir", "--env-file"):
                j += 1
            j += 1
        if j + 1 >= len(rest):
            bad("docker exec without a command")
        check_command_string(shlex.join(rest[j + 1:]), depth + 1)
        return
    bad(f"docker {sub} is not read-only")


def h_kubectl(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        return
    sub = pos[0]
    if sub in ("get", "describe", "logs", "top", "explain", "api-resources", "api-versions", "version", "cluster-info"):
        return
    if sub == "config" and pos[1:2] and pos[1] in ("view", "get-contexts", "current-context"):
        return
    if sub == "auth" and pos[1:2] == ["can-i"]:
        return
    if sub == "exec" and "--" in args:
        check_command_string(shlex.join(args[args.index("--") + 1:]), depth + 1)
        return
    bad(f"kubectl {sub} is not read-only")


def h_psql(args, depth):
    if has_opt(args, "-f", "--file"):
        bad("psql -f runs an unchecked file")
    sqls = opt_value(args, ("-c", "--command"))
    if not sqls:
        bad("psql without -c (stdin/interactive SQL cannot be checked)")
    for s in sqls:
        if not sql_read_only(s):
            bad("SQL is not provably read-only")


def h_clickhouse(args, depth):
    if args[:1] and args[0] in ("client", "local"):
        args = args[1:]
    sqls = opt_value(args, ("-q", "--query"))
    if not sqls:
        bad("clickhouse without --query")
    for s in sqls:
        if not sql_read_only(s):
            bad("SQL is not provably read-only")


def h_mysql(args, depth):
    sqls = opt_value(args, ("-e", "--execute"))
    if not sqls:
        bad("mysql without -e")
    for s in sqls:
        if not sql_read_only(s):
            bad("SQL is not provably read-only")


def h_sqlite(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if len(pos) < 2:
        bad("sqlite3 without an inline query")
    if not sql_read_only(" ;".join(pos[1:])):
        bad("SQL is not provably read-only")


def h_mongo(args, depth):
    scripts = opt_value(args, ("--eval",))
    if not scripts:
        bad("mongosh without --eval")
    for s in scripts:
        if MONGO_WRITE.search(s) or not MONGO_READ.search(s):
            bad("mongo script is not provably read-only")


def h_redis(args, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in ("-h", "-p", "-a", "-n", "-u", "--user", "--pass"):
            i += 1
        i += 1
    if i >= len(args):
        bad("interactive redis-cli")
    if args[i].lower() not in REDIS_READ:
        bad(f"redis {args[i]} is not read-only")
    if args[i].lower() in ("config", "client") and (len(args) <= i + 1 or args[i + 1].lower() not in ("get", "list", "info")):
        bad("redis config/client write")


def _verb_cli(read_words: tuple[str, ...], name: str):
    def h(args, depth):
        pos = [a for a in args if not a.startswith("-")]
        if not pos:
            return
        joined = " ".join(pos[:4]).lower()
        if any(re.search(rf"(^|[\s-]){w}($|[\s-])", joined) for w in read_words):
            if not re.search(r"\b(create|delete|update|put|set|apply|deploy|run|start|stop|reboot|rm|remove|attach|detach|modify|publish|invoke|exec|ssh)\b", joined):
                return
        bad(f"{name} {' '.join(pos[:3])} is not known read-only")
    return h


def h_wrangler(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if pos[:2] == ["d1", "execute"]:
        if has_opt(args, "--file"):
            bad("wrangler d1 execute --file")
        sqls = opt_value(args, ("--command",))
        if not sqls or not all(sql_read_only(s) for s in sqls):
            bad("wrangler d1 SQL is not provably read-only")
        return
    if pos[:1] and pos[0] in ("whoami", "tail") or pos[:2] in (["deployments", "list"], ["versions", "list"], ["versions", "view"], ["d1", "list"], ["d1", "info"], ["kv", "key"]) and (pos[:2] != ["kv", "key"] or pos[2:3] in (["list"], ["get"])):
        return
    if pos[:2] == ["kv", "namespace"] and pos[2:3] == ["list"]:
        return
    bad(f"wrangler {' '.join(pos[:3])} is not known read-only")


def h_terraform(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if pos[:1] and pos[0] in ("show", "output", "validate", "version", "providers", "graph", "fmt") and not (pos[0] == "fmt" and "-check" not in args):
        return
    if pos[:2] in (["state", "list"], ["state", "show"], ["workspace", "list"], ["workspace", "show"]):
        return
    bad(f"terraform {' '.join(pos[:2])} is not read-only (plan acquires state locks; run it outside the review)")


def h_pkg(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if pos[:1] and pos[0] in ("ls", "list", "view", "info", "show", "outdated", "why", "explain", "audit", "freeze", "tree", "version", "--version", "metadata", "doc", "env"):
        if pos[0] == "audit" and "fix" in pos:
            bad("audit fix mutates")
        return
    bad(f"{' '.join(pos[:2])} is not read-only")


def h_tar(args, depth):
    if not args or not (args[0].startswith("-t") or "t" in args[0] and not any(c in args[0] for c in "xcru")):
        bad("tar other than listing (-t)")


def h_unzip(args, depth):
    if not has_opt(args, "-l", "-v", "-Z"):
        bad("unzip other than listing (-l)")


def h_systemctl(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if pos[:1] and pos[0] in ("status", "show", "list-units", "list-timers", "is-active", "is-enabled", "is-failed", "cat", "list-unit-files"):
        return
    bad("systemctl other than status/show/list")


def h_openssl(args, depth):
    if args[:1] and args[0] in ("x509", "s_client", "version", "verify", "req", "asn1parse", "dgst"):
        if has_opt(args, "-out", "-keyout", "-new", "-newkey"):
            bad("openssl writing keys/certs")
        return
    bad("openssl subcommand not known read-only")


def h_gzip(args, depth):
    if not has_opt(args, "-c", "-l", "-t", "--stdout", "--list", "--test"):
        bad("gzip without -c/-l/-t rewrites files")


def h_mount(args, depth):
    if args:
        bad("mount with arguments")


def h_go(args, depth):
    if args[:1] and args[0] in ("version", "env", "list", "doc"):
        return
    bad("go subcommand executes/builds")


def h_jj(args, depth):
    if args[:1] and args[0] in ("log", "show", "diff", "status", "st", "file") and args[1:2] != ["chmod"]:
        return
    bad("jj subcommand not read-only")


HANDLERS = {
    "find": h_find, "sed": h_sed, "awk": h_awk, "gawk": h_awk, "xargs": h_xargs, "tee": h_tee,
    "git": h_git, "gh": h_gh, "curl": h_curl, "wget": h_wget, "ssh": h_ssh, "docker": h_docker,
    "podman": h_docker, "kubectl": h_kubectl, "psql": h_psql, "clickhouse-client": h_clickhouse,
    "clickhouse": h_clickhouse, "mysql": h_mysql, "sqlite3": h_sqlite, "mongosh": h_mongo, "mongo": h_mongo,
    "redis-cli": h_redis,
    "aws": _verb_cli(("describe-[\\w-]+", "list-[\\w-]+", "get-[\\w-]+", "ls", "tail", "filter-log-events", "lookup-events", "get-caller-identity"), "aws"),
    "gcloud": _verb_cli(("list", "describe", "read", "get-iam-policy", "tail"), "gcloud"),
    "az": _verb_cli(("list", "show", "query", "tail"), "az"),
    "hcloud": _verb_cli(("list", "describe"), "hcloud"),
    "stripe": _verb_cli(("list", "retrieve", "get", "logs", "events"), "stripe"),
    "helm": _verb_cli(("list", "ls", "status", "history", "get", "show", "version"), "helm"),
    "wrangler": h_wrangler, "terraform": h_terraform, "tofu": h_terraform,
    "npm": h_pkg, "pnpm": h_pkg, "yarn": h_pkg, "pip": h_pkg, "uv": h_pkg, "cargo": h_pkg,
    "tar": h_tar, "unzip": h_unzip, "systemctl": h_systemctl, "openssl": h_openssl, "gzip": h_gzip,
    "mount": h_mount, "go": h_go, "jj": h_jj,
}


# --------------------------------------------------------------------------
# tool dispatch
# --------------------------------------------------------------------------
MCP_READ = {"get", "list", "search", "read", "query", "fetch", "find", "describe", "view", "retrieve", "show", "count", "lookup", "stats", "status", "info", "check", "resolve", "inspect"}
MCP_WRITE = {
    "create", "update", "delete", "send", "post", "put", "patch", "add", "remove", "set", "write", "upload",
    "modify", "move", "rename", "copy", "trash", "untrash", "reverse", "attach", "respond", "reply", "forward",
    "execute", "exec", "run", "trigger", "cancel", "merge", "apply", "deploy", "publish", "insert", "drop",
    "kill", "stop", "start", "restart", "batch", "import", "approve", "close", "archive", "invite", "assign",
}


def mcp_read_only(tool_name: str) -> bool:
    action = tool_name.split("__", 2)[-1]
    words = {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", action.replace("-", "_"))}
    return bool(words & MCP_READ) and not (words & MCP_WRITE)


def evaluate(tool_name: str, tool_input: dict, reviewer: bool) -> str | None:
    """Return None if allowed, else a reason string."""
    try:
        if tool_name == "Bash":
            check_command_string(tool_input.get("command", ""))
            return None
        if tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
            if in_round_dir(path) or (not reviewer and in_plans_dir(path)):
                return None
            return f"{tool_name} to {path!r}: during a review only the round dir{'' if reviewer else ' and the plan file'} may be written"
        if tool_name.startswith("mcp__"):
            if reviewer:
                return "the reviewer has no MCP access; ask the main session to fetch this"
            return None if mcp_read_only(tool_name) else f"MCP tool {tool_name} is not provably read-only"
        return None
    except Verdict as v:
        return v.reason


def emit(decision: str, reason: str) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": f"elenkhos read-only guard: {reason}",
        }
    }))


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    event = data.get("hook_event_name", "")
    session = data.get("session_id", "")

    if event == "UserPromptSubmit":
        if re.match(r"^\s*/(elenkhos:)?elenkhos\b", data.get("prompt", "")):
            arm(session)
        return 0
    if event != "PreToolUse":
        return 0

    tool = data.get("tool_name", "")
    tin = data.get("tool_input", {}) or {}

    if tool == "Skill" and SKILL_RE.search(str(tin.get("skill", ""))):
        arm(session)
        return 0
    if tool == "Bash":
        c = (tin.get("command") or "").strip()
        if c == ARM_CMD:
            arm(session)
            return 0
        if c == DISARM_CMD:
            reviewer = bool(REVIEWER_AGENT_RE.search(str(data.get("agent_type", ""))))
            if reviewer:
                emit("deny", "the reviewer cannot disarm the guard")
                return 0
            disarm(session)
            return 0

    reviewer = bool(REVIEWER_AGENT_RE.search(str(data.get("agent_type", ""))))
    if not reviewer and not is_armed(session):
        return 0

    try:
        reason = evaluate(tool, tin, reviewer)
    except Exception as e:  # fail closed while a review is active
        reason = f"guard error ({type(e).__name__}); failing closed"
    if reason is None:
        return 0
    if reviewer:
        emit("deny", reason + ". Relay this to the main session as a `defender` request with why it is read-only.")
    else:
        emit("ask", reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
