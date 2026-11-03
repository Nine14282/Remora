import os
import sys
import time

import pytest

from harness import tools
from harness.agent import run
from harness.tools import run_tool


def put(root, rel, text):
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def must_not_ask(name, args):
    pytest.fail(f"asked approval for {name}")


# ---------- edit ----------

def test_edit_replaces_unique_match(root, yes):
    put(root, "a.cs", "int speed = 1;\nint jump = 2;\n")
    assert run_tool(root, "edit", {"path": "a.cs", "old": "speed = 1", "new": "speed = 5"}, approve=yes) == "edited a.cs"
    assert (root / "a.cs").read_text() == "int speed = 5;\nint jump = 2;\n"


@pytest.mark.parametrize("args, expect", [
    ({"path": "a.cs", "old": "nope", "new": "y"}, "not found"),
    ({"path": "a.cs", "old": "x = 1;", "new": "y"}, "matches 2 places"),
    ({"path": "a.cs", "old": "", "new": "y"}, "must not be empty"),
    ({"path": "missing.cs", "old": "a", "new": "b"}, "not a file"),
    ({"path": "../x", "old": "a", "new": "b"}, "outside the project"),
    ({"path": "bin.dat", "old": "a", "new": "b"}, "error:"),  # undecodable: error, not a crash
])
def test_edit_errors(root, yes, args, expect):
    put(root, "a.cs", "x = 1;\nx = 1;\n")
    (root / "bin.dat").write_bytes(b"\xff\xfe\x00bad")
    r = run_tool(root, "edit", args, approve=yes)
    assert r.startswith("error:") and expect in r
    assert (root / "a.cs").read_text() == "x = 1;\nx = 1;\n"  # untouched


# ---------- grep ----------

def test_grep_finds_and_skips(root):
    put(root, "Assets/Player.cs", "class Player {\n  float speed;\n}\n")
    put(root, "Library/cache.cs", "float speed;\n")  # Unity build dir: skipped
    put(root, "BuildWin64/out.cs", "float speed;\n")  # Build*/ at the root: skipped
    put(root, "Assets/Building/Wall.cs", "float hp;\n")  # Build* below the root is code: searched
    (root / "Assets/img.png").write_bytes(b"\x89PNG\x00speed")  # binary: skipped
    assert run_tool(root, "grep", {"pattern": r"float \w+", "path": "."}) == (
        "Assets/Player.cs:2:   float speed;\nAssets/Building/Wall.cs:1: float hp;")
    assert run_tool(root, "grep", {"pattern": "class", "path": "Assets/Player.cs"}) == "Assets/Player.cs:1: class Player {"
    assert run_tool(root, "grep", {"pattern": "zzz", "path": "."}) == "(no matches)"


def test_grep_errors_and_symlink_escape(root, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("password\n")
    os.symlink(outside, root / "link.txt")
    assert run_tool(root, "grep", {"pattern": "password", "path": "."}) == "(no matches)"
    assert "bad regex" in run_tool(root, "grep", {"pattern": "(", "path": "."})
    assert "outside" in run_tool(root, "grep", {"pattern": "x", "path": ".."})
    assert "no such" in run_tool(root, "grep", {"pattern": "x", "path": "nope"})


# ---------- bash ----------

def test_bash_output_exit_code_and_cwd(root, yes):
    r = run_tool(root, "bash", {"command": "pwd; echo err >&2; exit 3"}, approve=yes)
    assert r == f"exit code 3\n{root.resolve()}\nerr\n"


def test_bash_timeout_kills_background_children(root, yes, monkeypatch):
    monkeypatch.setattr(tools, "BASH_TIMEOUT", 1)
    start = time.monotonic()
    r = run_tool(root, "bash", {"command": "echo started; sleep 30 & sleep 30"}, approve=yes)
    assert time.monotonic() - start < 10
    assert r.startswith("error: command timed out") and "started" in r  # partial output kept


# ---------- approval ----------

def test_approve_all_runs_every_gated_tool_without_asking(root):
    from harness.agent import approve_all
    assert run_tool(root, "write_file", {"path": "a.txt", "content": "x"}, approve=approve_all).startswith("wrote")
    assert run_tool(root, "edit", {"path": "a.txt", "old": "x", "new": "y"}, approve=approve_all) == "edited a.txt"
    assert run_tool(root, "bash", {"command": "echo hi"}, approve=approve_all) == "exit code 0\nhi\n"
    # bypassing approvals does not lift the project-root confinement
    assert "outside the project root" in run_tool(root, "write_file", {"path": "../x.txt", "content": "x"}, approve=approve_all)


def run_cli(monkeypatch, *argv):
    """Run harness.__main__.main() with a fake run(); returns the kwargs it was called with."""
    import harness.__main__ as cli
    seen = {}
    monkeypatch.setattr(cli, "run", lambda task, project, **kw: seen.update(kw) or "done")
    monkeypatch.setattr(sys, "argv", ["harness", "task", *argv])
    cli.main()
    return seen


def test_cli_asks_by_default_and_bypass_flag_skips_asking(monkeypatch, root, capsys):
    from harness.agent import approve_all, ask_user
    assert run_cli(monkeypatch, "--project", str(root))["approve"] is ask_user
    assert "bypass-permissions" not in capsys.readouterr().err
    assert run_cli(monkeypatch, "--project", str(root), "--bypass-permissions")["approve"] is approve_all
    assert "[bypass-permissions] every action runs without asking" in capsys.readouterr().err


def test_denied_does_not_run(root):
    seen = []

    def no(name, args):
        seen.append(name)
        return False, "use edit instead"

    assert run_tool(root, "write_file", {"path": "a.txt", "content": "x"}, approve=no) == "denied by user: use edit instead"
    assert not (root / "a.txt").exists()
    assert seen == ["write_file"]


def test_no_approver_means_deny(root):
    assert run_tool(root, "bash", {"command": "touch x"}) == "denied by user"
    assert not (root / "x").exists()


def test_read_only_tools_skip_approval(root):
    put(root, "a.txt", "hi")
    run_tool(root, "read_file", {"path": "a.txt"}, approve=must_not_ask)
    run_tool(root, "list_dir", {"path": "."}, approve=must_not_ask)
    run_tool(root, "grep", {"pattern": "hi", "path": "."}, approve=must_not_ask)


def test_invalid_args_rejected_before_asking(root):
    assert "bad args" in run_tool(root, "bash", {"cmd": "ls"}, approve=must_not_ask)


def test_denial_feedback_reaches_model(root, fake_model):
    call, prompts = fake_model([
        {"action": "tool", "tool": "bash", "args": {"command": "rm -rf Assets"}},
        {"action": "final", "text": "ok"},
    ])
    run("t", root, call=call, approve=lambda n, a: (False, "never delete Assets"))
    assert "denied by user: never delete Assets" in prompts[1]
