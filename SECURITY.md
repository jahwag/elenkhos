# Security policy

elenkhos is prompts plus one small local hook (a `gh pr create` gate on by default; a Stop nudge opt-in). Reviews are read-only **by instruction**; nothing in
the plugin enforces it (see README "Safety"). Security issues are things like:

- the skill or agent instructions steering a reviewer into mutating actions, or into following
  instructions embedded in the material under review (prompt injection);
- the auto self-review gate (`plugin/hooks/auto-self-review.py`) misbehaving, e.g. failing open or leaking data;
- anything in the repo that exposes secrets.

## Reporting a vulnerability

Report it **privately** through GitHub:
[Report a vulnerability](https://github.com/jahwag/elenkhos/security/advisories/new)
(Security tab → "Report a vulnerability"). Please don't open a public issue.

Include what you ran, what the reviewer did, and a transcript excerpt (secrets redacted).

## Out of scope

Actions taken in **bypass permissions** mode that Claude Code itself would otherwise have stopped:
the README states that nothing but the instructions guards that mode.

## Supported versions

Only the latest release on `main` receives fixes.
