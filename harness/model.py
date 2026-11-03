"""Model backend: run the Claude Code CLI headless and return one structured action."""
import base64
import json
import subprocess
from pathlib import Path

from .tools import TOOLS

# Top level must be a plain object: with a top-level oneOf the CLI silently returns no structured_output.
ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"enum": ["tool", "final"]},
        "tool": {"enum": list(TOOLS)},  # also tells the model these names are values, not callable tools
        "args": {"type": "object"},
        "text": {"type": "string"},
    },
    "required": ["action"],
    "additionalProperties": False,
    "if": {"properties": {"action": {"const": "tool"}}},
    "then": {"required": ["tool", "args"]},
    "else": {"required": ["text"]},
}


class ModelError(Exception):
    pass


def call_claude(prompt: str, system: str, model: str = "sonnet", cwd: str = ".", timeout: int = 300, images=()):
    """Return (action dict, usage dict). Raises ModelError on any CLI/model failure.

    images: PNG paths sent after the prompt text. Images only go in through `--input-format stream-json`, and the CLI
    then requires `--output-format stream-json` (+ --verbose); the last `result` event has the same fields as json."""
    cmd = [
        "claude", "-p", "--safe-mode", "--tools", "", "--model", model,
        "--no-session-persistence", "--system-prompt", system, "--json-schema", json.dumps(ACTION_SCHEMA),
    ]
    if images:
        cmd += ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        try:
            content = [{"type": "text", "text": prompt}] + [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.b64encode(Path(p).read_bytes()).decode()}}
                for p in images]
        except OSError as e:
            raise ModelError(f"could not read image: {e}")
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    else:
        cmd += ["--output-format", "json"]
        stdin = prompt
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    except FileNotFoundError:
        raise ModelError("claude CLI not found on PATH")
    except subprocess.TimeoutExpired:
        raise ModelError(f"claude timed out after {timeout}s")

    try:
        if images:
            out = next(e for e in map(json.loads, reversed(r.stdout.splitlines())) if e.get("type") == "result")
        else:
            out = json.loads(r.stdout)
    except (json.JSONDecodeError, StopIteration):
        detail = (r.stderr or r.stdout).strip()[:500]
        raise ModelError(f"unparseable CLI output (exit {r.returncode}): {detail}")

    if out.get("is_error") or out.get("subtype") != "success":
        raise ModelError(f"{out.get('subtype')}: {out.get('result') or out.get('api_error_status')}")
    action = out.get("structured_output")
    if not isinstance(action, dict):
        raise ModelError("result has no structured_output")
    return action, out.get("usage", {})
