import pytest

from harness import bridge


@pytest.fixture(autouse=True)
def fast_bridge(monkeypatch):
    """Every test: shrink the bridge waits and never call a real `unity` CLI installed on this machine."""
    monkeypatch.setattr(bridge, "CONNECT_WAIT", 1.0)
    monkeypatch.setattr(bridge, "RELOAD_WAIT", 5.0)
    monkeypatch.setattr(bridge, "COMPILE_WAIT", 3.0)
    monkeypatch.setattr(bridge, "PLAY_WAIT", 3.0)
    monkeypatch.setattr(bridge, "POLL", 0.05)
    monkeypatch.setattr(bridge, "UNITY_CLI", "no-such-unity-cli")


@pytest.fixture
def root(tmp_path):
    """Project root one level inside tmp_path, so tests can put files "outside the project" in tmp_path."""
    p = tmp_path / "proj"
    p.mkdir()
    return p


@pytest.fixture
def yes():
    """Approval callback that allows everything."""
    return lambda name, args: (True, "")


@pytest.fixture
def fake_model():
    """Factory for a fake `call_claude`: returns the given actions in order and records every prompt
    (and, in call.images / call.models / call.systems, the image paths, model and system prompt of each one)."""

    def make(actions, usage=None):
        prompts = []

        def call(prompt, system, model, cwd, images=()):
            prompts.append(prompt)
            call.systems.append(system)
            call.images.append(list(images))
            call.models.append(model)
            return actions[len(prompts) - 1], dict(usage or {})

        call.images, call.models, call.systems = [], [], []
        return call, prompts

    return make
