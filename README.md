# Remora

A Claude-Code-style CLI agent for Unity 2D, written from scratch as a learning project. You type a task ("add a player
that moves with WASD"), and Remora reads and edits your scripts, compiles them in the open Unity Editor, fixes the
compiler errors, builds the scene and takes a Play-mode screenshot to check the result.

It rides on the official Claude Code CLI (`claude -p`), so it runs on your own Claude Code login (Pro/Max). There's no
API key and no Anthropic SDK.

## How it works

```
 you ──task──▶ Python harness ──transcript──▶ claude -p  (structured JSON action, no tools of its own)
                    │   ▲                          │
                    │   └────── action ◀───────────┘
                    │         {tool, args} or {final, text}
                    ▼
        validate args → ask for approval → run tool → append result → repeat
                    │
        files, grep, bash                Unity tools ──TCP (localhost)──▶ unity-bridge (C# Editor package)
                                                       or official `unity` CLI    compile, console, scene, screenshot
```

- **Agent loop** (`harness/agent.py`): the harness owns the transcript and sends it in full on every call, because
  `claude -p` runs stateless with `--tools ""`. The model answers with one JSON action that matches a schema. The
  harness validates the arguments, asks you before anything that writes, runs the tool and feeds the result back.
  Tool errors go back to the model as text; they never crash the run.
- **Auto-compile:** after any `.cs` write or edit, the harness compiles in Unity and appends the errors to the result.
  The run stops when the code still doesn't compile after 3 more fixes in a row.
- **Unity bridge** (`unity-bridge/`): a UPM package that runs a localhost socket inside the Editor and queues commands
  onto the main thread. It survives the domain reload that every compile triggers: the port is re-read on each retry,
  and compile results come back through a file.
- **Context management:** the newest 6 turns go in full. Older tool results are cut, and past about 15k tokens the
  oldest turns become one-line notes.
- **Learning from corrections:** if you correct the same kind of thing twice in one session, the model calls `remember`
  and saves a rule to the project's `AGENTS.md`. Every later run reads that file.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- [Claude Code](https://claude.com/claude-code), logged in (`claude` on PATH)
- Unity 2021.3+ with the Editor open on the project (Unity 6 works with the official `unity` CLI too)

## Quick start

```bash
uv sync
uv tool install -e .        # puts `remora` on PATH
```

Add the bridge to your Unity project's `Packages/manifest.json` under `"dependencies"`:

```json
"com.maybesomeharness.bridge": "file:/path/to/MaybeSomeHarness/unity-bridge"
```

In Unity, set **Preferences → General → Interaction Mode → No Throttling**. Otherwise a background Editor barely
ticks, and requests time out.

Then, from the Unity project folder:

```bash
remora                                        # interactive UI
remora "add a coin that disappears when the player touches it" --model haiku   # one task, then exit
```

Options: `--project <dir>` (default `.`), `--model haiku|sonnet|opus` (default `sonnet`), `--max-turns N` (default
40), `--fast-model haiku|sonnet` (routine turns go to a cheaper model), `--bypass-permissions` (nothing is asked, bash
included; use it only in a throwaway project).

In the UI: `/help`, `/model [name]`, `/usage [hours]`, `/exit`. When asked to approve, Enter means no, and any other
text is sent to the model as feedback.

**Try it on a throwaway Unity project first.** Remora writes files and runs shell commands you approve.

## Tools the model can use

| Kind | Tools |
|---|---|
| Files | `read_file`, `list_dir`, `grep`, `write_file`\*, `edit`\* |
| Shell | `bash`\* |
| Unity | `compile`, `console`, `list_hierarchy`, `find_assets`, `create_gameobject`\*, `add_component`\*, `set_property`\*, `delete_gameobject`\*, `save_scene`\*, `screenshot` |
| Memory | `remember`\* (adds a rule to `AGENTS.md`) |

\* needs your approval. Every path must resolve inside the project root.

## Tests and evals

```bash
uv run pytest                 # 142 tests, fake model and fake Unity: no quota, no Editor needed
uv run python -m harness.usage --project <dir> --hours 5      # tokens per run, from the logs
uv run python -m harness.evals --project /tmp/<throwaway-unity-project> --model haiku
```

The evals are 8 small 2D tasks (player movement, coin pickup, score UI, enemy patrol, scene reset, fixing compile
errors, two scripts that depend on each other, extending an existing script). Each one is checked with regexes plus a
clean compile. Haiku passes 8/8, with 2 to 4 model calls per task. Results go to `evals/results.csv`, tagged with the
harness commit.

## Things I learned building it

- **`--json-schema` turns your tool list into a trap.** If the system prompt describes tools, the model tries to call
  them natively instead of returning the structured action. The prompt has to say the harness runs them.
- **Every compile restarts the bridge.** A successful compile reloads the Unity domain, so the socket dies mid-reply
  and the port changes. Results go through a file, and the client re-reads the port on every retry.
- **Unity 6 import workers run `[InitializeOnLoad]` too.** One overwrote the bridge's port file until the bridge
  learned to skip those processes.
- **Cutting context too hard costs more.** A 3-turn window made the model re-read the same files in a loop; 6 turns
  fixed it.
- **`claude -p` doesn't cache the transcript,** only the system prompt, so every call re-sends the whole history.
  That's why the context limits exist.

## Limitations

- Unity 2D only, and the Editor must be open.
- Building a scene costs about one model turn per property, so a small level can use the whole turn limit.
- The console buffer is cleared on every domain reload.
- No undo yet: use version control on the Unity project.
