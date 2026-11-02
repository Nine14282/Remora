"""Agent loop: transcript -> model -> action -> tool -> result -> repeat."""
import json
import sys
import time
from pathlib import Path

from .model import call_claude
from .tools import run_tool, tool_docs

SYSTEM = """You are a coding agent working inside a Unity 2D project. The user gives a task; you complete it by requesting actions from the harness that runs you.

You cannot call harness actions directly. They are NOT tools in your tool list, and calling them by name fails.
The only way to act is to submit your answer via StructuredOutput, once per turn:
- {{"action": "tool", "tool": "<name>", "args": {{...}}}} asks the harness to run that action. You get its result next turn.
- {{"action": "final", "text": "<short summary>"}} when the task is done or you cannot continue.

Harness actions (use as the "tool" value):
{tools}

Rules:
- Paths are relative to the project root. You cannot access anything outside it.
- Read a file before changing it. write_file replaces the whole file.
- If a tool returns "error: ...", fix the call or choose another approach.
"""


def render(transcript: list[dict]) -> str:
    # ponytail: plain tagged blocks; a file containing "</tool_result>" can confuse the model. Escape if it bites.
    return "\n\n".join(f"<{m['role']}>\n{m['content']}\n</{m['role']}>" for m in transcript)


def run(task: str, root: Path, model: str = "sonnet", max_turns: int = 20, call=call_claude) -> str:
    root = root.resolve()
    system = SYSTEM.format(tools=tool_docs())
    log_dir = root / ".harness" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl"

    def log(**event):
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

    transcript = [{"role": "user", "content": task}]
    log(type="task", task=task, model=model)
    for turn in range(1, max_turns + 1):
        action, usage = call(render(transcript), system, model=model, cwd=str(root))
        transcript.append({"role": "assistant", "content": json.dumps(action)})
        log(type="action", turn=turn, action=action, usage=usage)

        kind = action.get("action")
        if kind == "final":
            return action.get("text", "")
        if kind == "tool":
            name, args = action.get("tool"), action.get("args", {})
            print(f"[{turn}] {name} {json.dumps(args)[:120]}", file=sys.stderr)
            result = run_tool(root, name, args)
        else:
            result = 'error: "action" must be "tool" or "final"'
        print(f"    -> {result[:200]!r}", file=sys.stderr)
        transcript.append({"role": "tool_result", "content": result})
        log(type="result", turn=turn, result=result)

    return f"stopped: hit the {max_turns}-turn cap"
