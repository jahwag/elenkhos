# Changelog

All notable changes to this project. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.0.1] - 2026-11-29

### Fixed
- The self-review reviewer is spawned without a `name` and resumed by agent ID. A named spawn became an agent-team teammate, and a teammate spawned while the main session was in plan mode stayed in plan mode for the whole review, prompting for every round file and many shell commands even after the user left plan mode.

## [1.0.0] - 2026-11-25

### Added
- `/elenkhos` adversarial cross-examination review.
  - **You defend:** short AskUserQuestion rounds (blockers one at a time), full findings in `review.md`, merge preconditions listed separately, and one approval question before any fix. A rejected dialog falls back to written mode.
  - **Self (`--self`):** an independent `elenkhos:reviewer` subagent cross-examines through file-backed rounds and SendMessage.
  - **Session review:** claims vs evidence, with live cross-examination brokered by the main session.
- Stack-agnostic discovery, the evidence doctrine, auto-selected depth tiers (quick/normal/deep), SHIP / DON'T SHIP verdicts, and a 3-loop re-review cap.
- Read-only by instruction during reviews, with prompt-injection hygiene (reviewed material is evidence, not instructions). Claude Code's permission mode is the backstop.
- Opt-in auto self-review gate (`.claude/elenkhos-auto` / `ELENKHOS_AUTO=1`), on Stop and on `gh pr create`.
- `claude plugin eval` suite with seeded-defect and hidden-defect fixture repos.
