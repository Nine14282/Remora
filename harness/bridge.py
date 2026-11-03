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
from datetime import datetime
from pathlib import Path

UNITY_CLI = "unity"  # name or path of the official Unity CLI; tests point this at a fake
# `unity recompile` exit codes meaning "no running Pipeline Editor for this project": 7 (error code EDITOR_NOT_RUNNING,
# seen on beta.12 and beta.15) and 12 (EDITOR_UNREACHABLE, documented in beta.15 for Editor-driving commands).
CLI_NO_EDITOR = {7, 12}
PORT_FILE = "Temp/harness-bridge.json"
COMPILE_FILE = "Temp/harness-compile.json"
CONNECT_WAIT = 10.0  # how long a normal request keeps retrying (covers an in-progress reload)
RELOAD_WAIT = 120.0  # how long to wait for the bridge after a compile-triggered domain reload
COMPILE_WAIT = 180.0  # how long a compile may take to finish
POLL = 0.5
MAX_MESSAGES = 50
CONSOLE_COUNT = 50
SHOT_FILE = "Temp/harness-screenshot.json"
SHOT_PREFIX = "screenshot saved to "
SHOT_WIDTH, SHOT_HEIGHT = 640, 360  # small on purpose: every image costs tokens on each later turn it's sent
MAX_PLAY_SECONDS = 30
PLAY_WAIT = 120.0  # Play-mode screenshot: entering Play mode (domain reload) + capture, on top of play_seconds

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


def _read_result(root: Path, rel: str):
    try:
        return json.loads((root / rel).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):  # not written yet, or mid-write
        return None


def _wait_for_result(root: Path, rel: str, before, wait: float, what: str) -> dict:
    """Poll the result file Unity writes until its finishedAtTicks differs from `before` (the result read before asking)."""
    before_ticks = before and before.get("finishedAtTicks")
    deadline = time.monotonic() + wait
    while True:
        result = _read_result(root, rel)
        if result and result.get("finishedAtTicks") != before_ticks:
            return result
        if time.monotonic() > deadline:
            raise BridgeError(f"{what} did not finish within {wait:.0f}s")
        time.sleep(POLL)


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
    if r.returncode in CLI_NO_EDITOR:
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
    return _summary(f"compile {'ok' if ok else 'FAILED'} (Unity CLI, exit {r.returncode})", errors, warnings)


def _summary(head: str, errors: list[str], warnings: list[str]) -> str:
    shown = errors + warnings
    lines = [f"{head}: {len(errors)} error(s), {len(warnings)} warning(s)", *shown[:MAX_MESSAGES]]
    if len(shown) > MAX_MESSAGES:
        lines.append(f"[{len(shown) - MAX_MESSAGES} more not shown]")
    return "\n".join(lines)


def _bridge_compile(root: Path) -> str:
    """Our bridge: refresh assets + recompile, wait for the result (and the domain reload), return a summary."""
    before = _read_result(root, COMPILE_FILE)
    request(root, "compile", timeout=120.0)
    # ponytail: assumes RequestScriptCompilation always compiles; if Unity skips it, this waits COMPILE_WAIT then errors. Detect a no-op compile (e.g. via isCompiling in ping) if that 180s stall shows up in real runs.
    result = _wait_for_result(root, COMPILE_FILE, before, COMPILE_WAIT, "compile")
    request(root, "ping", wait=RELOAD_WAIT)  # a successful compile reloads the domain; wait until the bridge is back

    messages = result.get("messages") or []
    errors = [m.get("message", "") for m in messages if m.get("type") == "error"]
    warnings = [m.get("message", "") for m in messages if m.get("type") == "warning"]
    return _summary(f"compile {'FAILED' if errors else 'ok'}", errors, warnings)


def _format_logs(entries: list[dict]) -> list[str]:
    out = []
    for e in entries:
        out.append(f"[{e.get('type')}] {e.get('message')}")
        if e.get("type") in ("Error", "Exception", "Assert") and e.get("stack"):
            out += [f"    {line}" for line in e["stack"].splitlines()]
    return out


def read_console(root: Path) -> str:
    entries = request(root.resolve(), "console", count=CONSOLE_COUNT).get("entries") or []
    return "\n".join(_format_logs(entries)) or "(console is empty since the last domain reload)"


# ---------- scene tools: thin wrappers, Unity does the work (HarnessBridge.cs) ----------

def _text(root: Path, cmd: str, **args) -> str:
    return request(root.resolve(), cmd, **args).get("text", "")


def list_hierarchy(root: Path) -> str:
    return _text(root, "hierarchy")


def create_gameobject(root: Path, name: str, parent: str) -> str:
    return _text(root, "create_gameobject", name=name, parent=parent)


def add_component(root: Path, path: str, component: str) -> str:
    return _text(root, "add_component", path=path, component=component)


def set_property(root: Path, path: str, component: str, property: str, value: str) -> str:
    return _text(root, "set_property", path=path, component=component, property=property, value=value)


def delete_gameobject(root: Path, path: str) -> str:
    return _text(root, "delete_gameobject", path=path)


def save_scene(root: Path, path: str) -> str:
    return _text(root, "save_scene", path=path)


def find_assets(root: Path, filter: str) -> str:
    return _text(root, "find_assets", filter=filter)


def screenshot(root: Path, play_seconds: int) -> str:
    """Render the main camera to a PNG (optionally after N seconds of Play mode) and copy it to .harness/screenshots/.
    The first line is SHOT_PREFIX + the copy's path, which the agent loop uses to attach the image."""
    root = root.resolve()
    if not 0 <= play_seconds <= MAX_PLAY_SECONDS:
        raise BridgeError(f"play_seconds must be 0..{MAX_PLAY_SECONDS}")
    size = {"width": SHOT_WIDTH, "height": SHOT_HEIGHT}
    if play_seconds == 0:
        result = request(root, "screenshot", **size)
    else:
        # Entering and leaving Play mode each reload the domain, so the result comes through a file, like compile.
        before = _read_result(root, SHOT_FILE)
        request(root, "screenshot", play_seconds=play_seconds, **size)
        result = _wait_for_result(root, SHOT_FILE, before, PLAY_WAIT + play_seconds, "Play-mode screenshot")
        request(root, "ping", wait=RELOAD_WAIT)
    logs = _format_logs(result.get("logs") or [])
    if result.get("error"):
        raise BridgeError("\n".join([f"screenshot failed: {result['error']}", *logs]))
    shots = root / ".harness" / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    dest = shots / f"{datetime.now():%Y%m%d-%H%M%S-%f}.png"
    shutil.copyfile(root / result["path"], dest)
    lines = [f"{SHOT_PREFIX}{dest.relative_to(root)} ({result.get('width')}x{result.get('height')})"]
    if play_seconds:
        lines += [f"console during {play_seconds}s of Play mode:", *(logs or ["(nothing logged)"])]
    return "\n".join(lines)
