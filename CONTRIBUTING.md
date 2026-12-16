# Contributing to elenkhos

Thanks for helping make the reviewer tougher. Security issues go through private reporting (see
[SECURITY.md](SECURITY.md)), not public issues or PRs.

## Layout

| Path | What |
|---|---|
| `plugin/skills/elenkhos/SKILL.md` | entry point: arguments, modes, protocol |
| `plugin/skills/elenkhos/references/` | doctrine, discovery, protocol, sessions (loaded on demand) |
| `plugin/agents/reviewer.md` | the `elenkhos:reviewer` subagent for self and session review |
| `plugin/hooks/auto-self-review.py` | `gh pr create` gate (default on) and opt-in Stop gate |
| `tests/` | auto self-review gate tests, plus Hypothesis and Atheris fuzz tests (`fuzz_*.py`) |
| `plugin/README.md` | the plugin's own README, shown as its listing in Anthropic's plugin directory |
| `evals/` | `claude plugin eval` cases built on seeded-defect fixture repos (kept outside `plugin/` so they don't ship) |

## Before you open a PR

```bash
tests/run-tests.sh                # must pass; CI runs it on Python 3.10-3.13
pip install --require-hashes -r tests/requirements-fuzz.txt   # fuzz deps (lock: tests/requirements-fuzz.in)
python3 tests/fuzz_auto_self_review.py                         # Hypothesis properties (CI runs both)
python3 tests/fuzz_atheris.py -atheris_runs=150000             # Atheris: Linux x86_64, Python 3.12+ only
ruff check plugin/hooks tests            # lint
shellcheck evals/_fixture/*.sh evals/*/fixture.sh tests/*.sh
uvx zizmor .                      # workflow + dependabot security audit (CI runs it too)
tests/check-versions.sh           # plugin.json, marketplace.json, CHANGELOG agree
claude plugin validate . && claude plugin validate --strict plugin
```

### Changing the skill, agent or references

These are prompts, so test them like code:
- run the relevant eval cases before and after, and include the scores in the PR;
- if you add a behaviour, add or extend a grader that would fail without it.

```bash
ln -sfn ../evals plugin/evals   # once per checkout; the link is gitignored
claude plugin eval plugin --scaffold --allow-tools Bash Write Edit Agent SendMessage --judge-model sonnet --tag mode2 --runs 3
```

Evals cost API usage. On Ubuntu they need bubblewrap's AppArmor profile (see the README).

## Commits and releases

- Conventional commits (`feat:`, `fix(skill):`, `docs:` ...).
- User-visible changes go in `CHANGELOG.md` under *Unreleased*.
- Releases bump `version` in `plugin/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`
  together, then tag with `claude plugin tag` (run it in `plugin/`).

## Publishing checklist (maintainers)

1. CI green on `main`; `claude plugin validate --profile directory plugin` reports nothing.
2. Repo public, then **immediately** enable private vulnerability reporting
   (`gh api -X PUT repos/jahwag/elenkhos/private-vulnerability-reporting`) and verify that
   `gh api repos/jahwag/elenkhos/private-vulnerability-reporting` returns `"enabled": true`.
   SECURITY.md and the issue template point reporters there.
3. Enable secret scanning, push protection and Dependabot alerts.
4. Protect `main`: pull requests required, required checks = the `tests` workflow jobs.
5. Tag the release with `claude plugin tag`.
6. Anthropic's plugin directory tracks `main` and the `plugin/` folder, and scans each new commit.
   Keep `plugin/` to Markdown, JSON, images and the hook script: anything else is refused there.
