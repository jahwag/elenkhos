# elenkhos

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

Requires `python3` on `PATH` (for the guard hook).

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

## Read-only guard

`hooks/readonly-guard.py` gates Bash, Write/Edit and MCP calls. It is **inert** except:
- **inside the `elenkhos:reviewer` subagent**: anything not provably read-only is *denied*, and the reviewer relays it to the main session;
- **in a session where a review is armed** (by `/elenkhos`, the Skill call, or `: elenkhos-guard-on`; disarmed by `: elenkhos-guard-off` or after 12h): anything not provably read-only becomes an *ask*.

What "provably read-only" means, level by level:

| Level | Policy |
|---|---|
| Binaries | Allowlist. Unknown commands are blocked. Path-qualified executables must be in system bin dirs. |
| Flags | Tools that *can* write or execute (curl, wget, ssh, sed, awk, git, gh, docker, DB clients, sort, tar, ...) **allowlist their options**, so an unknown flag is blocked. A few tools whose only writing option is well known have it enumerated (`tree -o`, `file -C`, `rg --pre`, `yq -i`, ...). "Inert" utilities (cat, grep, jq, ...) have no option that writes or executes. |
| Composition | Every `;`/`&&`/`|` segment is checked. The inner commands of `ssh`, `docker exec`, `kubectl exec` and `xargs` are checked recursively. Substitution, `eval`, interpreters and heredocs are blocked. |
| Environment | `VAR=x` prefixes are allowlisted (`TZ`, `LANG`, `PG*`, `PAGER=cat`, ...), which blocks `GIT_EXTERNAL_DIFF`, `LD_PRELOAD`, `PATH` and similar. |
| Files | Redirections, `tee` and `curl -o` may write only to `/dev/null` or the review's temp dir. Config-reading tools (git, kubectl, docker, terraform, npm, ...) may not reference temp dirs, so a planted config can't execute code. |
| SQL | Statement allowlist (`SELECT`/`WITH`/`SHOW`/`EXPLAIN`/...) plus denial of write keywords and side-effecting functions (`INTO`, `FOR UPDATE`, `pg_terminate_backend`, `set_config`, `nextval`, `pg_notify`, ...). |
| MCP | The reviewer has no MCP tools. In an armed session, only read-verb tools (`get_*`, `list_*`, `search_*`, ...) pass silently. |

Known limits:
- side effects hidden in server-side functions (`SELECT my_fn_that_writes()`);
- behaviour driven by the target system's own config;
- anything outside shell syntax.

It never *grants* permission: your normal permission settings still apply. It is a guard against accidents and overreach, **not a sandbox**.

Set `ELENKHOS_GUARD_LOG=/path/trace.jsonl` to record every decision (tool, `agent_type`, decision, reason).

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
