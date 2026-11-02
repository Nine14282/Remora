import argparse
import sys
from pathlib import Path

from .agent import run
from .model import ModelError


def main():
    p = argparse.ArgumentParser(prog="harness", description="Unity 2D agent harness")
    p.add_argument("task")
    p.add_argument("--project", type=Path, default=Path("."), help="target project root")
    p.add_argument("--model", default="sonnet", choices=["haiku", "sonnet", "opus"])
    p.add_argument("--max-turns", type=int, default=20)
    a = p.parse_args()

    if not a.project.is_dir():
        sys.exit(f"not a directory: {a.project}")
    try:
        print(run(a.task, a.project, model=a.model, max_turns=a.max_turns))
    except ModelError as e:
        sys.exit(f"model error: {e}")


main()
