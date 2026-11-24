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

Policy (deny-by-default at every level we can see):
  * binaries: only names in INERT or HANDLED run at all; path-qualified heads must be system bin dirs;
  * flags: every HANDLED tool that can write or execute allowlists its options (unknown -> blocked),
    except a few tools whose single writing option is enumerated (tree -o, file -C, rg --pre, ...);
    INERT tools have no documented option that writes files or executes programs;
  * env assignments, redirections, temp-dir references by config-reading tools: allowlisted;
  * SQL: statement-level allowlist (SELECT/WITH/SHOW/EXPLAIN/...) plus write-keyword denial.
Known limits: side effects hidden inside server-side functions (SELECT my_fn()), the target
system's own config, and anything not expressible as shell text. A guard against accidents and
overreach, not a sandbox against a hostile process.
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
        if rp.startswith(prefix) and "/" in rp[len(prefix) :]:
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
SQL_READ_START = re.compile(
    r"^\s*(\(?\s*select|with|show|explain|describe|desc|values|table|\\d\w*|\\l|\\dt|pragma\s+table_info)\b", re.I
)
SQL_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|merge|copy|call|do|vacuum|reindex|"
    r"cluster|lock|attach|detach|replace\s+(into|table)|upsert|rename|optimize|kill|system(?!\.)|set\s+role|into|notify|listen|"
    r"for\s+(no\s+key\s+)?(update|share)|for\s+key\s+share|"
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_notify|pg_sleep\w*|pg_advisory\w*|"
    r"pg_(create|drop|replication)_\w+|pg_switch_wal|pg_promote|pg_rotate_logfile|set_config|"
    r"setval|nextval|lo_\w+|dblink\w*|outfile|dumpfile|load_file|load\s+data)\b",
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
    "printf",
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
    "pnpm",
    "yarn",
    "pip",
    "pip3",
    "uv",
    "go",
    "tar",
    "unzip",
    "gzip",
    "systemctl",
    "openssl",
    "mount",
    "jj",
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
    "jj",
    "ssh",
    "openssl",
}
ENV_ALLOWED = re.compile(
    r"^(TZ|LANG|LC_[A-Z]+|NO_COLOR|TERM|COLUMNS|LINES|PGHOST|PGPORT|PGUSER|PGDATABASE|PGPASSWORD|PGSSLMODE|"
    r"AWS_PROFILE|AWS_REGION|AWS_DEFAULT_REGION|GH_REPO|GH_HOST|DOCKER_HOST|CLOUDSDK_CORE_PROJECT)=(.*)$"
)
ENV_PAGER = re.compile(r"^(PAGER|GIT_PAGER|SYSTEMD_PAGER)=(cat)?$")


def tokenize(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>")
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def refs_tmp(tok: str) -> bool:
    for part in [tok] + tok.split("=")[1:]:
        if "/" not in part:
            continue
        rp = os.path.realpath(os.path.expanduser(part))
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


def vals(opts, *names):
    return [v for k, v in opts if k in names]


def has(opts, *names):
    return any(k in names for k, _ in opts)


def check_segment(seg: list[str], depth: int) -> None:
    seg = strip_prefixes(seg)
    if not seg:
        return
    raw_head = seg[0]
    if "/" in raw_head:
        if os.path.dirname(raw_head) not in SYSTEM_BIN_DIRS:
            bad(f"executable path {raw_head!r} (only bare names or system bin dirs)")
    head = os.path.basename(raw_head)
    args = seg[1:]
    if head == ":":
        return
    if head in INERT:
        return
    if head not in HANDLED:
        bad(f"`{head}` is not on the read-only allowlist")
    if head in CONFIG_SENSITIVE:
        for a in args:
            if refs_tmp(a):
                bad(f"`{head}` must not reference temp dirs (a planted config there could execute code)")
    HANDLERS[head](args, depth)


# ---- per-command handlers -------------------------------------------------
def h_cd(args, depth):
    if any(refs_tmp(a) for a in args):
        bad("cd into a temp dir (tools would pick up planted config files)")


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
        # '>' is a comparison in patterns/conditions but a file redirection inside print/printf;
        # '||' is logical OR but a lone '|' pipes to a command.
        if re.search(r"\bsystem\s*\(|(?<!\|)\|(?!\|)|\bprintf?\b[^;}\n]*>|getline|@load|@include|\bfflush\b", p):
            bad("awk program with system()/pipes/print redirection/getline/extensions")


def h_xargs(args, depth):
    opts, pos = parse_flags(
        args,
        "xargs",
        short_noarg="0rt",
        short_arg="IndLsEP",
        long_noarg=("--null", "--no-run-if-empty", "--verbose"),
        long_arg=("--max-args", "--delimiter", "--max-lines", "--max-procs", "--replace"),
        stop_at_positional=True,
    )
    if not pos:
        bad("xargs without a command")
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
        if a in ("-C", "--git-dir", "--work-tree", "--namespace"):
            i += 2
            continue
        if k in ("--git-dir", "--work-tree", "--namespace") or a in (
            "--no-pager",
            "-P",
            "--no-optional-locks",
            "--literal-pathspecs",
            "--exec-path",
            "--bare",
            "--version",
        ):
            i += 1
            continue
        bad(f"git global option {k} is not on the read-only allowlist (-c/--config-env/--exec-path=/-p can run programs)")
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
    "userknownhostsfile",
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
        csub = next((a for a in rest if not a.startswith("-")), "")
        if csub in ("ps", "logs", "config", "ls", "images", "top", "version"):
            return
        bad(f"docker compose {csub} is not read-only")
    if sub == "exec":
        j = 0
        while j < len(rest) and rest[j].startswith("-"):
            if rest[j] in ("-u", "--user", "-e", "--env", "-w", "--workdir"):
                j += 1
            elif rest[j] not in ("-i", "-t", "-it", "-ti", "--interactive", "--tty"):
                bad(f"docker exec option {rest[j]} is not on the read-only allowlist")
            j += 1
        if j + 1 >= len(rest):
            bad("docker exec without a command")
        check_command_string(shlex.join(rest[j + 1 :]), depth + 1)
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


WRITE_VERBS = (
    r"\b(create|delete|update|put|set|apply|deploy|run|start|stop|reboot|rm|remove|attach|detach|"
    r"modify|publish|invoke|exec|ssh|cp|mv|sync|copy|print-access-token|print-identity-token|get-object|"
    r"get-password-data|restore|import|export|enable|disable|tag|untag|login|configure)\b"
)


def _verb_cli(read_words: tuple[str, ...], name: str):
    def h(args, depth):
        pos = [a for a in args if not a.startswith("-")]
        if not pos:
            return
        joined = " ".join(pos[:4]).lower()
        if any(re.search(rf"(^|[\s-]){w}($|[\s-])", joined) for w in read_words) and not re.search(WRITE_VERBS, joined):
            return
        bad(f"{name} {' '.join(pos[:3])} is not known read-only")

    return h


def h_wrangler(args, depth):
    pos = [a for a in args if not a.startswith("-")]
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
    if pos[:1] and pos[0] in ("show", "output", "version", "providers", "graph"):
        return
    if pos[:1] == ["fmt"] and "-check" in args and not any(a.startswith("-write") and a != "-write=false" for a in args):
        return
    if pos[:2] in (["state", "list"], ["state", "show"], ["workspace", "list"], ["workspace", "show"]):
        return
    bad(f"terraform {' '.join(pos[:2])} is not read-only (plan/validate/init take locks or write .terraform)")


def h_pkg(args, depth):
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        if args in (["--version"], ["-v"], ["-V"]):
            return
        bad("package manager invocation is not known read-only")
    if pos[0] in ("ls", "list", "view", "info", "show", "outdated", "why", "explain", "freeze"):
        return
    if pos[0] == "audit" and "fix" not in pos and "--fix" not in args:
        return
    if pos[:2] in (["pip", "list"], ["pip", "show"], ["pip", "freeze"]):  # uv pip ...
        return
    bad(f"{' '.join(pos[:2])} is not read-only (may run scripts or write lockfiles)")


def h_go(args, depth):
    if args[:1] and args[0] in ("version", "doc", "list"):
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
    pos = [a for a in args if not a.startswith("-")]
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
        if any(a in ("-out", "-keyout", "-new", "-newkey", "-writerand", "-sess_out", "-keylogfile") for a in args):
            bad("openssl writing keys/certs/files")
        return
    bad("openssl subcommand not known read-only")


def h_mount(args, depth):
    if args:
        bad("mount with arguments")


def h_jj(args, depth):
    if args[:1] and args[0] in ("log", "show", "diff", "status", "st"):
        return
    bad("jj subcommand not read-only")


HANDLERS = {
    "cd": h_cd,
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
    "aws": _verb_cli(
        ("describe-[\\w-]+", "list-[\\w-]+", "get-[\\w-]+", "ls", "tail", "filter-log-events", "lookup-events"), "aws"
    ),
    "gcloud": _verb_cli(("list", "describe", "read", "get-iam-policy", "tail"), "gcloud"),
    "az": _verb_cli(("list", "show", "query", "tail"), "az"),
    "hcloud": _verb_cli(("list", "describe"), "hcloud"),
    "stripe": _verb_cli(("list", "retrieve", "get", "logs", "events"), "stripe"),
    "helm": _verb_cli(("list", "ls", "status", "history", "get", "show", "version"), "helm"),
    "wrangler": h_wrangler,
    "terraform": h_terraform,
    "tofu": h_terraform,
    "npm": h_pkg,
    "pnpm": h_pkg,
    "yarn": h_pkg,
    "pip": h_pkg,
    "pip3": h_pkg,
    "uv": h_pkg,
    "go": h_go,
    "tar": h_tar,
    "unzip": h_unzip,
    "gzip": h_gzip,
    "systemctl": h_systemctl,
    "openssl": h_openssl,
    "mount": h_mount,
    "jj": h_jj,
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
    "check",
    "resolve",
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
                        "decision": decision,
                        "reason": reason[:200],
                    }
                )
                + "\n"
            )
    except OSError:
        pass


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
