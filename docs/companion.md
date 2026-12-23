# Optional MCP companion for other agents

For the standalone harness use [h2 run](../README.md). For Omnigent use [the harness plugin](omnigent.md).

Use one controller per installation. Install `harness2-omnigent[controller]` on that controller and `harness2-omnigent[companion]` in the runner image. The controller owns the database and publication. `h2-mcp` runs in the runner and needs a session capability, the runner-facing service URL, a checkout and a trusted check catalog. Codex and OpenCode keep their existing model configuration and authentication.

## Create a binding before the first task

Provision an Omnigent session and its checkout. Before starting the agent, bind the Omnigent session ID to the intended Harness² project and pin. Run these commands as the trusted controller operator.

```sh
export H2_DATABASE_URL='sqlite:////var/lib/harness2/revisions.db'
h2 serve --host 127.0.0.1 --port 8787
```

Run the owner commands with the same database configuration. Store the SQLite file on durable controller storage or configure a dedicated PostgreSQL database. Give the catalog an operator-controlled path on both sides. Its JSON keys are approved check IDs, with an argument vector for each command. For example, `{"worker.contract": ["/usr/bin/python3", "tests/check_invoice.py"]}` runs from the selected checkout.

```sh
h2 new billing --session SESSION_ID \
    --catalog /etc/harness2/checks.json --token-file /private/session.token
```

The default is Project. Use `--clean` to pin the shipped baseline, `--version NAME` to pin a saved revision, and `--frozen` to disable draft edits. Start a fresh Omnigent chat for each comparison and use independent checkouts at the same commit. The operator stages the generated token file in the intended runner only. The token expires after 12 hours and is stored as a hash by the controller. On runner replacement or expiry, `h2 resume SESSION_ID --token-file /private/new.token` rotates the grant while preserving the pin and draft. Confirm checkout identity, commit and any uncommitted edits before reattaching a replacement runner.

## Attach the native MCP process

Install `h2-mcp` in a runner-owned environment and configure its launch with these values.

| Setting | Value |
| --- | --- |
| `H2_URL` | Runner-reachable HTTPS URL for `h2 serve`. Plain HTTP is accepted on loopback and can be opted into for an isolated test network with `H2_ALLOW_INSECURE_HTTP=1`. |
| `H2_TOKEN_FILE` | Private file with the current runner capability. |
| `H2_WORKSPACE` | Absolute path to the selected Git checkout. |
| `H2_CATALOG` | Absolute path to the matching operator-managed catalog. |

Use TLS in front of the controller for a remote runner and route only its runner API. The MCP client ignores ambient proxies and refuses redirects. Keep the database URL and trusted owner CLI environment out of agent processes, images and bundles. Keep catalogs and launch configuration outside the writable checkout. Use one isolated runner session per token path. A fixed path can be shared across distinct containers or Jobs when each sees only its own file. Recreate the MCP process with the replacement file after rotating the token.

The sample Omnigent bundle declares `h2-mcp` as a stdio tool for `codex-native`. Copy its `tools.harness2` entry into an operator-owned session bundle and replace the example paths and URL. For OpenCode use `executor.harness: opencode-native`. Keep the chosen deployment's model and provider settings. The YAML passes file paths only. Confirm from your Omnigent build's tool inventory and runner logs that stdio is spawned **in the selected runner** before enabling the bundle. Some versions or configurations resolve declared MCP servers on the control side. [Sample agent YAML](../examples/omnigent/companion.yaml)

If the declared tool is resolved on the control side, configure the native process on the selected runner directly. Apply the following Codex configuration in the session-scoped launcher or native config.

```toml
[mcp_servers.harness2]
command = "/opt/harness2-runner/bin/h2-mcp"
tool_timeout_sec = 150

[mcp_servers.harness2.env]
H2_URL = "https://harness2.example.invalid"
H2_TOKEN_FILE = "/run/harness2/session.token"
H2_WORKSPACE = "/workspace/project"
H2_CATALOG = "/etc/harness2/checks.json"
```

For OpenCode, merge the following `mcp` entry into its session-scoped configuration, preserving existing provider settings.

```json
{
  "mcp": {
    "harness2": {
      "type": "local",
      "command": ["/opt/harness2-runner/bin/h2-mcp"],
      "enabled": true,
      "timeout": 150000,
      "environment": {
        "H2_URL": "https://harness2.example.invalid",
        "H2_TOKEN_FILE": "/run/harness2/session.token",
        "H2_WORKSPACE": "/workspace/project",
        "H2_CATALOG": "/etc/harness2/checks.json"
      }
    }
  }
}
```

Shared Codex or OpenCode HOME directories can leak one session's configuration to another. Use copies scoped to the native process or a runner-only configuration path supplied by the launcher.

## Exercise the workflow

Ask the model to call `inspect` and confirm that the reported session ID, pin and mode match the owner's binding. Modify a file matching the intended rule, then call `propose_patch` with the current draft digest and an approved check name. Call `plan` to preview which checks match and `run_checks` for their exit statuses. `revert` can undo the latest accepted patch using the current digest.

The planner reads Git status for staged, unstaged and non-ignored untracked changes. Run checks before committing; changes already committed to `HEAD` are absent from Git status. Commands run in the bound checkout with a minimal environment and the runner's filesystem permissions. A check can execute code from its checkout. Use a disposable runner with suitable filesystem and network isolation for untrusted work. The native agent controls tool use, including whether it calls `run_checks` and retries. Treat skipped or stale checks as unverified and verify the result independently for a protected workflow or promotion.

The trusted operator can inspect and save a candidate, then make it the default after independent verification.

```sh
h2 diff SESSION_ID
h2 show SESSION_ID
h2 save SESSION_ID --as invoice-checks --expect REVIEWED_DRAFT_DIGEST
h2 head billing
h2 promote billing invoice-checks --expect REVIEWED_HEAD_GENERATION
```

Start another Project session to see the new default, and a Clean session to compare against the baseline. Existing sessions keep their pins. `h2 restore billing baseline --expect REVIEWED_HEAD_GENERATION` selects the baseline for future sessions. `h2 revoke SESSION_ID` invalidates the current runner grant and preserves the binding.
