import os
import tempfile
import unittest
from pathlib import Path

from harness.agent import run
from harness.tools import ToolError, run_tool, safe_path

YES = lambda name, args: (True, "")


class SafePathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_inside_ok(self):
        self.assertEqual(safe_path(self.root, "Assets/a.cs"), (self.root / "Assets/a.cs").resolve())

    def test_rejects_escape(self):
        for p in ["../x", "/etc/passwd", "Assets/../../x", str(self.root) + "2/x"]:
            with self.assertRaises(ToolError, msg=p):
                safe_path(self.root, p)

    def test_rejects_symlink_escape(self):
        os.symlink(self.tmp.name, self.root / "link")
        with self.assertRaises(ToolError):
            safe_path(self.root, "link/secret")


class RunToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_list(self):
        self.assertIn("wrote", run_tool(self.root, "write_file", {"path": "a/b.txt", "content": "hi"}, approve=YES))
        self.assertEqual(run_tool(self.root, "read_file", {"path": "a/b.txt"}), "hi")
        self.assertEqual(run_tool(self.root, "list_dir", {"path": "."}), "a/")

    def test_errors_returned_not_raised(self):
        cases = [
            ("nope", {}),
            ("read_file", "notadict"),
            ("read_file", {}),
            ("read_file", {"path": 1}),
            ("read_file", {"path": "x", "extra": 1}),
            ("read_file", {"path": "missing.txt"}),
            ("read_file", {"path": "../../etc/passwd"}),
            ("list_dir", {"path": "missing"}),
        ]
        for name, args in cases:
            self.assertTrue(run_tool(self.root, name, args).startswith("error:"), (name, args))


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, actions):
        prompts = []

        def call(prompt, system, model, cwd):
            prompts.append(prompt)
            return actions[len(prompts) - 1], {}

        return call, prompts

    def test_tool_then_final(self):
        call, prompts = self.fake([
            {"action": "tool", "tool": "write_file", "args": {"path": "hello.txt", "content": "hi"}},
            {"action": "final", "text": "done"},
        ])
        self.assertEqual(run("make hello", self.root, call=call, approve=YES), "done")
        self.assertEqual((self.root / "hello.txt").read_text(), "hi")
        self.assertIn("<tool_result>\nwrote 2 chars", prompts[1])  # result fed back to model
        self.assertTrue(list((self.root / ".harness/logs").glob("*.jsonl")))

    def test_tool_error_goes_back_to_model(self):
        call, prompts = self.fake([
            {"action": "tool", "tool": "read_file", "args": {"path": "../x"}},
            {"action": "final", "text": "gave up"},
        ])
        self.assertEqual(run("t", self.root, call=call), "gave up")
        self.assertIn("error: path is outside", prompts[1])

    def test_turn_cap(self):
        call, _ = self.fake([{"action": "tool", "tool": "list_dir", "args": {"path": "."}}] * 3)
        self.assertIn("3-turn cap", run("t", self.root, max_turns=3, call=call))


if __name__ == "__main__":
    unittest.main()
