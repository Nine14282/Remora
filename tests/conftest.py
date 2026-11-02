import pytest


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
    """Factory for a fake `call_claude`: returns the given actions in order and records every prompt."""

    def make(actions, usage=None):
        prompts = []

        def call(prompt, system, model, cwd):
            prompts.append(prompt)
            return actions[len(prompts) - 1], dict(usage or {})

        return call, prompts

    return make
