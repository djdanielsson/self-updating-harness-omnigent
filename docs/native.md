# Rust runtime and Ratatui terminal

The `rust-runtime` branch includes the `h2-native` terminal and the Rust agent loop. It uses the existing Harness² package as a host, so standalone sessions, saved harness versions and worker proposals remain readable by both terminals.

## Try it locally

From the branch checkout on Linux or macOS, install Rust 1.88 or newer, Python 3.11 or newer, and Git. Use your existing Harness² Python environment or install the package in one.

```sh
python -m pip install -e .
cargo build --locked --release --manifest-path native/Cargo.toml
export H2_NATIVE_PYTHON="$(command -v python)"
./native/target/release/h2-native --project myapp --write --ask --workers 2
```

The terminal uses the usual `H2_BASE_URL`, `H2_MODEL`, `H2_API_KEY` and `H2_DATABASE_URL` settings. Type `/demo` to try the full turn loop offline. The demo learns a harness rule, sees its check fail, repairs a file, and verifies the updated rule. Use `/help` for the current command list.

- Enter sends. Ctrl+J inserts a newline. Tab completes an unambiguous slash command. Page Up and Page Down scroll, and Ctrl+End follows the latest output.
- Ctrl+R opens the saved-session picker. Use the arrow keys and Enter. Ctrl+N starts a fresh session. `/resume ID` selects a session directly. `/clean` starts at the baseline harness.
- Use `/compact` to summarize old turns. Set `H2_CONTEXT_WINDOW` to the model's capacity for the context meter.
- Use `/todo` and `/plan` to view the checklist and enter planning mode. Use `/workers`, `/worker TASK`, `/review ID` and `/merge ID` for isolated work.
- When prompted to approve, type `allow` and press Enter. Esc denies or interrupts the current turn. Ctrl+C exits the terminal.
- `/save NAME` saves the current harness revision. `/promote NAME` selects it for future sessions in the project. `/diff` shows draft changes and `/changes` shows workspace edits.

Use `h2-native run --json "Task"` for scripts with the existing standalone options. Set `H2_NATIVE_CORE` to the absolute binary path to exercise the Rust loop from the Python CLI or Textual interface. The Python CLI uses the Python loop when this variable is unset.

This terminal uses plain-text messages and diffs. Rich Markdown, inline file completion, clipboard image shortcuts and remembered approval choices are still available in the Textual UI. The Ratatui terminal supports explicit `/image PATH` and one-time interactive approvals.

## Omnigent on a host or in K3s

Copy the compiled `h2-native` into the same host or runner image that imports the Harness² Python wheel. Build for that image's architecture and Linux libc. Point `H2_NATIVE_CORE` at the executable inside the runner, for example `/usr/local/bin/h2-native`. This is a runner environment variable. Keep using the existing `executor.harness: harness2` configuration and controller binding. The executable needs no Python interpreter inside the core subprocess. The Omnigent application continues to run in Python.

To use Ratatui in the Omnigent web Terminal tab on an isolated Linux runner, follow the [host image instructions](omnigent.md#open-the-same-conversation-in-terminal). The pane shares the existing chat session.

The Python adapter still evaluates inference and tool policy, dispatches upstream tools, handles steering and cancellation, and publishes Omnigent events. It opens model connections and controller grants in the Python process. The native subprocess receives protocol messages and starts with an empty environment. Existing runner isolation applies.

## What runs where

| Component | Implementation |
| --- | --- |
| Terminal rendering, editor, keyboard, saved-session picker and context meter | Ratatui and Crossterm in the Rust executable |
| Turn sequencing, context trimming, planning phase, steering checkpoints, repair and completion gating | Rust loop using the same hosted capabilities in standalone and Omnigent |
| Inference providers, tool validation and dispatch, file checkpointing, worker worktrees and subprocesses, adaptive rules, storage, controller API | Existing Python services |
| Omnigent registration, authentication, tool policy, session binding and runner events | Python adapter |

The processes communicate over a versioned JSON Lines protocol on stdin and stdout. Each request has a single reply. Rust controls the turn and delegates privileged operations to the host. The host continues to validate model replies, tool arguments and check receipts before the loop sees them. A configured runtime failure blocks the turn with a recoverable journal. Operators choose the runtime through trusted configuration.

The migration retains Python dependencies for the standalone host. Additional process sandboxing, native storage and native provider transports are outside this branch.
