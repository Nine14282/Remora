import os
import tempfile
import time
import unittest
from pathlib import Path

from harness import tools
from harness.agent import run
from harness.tools import run_tool

YES = lambda name, args: (True, "")


class M1Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, text):
        f = self.root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


class EditTest(M1Base):
    def test_replaces_unique_match(self):
        self.put("a.cs", "int speed = 1;\nint jump = 2;\n")
        self.assertEqual(run_tool(self.root, "edit", {"path": "a.cs", "old": "speed = 1", "new": "speed = 5"}, approve=YES),
                         "edited a.cs")
        self.assertEqual((self.root / "a.cs").read_text(), "int speed = 5;\nint jump = 2;\n")

    def test_errors(self):
        self.put("a.cs", "x = 1;\nx = 1;\n")
        self.put("bin.dat", "")
        (self.root / "bin.dat").write_bytes(b"\xff\xfe\x00bad")
        for args, expect in [
            ({"path": "a.cs", "old": "nope", "new": "y"}, "not found"),
            ({"path": "a.cs", "old": "x = 1;", "new": "y"}, "matches 2 places"),
            ({"path": "a.cs", "old": "", "new": "y"}, "must not be empty"),
            ({"path": "missing.cs", "old": "a", "new": "b"}, "not a file"),
            ({"path": "../x", "old": "a", "new": "b"}, "outside the project"),
            ({"path": "bin.dat", "old": "a", "new": "b"}, "error:"),  # undecodable: error, not a crash
        ]:
            r = run_tool(self.root, "edit", args, approve=YES)
            self.assertTrue(r.startswith("error:") and expect in r, (args, r))
        self.assertEqual((self.root / "a.cs").read_text(), "x = 1;\nx = 1;\n")  # untouched


class GrepTest(M1Base):
    def test_finds_and_skips(self):
        self.put("Assets/Player.cs", "class Player {\n  float speed;\n}\n")
        self.put("Library/cache.cs", "float speed;\n")  # Unity build dir: skipped
        (self.root / "Assets/img.png").write_bytes(b"\x89PNG\x00speed")  # binary: skipped
        self.assertEqual(run_tool(self.root, "grep", {"pattern": r"float \w+", "path": "."}),
                         "Assets/Player.cs:2:   float speed;")
        self.assertEqual(run_tool(self.root, "grep", {"pattern": "class", "path": "Assets/Player.cs"}),
                         "Assets/Player.cs:1: class Player {")
        self.assertEqual(run_tool(self.root, "grep", {"pattern": "zzz", "path": "."}), "(no matches)")

    def test_errors_and_symlink_escape(self):
        outside = Path(self.tmp.name) / "secret.txt"
        outside.write_text("password\n")
        os.symlink(outside, self.root / "link.txt")
        self.assertEqual(run_tool(self.root, "grep", {"pattern": "password", "path": "."}), "(no matches)")
        self.assertIn("bad regex", run_tool(self.root, "grep", {"pattern": "(", "path": "."}))
        self.assertIn("outside", run_tool(self.root, "grep", {"pattern": "x", "path": ".."}))
        self.assertIn("no such", run_tool(self.root, "grep", {"pattern": "x", "path": "nope"}))


class BashTest(M1Base):
    def test_output_exit_code_and_cwd(self):
        r = run_tool(self.root, "bash", {"command": "pwd; echo err >&2; exit 3"}, approve=YES)
        self.assertEqual(r, f"exit code 3\n{self.root.resolve()}\nerr\n")

    def test_timeout_kills_background_children(self):
        old = tools.BASH_TIMEOUT
        tools.BASH_TIMEOUT = 1
        try:
            start = time.monotonic()
            r = run_tool(self.root, "bash", {"command": "sleep 30 & sleep 30"}, approve=YES)
            self.assertLess(time.monotonic() - start, 10)
            self.assertIn("timed out", r)
        finally:
            tools.BASH_TIMEOUT = old


class ApprovalTest(M1Base):
    def test_denied_does_not_run(self):
        seen = []
        no = lambda name, args: (seen.append(name), (False, "use edit instead"))[1]
        r = run_tool(self.root, "write_file", {"path": "a.txt", "content": "x"}, approve=no)
        self.assertEqual(r, "denied by user: use edit instead")
        self.assertFalse((self.root / "a.txt").exists())
        self.assertEqual(seen, ["write_file"])

    def test_no_approver_means_deny(self):
        self.assertEqual(run_tool(self.root, "bash", {"command": "touch x"}), "denied by user")
        self.assertFalse((self.root / "x").exists())

    def test_read_only_tools_skip_approval(self):
        boom = lambda name, args: self.fail(f"asked approval for {name}")
        self.put("a.txt", "hi")
        run_tool(self.root, "read_file", {"path": "a.txt"}, approve=boom)
        run_tool(self.root, "list_dir", {"path": "."}, approve=boom)
        run_tool(self.root, "grep", {"pattern": "hi", "path": "."}, approve=boom)

    def test_invalid_args_rejected_before_asking(self):
        boom = lambda name, args: self.fail("asked approval for an invalid call")
        self.assertIn("bad args", run_tool(self.root, "bash", {"cmd": "ls"}, approve=boom))

    def test_denial_feedback_reaches_model(self):
        prompts = []
        actions = [
            {"action": "tool", "tool": "bash", "args": {"command": "rm -rf Assets"}},
            {"action": "final", "text": "ok"},
        ]

        def call(prompt, system, model, cwd):
            prompts.append(prompt)
            return actions[len(prompts) - 1], {}

        run("t", self.root, call=call, approve=lambda n, a: (False, "never delete Assets"))
        self.assertIn("denied by user: never delete Assets", prompts[1])


if __name__ == "__main__":
    unittest.main()
