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

## Read-only guard

`hooks/readonly-guard.py` is a deny-by-default allowlist over Bash, Write/Edit, and MCP calls. It is
**inert** except:
- **inside the `elenkhos:reviewer` subagent**: anything not provably read-only is *denied*, and the reviewer relays it to the main session;
- **in a session where a review is armed** (by `/elenkhos`, the Skill call, or `: elenkhos-guard-on`; disarmed by `: elenkhos-guard-off` or after 12h): anything not provably read-only becomes an *ask*.

It parses shell segments and re-checks the inner commands of `ssh`/`docker exec`/`kubectl exec`.
It only lets SQL through when it is provably read-only (`SELECT`/`WITH`/`EXPLAIN`, with no write
keywords, no `EXPLAIN ANALYZE` of writes, no `pg_terminate_backend`), and it refuses interpreters,
`eval` and command substitution. It never *grants* permission; your normal permission settings still
apply. It is a guard against accidents and overreach, not a sandbox.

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
