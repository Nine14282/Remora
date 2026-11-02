"""Unity backends for the compile/console tools.

compile: official Unity CLI (`unity recompile`, needs Unity 6+ with the Pipeline package) by default;
falls back to our own bridge when the CLI is missing or finds no Pipeline Editor for this project.
console: our bridge only (the Unity CLI's `unity logs` reads the Hub log in beta.12, not the Editor console).

Our bridge (unity-bridge/ package): one request per TCP connection, one JSON line each way.
The port changes on every domain reload, so it is re-read from Temp/harness-bridge.json
on each attempt; a missing file or refused connection means "Unity is reloading" and is retried.
"""
import json
import shutil
import socket
import subprocess
import time
from pathlib import Path

UNITY_CLI = "unity"  # name or path of the official Unity CLI; tests point this at a fake
CLI_NO_EDITOR = 7  # `unity recompile` exit code: no running Pipeline Editor for this project
PORT_FILE = "Temp/harness-bridge.json"
COMPILE_FILE = "Temp/harness-compile.json"
CONNECT_WAIT = 10.0  # how long a normal request keeps retrying (covers an in-progress reload)
RELOAD_WAIT = 120.0  # how long to wait for the bridge after a compile-triggered domain reload
COMPILE_WAIT = 180.0  # how long a compile may take to finish
POLL = 0.5
MAX_MESSAGES = 50
CONSOLE_COUNT = 50

NOT_REACHABLE = (
    "Unity not reachable. Open this project in the Unity Editor and keep it running, with either "
    "the Unity Pipeline package (Unity 6+, used by the `unity` CLI) or the com.maybesomeharness.bridge package installed."
)


class BridgeError(Exception):
    pass


def _request_once(root: Path, cmd: str, timeout: float, args: dict):
    port = json.loads((root / PORT_FILE).read_text(encoding="utf-8"))["port"]
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.settimeout(timeout)
        s.sendall((json.dumps({"cmd": cmd, **args}) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    if not data:
        raise ConnectionResetError("bridge closed the connection without answering")
    reply = json.loads(data)
    if not reply.get("ok"):
        raise BridgeError(f"Unity: {reply.get('error')}")
    return reply.get("data", {})


def request(root: Path, cmd: str, wait: float | None = None, timeout: float = 60.0, **args):
    """Send one command. Retries while Unity is unreachable or reloading, for up to `wait` seconds (default CONNECT_WAIT)."""
    deadline = time.monotonic() + (CONNECT_WAIT if wait is None else wait)
    delay = 0.2
    while True:
        try:
            return _request_once(root, cmd, timeout, args)
        except (FileNotFoundError, ConnectionError, json.JSONDecodeError, KeyError):
            if time.monotonic() + delay > deadline:
                raise BridgeError(NOT_REACHABLE)
            time.sleep(delay)
            delay = min(delay * 2, 2.0)
        except socket.timeout:
            raise BridgeError(f"Unity did not answer {cmd!r} within {timeout:.0f}s")


def _read_compile_result(root: Path):
    try:
        return json.loads((root / COMPILE_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):  # not written yet, or mid-write
        return None


def compile_scripts(root: Path) -> str:
    """Recompile and return a summary: Unity CLI first, our bridge if the CLI can't reach a Pipeline Editor."""
    root = root.resolve()
    result = _cli_recompile(root)
    return result if result is not None else _bridge_compile(root)


def _cli_recompile(root: Path) -> str | None:
    """Run `unity recompile`. Returns None when the caller should fall back to the bridge."""
    exe = shutil.which(UNITY_CLI)
    if not exe:
        return None
    cmd = [exe, "recompile", "--project-path", str(root), "--timeout", str(int(COMPILE_WAIT)),
           "--format", "json", "--no-banner", "--non-interactive", "--no-color"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=COMPILE_WAIT + 30, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise BridgeError(f"unity recompile did not finish within {COMPILE_WAIT + 30:.0f}s")
    if r.returncode == CLI_NO_EDITOR:
        return None
    try:
        env = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise BridgeError(f"unity recompile: unparseable output (exit {r.returncode}): {(r.stderr or r.stdout).strip()[:500]}")

    # Compile errors live in data.errors[] ({raw: "file(line,col): error CS....: msg", file, line, ...}).
    # The top-level errors[] is either empty, a copy of them without file/line ({code, message}), or a CLI-level
    # failure, so it's only used when data has no list. Seen with Unity 6000.4 + CLI beta.12.
    data = env.get("data") or {}
    ok = r.returncode == 0 and env.get("success") is True
    errors = [e.get("raw") or e.get("message", "") for e in data.get("errors") or env.get("errors") or []]
    warnings = [w.get("raw") or w.get("message", "") for w in data.get("warnings") or env.get("warnings") or []]
    lines = [f"compile {'ok' if ok else 'FAILED'} (Unity CLI, exit {r.returncode}): "
             f"{len(errors)} error(s), {len(warnings)} warning(s)"]
    shown = errors + warnings
    lines += shown[:MAX_MESSAGES]
    if len(shown) > MAX_MESSAGES:
        lines.append(f"[{len(shown) - MAX_MESSAGES} more not shown]")
    return "\n".join(lines)


def _bridge_compile(root: Path) -> str:
    """Our bridge: refresh assets + recompile, wait for the result (and the domain reload), return a summary."""
    before = _read_compile_result(root)
    before_ticks = before and before.get("finishedAtTicks")
    request(root, "compile", timeout=120.0)

    # ponytail: assumes RequestScriptCompilation always compiles; if Unity skips it, this waits COMPILE_WAIT then errors.
    deadline = time.monotonic() + COMPILE_WAIT
    while True:
        result = _read_compile_result(root)
        if result and result.get("finishedAtTicks") != before_ticks:
            break
        if time.monotonic() > deadline:
            raise BridgeError(f"compile did not finish within {COMPILE_WAIT:.0f}s")
        time.sleep(POLL)

    request(root, "ping", wait=RELOAD_WAIT)  # a successful compile reloads the domain; wait until the bridge is back

    messages = result.get("messages") or []
    errors = [m for m in messages if m.get("type") == "error"]
    warnings = [m for m in messages if m.get("type") == "warning"]
    lines = [f"compile {'FAILED' if errors else 'ok'}: {len(errors)} error(s), {len(warnings)} warning(s)"]
    shown = errors + warnings
    lines += [m.get("message", "") for m in shown[:MAX_MESSAGES]]
    if len(shown) > MAX_MESSAGES:
        lines.append(f"[{len(shown) - MAX_MESSAGES} more not shown]")
    return "\n".join(lines)


def read_console(root: Path) -> str:
    entries = request(root.resolve(), "console", count=CONSOLE_COUNT).get("entries") or []
    if not entries:
        return "(console is empty since the last domain reload)"
    out = []
    for e in entries:
        out.append(f"[{e.get('type')}] {e.get('message')}")
        if e.get("type") in ("Error", "Exception", "Assert") and e.get("stack"):
            out += [f"    {line}" for line in e["stack"].splitlines()]
    return "\n".join(out)
