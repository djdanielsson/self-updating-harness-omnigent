# Standalone workspace tools

File paths are relative to the workspace. Use `.` to select the workspace root in listing, search, and Git tools. File reads and writes take normalized paths and support UTF-8 text up to 1 MiB. The file tools reject protected path components, symbolic-link files, hard-linked files, special files, and directory symlinks that leave the workspace or target protected names.

| Tool | Use |
| --- | --- |
| `list_files` | List one directory. |
| `find_files` | Find files recursively by glob. A bare glob such as `*.py` matches filenames at any depth. A pattern such as `src/**/*.py` starts at the selected search directory. |
| `grep` | Search for a literal string. Pass `pattern` to filter files or `ignore_case: true` for a case-insensitive search. Matches include the path, line number, and a bounded preview. |
| `read_file` | Read a bounded range of lines and get the digest needed by write tools. |
| `git_status` | Show staged, unstaged, and untracked paths in the workspace. |
| `git_diff` | Show unstaged tracked changes. Pass `staged: true` for the staged diff. |
| `git_log` | Show recent commit hashes and subjects, optionally scoped to a path. |

Recursive search skips dependency, build, and cache directories such as `.venv` and `node_modules`. Search and Git tools limit traversal or subprocess time and mark partial output with `truncated`. Git diffs preview text changes. Binary files and unsupported file types have an omission message.

## File writes and checkpoints

Enable standalone file writes with `--write`.

- `create_file` creates a new file in an existing directory. `mkdir` creates one directory.
- `edit_file` replaces exactly one occurrence of a string. `edit_files` applies up to eight such replacements to distinct files in one operation. If a target fails validation, the batch leaves every file untouched.
- `move_file` moves a file to a new path in an existing directory. `delete_file` removes a file. Both require its current digest and `move_file` requires a vacant destination.

Each successful file tool write saves a checkpoint. The standalone client can keep checkpoints in a private session directory outside the checkout so they are available after resuming. Checkpoint history holds up to 24 operations and 32 MiB. The file diff combines retained checkpoints. It summarizes files too large for an inline patch. Undo reverses the latest checkpoint as a single operation and refuses when a target has changed since then or a directory has become nonempty. File-tool checkpoints cover changes made through these tools.

## Workspace instructions

Standalone sessions load `AGENTS.md` and `CLAUDE.md` from the workspace root. Mention `@src/module.py` to include a bounded excerpt of the file and instruction files from its ancestor directories. Instruction files are read in full before referenced excerpts, sharing a 64 KiB limit. Use quotes around paths containing spaces, such as `@"src/my module.py"`. Repositories can also keep skills and other checked-in guidance under `.agents`. Directory symlinks that stay inside the workspace resolve normally; symlinks that leave the workspace or target protected names are rejected.
