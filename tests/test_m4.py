"""M4: scene tools and screenshots through the bridge, and images sent to the model."""
import base64
import json
import struct
import subprocess
import threading
import time
import zlib

import pytest

from harness import bridge, model
from harness.agent import run
from harness.tools import run_tool
from tests.test_m2 import FakeUnity, must_not_ask


def png(w=2, h=1, rgb=(255, 0, 0)) -> bytes:
    raw = b"".join(b"\0" + bytes(rgb) * w for _ in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeSceneUnity(FakeUnity):
    """FakeUnity plus a tiny scene (path -> components) and screenshots. A Play-mode screenshot reloads twice."""

    def __init__(self, root):
        self.objects = {"Main Camera": ["Transform", "Camera"]}
        self.requests = []
        self.shot_error = None
        self.scene_path = ""
        self.play_logs = []
        super().__init__(root, reload_seconds=0.3)

    def handle(self, req):
        self.requests.append(req)
        cmd = req.get("cmd")
        text = lambda t: {"ok": True, "data": {"text": t}}
        if cmd == "hierarchy":
            return text("\n".join(f"{p} [{', '.join(c)}]" for p, c in self.objects.items()))
        if cmd == "create_gameobject":
            path = f"{req['parent']}/{req['name']}" if req["parent"] else req["name"]
            self.objects[path] = ["Transform"]
            return text(f"created {path}")
        if cmd == "add_component":
            if req["path"] not in self.objects:
                return {"ok": False, "error": f"no GameObject at path '{req['path']}' (paths come from list_hierarchy)"}
            self.objects[req["path"]].append(req["component"])
            return text(f"added {req['component']} to {req['path']}")
        if cmd == "set_property":
            return text(f"set {req['path']} {req['component']}.{req['property']} = {req['value']}")
        if cmd == "delete_gameobject":
            if req["path"] not in self.objects:
                return {"ok": False, "error": f"no GameObject at path '{req['path']}' (paths come from list_hierarchy)"}
            gone = [p for p in self.objects if p == req["path"] or p.startswith(req["path"] + "/")]
            for p in gone:
                del self.objects[p]
            return text(f"deleted {req['path']}" + (f" and its {len(gone) - 1} child object(s)" if len(gone) > 1 else ""))
        if cmd == "save_scene":
            if not (req["path"] or self.scene_path):
                return {"ok": False, "error": "the scene is untitled: pass a path, e.g. Assets/Scenes/Main.unity"}
            self.scene_path = req["path"] or self.scene_path
            return text(f"saved {self.scene_path}")
        if cmd == "find_assets":
            return text("Packages/com.unity.2d.sprite/Square.png")
        if cmd == "screenshot":
            (self.root / "Temp/harness-screenshot.png").write_bytes(png())
            if not req.get("play_seconds"):
                return {"ok": True, "data": {"path": "Temp/harness-screenshot.png", "width": req["width"], "height": req["height"]}}
            threading.Thread(target=self.do_play, args=(req,), daemon=True).start()
            return {"ok": True, "data": {}}
        return super().handle(req)

    def do_play(self, req):
        self.stop()  # entering Play mode reloads the domain
        time.sleep(self.reload_seconds)
        self.start()
        time.sleep(0.1)
        result = {"finishedAtTicks": time.time_ns(), "path": None if self.shot_error else "Temp/harness-screenshot.png",
                  "width": req["width"], "height": req["height"], "error": self.shot_error, "logs": self.play_logs}
        self.stop()  # result is written, then leaving Play mode reloads again
        (self.root / bridge.SHOT_FILE).write_text(json.dumps(result))
        time.sleep(self.reload_seconds)
        self.start()


@pytest.fixture
def scene(root):
    fake = FakeSceneUnity(root)
    yield fake
    fake.close()


def test_scene_round_trip(root, scene, yes):
    assert run_tool(root, "create_gameobject", {"name": "Player", "parent": ""}, approve=yes) == "created Player"
    assert run_tool(root, "add_component", {"path": "Player", "component": "SpriteRenderer"}, approve=yes) == \
        "added SpriteRenderer to Player"
    r = run_tool(root, "set_property", {"path": "Player", "component": "SpriteRenderer", "property": "m_Color",
                                        "value": "red"}, approve=yes)
    assert r == "set Player SpriteRenderer.m_Color = red"
    assert "Player [Transform, SpriteRenderer]" in run_tool(root, "list_hierarchy", {})
    assert scene.requests[2] == {"cmd": "set_property", "path": "Player", "component": "SpriteRenderer",
                                 "property": "m_Color", "value": "red"}


def test_delete_and_save_scene_round_trip(root, scene, yes):
    run_tool(root, "create_gameobject", {"name": "Enemy", "parent": ""}, approve=yes)
    run_tool(root, "create_gameobject", {"name": "Gun", "parent": "Enemy"}, approve=yes)
    assert run_tool(root, "delete_gameobject", {"path": "Enemy"}, approve=yes) == "deleted Enemy and its 1 child object(s)"
    assert "Enemy" not in run_tool(root, "list_hierarchy", {})
    assert run_tool(root, "delete_gameobject", {"path": "Enemy"}, approve=yes).startswith("error: Unity: no GameObject")
    assert "untitled" in run_tool(root, "save_scene", {"path": ""}, approve=yes)
    assert run_tool(root, "save_scene", {"path": "Assets/Scenes/Main.unity"}, approve=yes) == "saved Assets/Scenes/Main.unity"
    assert run_tool(root, "save_scene", {"path": ""}, approve=yes) == "saved Assets/Scenes/Main.unity"  # now it has a path


def test_scene_changes_need_approval_reads_do_not(root, scene):
    assert run_tool(root, "delete_gameobject", {"path": "Main Camera"}).startswith("denied by user")
    assert run_tool(root, "save_scene", {"path": ""}).startswith("denied by user")
    assert run_tool(root, "create_gameobject", {"name": "X", "parent": ""}).startswith("denied by user")
    assert run_tool(root, "set_property", {"path": "a", "component": "b", "property": "c", "value": "1"}
                    ).startswith("denied by user")
    assert scene.requests == []  # nothing reached Unity
    run_tool(root, "list_hierarchy", {}, approve=must_not_ask)
    run_tool(root, "find_assets", {"filter": "t:Sprite"}, approve=must_not_ask)
    run_tool(root, "screenshot", {"play_seconds": 0}, approve=must_not_ask)


def test_unity_errors_go_back_to_the_model(root, scene, yes):
    r = run_tool(root, "add_component", {"path": "Nope", "component": "SpriteRenderer"}, approve=yes)
    assert r == "error: Unity: no GameObject at path 'Nope' (paths come from list_hierarchy)"
    assert "wrong_type" in run_tool(root, "screenshot", {"play_seconds": "1"})


def test_edit_mode_screenshot_is_copied(root, scene):
    r = run_tool(root, "screenshot", {"play_seconds": 0})
    assert r.startswith(bridge.SHOT_PREFIX + ".harness/screenshots/") and r.endswith(".png (640x360)"), r
    shot = root / r[len(bridge.SHOT_PREFIX):].rsplit(" (", 1)[0]
    assert shot.read_bytes() == png()
    assert len(scene.ports) == 1  # no reload


def test_play_mode_screenshot_survives_two_reloads(root, scene):
    scene.play_logs = [{"type": "Error", "message": "NullReferenceException", "stack": "at Player.Update"}]
    r = run_tool(root, "screenshot", {"play_seconds": 1})
    lines = r.splitlines()
    assert lines[0].startswith(bridge.SHOT_PREFIX), r
    assert lines[1:] == ["console during 1s of Play mode:", "[Error] NullReferenceException", "    at Player.Update"]
    assert len(scene.ports) == 3  # entered and left Play mode
    assert bridge.request(root, "ping")["unityVersion"] == "fake"  # and the bridge is back


def test_play_mode_screenshot_error(root, scene):
    scene.shot_error = "Unity did not enter Play mode (fix compile errors first; see console)"
    assert run_tool(root, "screenshot", {"play_seconds": 1}) == f"error: screenshot failed: {scene.shot_error}"


def test_play_seconds_range(root, scene):
    assert run_tool(root, "screenshot", {"play_seconds": bridge.MAX_PLAY_SECONDS + 1}).startswith(
        "error: play_seconds must be")


def test_agent_sends_only_the_newest_screenshot(root, scene, fake_model):
    shot = {"action": "tool", "tool": "screenshot", "args": {"play_seconds": 0}}
    call, prompts = fake_model([shot, shot, {"action": "final", "text": "done"}])
    assert run("t", root, call=call) == "done"
    first, second = call.images[1][0], call.images[2][0]
    assert call.images[0] == [] and len(call.images[1]) == len(call.images[2]) == 1 and first != second
    assert "[image attached after the transcript]" in prompts[1]
    assert prompts[2].count("[earlier screenshot, not shown]") == 1
    assert prompts[2].count("[image attached after the transcript]") == 1


def test_failed_screenshot_attaches_no_image(root, fake_model):  # no Unity running
    call, _ = fake_model([{"action": "tool", "tool": "screenshot", "args": {"play_seconds": 0}},
                          {"action": "final", "text": "done"}])
    run("t", root, call=call)
    assert call.images == [[], []]


# ---------- call_claude: images go in as stream-json ----------

@pytest.fixture
def fake_cli_run(monkeypatch):
    """Replace subprocess.run in harness.model; records (cmd, stdin) and answers with `stdout`."""
    seen = []

    def install(stdout):
        def fake_run(cmd, input, **kw):
            seen.append((cmd, input))
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        monkeypatch.setattr(model.subprocess, "run", fake_run)
        return seen

    return install


ACTION = {"action": "final", "text": "ok"}


def test_call_claude_sends_images_as_stream_json(tmp_path, fake_cli_run):
    img = tmp_path / "shot.png"
    img.write_bytes(png())
    seen = fake_cli_run("\n".join(json.dumps(e) for e in [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": []}},
        {"type": "result", "subtype": "success", "is_error": False, "structured_output": ACTION, "usage": {"output_tokens": 3}},
    ]) + "\n")
    assert model.call_claude("the transcript", "sys", images=[str(img)]) == (ACTION, {"output_tokens": 3})
    cmd, stdin = seen[0]
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    content = json.loads(stdin)["message"]["content"]
    assert content[0] == {"type": "text", "text": "the transcript"}
    assert base64.b64decode(content[1]["source"]["data"]) == png()


def test_call_claude_without_images_is_unchanged(fake_cli_run):
    seen = fake_cli_run(json.dumps({"subtype": "success", "is_error": False, "structured_output": ACTION}))
    assert model.call_claude("the transcript", "sys")[0] == ACTION
    cmd, stdin = seen[0]
    assert stdin == "the transcript"
    assert "--input-format" not in cmd and cmd[cmd.index("--output-format") + 1] == "json"


def test_call_claude_stream_without_result(tmp_path, fake_cli_run):
    img = tmp_path / "shot.png"
    img.write_bytes(png())
    fake_cli_run(json.dumps({"type": "system", "subtype": "init"}) + "\n")
    with pytest.raises(model.ModelError, match="unparseable CLI output"):
        model.call_claude("t", "sys", images=[str(img)])
