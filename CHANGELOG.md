# Changelog

All notable changes to this project. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

## [1.2.1] - 2026-12-16

### Changed
- **The plugin now lives in `plugin/`** (manifest, hooks, skill, agent, its own README and license).
  The marketplace entry points there, so an install no longer copies tests, evals and CI tooling,
  and the folder can be submitted to Anthropic's plugin directory. Nothing changes for users:
  the name, commands and install lines are the same.
- `plugin.json` declares the directory icon, a support link and the hosts the default flow reaches
  (`github.com`, `api.github.com` through `gh`).

### Fixed
- The auto self-review hook no longer crashes (and so fails open) on malformed input: a non-object
  hook payload or `tool_input`, non-string `command`, `session_id`, `transcript_path` (an integer
  path was opened as a file descriptor), `cwd` or `last_assistant_message`, and transcript lines or
  tool inputs with unexpected types.
  A malformed transcript line is now skipped instead of aborting the scan. Found by the new fuzz tests.

### Added
- Fuzz tests for the hook, run in CI: Hypothesis properties (`tests/fuzz_auto_self_review.py`) and
  coverage-guided Atheris fuzzing (`tests/fuzz_atheris.py`). Also a CodeQL workflow. The CI Claude Code CLI is now installed from a hash-pinned lockfile.

## [1.2.0] - 2026-12-09

Changes driven by an audit of 34 real-world sessions since 1.1.0. The reviews themselves held up
(almost every finding was real); the failures were around them: code shipped unreviewed after a
reviewed plan, plans reviewed only when the user rejected ExitPlanMode, SHIP issued with changes still
pending, and background reviewers stalled on invisible permission prompts.

### Added
- **ExitPlanMode gate (default on):** denied once when the plan was written or edited since the last
  elenkhos verdict, and once while a spawned reviewer hasn't returned its verdict.
- **`FIX THEN RE-REVIEW` verdict:** required whenever an agreed fix isn't applied yet. "SHIP with
  changes" / "SHIP as amended" is no longer a verdict.
- **Fixed brief template:** target (always the whole branch vs base), every relevant user message
  verbatim (not only the latest), depth (quick/normal/deep), round dir, skill dir. The reviewer flags
  rationale, earlier verdicts and narrowed scope in the brief as protocol notes and ignores them.
- README: how to turn on marketplace auto-update (third-party marketplaces don't auto-update).

### Changed
- **The PR gate sees real edits:** Bash commands that write files or commits (`sed -i`, redirects,
  `tee`, `git commit`, scripts that write; heredoc bodies and quoted strings ignored), and edits made
  by the session's subagents (elenkhos reviewers excluded). Scratch writes in /tmp, plans and memory
  don't count, including through variables (`f=$(mktemp)`) and `[[ a > b ]]` tests. Plain `mv`, `cp`,
  `rm` and `patch` are deliberately not counted (mostly scratch cleanup); repo changes still reach a
  PR through `git commit`, which counts. Previously only Write/Edit in the main transcript counted,
  which missed most PRs.
- **What counts as a verdict:** only a reviewer report (task notification, agent message, or the
  Agent/SendMessage result) with a real outcome. `VERDICT: pending` in a review file, or VERDICT in
  docs read during the review, no longer counts. `/elenkhos` in grep output no longer starts a review.
- Adding or replacing the `## elenkhos review` record in a plan doesn't count as a plan change; any
  other plan edit after the verdict, including through Bash, needs a re-review.
- **`gh pr merge` / `glab mr merge` are gated** like PR creation.
- **The reviewer never touches remote systems** (ssh, databases, live URLs, cloud CLIs, MCP); it
  relays the exact read-only command as a `defender` request, and the main session runs it in the
  foreground.
- **A plan's verdict covers only the plan;** the code built from it is reviewed before a PR.
- **The target is frozen per round:** changes go out only as `RE-REVIEW`, never inside answers.
- **Teams:** teammates and subagents don't spawn the reviewer (handback failed); the lead runs the
  review and never answers `human` questions itself.
- Relays of a round or verdict to the user are at most 5 lines, decisions first. Product-intent
  questions tagged `defender` go to the user.
- The skill triggers whenever the user names elenkhos, and before ExitPlanMode on non-trivial plans.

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
