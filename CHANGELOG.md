# Changelog

All notable changes to this project. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-11-24

### Added
- `/elenkhos` adversarial cross-examination review.
  - **You defend:** plan mode, AskUserQuestion rounds, and the plan file is the review.
  - **Self (`--self`):** an independent `elenkhos:reviewer` subagent cross-examines through file-backed rounds and SendMessage.
  - **Session review:** claims vs evidence, with live cross-examination brokered by the main session.
- Stack-agnostic discovery, the evidence doctrine, auto-selected depth tiers (quick/normal/deep), SHIP / DON'T SHIP verdicts, and a 3-loop re-review cap.
- Read-only guard hook, deny-by-default at the level of binaries, flags, environment, files, SQL and MCP. It denies in the reviewer and asks in an armed session.
- Opt-in auto self-review gate (`.claude/elenkhos-auto` / `ELENKHOS_AUTO=1`), on Stop and on `gh pr create`.
- `claude plugin eval` suite with seeded-defect and hidden-defect fixture repos.
