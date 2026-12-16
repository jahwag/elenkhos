"""Coverage-guided fuzzing of plugin/hooks/auto-self-review.py with Atheris (libFuzzer for Python).

Complements the Hypothesis properties in fuzz_auto_self_review.py: Atheris mutates raw bytes guided by
coverage, so it reaches parser states no hand-written strategy thought of. Any uncaught exception is a
finding, because a crashing hook fails the gate open.

Run (Python 3.12+): pip install --require-hashes -r tests/requirements-fuzz.txt
                    python3 tests/fuzz_atheris.py -atheris_runs=200000
"""

import importlib.util
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout

import atheris

HERE = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp(prefix="elenkhos-atheris-")
os.environ["CLAUDE_PLUGIN_DATA"] = os.path.join(tmp, "data")
os.environ.pop("ELENKHOS_AUTO", None)
TRANSCRIPT = os.path.join(tmp, "t.jsonl")

spec = importlib.util.spec_from_file_location("auto_self_review", os.path.join(HERE, "..", "plugin", "hooks", "auto-self-review.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


def run_main(payload: str) -> None:
    sys.stdin = io.StringIO(payload)
    out = io.StringIO()
    with redirect_stdout(out):
        assert hook.main() == 0
    if out.getvalue().strip():
        json.loads(out.getvalue())


def test_one_input(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    mode = fdp.ConsumeIntInRange(0, 3)
    text = fdp.ConsumeUnicodeNoSurrogates(fdp.remaining_bytes())
    if mode == 0:
        hook.bash_write(text, plan=False)
        hook.bash_write(text, plan=True)
    elif mode == 1:
        run_main(text)  # raw bytes as the hook's stdin
    elif mode == 2:
        # The command of a PR-gated Bash call, against a transcript that has an edit.
        with open(TRANSCRIPT, "w") as f:
            f.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": text}}]},
                    }
                )
            )
        run_main(
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "gh pr create " + text},
                    "transcript_path": TRANSCRIPT,
                }
            )
        )
    else:
        # Arbitrary transcript content, scanned by the ExitPlanMode gate.
        with open(TRANSCRIPT, "w") as f:
            f.write(text)
        run_main(
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "ExitPlanMode",
                    "session_id": "fz",
                    "transcript_path": TRANSCRIPT,
                }
            )
        )


if __name__ == "__main__":
    atheris.instrument_all()  # the hook is loaded by path, so instrument_imports() wouldn't reach it
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
