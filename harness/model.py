"""Model backend: run the Claude Code CLI headless and return one structured action."""
import json
import subprocess

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"enum": ["tool", "final"]},
        "tool": {"type": "string"},
        "args": {"type": "object"},
        "text": {"type": "string"},
    },
    "required": ["action"],
}


class ModelError(Exception):
    pass


def call_claude(prompt: str, system: str, model: str = "sonnet", cwd: str = ".", timeout: int = 300):
    """Return (action dict, usage dict). Raises ModelError on any CLI/model failure."""
    cmd = [
        "claude", "-p", "--safe-mode", "--tools", "", "--model", model,
        "--no-session-persistence", "--system-prompt", system,
        "--output-format", "json", "--json-schema", json.dumps(ACTION_SCHEMA),
    ]
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    except FileNotFoundError:
        raise ModelError("claude CLI not found on PATH")
    except subprocess.TimeoutExpired:
        raise ModelError(f"claude timed out after {timeout}s")

    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        detail = (r.stderr or r.stdout).strip()[:500]
        raise ModelError(f"unparseable CLI output (exit {r.returncode}): {detail}")

    if out.get("is_error") or out.get("subtype") != "success":
        raise ModelError(f"{out.get('subtype')}: {out.get('result') or out.get('api_error_status')}")
    action = out.get("structured_output")
    if not isinstance(action, dict):
        raise ModelError("result has no structured_output")
    return action, out.get("usage", {})
