"""M5: transcript compaction, line-capped reads, opt-in model routing, usage report."""
import json
from datetime import datetime, timedelta

import pytest

from harness import agent, tools, usage
from harness.agent import MAX_TRANSCRIPT_CHARS, render, run
from harness.tools import run_tool


def fake_transcript(turns, result_chars=5000, arg_chars=3000):
    """task + `turns` action/result pairs shaped like run() builds them."""
    t = [{"role": "user", "content": "THE TASK"}]
    for n in range(1, turns + 1):
        action = {"action": "tool", "tool": "write_file", "args": {"path": f"Assets/F{n}.cs", "content": "c" * arg_chars}}
        t.append({"role": "assistant", "content": json.dumps(action), "action": action, "turn": n})
        t.append({"role": "tool_result", "content": f"RESULT{n} " + "r" * result_chars, "turn": n})
    return t


# ---------- render ----------

def test_recent_entries_and_task_stay_in_full_older_ones_are_cut():
    t = fake_transcript(10)
    out = render(t)
    assert "THE TASK" in out
    assert t[-1]["content"] in out and t[-2]["content"] in out  # newest turn: full
    assert t[1]["content"] not in out and t[2]["content"] not in out  # turn 1: cut
    assert "RESULT1 " in out and "chars cut" in out
    recent = agent.KEEP_RECENT // 2  # turns kept in full
    assert out.count("c" * 3000) == recent  # the recent actions keep their full content
    assert out.count("c" * 200 + "[... 2800 chars cut") == 10 - recent  # the older ones are cut to OLD_ARG_CHARS


def test_a_result_stays_in_full_for_at_least_five_turns():
    # A real run re-read files exactly 4 turns after reading them, when the result had just been cut to 400 chars.
    t = fake_transcript(6, result_chars=3000, arg_chars=10)
    out = render(t)
    for turn_entry in t[1:]:  # even turn 1 (5 turns older than the newest) is still in full
        assert turn_entry["content"] in out
    assert agent.OLD_RESULT_CHARS >= 1500


def test_small_transcript_is_unchanged():
    t = fake_transcript(2, result_chars=10, arg_chars=10)
    assert render(t) == "\n\n".join(f"<{m['role']}>\n{m['content']}\n</{m['role']}>" for m in t)


def test_long_run_stays_under_cap_with_notes():
    t = fake_transcript(40)
    out = render(t)
    assert len(out) <= MAX_TRANSCRIPT_CHARS
    assert "THE TASK" in out and "<earlier_turns>" in out
    assert "turn 1: write_file" in out and "Assets/F1.cs" in out  # the oldest turn survives as a one-line note
    assert t[-1]["content"] in out  # the newest turn is still in full
    first_note = next(line for line in out.splitlines() if line.startswith("turn 1:"))
    assert len(first_note) < 400


def test_huge_recent_results_are_noted_but_the_newest_turn_stays_full():
    t = fake_transcript(6, result_chars=100_000, arg_chars=10)  # what one long-line file read did in a real run
    out = render(t)
    assert out.count("r" * 100_000) == 1 and t[-1]["content"] in out
    assert "turn 5: write_file" in out and "turn 1: write_file" in out  # older turns, recent ones included, became notes


def test_only_newest_notes_are_kept(monkeypatch):
    monkeypatch.setattr(agent, "MAX_NOTES", 5)
    monkeypatch.setattr(agent, "MAX_TRANSCRIPT_CHARS", 2000)
    out = render(fake_transcript(30, result_chars=100, arg_chars=100))
    assert "earlier turns not shown]" in out
    assert out.count("\nturn ") == 5


def test_screenshot_marker_survives_noting(monkeypatch):
    monkeypatch.setattr(agent, "MAX_TRANSCRIPT_CHARS", 1500)
    t = fake_transcript(12, result_chars=300, arg_chars=50)
    t[2]["image"] = "old.png"
    t[4]["image"] = "newer.png"  # newest image, in a turn that has become a note
    out = render(t)
    assert out.count("[image attached after the transcript]") == 1
    assert out.count("[screenshot not shown]") == 1
    assert agent.newest_image(t) == 4


def test_hand_built_transcript_without_turn_numbers_still_renders():
    t = [{"role": "user", "content": "task"}] + [
        {"role": "tool_result", "content": "x" * 5000} if i % 2 else {"role": "assistant", "content": "y" * 5000}
        for i in range(60)]
    assert len(render(t)) < 60 * 5000


def test_run_sends_a_bounded_prompt(root, fake_model):
    (root / "big.txt").write_text("line\n" * 200)
    step = {"action": "tool", "tool": "read_file", "args": {"path": "big.txt"}}
    call, prompts = fake_model([step] * 30 + [{"action": "final", "text": "done"}])
    assert run("t", root, call=call, max_turns=40) == "done"
    assert len(prompts[-1]) < len(prompts[10]) * 3  # not quadratic: the old results are cut
    logged = [json.loads(line) for f in (root / ".harness/logs").glob("*.jsonl") for line in f.read_text().splitlines()]
    assert [e["prompt_chars"] for e in logged if e["type"] == "action"] == [len(p) for p in prompts]


# ---------- read_file lines ----------

@pytest.fixture
def long_file(root):
    (root / "long.txt").write_text("".join(f"line {i}\n" for i in range(1, 1001)))


def test_read_file_caps_lines_and_continues(root, long_file):
    first = run_tool(root, "read_file", {"path": "long.txt"})
    assert first.startswith("line 1\n") and "line 400\n" in first and "line 401\n" not in first
    assert first.endswith("[lines 1-400 of 1000; read_file with start_line 401 for more]")
    last = run_tool(root, "read_file", {"path": "long.txt", "start_line": 801})
    assert last == "".join(f"line {i}\n" for i in range(801, 1001))  # no note at the end of the file


def test_read_file_start_line_errors(root, long_file):
    assert "start_line must be 1..1000" in run_tool(root, "read_file", {"path": "long.txt", "start_line": 1001})
    assert "start_line must be" in run_tool(root, "read_file", {"path": "long.txt", "start_line": 0})
    assert "wrong_type=['start_line']" in run_tool(root, "read_file", {"path": "long.txt", "start_line": "2"})
    assert "unexpected=['end']" in run_tool(root, "read_file", {"path": "long.txt", "end": 5})
    assert "missing=['path']" in run_tool(root, "read_file", {"start_line": 5})


def test_read_file_long_lines_are_capped_by_chars(root):
    (root / "wide.txt").write_text("x" * 100_000 + "\nsecond\n")
    out = run_tool(root, "read_file", {"path": "wide.txt"})
    assert len(out) < tools.MAX_READ_CHARS + 200 and "lines are very long" in out


def test_read_file_small_and_empty_files_are_unchanged(root):
    (root / "a.txt").write_text("hi")
    (root / "empty.txt").write_text("")
    assert run_tool(root, "read_file", {"path": "a.txt"}) == "hi"
    assert run_tool(root, "read_file", {"path": "empty.txt"}) == ""


def test_tool_docs_marks_optional_args():
    assert '"read_file", "args": {"path": <str>, "start_line": <int, optional>}' in tools.tool_docs()


# ---------- routing ----------

def tool_step(name="list_dir", **args):
    return {"action": "tool", "tool": name, "args": args or {"path": "."}}


def test_no_fast_model_means_main_model_everywhere(root, fake_model):
    call, _ = fake_model([tool_step(), tool_step(), {"action": "final", "text": "x"}])
    run("t", root, model="sonnet", call=call)
    assert call.models == ["sonnet"] * 3


def test_fast_model_takes_routine_turns(root, fake_model):
    call, _ = fake_model([tool_step(), tool_step(), tool_step(), {"action": "final", "text": "x"}])
    run("t", root, model="sonnet", fast_model="haiku", call=call)
    assert call.models == ["sonnet", "haiku", "haiku", "haiku"]  # the first turn always uses the main model


def test_main_model_after_error_denial_or_failed_compile(root, fake_model):
    steps = [
        tool_step(),                                  # 1 main (first turn)
        tool_step("read_file", path="missing.txt"),   # 2 fast: after a good result
        tool_step(),                                  # 3 main: after "error: ..."
        tool_step("write_file", path="a.txt", content="x"),  # 4 fast
        tool_step(),                                  # 5 main: after "denied by user"
        tool_step("write_file", path="P.cs", content="x"),   # 6 fast
        tool_step(),                                  # 7 main: after "compile FAILED"
        tool_step(),                                  # 8 fast: after a good result again
        {"action": "final", "text": "x"},
    ]
    call, _ = fake_model(steps)
    approvals = iter([(False, ""), (True, "")])
    failing = lambda root: "compile FAILED: 1 error(s), 0 warning(s)"
    run("t", root, model="sonnet", fast_model="haiku", call=call, compiler=failing, max_turns=10,
        approve=lambda n, a: next(approvals))
    assert call.models == ["sonnet", "haiku", "sonnet", "haiku", "sonnet", "haiku", "sonnet", "haiku", "haiku"]


def test_pick_model_unit():
    assert agent.pick_model("sonnet", None, 5, "ok") == "sonnet"
    assert agent.pick_model("sonnet", "haiku", 1, "ok") == "sonnet"
    assert agent.pick_model("sonnet", "haiku", 2, "wrote 3 chars\n\n[auto-compile]\ncompile ok") == "haiku"
    assert agent.pick_model("sonnet", "haiku", 2, "wrote 3 chars\n\n[auto-compile]\ncompile FAILED: 1") == "sonnet"


# ---------- usage report ----------

def write_log(root, when, task, events):
    d = root / ".harness" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{when:%Y%m%d-%H%M%S}.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"type": "task", "task": task, "model": "sonnet", "fast_model": "haiku"}, *events]))


def action(turn, model, out, prompt_chars):
    return {"type": "action", "turn": turn, "model": model, "prompt_chars": prompt_chars,
            "usage": {"input_tokens": 1, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": out}}


def test_usage_report(root):
    now = datetime(2026, 11, 3, 12, 0, 0)
    write_log(root, now - timedelta(hours=1), "recent run", [action(1, "sonnet", 10, 500), action(2, "haiku", 20, 900)])
    write_log(root, now - timedelta(hours=9), "old run", [action(1, "sonnet", 999, 100)])
    (root / ".harness/logs/junk.jsonl").write_text("not json")  # skipped, not a crash
    out = usage.report(root, 5, now=now)
    assert "recent run" in out and "old run" not in out
    assert "sonnetx1+haikux1" in out and "max prompt 900 chars" in out
    assert "last 5h: 1 run(s), [usage] 2 model call(s): input 2, cache write 200, cache read 100, output 30" in out
    assert usage.report(root, 0.1, now=now) == "no runs in the last 0.1h"
