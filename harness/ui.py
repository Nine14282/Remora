"""Terminal UI: Rich output + prompt_toolkit input. run() is unchanged; this supplies the approval callback, the slash
commands and the REPL."""
from html import escape as html_escape
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.styles import Style
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .agent import APPROVAL_PREVIEW_LINES, approve_all, run
from .model import ModelError
from .usage import report

console = Console(stderr=True)  # progress and prompts on stderr, like run(); only the final answer goes to stdout
MODELS = ("haiku", "sonnet", "opus")
COMMANDS = {  # name -> (argument hint, description)
    "/help": ("", "list the commands"),
    "/model": ("[haiku|sonnet|opus]", "show or switch the model for the next tasks"),
    "/usage": ("[hours]", "tokens used per run in the last N hours (default 5)"),
    "/exit": ("", "quit (also /quit, Ctrl-D)"),
}
LOGO = """\
 ██████╗  ██████╗  ██████╗ ███╗   ██╗ ██████╗
██╔════╝ ██╔═══██╗██╔═══██╗████╗  ██║██╔════╝
██║  ███╗██║   ██║██║   ██║██╔██╗ ██║██║  ███╗
██║   ██║██║   ██║██║   ██║██║╚██╗██║██║   ██║
╚██████╔╝╚██████╔╝╚██████╔╝██║ ╚████║╚██████╔╝
 ╚═════╝  ╚═════╝  ╚═════╝ ╚═╝  ╚═══╝ ╚═════╝
""".splitlines()
LOGO_COLORS = ("#5fd7ff", "#5fafff", "#5f87ff", "#875fff", "#af5fff", "#d75fff")  # one per row, top to bottom

STYLE = Style.from_dict({
    "prompt": "bold ansicyan",
    "bottom-toolbar": "noreverse bg:#222222 #9a9a9a",
    "completion-menu.completion": "bg:#2b2b2b #dddddd",
    "completion-menu.completion.current": "bg:#0087af #ffffff",
    "completion-menu.meta.completion": "bg:#2b2b2b #888888",
    "completion-menu.meta.completion.current": "bg:#0087af #dddddd",
})


class SlashCompleter(Completer):
    """Opens a menu when the line starts with "/": command names, then the argument of /model."""
    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        if " " not in text:
            for name, (hint, desc) in COMMANDS.items():
                if name.startswith(text):
                    yield Completion(name, start_position=-len(text), display_meta=f"{hint} {desc}".strip())
        elif text.startswith("/model "):
            word = text[len("/model "):]
            for m in MODELS:
                if m.startswith(word):
                    yield Completion(m, start_position=-len(word))


def make_approver(session):
    """Approval callback with the same contract as agent.ask_user: (True, "") / (False, "") / (False, feedback)."""
    def approve(name: str, args: dict) -> tuple[bool, str]:
        console.print(f"\n[bold yellow]{escape(name)}[/] needs approval")
        for key, value in args.items():
            lines = str(value).splitlines() or [""]
            body = "\n".join(lines[:APPROVAL_PREVIEW_LINES])
            if len(lines) > APPROVAL_PREVIEW_LINES:
                body += f"\n[... {len(lines) - APPROVAL_PREVIEW_LINES} more lines]"
            console.print(Panel(Text(body), title=key, title_align="left"))
        try:  # no slash menu or toolbar here: the answer is free text
            answer = session.prompt("Allow? [y]es / [N]o / or type what to do instead: ",
                                    completer=None, bottom_toolbar=None).strip()
        except (EOFError, KeyboardInterrupt):
            return False, "no interactive user available to approve"
        if answer.lower() in ("y", "yes"):
            return True, ""
        return False, "" if answer.lower() in ("", "n", "no") else answer
    return approve


def handle_command(line: str, state: dict, root: Path) -> bool:
    """Run one slash command. state["model"] is what the next task uses. Returns True to quit."""
    cmd, _, arg = line.partition(" ")
    arg = arg.strip()
    if cmd in ("/exit", "/quit"):
        return True
    if cmd == "/help":
        table = Table(box=None, show_header=False, padding=(0, 2))
        for name, (hint, desc) in COMMANDS.items():
            table.add_row(Text(name, style="bold cyan"), Text(hint, style="dim"), desc)
        console.print(Panel(table, title="commands", title_align="left"))
    elif cmd == "/model":
        if not arg:
            console.print(f"model: [bold]{state['model']}[/]  (choose from {', '.join(MODELS)})")
        elif arg in MODELS:
            state["model"] = arg
            console.print(f"model: [bold]{arg}[/] for the next tasks")
        else:
            console.print(f"unknown model {escape(arg)!r}; choose from {', '.join(MODELS)}", style="red")
    elif cmd == "/usage":
        try:
            hours = float(arg) if arg else 5
        except ValueError:
            console.print("usage: /usage [hours]", style="red")
            return False
        console.print(Panel(Text(report(root, hours)), title=f"usage, last {hours:g}h", title_align="left"))
    else:
        console.print(f"unknown command {escape(cmd)}; /help lists them", style="red")
    return False


def welcome(root: Path):
    """Logo (skipped under 48 columns), then the project line and a hint."""
    logo = [Text(row, style=f"bold {color}") for row, color in zip(LOGO, LOGO_COLORS)] if console.width >= max(map(len, LOGO)) + 2 else []
    console.print()
    console.print(Group(*logo, Text("\nUnity 2D agent harness", style="bold"), Text(str(root.resolve()), style="dim"),
                        Text("Type a task, or / for commands.", style="dim")))
    console.print()


def repl(root: Path, bypass: bool = False, model: str = "sonnet", **run_kwargs):
    """Prompt for tasks until /exit or Ctrl-D. Each task is a fresh run(): the model keeps no memory between tasks."""
    (root / ".harness").mkdir(exist_ok=True)
    state = {"model": model}
    fast = run_kwargs.get("fast_model")

    def toolbar():
        extra = f" | fast {fast}" if fast else ""
        mode = " | <b>bypass permissions</b>" if bypass else ""
        return HTML(f" model <b>{state['model']}</b>{extra}{mode} | {html_escape(str(root.resolve()))} | / for commands")

    session = PromptSession(history=FileHistory(str(root / ".harness" / "history")), completer=SlashCompleter(),
                            complete_while_typing=True, bottom_toolbar=toolbar, style=STYLE)
    approve = approve_all if bypass else make_approver(session)
    welcome(root)
    while True:
        try:
            task = session.prompt([("class:prompt", "> ")]).strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not task:
            continue
        if task.startswith("/"):
            if handle_command(task, state, root):
                return
            continue
        try:
            text = run(task, root, model=state["model"], approve=approve, **run_kwargs)
        except ModelError as e:
            console.print(f"model error: {escape(str(e))}", style="red")
            continue
        except KeyboardInterrupt:
            console.print("interrupted", style="yellow")
            continue
        Console().print(Markdown(text))
