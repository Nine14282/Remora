"""Tools the model can call. Every path is confined to the project root."""
import json
import os
import re
import signal
import subprocess
from pathlib import Path

from . import bridge

MAX_READ_CHARS = 30_000  # ~8-10k tokens; long-line files (embedded data) otherwise blow up the transcript
MAX_READ_LINES = 400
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


def read_file(root: Path, path: str, start_line: int = 1) -> str:
    f = safe_path(root, path)
    if not f.is_file():
        raise ToolError(f"not a file: {path}")
    lines = f.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    if start_line < 1 or start_line > max(len(lines), 1):
        raise ToolError(f"start_line must be 1..{max(len(lines), 1)} ({path} has {len(lines)} lines)")
    chunk = lines[start_line - 1:start_line - 1 + MAX_READ_LINES]
    text = "".join(chunk)
    end = start_line - 1 + len(chunk)
    if len(text) > MAX_READ_CHARS:
        return text[:MAX_READ_CHARS] + f"\n[truncated: showed first {MAX_READ_CHARS} chars of lines {start_line}-{end}; lines are very long]"
    if end < len(lines):
        text += f"\n[lines {start_line}-{end} of {len(lines)}; read_file with start_line {end + 1} for more]"
    return text


def write_file(root: Path, path: str, content: str) -> str:
    f = safe_path(root, path)
    if f.is_dir():
        raise ToolError(f"is a directory: {path}")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {path}"


AGENTS_FILE = "AGENTS.md"  # project rules: loaded into the system prompt every run, and where remember() writes
LEARNED_HEADING = "## Learned from corrections"


def remember(root: Path, rule: str) -> str:
    """Append one rule as a bullet at the end of the LEARNED_HEADING section of AGENTS.md (section created if missing)."""
    rule = " ".join(rule.split())
    if not rule:
        raise ToolError("rule is empty")
    f = safe_path(root, AGENTS_FILE)
    # ponytail: rewrites with \n line endings; keep \r\n if a CRLF AGENTS.md shows up
    lines = f.read_text(encoding="utf-8").splitlines() if f.is_file() else []
    line = f"- {rule}"
    if line in lines:
        return f"already in {AGENTS_FILE}: {rule}"
    if LEARNED_HEADING in lines:
        head = lines.index(LEARNED_HEADING)
        i = head + 1
        while i < len(lines) and not lines[i].startswith("#"):
            i += 1
        while i - 1 > head and not lines[i - 1].strip():  # before the blank lines that end the section
            i -= 1
        lines.insert(i, line)
    else:
        lines += ([""] if lines and lines[-1].strip() else []) + [LEARNED_HEADING, "", line]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"remembered in {AGENTS_FILE}: {rule}"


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
            # Build*/ only at the root: Unity build output lives there, and Assets/.../Building/ is real code.
            at_root = Path(dirpath) == root
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not (at_root and d.startswith("Build")))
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
        head = f"exit code {p.returncode}"
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out, _ = p.communicate()  # returns everything read so far, so the model sees how far it got
        head = f"error: command timed out after {BASH_TIMEOUT}s and was killed. Output so far:"
    if len(out) > MAX_BASH_OUTPUT:  # keep head and tail: errors are usually at the end
        half = MAX_BASH_OUTPUT // 2
        out = out[:half] + f"\n[... {len(out) - MAX_BASH_OUTPUT} chars cut ...]\n" + out[-half:]
    return f"{head}\n{out}"


# name -> (function, {arg: type}, needs user approval, description shown to the model)
TOOLS = {
    "read_file": (read_file, {"path": str, "start_line": (int, 1)}, False,
                  f"Read a UTF-8 text file: at most {MAX_READ_LINES} lines per call, from start_line (default 1). A longer file ends with a note giving the next start_line."),
    "list_dir": (list_dir, {"path": str}, False, "List a directory (use \".\" for the project root). Dirs end with /."),
    "grep": (grep, {"pattern": str, "path": str}, False,
             "Search file contents with a Python regex under path (file or dir, \".\" for all). Returns path:line: text."),
    "write_file": (write_file, {"path": str, "content": str}, True, "Create or fully overwrite a file."),
    "edit": (edit, {"path": str, "old": str, "new": str}, True,
             "Replace the exact text old with new in a file. old must appear exactly once."),
    "bash": (bash, {"command": str}, True,
             f"Run a shell command in the project root (non-interactive, {BASH_TIMEOUT}s timeout). Returns exit code + output."),
    "remember": (remember, {"rule": str}, True,
                 f"Save one short rule about what the user wants to {AGENTS_FILE}, under \"{LEARNED_HEADING[3:]}\". "
                 "Every later task starts with it."),
    "compile": (bridge.compile_scripts, {}, False,
                "Make the open Unity Editor import changes and recompile scripts. Returns compiler errors/warnings."),
    "console": (bridge.read_console, {}, False,
                f"Last {bridge.CONSOLE_COUNT} Unity console entries (since the last script reload)."),
    "list_hierarchy": (bridge.list_hierarchy, {}, False,
                       "List the open scene: one GameObject per line, indented by depth, with its components, local "
                       "position, and tag/layer when they aren't the defaults. A GameObject's path is its parents' names and its own name joined by / (e.g. Player/Body)."),
    "find_assets": (bridge.find_assets, {"filter": str}, False,
                    "Find assets with Unity's search syntax, e.g. \"Square t:Sprite\" or \"t:Prefab Enemy\". Returns asset "
                    "paths (Packages/ included) to use as set_property values."),
    "create_gameobject": (bridge.create_gameobject, {"name": str, "parent": str}, True,
                          "Create an empty GameObject at local position 0,0,0. parent is a GameObject path, or \"\" for the scene root."),
    "add_component": (bridge.add_component, {"path": str, "component": str}, True,
                      "Add a component by type name, e.g. SpriteRenderer, BoxCollider2D, Rigidbody2D, or a compiled script's class name."),
    "set_property": (bridge.set_property, {"path": str, "component": str, "property": str, "value": str}, True,
                     "Set a serialized property. property is the serialized name, e.g. Transform: m_LocalPosition, m_LocalScale, "
                     "m_LocalRotation (euler x,y,z); SpriteRenderer: m_Sprite, m_Color. A wrong name returns the valid ones. "
                     "Use component \"GameObject\" for the object itself: m_Name, m_TagString (e.g. \"Player\"; must be an existing tag), "
                     "m_Layer (number or layer name), m_IsActive (true/false). "
                     "value is always a string: \"5\", \"1.5\", \"true\", \"x,y,z\", a color (\"red\", \"#FF0000\" or \"r,g,b,a\" in 0-1), "
                     "an enum name, an asset path from find_assets for a reference, or \"scene:<GameObject path>\" to reference an "
                     "object in the open scene (a Transform, GameObject or component field)."),
    "delete_gameobject": (bridge.delete_gameobject, {"path": str}, True,
                          "Delete a GameObject and its children from the open scene (undoable in the Editor)."),
    "save_scene": (bridge.save_scene, {"path": str}, True,
                   "Save the open scene. path \"\" saves it where it already is; an untitled scene needs a path under Assets/ "
                   "ending in .unity (e.g. Assets/Scenes/Main.unity). Won't overwrite a different scene."),
    "screenshot": (bridge.screenshot, {"play_seconds": int}, False,
                   "Render the main camera and show you the image. play_seconds 0: the scene as it is now. "
                   f"1-{bridge.MAX_PLAY_SECONDS}: enter Play mode, wait that long, capture, leave Play mode "
                   "(also returns what the console logged)."),
}


def _arg(t) -> tuple[type, bool, object]:
    """A spec value is a type (required arg) or (type, default) (optional arg). Returns (type, required, default)."""
    return (t, True, None) if not isinstance(t, tuple) else (t[0], False, t[1])


def tool_docs() -> str:
    # Shown as StructuredOutput payloads, not name(args): call syntax makes the model try to call them natively.
    return "\n".join(
        f'- "tool": "{name}", "args": {{{", ".join(f"{json.dumps(a)}: <{_arg(t)[0].__name__}{'' if _arg(t)[1] else ', optional'}>" for a, t in spec.items())}}}'
        + f"\n  {desc}{' [needs user approval]' if ask else ''}"
        for name, (_, spec, ask, desc) in TOOLS.items()
    )


def run_tool(root: Path, name, args, approve=None) -> str:
    """Validate and run one tool call. Never raises: failures come back as 'error: ...' text for the model.

    approve(name, args) -> (ok, feedback) is asked before any tool that changes things.
    """
    if not isinstance(name, str) or name not in TOOLS:  # a list/dict name would raise TypeError on lookup
        return f"error: unknown tool {name!r}. Available: {', '.join(TOOLS)}"
    fn, spec, needs_approval, _ = TOOLS[name]
    if not isinstance(args, dict):
        return "error: args must be an object"
    types = {a: _arg(t) for a, t in spec.items()}
    missing = [a for a, (_, required, _) in types.items() if required and a not in args]
    extra = [a for a in args if a not in spec]
    wrong = [a for a, (t, _, _) in types.items() if a in args and not isinstance(args[a], t)]
    if missing or extra or wrong:
        return f"error: bad args for {name}: missing={missing} unexpected={extra} wrong_type={wrong}"
    args = {**{a: default for a, (_, required, default) in types.items() if not required}, **args}
    if needs_approval:
        ok, feedback = approve(name, args) if approve else (False, "")
        if not ok:
            return "denied by user" + (f": {feedback}" if feedback else "")
    try:
        return fn(root, **args)
    except (ToolError, bridge.BridgeError, OSError, ValueError) as e:  # ValueError covers UnicodeDecodeError and null bytes in paths
        return f"error: {e}"
