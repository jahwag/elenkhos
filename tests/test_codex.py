"""Codex hook subprocess tests using 0.180.0 wire shapes, including code-mode nested calls."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks/codex.py"
DIRECTORY = "/tmp/elenkhos.ABC12345"
SHIP = f"VERDICT → {DIRECTORY}/verdict.md | SHIP"
BRIEF = (
    f"Elenkhos code review\nRound dir: {DIRECTORY}\nRead and follow {ROOT}/agents/reviewer.md\n"
    "Target: whole branch vs origin/main in /repo\nUser messages (verbatim, in order):\n1. Implement it"
)


class Gate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.env = dict(os.environ, PLUGIN_DATA=tmp.name)
        self.env.pop("ELENKHOS_AUTO", None)
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.transcript = self.base / "agent.jsonl"
        self.header = {"id": "child", "parent_thread_id": "session", "agent_path": "/root/reviewer"}
        self.write_header()

    def write_header(self):
        self.transcript.write_text(json.dumps({"type": "session_meta", "payload": self.header}) + "\n")

    def event(self, event, **fields):
        data = {"hook_event_name": event, "cwd": str(self.base), "session_id": "session", **fields}
        r = subprocess.run(
            [sys.executable, "-I", str(HOOK)], input=json.dumps(data), text=True, capture_output=True, env=self.env, check=True
        )
        self.assertEqual(r.stderr, "")
        return json.loads(r.stdout) if r.stdout else None

    def pr(self, cmd="gh pr create --fill", **fields):
        result = self.event("PreToolUse", tool_name="Bash", tool_input={"command": cmd}, **fields)
        if result is None:
            return False
        out = result["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("$elenkhos --self", out["permissionDecisionReason"])
        return True

    def edit(self, cmd="echo x > src", tool="Bash", **fields):
        self.assertIsNone(self.event("PostToolUse", tool_name=tool, tool_input={"command": cmd}, **fields))

    def spawn(self, phase=None, brief=BRIEF, fork="none", **fields):
        for event in [phase] if phase else ["PreToolUse", "PostToolUse"]:
            self.assertIsNone(
                self.event(
                    event,
                    tool_name="collaborationspawn_agent",
                    tool_use_id="spawn1",
                    tool_input={"task_name": "reviewer", "message": brief, "fork_turns": fork},
                    tool_response='{"task_name":"/root/reviewer"}' if event == "PostToolUse" else None,
                    **fields,
                )
            )

    def verdict(self, message=SHIP, agent="child"):
        self.assertIsNone(
            self.event(
                "SubagentStop", agent_id=agent, agent_transcript_path=str(self.transcript), last_assistant_message=message
            )
        )

    def test_read_only_scratch_and_failed(self):
        for cmd in (
            "git diff",
            "cat src",
            "cp src /tmp/example",
            "rm /tmp/example",
            "echo x >/tmp/foo",
            "tee /tmp/out",
            f"echo ok > {DIRECTORY}/round-1.md",
        ):
            self.edit(cmd)
        self.edit("*** Add File: /tmp/scratch", "apply_patch")
        self.edit("*** Delete File: src", "apply_patch", tool_response="Exit code: 1\nOutput:\nfailed")
        self.edit("git commit", tool_response={"exit_code": 1})
        self.assertFalse(self.pr())
        self.assertTrue(self.pr("git commit -am fix && gh pr create"))
        self.assertTrue(self.pr("echo change > src; gh pr merge"))
        self.edit()
        self.assertTrue(self.pr("/usr/bin/gh -R project/repo pr create"))
        self.assertFalse(self.pr("cat <<'EOF'\ngh pr create\nEOF"))

    def test_shell_syntax(self):
        self.edit()
        for cmd in (
            "gh -Rowner/repo pr create --fill",
            "gh pr -Rowner/repo create --fill",
            "gh pr --repo owner/repo merge 25",
            "gh pr -R owner/repo merge",
            "gh pr --repo=owner/repo create",
            'gh -R"$repo" pr merge --squash',
            'url="$(gh pr create --fill)"',
            'url="$(gh pr create --title "$(git log -1 --format=%s)")"',
            "url=`gh pr create --fill`",
            "gh pr \\\ncreate",
            "bash <<'EOF'\ngh pr merge 25\nEOF",
            "sh -c 'gh pr create'",
        ):
            self.assertTrue(self.pr(cmd), cmd)
        for cmd in (
            'git commit -m "fix: gate gh pr create"',
            "rg 'gh pr create'",
            "rg '$(gh pr create)'",
            "cat <<EOF\ngh pr merge\nEOF",
        ):
            self.assertFalse(self.pr(cmd), cmd)

    def test_scratch_logs_do_not_hide_repository_edits(self):
        for cmd in ("echo a >/tmp/log 2>/tmp/errors", "sed -i s/a/b/ /tmp/src 2>/tmp/errors"):
            self.edit(cmd)
            self.assertFalse(self.pr(), cmd)
        for cmd in ("sed -i s/a/b/ src 2>/tmp/errors", "echo a >src 2>/tmp/errors", 'echo a >>src 2>> "/tmp/errors"'):
            self.edit(cmd)
            self.assertTrue(self.pr(), cmd)
            self.spawn()
            self.verdict()

    def test_file_commands(self):
        for cmd in ("cp /tmp/out src", "mv src dest", "rm src", "touch new"):
            self.edit(cmd)
            self.assertTrue(self.pr(), cmd)
            self.spawn()
            self.verdict()

    def test_commit_targets(self):
        self.edit("git -C /tmp/fixture commit -m x")
        self.edit("git -C /tmp/fixture apply /tmp/fix.patch")
        self.edit("echo '$(git commit -am fix)'")
        self.edit("cd /tmp/foo && git commit -m x")
        self.assertFalse(self.pr())
        for cmd in (
            "git am /tmp/fix.patch",
            "git apply /tmp/fix.patch",
            'output="$(git commit -am fix)"',
            "git commit -F /tmp/msg",
            "git commit -m fix > /tmp/log",
            "git -c commit.gpgsign=false commit -m fix",
        ):
            self.spawn()
            self.verdict()
            self.assertFalse(self.pr())
            self.edit(cmd)
            self.assertTrue(self.pr(), cmd)

    def test_explicit_review_without_prior_edits(self):
        self.assertFalse(self.pr())
        self.spawn("PreToolUse")
        self.assertTrue(self.pr())
        self.spawn("PostToolUse")
        self.assertTrue(self.pr())
        self.verdict(SHIP.replace("SHIP", "BLOCKED"))
        self.assertTrue(self.pr())
        self.spawn()
        self.verdict()
        self.assertFalse(self.pr())

    def test_branch_changes(self):
        for cmd in ("git merge-base origin/main HEAD", "git branch --show-current", "git stash list", "git log -1"):
            self.edit(cmd)
            self.assertFalse(self.pr(), cmd)
        for cmd in ("git merge origin/main", "git rebase origin/main", "git pull --ff-only", "git reset --hard HEAD~1"):
            self.spawn()
            self.verdict()
            self.assertFalse(self.pr())
            self.edit(cmd)
            self.assertTrue(self.pr(), cmd)

    def test_git_inspection(self):
        for cmd in ("git apply --check /tmp/p", "git apply --stat file", "git commit --dry-run", "git clean -nd --dry-run"):
            self.edit(cmd)
            self.assertFalse(self.pr(), cmd)
        for cmd in (
            "git apply --check --apply /tmp/p",
            "git apply --stat file && git commit -m x",
            "git commit --dry-run >src",
        ):
            self.spawn()
            self.verdict()
            self.edit(cmd)
            self.assertTrue(self.pr(), cmd)

    def test_patch_dispatch(self):
        def patch(phase, path="src", **fields):
            self.assertIsNone(
                self.event(
                    phase,
                    tool_name="apply_patch",
                    tool_use_id="patch",
                    agent_id="other",
                    tool_input={"command": f"*** Update File: {path}"},
                    **fields,
                )
            )

        patch("PreToolUse", "/tmp/file")
        self.assertFalse(self.pr())
        patch("PreToolUse")
        self.assertTrue(self.pr())
        patch("PostToolUse", tool_response="Exit code: 1\nOutput:\nfailed")
        self.assertFalse(self.pr())
        self.edit()
        self.spawn()
        self.verdict()
        patch("PreToolUse")
        self.assertTrue(self.pr())
        patch("PostToolUse", tool_response="Exit code: 0\nOutput:\nSuccess")
        self.assertTrue(self.pr())
        self.spawn()
        patch("PreToolUse")
        self.verdict()
        self.assertTrue(self.pr())
        # 0.180.0 sends no PostToolUse for verification failures. A new review can recover.
        self.spawn()
        self.verdict()
        self.assertFalse(self.pr())
        patch("PostToolUse", tool_response="Exit code: 0\nOutput:\nSuccess")
        self.assertTrue(self.pr())

    def test_writes_in_flight(self):
        cmd = "git commit -am change && sleep 5"

        def start(agent):
            self.assertIsNone(
                self.event("PreToolUse", tool_name="Bash", tool_input={"command": cmd}, agent_id=agent, tool_use_id="c")
            )

        start("first")
        self.assertTrue(self.pr())
        self.edit(cmd, agent_id="first", tool_use_id="c")
        self.spawn()
        self.verdict()
        self.assertFalse(self.pr())
        start("second")
        start("third")
        self.assertTrue(self.pr())
        self.edit(cmd, agent_id="second", tool_use_id="c")
        self.spawn()
        self.verdict()
        self.assertTrue(self.pr())
        self.edit(cmd, agent_id="third", tool_use_id="c")
        self.assertTrue(self.pr())
        self.spawn()
        self.verdict()
        self.assertFalse(self.pr())

    def test_edits_and_pr_commands(self):
        for cmd, tool in [
            ("*** Begin Patch\n*** Update File: /tmp/foo\n*** Move to: src\n*** End Patch", "apply_patch"),
            ("sed -i s/a/b/ src", "Bash"),
            ("git commit -m done", "Bash"),
            ("echo x > file", "Bash"),
        ]:
            with self.subTest(cmd=cmd):
                self.edit(cmd, tool, agent_id="other", tool_response="")
                for pr in ("gh pr create", "gh pr merge", "glab mr create", "glab mr merge", "hub pull-request"):
                    self.assertTrue(self.pr(pr, last_assistant_message="elenkhos: trivial"))
                self.assertFalse(self.pr(session_id="other"))
                self.spawn()
                self.verdict()
                self.assertFalse(self.pr("gh pr merge 12"))

    def test_pending_and_non_ship(self):
        self.edit()
        for result in ("BLOCKED", "DON'T SHIP", "FIX THEN RE-REVIEW", "SHIP with fixes"):
            self.spawn()
            self.assertTrue(self.pr())
            self.verdict(SHIP.replace("SHIP", result))
            self.assertTrue(self.pr())
        self.spawn()
        self.verdict("ROUND 1 → /tmp/questions")
        self.assertTrue(self.pr())
        self.verdict()
        self.assertFalse(self.pr())
        self.spawn()
        self.assertTrue(self.pr())

    def test_only_exact_independent_code_verdict(self):
        self.edit()
        self.spawn(brief=BRIEF.replace("whole branch", "plan"))
        self.verdict()
        self.assertTrue(self.pr())
        self.spawn(fork="all")
        self.verdict()
        self.assertTrue(self.pr())
        self.spawn(agent_id="other")
        self.verdict()
        self.assertTrue(self.pr())
        self.spawn()
        self.event("Stop", last_assistant_message=SHIP)
        self.edit("cat verdict.md", tool_response=SHIP)
        self.verdict(agent="other")
        self.verdict(agent="session")
        self.verdict("quoted: " + SHIP)
        self.assertTrue(self.pr())
        self.verdict(SHIP.replace(DIRECTORY, "/tmp/elenkhos.Other"))
        self.assertTrue(self.pr())
        self.spawn()
        self.header["agent_path"] = "/root/other"
        self.write_header()
        self.verdict()
        self.assertTrue(self.pr())
        self.transcript.write_text("invalid")
        self.verdict()
        self.assertTrue(self.pr())

    def test_stale_during_dispatch_during_round_and_after_ship(self):
        self.edit()
        self.spawn("PreToolUse")
        self.edit()
        self.spawn("PostToolUse")
        self.verdict()
        self.assertTrue(self.pr())
        self.spawn()
        self.edit(agent_id="teammate")
        self.verdict()
        self.assertTrue(self.pr())
        self.spawn()
        self.verdict()
        self.assertFalse(self.pr())
        self.edit("git commit -am final")
        self.verdict()
        self.assertTrue(self.pr())

    def test_concurrent_edits(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.edit, ["echo edit > file"] * 8))
        with sqlite3.connect(self.base / "codex.db") as db:
            state = json.loads(db.execute("SELECT state FROM sessions").fetchone()[0])
        db.close()
        self.assertEqual(state["revision"], 8)

    def test_completion_and_disable(self):
        def stop(**fields):
            return self.event("Stop", last_assistant_message="All done", **fields)

        self.edit()
        self.assertIsNone(stop())
        self.env["ELENKHOS_AUTO"] = "1"
        self.assertIsNone(stop(stop_hook_active=True))
        self.assertIsNone(stop(agent_id="child"))
        self.assertEqual(stop()["decision"], "block")
        self.assertIsNone(stop())
        self.edit()
        self.assertEqual(stop()["decision"], "block")
        self.spawn()
        self.verdict()
        self.assertIsNone(stop())
        self.edit()
        self.env["ELENKHOS_AUTO"] = "0"
        self.assertIsNone(stop())
        self.assertFalse(self.pr())


if __name__ == "__main__":
    unittest.main()
