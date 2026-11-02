"""M3: automatic compile after a .cs write/edit, with a cap on fix attempts."""
from harness import agent, bridge
from harness.agent import run

OK = "compile ok: 0 error(s), 0 warning(s)"
FAIL = "compile FAILED: 1 error(s), 0 warning(s)\nAssets/P.cs(3,5): error CS1002: ; expected"


def fake_compiler(*reports):
    """Returns the reports in order (the last one repeats); an Exception is raised instead of returned."""
    calls = []

    def compiler(root):
        r = reports[min(len(calls), len(reports) - 1)]
        calls.append(root)
        if isinstance(r, Exception):
            raise r
        return r

    return compiler, calls


def write(path, content="x"):
    return {"action": "tool", "tool": "write_file", "args": {"path": path, "content": content}}


FINAL = {"action": "final", "text": "done"}


def test_cs_write_compiles_and_result_reaches_model(root, yes, fake_model):
    call, prompts = fake_model([write("Assets/P.cs"), FINAL])
    compiler, calls = fake_compiler(FAIL)
    run("t", root, call=call, approve=yes, compiler=compiler)
    assert len(calls) == 1
    assert f"wrote 1 chars to Assets/P.cs\n\n[auto-compile]\n{FAIL}" in prompts[1]


def test_no_compile_for_other_files_or_failed_writes(root, fake_model, yes):
    edit_missing = {"action": "tool", "tool": "edit", "args": {"path": "Assets/Nope.cs", "old": "a", "new": "b"}}
    call, prompts = fake_model([write("notes.txt"), write("Assets/Denied.cs"), edit_missing, FINAL])
    compiler, calls = fake_compiler(OK)
    approvals = iter([(True, ""), (False, ""), (True, "")])
    run("t", root, call=call, approve=lambda n, a: next(approvals), compiler=compiler)
    assert calls == []
    assert "[auto-compile]" not in prompts[-1]


def test_model_fixes_its_error(root, yes, fake_model):
    call, prompts = fake_model([write("Assets/P.cs", "bad"), write("Assets/P.cs", "good"), FINAL])
    compiler, calls = fake_compiler(FAIL, OK)
    assert run("t", root, call=call, approve=yes, compiler=compiler) == "done"
    assert prompts[2].endswith(f"[auto-compile]\n{OK}\n</tool_result>")


def test_stops_after_max_fix_attempts(root, yes, fake_model):
    attempts = agent.MAX_FIX_ATTEMPTS + 1
    call, prompts = fake_model([write("Assets/P.cs")] * (attempts + 5))
    compiler, calls = fake_compiler(FAIL)
    r = run("t", root, call=call, approve=yes, compiler=compiler, max_turns=50)
    assert r.startswith(f"stopped: scripts still fail to compile after {agent.MAX_FIX_ATTEMPTS} fix attempts")
    assert FAIL in r
    assert len(calls) == attempts


def test_ok_compile_resets_the_count(root, yes, fake_model):
    n = agent.MAX_FIX_ATTEMPTS
    call, _ = fake_model([write("Assets/P.cs")] * (2 * n + 1) + [FINAL])
    compiler, _ = fake_compiler(*([FAIL] * n + [OK] + [FAIL] * n))
    assert run("t", root, call=call, approve=yes, compiler=compiler, max_turns=50) == "done"


def test_unity_not_reachable_turns_auto_compile_off(root, yes, fake_model):
    call, prompts = fake_model([write("Assets/A.cs"), write("Assets/B.cs"), FINAL])
    compiler, calls = fake_compiler(bridge.BridgeError(bridge.NOT_REACHABLE))
    run("t", root, call=call, approve=yes, compiler=compiler)
    assert len(calls) == 1
    assert "Auto-compile is off for the rest of this run." in prompts[1]
    assert prompts[2].endswith("wrote 1 chars to Assets/B.cs\n</tool_result>")


def test_other_bridge_error_keeps_auto_compile_on(root, yes, fake_model):
    call, prompts = fake_model([write("Assets/A.cs"), write("Assets/B.cs"), FINAL])
    compiler, calls = fake_compiler(bridge.BridgeError("compile did not finish within 180s"), OK)
    run("t", root, call=call, approve=yes, compiler=compiler)
    assert len(calls) == 2
    assert "[auto-compile]\nerror: compile did not finish within 180s" in prompts[1]
