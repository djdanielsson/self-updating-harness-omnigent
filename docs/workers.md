# Isolated coding workers

In a Git repository with at least one commit, open the standalone terminal with your usual model settings.

```sh
h2 --project myapp --session invoices --write --workers 2
```

Try two independent assignments. Each command returns control to the editor immediately.

```text
/tasks add Add a regression test for an empty invoice
/worker --item 1
/worker --read-only Trace how an invoice reaches the API and identify edge cases
/workers
```

Workers start from **committed HEAD**. Commit any dependencies they need first. They cannot see local edits, untracked files, another worker’s edits, or the parent conversation. When the workspace is a subdirectory, workers stay scoped to that directory. The session checklist is shared as reference material. Checklist edits and messages arrive at a worker's next model boundary. The parent owns checklist updates. Mark a verified item complete with `/tasks done 1`.

## Follow work and review changes

Each row shows a worker ID, activity, model, turns, tokens and task. A tilde marks estimated usage. Replace `ID` below with the ID shown in your terminal.

| Command | Effect |
| --- | --- |
| `/workers ID` | Inspect the assignment, limits and latest report |
| `/tell ID Focus on the API endpoint` | Queue a correction |
| `/cancel ID` | Stop the worker and drop temporary edits |
| `/review ID` | Read the report, full proposed diff and digest |
| `/merge ID` | Review again, then type `allow` to apply once |
| `/discard ID` | Remove a finished report and any pending proposal |

You can inspect, steer or cancel a worker while the parent is thinking. Esc cancels the current parent turn and its delegated work. Manually started workers can keep running while you work. Leaving the session or quitting cancels active workers and removes their temporary worktrees. Completed reports and pending proposals survive a restart. Use `h2 --project myapp --resume invoices --write` from the same checkout. A new session or fork starts with an empty worker list. Use `/discard` to make room after 64 saved reports, or `/clear` to erase the conversation and its workers.

A merge requires coding mode, `--write`, and fresh approval. Remembered permissions cannot approve it. The parent checks the workspace identity and each affected file's original bytes and executable bit. A changed base or conflicting creation stops the whole batch. If the parent has moved on, inspect the conflict and rerun the assignment against an updated commit. There is no automatic Git commit, staging or push.

Parent file hooks and completion checks apply. Manual merges get a timeline turn. Use `/undo` for the latest file transaction or `/rewind` for later turns. A failed verification retains the applied changes for inspection. Resolve outstanding checks before clearing the session.

## Limits and delegation

- You can start up to three concurrent manual workers by default. `--workers N` permits the parent model to launch up to N tasks per prompt and sets the shared concurrency limit when N is positive. Values range from 0 to 8. Zero disables model launches. The existing `--subagents` option is for synchronous read-only research in the parent's checkout.
- Without `--write`, all workers are read-only. Use `/worker --read-only TASK` for a single research assignment when writes are enabled. Workers have scoped file tools. They cannot run shell commands, checks, extensions, further workers or harness changes.
- Workers use the current endpoint and model. Select another allowed model and thinking level with `/worker --model MODEL --effort high TASK`. Configure `H2_ALLOWED_MODELS` and `H2_MODEL_EFFORTS` to restrict choices.
- Default limits are 12 requests, 64,000 input and output tokens combined, and 300 seconds of worker execution. Set ceilings with `--worker-turns`, `--worker-tokens` and `--worker-timeout`. Lower them for one assignment with `/worker --turns 6 --tokens 32000 --seconds 90 TASK`. The runner estimates the next request before sending. A provider can still bill a response that crosses the budget. Harness² discards that response before its tool calls run.
- Proposals include tracked and unignored UTF-8 files. Git-ignored additions and empty directories are excluded. Review limits are 32 files, 24,000 bytes and 400 lines per file, and 96,000 bytes of diff. Split larger tasks. Git checkout transformations can cause a base conflict.
- Treat reports and diffs as untrusted. Proposals include file contents stored in the session database. Protect the database and the managed worktree directory. Git worktrees share repository metadata. Use a separate OS sandbox when you need process isolation.

For scripts, use `h2 run --workers 2 --write --json "Delegate two independent tasks and review their changes"`. The model can start, message, wait for and cancel its own workers. It must read the full proposal before asking to merge that digest. Noninteractive runs cannot approve merges. The JSON result includes worker IDs and statuses. Resume in the terminal to review pending changes. The parent’s context meter measures its own request. Delegated worker usage is included in reported task totals when available.

These controls are for standalone `h2` and `h2 run`. The Omnigent executor retains its provider-managed dispatch and permissions.
