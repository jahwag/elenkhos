#!/usr/bin/env python3
"""elenkhos read-only guard (PreToolUse + UserPromptSubmit hook).

Defense in depth against accidents and prompt-injected reviewers; NOT a sandbox (pair it with
Claude Code's OS sandbox for a hard boundary). Inert unless a review is active:
  * reviewer mode: the call comes from the reviewer subagent (agent_type "elenkhos:reviewer", or
    the agent's name "elenkhos-*" when spawned with one), or from ANY subagent while the session is
    armed. Anything not provably read-only is DENIED; the subagent relays it to the main session.
  * interactive mode: the main session is armed (`/elenkhos`, the Skill call, or
    `: elenkhos-guard-on`, which answers "elenkhos guard ARMED v<version>"; cleared by
    `: elenkhos-guard-off`; expires after 12h). Anything not provably read-only becomes ASK.

Allowed calls produce no output (exit 0), so the user's normal permission settings still apply.
The guard never grants permission; it only narrows it.

Enforcement, per level (see README "Read-only guard" for the full table):
  * shell syntax: a quote-aware pre-pass denies every expansion, splits on newlines, and denies
    unquoted globs for non-inert tools (they expand to filenames the reviewed change controls);
  * binaries: allowlist; option allowlists for curl/wget/ssh/sed/awk/DB clients/...;
  * subcommands: known global options consumed, then an exact-position read subcommand
    (git/docker/kubectl options inside an allowed subcommand are a denylist);
  * enumerated denylists for a few tools (find, rg, tree, ...) and verb heuristics for cloud CLIs;
  * env assignments, redirections, temp-dir references, git dirs at/above the cwd;
  * SQL: statement allowlist plus write-keyword/function denial.
Known limits: server-side function side effects, the target system's own config, unlisted writing
options in the denylist/heuristic tools, anything outside shell text, and fail-open without python3.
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
# agent_type is the plugin-scoped type ("elenkhos:reviewer") for an unnamed spawn, but the agent's
# *name* when it was spawned with one (observed: "elenkhos-final"). Match both shapes.
REVIEWER_AGENT_RE = re.compile(r"^(elenkhos:reviewer|elenkhos[-_:].*)$", re.I)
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
    (state_dir() / f"{_safe_id(session_id)}.json").write_text(json.dumps({"armed_at": time.time()}))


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
CTX = {"cwd": None, "payload_cwd": None}  # effective cwd: payload cwd, updated by in-command `cd`


def resolve(path: str) -> str:
    """Resolve a path the way the Bash tool would: relative to the payload cwd, not this process's."""
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        p = os.path.join(CTX["cwd"] or os.getcwd(), p)
    return os.path.realpath(p)


def gitdir_at_or_above(path: str) -> str | None:
    """Return a directory at or above `path` that git could treat as a git dir. git discovers those by
    walking up, and their config (textconv, fsmonitor, core.sshCommand, ...) can execute code.

    Fails closed: walking up from `path` to the first worktree root (a dir containing `.git`), any
    directory holding an entry named HEAD or commondir counts. That is broader than git's own test
    (commondir indirection, refs as a file, packed-refs), on purpose. Nothing above the worktree root
    is checked: that is the user's checkout."""
    d = path
    while True:
        if os.path.lexists(os.path.join(d, ".git")):
            return None
        if os.path.lexists(os.path.join(d, "HEAD")) or os.path.lexists(os.path.join(d, "commondir")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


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
    rp = resolve(path)
    for root in tmp_roots():
        prefix = root + "/elenkhos."
        if rp.startswith(prefix) and "/" in rp[len(prefix) :]:
            return True
    return False


def in_plans_dir(path: str) -> bool:
    rp = resolve(path or ".")
    plans = os.path.realpath(os.path.expanduser("~/.claude/plans"))
    return rp.startswith(plans + "/") and rp.endswith(".md")


def redirect_target_ok(target: str) -> bool:
    return target in ("/dev/null", "/dev/stdout", "/dev/stderr") or in_round_dir(target)


# --------------------------------------------------------------------------
# SQL / query checks
# --------------------------------------------------------------------------
SQL_READ_START = re.compile(
    r"^\s*(\(?\s*select|with|show|explain|describe|desc|values|table|\\d\w*|\\l|\\dt|pragma\s+table_info)\b", re.I
)
SQL_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|merge|copy|call|do|vacuum|reindex|"
    r"cluster|lock|attach|detach|replace\s+(into|table)|upsert|rename|optimize|kill|system(?!\.)|set\s+role|into|notify|listen|"
    r"for\s+(no\s+key\s+)?(update|share)|for\s+key\s+share|"
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_notify|pg_sleep\w*|pg_advisory\w*|"
    r"pg_(create|drop|replication)_\w+|pg_switch_wal|pg_promote|pg_rotate_logfile|set_config|"
    r"setval|nextval|lo_\w+|dblink\w*|outfile|dumpfile|load_file|load\s+data|"
    r"load_extension|writefile|readfile|edit|fts3_tokenizer)\b",
    re.I,
)


def sql_read_only(sql: str) -> bool:
    """Statement-level allowlist + write-keyword denylist. Cannot see side effects hidden inside
    user-defined functions (SELECT my_fn_that_writes()); that limit is documented."""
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
    return not SQL_WRITE_WORDS.search(sql)


MONGO_WRITE = re.compile(
    r"(?<![\w$])(insert\w*|update\w*|delete\w*|remove|drop\w*|replace\w*|rename\w*|create\w*|bulkWrite|"
    r"findAndModify|findOneAnd\w+|\$out|\$merge|eval|shutdown\w*|copyDatabase|runCommand|adminCommand|load|"
    r"require|process|child_process|exec\w*|spawn\w*|fs)(?![\w$])"
)
MONGO_READ = re.compile(
    r"\b(find|findOne|aggregate|count|countDocuments|estimatedDocumentCount|distinct|getCollectionNames|stats|getIndexes|explain|show)\b"
)

REDIS_READ = {
    "get",
    "mget",
    "keys",
    "scan",
    "sscan",
    "hscan",
    "zscan",
    "ttl",
    "pttl",
    "type",
    "exists",
    "strlen",
    "hget",
    "hgetall",
    "hkeys",
    "hvals",
    "hlen",
    "hmget",
    "llen",
    "lrange",
    "lindex",
    "scard",
    "smembers",
    "sismember",
    "zcard",
    "zrange",
    "zrangebyscore",
    "zscore",
    "zrank",
    "info",
    "dbsize",
    "ping",
    "xlen",
    "xrange",
    "xrevrange",
    "xinfo",
    "slowlog",
    "config",
    "client",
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
SYSTEM_BIN_DIRS = {"/bin", "/usr/bin", "/usr/local/bin", "/sbin", "/usr/sbin", "/opt/homebrew/bin", "/snap/bin"}

# Utilities whose documented options can neither write files nor execute programs, so any flags are
# accepted. Everything else on the allowlist has a handler that allowlists flags (or, for a few tools
# whose ONLY writing option is well known, denies exactly that option; see ENUMERATED below).
INERT = {
    "cat",
    "ls",
    "head",
    "tail",
    "wc",
    "grep",
    "egrep",
    "fgrep",
    "zgrep",
    "diff",
    "cmp",
    "stat",
    "pwd",
    "echo",
    "true",
    "false",
    "which",
    "type",
    "uname",
    "whoami",
    "id",
    "cut",
    "tr",
    "column",
    "nl",
    "basename",
    "dirname",
    "realpath",
    "readlink",
    "du",
    "df",
    "ps",
    "free",
    "uptime",
    "md5sum",
    "sha1sum",
    "sha256sum",
    "sha512sum",
    "base64",
    "od",
    "hexdump",
    "strings",
    "test",
    "[",
    "sleep",
    "comm",
    "paste",
    "fold",
    "rev",
    "tac",
    "expand",
    "fmt",
    "seq",
    "lsof",
    "netstat",
    "dig",
    "nslookup",
    "host",
    "ping",
    "zcat",
    "bzcat",
    "xzcat",
    "printenv",
    "getent",
    "nproc",
    "lscpu",
    "lsblk",
    "jq",
}
HANDLED = {
    "cd",
    "printf",
    "find",
    "sed",
    "awk",
    "gawk",
    "xargs",
    "tee",
    "sort",
    "uniq",
    "tree",
    "file",
    "xxd",
    "date",
    "hostname",
    "ss",
    "dmesg",
    "journalctl",
    "rg",
    "yq",
    "git",
    "gh",
    "curl",
    "wget",
    "ssh",
    "docker",
    "podman",
    "kubectl",
    "psql",
    "clickhouse-client",
    "clickhouse",
    "mysql",
    "sqlite3",
    "mongosh",
    "mongo",
    "redis-cli",
    "aws",
    "gcloud",
    "az",
    "hcloud",
    "stripe",
    "helm",
    "wrangler",
    "terraform",
    "tofu",
    "npm",
    "pip",
    "pip3",
    "go",
    "tar",
    "unzip",
    "gzip",
    "systemctl",
    "openssl",
    "mount",
}
# Tools that read config/credential helpers/plugins from a path or cwd: never let them reference a
# temp dir (where the reviewer can write files), or a planted config could execute code.
CONFIG_SENSITIVE = {
    "git",
    "gh",
    "kubectl",
    "helm",
    "docker",
    "podman",
    "terraform",
    "tofu",
    "npm",
    "pnpm",
    "yarn",
    "go",
    "aws",
    "gcloud",
    "az",
    "wrangler",
    "psql",
    "mysql",
    "sqlite3",
    "mongosh",
    "mongo",
    "redis-cli",
    "clickhouse-client",
    "clickhouse",
    "hcloud",
    "stripe",
    "ssh",
    "openssl",
}
ENV_ALLOWED = re.compile(
    r"^(TZ|LANG|LC_[A-Z]+|NO_COLOR|TERM|COLUMNS|LINES|PGHOST|PGPORT|PGUSER|PGDATABASE|PGPASSWORD|PGSSLMODE|"
    r"AWS_PROFILE|AWS_REGION|AWS_DEFAULT_REGION|GH_REPO|GH_HOST|DOCKER_HOST|CLOUDSDK_CORE_PROJECT)=(.*)$"
)
ENV_PAGER = re.compile(r"^(PAGER|GIT_PAGER|SYSTEMD_PAGER)=(cat)?$")


GLOB = "\ue000"  # marks a glob character that bash would expand (it was unquoted)


WORD_BREAK = " \t\n;&|()<>"  # bash metacharacters; CR is NOT one (it is denied below)


def _word_span(cmd: str, i: int) -> str:
    """Raw text from i to the end of the shell word (quote- and escape-aware)."""
    j, q = i, None
    while j < len(cmd):
        c = cmd[j]
        if q:
            if c == q:
                q = None
            elif c == "\\" and q == '"':
                j += 1
        elif c == "\\":
            j += 1
        elif c in "'\"":
            q = c
        elif c in WORD_BREAK:
            break
        j += 1
    return cmd[i:j]


def prescan(cmd: str) -> str:
    """Quote-aware pass over the raw command before shlex, modelling what bash would do that shlex
    doesn't. It denies every expansion (`$...`, backticks, `$'..'`, brace expansion), turns unquoted
    newlines into `;`, strips comments (only a `#` at a real word start), marks unquoted glob
    characters (they expand to filenames the reviewed change controls), and drops the fd number of a
    redirect (`2>/dev/null`)."""
    out, i, n, q = [], 0, len(cmd), None
    at_word_start = True  # the previous char was an unquoted, unescaped word break
    while i < n:
        c = cmd[i]
        if q == "'":
            out.append(c)
            if c == "'":
                q = None
            i += 1
            continue
        if c == "\\":
            nxt = cmd[i + 1] if i + 1 < n else ""
            if nxt == "\n":  # line continuation
                i += 2
                continue
            out.append(c + nxt)
            at_word_start = False
            i += 2
            continue
        if q == '"':
            if c == '"':
                q = None
            elif c in "$`":
                bad("shell expansion ($ or backtick) is not allowed while a review is active")
            out.append(c)
            i += 1
            continue
        # unquoted from here on
        if c == "#" and at_word_start:
            j = cmd.find("\n", i)  # a comment: bash ignores the rest of the line
            i = n if j < 0 else j
            continue
        if c in "$`":
            bad("shell expansion ($, ${}, $(), $'...', backtick) is not allowed while a review is active")
        if c == "\r":
            bad("carriage return in a command (bash treats it as a word character; denied to avoid hiding commands)")
        if c == "\n":
            out.append(" ; ")
            at_word_start = True
            i += 1
            continue
        if c == "{":
            rest = _word_span(cmd, i)
            if "," in rest or ".." in rest:  # fail closed: any , or .. later in the word, quoted or not
                bad("brace expansion is not allowed while a review is active")
        if c in "*?" or (c == "[" and "]" in _word_span(cmd, i)[1:]):
            out.append(GLOB + c)
            at_word_start = False
            i += 1
            continue
        if c.isdigit() and at_word_start:
            j = i
            while j < n and cmd[j].isdigit():
                j += 1
            if j < n and cmd[j] in "<>":
                i = j  # fd number of a redirect, not an argument
                continue
        if c in "'\"":
            q = c
        out.append(c)
        at_word_start = c in WORD_BREAK
        i += 1
    if q:
        bad("unterminated quote")
    return "".join(out)


def unglob(tok: str) -> str:
    return tok.replace(GLOB, "")


def tokenize(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>")
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def refs_tmp(tok: str) -> bool:
    for part in [tok] + tok.split("=")[1:]:
        if "/" not in part:
            continue
        rp = resolve(part)
        if any(rp == r or rp.startswith(r + "/") for r in tmp_roots()):
            return True
    return False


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
            if op == "<<":
                bad("heredocs are not allowed while a review is active")
            if op in ("<", "<<<"):
                i += 2
                continue
            if op == ">&" and re.fullmatch(r"\d+|-", nxt):
                i += 2
                continue
            if GLOB in nxt or not redirect_target_ok(nxt):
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
    cmd = prescan(cmd)
    try:
        tokens = tokenize(cmd)
    except ValueError as e:
        bad(f"unparseable command ({e})")
    for seg in split_segments(tokens):
        check_segment(seg, depth)


def strip_prefixes(seg: list[str]) -> list[str]:
    """Validate and drop leading VAR=x assignments and harmless wrappers (env/time/nice/timeout/command)."""
    i = 0
    while i < len(seg):
        t = seg[i]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", t):
            m = ENV_ALLOWED.match(t)
            if not (m and not refs_tmp(m.group(2))) and not ENV_PAGER.match(t):
                bad(f"environment assignment {t.split('=')[0]} can change what programs execute")
            i += 1
            continue
        if t in ("env", "time", "nice", "command") and i + 1 < len(seg):
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                if t == "env":
                    bad("env options (-S/-u/-C/-i) are not allowed")
                if t == "nice" and seg[i] == "-n":
                    i += 1
                i += 1
            continue
        if t == "timeout" and i + 1 < len(seg):
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                if seg[i] in ("-s", "--signal", "-k", "--kill-after"):
                    i += 1
                i += 1
            if i < len(seg) and re.fullmatch(r"[\d.]+[smhd]?", seg[i]):
                i += 1
            continue
        break
    return seg[i:]


def parse_flags(args, name, short_noarg="", short_arg="", long_noarg=(), long_arg=(), stop_at_positional=False):
    """Strict flag parser: every option must be on the allowlist. Returns (opts, positionals)."""
    opts, pos = [], []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            pos.extend(args[i + 1 :])
            break
        if a.startswith("--") and len(a) > 2:
            k, eq, v = a.partition("=")
            if k in long_noarg and not eq:
                opts.append((k, None))
            elif k in long_arg:
                if not eq:
                    if i + 1 >= len(args):
                        bad(f"{name}: {k} needs a value")
                    v = args[i + 1]
                    i += 1
                opts.append((k, v))
            else:
                bad(f"{name}: option {k} is not on the read-only allowlist")
        elif a.startswith("-") and len(a) > 1 and not re.fullmatch(r"-\d+", a):
            j = 1
            while j < len(a):
                c = a[j]
                if c in short_noarg:
                    opts.append(("-" + c, None))
                    j += 1
                elif c in short_arg:
                    v = a[j + 1 :]
                    if not v:
                        if i + 1 >= len(args):
                            bad(f"{name}: -{c} needs a value")
                        v = args[i + 1]
                        i += 1
                    opts.append(("-" + c, v))
                    break
                else:
                    bad(f"{name}: option -{c} is not on the read-only allowlist")
        else:
            pos.append(a)
            if stop_at_positional:
                pos.extend(args[i + 1 :])
                break
        i += 1
    return opts, pos


def lead(args, name, value_flags=(), bool_flags=()):
    """Consume known options that precede the subcommand (values included), then return the run of
    leading positionals. Unknown options before the subcommand are rejected, so a flag's value can
    never be mistaken for the subcommand (`kubectl -n get delete ...`)."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        k = a.split("=")[0]
        if k in value_flags:
            i += 1 if "=" in a else 2
            continue
        if not a.startswith("--") and len(a) > 2 and a[:2] in value_flags:  # -nprod
            i += 1
            continue
        if a in bool_flags:
            i += 1
            continue
        bad(f"{name}: option {k} before the subcommand is not on the read-only allowlist")
    lp = []
    for a in args[i:]:
        if a.startswith("-"):
            break
        lp.append(a)
    return lp


def vals(opts, *names):
    return [v for k, v in opts if k in names]


def has(opts, *names):
    return any(k in names for k, _ in opts)


def check_segment(seg: list[str], depth: int) -> None:
    seg = strip_prefixes(seg)
    if not seg:
        return
    if GLOB in seg[0]:
        bad("glob in the command name")
    raw_head = seg[0]
    if "/" in raw_head:
        if os.path.dirname(raw_head) not in SYSTEM_BIN_DIRS:
            bad(f"executable path {raw_head!r} (only bare names or system bin dirs)")
    head = os.path.basename(raw_head)
    if head == ":":
        return
    if head in INERT:
        return
    if any(GLOB in a for a in seg[1:]):
        bad(
            f"unquoted glob for `{head}`: it expands to filenames the reviewed change controls (e.g. a file named -delete); quote it"
        )
    args = [unglob(a) for a in seg[1:]]
    if head not in HANDLED:
        bad(f"`{head}` is not on the read-only allowlist")
    if head in CONFIG_SENSITIVE:
        for a in args:
            if refs_tmp(a):
                bad(f"`{head}` must not reference temp dirs (a planted config there could execute code)")
    HANDLERS[head](args, depth)


# ---- per-command handlers -------------------------------------------------
def h_cd(args, depth):
    if len(args) > 1 or (args and args[0].startswith("-")):
        bad("cd with options or several operands")
    target = resolve(args[0]) if args else os.path.expanduser("~")
    if refs_tmp(target):
        bad("cd into a temp dir (tools would pick up planted config files)")
    if gitdir_at_or_above(target):
        bad("cd into a git dir (bare repo or .git): git would load its config, which can execute code")
    CTX["cwd"] = target


def h_printf(args, depth):
    if args and args[0].startswith("-v"):
        bad("printf -v assigns a shell variable")


def h_find(args, depth):
    # GNU/BSD find actions enumerated from the manual; all writing/executing actions are denied.
    for a in args:
        if a in ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"):
            bad(f"find {a}")


def sed_script_safe(s: str) -> bool:
    """Allowlist parser for sed programs: addresses + p d q Q = n N P D g G h H x l z F, s///flags, y///."""
    i, n = 0, len(s)

    def skip_delimited(k, delim):
        while k < n:
            if s[k] == "\\":
                k += 2
                continue
            if s[k] == delim:
                return k
            k += 1
        return -1

    while i < n:
        c = s[i]
        if c in " \t\n;{}!,0123456789$~+":
            i += 1
            continue
        if c == "/":
            j = skip_delimited(i + 1, "/")
            if j < 0:
                return False
            i = j + 1
            while i < n and s[i] in "IM":
                i += 1
            continue
        if c == "\\" and i + 1 < n:
            j = skip_delimited(i + 2, s[i + 1])
            if j < 0:
                return False
            i = j + 1
            continue
        if c in "sy":
            if i + 1 >= n:
                return False
            d = s[i + 1]
            j = skip_delimited(i + 2, d)
            if j < 0:
                return False
            k = skip_delimited(j + 1, d)
            if k < 0:
                return False
            i = k + 1
            if c == "s":
                m = re.match(r"[gpiImM0-9]*", s[i:])
                i += m.end()
            continue
        if c in "pdqQ=nNPDgGhHxlzF":
            i += 1
            continue
        return False  # e, w, W, r, R, a, i, c, b, t, T, v, labels... -> not provably read-only
    return True


def h_sed(args, depth):
    opts, pos = parse_flags(
        args,
        "sed",
        short_noarg="nErsuz",
        short_arg="e",
        long_noarg=(
            "--quiet",
            "--silent",
            "--regexp-extended",
            "--separate",
            "--unbuffered",
            "--null-data",
            "--posix",
            "--sandbox",
            "--debug",
        ),
        long_arg=("--expression",),
    )
    scripts = vals(opts, "-e", "--expression") or pos[:1]
    if not scripts:
        bad("sed without a script")
    for sc in scripts:
        if not sed_script_safe(sc):
            bad("sed program uses commands outside the read-only set (e/w/r/a/i/c/labels)")


def h_awk(args, depth):
    opts, pos = parse_flags(
        args,
        "awk",
        short_arg="Fve",
        long_arg=("--field-separator", "--assign", "--source"),
        long_noarg=("--posix", "--traditional", "--re-interval", "--characters-as-bytes"),
    )
    progs = vals(opts, "-e", "--source") or pos[:1]
    if not progs:
        bad("awk without a program")
    for p in progs:
        s = re.sub(r'"(\\.|[^"\\])*"', '""', p)  # string literals can't hide syntax any more
        if re.search(r"\bsystem\s*\(|(?<!\|)\|(?!\|)|getline|@load|@include|\bfflush\b", s):
            bad("awk program with system()/pipes/getline/extensions")
        # '>' compares in patterns but redirects inside print/printf: deny any '>' after the first print.
        m = re.search(r"\bprintf?\b", s)
        if m and ">" in s[m.start() :]:
            bad("awk print/printf with '>' (may redirect output to a file)")


def h_xargs(args, depth):
    opts, pos = parse_flags(
        args,
        "xargs",
        short_noarg="0rt",
        short_arg="ndLsEP",
        long_noarg=("--null", "--no-run-if-empty", "--verbose"),
        long_arg=("--max-args", "--delimiter", "--max-lines", "--max-procs"),
        stop_at_positional=True,
    )
    if not pos:
        bad("xargs without a command")
    # xargs appends (or substitutes) runtime arguments the guard never sees, so only inert commands.
    if os.path.basename(pos[0]) not in INERT:
        bad(f"xargs {pos[0]}: only inert commands (cat, grep, wc, ...) may receive runtime arguments")
    check_segment(pos, depth + 1)


def h_tee(args, depth):
    opts, pos = parse_flags(args, "tee", short_noarg="ai", long_noarg=("--append", "--ignore-interrupts"))
    for a in pos:
        if not redirect_target_ok(a):
            bad(f"tee writes to {a!r}")


def h_sort(args, depth):
    parse_flags(
        args,
        "sort",
        short_noarg="bdfgiMhnRrVcCsuzm",
        short_arg="ktS",
        long_noarg=(
            "--ignore-leading-blanks",
            "--dictionary-order",
            "--ignore-case",
            "--general-numeric-sort",
            "--ignore-nonprinting",
            "--month-sort",
            "--human-numeric-sort",
            "--numeric-sort",
            "--random-sort",
            "--reverse",
            "--version-sort",
            "--check",
            "--merge",
            "--stable",
            "--unique",
            "--zero-terminated",
        ),
        long_arg=("--key", "--field-separator", "--buffer-size", "--parallel", "--sort"),
    )


def h_uniq(args, depth):
    _, pos = parse_flags(
        args,
        "uniq",
        short_noarg="cdDuiz",
        short_arg="fsw",
        long_noarg=("--count", "--repeated", "--unique", "--ignore-case", "--zero-terminated"),
        long_arg=("--skip-fields", "--skip-chars", "--check-chars", "--all-repeated", "--group"),
    )
    if len(pos) > 1:
        bad("uniq with an OUTPUT file operand")


def h_tree(args, depth):  # enumerated: -o is tree's only writing option
    if any(a == "-o" or a.startswith("-o") and not a.startswith("--") for a in args):
        bad("tree -o writes a file")


def h_file(args, depth):  # enumerated: -C compiles a magic file
    if any(a in ("-C", "--compile") for a in args):
        bad("file -C writes a compiled magic file")


def h_xxd(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if len(pos) > 1:
        bad("xxd with an output file operand")


def h_date(args, depth):
    if any(a in ("-s", "--set") or a.startswith("--set=") for a in args):
        bad("date --set")
    if [a for a in args if not a.startswith("-") and not a.startswith("+")]:
        bad("date with an operand (may set the clock)")


def h_hostname(args, depth):
    if any(not a.startswith("-") for a in args) or any(a in ("-F", "--file", "-b", "--boot") for a in args):
        bad("hostname with an operand sets the hostname")


def h_ss(args, depth):
    if any(a in ("-K", "--kill") or (a.startswith("-") and not a.startswith("--") and "K" in a) for a in args):
        bad("ss -K kills sockets")


def h_dmesg(args, depth):
    for a in args:
        if a in ("-c", "-C", "--clear", "--read-clear", "-D", "-E", "--console-off", "--console-on", "-n", "--console-level"):
            bad(f"dmesg {a} changes kernel log state")


def h_journalctl(args, depth):
    for a in args:
        k = a.split("=")[0]
        if k.startswith("--vacuum") or k in (
            "--rotate",
            "--flush",
            "--sync",
            "--relinquish-var",
            "--smart-relinquish-var",
            "--setup-keys",
            "--update-catalog",
            "--new-id128",
        ):
            bad(f"journalctl {k} changes journal state")


def h_rg(args, depth):  # enumerated: ripgrep's only program-executing options
    for a in args:
        if a.split("=")[0] in ("--pre", "--hostname-bin"):
            bad(f"rg {a.split('=')[0]} executes a program")


def h_yq(args, depth):
    for a in args:
        if a in ("-i", "--inplace", "-s", "--split-exp") or a.startswith("--split-exp=") or a.startswith("--inplace="):
            bad(f"yq {a} writes files")


GIT_READ = {
    "log",
    "show",
    "diff",
    "blame",
    "status",
    "fetch",
    "ls-files",
    "ls-tree",
    "ls-remote",
    "rev-parse",
    "rev-list",
    "grep",
    "cat-file",
    "describe",
    "shortlog",
    "show-ref",
    "for-each-ref",
    "merge-base",
    "name-rev",
    "whatchanged",
    "range-diff",
    "cherry",
    "count-objects",
    "check-ignore",
    "annotate",
}


def h_git(args, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        k = a.split("=")[0]
        if a == "--namespace":
            i += 2
            continue
        if k == "--namespace" or a in (
            "--no-pager",
            "-P",
            "--no-optional-locks",
            "--literal-pathspecs",
            "--exec-path",
            "--version",
        ):
            i += 1
            continue
        bad(
            f"git global option {k} is not on the read-only allowlist "
            "(-c/--config-env/--exec-path=/-p run programs; -C/--git-dir/--work-tree/--bare can point git at a planted repo)"
        )
    if i >= len(args) and args[-1:] == ["--version"]:
        return
    gd = gitdir_at_or_above(CTX["cwd"] or os.getcwd()) or gitdir_at_or_above(CTX["payload_cwd"] or os.getcwd())
    if gd:
        bad(f"git run inside a git dir ({gd}): its config (textconv, fsmonitor, ...) can execute code")
    if i >= len(args):
        return
    sub, rest = args[i], args[i + 1 :]
    for a in rest:
        k = a.split("=")[0]
        if (
            k.startswith("--output")
            or k in ("--upload-pack", "--open-files-in-pager", "--exec", "--receive-pack")
            or (sub == "grep" and a.startswith("-O"))
            or (sub in ("fetch", "ls-remote") and a == "-u")
        ):
            bad(f"git {sub} {k} writes files or runs a program")
    if sub in GIT_READ:
        if sub == "fetch" and any(a in ("--prune", "-p", "--prune-tags", "-P") for a in rest):
            bad("git fetch --prune deletes refs")
        if sub == "fetch" and any(
            a == "--update-head-ok" or (not a.startswith("-") and (":" in a or a.startswith("+"))) for a in rest
        ):
            bad("git fetch with a refspec or --update-head-ok can overwrite local branches")
        return
    if (
        sub == "branch"
        and all(a.startswith("-") for a in rest)
        and not any(
            a
            in (
                "-d",
                "-D",
                "-m",
                "-M",
                "-c",
                "-C",
                "--delete",
                "--move",
                "--copy",
                "-f",
                "--force",
                "-u",
                "--set-upstream-to",
                "--unset-upstream",
                "--edit-description",
            )
            for a in rest
        )
    ):
        return
    if sub == "tag":
        writes = ("-d", "--delete", "-a", "--annotate", "-s", "--sign", "-f", "--force", "-u", "--local-user", "-e", "--edit")
        if any(a in writes or a.startswith(("-m", "-F", "--message", "--file")) for a in rest):
            bad("git tag that creates or deletes tags")
        if not [a for a in rest if not a.startswith("-")] or any(a in ("-l", "--list") for a in rest):
            return
        bad("git tag with a name creates a tag (use -l to list)")
    if sub == "remote":
        posn = [a for a in rest if not a.startswith("-")]
        flags_ok = all(a in ("-v", "--verbose", "-n", "--all", "--push") for a in rest if a.startswith("-"))
        if flags_ok and (not posn or posn[0] in ("show", "get-url")):
            return
        bad("git remote other than listing/show/get-url")
    if sub == "stash" and rest[:1] in (["list"], ["show"]):
        return
    if sub == "worktree" and rest[:1] == ["list"]:
        return
    if (
        sub == "config"
        and rest
        and rest[0] in ("--get", "--get-all", "--list", "-l", "--get-regexp")
        and not any(
            a.split("=")[0]
            in ("--add", "--unset", "--unset-all", "--replace-all", "--rename-section", "--remove-section", "-e", "--edit")
            for a in rest
        )
    ):
        return
    bad(f"git {sub} is not read-only")


GH_READ = {
    ("pr", "view"),
    ("pr", "diff"),
    ("pr", "checks"),
    ("pr", "list"),
    ("pr", "status"),
    ("issue", "view"),
    ("issue", "list"),
    ("issue", "status"),
    ("run", "view"),
    ("run", "list"),
    ("run", "watch"),
    ("repo", "view"),
    ("repo", "list"),
    ("release", "view"),
    ("release", "list"),
    ("workflow", "list"),
    ("workflow", "view"),
    ("auth", "status"),
    ("search", "code"),
    ("search", "issues"),
    ("search", "prs"),
    ("search", "repos"),
    ("search", "commits"),
    ("cache", "list"),
    ("label", "list"),
    ("secret", "list"),
    ("variable", "list"),
    ("ruleset", "list"),
    ("ruleset", "view"),
}


def h_gh(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        return
    if pos[0] == "api":
        opts, _ = parse_flags(
            args[args.index("api") + 1 :],
            "gh api",
            short_noarg="iq",
            short_arg="XHfFtp",
            long_noarg=("--include", "--paginate", "--silent", "--verbose", "--slurp"),
            long_arg=(
                "--method",
                "--header",
                "--field",
                "--raw-field",
                "--jq",
                "--template",
                "--hostname",
                "--preview",
                "--cache",
            ),
        )
        methods = [m.upper() for m in vals(opts, "-X", "--method")]
        if any(m not in ("GET", "HEAD") for m in methods):
            bad("gh api with a non-GET method")
        if has(opts, "-f", "-F", "--field", "--raw-field") and "GET" not in methods:
            bad("gh api with fields defaults to POST (add -X GET for query params)")
        if any(v.startswith("@") or "=@" in v for v in vals(opts, "-F", "--field")):
            bad("gh api -F @file")
        if "graphql" in args and re.search(r"\bmutation\b", " ".join(args)):
            bad("gh api graphql mutation")
        return
    if tuple(pos[:2]) in GH_READ:
        if any(a.split("=")[0] in ("--web", "-w") for a in args):
            bad("gh --web opens a browser")
        return
    bad(f"gh {' '.join(pos[:2])} is not read-only")


def h_curl_urls(urls):
    for u in urls:
        m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://", u)
        if m and m.group(1).lower() not in ("http", "https"):
            bad(f"curl {m.group(1)}:// (only http/https; other schemes can send raw bytes to internal services)")


def h_curl(args, depth):
    opts, pos = parse_flags(
        args,
        "curl",
        short_noarg="sSfLiIvkG46q",
        short_arg="HmuAebXowxrUED",
        long_noarg=(
            "--silent",
            "--show-error",
            "--fail",
            "--fail-with-body",
            "--location",
            "--include",
            "--head",
            "--verbose",
            "--insecure",
            "--get",
            "--compressed",
            "--http1.0",
            "--http1.1",
            "--http2",
            "--http3",
            "--ipv4",
            "--ipv6",
            "--globoff",
            "--no-progress-meter",
            "--raw",
            "--no-buffer",
            "--tlsv1.2",
            "--tlsv1.3",
            "--location-trusted",
            "--path-as-is",
            "--no-keepalive",
            "--disable",
        ),
        long_arg=(
            "--header",
            "--max-time",
            "--connect-timeout",
            "--user",
            "--user-agent",
            "--referer",
            "--cookie",
            "--request",
            "--output",
            "--url",
            "--proxy",
            "--range",
            "--retry",
            "--retry-delay",
            "--retry-max-time",
            "--write-out",
            "--cert",
            "--cacert",
            "--key",
            "--resolve",
            "--connect-to",
            "--max-redirs",
            "--dump-header",
            "--oauth2-bearer",
            "--aws-sigv4",
            "--proxy-user",
        ),
    )
    for m in vals(opts, "-X", "--request"):
        if m.upper() not in ("GET", "HEAD", "OPTIONS"):
            bad(f"curl -X {m}")
    for target in vals(opts, "-o", "--output", "-D", "--dump-header"):
        if target != "-" and not redirect_target_ok(target):
            bad(f"curl writes to {target!r}")
    if any("%output" in w or "%{output" in w for w in vals(opts, "-w", "--write-out")):
        bad("curl --write-out %output writes files")
    h_curl_urls(pos + vals(opts, "--url"))


def h_wget(args, depth):
    opts, pos = parse_flags(
        args,
        "wget",
        short_noarg="qS46",
        short_arg="OTUt",
        long_noarg=(
            "--quiet",
            "--server-response",
            "--no-check-certificate",
            "--no-verbose",
            "--spider",
            "--inet4-only",
            "--inet6-only",
        ),
        long_arg=(
            "--output-document",
            "--timeout",
            "--header",
            "--user-agent",
            "--tries",
            "--user",
            "--password",
            "--max-redirect",
        ),
    )
    outs = vals(opts, "-O", "--output-document")
    if not has(opts, "--spider") and (not outs or any(o != "-" for o in outs)):
        bad("wget must write to stdout (-O -) or use --spider")


SSH_SAFE_O = {
    "connecttimeout",
    "batchmode",
    "stricthostkeychecking",
    "loglevel",
    "serveraliveinterval",
    "serveralivecountmax",
    "port",
    "user",
    "identityfile",
    "identitiesonly",
    "connectionattempts",
    "compression",
    "hostkeyalgorithms",
    "pubkeyauthentication",
    "passwordauthentication",
    "preferredauthentications",
    "addressfamily",
    "requesttty",
}


def h_ssh(args, depth):
    opts, pos = parse_flags(args, "ssh", short_noarg="46qvTnCtKkaxgG", short_arg="pilJoBbcmeP", stop_at_positional=True)
    for v in vals(opts, "-o"):
        key = re.split(r"[=\s]", v.strip(), maxsplit=1)[0].lower()
        if key not in SSH_SAFE_O:
            bad(f"ssh -o {key} is not on the safe option list (ProxyCommand/LocalCommand/Control* can run programs)")
    if not pos:
        bad("ssh without a host")
    remote = pos[1:]
    if not remote:
        bad("interactive ssh session")
    check_command_string(" ".join(remote), depth + 1)


DOCKER_READ = {"ps", "logs", "inspect", "images", "top", "port", "version", "info", "stats", "events", "diff", "history"}


def h_docker(args, depth):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a in ("-H", "--host", "--context", "-c", "--log-level", "-l"):
            i += 2
            continue
        if a.split("=")[0] in ("--host", "--context", "--log-level") or a in ("--tls", "--tlsverify", "-D", "--debug"):
            i += 1
            continue
        bad(f"docker global option {a.split('=')[0]} is not on the read-only allowlist")
    if i >= len(args):
        return
    sub, rest = args[i], args[i + 1 :]
    if sub in DOCKER_READ:
        if sub == "stats" and "--no-stream" not in rest:
            bad("docker stats without --no-stream never exits")
        if sub == "events" and not any(a.startswith("--until") for a in rest):
            bad("docker events without --until never exits")
        return
    if (
        sub in ("container", "image", "volume", "network", "system")
        and rest[:1]
        and rest[0] in ("ls", "list", "inspect", "df", "logs")
    ):
        return
    if sub == "compose":
        clp = lead(rest, "docker compose", ("-p", "--project-name", "-f", "--file", "--profile", "--project-directory"))
        csub = clp[0] if clp else ""
        if csub in ("ps", "logs", "config", "ls", "images", "top", "version"):
            return
        bad(f"docker compose {csub} is not read-only")
    if sub == "exec":
        j = 0
        while j < len(rest) and rest[j].startswith("-"):
            a = rest[j]
            if a in ("-e", "--env") or a.startswith("--env="):
                v = a.split("=", 1)[1] if a.startswith("--env=") else (rest[j + 1] if j + 1 < len(rest) else "")
                m = ENV_ALLOWED.match(v)
                if not ((m and not refs_tmp(m.group(2))) or ENV_PAGER.match(v)):
                    bad(f"docker exec env {v.split('=')[0]!r} can change what programs execute in the container")
                j += 1 if a.startswith("--env=") else 2
                continue
            if a in ("-w", "--workdir"):
                j += 2
                continue
            if a not in ("-i", "--interactive"):
                bad(f"docker exec option {a} is not on the read-only allowlist (-u/-t/--env-file/--privileged are not)")
            j += 1
        if j + 1 >= len(rest):
            bad("docker exec without a command")
        check_command_string(shlex.join(rest[j + 1 :]), depth + 1)
        return
    bad(f"docker {sub} is not read-only")


KUBECTL_GLOBALS = (
    "-n",
    "--namespace",
    "--context",
    "--cluster",
    "--user",
    "-s",
    "--server",
    "--request-timeout",
)


def h_kubectl(args, depth):
    pos = lead(args, "kubectl", KUBECTL_GLOBALS, ("--insecure-skip-tls-verify",))
    if not pos:
        if args and not any(a in ("--version", "version") for a in args):
            bad("kubectl without a subcommand")
        return
    sub = pos[0]
    if sub in ("get", "describe", "logs", "top", "explain", "api-resources", "api-versions", "version", "cluster-info"):
        return
    if sub == "config" and pos[1:2] and pos[1] in ("view", "get-contexts", "current-context"):
        return
    if sub == "auth" and pos[1:2] == ["can-i"]:
        return
    if sub == "exec" and "--" in args:
        check_command_string(shlex.join(args[args.index("--") + 1 :]), depth + 1)
        return
    bad(f"kubectl {sub} is not read-only")


def _require_sql(sqls, what):
    if not sqls:
        bad(f"{what} without an inline query (stdin/files cannot be checked)")
    for s in sqls:
        if not sql_read_only(s):
            bad("SQL is not provably read-only")


def h_psql(args, depth):
    opts, pos = parse_flags(
        args,
        "psql",
        short_noarg="XAtqxwWe",
        short_arg="hpUdcvPFRT",
        long_noarg=(
            "--no-psqlrc",
            "--no-align",
            "--tuples-only",
            "--quiet",
            "--expanded",
            "--csv",
            "--no-password",
            "--echo-queries",
        ),
        long_arg=(
            "--host",
            "--port",
            "--username",
            "--dbname",
            "--command",
            "--set",
            "--variable",
            "--pset",
            "--field-separator",
            "--record-separator",
        ),
    )
    _require_sql(vals(opts, "-c", "--command"), "psql")


def h_clickhouse(args, depth):
    if args[:1] and args[0] in ("client",):
        args = args[1:]
    opts, _ = parse_flags(
        args,
        "clickhouse-client",
        short_noarg="",
        short_arg="qhud",
        long_noarg=("--secure", "--multiline"),
        long_arg=("--query", "--host", "--port", "--user", "--password", "--database", "--format"),
    )
    _require_sql(vals(opts, "-q", "--query"), "clickhouse")


def h_mysql(args, depth):
    opts, _ = parse_flags(
        args,
        "mysql",
        short_noarg="BNstrE",
        short_arg="hPupDe",
        long_noarg=("--batch", "--silent", "--skip-column-names", "--table", "--raw", "--vertical"),
        long_arg=("--host", "--port", "--user", "--password", "--database", "--execute", "--protocol"),
    )
    _require_sql(vals(opts, "-e", "--execute"), "mysql")


SQLITE_FLAGS = {
    "-readonly",
    "-header",
    "-noheader",
    "-csv",
    "-json",
    "-line",
    "-column",
    "-box",
    "-markdown",
    "-table",
    "-list",
    "-html",
    "-batch",
    "-bail",
    "-echo",
    "-safe",
}


def h_sqlite(args, depth):
    pos, i = [], 0
    while i < len(args):
        a = args[i]
        if a in ("-separator", "-nullvalue"):
            i += 2
            continue
        if a.startswith("-"):
            if a not in SQLITE_FLAGS:
                bad(f"sqlite3 option {a} is not on the read-only allowlist")
        else:
            pos.append(a)
        i += 1
    if "-safe" not in args:
        bad("sqlite3 must be run with -safe (disables writefile/edit/load_extension and dot-commands that write)")
    if len(pos) < 2:
        bad("sqlite3 without an inline query")
    if not sql_read_only(" ;".join(pos[1:])):
        bad("SQL is not provably read-only")


def h_mongo(args, depth):
    opts, pos = parse_flags(
        args,
        "mongosh",
        short_arg="up",
        long_noarg=("--quiet", "--norc", "--tls", "--nodb"),
        long_arg=("--eval", "--host", "--port", "--username", "--password", "--authenticationDatabase", "--json"),
    )
    if len(pos) > 1 or any(p.endswith(".js") for p in pos):
        bad("mongosh script files cannot be checked")
    scripts = vals(opts, "--eval")
    if not scripts:
        bad("mongosh without --eval")
    for s in scripts:
        if MONGO_WRITE.search(s) or not MONGO_READ.search(s):
            bad("mongo script is not provably read-only")


def h_redis(args, depth):
    opts, pos = parse_flags(
        args,
        "redis-cli",
        short_noarg="c",
        short_arg="hpanu",
        long_noarg=("--tls", "--raw", "--no-raw", "--csv", "--no-auth-warning"),
        long_arg=("--user", "--pass"),
        stop_at_positional=True,
    )
    if not pos:
        bad("interactive redis-cli")
    cmd = pos[0].lower()
    if cmd not in REDIS_READ:
        bad(f"redis {pos[0]} is not read-only")
    if cmd in ("config", "client") and (len(pos) < 2 or pos[1].lower() not in ("get", "list", "info")):
        bad("redis config/client write")
    if cmd == "slowlog" and (len(pos) < 2 or pos[1].lower() not in ("get", "len")):
        bad("redis slowlog other than get/len")


WRITE_TOKEN = re.compile(
    r"^(add|apply|attach|cancel|change|clear|clone|copy|cp|create|delete|deploy|detach|disable|drain|edit|enable|"
    r"exec|export|import|install|invoke|kill|login|logout|modify|move|mv|patch|pause|post|power|print|promote|"
    r"publish|purge|put|reboot|rebuild|refund|remove|rename|replace|request|rescue|reset|resize|restart|restore|"
    r"resume|revoke|rm|rollback|rotate|run|scale|set|shutdown|ssh|scp|start|stop|suspend|switch|sync|tag|"
    r"terminate|trigger|uninstall|unpause|untag|update|upgrade|upload)",
    re.I,
)


def _verb_cli(read_words: tuple[str, ...], name: str, value_flags=()):
    """`<tool> [groups...] <verb> [args]`: the first leading positional that is a known read verb must
    come before anything that looks like a write verb. Leading flags are parsed, so values aren't verbs."""

    def h(args, depth):
        lp = lead(args, name, value_flags)
        if not lp:
            if args and all(a in ("--version", "-v", "version") for a in args):
                return
            bad(f"{name} without a command")
        for tok in lp:
            if tok.lower() in read_words:
                return
            if WRITE_TOKEN.match(tok):
                break
        bad(f"{name} {' '.join(lp[:3])} is not known read-only")

    return h


AWS_READ_OP = re.compile(r"^(describe|list|get)-[a-z0-9-]+$")
AWS_SENSITIVE_OPS = {"get-object", "get-password-data", "get-secret-value", "get-login-password", "get-authorization-token"}


def h_aws(args, depth):
    lp = lead(
        args,
        "aws",
        ("--profile", "--region", "--output", "--endpoint-url", "--color"),
        ("--no-cli-pager", "--debug", "--no-paginate"),
    )
    if len(lp) < 2:
        if args in (["--version"],):
            return
        bad("aws without service and operation")
    svc, op = lp[0], lp[1]
    if op in AWS_SENSITIVE_OPS:
        bad(f"aws {svc} {op} downloads or reveals secrets/objects")
    if (
        AWS_READ_OP.match(op)
        or (svc == "s3" and op == "ls")
        or (svc == "logs" and op in ("tail", "filter-log-events"))
        or op == "lookup-events"
    ):
        return
    bad(f"aws {svc} {op} is not known read-only")


def h_wrangler(args, depth):
    pos = lead(args, "wrangler")
    if pos[:2] == ["d1", "execute"]:
        if any(a.split("=")[0] == "--file" for a in args):
            bad("wrangler d1 execute --file")
        sqls = [a.split("=", 1)[1] for a in args if a.startswith("--command=")]
        sqls += [args[i + 1] for i, a in enumerate(args) if a == "--command" and i + 1 < len(args)]
        _require_sql(sqls, "wrangler d1")
        return
    if pos[:1] and pos[0] in ("whoami", "tail"):
        return
    if pos[:2] in (["deployments", "list"], ["versions", "list"], ["versions", "view"], ["d1", "list"], ["d1", "info"]):
        return
    if pos[:3] in (["kv", "key", "list"], ["kv", "key", "get"], ["kv", "namespace", "list"]):
        return
    bad(f"wrangler {' '.join(pos[:3])} is not known read-only")


def h_terraform(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    # show/graph/providers/state show load provider plugins, which the reviewed tree can plant.
    if pos[:1] and pos[0] in ("output", "version"):
        return
    if pos[:1] == ["fmt"] and "-check" in args and not any(a.startswith("-write") and a != "-write=false" for a in args):
        return
    if pos[:2] in (["state", "list"], ["workspace", "list"], ["workspace", "show"]):
        return
    bad(f"terraform {' '.join(pos[:2])} is not read-only (plan/validate/init take locks or write .terraform)")


def h_pkg(args, depth):
    if args in (["--version"], ["-v"], ["-V"]):
        return
    pos = lead(args, "package manager")  # no options before the subcommand (--prefix list install ...)
    if not pos:
        bad("package manager invocation is not known read-only")
    if pos[0] in ("ls", "list", "view", "info", "show", "outdated", "why", "explain", "freeze"):
        return
    if pos[0] == "audit" and "fix" not in pos and "--fix" not in args:
        return
    if pos[:2] in (["pip", "list"], ["pip", "show"], ["pip", "freeze"]):  # uv pip ...
        return
    bad(f"{' '.join(pos[:2])} is not read-only (may run scripts or write lockfiles)")


def h_go(args, depth):
    if args[:1] in (["version"], ["doc"]):
        return
    if args[:1] == ["list"]:
        # -export/-compiled build, -toolexec/-exec run programs: only query flags.
        for a in args[1:]:
            if a.startswith("-") and a.split("=")[0] not in ("-m", "-json", "-deps", "-e", "-versions", "-f", "-test"):
                bad(
                    f"go list {a.split('=')[0]} is not on the read-only allowlist (-toolexec/-exec/-export build or run programs)"
                )
        return
    if args[:1] == ["env"] and not any(a in ("-w", "-u") for a in args):
        return
    bad("go subcommand executes/builds or writes config")


def h_tar(args, depth):
    if not args:
        bad("tar without arguments")
    first = args[0]
    flags = first.lstrip("-")
    if first.startswith("--"):
        bad("tar must start with a short listing flag cluster like -tvf")
    if "t" not in flags or not set(flags) <= set("tvfzjJa"):
        bad("tar other than listing (-t[vzjJ]f)")
    for a in args[1:]:
        if a.startswith("-") and a not in (
            "-v",
            "-z",
            "-j",
            "-J",
            "--list",
            "--verbose",
            "--gzip",
            "--bzip2",
            "--xz",
            "--wildcards",
        ):
            bad(f"tar option {a.split('=')[0]} is not on the read-only allowlist")


def h_unzip(args, depth):
    flags = [a for a in args if a.startswith("-")]
    if not flags or any(a not in ("-l", "-v", "-t", "-q", "-qq", "-Z", "-Z1", "-z") for a in flags):
        bad("unzip other than listing (-l/-v/-t/-Z)")


def h_gzip(args, depth):
    opts, _ = parse_flags(
        args,
        "gzip",
        short_noarg="cdltqvnN",
        long_noarg=("--stdout", "--to-stdout", "--decompress", "--list", "--test", "--quiet", "--verbose"),
    )
    if not has(opts, "-c", "-l", "-t", "--stdout", "--to-stdout", "--list", "--test"):
        bad("gzip without -c/-l/-t rewrites files")


def h_systemctl(args, depth):
    pos = lead(
        args,
        "systemctl",
        ("-t", "--type", "--state", "-H", "--host", "-M", "--machine"),
        ("--user", "--system", "--no-pager", "-l", "--full", "--all", "-a", "--failed", "-q", "--quiet"),
    )
    if pos[:1] and pos[0] in (
        "status",
        "show",
        "list-units",
        "list-timers",
        "is-active",
        "is-enabled",
        "is-failed",
        "cat",
        "list-unit-files",
    ):
        return
    bad("systemctl other than status/show/list")


def h_openssl(args, depth):
    if args[:1] and args[0] in ("x509", "s_client", "version", "verify", "asn1parse", "dgst"):
        if any(
            a
            in ("-out", "-keyout", "-new", "-newkey", "-writerand", "-sess_out", "-keylogfile", "-msgfile", "-CAcreateserial")
            for a in args
        ):
            bad("openssl writing keys/certs/files")
        return
    bad("openssl subcommand not known read-only")


def h_mount(args, depth):
    if args:
        bad("mount with arguments")


HANDLERS = {
    "cd": h_cd,
    "printf": h_printf,
    "find": h_find,
    "sed": h_sed,
    "awk": h_awk,
    "gawk": h_awk,
    "xargs": h_xargs,
    "tee": h_tee,
    "sort": h_sort,
    "uniq": h_uniq,
    "tree": h_tree,
    "file": h_file,
    "xxd": h_xxd,
    "date": h_date,
    "hostname": h_hostname,
    "ss": h_ss,
    "dmesg": h_dmesg,
    "journalctl": h_journalctl,
    "rg": h_rg,
    "yq": h_yq,
    "git": h_git,
    "gh": h_gh,
    "curl": h_curl,
    "wget": h_wget,
    "ssh": h_ssh,
    "docker": h_docker,
    "podman": h_docker,
    "kubectl": h_kubectl,
    "psql": h_psql,
    "clickhouse-client": h_clickhouse,
    "clickhouse": h_clickhouse,
    "mysql": h_mysql,
    "sqlite3": h_sqlite,
    "mongosh": h_mongo,
    "mongo": h_mongo,
    "redis-cli": h_redis,
    "aws": h_aws,
    "gcloud": _verb_cli(
        ("list", "describe", "read", "get-iam-policy", "tail"), "gcloud", ("--project", "--format", "--region", "--zone")
    ),
    "az": _verb_cli(("list", "show", "query", "tail"), "az", ("--subscription", "--output", "-o")),
    "hcloud": _verb_cli(("list", "describe"), "hcloud", ("--context", "-o", "--output")),
    "stripe": _verb_cli(("list", "retrieve", "get", "tail"), "stripe", ("--api-key", "--project-name", "-p")),
    "helm": _verb_cli(
        ("list", "ls", "status", "history", "get", "show", "version"), "helm", ("-n", "--namespace", "--kube-context")
    ),
    "wrangler": h_wrangler,
    "terraform": h_terraform,
    "tofu": h_terraform,
    "npm": h_pkg,
    "pip": h_pkg,
    "pip3": h_pkg,
    "go": h_go,
    "tar": h_tar,
    "unzip": h_unzip,
    "gzip": h_gzip,
    "systemctl": h_systemctl,
    "openssl": h_openssl,
    "mount": h_mount,
}
assert set(HANDLERS) == HANDLED, set(HANDLERS) ^ HANDLED


# --------------------------------------------------------------------------
# tool dispatch
# --------------------------------------------------------------------------
MCP_READ = {
    "get",
    "list",
    "search",
    "read",
    "query",
    "fetch",
    "find",
    "describe",
    "view",
    "retrieve",
    "show",
    "count",
    "lookup",
    "stats",
    "status",
    "info",
    "inspect",
}
MCP_WRITE = {
    "create",
    "update",
    "delete",
    "send",
    "post",
    "put",
    "patch",
    "add",
    "remove",
    "set",
    "write",
    "upload",
    "modify",
    "move",
    "rename",
    "copy",
    "trash",
    "untrash",
    "reverse",
    "attach",
    "respond",
    "reply",
    "forward",
    "execute",
    "exec",
    "run",
    "trigger",
    "cancel",
    "merge",
    "apply",
    "deploy",
    "publish",
    "insert",
    "drop",
    "kill",
    "stop",
    "start",
    "restart",
    "batch",
    "import",
    "approve",
    "close",
    "archive",
    "invite",
    "assign",
    "replace",
    "resolve",
    "edit",
    "clear",
    "reset",
    "revoke",
    "grant",
    "purge",
    "restore",
    "submit",
    "accept",
    "reject",
    "transfer",
    "pay",
    "refund",
    "charge",
    "schedule",
    "enable",
    "disable",
    "toggle",
    "mark",
    "save",
    "commit",
    "push",
    "lock",
    "unlock",
    "sync",
    "acknowledge",
    "snooze",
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


def trace(data: dict, decision: str, reason: str = "") -> None:
    """Opt-in audit trail: ELENKHOS_GUARD_LOG=/path/file.jsonl records each decision (no tool input)."""
    path = os.environ.get("ELENKHOS_GUARD_LOG")
    if not path:
        return
    try:
        with open(path, "a") as f:
            f.write(
                json.dumps(
                    {
                        "ts": time.time(),
                        "event": data.get("hook_event_name"),
                        "tool": data.get("tool_name"),
                        "agent_type": data.get("agent_type"),
                        "session_id": data.get("session_id"),
                        "decision": decision,
                        "reason": reason[:200],
                    }
                )
                + "\n"
            )
    except OSError:
        pass


def plugin_version() -> str:
    try:
        manifest = Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json"
        return json.loads(manifest.read_text())["version"]
    except (OSError, ValueError, KeyError):
        return "?"


def emit(decision: str, reason: str) -> None:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": decision,
                    "permissionDecisionReason": f"elenkhos read-only guard: {reason}",
                }
            }
        )
    )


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
    CTX["cwd"] = CTX["payload_cwd"] = data.get("cwd") or os.getcwd()

    if tool == "Skill" and SKILL_RE.search(str(tin.get("skill", ""))):
        arm(session)
        return 0
    if tool == "Bash":
        c = (tin.get("command") or "").strip()
        if c == ARM_CMD:
            arm(session)
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "additionalContext": f"elenkhos guard ARMED v{plugin_version()} for session {session[:8]}",
                        }
                    }
                )
            )
            return 0
        if c == DISARM_CMD:
            if data.get("agent_type"):
                emit("deny", "subagents cannot disarm the guard")
                return 0
            disarm(session)
            return 0

    # Subagents never prompt the human: the reviewer (by type or name) is always denied, and in an
    # armed session ANY subagent (reviewer under any name, Explore helpers) is denied and must relay
    # to the main session. Only the main session's own calls become "ask".
    agent = str(data.get("agent_type") or "")
    armed = is_armed(session)
    reviewer = bool(REVIEWER_AGENT_RE.match(agent)) or (bool(agent) and armed)
    if not reviewer and not armed:
        return 0

    try:
        reason = evaluate(tool, tin, reviewer)
    except Exception as e:  # fail closed while a review is active
        reason = f"guard error ({type(e).__name__}); failing closed"
    trace(data, "allow" if reason is None else ("deny" if reviewer else "ask"), reason or "")
    if reason is None:
        return 0
    if reviewer:
        emit("deny", reason + ". Relay this to the main session as a `defender` request with why it is read-only.")
    else:
        emit("ask", reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
