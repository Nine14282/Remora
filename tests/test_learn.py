"""AGENTS.md project rules, session history and the remember tool (learning from a correction asked for twice)."""
from harness import agent, tools


def test_remember_creates_then_appends_to_section(root, yes):
    (root / "AGENTS.md").write_text("# Rules\n\n- be brief\n\n## Other\n\n- x\n")
    assert tools.run_tool(root, "remember", {"rule": "Use  PascalCase\nfor scripts"}, approve=yes).startswith("remembered")
    tools.run_tool(root, "remember", {"rule": "Speeds are floats"}, approve=yes)
    assert "already in" in tools.run_tool(root, "remember", {"rule": "Speeds are floats"}, approve=yes)
    assert (root / "AGENTS.md").read_text() == ("# Rules\n\n- be brief\n\n## Other\n\n- x\n\n## Learned from corrections\n\n"
                                                "- Use PascalCase for scripts\n- Speeds are floats\n")
    # a section followed by another heading: the rule goes at the section's end, before the blank line
    (root / "AGENTS.md").write_text("## Learned from corrections\n\n- a\n\n## Later\n")
    tools.run_tool(root, "remember", {"rule": "b"}, approve=yes)
    assert (root / "AGENTS.md").read_text() == "## Learned from corrections\n\n- a\n- b\n\n## Later\n"


def test_remember_needs_approval_and_a_rule(root, yes):
    assert tools.run_tool(root, "remember", {"rule": "x"}).startswith("denied")
    assert tools.run_tool(root, "remember", {"rule": "  "}, approve=yes) == "error: rule is empty"
    assert not (root / "AGENTS.md").exists()


def test_run_sends_agents_md_and_session_history(root, fake_model):
    call, prompts = fake_model([{"action": "final", "text": "done"}] * 2)
    agent.run("first", root, call=call)
    assert "Project rules" not in call.systems[0] and prompts[0].count("first") == 1
    (root / "AGENTS.md").write_text("Use {braces} freely.\n")
    agent.run("make it blue", root, call=call, history=[("add a player", "added Player"), ("no, red", "made it red")])
    assert call.systems[1].endswith("Project rules (AGENTS.md):\nUse {braces} freely.\n")
    assert ("Earlier tasks in this session, oldest first:\n1. task: add a player\n   result: added Player\n"
            "2. task: no, red\n   result: made it red\n\nCurrent task: make it blue") in prompts[1]
