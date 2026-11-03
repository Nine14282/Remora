"""M6: eval tasks, their checks, the runner and the results CSV (fake model, fake compiler: no quota, no Unity)."""
import csv
from pathlib import Path

import pytest

from harness import bridge, evals
from harness.evals import EVAL_DIR, TASKS, check, eval_approve, run_task
from harness.model import ModelError

COMPILE_OK = "compile ok: 0 error(s), 0 warning(s)"
ok_compiler = lambda root: COMPILE_OK
TASK = {t.name: t for t in TASKS}

# One passing solution per task: proves the checks accept correct code (a bad regex would fail it).
REFERENCE = {
    "player_move": """using UnityEngine;
using UnityEngine.InputSystem;
public class PlayerMove : MonoBehaviour {
    public float speed = 5f;
    void Update() {
        var k = Keyboard.current;
        if (k == null) return;
        var d = new Vector2((k.dKey.isPressed ? 1 : 0) - (k.aKey.isPressed ? 1 : 0), (k.wKey.isPressed ? 1 : 0) - (k.sKey.isPressed ? 1 : 0));
        transform.Translate(d.normalized * speed * Time.deltaTime);
    }
}""",
    "coin_pickup": """using UnityEngine;
public class Coin : MonoBehaviour {
    void OnTriggerEnter2D(Collider2D other) {
        if (other.CompareTag("Player")) Destroy(gameObject);
    }
}""",
    "score_ui": """using TMPro;
using UnityEngine;
public class ScoreCounter : MonoBehaviour {
    public int Score;
    [SerializeField] TMP_Text label;
    public void Add(int amount) { Score += amount; label.text = "Score: " + Score; }
}""",
    "enemy_patrol": """using UnityEngine;
public class EnemyPatrol : MonoBehaviour {
    public Transform pointA, pointB;
    public float speed = 2f;
    Transform target;
    void Start() { target = pointB; }
    void Update() {
        transform.position = Vector2.MoveTowards(transform.position, target.position, speed * Time.deltaTime);
        if (Vector2.Distance(transform.position, target.position) < 0.05f) target = target == pointA ? pointB : pointA;
    }
}""",
    "scene_reset": """using UnityEngine;
using UnityEngine.InputSystem;
using UnityEngine.SceneManagement;
public class SceneReset : MonoBehaviour {
    void Update() {
        if (Keyboard.current != null && Keyboard.current.rKey.wasPressedThisFrame)
            SceneManager.LoadScene(SceneManager.GetActiveScene().name);
    }
}""",
    "health_damage": """using System;
using UnityEngine;
public class Health : MonoBehaviour {
    public int maxHealth = 100;
    public int Current { get; private set; }
    public event Action OnDied;
    void Awake() { Current = maxHealth; }
    public void TakeDamage(int amount) {
        if (Current <= 0) return;
        Current = Mathf.Max(0, Current - amount);
        if (Current == 0) OnDied?.Invoke();
    }
}
public class DamageOnTouch : MonoBehaviour {
    public int damage = 10;
    void OnCollisionEnter2D(Collision2D c) {
        if (c.gameObject.TryGetComponent<Health>(out var h)) h.TakeDamage(damage);
    }
}""",
    "extend_existing": """using UnityEngine;
using UnityEngine.InputSystem;
public class Mover : MonoBehaviour {
    public float speed = 4f;
    float dashUntil, nextDash;
    void Update() {
        var k = Keyboard.current;
        if (k == null) return;
        if (k.spaceKey.wasPressedThisFrame && Time.time >= nextDash) { dashUntil = Time.time + 0.2f; nextDash = Time.time + 1f; }
        float mult = Time.time < dashUntil ? 3f : 1f;
        float x = (k.dKey.isPressed ? 1f : 0f) - (k.aKey.isPressed ? 1f : 0f);
        transform.Translate(x * speed * mult * Time.deltaTime, 0f, 0f);
    }
}""",
    "fix_compile": """using UnityEngine;
public class Broken : MonoBehaviour {
    public float lives = 3;
    void Update() { lives -= Time.deltaTime; }
}""",
}


def put_solution(root, task, text):
    f = root / EVAL_DIR / task.name / "Solution.cs"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")


# ---------- the checks themselves ----------

def test_every_task_has_a_reference_solution():
    assert set(REFERENCE) == set(TASK) and len(TASKS) >= 5


@pytest.mark.parametrize("name", list(TASK))
def test_checks_accept_the_reference_solution(root, name):
    put_solution(root, TASK[name], REFERENCE[name])
    assert check(root, TASK[name], ok_compiler) == []


@pytest.mark.parametrize("name", list(TASK))
def test_checks_reject_an_empty_solution(root, name):
    put_solution(root, TASK[name], "// nothing here")
    failed = check(root, TASK[name], ok_compiler)
    assert len(failed) == len(TASK[name].checks)  # every check fails, and the compile check passes


def test_no_file_and_compile_failure_are_reported(root):
    failed = check(root, TASK["coin_pickup"], lambda r: "compile FAILED: 2 error(s), 0 warning(s)\nA.cs(1,1): error CS1002")
    assert failed == ["no .cs file under Assets/Eval/coin_pickup/", "compiles: compile FAILED: 2 error(s), 0 warning(s)"]
    put_solution(root, TASK["coin_pickup"], REFERENCE["coin_pickup"])
    def unreachable(r):
        raise bridge.BridgeError("Unity not reachable")
    assert check(root, TASK["coin_pickup"], unreachable) == ["compiles: error: Unity not reachable"]


@pytest.mark.parametrize("call", ["TryGetComponent<Health>(out var h)", "TryGetComponent(out Health h)",
                                  "GetComponent<Health>()", "GetComponent(typeof(Health))"])
def test_health_check_accepts_every_way_to_find_the_component(root, call):  # haiku used the 2nd form and failed a too-strict check
    put_solution(root, TASK["health_damage"], REFERENCE["health_damage"].replace("TryGetComponent<Health>(out var h)", call))
    assert check(root, TASK["health_damage"], ok_compiler) == []


def test_extend_existing_is_not_passed_by_the_starting_file(root):
    (rel, content), = TASK["extend_existing"].setup
    (root / rel).parent.mkdir(parents=True)
    (root / rel).write_text(content)
    failed = check(root, TASK["extend_existing"], ok_compiler)
    assert failed == ["Space key", "0.2 s dash", "3x speed", "1 s cooldown"]  # only the new feature is missing


def test_fix_compile_setup_really_is_broken_and_the_fix_is_not():
    assert "lives = 3\n" in dict(TASK["fix_compile"].setup)[f"{EVAL_DIR}/fix_compile/Broken.cs"]  # missing ;
    assert "lives = 3;" in REFERENCE["fix_compile"] and "int lives" not in REFERENCE["fix_compile"]


# ---------- approval ----------

def test_evals_allow_changes_but_deny_bash():
    for name in ("write_file", "edit", "create_gameobject", "set_property"):
        assert eval_approve(name, {}) == (True, "")
    ok, feedback = eval_approve("bash", {"command": "rm -rf /"})
    assert not ok and "bash is disabled" in feedback


# ---------- run_task ----------

def write_action(task):
    return {"action": "tool", "tool": "write_file",
            "args": {"path": f"{EVAL_DIR}/{task.name}/Coin.cs", "content": REFERENCE[task.name]}}


def test_run_task_pass_row(root, fake_model):
    call, _ = fake_model([write_action(TASK["coin_pickup"]), {"action": "final", "text": "done"}],
                         usage={"input_tokens": 100, "output_tokens": 10})
    row = run_task(TASK["coin_pickup"], root, "haiku", call=call, compiler=ok_compiler)
    assert (row["task"], row["passed"], row["failed_checks"], row["stop"], row["calls"], row["tokens"]) == \
        ("coin_pickup", 1, "", "final", 2, 220)
    assert row["model"] == "haiku" and row["fast_model"] == "" and row["max_prompt_chars"] > 0
    assert row["harness"] and set(row) == set(evals.FIELDS)


def test_run_task_fail_row_lists_what_failed(root, fake_model):
    bad = {"action": "tool", "tool": "write_file",
           "args": {"path": f"{EVAL_DIR}/coin_pickup/Coin.cs", "content": "public class Coin : MonoBehaviour { }"}}
    call, _ = fake_model([bad, {"action": "final", "text": "done"}])
    row = run_task(TASK["coin_pickup"], root, "haiku", call=call, compiler=ok_compiler)
    assert row["passed"] == 0
    assert "OnTriggerEnter2D(Collider2D ...); checks the Player tag; destroys the coin" == row["failed_checks"]


def test_run_task_resets_leftovers_and_applies_setup(root, fake_model):
    old = root / EVAL_DIR / "old_task"
    old.mkdir(parents=True)
    (old / "Left.cs").write_text("class Left {}")
    (root / f"{EVAL_DIR}.meta").write_text("guid")
    call, prompts = fake_model([{"action": "tool", "tool": "read_file", "args": {"path": f"{EVAL_DIR}/fix_compile/Broken.cs"}},
                                {"action": "final", "text": "gave up"}])
    row = run_task(TASK["fix_compile"], root, "haiku", call=call, compiler=lambda r: "compile FAILED: 1 error(s)")
    assert not old.exists() and not (root / f"{EVAL_DIR}.meta").exists()
    assert "public int lives = 3\n" in prompts[1]  # the planted file was there for the model to read
    assert row["passed"] == 0 and "compiles: compile FAILED" in row["failed_checks"]


def test_run_task_model_error_row(root):
    def broken(prompt, system, model, cwd, images=()):
        raise ModelError("quota exhausted")
    row = run_task(TASK["coin_pickup"], root, "haiku", call=broken, compiler=ok_compiler)
    assert row["stop"] == "model error" and row["passed"] == 0 and row["calls"] == 0


def test_run_task_records_turn_cap(root, fake_model):
    step = {"action": "tool", "tool": "list_dir", "args": {"path": "."}}
    call, _ = fake_model([step] * 3)
    row = run_task(TASK["coin_pickup"], root, "haiku", max_turns=3, call=call, compiler=ok_compiler)
    assert row["stop"] == "stopped" and row["calls"] == 3


def test_fast_model_is_recorded(root, fake_model):
    call, _ = fake_model([{"action": "final", "text": "x"}])
    assert run_task(TASK["coin_pickup"], root, "sonnet", "haiku", call=call, compiler=ok_compiler)["fast_model"] == "haiku"


# ---------- main ----------

def test_main_refuses_a_project_outside_the_temp_dir():
    with pytest.raises(SystemExit, match="never a real project"):
        evals.main(["--project", str(Path(__file__).parent)])


def test_main_rejects_unknown_task_and_bad_preflight(root, tmp_path):
    with pytest.raises(SystemExit, match="unknown task"):
        evals.main(["--project", str(root), "--tasks", "nope"], compiler=ok_compiler)
    with pytest.raises(SystemExit, match="does not compile before"):
        evals.main(["--project", str(root), "--csv", str(tmp_path / "r.csv")], compiler=lambda r: "compile FAILED: 1 error(s)")

    def unreachable(r):
        raise bridge.BridgeError("Unity not reachable")
    with pytest.raises(SystemExit, match="Unity is not ready"):
        evals.main(["--project", str(root)], compiler=unreachable)


def test_main_runs_tasks_and_appends_csv(root, tmp_path, fake_model, capsys):
    out = tmp_path / "evals" / "results.csv"
    for _ in range(2):  # a second invocation appends without repeating the header
        call, _ = fake_model([write_action(TASK["coin_pickup"]), {"action": "final", "text": "done"}])
        evals.main(["--project", str(root), "--tasks", "coin_pickup", "--csv", str(out)], call=call, compiler=ok_compiler)
    rows = list(csv.DictReader(out.open()))
    assert [r["task"] for r in rows] == ["coin_pickup"] * 2 and {r["passed"] for r in rows} == {"1"}
    assert out.read_text().count("time,harness,task") == 1
    assert "1/1 passed" in capsys.readouterr().out
    assert not (root / EVAL_DIR).exists()  # cleaned up after the last task


def test_keep_wipes_only_the_tasks_own_folder(root, fake_model):
    other = root / EVAL_DIR / "player_move"
    other.mkdir(parents=True)
    (other / "PlayerMove.cs").write_text("kept")
    (root / f"{EVAL_DIR}/player_move.meta").write_text("guid")
    own = root / EVAL_DIR / "coin_pickup"
    own.mkdir()
    (own / "Stale.cs").write_text("stale")
    call, _ = fake_model([write_action(TASK["coin_pickup"]), {"action": "final", "text": "done"}])
    run_task(TASK["coin_pickup"], root, "haiku", call=call, compiler=ok_compiler, keep=True)
    assert (other / "PlayerMove.cs").read_text() == "kept" and (root / f"{EVAL_DIR}/player_move.meta").exists()
    assert not (own / "Stale.cs").exists() and (own / "Coin.cs").exists()  # the new solution stays too


def test_main_keep_leaves_files_and_writes_no_csv(root, tmp_path, fake_model, capsys, monkeypatch):
    monkeypatch.setattr(evals, "RESULTS", tmp_path / "default.csv")
    (root / EVAL_DIR / "old").mkdir(parents=True)
    (root / EVAL_DIR / "old" / "Left.cs").write_text("from an earlier run")
    call, _ = fake_model([write_action(TASK["coin_pickup"]), {"action": "final", "text": "done"}])
    evals.main(["--project", str(root), "--tasks", "coin_pickup", "--keep"], call=call, compiler=ok_compiler)
    assert (root / EVAL_DIR / "coin_pickup" / "Coin.cs").exists()  # kept at the end
    assert not (root / EVAL_DIR / "old").exists()  # but a fresh run starts clean
    assert not (tmp_path / "default.csv").exists() and "no CSV rows written" in capsys.readouterr().out
    call, _ = fake_model([write_action(TASK["coin_pickup"]), {"action": "final", "text": "done"}])
    explicit = tmp_path / "x.csv"
    evals.main(["--project", str(root), "--tasks", "coin_pickup", "--keep", "--csv", str(explicit)], call=call, compiler=ok_compiler)
    assert explicit.exists()


def test_harness_version_is_a_short_hash():
    v = evals.harness_version()
    assert v and " " not in v
