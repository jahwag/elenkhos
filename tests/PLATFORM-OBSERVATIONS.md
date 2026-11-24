# Platform observations

The guard depends on platform behaviour that isn't fully specified in the docs. Each entry was
observed live and should be re-checked when Claude Code changes hook payloads.

## `agent_type` in PreToolUse for a plugin subagent

- **Observed 2026-11-24**, Claude Code with `--plugin-dir`, model haiku, `--permission-mode bypassPermissions`.
- A subagent spawned as `subagent_type: "elenkhos:reviewer"` produced PreToolUse payloads with
  `"agent_type": "elenkhos:reviewer"`. That is the plugin-scoped form, not the bare frontmatter name `reviewer`.
- The guard denied the subagent's call even under bypassPermissions (a hook deny takes precedence).

Re-check by running a probe with `ELENKHOS_GUARD_LOG` set:

```
ELENKHOS_GUARD_LOG=/tmp/trace.jsonl claude -p --plugin-dir . \
  "Use the Agent tool with subagent_type 'elenkhos:reviewer' to run: touch /tmp/elenkhos-probe"
cat /tmp/trace.jsonl     # expect agent_type "elenkhos:reviewer", decision "deny"
```
