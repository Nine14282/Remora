"""Agent loop: transcript -> model -> action -> tool -> result -> repeat."""
import json
import sys
import time
from pathlib import Path

from .model import call_claude
from .tools import run_tool, tool_docs

SYSTEM = """You are a coding agent working inside a Unity 2D project. The user gives a task; you complete it by requesting actions from the harness that runs you.

IMPORTANT: Your ONLY tool is StructuredOutput. You have no Bash, Grep, Read, Write, Edit, Glob or any other tool,
and calling any tool other than StructuredOutput fails. Each turn, call StructuredOutput exactly once with one of:
- {{"action": "tool", "tool": "<name>", "args": {{...}}}} asks the harness to run that action. You get its result next turn.
- {{"action": "final", "text": "<short summary>"}} when the task is done or you cannot continue.

Harness actions. These are values for the "tool" and "args" fields inside StructuredOutput, NOT tools you can call:
{tools}

Rules:
- Paths are relative to the project root. You cannot access anything outside it.
- Read a file before changing it. To change an existing file, prefer edit over write_file (write_file replaces the whole file).
- Use read_file / list_dir / grep to look around instead of bash; bash is for running things.
- After changing C# scripts, run compile and fix any errors before finishing. Use console to see runtime logs.
- If a tool returns "error: ...", fix the call or choose another approach.
- Actions marked [needs user approval] may come back "denied by user". Never retry the same action unchanged.
  If the user gave feedback, follow it. If not, try another approach or stop with a final action explaining why.
"""

APPROVAL_PREVIEW_LINES = 40
# `usage` keys from `claude -p --output-format json`, summed over the run
USAGE_KEYS = {"input_tokens": "input", "cache_creation_input_tokens": "cache write",
              "cache_read_input_tokens": "cache read", "output_tokens": "output"}


def format_usage(calls: int, totals: dict) -> str:
    parts = ", ".join(f"{label} {totals[k]:,}" for k, label in USAGE_KEYS.items())
    return f"[usage] {calls} model call(s): {parts} (total {sum(totals.values()):,} tokens)"


def ask_user(name: str, args: dict) -> tuple[bool, str]:
    """Show the pending action on stderr and ask y/n. Enter = no. Any other text = deny with that feedback."""
    print(f"\n--- {name} needs approval ---", file=sys.stderr)
    for key, value in args.items():
        lines = str(value).splitlines() or [""]
        print(f"{key}:", file=sys.stderr)
        for line in lines[:APPROVAL_PREVIEW_LINES]:
            print(f"  {line}", file=sys.stderr)
        if len(lines) > APPROVAL_PREVIEW_LINES:
            print(f"  [... {len(lines) - APPROVAL_PREVIEW_LINES} more lines]", file=sys.stderr)
    try:
        answer = input("Allow? [y]es / [N]o / or type what to do instead: ").strip()
    except EOFError:
        return False, "no interactive user available to approve"
    if answer.lower() in ("y", "yes"):
        return True, ""
    return False, "" if answer.lower() in ("", "n", "no") else answer


def render(transcript: list[dict]) -> str:
    # ponytail: plain tagged blocks; a file containing "</tool_result>" can confuse the model. Escape if it bites.
    return "\n\n".join(f"<{m['role']}>\n{m['content']}\n</{m['role']}>" for m in transcript)


def run(task: str, root: Path, model: str = "sonnet", max_turns: int = 20, call=call_claude, approve=ask_user) -> str:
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
    totals, calls = dict.fromkeys(USAGE_KEYS, 0), 0
    try:
        for turn in range(1, max_turns + 1):
            action, usage = call(render(transcript), system, model=model, cwd=str(root))
            calls += 1
            for k in totals:
                totals[k] += usage.get(k) or 0
            transcript.append({"role": "assistant", "content": json.dumps(action)})
            log(type="action", turn=turn, action=action, usage=usage)

            kind = action.get("action")
            if kind == "final":
                return action.get("text", "")
            if kind == "tool":
                name, args = action.get("tool"), action.get("args", {})
                print(f"[{turn}] {name} {json.dumps(args)[:120]}", file=sys.stderr)
                result = run_tool(root, name, args, approve=approve)
            else:
                result = 'error: "action" must be "tool" or "final"'
            print(f"    -> {result[:200]!r}", file=sys.stderr)
            transcript.append({"role": "tool_result", "content": result})
            log(type="result", turn=turn, result=result)

        return f"stopped: hit the {max_turns}-turn cap"
    finally:  # also on ModelError / Ctrl-C, so a failed run still shows what it used
        log(type="usage_total", calls=calls, **totals)
        print(format_usage(calls, totals), file=sys.stderr)
