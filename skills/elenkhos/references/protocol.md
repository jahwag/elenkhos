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
- Blockers are asked one per call. Majors and below can share a call, up to 4.
- The options are the plausible defenses (e.g. "Fix: restore SKIP LOCKED", "Evidence: I'll show the lock elsewhere", "Accept risk (records dissent)"). Put your recommended option first. The free-text "Other" covers the rest.
- If the dialog is rejected or dismissed, switch to written mode for that round. Don't re-ask in the same form.

In **written mode** (no live human: the user said they're offline, AskUserQuestion is unavailable or
was rejected, or it's an eval or headless run), print the round as one line per question, point to
`review.md`, and stop. Never answer your own questions, and never conclude SHIP with open questions.

## Transport (mode 2 and session reviews)

Subagent results get truncated in delivery. So:
- Main creates the round dir (the review dir from setup) before spawning the reviewer: `mktemp -d "${TMPDIR:-/tmp}/elenkhos.XXXXXXXX"` (unpredictable name, mode 0700).
- The reviewer writes `round-<n>.md` there and returns only `ROUND <n> → <path>` plus a one-line summary.
- Main writes `answers-<n>.md` and sends a SendMessage pointing to it.
- The final `verdict.md` is handled the same way.
- Main deletes the dir when the review ends, unless the user asked to keep `review.md`.

## Verdict

```
VERDICT: SHIP | DON'T SHIP
Counts: <blocker>/<major>/<minor>/<nit> raised; <open/unresolved> remaining
Unresolved:
  F<n> [severity] <one line> | reviewer's strongest argument: …
Required changes:
  F<n> → <the change>
Merge preconditions (not verified in this review):
  P<n> <what must be true outside the diff> | check: <the exact command or query that confirms it>
```

## Merge preconditions

These are facts the change depends on that the review couldn't verify, usually because they live in
a system it can't reach, e.g. "the feature toggle is off in prod", "migration 0042 has run", or "the
secret exists in the vault". They are **not findings**: nothing is wrong with the work. But SHIP
holds only if they are true. List each one with the exact check that would confirm it, and repeat them
in the final report, so whoever merges can run the checks.

## Loop cap (terminal state)

Re-review runs at most **3** loops after fixes. If findings are still open after loop 3:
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
