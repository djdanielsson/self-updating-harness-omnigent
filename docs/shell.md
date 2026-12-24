# Terminal shell and approvals

Start the terminal client with `h2 tui --write --shell` to enable Bash in code mode. Bash runs with the runner account's filesystem access. The harness starts processes in the current checkout with a minimal environment and no terminal input.

| Command | Effect |
| --- | --- |
| `/shell COMMAND` | Run a command in the session's persistent Bash process. Its directory, exported variables, and functions carry over to the next command. |
| `/bg COMMAND` | Start a separate Bash process from the checkout root and continue working while it runs. |
| `/jobs` | Show shell process IDs and status. |
| `/log ID` | Read the recent combined standard output and standard error for a process. |
| `/stop ID` | Stop a shell process and its process group. |

Both the live view and the model can inspect background output. The harness keeps the most recent 8,192 characters for each process and stops active processes when the terminal session closes. Foreground commands have a 90-second limit. Restarting the terminal client starts a fresh shell.

Commands you enter through `/shell` and `/bg` run directly. Review the full action when the model requests permission. Type `allow` to approve it once. When the prompt offers longer scopes, type `session` to remember that exact action for this terminal session or `project` to remember it for this checkout across terminal sessions. A change to the action or any argument calls for a new approval. Commands in a persistent Bash process need a new approval each time because that shell's state can change.

Use `/permissions` to list remembered approvals, `/permissions revoke ID` to remove one, or `/permissions revoke all` to remove all displayed approvals. Project approval records contain action names and exact-match hashes in private files under `$XDG_STATE_HOME/harness2/permissions`, which defaults to `~/.local/state/harness2/permissions`. Project approvals require state storage outside the checkout and apply only to the terminal client. An interactive `h2 run` command can request a one-time approval.
