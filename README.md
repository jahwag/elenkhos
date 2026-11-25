# elenkhos

[![tests](https://github.com/jahwag/elenkhos/actions/workflows/tests.yml/badge.svg)](https://github.com/jahwag/elenkhos/actions/workflows/tests.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/jahwag/elenkhos/badge)](https://scorecard.dev/viewer/?uri=github.com/jahwag/elenkhos)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> *ἔλεγχος*: Socrates' method of cross-examining a claim until it either breaks or holds.

An adversarial reviewer for Claude Code. It investigates a change the way a very senior engineer would:
- the diff, plus adjacent code;
- git history of every removed line;
- deploy topology, incidents, and read-only logs and data;
- the claims made about the work.

Then it **cross-examines the defender** until every finding is settled by evidence. It never concedes
to assertion ("trust me", "never seen it in prod"). It ends with a `SHIP` / `DON'T SHIP` verdict and a
fix plan you approve before anything changes.

It is stack-agnostic: everything about your environment (hosts, DBs, log stores, conventions) is
discovered from your `CLAUDE.md`/`AGENTS.md`, skills, memory, repo docs and CI/IaC, never hardcoded.

## Install

```
/plugin marketplace add jahwag/elenkhos
/plugin install elenkhos@elenkhos
```

Requires `python3` (3.10+) on `PATH` for the hooks, and a recent Claude Code: self review uses `SendMessage` to resume subagents, and session review uses cross-session messaging (v2.1.224+).

## Use

```
/elenkhos                         # grill me on the current branch vs the default branch
/elenkhos #123 --depth deep       # a PR, with read-only prod checks
/elenkhos feat/x --depth quick    # a branch, no external systems
/elenkhos session <id|name>       # another Claude session's work: claims vs evidence
/elenkhos --self                  # Claude reviews its own work through an independent subagent
```

### Modes

| Mode | Who reviews | Who defends | Channel |
|---|---|---|---|
| **1 (you defend)** | the main session, in plan mode | you | `AskUserQuestion` rounds; the plan file *is* the review; `ExitPlanMode` gates the fixes |
| **2 (self)** | the `elenkhos:reviewer` subagent, which never sees Claude's rationale | the main Claude, with evidence | rounds as files plus `SendMessage`; intent/tradeoff questions are relayed to you verbatim |
| **session** | the reviewer | the target session if it is live (cross-session `SendMessage`, brokered by main), otherwise its transcript plus you | as mode 2 |

Claude is told to invoke mode 2 on its own before it claims non-trivial work is done or opens a PR.
Skill descriptions alone trigger this unreliably (about 1 in 3 in our evals), so there is an opt-in gate:

### Auto self-review gate (opt-in per project)

Enable it with `touch .claude/elenkhos-auto` in a project, or `ELENKHOS_AUTO=1` (`ELENKHOS_AUTO=0` forces it off). Then:

- If the session edited files since its last elenkhos review and its final message claims the work
  is done, ready or fixed, the Stop hook sends Claude back once to run `/elenkhos --self`.
- `gh pr create` / `glab mr create` with unreviewed edits is denied with the same instruction.
- Claude can answer `elenkhos: trivial` (with a reason) for typo or docs-only changes.

It nudges at most once per batch of edits, never loops, and never fires in subagents.

When no human is available (you're offline, or the run is headless), elenkhos delivers its round
in writing with a provisional `DON'T SHIP`. It never answers its own questions.

### Depth

`quick` reads code and docs only. `normal` adds history, the PR/issue, CI, and test-env logs. `deep`
adds incidents, prior art, and **read-only prod** logs and data, with every access logged in the
review. The tier is auto-selected from the blast radius (migrations, auth, money, concurrency,
pipelines, infra, and public APIs get `deep`).

### The verdict

`SHIP` only when no blocker or major finding is open or unresolved. The reviewer never yields: you
can still merge over a `DON'T SHIP`, but the dissent stays on record. After fixes, the reviewer
re-checks them for up to 3 loops.

## Suggested workflow

elenkhos reviews work that exists. For the step before that, planning a ticket, pair it with
a cooperative interviewing skill. We use
[`grilling`](https://github.com/mattpocock/skills/tree/main/skills/productivity/grilling) from
[mattpocock/skills](https://github.com/mattpocock/skills):

1. **Plan with `grilling`.** Interview the ticket into a plan, one round of open decisions at a
   time: scope, approach, edge cases, acceptance criteria. Save the plan.
2. **Build.**
3. **Cross-examine with `/elenkhos`** (or let Claude run `--self`). The plan's decisions and
   acceptance criteria become claims that elenkhos checks the implementation against, alongside
   everything it digs up from code, history, data and logs.

grilling asks *what do you want?*; elenkhos asks *prove it*. Use the first to decide and the
second to verify.

## What it can reach

elenkhos discloses its network and system access up front:

- **The plugin's own code reaches nothing.** The two hooks (`hooks/*.py`) are local, stdlib-only scripts. They read the hook payload and the session transcript, write small state files under the plugin data dir, and make no network calls.
- **During a review, the agent reaches whatever the review needs, read-only.** That covers:
  - `WebFetch`/`WebSearch` for docs and prior art;
  - the CLIs your environment already documents, such as `gh`, `ssh`, DB clients, and log or cloud CLIs;
  - at `deep` depth, read-only queries against production systems your docs describe.

  Every external access is listed in the review's evidence log. Nothing is sent anywhere except through the tools you already have configured.
- The read-only guard (below) blocks or asks on anything that isn't provably read-only while a review is active.

## Read-only guard (defense in depth, not a sandbox)

`hooks/readonly-guard.py` is a strict guard against **accidents and against a reviewer that has been
misled by prompt injection** in the code it reads. It is not a sandbox. For a hard boundary, also run
Claude Code with its OS-level sandbox (`/sandbox`).

It gates Bash, Write/Edit and MCP calls, and is **inert** except:
- **inside the reviewer subagent** (type `elenkhos:reviewer`, or any agent named `elenkhos-*`), and inside **any** subagent of a session where a review is armed: anything not provably read-only is *denied* (never a prompt), and the subagent relays it to the main session;
- **in the main session while a review is armed** (by `/elenkhos`, the Skill call, or `: elenkhos-guard-on`; disarmed by `: elenkhos-guard-off` or after 12h): anything not provably read-only becomes an *ask*.

Arming answers with `elenkhos guard ARMED v<version>`. If that line doesn't come back (no `python3`, the
hook isn't installed), the guard is **not** active and the review says `UNGUARDED`. The hook fails open.

What the guard enforces:

| Level | Policy |
|---|---|
| Shell syntax | A quote-aware pre-pass denies every expansion (`$VAR`, `${}`, `$()`, backticks, `$'..'`, brace expansion `{a,b}`/`{1..3}`), treats unquoted newlines as separators, and denies unquoted globs (`*`, `?`, `[`) for every non-inert tool, because they expand to filenames the reviewed change controls (a file named `-delete`). Heredocs, process substitution, `eval` and interpreters (`bash -c`, `python -c`, ...) are denied. |
| Binaries | Allowlist: unknown commands are denied. Path-qualified executables must be in system bin dirs. |
| Inert tools | `cat`, `grep`, `jq`, `head`, `wc`, ... have no option that writes files or runs programs, so any flags pass. |
| Option allowlists | curl, wget, ssh, sed (the program itself is parsed), awk, sort, uniq, tee, xargs, gzip, tar, unzip, psql, mysql, clickhouse, sqlite3, mongosh, redis-cli, and `gh api` reject any option not on their list. |
| Subcommand allowlists | git, gh, docker, kubectl, systemctl, terraform, wrangler, npm, pip, go: known global options (with their values) are consumed, then the subcommand at its exact position must be a read subcommand. Within an allowed subcommand, git, docker and kubectl options are a **denylist** of known writing/executing options. |
| Verb heuristics | aws (`describe-*`/`list-*`/`get-*` minus object/secret downloads), gcloud, az, hcloud, stripe, helm: the read verb must come before anything that looks like a write verb. |
| Enumerated | tree, file, rg, yq, find, date, hostname, ss, dmesg, journalctl, openssl: their known writing/executing options are denied (`rg --pre`, `find -exec/-delete`, ...). This is a **denylist**. |
| Composition | Every segment is checked. The inner commands of `ssh`, `docker exec` and `kubectl exec` are checked recursively. `xargs` may only run inert commands, because it appends arguments at run time. |
| Environment | `VAR=x` prefixes and `docker exec -e` values are allowlisted (`TZ`, `LANG`, `PG*`, `PAGER=cat`, ...), which blocks `GIT_EXTERNAL_DIFF`, `LD_PRELOAD`, `PATH` and similar. |
| Files and repos | Redirections, `tee` and `curl -o` may write only to `/dev/null` or the review's temp dir. Paths resolve against the tool call's real cwd. Config-reading tools may not reference temp dirs. git refuses to run in or under a git dir (bare repo or `.git`), and `-C`/`--git-dir`/`--work-tree` are denied, so a planted repo's `textconv`/`fsmonitor` can't run. |
| SQL | Statement allowlist (`SELECT`/`WITH`/`SHOW`/`EXPLAIN`/...) plus denial of write keywords and side-effecting functions (`INTO`, `FOR UPDATE`, `pg_terminate_backend`, `set_config`, `nextval`, `pg_notify`, `load_extension`, `writefile`, ...). sqlite3 must run with `-safe`. |
| MCP | The reviewer has no MCP tools. In an armed session, a tool passes silently only if its name has a read verb (`get`, `list`, `search`, ...) and no write verb anywhere. |

Known limits:
- side effects hidden in server-side functions (`SELECT my_fn_that_writes()`);
- behaviour driven by the target system's own configuration;
- the denylist and heuristic rows above can miss a writing option nobody has listed yet;
- tools that load project-local config, plugins or interpreters from the reviewed tree can run code the
  change planted. The guard closes the known cases: yarn, pnpm, uv and jj are not allowed (`yarnPath`,
  `packageManager`, `.venv/bin/python`); `kubectl --kubeconfig` is denied (exec credential plugins);
  `terraform show/graph/providers/state show` are denied (provider plugins); `go list` only takes
  query flags (no `-toolexec`/`-exec`/`-export`); git refuses planted git dirs. Others may exist;
- anything outside shell syntax;
- fails open if `python3` is missing.

It never *grants* permission: your normal permission settings still apply. Found a way past it? Please
report it privately (see [SECURITY.md](SECURITY.md)).

Set `ELENKHOS_GUARD_LOG=/path/trace.jsonl` to record every decision (tool, `agent_type`, `session_id`, decision, reason).

```
tests/run-guard-tests.sh    # table-driven guard tests + auto self-review gate tests (CI runs these)
```

## Evals

`evals/` holds `claude plugin eval` cases built on a seeded-defect fixture repo. Several of its bugs
are visible only from adjacent files: deploy replicas, a payments client docstring, an incident
write-up, and the API docs.

```
claude plugin eval . --scaffold --allow-tools Bash Agent SendMessage --judge-model sonnet
```

On Ubuntu, the eval sandbox needs bubblewrap's AppArmor profile (see the Claude Code sandboxing docs).
`--case` takes a single glob (the last flag wins); use `--tag` to select groups.

## License

MIT
