# Working in the standalone terminal

Start with `h2 --project myapp` after [setting a model](providers.md). Read-only file and Git tools are available by default. A selected catalog or extension can still execute programs. Use an isolated runner with only the files and network access the task needs.

## Plan a task

Enter `/plan TASK` or `/plan on`. The model can inspect files and Git, and write a task list. In this mode it has no file mutations, shell commands, project checks, extensions, subagents or harness proposals. Finishing a planning response records a discussion. It does not verify the implementation. Leave planning with `/plan off` before asking for changes. The mode and checklist survive resume, and `/clear` resets them.

Use [`/todo` or `/tasks`](terminal-ui.md#track-todos) to view and edit the checklist. The model can start tracking from the first prompt with the `todo` tool. Its actions are `list`, `add`, `start`, `done`, `open`, `edit` and `remove`. For example, `{"action":"add","texts":["Fix the parser","Run tests"]}` adds two items together. Use `{"action":"start","item":2}` to mark the second item in progress. Task statuses are advisory. Completion checks run independently in coding mode.

## Control the work

- Use `@src/app.py` or `@"src/my file.py"` to send a file excerpt and its applicable `AGENTS.md` notes. `/image PATH` attaches one PNG or JPEG up to 4 MiB to the next task. Use `/image` to remove the attachment. The command-line equivalent is `--image PATH`.
- `/model` lists the models this runner can reach and then the thinking levels the provider supports. `/model ID [THINKING]` switches directly. The choice applies to the next turn and is restored when you resume or fork the conversation. See [inference providers](providers.md).
- `--write` enables [file mutations](files.md). With `--ask`, every write needs approval. Moves and deletions require permission. See [remembered approvals and background jobs](shell.md). `--write --shell` enables Bash with a fresh permission prompt for each command. Read the entire request before typing `allow` in the TUI or `yes` at the interactive CLI prompt. Without a terminal, permission requests are denied.
- Shell commands run from the workspace for up to 90 seconds with a minimal environment. They have the runner account's access to the host. Review `/changes` and use `/undo` for the last file-tool transaction. Shell commands, checks, external tools and manual edits are outside the checkpoint history.
- Use `--subagents 2` for up to two read-only delegated tasks per prompt, with the same model and endpoint. Each receives its own instruction and can inspect files and Git for up to eight model responses. They cannot delegate again. Independent reads may run concurrently when no hooks need to run.
- During a task, enter a second message or `/queue TASK` to run it after success. `/steer MESSAGE` corrects the current task at the next model or tool boundary. Esc interrupts. Unsent follow-ups return to the editor on interruption or failure.

## Recover or branch

Use Ctrl+R or `/resume` to pick a conversation. `/search TEXT` searches completed prompts and answers in this project and returns up to 30 matching turns. Use `/timeline` to list the latest 30 turns, or `/timeline 31` to list turns before 31. [Rewind or fork from a turn](timeline.md) After an interruption or a blocked response, inspect `/tools` and the checkout. `/recover` sends the latest unfinished request and recent tool exchanges to the model. If a call had started without returning a result, Harness² marks its outcome unknown. The journal never reissues that call itself. The model can request new actions, so inspect the workspace before continuing. `/retry` issues the last prompt again and can repeat side effects. Reattach an image if needed.

`/rename TITLE` names a saved chat. `/fork ID` copies the visible conversation, summary, version pin, draft and learning budget. The branch receives a copy of the completed tool context through the selected turn, with its own journal and file history. All sessions in one checkout see the same files. Use separate Git worktrees to isolate edits. `/clean` starts an empty baseline chat and leaves existing sessions available.

Use `/context` to inspect recent message counts, configured window, last task usage and failed checks. Usage and pricing depend on the provider. `--auto-compact` considers the recent history including tools, the message limit and an approximate text budget from `H2_CONTEXT_WINDOW`. The estimate does not tokenize images or tool schemas. Compression summarizes completed user and assistant messages. It can cost extra model requests. See [data stored locally](storage.md#standalone-conversations).

## Adapt and publish

Start with an operator-owned [check catalog](rules.md). For example, `h2 --project billing --catalog /trusted/checks.json --learning-budget '{"total":4,"hooks":1}'` allows up to four accepted patches and at most one hook-changing patch. A failed before-hook blocks the action. Failed hooks are rechecked at completion. Optionally pass `--auto-rollback` to revert a single new draft change when a newly required check exhausts its repair limit. The task stays blocked. File edits and consumed learning budget remain.

| Command | Result |
| --- | --- |
| `/harness diff`, `/harness history` | Review the draft, its events and published versions |
| `/harness save v1`, `/harness promote v1` | Save a version and select it for future project sessions |
| `/harness fork v1` | Start a new conversation from a saved version |
| `/harness freeze locked` | Copy this conversation to a new session with adaptation disabled |
| `/harness revert` | Restore the preceding draft once |
| `/harness rollback` | Restore the previous project default while leaving existing sessions pinned |
| `/harness evaluate v1 fixtures.json` | Compare check plans on [positive and negative fixtures](learning.md) |
| `/harness export v1 bundle.json` | Write version ancestry to a new file |
| `/harness import copy bundle.json` | Validate the bundle against this project's catalog and import it |

## Optional extensions

Pass `--extensions /trusted/extensions.json` to the TUI or `h2 run`. Keep the configuration, skill directory and all executables outside the checkout and under operator control. Enabling an MCP server authorizes its process to start and list tools at task startup. Commands, MCP calls, network requests and diagnostics each require approval. Skill text is advisory and can be retrieved without a prompt. The model sees tool descriptions and results, so configure only trusted programs and endpoints.

This example shows each optional setting. Remove entries for services you have not installed. Install `python -m pip install '.[companion]'` from this repository for MCP support.

```json
{
  "skills": "/trusted/skills",
  "commands": {
    "project_info": {
      "description": "Return the current build information",
      "argv": ["/trusted/bin/project-info"],
      "parameters": {"type": "object", "properties": {}, "additionalProperties": false}
    }
  },
  "servers": {"docs": ["/trusted/bin/docs-mcp"]},
  "lsp": ["/trusted/bin/language-server", "--stdio"],
  "fetch_hosts": ["docs.example.org"],
  "search_url": "https://search.example.org/search"
}
```

- Skills use `NAME/SKILL.md` files up to 8 KiB. Custom commands receive the model's argument object as a single extra JSON argument. Validate it in the executable. Commands inherit the workspace as their current directory.
- MCP connects over stdio and returns text results. The diagnostics tool uses the LSP 3.17 single-document pull protocol. Servers that only publish diagnostics need a compatible adapter.
- Fetch uses exact HTTPS hostnames on port 443 without following redirects. Search sends `q` and `format=json` to a configured SearXNG-compatible HTTPS endpoint. Keep network egress restrictions in place and exclude credentials from URLs.
