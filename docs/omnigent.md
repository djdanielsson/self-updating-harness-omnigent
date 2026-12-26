# Run Harness² in Omnigent

The [sample agent](../examples/omnigent/agent.yaml) selects `executor.harness: harness2`. Omnigent provisions the session, supplies instructions and dispatches workspace tools. Harness² makes model requests, applies draft changes and verifies completion. The plugin uses the `omnigent.community.harness` entry point and the runner scaffold from [Omnigent revision 7930ded](https://github.com/omnigent-ai/omnigent/commit/7930ded).

## Test a local session

Install this repository in the **same Python environment** as Omnigent. For separate services, install the wheel in each environment that reads agent specs or launches harness processes. Restart those processes to refresh plugin discovery. Run the following from the Harness² checkout.

```sh
python -m pip install --upgrade .
python -c 'from omnigent.harness_plugins import harness_modules; print(harness_modules()["harness2"])'
H2_TEST_OMNIGENT=1 python -m unittest discover -s tests -p test_omnigent.py -v
```

The first check should print `omnigent.community.harness.harness2.app`. The tests load the YAML and use Omnigent's request, context and event types. They simulate model responses, policy verdicts and workspace dispatch.

Set `H2_BASE_URL`, `H2_MODEL` and optionally `H2_PROVIDER` in the environment of the **runner**. Set `H2_API_KEY` through the runner's secret mechanism or set `H2_API_KEY_FILE` to a protected file outside the checkout. Use the same runner settings for the CA bundle, gateway headers, limits and pricing. [Provider configuration](providers.md)

For a local runner that inherits the current shell environment, launch with

```sh
omnigent run examples/omnigent/agent.yaml
```

Ask it to inspect its draft, call `propose_patch` with a project guideline and then inspect the new draft. An unbound worker starts clean and keeps its draft in memory for its lifetime. Use the controller to keep drafts across worker replacements.

Model overrides must match the default or a space-separated ID in `H2_ALLOWED_MODELS`. The turn's reasoning effort takes precedence over the runner default. The adapter reports the actual model and provider-reported token usage on the Omnigent turn. It reports estimated cost when both runner prices are configured.

Harness² accepts text and images supported by the selected model. For steering, it applies queued text at the next model or tool boundary and acknowledges the correction when it is included in a model request. Omnigent keeps attachment messages and corrections that arrive after the final boundary for a subsequent turn. Provider text chunks are buffered until Omnigent approves the response and Harness² verifies completion.

On resume, Omnigent supplies the earlier transcript. Harness² restores recent text and completed tool exchanges as context. Previously executed calls are represented as history and the runner uses its bound controller grant to restore the draft.

## Response limit and context usage

Harness² has **no response cap by default**. Each planning reply, reply requesting tools and repair attempt uses a response. Several tools requested in one reply count once. The final answer also needs a response. The context meter measures the tokens in the latest model exchange against the model's context window. A task can hit the response limit at 5% context usage.

If the limit is reached, completion remains unverified. Send **Continue from the last tool result and verify the work** in the same conversation for a fresh response budget. Compressing history or raising `H2_MAX_OUTPUT_TOKENS` will not increase this budget.

To opt into a cap, set a budget in [the Harness² TOML file](../examples/harness2.toml).

```toml
[runtime]
max_turns = 100

[checks]
timeout = 120
plan_timeout = 600

[checks.env]
UV_CACHE_DIR = "/var/cache/uv"
```

Save it to `${XDG_CONFIG_HOME:-$HOME/.config}/harness2/config.toml` or set `H2_CONFIG` to the file's path. For Omnigent containers, mount it in the runner and set `H2_CONFIG` there. Harness² reads it for the next request. `/status` in Terminal shows the effective budget.

Omit `max_turns` and unset `H2_MAX_TURNS` to use the unlimited default. A configured cap must be a positive integer. `H2_MAX_TURNS` overrides the file, and `h2 tui --max-turns` or `h2 run --max-turns` takes precedence in standalone mode. Restart the standalone TUI after editing the file. `[checks]` accepts positive `timeout` and `plan_timeout` seconds and an optional `env` table of strings; `H2_CHECK_TIMEOUT` and `H2_PLAN_TIMEOUT` override the file.

## Open the same conversation in Terminal

Omnigent normally starts `omnigent attach` inside tmux for an SDK harness. This CLI needs its own server login. A fresh OIDC-protected runner can answer in Chat while the embedded CLI exits with HTTP 401. The UI can then show “The harness is not running.” Repeatedly resuming the session cannot supply a missing login. Setting `H2_NATIVE_CORE` selects the turn loop only.

On an **isolated Linux runner with Omnigent 0.27.0**, you can opt into a Ratatui pane instead. Use this with an agent whose `executor.harness` is `harness2` and whose `os_env.sandbox.type` is explicitly `none` because the runner is already isolated by its pod or container. Keep existing sandbox settings on other hosts. The hook leaves other agent specs on the standard Omnigent path.

1. Pin the host build to a Harness² revision with this hook. Install the Python package and copy its matching Linux binary to `/usr/local/bin/h2-native` as described in the [native guide](native.md). Include tmux 3.3 or newer in the host.
2. Add this step to the **host** Dockerfile after the existing runner patches and binary copy, before switching to the sandbox user. Adjust the interpreter for a different virtual environment.

   ```dockerfile
   RUN /opt/venv/bin/python -m harness2.install_omnigent_terminal --install
   ```

   This installs the pane and the runner's model list. The installer checks the Omnigent version and source before replacing files. Omit `--install` to check compatibility. Installing the wheel alone leaves Omnigent unchanged.
3. To enable the **web model picker** in an open session, install the same Harness² wheel in the **server** image. After any other Omnigent patches, run the following step there. The server needs no Rust binary. If one image serves both roles, run both steps in that image.

   ```dockerfile
   RUN /opt/venv/bin/python -m harness2.install_omnigent_terminal --server --install
   ```

4. On the runner, set `H2_MODEL` to the default ID and `H2_ALLOWED_MODELS` to space-separated additional IDs served by your endpoint. Harness² builds the Omnigent list from these settings and filters IDs that Omnigent cannot accept. There is no fixed count. Replace these sample IDs with your provider's names.

   ```sh
   H2_MODEL=vendor/base
   H2_ALLOWED_MODELS="vendor/fast vendor/large"
   ```

5. Use the rebuilt images and test with a fresh runner. Existing pods retain their previous image. Open a Harness² conversation and let the runner connect. The Chat composer loads the model list asynchronously. The list is specific to that runner, so this hook does not change the New Chat dialog. Omnigent-managed inference catalogs retain precedence.
6. Select another model in Chat and open Terminal. Check the selection with `/status`. Send a message and verify it appears once in Chat. Use `/model` to switch back. Both views share the next turn's selection.

### Hosted terminal commands

Type `/` then press Tab to open the command list. Use ↑ or ↓ and Enter to insert a command, then add any arguments and press Enter to run it. Use `/help` for usage.

| Command | Effect |
| --- | --- |
| `/model`, `/models` | Pick with ↑, ↓ and Enter, or list the allowed models. Esc closes the picker. With only one model, check the runner's `H2_ALLOWED_MODELS`. |
| `/model 2`, `/model vendor/fast`, `/model default` | Set the shared model by number, ID or runner default. |
| `/status`, `/context` | Show the current session, model and reported context usage when available. |
| `!git status`, `/shell ls -la`, `/pwd`, `/changes` | Run one command in the default workspace and show output and exit status. Commands time out after 30 seconds. |
| `/todo add Run tests`, `/todo start 1`, `/todo done 1`, `/tasks` | Edit or show the same checklist used by the agent in Chat. |
| `/tools`, `/harness`, `/diff`, `/checks`, `/skill ID`, `/workflow ID` | List tools, inspect the draft, compare it to the pinned harness, run approved checks or use a saved resource. |
| `/clear`, `/refresh`, `/interrupt`, `/quit` | Clear the screen, reload recent history, interrupt the turn (Esc) or close the pane (Ctrl+C). |

Shell commands are **direct owner actions** through Omnigent's workspace shell. They run without agent tool approval. Their output stays in the pane and is never submitted to the model. Each command runs separately. Use `!cd subdir && ls` to change directories for a command. Checklist and harness commands run as shared turns under the existing tool policies and can also be entered in Chat.

The pane connects through a private Unix socket. The runner checks the tmux pane PID, user and executable. The authenticated client stays in the runner. The pane never receives the runner credential or starts another agent.

The pane displays the latest 40 text messages and polls while attached. Use Chat for approvals, attachments, tool details and live streaming. Use the Omnigent sidebar to create or resume conversations. A failed read is retried while attached. A failed send is never retried automatically.

For troubleshooting, check the **runner** log for `Failed to auto-create omnigent REPL terminal` (launch failure) or `Auto-created omnigent REPL terminal` followed by a pane exit (attach failure). Check `tmux -V`, the workspace path and the installed hook in the running host. From a signed-in workstation, `omnigent attach SESSION_ID --server SERVER_URL` also joins the same live session.

## Persist an Omnigent session

1. [Deploy the controller](deployment.md) and use [h2-provision](deployment.md#automate-runner-bindings) or the manual `h2 new` flow on its trusted side with the **actual Omnigent session ID** before sending the first task. Select the project, clean or saved starting point there. Use a catalog containing `{}` for guidance-only drafts.
2. Supply `H2_URL` and `H2_TOKEN_FILE` to the runner. Mount just this session's capability outside the checkout. A trusted provisioner may instead set `H2_BINDINGS_DIR` with a file named `SESSION_ID.token`. Expose only authorized files. Missing grants, session mismatches and mismatched check IDs fail the turn.
3. Set `H2_CATALOG` to the protected runner catalog for checks. The spawn builder passes the resolved workspace. `H2_WORKSPACE` is a fallback when the runner has no working directory override. Checks run in the runner process environment with a restricted child environment. Use a runner isolated at the container or VM level. The adapter rejects nonempty catalogs under an additional inner Omnigent sandbox because the check subprocess would run outside that boundary.
4. On the controller, use `h2 diff SESSION_ID`, `h2 show SESSION_ID`, `h2 save` and `h2 promote` as in the [standalone example](../README.md#save-a-harness-from-the-shell). For a clean comparison, provision another Omnigent session and bind it with `--clean --frozen`.

The built-in `todo` tool tracks work across turns on the same session-bound runner. Omnigent evaluates calls and results through its tool policy. If the upstream agent supplies a tool named `todo`, that tool takes precedence. The built-in list lives in runner memory and resets when the runner is replaced, including on pod replacement.

The model can retrieve saved skill guidance with `use_skill`. With an approved catalog, it can run the checks in a saved workflow using `run_workflow`. Workflow and completion checks honor Omnigent tool policy.

## Podman and K3s

Build the same wheel into your server and runner images. Supply the model configuration through runner secrets and restrict access to the model endpoint. A loopback address reaches only the runner's own network namespace. Keep database credentials on the controller.

The entry point registers the executor with compatible Omnigent installations. Some releases have separate allowlists for managed inference and runner capability reporting. Check the installed registry and the runner's advertised harnesses before routing managed jobs. This plugin uses its own direct model connection. Managed inference settings and allowlists belong to Omnigent. Connect `h2-provision` to the trusted provider lifecycle and consume its Podman arguments or Kubernetes Job patch before runner creation. Installing the plugin alone leaves that deployment configuration unchanged.
