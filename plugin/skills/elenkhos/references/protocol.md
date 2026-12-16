# Protocol: findings, rounds, verdict, review file

## Finding

```
F<n>  [blocker|major|minor|nit]  <category>  <path:line>
  claim:      what the work asserts or implies here
  evidence:   what you observed/read (commands, file:line, log lines), strongest first
  challenge:  the concrete failure scenario, and your position
  satisfy:    the evidence or change that would resolve it
  defense:    the defender's answer(s), verbatim-ish
  status:     open | fixed-planned | refuted | accepted-risk | unresolved
  resolution: what settled it (evidence) or why it stays unresolved
```

Status meanings:
- `refuted`: the defender's evidence showed the finding was wrong. You verified it.
- `fixed-planned`: there is an agreed fix.
- `accepted-risk`: a minor or nit the human explicitly accepts, with an owner.
- `unresolved`: the defender refused without evidence, or the question remains open. Blocks SHIP if blocker or major.

## Round (reviewer → defender)

```
ROUND <n>  (<k> questions; findings so far: <b> blocker, <m> major, <mi> minor, <ni> nit)
Q<i> [F<n>] [severity] [defender|human]
  Challenge: …
  Evidence so far: …
  What would satisfy me: …
```

Draft the findings first, then write the round **once**. Compute the header counts from the final
findings list, and never publish self-corrections ("correction: actually 6 blockers"). A sloppy
round costs the reviewer credibility.

- `defender`: facts or rationale the author of the work can answer with evidence.
- `human`: intent, priority, business tradeoff, or an accepted-risk call. Only the human may answer these.

Each question also carries a **one-line form** (at most ~25 words): `[F<n> <severity>] <the challenge>`.
That line is what goes into a dialog. Everything else stays in `review.md`.

In **interactive mode 1**, map each round to `AskUserQuestion` calls:
- The question text is the one-line form plus `Details: review.md → F<n>`.
- At most **3 questions per round** (doctrine §6). Blockers are asked one per call; majors can share a call. Nits never go in a dialog.
- The options are the plausible defenses (e.g. "Fix: restore SKIP LOCKED", "Evidence: I'll show the lock elsewhere", "Accept risk (records dissent)"). Put your recommended option first. The free-text "Other" covers the rest.
- If the dialog is rejected or dismissed, switch to written mode for that round. Don't re-ask in the same form.

In **written mode** (no live human: the user said they're offline, AskUserQuestion is unavailable or
was rejected, or it's an eval or headless run), print the round as one line per question, point to
`review.md`, and stop. Never answer your own questions, and never conclude SHIP with open questions.

Whatever the question cap holds back, every finding is still listed in the round (one line each), so
a reader of the round alone sees the full set.

## Transport (mode 2 and session reviews)

Subagent results get truncated in delivery. So:
- Main creates the round dir (the review dir from setup) before spawning the reviewer: `mktemp -d "${TMPDIR:-/tmp}/elenkhos.XXXXXXXX"` (unpredictable name, mode 0700).
- The reviewer writes `round-<n>.md` there and returns only `ROUND <n> → <path>` plus a one-line summary.
- Main writes `answers-<n>.md` and sends a SendMessage pointing to it.
- The final `verdict.md` is handled the same way.
- **The target is frozen for a round.** Answers answer; they never carry a new revision ("spec rev 2",
  "two more updates", "fixes pushed"). Any change to the target goes out as its own
  `RE-REVIEW <loop> → <ref>` message, after the current round is answered.
- Main deletes the dir when the review ends, unless the user asked to keep `review.md`.

**Plan mode** (Claude Code plan mode is on in the main session): nothing is written to disk.
- Main creates no review dir. The brief says `round dir: NONE (plan mode: return rounds inline)`.
- The reviewer returns each round and the verdict **inline** as its final message, compact: one line per question, then the findings.
- Main answers inline via SendMessage (`ANSWERS <n>` followed by the answers).
- Main never writes rounds into the plan file. When the review ends it writes or replaces one `## elenkhos review` section in the plan file: the verdict, the counts, and the human decisions.

## Pre-verdict checklist

Before any verdict, record the checklist for the target's rubric (doctrine §3a) in the verdict:
each required item `done` (with the command or file), or `n/a` (the target type rules it out). A
failed or denied attempt is never `n/a`.

## Verdict

```
VERDICT: SHIP | FIX THEN RE-REVIEW | DON'T SHIP | BLOCKED
Checklist: <item: done|n/a, ...>
Scope: <smallest change? reviewable? one line each>
Counts: <blocker>/<major>/<minor>/<nit> raised; <open/unresolved> remaining
Unresolved:
  F<n> [severity] <one line> | reviewer's strongest argument: …
Required changes:
  F<n> → <the change>
Merge preconditions (not verified in this review):
  P<n> <what must be true outside the diff> | why unchecked: <reason> | check: <the exact command or query>
Missing (BLOCKED only):
  <checklist item that could not be obtained> | <what failed>
```

**SHIP** means the work *as it stands* ships: no `open`, `unresolved` or `fixed-planned` blocker or
major, and no required change left. If anything still has to change first, plans and prose included,
the verdict is **FIX THEN RE-REVIEW**. It lists the required changes; the defender applies them and
sends `RE-REVIEW`, and the next verdict judges the changed target. Never write "SHIP, with these
changes", "SHIP as amended" or "SHIP once F3 is in": that is FIX THEN RE-REVIEW. A plan's verdict
covers the plan only; the code built from it gets its own review before a PR is opened.

**BLOCKED** replaces SHIP / DON'T SHIP when any required checklist item could not be obtained:
a denied tool, an error, a missing tool, a test run that couldn't happen. List each missing item.
BLOCKED is never SHIP, and it isn't a judgement of the work; it says the review is incomplete.

## Merge preconditions

These are facts the change depends on that **cannot be checked from the review environment**,
e.g. "the feature toggle is off in prod" (no prod access), "migration 0042 has run" (a future
deploy), or "the secret exists in the vault" (no vault access). They are **not findings**: nothing
is wrong with the work. But SHIP holds only if they are true.
- Each one states **why** it couldn't be checked. "Not checked" is not a reason.
- Anything checkable at review time is checked, never deferred: lockfiles and dependency pins, in-repo consumers and callers, CI status, configs in the repo. If the check fails, it becomes a finding.
- List each one with the exact check that would confirm it, and repeat them in the final report, so whoever merges can run the checks.

## Re-review

After **any** applied fix, including edits to prose, tickets or PR text, re-review before reporting
done: `RE-REVIEW <loop> → <ref>` to the resumed reviewer in mode 2, a fresh pass in mode 1.
Re-review re-runs the checks the rubric requires, not just a re-read; for code with a test suite,
that means the tests. The reviewer stays write-free, so it puts the exact test command into the round
as a `defender` request; the defender runs it and returns the output, and the reviewer checks each fix
against it. If the target has tests that can't run here (plan mode, missing toolchain), the outcome is
BLOCKED. If there are no applicable tests (prose, an estimate, a plan, a repo without a suite), the
test item is `n/a` and recorded as such; the rubric's other checks still run.

## Loop cap (terminal state)

Re-review runs at most **3** loops after fixes. If findings are still open, or the verdict is still
FIX THEN RE-REVIEW, after loop 3:
- the verdict stays `DON'T SHIP`;
- the findings stay `unresolved`;
- the fix plan stays open.

The final message to the user lists the unresolved findings first. In async self mode the first line
of the review file is `DON'T SHIP: <n> unresolved after 3 loops`.

## Review file (`<review dir>/review.md`, both modes)

```
# elenkhos review: <target>  (<date>, depth <tier>)
VERDICT: …                                   ← first line after the title
## Context        environment sketch from discovery; what the work claims to do
## Merge preconditions   P<n> with the check that confirms each one
## Findings       table: id | sev | status | location | one-liner
## Detail         one block per finding (schema above)
## Fix plan       ordered changes for every fixed-planned finding; files to touch; tests to add
## Unresolved / dissent
## Evidence log   every external access (system, command, why, result), every transcript read,
                  every command the reviewer relayed that main ran (with its read-only justification)
```
