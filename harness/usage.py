"""Quota report from the run logs: uv run python -m harness.usage --project DIR [--hours 5]

Pro-plan limits work in rolling windows, so this lists the runs of the last N hours (default 5) and their total.
"""
import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

from .agent import USAGE_KEYS, format_usage


def read_run(path: Path) -> dict:
    run = {"time": datetime.strptime(path.stem, "%Y%m%d-%H%M%S"), "task": "", "models": {}, "calls": 0,
           "totals": dict.fromkeys(USAGE_KEYS, 0), "max_prompt": 0}
    for line in path.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e["type"] == "task":
            run["task"], run["main"] = e["task"], e.get("model")
        elif e["type"] == "action":
            run["calls"] += 1
            m = e.get("model") or run.get("main")
            run["models"][m] = run["models"].get(m, 0) + 1
            run["max_prompt"] = max(run["max_prompt"], e.get("prompt_chars") or 0)
            for k in run["totals"]:
                run["totals"][k] += (e.get("usage") or {}).get(k) or 0
    return run


def report(project: Path, hours: float, now: datetime | None = None) -> str:
    since = (now or datetime.now()) - timedelta(hours=hours)
    runs = []
    for path in sorted((project / ".harness" / "logs").glob("*.jsonl")):
        try:
            run = read_run(path)
        except (ValueError, KeyError, json.JSONDecodeError):  # a log from another format: skip it
            continue
        if run["time"] >= since:
            runs.append(run)
    if not runs:
        return f"no runs in the last {hours:g}h"
    lines = []
    for r in runs:
        models = "+".join(f"{m}x{c}" for m, c in r["models"].items())
        lines.append(f"{r['time']:%m-%d %H:%M}  {r['task'][:40]!r:44} {models:14} {sum(r['totals'].values()):>9,} tokens"
                     f"  max prompt {r['max_prompt']:,} chars")
    total = dict.fromkeys(USAGE_KEYS, 0)
    for r in runs:
        for k in total:
            total[k] += r["totals"][k]
    lines.append(f"last {hours:g}h: {len(runs)} run(s), " + format_usage(sum(r["calls"] for r in runs), total))
    return "\n".join(lines)


if __name__ == "__main__":
    p = argparse.ArgumentParser(prog="harness.usage", description="Token use per run, from <project>/.harness/logs")
    p.add_argument("--project", type=Path, default=Path("."))
    p.add_argument("--hours", type=float, default=5)
    a = p.parse_args()
    print(report(a.project, a.hours))
