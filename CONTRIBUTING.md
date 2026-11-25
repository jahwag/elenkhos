# Contributing to elenkhos

Thanks for helping make the reviewer tougher. **Guard bypasses are security issues:** report them
privately (see [SECURITY.md](SECURITY.md)), not as public issues or PRs.

## Layout

| Path | What |
|---|---|
| `skills/elenkhos/SKILL.md` | entry point: arguments, modes, protocol |
| `skills/elenkhos/references/` | doctrine, discovery, protocol, sessions (loaded on demand) |
| `agents/reviewer.md` | the `elenkhos:reviewer` subagent for self and session review |
| `hooks/readonly-guard.py` | deny-by-default read-only guard (stdlib-only Python) |
| `hooks/auto-self-review.py` | opt-in Stop / `gh pr create` gate |
| `tests/` | table-driven guard tests, gate tests, platform observations |
| `evals/` | `claude plugin eval` cases built on seeded-defect fixture repos |

## Before you open a PR

```bash
tests/run-guard-tests.sh          # must pass; CI runs it on Python 3.10-3.13
ruff check hooks tests            # lint
shellcheck evals/_fixture/*.sh evals/*/fixture.sh tests/*.sh
uvx zizmor .                      # workflow + dependabot security audit (CI runs it too)
tests/check-versions.sh           # plugin.json, marketplace.json, CHANGELOG agree
claude plugin validate .
```

### Changing the guard

- **Every change comes with test rows** in `tests/guard-cases.tsv` (`allow`/`block`, tool, input).
  - New bypass: add the `block` row first and watch it fail.
  - Loosening a rule: add the `allow` row *and* `block` rows for the dangerous neighbours.
- Keep it **deny-by-default**: new tools get a flag *allowlist* (`parse_flags`), not a list of bad flags.
- Stdlib only, Python 3.10+. Hooks run on every tool call, so keep them fast.

### Changing the skill, agent or references

These are prompts, so test them like code:
- run the relevant eval cases before and after, and include the scores in the PR;
- if you add a behaviour, add or extend a grader that would fail without it.

```bash
claude plugin eval . --scaffold --allow-tools Bash Agent SendMessage --judge-model sonnet --tag mode1 --runs 3
```

Evals cost API usage. On Ubuntu they need bubblewrap's AppArmor profile (see the README).

## Commits and releases

- Conventional commits (`feat:`, `fix(guard):`, `docs:` ...).
- User-visible changes go in `CHANGELOG.md` under *Unreleased*.
- Releases bump `version` in `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`
  together, then tag with `claude plugin tag`.

## Publishing checklist (maintainers)

1. CI green on `main`; `claude plugin validate --profile directory .` reports nothing.
2. Repo public, then **immediately** enable private vulnerability reporting
   (`gh api -X PUT repos/jahwag/elenkhos/private-vulnerability-reporting`) and verify that
   `gh api repos/jahwag/elenkhos/private-vulnerability-reporting` returns `"enabled": true`.
   SECURITY.md and the issue template point reporters there.
3. Enable secret scanning, push protection and Dependabot alerts.
4. Protect `main`: pull requests required, required checks = the `tests` workflow jobs.
5. Tag the release with `claude plugin tag`.
