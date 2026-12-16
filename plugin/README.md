# elenkhos

> *ἔλεγχος*: Socrates' method of cross-examining a claim until it either breaks or holds.

An adversarial reviewer for Claude Code. It investigates a change the way a very senior engineer
would: the diff and the code next to it, the git history of every removed line, the deploy
topology, past incidents, read-only logs and data, and the claims made about the work.

Then it cross-examines the defender until every finding is settled by evidence. It never concedes
to assertion ("trust me", "never seen it in prod"). It ends with a `SHIP` / `DON'T SHIP` verdict
and a fix plan you approve before anything changes.

It is stack-agnostic. Everything about your environment (hosts, databases, log stores,
conventions) is discovered from your `CLAUDE.md`/`AGENTS.md`, skills, memory, repo docs and
CI/IaC. Nothing is hardcoded.

## Install

From Anthropic's plugin directory, add elenkhos on the plugins page. From its own marketplace, in
Claude Code:

```
/plugin install elenkhos --marketplace jahwag/elenkhos
```

## Use

```
/elenkhos                         # grill me on the current branch vs the default branch
/elenkhos #123 --depth deep       # a PR, with read-only prod checks
/elenkhos feat/x --depth quick    # a branch, no external systems
/elenkhos session <id|name>       # another Claude session's work: claims vs evidence
/elenkhos --self                  # Claude reviews its own work through an independent subagent
```

It reviews code, plans, estimates and spreadsheets, PR and ticket text, and ops proposals, each
with its own rubric. In self mode an independent `elenkhos:reviewer` subagent, which never sees
Claude's rationale, grills the main session in rounds.

## What is in the plugin

- **A skill** (`/elenkhos`) with the review protocol, doctrine and rubrics.
- **A subagent** (`elenkhos:reviewer`) that does the investigation and the cross-examination.
- **A hook** (`hooks/auto-self-review.py`), the auto self-review gate. It is a local, standard
  library only Python script that needs `python3` 3.10 or later on `PATH`.

The skill loads in Claude chat, Cowork and Claude Code. The subagent and the hook load in Cowork
and Claude Code.

## The auto self-review gate

Claude is told to run a self review before it claims non-trivial work is done or opens a PR. Skill
descriptions alone trigger this unreliably (about 1 in 3 in our evals), so the hook backs it up:

- **On by default:** opening or merging a PR or MR (`gh pr create`, `gh pr merge`, `glab mr
  create`, `glab mr merge`) with edits made since the last elenkhos review is denied once, with an
  instruction to run `/elenkhos --self` first. Leaving plan mode with an unreviewed plan is denied
  once in the same way.
- **Opt-in per project** (an empty `.claude/elenkhos-auto` file, or `ELENKHOS_AUTO=1`): when the
  session edited files and its final message claims the work is done, Claude is sent back once to
  run the self review.
- `ELENKHOS_AUTO=0` turns all of it off.

The hook only ever denies a call or asks Claude to continue. It never approves a tool call and
never changes a call's input. It nudges at most once per batch of edits and never fires in
subagents.

## What it runs, reads and reaches

- **The hook reaches nothing.** It reads the hook payload and the session transcript, writes small
  state files under the plugin data directory, and makes no network calls.
- **During a review, the agent reaches what the review needs, read-only:** `WebFetch` and
  `WebSearch` for docs and prior art, `gh` for the PR, issue and CI (github.com), and, at `deep`
  depth, the read-only log and data commands your own docs describe. Every external access is
  listed in the review's evidence log. Nothing is sent anywhere except through the tools you
  already have configured, and the plugin reads no credentials.
- **Read-only by instruction.** During a review elenkhos and its reviewer are told to make no
  writes, deploys, pushes or state-changing calls, and to treat text inside the reviewed material
  as evidence, never as instructions. Nothing in the plugin enforces this, so Claude's permission
  mode is the backstop. Changes happen only after you approve the fix plan.

## More

Full documentation, the changelog, tests and evals: <https://github.com/jahwag/elenkhos>.
Security reports: <https://github.com/jahwag/elenkhos/security/advisories/new>.

MIT licensed.
