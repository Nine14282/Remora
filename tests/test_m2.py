"""Bridge client tests against a fake Unity that speaks the same protocol as unity-bridge/Editor/HarnessBridge.cs."""
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from harness import bridge
from harness.tools import run_tool


class FakeUnity:
    """One JSON line in, one JSON line out per connection. A clean compile 'reloads': port file gone, new port."""

    def __init__(self, root: Path, compile_messages=(), reload_seconds=0.6):
        self.root = root
        self.compile_messages = list(compile_messages)
        self.reload_seconds = reload_seconds
        self.logs = []
        self.ports = []
        self.sock = None
        (root / "Temp").mkdir(exist_ok=True)
        self.start()

    def start(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.sock.settimeout(0.1)
        port = self.sock.getsockname()[1]
        self.ports.append(port)
        (self.root / bridge.PORT_FILE).write_text(json.dumps({"port": port, "pid": 1}))
        threading.Thread(target=self.serve, args=(self.sock,), daemon=True).start()

    def stop(self):
        (self.root / bridge.PORT_FILE).unlink(missing_ok=True)
        self.sock.close()

    def serve(self, sock):
        while True:
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                req = json.loads(conn.makefile().readline())
                conn.sendall((json.dumps(self.handle(req)) + "\n").encode())

    def handle(self, req):
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "data": {"unityVersion": "fake", "isCompiling": False}}
        if cmd == "compile":
            threading.Thread(target=self.do_compile, daemon=True).start()
            return {"ok": True, "data": {}}
        if cmd == "console":
            return {"ok": True, "data": {"entries": self.logs[-req.get("count", 50):]}}
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    def do_compile(self):
        time.sleep(0.2)
        reload = not any(m["type"] == "error" for m in self.compile_messages)  # success -> domain reload
        # Stop before publishing the result: real Unity runs compilationFinished and the reload back to back on
        # the main thread, which is the only thread that answers requests, so nothing is answered in between.
        if reload:
            self.stop()
        result = {"finishedAtTicks": time.time_ns(), "messages": self.compile_messages}
        (self.root / bridge.COMPILE_FILE).write_text(json.dumps(result))
        if reload:
            time.sleep(self.reload_seconds)
            self.start()

    def close(self):
        self.sock.close()


ERR = {"type": "error", "file": "Assets/P.cs", "line": 5, "column": 9,
       "message": "Assets/P.cs(5,9): error CS1002: ; expected"}
WARN = {"type": "warning", "file": "Assets/P.cs", "line": 2, "column": 1,
        "message": "Assets/P.cs(2,1): warning CS0168: unused variable"}


@pytest.fixture(autouse=True)
def fast_bridge(monkeypatch):
    """Shrink waits and never call a real `unity` CLI installed on this machine."""
    monkeypatch.setattr(bridge, "CONNECT_WAIT", 1.0)
    monkeypatch.setattr(bridge, "RELOAD_WAIT", 5.0)
    monkeypatch.setattr(bridge, "COMPILE_WAIT", 3.0)
    monkeypatch.setattr(bridge, "POLL", 0.05)
    monkeypatch.setattr(bridge, "UNITY_CLI", "no-such-unity-cli")


@pytest.fixture
def unity(root):
    """Factory: start a FakeUnity for `root`; every one started is closed after the test."""
    started = []

    def make(compile_messages=()):
        fake = FakeUnity(root, compile_messages)
        started.append(fake)
        return fake

    yield make
    for fake in started:
        fake.close()


def must_not_ask(name, args):
    pytest.fail(f"asked approval for {name}")


# ---------- our bridge ----------

def test_compile_errors_are_reported(root, unity):
    unity([WARN, ERR])
    assert run_tool(root, "compile", {}).splitlines() == [
        "compile FAILED: 1 error(s), 1 warning(s)",
        ERR["message"],  # errors first
        WARN["message"],
    ]


def test_clean_compile_survives_domain_reload(root, unity):
    fake = unity([])
    assert run_tool(root, "compile", {}) == "compile ok: 0 error(s), 0 warning(s)"
    assert len(fake.ports) == 2  # bridge restarted on a new port
    assert bridge.request(root, "ping")["unityVersion"] == "fake"  # and is reachable there


def test_second_compile_waits_for_new_result(root, unity):
    fake = unity([ERR])
    run_tool(root, "compile", {})
    fake.compile_messages = [WARN]
    assert run_tool(root, "compile", {}).startswith("compile ok: 0 error(s), 1 warning(s)")


def test_console(root, unity):
    fake = unity()
    assert "console is empty" in run_tool(root, "console", {})
    fake.logs = [
        {"type": "Log", "message": "hello", "stack": "at A"},
        {"type": "Error", "message": "boom", "stack": "at B\nat C"},
    ]
    assert run_tool(root, "console", {}) == "[Log] hello\n[Error] boom\n    at B\n    at C"


def test_unity_not_running(root):
    start = time.monotonic()
    r = run_tool(root, "compile", {})
    assert r.startswith("error: Unity not reachable"), r
    assert time.monotonic() - start < 3


def test_stale_port_file(root):
    (root / "Temp").mkdir()
    s = socket.create_server(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens there any more, like after a Unity crash
    (root / bridge.PORT_FILE).write_text(json.dumps({"port": port}))
    assert run_tool(root, "console", {}).startswith("error: Unity not reachable")


def test_unity_error_reply(root, unity):
    unity()
    with pytest.raises(bridge.BridgeError, match="unknown cmd: nope"):
        bridge.request(root, "nope")


def test_bridge_tools_need_no_approval_and_no_args(root, unity):
    unity()
    run_tool(root, "console", {}, approve=must_not_ask)
    assert "bad args" in run_tool(root, "console", {"count": 5})


# ---------- Unity CLI: default compile backend; exit 7 (no Pipeline Editor) falls back to our bridge ----------

@pytest.fixture
def fake_cli(tmp_path):
    """Install a fake `unity` that records its argv, prints the envelope as JSON, and exits with exit_code.
    Returns the path its argv gets written to. (`fast_bridge` restores UNITY_CLI afterwards.)"""
    argv_log = tmp_path / "argv.json"

    def install(exit_code, envelope):
        script = tmp_path / "fake-unity"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"open({str(argv_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            f"print({json.dumps(envelope)!r})\n"
            f"sys.exit({exit_code})\n"
        )
        script.chmod(0o755)
        bridge.UNITY_CLI = str(script)
        return argv_log

    return install


def test_cli_ok_is_default(root, fake_cli):
    argv_log = fake_cli(0, {"success": True, "command": "recompile", "data": {}, "errors": [], "warnings": []})
    assert run_tool(root, "compile", {}) == "compile ok (Unity CLI, exit 0): 0 error(s), 0 warning(s)"
    argv = json.loads(argv_log.read_text())
    assert argv[:3] == ["recompile", "--project-path", str(root.resolve())]
    assert "--non-interactive" in argv


def test_cli_compile_errors(root, fake_cli):
    # shape captured from a real `unity recompile --format json` (Unity 6000.4, CLI beta.12)
    fake_cli(6, {"success": False, "command": "recompile", "data": {
        "status": "completed", "failed": True, "compilationFailed": True,
        "errors": [{"type": "compile-error", "raw": ERR["message"], "file": "Assets/P.cs", "line": 3,
                    "column": 5, "code": "CS1002", "message": "; expected"}],
        "warnings": [{"raw": WARN["message"]}]},
        "errors": [{"code": "CS1002", "message": "; expected"}]})  # short copy of data.errors: not counted twice
    assert run_tool(root, "compile", {}).splitlines() == [
        "compile FAILED (Unity CLI, exit 6): 1 error(s), 1 warning(s)",
        ERR["message"],
        WARN["message"],
    ]


def test_cli_level_error_without_compile_data(root, fake_cli):
    fake_cli(1, {"success": False, "command": "recompile", "data": None,
                 "errors": [{"code": "TIMEOUT", "message": "recompile timed out"}]})
    assert run_tool(root, "compile", {}).splitlines() == [
        "compile FAILED (Unity CLI, exit 1): 1 error(s), 0 warning(s)",
        "recompile timed out",
    ]


def test_cli_no_editor_falls_back_to_bridge(root, fake_cli, unity):
    fake_cli(7, {"success": False, "data": None, "errors": [{"code": "COMMAND_FAILED", "message": "No Pipeline instance"}]})
    unity([ERR])
    assert run_tool(root, "compile", {}).splitlines()[0] == "compile FAILED: 1 error(s), 0 warning(s)"


def test_cli_no_editor_and_no_bridge(root, fake_cli):
    fake_cli(7, {"success": False, "data": None, "errors": []})
    assert run_tool(root, "compile", {}).startswith("error: Unity not reachable")


def test_cli_garbage_output(root, tmp_path):
    script = tmp_path / "fake-unity"
    script.write_text("#!/bin/sh\necho oops >&2\nexit 1\n")
    script.chmod(0o755)
    bridge.UNITY_CLI = str(script)
    assert "unparseable output (exit 1): oops" in run_tool(root, "compile", {})
