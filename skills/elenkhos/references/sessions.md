# Reviewing another Claude session

A session's transcript is the record of what was asked, what was decided, and what was **claimed**.
Claims vs evidence is the highest-yield check: "tests pass", "deployed", "verified on staging",
"no behaviour change", "fixed". Each claim gets verified against reality.

## Locate it

Transcripts live at `~/.claude/projects/<cwd with / replaced by ->/<session-id>.jsonl`. Subagent
transcripts are under `<session-id>/subagents/`.

```bash
ls -t ~/.claude/projects/*/*.jsonl | head -20                         # most recent sessions
grep -l 'some distinctive phrase' ~/.claude/projects/*/*.jsonl         # find by content
```

If the user gave a name rather than an id, match it against session titles or summaries, then
confirm the pick in one line.

## Read it without loading it whole (files can be many MB)

```bash
# use the literal transcript path in every command (the read-only guard denies shell variables)
# what the human asked
jq -r 'select(.type=="user" and (.message.content|type)=="string") | .message.content' ~/.claude/projects/PROJECT/SESSION_ID.jsonl | cut -c1-500
# what the assistant said (claims live here)
jq -r 'select(.type=="assistant") | .message.content[]? | select(.type=="text") | .text' ~/.claude/projects/PROJECT/SESSION_ID.jsonl \
  | grep -inE 'pass|green|deployed|verified|tested|fixed|works|done|no (impact|change)|safe' | cut -c1-300
# what it actually ran (and what it edited)
jq -r 'select(.type=="assistant") | .message.content[]? | select(.type=="tool_use")
       | "\(.name): \(.input.command // .input.file_path // "" )"' ~/.claude/projects/PROJECT/SESSION_ID.jsonl | cut -c1-200
# errors it saw (tool results flagged as errors)
jq -r 'select(.type=="user") | .message.content[]? | select(.type=="tool_result" and .is_error==true)
       | (.content|tostring)' ~/.claude/projects/PROJECT/SESSION_ID.jsonl | cut -c1-300
```

Build a **claim ledger**: claim → where it was made → the evidence in the transcript (was the command
actually run, and did it succeed?) → your independent check now. A claim made without a matching
successful command in the transcript is an open finding by default.

The work product itself (the diff, branch, or PR the session produced) is then reviewed like any
other target.

## Live cross-examination

The reviewer subagent cannot call `ListAgents`, so **main brokers** this:
1. Main calls `ListAgents`. If the target session is live, its name goes into the reviewer's brief.
2. Main sends the reviewer's `defender` questions to that session via `SendMessage`. Make the message self-contained:
   - who is asking ("elenkhos review requested by the user");
   - the finding;
   - the evidence wanted.

   Ask for **evidence and explanations only**, never for actions. A peer cannot be used to run what
   the guard would block; that would be permission laundering.
3. Relay the answers back to the reviewer verbatim. If the session doesn't answer within a reasonable
   wait, fall back to transcript + human.
4. `human` questions always go to the user via AskUserQuestion.

## Scope and privacy

Any session on this machine may be read. List every transcript read in the evidence log, and never
quote secrets, tokens, or personal data from a transcript into the review.
