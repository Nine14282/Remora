"""Tools the model can call. Every path is confined to the project root."""
import os
import re
import signal
import subprocess
from pathlib import Path

from . import bridge

MAX_READ_CHARS = 100_000
MAX_LIST_ENTRIES = 500
MAX_GREP_MATCHES = 200
MAX_GREP_FILE_BYTES = 2_000_000
MAX_BASH_OUTPUT = 30_000
BASH_TIMEOUT = 120
# Unity/IDE build output and our own logs: huge and never useful to search.
SKIP_DIRS = {".git", ".harness", ".venv", "Library", "Temp", "Logs", "obj", "Build", "Builds", "node_modules"}


class ToolError(Exception):
    pass


def safe_path(root: Path, p: str) -> Path:
    """Resolve p against root; reject anything (incl. via symlinks) that lands outside root."""
    root = root.resolve()
    full = (root / p).resolve()
    if not full.is_relative_to(root):
        raise ToolError(f"path is outside the project root: {p}")
    return full


def read_file(root: Path, path: str) -> str:
    f = safe_path(root, path)
    if not f.is_file():
        raise ToolError(f"not a file: {path}")
    text = f.read_text(encoding="utf-8", errors="replace")
    if len(text) > MAX_READ_CHARS:
        return text[:MAX_READ_CHARS] + f"\n[truncated: file is {len(text)} chars, showed first {MAX_READ_CHARS}]"
    return text


def write_file(root: Path, path: str, content: str) -> str:
    f = safe_path(root, path)
    if f.is_dir():
        raise ToolError(f"is a directory: {path}")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {path}"


def list_dir(root: Path, path: str) -> str:
    d = safe_path(root, path)
    if not d.is_dir():
        raise ToolError(f"not a directory: {path}")
    names = sorted(e.name + ("/" if e.is_dir() else "") for e in d.iterdir())
    if len(names) > MAX_LIST_ENTRIES:
        return "\n".join(names[:MAX_LIST_ENTRIES]) + f"\n[truncated: {len(names)} entries]"
    return "\n".join(names) or "(empty)"


def edit(root: Path, path: str, old: str, new: str) -> str:
    f = safe_path(root, path)
    if not f.is_file():
        raise ToolError(f"not a file: {path}")
    if not old:
        raise ToolError("old must not be empty (use write_file to create a file)")
    # ponytail: universal newlines, so a CRLF file comes back LF after an edit. Preserve endings if Windows users hit it.
    text = f.read_text(encoding="utf-8")
    count = text.count(old)
    if count == 0:
        raise ToolError(f"old text not found in {path}; read the file and copy the exact text, whitespace included")
    if count > 1:
        raise ToolError(f"old text matches {count} places in {path}; include more surrounding lines so it is unique")
    f.write_text(text.replace(old, new, 1), encoding="utf-8")
    return f"edited {path}"


def grep(root: Path, pattern: str, path: str) -> str:
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ToolError(f"bad regex: {e}")
    base = safe_path(root, path)
    root = root.resolve()
    files = [base] if base.is_file() else []
    if base.is_dir():
        for dirpath, dirnames, filenames in os.walk(base):  # does not follow dir symlinks
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            files += [Path(dirpath, n) for n in sorted(filenames)]
    elif not files:
        raise ToolError(f"no such file or directory: {path}")

    out = []
    for f in files:
        if not f.resolve().is_relative_to(root) or not f.is_file():  # symlinked file pointing outside
            continue
        data = f.read_bytes() if f.stat().st_size <= MAX_GREP_FILE_BYTES else b""
        if b"\0" in data[:1024]:  # binary
            continue
        rel = f.relative_to(root)
        for i, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            if rx.search(line):
                out.append(f"{rel}:{i}: {line[:300]}")
                if len(out) >= MAX_GREP_MATCHES:
                    return "\n".join(out) + f"\n[stopped at {MAX_GREP_MATCHES} matches; narrow the pattern or path]"
    return "\n".join(out) or "(no matches)"


def bash(root: Path, command: str) -> str:
    # New session so a timeout kills the whole process group, incl. background children
    # that would otherwise keep the pipes open and hang us.
    p = subprocess.Popen(
        command, shell=True, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
    )
    try:
        out, _ = p.communicate(timeout=BASH_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise ToolError(f"command timed out after {BASH_TIMEOUT}s and was killed")
    if len(out) > MAX_BASH_OUTPUT:  # keep head and tail: errors are usually at the end
        half = MAX_BASH_OUTPUT // 2
        out = out[:half] + f"\n[... {len(out) - MAX_BASH_OUTPUT} chars cut ...]\n" + out[-half:]
    return f"exit code {p.returncode}\n{out}"


# name -> (function, {arg: type}, needs user approval, description shown to the model)
TOOLS = {
    "read_file": (read_file, {"path": str}, False, "Read a UTF-8 text file."),
    "list_dir": (list_dir, {"path": str}, False, "List a directory (use \".\" for the project root). Dirs end with /."),
    "grep": (grep, {"pattern": str, "path": str}, False,
             "Search file contents with a Python regex under path (file or dir, \".\" for all). Returns path:line: text."),
    "write_file": (write_file, {"path": str, "content": str}, True, "Create or fully overwrite a file."),
    "edit": (edit, {"path": str, "old": str, "new": str}, True,
             "Replace the exact text old with new in a file. old must appear exactly once."),
    "bash": (bash, {"command": str}, True,
             f"Run a shell command in the project root (non-interactive, {BASH_TIMEOUT}s timeout). Returns exit code + output."),
    "compile": (bridge.compile_scripts, {}, False,
                "Make the open Unity Editor import changes and recompile scripts. Returns compiler errors/warnings."),
    "console": (bridge.read_console, {}, False,
                f"Last {bridge.CONSOLE_COUNT} Unity console entries (since the last script reload)."),
}


def tool_docs() -> str:
    # Shown as StructuredOutput payloads, not name(args): call syntax makes the model try to call them natively.
    return "\n".join(
        f'- "tool": "{name}", "args": {{{", ".join(f"{a!r}: <{t.__name__}>" for a, t in spec.items())}}}'.replace("'", '"')
        + f"\n  {desc}{' [needs user approval]' if ask else ''}"
        for name, (_, spec, ask, desc) in TOOLS.items()
    )


def run_tool(root: Path, name, args, approve=None) -> str:
    """Validate and run one tool call. Never raises: failures come back as 'error: ...' text for the model.

    approve(name, args) -> (ok, feedback) is asked before any tool that changes things.
    """
    if name not in TOOLS:
        return f"error: unknown tool {name!r}. Available: {', '.join(TOOLS)}"
    fn, spec, needs_approval, _ = TOOLS[name]
    if not isinstance(args, dict):
        return "error: args must be an object"
    missing = [a for a in spec if a not in args]
    extra = [a for a in args if a not in spec]
    wrong = [a for a, t in spec.items() if a in args and not isinstance(args[a], t)]
    if missing or extra or wrong:
        return f"error: bad args for {name}: missing={missing} unexpected={extra} wrong_type={wrong}"
    if needs_approval:
        ok, feedback = approve(name, args) if approve else (False, "")
        if not ok:
            return "denied by user" + (f": {feedback}" if feedback else "")
    try:
        return fn(root, **args)
    except (ToolError, bridge.BridgeError, OSError, UnicodeDecodeError) as e:
        return f"error: {e}"
