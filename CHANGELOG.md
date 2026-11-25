# Changelog

All notable changes to this project. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-11-25

### Added
- `/elenkhos` adversarial cross-examination review.
  - **You defend:** plan mode, AskUserQuestion rounds, and the plan file is the review.
  - **Self (`--self`):** an independent `elenkhos:reviewer` subagent cross-examines through file-backed rounds and SendMessage.
  - **Session review:** claims vs evidence, with live cross-examination brokered by the main session.
- Stack-agnostic discovery, the evidence doctrine, auto-selected depth tiers (quick/normal/deep), SHIP / DON'T SHIP verdicts, and a 3-loop re-review cap.
- Read-only guard hook: defense in depth against accidents and prompt-injected reviewers, not a sandbox.
  - A quote-aware pre-pass denies shell expansion, splits on newlines, strips comments, and denies unquoted globs for non-inert tools.
  - Binaries, options and subcommands are checked against allowlists, with denylists and heuristics where documented.
  - SQL statements are allowlisted, and planted git dirs are refused.
  - It denies in the reviewer and in any subagent of an armed session, and asks in the armed main session. Arming answers `elenkhos guard ARMED v<version>`.
- Opt-in auto self-review gate (`.claude/elenkhos-auto` / `ELENKHOS_AUTO=1`), on Stop and on `gh pr create`.
- `claude plugin eval` suite with seeded-defect and hidden-defect fixture repos.
