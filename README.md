# Harness² for Omnigent

Harness² runs its own model and tool loop. Run `h2` to open a full-screen terminal chat, use `h2 run` for one task, or select `harness2` as an Omnigent agent's executor. It supports OpenAI Chat Completions, Responses, Anthropic Messages and Ollama. See [inference providers](docs/providers.md) for credentials, reasoning, usage, pricing and context settings. No other coding agent, MCP server or controller is required for standalone use.

The model can change its private draft while it works. It can add checks for changed paths, write project guidance, change how much conversation it keeps and request a planning step. It can also add [skills, workflows and hooks](docs/learning.md) built from approved checks and guidance. Harness² validates each change, applies it on the next model request and checks the workspace before accepting completion. You decide what to save and which version future sessions inherit.

On the `rust-runtime` branch, the [native terminal guide](docs/native.md) shows how to build the Ratatui terminal and use the Rust loop with standalone Harness² or Omnigent.

## Open the terminal

Use Python 3.11 or newer, Git and a POSIX environment such as Linux or macOS. From the repository root, run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade .
h2
```

Run `h2 doctor` from your shell to check dependencies and model settings. Inside the terminal, type `/demo` and press Enter to try the terminal offline. You can also run `h2 demo` directly from your shell. Look for `FAIL  invoice.contract`, a repair, then `PASS  invoice.contract`. A new project session inherits one check and a clean session runs zero. The demo uses scripted model replies. It performs real file edits, check execution, saving and promotion in a temporary Git repository and database. It needs no model credentials and removes its test data.

## Run with a model

Choose a model that supports function calling. This example assumes a local Ollama server with `qwen3:8b` already installed. Substitute your provider's API root and model ID. Use HTTPS outside loopback and set `H2_API_KEY` through your environment if the endpoint needs a bearer token. The default Chat Completions provider appends `/chat/completions` to the base URL.

```sh
export H2_BASE_URL=http://127.0.0.1:11434/v1
export H2_MODEL=qwen3:8b
h2 --project myapp --session first
```

Try typing “Read README.md. Use propose_patch to add a short project testing guideline to policy.guidance. Summarize it.” Then ask a follow-up or enter `/diff`. An asterisk beside the starting version means your draft differs from it. Streamed text is a preview until the checks finish. Use `h2 tui --no-stream` for providers without streaming.

For interactive coding, start in a disposable checkout with a configured model.

```sh
h2 --project myapp --write --ask --shell --subagents 2 --auto-compact
```

Try “Review @README.md and find the test suite. Ask before running it.” Type `allow` to approve an action once or press Enter to deny. The shell has your runner account's permissions. Leave out `--shell` to disable it. Use [the coding guide](docs/coding.md) for planning, recovery and extensions. See [shell permissions](docs/shell.md) before remembering approvals.

### A typical coding session

1. Start with `/plan Trace the invoice workflow and propose tests`. Review the checklist with `/tasks`, then use `/tasks edit 1 Check both invoice consumers`.
2. Use `/plan off`, then ask the model to implement the plan. Type `@` and part of a filename and press Tab to insert it. Ctrl+O toggles tool output.
3. Review `/changes` and `/timeline`. Use `/fork review --at 2` to continue from a specific turn, or `/rewind 2` to undo later chat and file-tool changes after confirmation.

[Terminal shortcuts, themes and clipboard](docs/terminal-ui.md) · [Worktrees, forks and rewind](docs/timeline.md) · [Shell jobs and approvals](docs/shell.md)

### Built-in todo tracker

Ask the model to “Track the migration as todos and update each step as you work.” The `todo` tool is available from the first prompt. The terminal shows progress above the editor. Type `/todo` for the [full checklist](docs/terminal-ui.md#track-todos), or use `/todo add Run the migration tests` to add a step yourself.

### Parallel coding and context usage

Open a Git checkout with `h2 --write --workers 2`. Start a task with `/worker Add a regression test for empty input`, then keep working. Use `/workers` to find the ID, `/review ID` to read the diff and `/merge ID` to approve it. Each [isolated worker](docs/workers.md) starts from committed HEAD. Proposals survive a restart.

The [context meter](docs/terminal-ui.md) in the footer turns amber at 70% and red at 90%. Set `H2_CONTEXT_WINDOW` to your model’s token limit for window usage. Without a configured window, the bar shows estimated harness payload usage. Type `/context` for details.

### Inside the terminal

Type `/` to open the command list. The arrow keys select a command and Tab completes it. Enter sends a message, Ctrl+J adds a line, and ↑ recalls a previous prompt. Use Page Up and Page Down for scrollback, Ctrl+End to follow new output, Esc to stop a turn, and Ctrl+D to quit when idle. Cancelling keeps any completed edits.

| Command | Effect |
| --- | --- |
| `/session`, `/diff` | Inspect the session ID, rules and changes to the harness |
| `/save v1`, then `/promote v1` | Save a version and make it the default for future sessions |
| `/versions` | List saved versions and the project default |
| **Ctrl+N** or `/new` | Start a new conversation with the project default and its own draft |
| `/new --session review`, `/new v1`, `/clean` | Name a new session, pin a saved version, or start at the empty baseline |
| **Ctrl+R**, `/resume` or `/sessions` | Find a conversation in this project by title or ID. Use ↑ ↓ and Enter to open it |
| `/resume first` | Restore the transcript, summary, pinned version and private draft by session ID |
| `/compact` or `/compress` | Summarize earlier turns for the model and keep the original messages in scrollback |
| `/summary`, `/older` | Read the summary or load the preceding 30 turns |
| `/clear` | Delete this session’s stored messages and summary while keeping its harness |
| `/model`, `/model ID [THINKING]` | Pick a model from the endpoint catalog, then a thinking level, or switch directly |
| `/rename TITLE`, `/fork [ID]` | Rename this conversation or copy the chat and harness to a separate session |
| `/tools`, `/recover`, `/retry` | Review the last task, continue unfinished work or submit its prompt again |
| `/changes`, `/undo` | Review file-tool changes or reverse one file transaction |
| `/context`, `/image PATH` | Inspect usage or attach a PNG or JPEG to the next message |
| `/queue TASK`, `/steer MESSAGE` | Schedule a follow-up or correct the active task |
| `/harness help` | Manage versions, evaluate, import, export, freeze and roll back |
| `/plan on`, `/plan off` | Enter or leave read-only planning |
| `/todo`, `/tasks` | View the same saved checklist in planning and coding modes |
| `/todo add TEXT`, `/todo start N`, `/todo done N` | Add a task, mark it in progress or complete it |
| `/search TEXT`, `/timeline` | Search this project's conversations or inspect turn numbers |
| `/new --worktree`, `/worktree` | Start an isolated Git checkout or display the active path |
| `/shell COMMAND`, `/bg COMMAND`, `/jobs`, `/log ID`, `/stop ID` | Use persistent Bash and manage background jobs |
| `/worker TASK`, `/workers [ID]` | Start an isolated worker or inspect its progress and report |
| `/tell ID MESSAGE`, `/cancel ID` | Steer or stop a worker |
| `/review ID`, `/merge ID`, `/discard ID` | Inspect, apply or discard a proposal |
| `/permissions` | List remembered actions and revoke them |
| `/provider NAME`, `/fallback MODEL`, `/doctor` | Switch configured endpoints, choose a backup model or diagnose settings |
| `/help`, `/quit` | Show shortcuts or leave the terminal |

### Pick up where you left off

Completed prompts and final answers are saved automatically in the [local state database](docs/storage.md#standalone-conversations). Start a second conversation with Ctrl+N, then press Ctrl+R and search for a word from the first prompt. You can quit and resume directly from the shell with `h2 --project myapp --resume first`. Use `h2 sessions myapp` to list saved conversations. The picker also includes unfinished first tasks. Use `/recover` to continue the latest unfinished task. Earlier releases saved only harness drafts, which you can still open by ID.

Sessions share the checkout by default. Use `h2 --worktree` for separate Git worktrees, starting from committed HEAD. Launch with `h2 --project myapp --write` to enable editing or `h2 --project myapp --clean --frozen` for a fixed baseline.

### Compress context

Try `/compress keep API decisions and unfinished tests`. The optional text tells the model what to prioritize. Harness² sends earlier messages to the configured model without tools and saves a summary of up to 8 KiB. When multiple turns are available, the latest exchange stays verbatim. Future prompts include the summary plus recent unsummarized messages within the context budget. Compression saves context space, leaves the full transcript on disk and keeps the harness unchanged. A cancelled or failed compression leaves the previous summary intact.

Manual compression is the default. Add `--auto-compact` to `h2` or `h2 run` to summarize before a new task when unsummarized history reaches the harness message limit or half the runtime byte budget. Compression can use multiple model requests on long histories.

### Single tasks and scripts

Use `h2 run` when you want the result printed to your shell. For example, `h2 run --project myapp 'Summarize this checkout'` creates a new session.

Run from the desired checkout or pass `--workspace PATH`. Use a fresh session name each time or omit `--session` to generate one. If the model skips a proposal, the harness diff is empty. Use `h2 run --project myapp --resume first '…'` to continue the same conversation and draft across CLI and TUI runs.

- [File tools](docs/files.md) read, search and inspect Git by default. Add `--write` to enable file mutations. Use `--ask` for approval on every mutation.
- To authorize checks, pass `--catalog /trusted/checks.json`. The model chooses from these IDs. The catalog maps IDs to commands and must stay outside writable workspaces. Reuse it when loading rules that require those checks.
- A failing required check triggers at most one repair attempt, according to its rule. A failed or unverifiable completion exits nonzero. Use `--json` for structured output and `--max-turns` to override the default of 36 model responses per request. See the [shared TOML settings](docs/omnigent.md#response-limit-and-context-usage) for persistent configuration.
- Use a disposable, isolated checkout for untrusted work. File tools send requested contents to the provider. Keep secrets outside the checkout. Approved programs may execute project code even with file editing disabled.

## Save a harness from the shell

Review `h2 show first` and `h2 diff first` before publishing. Save an immutable version with the reviewed digest. Promotion changes the default for **new** sessions only. The first generation for an app is 0. For an existing app use the generation printed by `h2 head myapp`.

```sh
digest=$(h2 show first | python -c 'import json,sys; print(json.load(sys.stdin)["digest"])')
h2 save first --as v1 --expect "$digest"
h2 head myapp
h2 promote myapp v1 --expect 0
h2 run --project myapp 'Inspect your current harness and summarize its guidance.'
h2 run --project myapp --clean --frozen 'Inspect your current harness and summarize its guidance.'
```

| Start option | Initial harness |
| --- | --- |
| `--project myapp` | Current app default, or baseline if unpublished |
| `--project myapp --clean` | Empty baseline, with adaptation enabled |
| `--project myapp --version v1` | Exact saved revision |
| `--frozen` with any new session | Keep the starting harness fixed |

Clean mode leaves the checkout untouched when starting the session. Use separate worktrees if you also need isolated files. Without `--project`, the resolved workspace path determines the app key. Local state lives in `$XDG_STATE_HOME/harness2/state.sqlite3` (default `~/.local/state/harness2/state.sqlite3`). `H2_DATABASE_URL` overrides it. Use `h2 list myapp` to see versions and `h2 restore myapp baseline --expect 1` to undo the example promotion.

## Omnigent and testing

- [Install the Omnigent harness and run the sample agent](docs/omnigent.md)
- [Deploy a persistent controller and use h2-provision with Podman or K3s](docs/deployment.md)
- [Review storage, versioning and scoped runner access](docs/storage.md)
- [Define checks and adaptive policy](docs/rules.md)
- [Optional MCP compatibility for other agents](docs/companion.md)

For the full local suite install `python -m pip install '.[controller]' pexpect` and run `H2_RUN_E2E=1 python -m unittest discover -s tests -v`. This includes a temporary HTTP model endpoint. PostgreSQL tests use a separate disposable database specified by `H2_TEST_DATABASE_URL`. CI runs a separate Omnigent 0.26.0 job on Python 3.12. See the installation guide to run it locally.
