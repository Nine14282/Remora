"""Agent loop: transcript -> model -> action -> tool -> result -> repeat."""
import json
import sys
import time
from pathlib import Path

from . import bridge
from .model import call_claude
from .tools import AGENTS_FILE, run_tool, tool_docs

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
- After a write_file or edit of a .cs file, the harness compiles automatically and adds the result under [auto-compile].
  Fix any errors it reports before finishing. Call compile yourself only after changing scripts some other way. Use console to see runtime logs.
- Scene actions address GameObjects by path from list_hierarchy. After changing the scene, check it with screenshot before finishing.
- Older turns in the transcript are shortened: long results and file contents are cut, and the oldest turns become one-line notes.
  Re-run an action if you need what was cut, and re-read a file before editing it. read_file returns a limited number of lines; pass start_line to continue.
- If a tool returns "error: ...", fix the call or choose another approach.
- Actions marked [needs user approval] may come back "denied by user". Never retry the same action unchanged.
  If the user gave feedback, follow it. If not, try another approach or stop with a final action explaining why.
- When this prompt ends with project rules from {agents}, follow them.
- Earlier tasks from this session may be listed before the current task. If the current task corrects the same kind of
  thing (a format, type, naming, layout, style) that an earlier task already corrected, the user has now asked twice:
  call remember with one short, general rule saying what the user wants, so it never needs a third correction. Then do the fix.
"""

APPROVAL_PREVIEW_LINES = 40
# Transcript size control. The transcript is re-sent on every call and only the system prompt is cached (see PLAN.md M5),
# so what stays in it costs tokens on every later turn.
# 400-char old results with a 3-turn window made a real run re-read the same files every 4th turn (PLAN.md M5), hence the
# larger window and cut length below.
KEEP_RECENT = 12  # newest transcript entries (6 turns) sent in full
OLD_RESULT_CHARS = 1500  # older tool results are cut to this
OLD_ARG_CHARS = 200  # older action args (file contents, edit text) are cut to this
MAX_TRANSCRIPT_CHARS = 60_000  # ~15k tokens; past this the oldest turns become one-line notes
MAX_NOTES = 60
NOTE_ARG_CHARS = 50
NOTE_CHARS = 240
MAX_AGENTS_CHARS = 20_000  # AGENTS.md goes into the system prompt on every call
MAX_HISTORY = 10  # earlier session tasks shown before the current one
HISTORY_CHARS = 300  # each earlier task and its result are cut to this
MAX_FIX_ATTEMPTS = 3  # failed auto-compiles in a row allowed after the first one, before the run stops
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


def approve_all(name: str, args: dict) -> tuple[bool, str]:
    """Approval callback for --bypass-permissions: nothing is ever asked. Paths still go through safe_path()."""
    return True, ""


def newest_image(transcript: list[dict]) -> int | None:
    return next((i for i in range(len(transcript) - 1, -1, -1) if transcript[i].get("image")), None)


def cut(text: str, n: int) -> str:
    return text if len(text) <= n else f"{text[:n]}[... {len(text) - n} chars cut; re-run the action if you need them]"


def shorten(m: dict) -> str:
    """An older transcript entry with its long tool result / big action args cut."""
    if m["role"] == "tool_result":
        return cut(m["content"], OLD_RESULT_CHARS)
    action = m.get("action")
    if isinstance(action, dict) and isinstance(action.get("args"), dict):
        args = {k: cut(v, OLD_ARG_CHARS) if isinstance(v, str) else v for k, v in action["args"].items()}
        return json.dumps({**action, "args": args})
    return m["content"]


def note(turn, entries: list[tuple[int, dict]], newest: int | None) -> str:
    """One line standing in for a whole turn (its action and result)."""
    action = next((m.get("action") for _, m in entries if m["role"] == "assistant"), None) or {}
    args = action.get("args")
    args = {k: cut(v, NOTE_ARG_CHARS) if isinstance(v, str) else v for k, v in args.items()} if isinstance(args, dict) else {}
    result = next((m["content"] for _, m in entries if m["role"] == "tool_result"), "")
    line = cut(f"turn {turn}: {action.get('tool')} {json.dumps(args)} -> {result.splitlines()[0] if result else ''}", NOTE_CHARS)
    for i, m in entries:
        if m.get("image"):
            line += " [image attached after the transcript]" if i == newest else " [screenshot not shown]"
    return line


def render(transcript: list[dict]) -> str:
    """Transcript -> prompt text. The task and the newest KEEP_RECENT entries stay in full; older entries are shortened;
    while it is still over MAX_TRANSCRIPT_CHARS the oldest turns turn into one-line notes, recent ones included, until only
    the newest turn is left (only the newest MAX_NOTES notes are kept)."""
    # ponytail: plain tagged blocks; a file containing "</tool_result>" can confuse the model. Escape if it bites.
    newest = newest_image(transcript)
    n = len(transcript)
    recent_from = max(1, n - KEEP_RECENT)  # n is odd (task + action/result pairs), so this lands on an action, not a result

    def block(i, m):
        text = m["content"] if i == 0 or i >= recent_from else shorten(m)
        if m.get("image"):
            text += "\n[image attached after the transcript]" if i == newest else "\n[earlier screenshot, not shown]"
        return f"<{m['role']}>\n{text}\n</{m['role']}>"

    def build(first, notes):
        parts = [block(0, transcript[0])]
        if notes:
            shown = notes[-MAX_NOTES:]
            skipped = [f"[{len(notes) - len(shown)} earlier turns not shown]"] if len(notes) > len(shown) else []
            parts.append("<earlier_turns>\n" + "\n".join(skipped + shown) + "\n</earlier_turns>")
        return "\n\n".join(parts + [block(i, transcript[i]) for i in range(first, n)])

    first, notes = 1, []
    text = build(first, notes)
    newest_turn = n - 2  # the newest turn (action + result) is never cut, even if it alone is over the cap
    while len(text) > MAX_TRANSCRIPT_CHARS and first < newest_turn:
        turn, end = transcript[first].get("turn"), first + 1
        while end < newest_turn and turn is not None and transcript[end].get("turn") == turn:
            end += 1
        notes.append(note(turn, [(i, transcript[i]) for i in range(first, end)], newest))
        first = end
        text = build(first, notes)
    return text


def project_rules(root: Path) -> str:
    """AGENTS.md as a system-prompt section, or "" when the project has none. Re-read every run, so rules the model
    remembers apply from the next task on."""
    f = root / AGENTS_FILE
    if not f.is_file():
        return ""
    text = f.read_text(encoding="utf-8", errors="replace").strip()
    return f"\nProject rules ({AGENTS_FILE}):\n{cut(text, MAX_AGENTS_CHARS)}\n" if text else ""


def with_history(task: str, history) -> str:
    """Put the session's earlier (task, result) pairs before the task, so the model can tell a repeated correction."""
    if not history:
        return task
    shown = list(history)[-MAX_HISTORY:]
    lines = [f"{i}. task: {cut(t, HISTORY_CHARS)}\n   result: {cut(r, HISTORY_CHARS)}" for i, (t, r) in enumerate(shown, 1)]
    return "Earlier tasks in this session, oldest first:\n" + "\n".join(lines) + f"\n\nCurrent task: {task}"


def pick_model(model: str, fast_model: str | None, turn: int, last_result: str) -> str:
    """With a fast model set it handles routine turns; the main model takes the first turn and the turn after a
    failure (error, denial, failed compile), when the next step needs the most thought."""
    if not fast_model or turn == 1:
        return model
    if last_result.startswith(("error:", "denied by user")) or "compile FAILED" in last_result:
        return model
    return fast_model


def run(task: str, root: Path, model: str = "sonnet", max_turns: int = 40, call=call_claude, approve=ask_user,
        compiler=bridge.compile_scripts, fast_model: str | None = None, history=()) -> str:
    """history: this session's earlier (task, final text) pairs; the UI passes them, one-shot runs have none."""
    root = root.resolve()
    auto_compile, failed_compiles = True, 0
    system = SYSTEM.format(tools=tool_docs(), agents=AGENTS_FILE) + project_rules(root)
    log_dir = root / ".harness" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl"

    def log(**event):
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

    transcript = [{"role": "user", "content": with_history(task, history)}]
    log(type="task", task=task, model=model, fast_model=fast_model)
    totals, calls = dict.fromkeys(USAGE_KEYS, 0), 0
    try:
        for turn in range(1, max_turns + 1):
            # ponytail: only the newest screenshot is sent (each image costs tokens on every call). M5 can do better.
            newest = newest_image(transcript)
            images = [transcript[newest]["image"]] if newest is not None else []
            used = pick_model(model, fast_model, turn, transcript[-1]["content"])
            prompt = render(transcript)
            action, usage = call(prompt, system, model=used, cwd=str(root), images=images)
            calls += 1
            for k in totals:
                totals[k] += usage.get(k) or 0
            transcript.append({"role": "assistant", "content": json.dumps(action), "action": action, "turn": turn})
            log(type="action", turn=turn, action=action, usage=usage, model=used, prompt_chars=len(prompt))

            kind = action.get("action")
            if kind == "final":
                return action.get("text", "")
            if kind == "tool":
                name, args = action.get("tool"), action.get("args", {})
                print(f"[{turn}] {name} {json.dumps(args)[:120]}", file=sys.stderr)
                result = run_tool(root, name, args, approve=approve)
                # ponytail: only write_file/edit trigger it; a .cs changed through bash needs an explicit compile. Hook bash too if the model starts editing .cs that way (sed -i etc).
                if (auto_compile and name in ("write_file", "edit") and result.startswith(("wrote ", "edited "))
                        and args["path"].lower().endswith(".cs")):
                    try:
                        report = compiler(root)
                    except bridge.BridgeError as e:
                        report = f"error: {e}"
                        if str(e) == bridge.NOT_REACHABLE:  # don't wait for Unity again on every edit
                            auto_compile = False
                            report += "\nAuto-compile is off for the rest of this run."
                    if report.startswith("compile FAILED"):
                        failed_compiles += 1
                    elif report.startswith("compile ok"):
                        failed_compiles = 0
                    result += f"\n\n[auto-compile]\n{report}"
            else:
                name, result = None, 'error: "action" must be "tool" or "final"'
            print(f"    -> {result[:200]!r}", file=sys.stderr)
            entry = {"role": "tool_result", "content": result, "turn": turn}
            if name == "screenshot" and result.startswith(bridge.SHOT_PREFIX):  # first line: prefix + path + " (WxH)"
                entry["image"] = str(root / result.splitlines()[0][len(bridge.SHOT_PREFIX):].rsplit(" (", 1)[0])
            transcript.append(entry)
            log(type="result", turn=turn, result=result)
            if failed_compiles > MAX_FIX_ATTEMPTS:
                return f"stopped: scripts still fail to compile after {MAX_FIX_ATTEMPTS} fix attempts\n{report}"

        return f"stopped: hit the {max_turns}-turn cap"
    finally:  # also on ModelError / Ctrl-C, so a failed run still shows what it used
        log(type="usage_total", calls=calls, **totals)
        print(format_usage(calls, totals), file=sys.stderr)
