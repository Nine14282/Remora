"""Evals: small Unity 2D tasks run one at a time in a throwaway project, each scored by automatic checks.

    uv run python -m harness.evals --project /tmp/HarnessTest2D --model haiku [--fast-model haiku] [--tasks a,b]

The project must be open in the Unity Editor (the compile check goes through the Unity CLI / our bridge). Each task writes
only under Assets/Eval/<task name>/, which is wiped before every task. File writes, edits and scene changes are approved
automatically and `bash` is denied, so --project must be inside the temp dir, never a real project. One row per task is
appended to evals/results.csv (pass/fail, calls, tokens, ...), tagged with the harness git version, so a change to the
harness can be compared against the last baseline.

--keep leaves every task's files in Assets/Eval/ at the end so they can be opened in the Editor (only a task's own folder
is wiped before it runs, and Assets/Eval is wiped once at the start). Tasks then share one compile, so a task that leaves
Assets/Eval/fix_compile/ broken makes later compile checks fail, and results aren't comparable with the baseline: a --keep
run writes no CSV rows unless --csv is given.
"""
import argparse
import csv
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from . import bridge
from .agent import run
from .model import ModelError, call_claude
from .usage import read_run

EVAL_DIR = "Assets/Eval"
RESULTS = Path(__file__).resolve().parent.parent / "evals" / "results.csv"
FIELDS = ["time", "harness", "task", "model", "fast_model", "passed", "failed_checks", "stop", "calls", "tokens",
          "max_prompt_chars", "seconds"]


class Task(NamedTuple):
    name: str  # also the folder under Assets/Eval/
    prompt: str
    checks: tuple  # (description, regex): every regex must match somewhere in the .cs files under Assets/Eval/<name>/
    setup: tuple = ()  # (path in the project, content) written before the run


BROKEN = """using UnityEngine;

public class Broken : MonoBehaviour
{
    public int lives = 3
    void Update()
    {
        lives -= Time.deltaTime;
    }
}
"""

MOVER = """using UnityEngine;
using UnityEngine.InputSystem;

public class Mover : MonoBehaviour
{
    public float speed = 4f;

    void Update()
    {
        var k = Keyboard.current;
        if (k == null) return;
        float x = (k.dKey.isPressed ? 1f : 0f) - (k.aKey.isPressed ? 1f : 0f);
        transform.Translate(x * speed * Time.deltaTime, 0f, 0f);
    }
}
"""

TASKS = [
    Task("player_move",
         "Create Assets/Eval/player_move/PlayerMove.cs: a MonoBehaviour named PlayerMove that moves its GameObject in 2D "
         "with WASD or the arrow keys, at a speed set by a float field `speed` (default 5). This project uses the new "
         "Input System package, not UnityEngine.Input.",
         (("class PlayerMove : MonoBehaviour", r"class\s+PlayerMove\s*:\s*MonoBehaviour"),
          ("float speed field", r"float\s+speed\b"),
          ("reads the new Input System", r"Keyboard\.current|InputAction|InputSystem"),
          ("moves every frame", r"void\s+(Fixed)?Update\s*\("),
          ("changes position", r"Translate|position|velocity|MovePosition"))),
    Task("coin_pickup",
         "Create Assets/Eval/coin_pickup/Coin.cs: a MonoBehaviour named Coin for a 2D trigger collider. When a collider "
         "tagged \"Player\" enters it, the coin destroys itself.",
         (("class Coin : MonoBehaviour", r"class\s+Coin\s*:\s*MonoBehaviour"),
          ("OnTriggerEnter2D(Collider2D ...)", r"OnTriggerEnter2D\s*\(\s*Collider2D"),
          ("checks the Player tag", r"CompareTag\(\s*\"Player\"\s*\)|\.tag\s*==\s*\"Player\""),
          ("destroys the coin", r"Destroy\s*\("))),
    Task("score_ui",
         "Create Assets/Eval/score_ui/ScoreCounter.cs: a MonoBehaviour named ScoreCounter with a public int Score, a "
         "TextMeshPro text field, and a method Add(int amount) that adds to Score and shows \"Score: N\" in the text.",
         (("class ScoreCounter : MonoBehaviour", r"class\s+ScoreCounter\s*:\s*MonoBehaviour"),
          ("using TMPro", r"using\s+TMPro"),
          ("a TMP text field", r"(TMP_Text|TextMeshProUGUI)\s+\w+"),
          ("public int Score", r"int\s+Score\b"),
          ("void Add(int ...)", r"void\s+Add\s*\(\s*int\s+\w+"),
          ("\"Score:\" text", r"\"Score:"))),
    Task("enemy_patrol",
         "Create Assets/Eval/enemy_patrol/EnemyPatrol.cs: a MonoBehaviour named EnemyPatrol that moves its GameObject back "
         "and forth between two Transform fields pointA and pointB at a float speed.",
         (("class EnemyPatrol : MonoBehaviour", r"class\s+EnemyPatrol\s*:\s*MonoBehaviour"),
          ("Transform fields", r"Transform\b"),
          ("pointA", r"\bpointA\b"),
          ("pointB", r"\bpointB\b"),
          ("moves toward a point", r"MoveTowards|Lerp"),
          ("moves every frame", r"void\s+(Fixed)?Update\s*\("))),
    Task("scene_reset",
         "Create Assets/Eval/scene_reset/SceneReset.cs: a MonoBehaviour named SceneReset that reloads the active scene when "
         "the R key is pressed. This project uses the new Input System package.",
         (("class SceneReset : MonoBehaviour", r"class\s+SceneReset\s*:\s*MonoBehaviour"),
          ("using UnityEngine.SceneManagement", r"using\s+UnityEngine\.SceneManagement"),
          ("SceneManager.LoadScene(...)", r"SceneManager\.LoadScene\s*\("),
          ("reloads the active scene", r"GetActiveScene\s*\(\s*\)"),
          ("R key", r"rKey|KeyCode\.R\b"))),
    Task("fix_compile",
         "Assets/Eval/fix_compile/Broken.cs does not compile. Fix it so it compiles. Keep the class name Broken and keep "
         "`lives` counting down over time.",
         (("class Broken : MonoBehaviour", r"class\s+Broken\s*:\s*MonoBehaviour"),
          ("still has lives", r"\blives\b"),
          ("still counts down with time", r"deltaTime")),
         setup=((f"{EVAL_DIR}/fix_compile/Broken.cs", BROKEN),)),
    Task("health_damage",
         "Create two scripts in Assets/Eval/health_damage/. Health.cs: a MonoBehaviour named Health with an int maxHealth "
         "(default 100), an int Current, a method TakeDamage(int amount) that never takes Current below 0, and a C# event "
         "OnDied that fires once when Current reaches 0. DamageOnTouch.cs: a MonoBehaviour named DamageOnTouch with an int "
         "damage; when its 2D collider hits an object that has a Health (OnCollisionEnter2D), it calls TakeDamage(damage) on it.",
         (("class Health : MonoBehaviour", r"class\s+Health\s*:\s*MonoBehaviour"),
          ("int maxHealth", r"int\s+maxHealth\b"),
          ("int Current", r"int\s+Current\b"),
          ("void TakeDamage(int ...)", r"void\s+TakeDamage\s*\(\s*int\s+\w+"),
          ("never below 0", r"Mathf\.(Max|Clamp)|<=?\s*0"),
          ("event OnDied", r"event\s+\w+(<[^>]*>)?\s+OnDied\b"),
          ("class DamageOnTouch : MonoBehaviour", r"class\s+DamageOnTouch\s*:\s*MonoBehaviour"),
          ("OnCollisionEnter2D(Collision2D ...)", r"OnCollisionEnter2D\s*\(\s*Collision2D"),
          ("finds the other object's Health", r"GetComponent(InParent)?\s*<\s*Health\s*>|TryGetComponent\s*\(\s*out\s+Health\b|GetComponent\s*\(\s*typeof\s*\(\s*Health\s*\)"),
          ("calls TakeDamage on it", r"\.TakeDamage\s*\("))),
    Task("extend_existing",
         "Assets/Eval/extend_existing/Mover.cs moves left and right. Add a dash: pressing Space makes the next 0.2 seconds "
         "3 times faster, and the dash can't be used again for 1 second after it starts. Edit that file and keep the "
         "existing movement and the `speed` field working.",
         (("class Mover : MonoBehaviour", r"class\s+Mover\s*:\s*MonoBehaviour"),
          ("keeps the speed field", r"float\s+speed\b"),
          ("keeps A/D movement", r"dKey[\s\S]*aKey|aKey[\s\S]*dKey"),
          ("keeps Translate with deltaTime", r"Translate[\s\S]*deltaTime|deltaTime[\s\S]*Translate"),
          ("Space key", r"spaceKey|KeyCode\.Space"),
          ("0.2 s dash", r"0\.2"),
          ("3x speed", r"\b3(\.0)?f?\b"),
          ("1 s cooldown", r"[Cc]ool|[Tt]imer|[Ll]ast\w*Dash|[Nn]ext\w*Dash|Time\.(unscaled)?[tT]ime")),
         setup=((f"{EVAL_DIR}/extend_existing/Mover.cs", MOVER),)),
]


def eval_approve(name, args):
    """Approval callback for evals: everything except bash is allowed; bash is told to use the other tools."""
    if name == "bash":
        return False, "bash is disabled in evals; use the other tools"
    return True, ""


def reset(root: Path, task: Task | None = None):
    """Wipe Assets/Eval, or only the folder of `task` when one is given."""
    folder = f"{EVAL_DIR}/{task.name}" if task else EVAL_DIR
    shutil.rmtree(root / folder, ignore_errors=True)
    (root / f"{folder}.meta").unlink(missing_ok=True)


def cs_text(root: Path, task: Task) -> str:
    folder = root / EVAL_DIR / task.name
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(folder.rglob("*.cs")))


def check(root: Path, task: Task, compiler) -> list[str]:
    """Descriptions of the checks that failed (empty = pass). The last check is always that the project compiles."""
    text = cs_text(root, task)
    failed = [d for d, rx in task.checks if not re.search(rx, text)] if text else [f"no .cs file under {EVAL_DIR}/{task.name}/"]
    try:
        report = compiler(root)
    except bridge.BridgeError as e:
        report = f"error: {e}"
    if not report.startswith("compile ok"):
        failed.append("compiles: " + report.splitlines()[0][:100])
    return failed


def harness_version() -> str:
    """Short git hash of the harness, with -dirty if tracked files differ from it (untracked files aren't noticed)."""
    here = Path(__file__).resolve().parent
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=here, capture_output=True, text=True, timeout=10)
        dirty = subprocess.run(["git", "diff", "--quiet", "HEAD"], cwd=here, timeout=10).returncode != 0
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return (head.stdout.strip() + ("-dirty" if dirty else "")) if head.returncode == 0 else "unknown"


def run_task(task: Task, root: Path, model: str, fast_model: str | None = None, max_turns: int = 15,
             call=call_claude, compiler=bridge.compile_scripts, keep: bool = False) -> dict:
    """Reset Assets/Eval (only the task's own folder with keep=True), apply the task's setup, run the agent, then check
    the result. Returns one results row."""
    reset(root, task if keep else None)
    for rel, content in task.setup:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
    logs = root / ".harness" / "logs"
    before = set(logs.glob("*.jsonl")) if logs.is_dir() else set()
    start = time.monotonic()
    try:
        result = run(task.prompt, root, model=model, max_turns=max_turns, call=call, approve=eval_approve,
                     compiler=compiler, fast_model=fast_model)
        stop = "stopped" if result.startswith("stopped:") else "final"
    except ModelError as e:
        stop = "model error"
        print(f"model error: {e}", file=sys.stderr)
    seconds = time.monotonic() - start
    failed = check(root, task, compiler)
    new = sorted(set(logs.glob("*.jsonl")) - before)
    used = read_run(new[-1]) if new else {"calls": 0, "totals": {}, "max_prompt": 0}
    return {"time": datetime.now().strftime("%Y-%m-%d %H:%M"), "harness": harness_version(), "task": task.name,
            "model": model, "fast_model": fast_model or "", "passed": int(not failed), "failed_checks": "; ".join(failed),
            "stop": stop, "calls": used["calls"], "tokens": sum(used["totals"].values()),
            "max_prompt_chars": used["max_prompt"], "seconds": round(seconds)}


def append_csv(path: Path, row: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def main(argv=None, call=call_claude, compiler=bridge.compile_scripts):
    p = argparse.ArgumentParser(prog="harness.evals", description="Run the eval tasks in a throwaway Unity project")
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--model", default="haiku", choices=["haiku", "sonnet", "opus"])
    p.add_argument("--fast-model", choices=["haiku", "sonnet"])
    p.add_argument("--tasks", help="comma-separated task names (default: all): " + ", ".join(t.name for t in TASKS))
    p.add_argument("--max-turns", type=int, default=15)
    p.add_argument("--csv", type=Path, help=f"results file (default {RESULTS}; with --keep nothing is written unless given)")
    p.add_argument("--keep", action="store_true", help="leave every task's files in Assets/Eval/ when done")
    a = p.parse_args(argv)
    csv_path = a.csv or (None if a.keep else RESULTS)

    root = a.project.resolve()
    tmp = Path(tempfile.gettempdir()).resolve()
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")
    if not root.is_relative_to(tmp):
        sys.exit(f"evals approve file writes automatically: --project must be inside {tmp}, never a real project")
    names = a.tasks.split(",") if a.tasks else [t.name for t in TASKS]
    unknown = [n for n in names if n not in {t.name for t in TASKS}]
    if unknown:
        sys.exit(f"unknown task(s): {', '.join(unknown)}")

    reset(root)
    try:
        report = compiler(root)
    except bridge.BridgeError as e:
        sys.exit(f"Unity is not ready: {e}")
    if not report.startswith("compile ok"):
        sys.exit(f"the project does not compile before the evals start:\n{report}")

    rows = []
    try:
        for task in (t for t in TASKS if t.name in names):
            print(f"== {task.name}", file=sys.stderr)
            row = run_task(task, root, a.model, a.fast_model, a.max_turns, call, compiler, keep=a.keep)
            if csv_path:
                append_csv(csv_path, row)
            rows.append(row)
            print(f"{task.name:14} {'PASS' if row['passed'] else 'FAIL'}  {row['calls']:>2} calls  {row['tokens']:>8,} tokens"
                  f"  {row['seconds']}s" + (f"  [{row['failed_checks']}]" if row["failed_checks"] else ""))
    finally:
        if not a.keep:
            reset(root)
    print(f"{sum(r['passed'] for r in rows)}/{len(rows)} passed, {sum(r['calls'] for r in rows)} calls, "
          f"{sum(r['tokens'] for r in rows):,} tokens, harness {harness_version()}, "
          + (f"results in {csv_path}" if csv_path else f"files kept in {root / EVAL_DIR}, no CSV rows written"))


if __name__ == "__main__":
    main()
