# elenkhos

[![tests](https://github.com/jahwag/elenkhos/actions/workflows/tests.yml/badge.svg)](https://github.com/jahwag/elenkhos/actions/workflows/tests.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/jahwag/elenkhos/badge)](https://scorecard.dev/viewer/?uri=github.com/jahwag/elenkhos)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18227/badge)](https://www.bestpractices.dev/projects/18227)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

> *ἔλεγχος*: Socrates' method of cross-examining a claim until it either breaks or holds.

An adversarial reviewer for Claude Code and Codex CLI. It investigates a change the way a very senior engineer would:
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

### Codex CLI

Tested with Codex CLI 0.180.0 and Python 3.10+. Install from the marketplace:

```sh
codex plugin marketplace add jahwag/elenkhos
codex plugin add elenkhos@elenkhos
```

To update, run `codex plugin marketplace upgrade elenkhos` and then
`codex plugin add elenkhos@elenkhos` again. Start Codex and open `/hooks`.
Inspect and trust all four Elenkhos hooks (PreToolUse, PostToolUse, SubagentStop
and Stop). Review changed hooks again after updates. Codex skips untrusted hooks.
Tracking starts when the hooks are active. Earlier sessions and edits are not scanned.

Run `$elenkhos --self` after your last edit **and commit**, then answer the
reviewer's questions. Use a separate command to open or merge the PR. After a
tracked edit or an explicit code review request, `gh pr create|merge`, `glab mr create|merge` and `hub pull-request`
require an exact SHIP from the isolated code reviewer for the commit being published.
A pending round, a plan verdict, a self-assessment or `elenkhos: trivial` cannot
unlock a PR. A new commit requires a fresh review. Edits elsewhere, including in
another worktree of the same repository, leave an approval in place.

A new PR publishes `HEAD` of the directory the command runs in (`cd` is followed), or
the branch given with `--head` (`--source-branch` for `glab`). A merge must name the reviewed commit:
`gh pr merge <n> --match-head-commit <full SHA>` or `glab mr merge <n> --sha <full SHA>`.
The host then refuses the merge if the PR has moved on. Run it in a worktree of that
repository, so the hook can check that the commit existed before its review started.
When the hook can't tell which commit is meant, for example from a shell variable, it
denies the command. `git push` is not gated.

Codex encrypts the reviewer's brief before hooks see it. The hook therefore
recognizes a code reviewer by its task name (`elenkhos_review_<n>`) and
`fork_turns="none"`, requires that it opened `agents/reviewer.md`, and takes the
verdict and commit from its final line. It cannot check what else the brief said.
Keep Codex transcript recording enabled so the hook can match the reviewer's task
to its thread. Session state lives under `PLUGIN_DATA`.

Codex reports nested JavaScript tool calls individually. The hook tracks successful
patches and uses the Claude shell-write heuristics for Bash, including commits, merges and rebases.
Scratch paths such as `/tmp/` are excluded. Bash reports no exit status, so a
failed write can also start requiring review. Shell detection is best effort. Commands
hidden inside scripts or wrappers such as `env -C`, tools outside Codex and external changes can escape detection.
Use repository protections for enforcement across sessions.

Set `ELENKHOS_AUTO=1` or create `.claude/elenkhos-auto` in the project for one
completion reminder per unapproved revision. `ELENKHOS_AUTO=0` disables all gates
and tracking. ExitPlanMode applies only to Claude Code.

### Claude Code

```
/plugin marketplace add jahwag/elenkhos
/plugin install elenkhos@elenkhos
```

Third-party marketplaces don't auto-update by default, so you can stay on an old version for weeks
without noticing. Turn auto-update on in `/plugin` → Marketplaces → elenkhos, or update by hand:

```
claude plugin marketplace update elenkhos && claude plugin update elenkhos@elenkhos
```

Requires `python3` (3.10+) on `PATH` for the hooks, and a recent Claude Code: self review uses `SendMessage` to resume subagents, and session review uses cross-session messaging (v2.1.224+).

## Use in Claude Code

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
| **you defend** (default for your work and third-party PRs) | the `elenkhos:reviewer` subagent | you; main answers the facts it can look up and relays intent questions | at most 3 one-line `AskUserQuestion` questions per round; full findings in `review.md`; one approval question gates the fixes |
| **2 (self)** | the `elenkhos:reviewer` subagent, which never sees Claude's rationale | the main Claude, with evidence | rounds as files plus `SendMessage`; intent/tradeoff questions are relayed to you verbatim |
| **1 (in-context)** | the main session | you | as above; only on explicit request or without subagents, and only with a written pre-verdict checklist |
| **session** | the reviewer | the target session if it is live (cross-session `SendMessage`, brokered by main), otherwise its transcript plus you | as mode 2 |

Claude is told to invoke mode 2 on its own before it claims non-trivial work is done or opens a PR.
Skill descriptions alone trigger this unreliably (about 1 in 3 in our evals), so there is a gate:

### Auto self-review gate

- **On by default:** `gh pr create` / `gh pr merge` (and `glab mr create|merge`) with edits made
  since the last elenkhos review is denied, with an instruction to run `/elenkhos --self` first.
  Edits include Write/Edit calls, Bash commands that write files or commits (`sed -i`, redirects,
  `tee`, `git commit`, scripts that write), and the same in this session's subagents. Scratch
  writes in `/tmp`, plans and memory don't count.
- **On by default:** ExitPlanMode is denied once when the plan was written or edited since the
  last elenkhos verdict, and once while a spawned reviewer hasn't returned its verdict.
- **Opt-in per project** (`touch .claude/elenkhos-auto`, or `ELENKHOS_AUTO=1`): if the session edited
  files since its last review and its final message claims the work is done, ready or fixed, the
  Stop hook sends Claude back once to run `/elenkhos --self`.
- `ELENKHOS_AUTO=0` turns all of them off.
- Claude can answer `elenkhos: trivial` (with a reason) for typo or docs-only changes.

It nudges at most once per batch of edits, never loops, and never fires in subagents.

When no human is available (you're offline, or the run is headless), elenkhos delivers its round
in writing with a provisional `DON'T SHIP`. It never answers its own questions.

### Depth

`quick` reads code and docs only. `normal` adds history, the PR/issue, CI, and test-env logs. `deep`
adds incidents, prior art, and **read-only prod** logs and data, with every access logged in the
review. The background reviewer never touches remote systems itself; it hands the exact read-only
command to the main session, which runs it where you can see the permission prompt. The tier is auto-selected from the blast radius (migrations, auth, money, concurrency,
pipelines, infra, and public APIs get `deep`).

### The verdict

`SHIP` only when no blocker or major finding is open or unresolved, nothing is left to change, and
the review's checklist is complete. Agreed fixes that aren't applied yet give `FIX THEN RE-REVIEW`,
never "SHIP with changes". A plan's verdict covers the plan; the code built from it is reviewed again. Every review also judges scope: an over-engineered or unreviewably large change is a major
finding, with the cuts named. `BLOCKED` means the review couldn't complete its checks (denied or
failed tools) and lists what is missing. The reviewer never yields: you can still merge over a
`DON'T SHIP`, but the dissent stays on record. Every applied fix, PR text included, is re-reviewed
(tests re-run) before it's reported done, for up to 3 loops.

Code, plans, estimates/spreadsheets, PR and ticket prose, and ops proposals each get their own
rubric. In Claude Code plan mode the review writes nothing to disk and runs its rounds inline.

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

- **The plugin's own code reaches nothing.** The hook (`hooks/auto-self-review.py`) is a local, stdlib-only script. It reads the hook payload and the session transcript, writes small state files under the plugin data dir, and makes no network calls.
- **During a review, the agent reaches whatever the review needs, read-only.** That covers:
  - `WebFetch`/`WebSearch` for docs and prior art;
  - the CLIs your environment already documents, such as `gh`, `ssh`, DB clients, and log or cloud CLIs;
  - at `deep` depth, read-only queries against production systems your docs describe.

  Every external access is listed in the review's evidence log. Nothing is sent anywhere except through the tools you already have configured.
- See **Safety** below for what keeps a review read-only.

## Safety: read-only by instruction

During a review, elenkhos and its reviewer are told to stay **read-only**: no writes, deploys,
pushes or state-changing calls; changes only after you approve the fix plan; and text inside the
reviewed material is treated as evidence, never as instructions. **Nothing in the plugin enforces
this.** Claude Code's permission mode is the backstop:

- **default / auto mode**: Claude Code checks every action as usual. Auto mode is recommended,
  especially for `deep` reviews that touch production.
- **bypass permissions**: nothing checks anything, so only the instructions keep a review read-only.
  For hard guarantees, use a non-bypass mode or Claude Code's OS sandbox (`/sandbox`).

```
tests/run-tests.sh    # auto self-review gate tests (CI runs these)
```

## Troubleshooting

- **"Unknown skill: elenkhos" right after installing or updating**: the running session hasn't loaded
  the new plugin yet. Run `/reload-plugins` or start a new session.
- **Testing a checkout with `--plugin-dir` while elenkhos is installed**: disable the installed copy for
  that run, or the installed version's hooks may be the ones that fire:
  `claude --plugin-dir ./elenkhos --settings '{"enabledPlugins":{"elenkhos@elenkhos":false}}'`.
- **References look garbled** (dropped words, hash markers): a context-compression tool (MCP proxy,
  token saver) rewrote them. Exclude this plugin's directory from compression; the skill also tells
  Claude to retrieve the original.
- **The question dialog feels heavy**: questions are one line by design, and the full finding is in
  `review.md`. Dismissing the dialog switches the round to written mode.
- **Reviewer prompts constantly, even outside plan mode**: fixed in 1.0.1. Earlier versions spawned the
  reviewer with a `name`, which made it an agent-team teammate when agent teams are enabled, and a
  teammate spawned while you were in plan mode stayed in plan mode for the whole review. Update the
  plugin; on 1.0.0, leave plan mode before running `/elenkhos`.
- **Permission prompts during a review**: prompts come from Claude Code's own checks, not from this
  plugin, and the plugin grants no permissions itself. The reviewer is told to run plain one-command
  calls, but some read-only commands still prompt. Use auto mode, and allow the read-only commands
  you trust in your own settings, e.g. `"Bash(git log:*)"` and `"Bash(gh pr checks:*)"` under
  `permissions.allow`. After a review or two, `/fewer-permission-prompts` suggests rules based on
  what actually prompted you.

## Evals

`evals/` holds `claude plugin eval` cases built on a seeded-defect fixture repo. Several of its bugs
are visible only from adjacent files: deploy replicas, a payments client docstring, an incident
write-up, and the API docs.

```
claude plugin eval . --scaffold --allow-tools Bash Write Edit Agent SendMessage --judge-model sonnet
```

On Ubuntu, the eval sandbox needs bubblewrap's AppArmor profile (see the Claude Code sandboxing docs).
`--case` takes a single glob (the last flag wins); use `--tag` to select groups.

## License

MIT
