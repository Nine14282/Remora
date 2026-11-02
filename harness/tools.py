"""Tools the model can call. Every path is confined to the project root."""
from pathlib import Path

MAX_READ_CHARS = 100_000
MAX_LIST_ENTRIES = 500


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


# name -> (function, {arg: type}, description shown to the model)
TOOLS = {
    "read_file": (read_file, {"path": str}, "Read a UTF-8 text file."),
    "write_file": (write_file, {"path": str, "content": str}, "Create or fully overwrite a file."),
    "list_dir": (list_dir, {"path": str}, "List a directory (use \".\" for the project root). Dirs end with /."),
}


def tool_docs() -> str:
    return "\n".join(
        f"- {name}({', '.join(spec)}): {desc}" for name, (_, spec, desc) in TOOLS.items()
    )


def run_tool(root: Path, name, args) -> str:
    """Validate and run one tool call. Never raises: failures come back as 'error: ...' text for the model."""
    if name not in TOOLS:
        return f"error: unknown tool {name!r}. Available: {', '.join(TOOLS)}"
    fn, spec, _ = TOOLS[name]
    if not isinstance(args, dict):
        return "error: args must be an object"
    missing = [a for a in spec if a not in args]
    extra = [a for a in args if a not in spec]
    wrong = [a for a, t in spec.items() if a in args and not isinstance(args[a], t)]
    if missing or extra or wrong:
        return f"error: bad args for {name}: missing={missing} unexpected={extra} wrong_type={wrong}"
    try:
        return fn(root, **args)
    except (ToolError, OSError) as e:
        return f"error: {e}"

