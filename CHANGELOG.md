# Changelog

All notable changes to this project. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.1.0] - 2026-12-04

Changes driven by an audit of 21 real-world runs.

### Changed
- **The `gh pr create` gate is on by default.** A PR with edits made since the last elenkhos review is denied until `/elenkhos --self` runs. The Stop nudge stays opt-in. `ELENKHOS_AUTO=0` turns both off. The skill description also says to run before `gh pr create`.
- **Reviews run through the reviewer subagent by default**, including your own work and third-party PRs. In-context review (mode 1) runs only on explicit request or without subagents, and it needs a written pre-verdict checklist.
- **Every review judges scope and size.** It asks whether this is the smallest change and whether a human can review it. Over-engineering and unreviewably large changes are majors. They need named cuts and a size target, and every requirement must still hold after the cuts.
- **Rubrics per target type:** code, plans, estimates/spreadsheets, PR/ticket prose, and ops proposals. Estimate reviews check assumptions and arithmetic and never demand real measurements. Prose reviews flag text that restates the diff and respect project style rules.
- **Evidence bar for blockers and majors:** each needs a reproduction or a cited failure path. Without one it is raised as a question that still blocks until it is evidenced, refuted or accepted.
- **Merge preconditions only for facts that can't be checked at review time**, each with the reason. Anything checkable (lockfiles, in-repo consumers, CI) is checked now.
- **Fewer dialogs:** at most 3 questions to you per round, and nits stay in the file. Every finding is still listed. The approval gate is skipped when you already said to fix.
- **Re-review is required after every applied fix**, prose and PR text included. It re-runs the tests through the defender, not just a re-read.

### Added
- **`BLOCKED` verdict:** issued when a required checklist item couldn't be obtained (denied or failed tools). The verdict lists the missing items and never ships.
- **Plan mode support:** with plan mode on, the review writes nothing to disk and exchanges rounds inline. It writes one `## elenkhos review` section into the plan at the end.
- **New eval cases:** overbuilt-correct, checkable-precondition, mode1-contract-break, pr-description, estimate, blocked-on-missing-tools and fix-then-rereview. Existing cases also get graders for the question cap and the evidence bar.
- **README troubleshooting** for "Unknown skill" right after an install.

### Fixed
- In plan mode the review is instructed to keep rounds inline instead of writing them into the plan file, where they overwrote each other. Plan-mode transport has no eval yet: `claude plugin eval` can't set a permission mode.
- A review that couldn't complete its required checks is instructed to return `BLOCKED` instead of SHIP. Previously a review whose tools mostly failed could still SHIP.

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
