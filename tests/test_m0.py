import os

import pytest

from harness.agent import run
from harness.tools import ToolError, run_tool, safe_path


# ---------- safe_path ----------

def test_safe_path_inside_ok(root):
    assert safe_path(root, "Assets/a.cs") == (root / "Assets/a.cs").resolve()


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "Assets/../../x", "{root}2/x"])
def test_safe_path_rejects_escape(root, path):
    with pytest.raises(ToolError):
        safe_path(root, path.format(root=root))


def test_safe_path_rejects_symlink_escape(root, tmp_path):
    os.symlink(tmp_path, root / "link")
    with pytest.raises(ToolError):
        safe_path(root, "link/secret")


# ---------- run_tool ----------

def test_write_read_list(root, yes):
    assert "wrote" in run_tool(root, "write_file", {"path": "a/b.txt", "content": "hi"}, approve=yes)
    assert run_tool(root, "read_file", {"path": "a/b.txt"}) == "hi"
    assert run_tool(root, "list_dir", {"path": "."}) == "a/"


@pytest.mark.parametrize("name, args", [
    ("nope", {}),
    (["read_file"], {}),
    ("read_file", "notadict"),
    ("read_file", {}),
    ("read_file", {"path": 1}),
    ("read_file", {"path": "x", "extra": 1}),
    ("read_file", {"path": "missing.txt"}),
    ("read_file", {"path": "../../etc/passwd"}),
    ("list_dir", {"path": "missing"}),
    ("read_file", {"path": "a\0b"}),
])
def test_errors_returned_not_raised(root, name, args):
    assert run_tool(root, name, args).startswith("error:")


# ---------- agent loop ----------

def test_tool_then_final(root, yes, fake_model):
    call, prompts = fake_model([
        {"action": "tool", "tool": "write_file", "args": {"path": "hello.txt", "content": "hi"}},
        {"action": "final", "text": "done"},
    ])
    assert run("make hello", root, call=call, approve=yes) == "done"
    assert (root / "hello.txt").read_text() == "hi"
    assert "<tool_result>\nwrote 2 chars" in prompts[1]  # result fed back to model
    assert list((root / ".harness/logs").glob("*.jsonl"))


def test_tool_error_goes_back_to_model(root, fake_model):
    call, prompts = fake_model([
        {"action": "tool", "tool": "read_file", "args": {"path": "../x"}},
        {"action": "final", "text": "gave up"},
    ])
    assert run("t", root, call=call) == "gave up"
    assert "error: path is outside" in prompts[1]


def test_usage_summed_and_printed(root, fake_model, capsys):
    call, _ = fake_model(
        [{"action": "tool", "tool": "list_dir", "args": {"path": "."}}, {"action": "final", "text": "ok"}],
        usage={"input_tokens": 10, "cache_read_input_tokens": 1000, "output_tokens": 5},
    )
    run("t", root, call=call)
    assert ("[usage] 2 model call(s): input 20, cache write 0, cache read 2,000, output 10 (total 2,030 tokens)"
            in capsys.readouterr().err)


def test_turn_cap(root, fake_model):
    call, _ = fake_model([{"action": "tool", "tool": "list_dir", "args": {"path": "."}}] * 3)
    assert "3-turn cap" in run("t", root, max_turns=3, call=call)
