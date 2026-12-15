import argparse
import sys
from pathlib import Path

from .agent import approve_all, ask_user, run
from .model import ModelError


def main():
    p = argparse.ArgumentParser(prog="remora", description="Remora: Unity 2D agent harness")
    p.add_argument("task", nargs="?", help="run this one task and exit; omit to start the interactive UI")
    p.add_argument("--project", type=Path, default=Path("."), help="target project root")
    p.add_argument("--model", default="sonnet", choices=["haiku", "sonnet", "opus"])
    p.add_argument("--max-turns", type=int, default=40)
    p.add_argument("--fast-model", choices=["haiku", "sonnet"],
                   help="cheaper model for routine turns; --model still takes the first turn and the turn after a failure")
    p.add_argument("--bypass-permissions", action="store_true",
                   help="run every action without asking, bash included. Use only in a throwaway project: paths stay "
                        "inside --project, but a bash command can do anything your user can")
    a = p.parse_args()

    if not a.project.is_dir():
        sys.exit(f"not a directory: {a.project}")
    if a.bypass_permissions:
        print("[bypass-permissions] every action runs without asking, bash included", file=sys.stderr)
    if a.task is None:
        from .ui import repl  # lazy: one-shot runs and tests don't load rich / prompt_toolkit
        repl(a.project, bypass=a.bypass_permissions, model=a.model, max_turns=a.max_turns, fast_model=a.fast_model)
        return
    try:
        print(run(a.task, a.project, model=a.model, max_turns=a.max_turns, fast_model=a.fast_model,
                  approve=approve_all if a.bypass_permissions else ask_user))
    except ModelError as e:
        sys.exit(f"model error: {e}")


if __name__ == "__main__":
    main()
