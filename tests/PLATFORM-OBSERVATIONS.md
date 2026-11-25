# Platform observations

The guard depends on platform behaviour that isn't fully specified in the docs. Each entry was
observed live and should be re-checked when Claude Code changes hook payloads.

## `agent_type` in PreToolUse for a plugin subagent

- **Observed 2026-11-24**, Claude Code with `--plugin-dir`, model haiku, `--permission-mode bypassPermissions`.
- A subagent spawned as `subagent_type: "elenkhos:reviewer"` produced PreToolUse payloads with
  `"agent_type": "elenkhos:reviewer"`. That is the plugin-scoped form, not the bare frontmatter name `reviewer`.
- The guard denied the subagent's call even under bypassPermissions (a hook deny takes precedence).

## `agent_type` for a NAMED subagent

- **Observed 2026-11-24**, interactive Claude Code 2.1.328. A reviewer spawned with
  `subagent_type: "elenkhos:reviewer"` **and** `name: "elenkhos-final"` produced PreToolUse payloads with
  `"agent_type": "elenkhos-final"`, the name and not the type. (No `agent_id` key was present.)
- A pre-release build matched only the type, so the named reviewer looked like the main session. In an armed session
  every non-allowlisted call became a human permission prompt. Fixed before the 1.0.0 release; the regression is
  covered in `tests/guard_test_runner.py` §5.

Re-check by running a probe with `ELENKHOS_GUARD_LOG` set:

```
ELENKHOS_GUARD_LOG=/tmp/trace.jsonl claude -p --plugin-dir . \
  "Use the Agent tool with subagent_type 'elenkhos:reviewer' to run: touch /tmp/elenkhos-probe"
cat /tmp/trace.jsonl     # expect agent_type "elenkhos:reviewer", decision "deny"
```

## Subagents share the parent's `session_id`

- **Observed 2026-11-24/25**, Claude Code 2.1.328: every one of 765 `sessionId` entries in a session's
  `subagents/*.jsonl` transcripts (named reviewers included) equalled the parent session's id.
- The pre-release named-reviewer bug confirms it from the other side: a named reviewer's calls were turned into "ask",
  which the guard only does when `is_armed(session_id)` is true, and only the parent had armed.
- The guard relies on this to deny **any** subagent of an armed session. `ELENKHOS_GUARD_LOG` now
  records `session_id` so this can be re-checked.

## The model receives the ARMED confirmation

- **Observed 2026-11-25**, Claude Code 2.1.328 (`claude -p --plugin-dir .`, model haiku): after the
  Bash call `: elenkhos-guard-on`, the model quoted the PreToolUse hook's `additionalContext`
  verbatim: `elenkhos guard ARMED v1.0.1 for session b7b6bacb` (a pre-release build; released as 1.0.0).
- The skill depends on this: if the line is missing, the review is marked `UNGUARDED`.
