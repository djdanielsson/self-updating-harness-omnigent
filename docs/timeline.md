# Conversation timeline and Git worktrees

Use `/fork [ID] [--at TURN]` to open a new session from a completed turn.
Without `--at`, the fork includes the full saved conversation. The new session
starts with the source session's current harness draft and model settings. A
fork opens its own conversation and leaves the source conversation available
through `/sessions`.

Use `/rewind TURN` to keep that turn and remove later conversation entries
and their file-tool changes. Confirm the operation in the terminal. Turn
`0` starts again from the beginning of the conversation. An interrupted
request after the selected turn is also discarded. Rewind needs `--write`
when it must restore workspace files.

Rewind covers edits from the built-in file tools, including batches, moves,
deletions, and created directories. It preserves unrelated working-tree
changes and stops if a path was changed outside the file tools or a directory
contains additional files. Changes made by shell commands, extensions, and
checks stay in the workspace. File checkpoints are bounded by the same limits
as `/undo`, and rewind stops when a required checkpoint is missing or expired.
For conversations saved before turn checkpoints were available, rewind can
cross completed turns whose recovery logs contain no file edits.

Run `h2 tui --worktree --write` or `h2 run --worktree --write "TASK"` to
start a fresh session in a separate Git worktree. From the terminal, use
`/new --worktree` to start an isolated session. Git creates a detached worktree
at the source checkout's committed HEAD. Local edits and untracked files in
the source checkout stay there.

Worktrees persist across restarts. Resume from the original project with
`--resume SESSION` or the terminal session picker to continue in the same
worktree. A fork from an isolated session starts a separate worktree at that
session's committed HEAD. Conversation turn numbers select transcript history.
Uncommitted files stay in the worktree where you made them.
