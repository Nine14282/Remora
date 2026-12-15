import pytest
from prompt_toolkit.document import Document

from harness import ui
from harness.ui import SlashCompleter, handle_command, make_approver


class FakeSession:
    def __init__(self, answer):
        self.answer = answer

    def prompt(self, _, **kw):
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


@pytest.mark.parametrize("answer,expected", [
    ("y", (True, "")), ("YES", (True, "")), ("", (False, "")), ("n", (False, "")),
    ("use edit instead", (False, "use edit instead")),
    (EOFError(), (False, "no interactive user available to approve")),
])
def test_approver(answer, expected):
    assert make_approver(FakeSession(answer))("bash", {"command": "ls [x]\nsecond"}) == expected


def complete(text):
    return [c.text for c in SlashCompleter().get_completions(Document(text), None)]


def test_completer():
    assert complete("/") == ["/help", "/model", "/usage", "/exit"]
    assert complete("/m") == ["/model"]
    assert complete("/model ") == ["haiku", "sonnet", "opus"]
    assert complete("/model s") == ["sonnet"]
    assert complete("fix the bug") == [] and complete("/usage 3") == []


def test_commands(root, monkeypatch):
    monkeypatch.setattr(ui, "console", ui.Console(stderr=True, record=True))
    state = {"model": "sonnet"}
    assert handle_command("/model opus", state, root) is False and state["model"] == "opus"
    assert handle_command("/model gpt", state, root) is False and state["model"] == "opus"
    assert handle_command("/usage x", state, root) is False
    assert handle_command("/usage 2", state, root) is False
    assert handle_command("/help", state, root) is False
    assert handle_command("/nope", state, root) is False
    text = ui.console.export_text()
    assert "unknown model" in text and "no runs in the last 2h" in text and "unknown command /nope" in text
    assert handle_command("/exit", state, root) is True and handle_command("/quit", state, root) is True


def test_welcome(root, monkeypatch):
    def welcome_text(width):
        monkeypatch.setattr(ui, "console", ui.Console(stderr=True, record=True, width=width))
        ui.welcome(root)
        return ui.console.export_text()
    wide, narrow = welcome_text(140), welcome_text(30)  # 140: the long tmp path must not wrap
    assert "██" in wide and str(root.resolve()) in wide and "no AGENTS.md" in wide
    assert "██" not in narrow and "Unity 2D agent harness" in narrow
    (root / "AGENTS.md").write_text("- rule\n")
    assert "no AGENTS.md" not in welcome_text(140)
