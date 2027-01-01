"""Codex hook subprocess tests using payload shapes captured from live 0.180.0 sessions."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks/codex.py"
HANDBACK = "VERDICT → /tmp/elenkhos.ABC12345/verdict.md | "
# Hooks get the brief encrypted. Nothing may depend on its contents.
ENCRYPTED = "gAAAAABrOBfrd1LWiCunrmcgj5oP55pWPcoUeXqtnlMOK_tV71fgFCZXO2kmkIBVQkKAvtcoUz3yewOOv_GZOrUsZ5phhLHm68Qqhccmfe=="
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


class Gate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "repo"
        self.env = dict(os.environ, PLUGIN_DATA=str(self.base / "data"))
        self.env.pop("ELENKHOS_AUTO", None)
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.session = "session"
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=self.base)
        self.head = self.commit(event=False)

    def git(self, *args, cwd=None, env=None):
        cmd = [*GIT, *args]
        return subprocess.run(cmd, cwd=cwd or self.repo, check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, cwd=None, event=True, later=0):
        date = {"GIT_COMMITTER_DATE": f"@{int(time.time()) + later} +0000"}
        self.git("commit", "-q", "--allow-empty", "-m", "change", cwd=cwd, env={**os.environ, **date})
        if event:
            self.edit("git commit -m change", cwd=str(cwd or self.repo))
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def event(self, event, **fields):
        data = {"hook_event_name": event, "cwd": str(self.repo), "session_id": self.session, **fields}
        r = subprocess.run(
            [sys.executable, "-I", str(HOOK)], input=json.dumps(data), text=True, capture_output=True, env=self.env, check=True
        )
        self.assertEqual(r.stderr, "")
        return json.loads(r.stdout) if r.stdout else None

    def pr(self, cmd="gh pr create --fill", **fields):
        """The denial reason, or None when the command may run."""
        result = self.event("PreToolUse", tool_name="Bash", tool_input={"command": cmd}, **fields)
        if result is None:
            return None
        out = result["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("$elenkhos --self", out["permissionDecisionReason"])
        return out["permissionDecisionReason"]

    def edit(self, cmd="echo x > src", tool="Bash", response="", **fields):
        for event in ("PreToolUse", "PostToolUse"):
            extra = {"tool_response": response} if event == "PostToolUse" else {}
            self.assertIsNone(self.event(event, tool_name=tool, tool_input={"command": cmd}, **extra, **fields))

    def gates(self, cmd, tool="Bash", **fields):
        """Whether this command alone makes a fresh session need a review."""
        self.session = f"fresh {cmd}"
        self.edit(cmd, tool, **fields)
        return bool(self.pr())

    def spawn(self, task="elenkhos_review_1", fork="none", **fields):
        for event in ("PreToolUse", "PostToolUse"):
            self.assertIsNone(
                self.event(
                    event,
                    tool_name="collaborationspawn_agent",
                    tool_use_id="spawn1",
                    tool_input={"task_name": task, "message": ENCRYPTED, "fork_turns": fork},
                    tool_response=json.dumps({"task_name": f"/root/{task}"}) if event == "PostToolUse" else None,
                    **fields,
                )
            )

    def verdict(self, result="SHIP", commit=None, message=None, agent="child", opened=True, **header):
        meta = {"id": "child", "parent_thread_id": self.session, "agent_path": "/root/elenkhos_review_1", **header}
        call = {"type": "custom_tool_call", "input": 'exec_command({cmd:"cat /plugin/agents/reviewer.md"})'}
        quoted = {"type": "message", "content": "agents/reviewer.md"}
        lines = [{"type": "session_meta", "payload": meta}, {"type": "response_item", "payload": call if opened else quoted}]
        transcript = self.base / "agent.jsonl"
        transcript.write_text("".join(json.dumps(line) + "\n" for line in lines))
        self.assertIsNone(
            self.event(
                "SubagentStop",
                agent_id=agent,
                agent_transcript_path=str(transcript),
                last_assistant_message=message or f"{HANDBACK}{result} {commit or self.git('rev-parse', 'HEAD')}",
            )
        )

    def test_encrypted_brief_unlocks_the_reviewed_commit(self):
        reviewed = self.commit()
        self.assertIn("has no SHIP", self.pr())
        self.spawn()
        self.assertTrue(self.pr())
        self.verdict(message="ROUND 1 → /tmp/elenkhos.ABC12345/round-1.md | 1 questions, 0 blockers")
        self.assertTrue(self.pr())
        self.verdict()
        for cmd in (
            "gh pr create --fill",
            "glab mr create",
            "hub pull-request",
            f"gh pr merge 12 --match-head-commit {reviewed}",
        ):
            self.assertIsNone(self.pr(cmd), cmd)
        self.commit()
        self.assertTrue(self.pr())

    def test_commit_made_during_the_review(self):
        self.commit()
        self.spawn()
        self.commit(later=60)
        self.verdict()
        self.assertIn("committed after its review started", self.pr())

    def test_merge_must_name_the_commit(self):
        reviewed = self.commit()
        self.git("branch", "other")
        self.spawn()
        self.verdict()
        unreviewed = self.git("rev-parse", "HEAD~1")
        for cmd in (
            f"gh pr merge --squash 12 --match-head-commit {reviewed}",
            f"gh pr merge --match-head-commit={reviewed} -sd",
            f"glab mr merge 12 --squash --sha {reviewed}",
        ):
            self.assertIsNone(self.pr(cmd), cmd)
        for cmd in (
            "gh pr merge",
            "gh pr merge 12 --squash",
            "gh pr merge --squash other",
            "gh pr merge https://github.com/o/r/pull/12",
            "glab mr merge 12 -s",
            'gh pr merge 12 --match-head-commit "$SHA"',
            f"gh pr merge 12 --match-head-commit {'0' * 40}",
            f"gh pr merge 1 --match-head-commit {reviewed} && gh pr merge 2",
        ):
            self.assertIn("Could not tell which commit", self.pr(cmd) or "", cmd)
        for cmd in (f"gh pr merge 12 --match-head-commit {unreviewed}", f"glab mr merge --sha={unreviewed}"):
            self.assertIn("has no SHIP", self.pr(cmd) or "", cmd)

    def test_other_worktrees_do_not_void_approval(self):
        other = self.base / "other"
        self.git("worktree", "add", "-q", "-b", "other", str(other))
        reviewed = self.commit()
        self.spawn()
        self.commit(cwd=other)
        self.verdict(commit=reviewed)
        self.assertIsNone(self.pr())
        self.commit(cwd=other)
        # A long write that never reports back must not lock the gate.
        self.event("PreToolUse", tool_name="Bash", tool_input={"command": "bench > out.json"}, cwd=str(other))
        self.assertIsNone(self.pr())
        for cmd in (
            f"cd {self.repo} && gh pr create",
            f'git push\ncd "{self.repo}"\ngh pr create',
            f'cd {self.repo} && url="$(gh pr create --fill)"',
            f"(cd {other} && git log -1); cd {self.repo}; gh pr create",
            f'url="$(cd {self.repo} && gh pr create --fill)"',
            f"url=`cd {self.repo} && gh pr create --fill`",
            "gh pr create --head main",
            'gh pr create --title "see --head other" --head="main"',
            "gh pr create -H owner:main",
            "gh pr create -dHmain",
            "glab mr create -fs main",
        ):
            self.assertIsNone(self.pr(cmd, cwd=str(other)), cmd)
        for cmd in (
            f"cd {other} && gh pr create",
            f"(cd {other} && gh pr create)",
            f'url="$(cd {other} && gh pr create --fill)"',
            f"url=$(cd {other}; gh pr create --fill)",
            "gh pr create --head main --head other",
            f'cd {other} && url="$(gh pr create --fill)"',
            f"cd {other}; (cd {self.repo} && git log -1); gh pr create",
            f"cd {other}; x=$(cd {self.repo} && pwd); gh pr create",
            f"cd {other}; x=`cd {self.repo} && pwd`; gh pr create",
            f"url=`cd {other} && gh pr create --fill`",
            "gh pr create --head other",
            "gh pr create -Hother",
            "gh pr create -dH other",
            "glab mr create -s other",
            "glab mr create -sother",
            "glab mr create --source-branch=other",
            "gh pr create && gh pr create --head other",
        ):
            self.assertIn("has no SHIP", self.pr(cmd) or "", cmd)
        for cmd in (
            'cd "$REPO" && gh pr create',
            f"pushd {other} && gh pr create",
            f"{{ cd {other} && gh pr create; }}",
            f"for d in {other}; do cd $d && gh pr create; done",
            f"if true; then cd {other}; gh pr create; fi",
            f"! cd {other} || gh pr create",
            "cd; gh pr create",
            "cd - && gh pr create",
            'gh pr create --head "$BRANCH"',
            "gh pr create --head missing",
            "gh pr create --head --fill",
        ):
            self.assertIn("Could not tell which commit", self.pr(cmd) or "", cmd)

    def test_option_like_revision_has_no_side_effect(self):
        self.commit()
        self.assertTrue(self.pr(f"gh pr create --head --output={self.base}/leak"))
        self.assertEqual(list(self.base.glob("leak*")), [])

    def test_refusal_counts_whatever_surrounds_it(self):
        first = self.commit()
        self.spawn()
        self.verdict()
        head = self.commit()
        refused = f"{HANDBACK}DON'T SHIP {head}"
        for message in (refused, f"Found a blocker.\n{refused}", f"`{refused}`", f"{refused}\nSee the file."):
            self.spawn("elenkhos_review_2")
            self.verdict(agent_path="/root/elenkhos_review_2")
            self.assertIsNone(self.pr(), message)
            self.verdict(message=message)
            self.assertIn("has no SHIP", self.pr() or "", message)
            self.assertIsNone(self.pr(f"gh pr merge --match-head-commit {first}"), message)

    def test_parallel_reviews(self):
        first = self.commit()
        self.spawn()
        self.verdict()
        second = self.commit()
        self.spawn("elenkhos_review_2")
        merge_first = f"gh pr merge --match-head-commit {first}"
        self.assertIsNone(self.pr(merge_first))
        self.assertTrue(self.pr())
        self.verdict(agent_path="/root/elenkhos_review_2")
        self.assertIsNone(self.pr())
        self.verdict("DON'T SHIP", agent_path="/root/elenkhos_review_2")
        self.assertTrue(self.pr())
        self.assertIsNone(self.pr(merge_first))
        # A refusal that names no commit could be about any of them.
        self.verdict(commit=second)
        self.verdict(message=HANDBACK + "BLOCKED (no CI access)")
        self.assertTrue(self.pr())
        self.assertTrue(self.pr(merge_first))

    def test_rejected_verdicts_say_why(self):
        first = self.commit()
        self.spawn()
        self.verdict()
        head = self.commit()
        self.spawn()
        for message in (
            HANDBACK + "SHIP",
            f"{HANDBACK}SHIP {head[:12]}",
            f"{HANDBACK}SHIP {head} with fixes",
            f"`{HANDBACK}SHIP {head}`",
            f"All good.\n{HANDBACK}SHIP {head}",
        ):
            self.spawn()
            self.verdict(message=message)
            self.assertIn("did not end with exactly", self.pr() or "", message)
            self.assertIsNone(self.pr(f"gh pr merge --match-head-commit {first}"), message)
        self.verdict(opened=False)
        self.assertIn("never opened agents/reviewer.md", self.pr())
        self.verdict()
        self.assertIsNone(self.pr())

    def test_only_a_registered_isolated_reviewer_can_approve(self):
        self.commit()
        for task, fork, fields in (
            ("elenkhos_plan_1", "none", {}),
            ("helper", "none", {}),
            ("elenkhos_review_1", "all", {}),
            ("elenkhos_review_1", None, {}),
            ("elenkhos_review_1", "none", {"agent_id": "other"}),
        ):
            self.spawn(task, fork, **fields)
            self.verdict(agent_path=f"/root/{task}")
            self.assertTrue(self.pr(), (task, fork))
        self.spawn()
        ship = f"{HANDBACK}SHIP {self.git('rev-parse', 'HEAD')}"
        self.event("Stop", last_assistant_message=ship)
        self.verdict(agent="other")
        self.verdict(agent=self.session, id=self.session)
        self.verdict(parent_thread_id="another")
        self.verdict(agent_path="/root/other")
        self.verdict(message=f"quoted: {ship}")
        for result in ("BLOCKED", "DON'T SHIP", "FIX THEN RE-REVIEW", "SHIP with fixes"):
            self.verdict(result)
        self.verdict(commit=self.head)
        self.assertTrue(self.pr())
        broken = self.base / "broken.jsonl"
        broken.write_text("invalid")
        self.event("SubagentStop", agent_id="child", agent_transcript_path=str(broken), last_assistant_message=ship)
        self.assertTrue(self.pr())
        self.verdict()
        self.assertIsNone(self.pr())

    def test_state_from_an_older_version(self):
        self.edit()
        old = {"revision": 3, "approved": True, "pending": [["", "exec-1"]], "review": {"call": "c"}}
        db = sqlite3.connect(self.base / "data/codex.db")
        with db:
            db.execute("UPDATE sessions SET state = ?", (json.dumps(old),))
        db.close()
        self.assertTrue(self.pr())
        self.spawn()
        self.verdict()
        self.assertIsNone(self.pr())

    def test_read_only_scratch_and_failed(self):
        for cmd in (
            "git diff",
            "cat src",
            "cp src /tmp/example",
            "rm /tmp/example",
            "echo x >/tmp/foo",
            "tee /tmp/out",
            "echo ok > /tmp/elenkhos.ABC12345/round-1.md",
        ):
            self.edit(cmd)
        self.edit("*** Add File: /tmp/scratch", "apply_patch")
        self.edit("*** Delete File: src", "apply_patch", "Exit code: 1\nOutput:\nfailed")
        # 0.180.0 sends no PostToolUse when a patch fails verification.
        self.event("PreToolUse", tool_name="apply_patch", tool_input={"command": "*** Update File: src"})
        self.assertIsNone(self.pr())
        self.assertTrue(self.pr("git commit -am fix && gh pr create"))
        self.assertTrue(self.pr("echo change > src; gh pr merge"))
        self.edit("*** Update File: src", "apply_patch", "Exit code: 0\nOutput:\nSuccess")
        self.assertTrue(self.pr("/usr/bin/gh -R project/repo pr create"))
        self.assertIsNone(self.pr("cat <<'EOF'\ngh pr create\nEOF"))

    def test_first_write_still_running(self):
        cmd = "git commit -am change && sleep 5"
        self.event("PreToolUse", tool_name="Bash", tool_input={"command": cmd}, agent_id="child")
        self.assertTrue(self.pr())
        self.session = "other"
        self.assertIsNone(self.pr())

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
            self.assertIsNone(self.pr(cmd), cmd)

    def test_write_detection(self):
        for cmd in (
            "echo a >/tmp/log 2>/tmp/errors",
            "sed -i s/a/b/ /tmp/src 2>/tmp/errors",
            "git -C /tmp/fixture commit -m x",
            "git -C /tmp/fixture apply /tmp/fix.patch",
            "echo '$(git commit -am fix)'",
            "cd /tmp/foo && git commit -m x",
            "git merge-base origin/main HEAD",
            "git branch --show-current",
            "git stash list",
            "git log -1",
            "git apply --check /tmp/p",
            "git apply --stat file",
            "git commit --dry-run",
            "git clean -nd --dry-run",
        ):
            self.assertFalse(self.gates(cmd), cmd)
        for cmd in (
            "sed -i s/a/b/ src 2>/tmp/errors",
            "echo a >src 2>/tmp/errors",
            'echo a >>src 2>> "/tmp/errors"',
            "cp /tmp/out src",
            "mv src dest",
            "rm src",
            "touch new",
            "git am /tmp/fix.patch",
            "git apply /tmp/fix.patch",
            'output="$(git commit -am fix)"',
            "git commit -F /tmp/msg",
            "git commit -m fix > /tmp/log",
            "git -c commit.gpgsign=false commit -m fix",
            "git merge origin/main",
            "git rebase origin/main",
            "git pull --ff-only",
            "git reset --hard HEAD~1",
            "git apply --check --apply /tmp/p",
            "git apply --stat file && git commit -m x",
            "git commit --dry-run >src",
        ):
            self.assertTrue(self.gates(cmd), cmd)
        patch = "*** Begin Patch\n*** Update File: /tmp/foo\n*** Move to: src\n*** End Patch"
        self.assertTrue(self.gates(patch, "apply_patch", agent_id="other"))

    def test_explicit_review_without_prior_edits(self):
        self.assertIsNone(self.pr())
        self.spawn()
        self.assertTrue(self.pr(last_assistant_message="elenkhos: trivial"))
        self.verdict("BLOCKED")
        self.assertTrue(self.pr())
        self.verdict()
        self.assertIsNone(self.pr())

    def test_concurrent_edits(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.edit, ["echo edit > file"] * 8))
        db = sqlite3.connect(self.base / "data/codex.db")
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
        self.assertIsNone(self.pr())


if __name__ == "__main__":
    unittest.main()
