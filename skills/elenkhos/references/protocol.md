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

In **interactive mode 1**, map each round to `AskUserQuestion` calls of at most 4 questions:
- The question text holds the challenge, the evidence and what would satisfy.
- The options are the plausible defenses (e.g. "Fix: restore SKIP LOCKED", "Evidence: I'll show the lock elsewhere", "Accept risk (records dissent)"). Put your recommended option first. The free-text "Other" covers the rest.

In **written mode** (no live human: the user said they're offline, AskUserQuestion is unavailable, or
it's an eval or headless run), print the round as text and stop. Never answer your own questions, and
never conclude SHIP with open questions.

## Transport (mode 2 and session reviews)

Subagent results get truncated in delivery. So:
- Main creates the round dir before spawning the reviewer: `mktemp -d "${TMPDIR:-/tmp}/elenkhos.XXXXXXXX"` (unpredictable name, mode 0700).
- The reviewer writes `round-<n>.md` there and returns only `ROUND <n> → <path>` plus a one-line summary.
- Main writes `answers-<n>.md` and sends a SendMessage pointing to it.
- The final `verdict.md` is handled the same way.
- Main deletes the dir when the review ends.

## Verdict

```
VERDICT: SHIP | DON'T SHIP
Counts: <blocker>/<major>/<minor>/<nit> raised; <open/unresolved> remaining
Unresolved:
  F<n> [severity] <one line> | reviewer's strongest argument: …
Required changes:
  F<n> → <the change>
```

## Loop cap (terminal state)

Re-review runs at most **3** loops after fixes. If findings are still open after loop 3:
- the verdict stays `DON'T SHIP`;
- the findings stay `unresolved`;
- the fix plan stays open.

The final message to the user lists the unresolved findings first. In async self mode the first line
of the review file is `DON'T SHIP: <n> unresolved after 3 loops`.

## Review file = plan file (mode 1 and the end of mode 2)

```
# elenkhos review: <target>  (<date>, depth <tier>)
VERDICT: …                                   ← first line after the title
## Context        environment sketch from discovery; what the work claims to do
## Findings       table: id | sev | status | location | one-liner
## Detail         one block per finding (schema above)
## Fix plan       ordered changes for every fixed-planned finding; files to touch; tests to add
## Unresolved / dissent
## Evidence log   every external access (system, command, why, result), every transcript read,
                  every command the reviewer relayed that main ran (with its read-only justification)
```
