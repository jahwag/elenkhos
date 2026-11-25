# Security policy

elenkhos ships a **read-only guard** (`hooks/readonly-guard.py`). It is defense in depth against
accidents and against a reviewer misled by prompt injection in the code it reads. It is **not** a
sandbox: for a hard boundary, also run Claude Code's OS sandbox. A way to get a mutating command past
the guard is still a security issue, and we fix them.

## Reporting a vulnerability

Report it **privately** through GitHub:
[Report a vulnerability](https://github.com/jahwag/elenkhos/security/advisories/new)
(Security tab → "Report a vulnerability"). Please don't open a public issue for a bypass.

Include:
- the exact tool call (the Bash command, file path, or MCP tool name);
- the mode: reviewer subagent (expected *deny*) or armed session (expected *ask*);
- what it does when it runs.

A one-line `tests/guard-cases.tsv` entry that reproduces it is ideal.

## Scope

In scope:
- guard bypasses that execute programs, write files, or change remote state;
- the auto self-review gate failing open when it should block;
- the skill or agent instructions steering the reviewer into mutating actions.

Out of scope, and documented as known limits in the README:
- side effects inside server-side functions (`SELECT my_fn_that_writes()`);
- behaviour driven by the target system's own configuration;
- anything that requires an already-compromised machine.

## Supported versions

Only the latest release on `main` receives fixes.
