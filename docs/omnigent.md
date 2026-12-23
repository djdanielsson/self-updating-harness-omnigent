# Run Harness² in Omnigent

The [sample agent](../examples/omnigent/agent.yaml) selects `executor.harness: harness2`. Omnigent provisions the session, supplies instructions and dispatches workspace tools. Harness² makes model requests, applies draft changes and verifies completion. The plugin uses the `omnigent.community.harness` entry point and the runner scaffold from [Omnigent revision 7930ded](https://github.com/omnigent-ai/omnigent/commit/7930ded).

## Test a local session

Install this repository in the **same Python environment** as Omnigent. For separate services, install the wheel in each environment that reads agent specs or launches harness processes. Restart those processes to refresh plugin discovery. Run the following from the Harness² checkout.

```sh
python -m pip install --upgrade .
python -c 'from omnigent.harness_plugins import harness_modules; print(harness_modules()["harness2"])'
H2_TEST_OMNIGENT=1 python -m unittest discover -s tests -p test_omnigent.py -v
```

The first check should print `omnigent.community.harness.harness2.app`. The test loads the YAML and runs a turn with Omnigent's real request, context and event types. It simulates model responses, policy verdicts and workspace dispatch.

Set `H2_BASE_URL`, `H2_MODEL` and optionally `H2_API_KEY` in the environment of the **runner**. For a local runner that inherits the current shell environment, use the [model setup](../README.md#run-with-a-model) and launch

```sh
omnigent run examples/omnigent/agent.yaml
```

Ask it to inspect its draft, call `propose_patch` with a project guideline and then inspect the new draft. An unbound worker starts clean and keeps that draft in memory for its lifetime. Restarting the worker loses it. Use the controller below to keep drafts across worker replacements. The plugin supports text turns, policy decisions, cancellation and final text output. Model overrides must match the default or a space-separated ID in `H2_ALLOWED_MODELS`.

## Persist an Omnigent session

1. [Deploy the controller](deployment.md) and use `h2 new` on its trusted side with the **actual Omnigent session ID** before sending the first task. Select the project, clean or saved starting point there. Use a catalog containing `{}` for guidance-only drafts.
2. Supply `H2_URL` and `H2_TOKEN_FILE` to the runner. Mount just this session's capability outside the checkout. A trusted provisioner may instead set `H2_BINDINGS_DIR` with a file named `SESSION_ID.token`. Expose only authorized files. Missing grants, session mismatches and mismatched check IDs fail the turn.
3. Set `H2_CATALOG` to the protected runner catalog for checks. The spawn builder passes the resolved workspace. `H2_WORKSPACE` is a fallback when the runner has no working directory override. Checks run in the runner process environment with a restricted child environment. Use a runner isolated at the container or VM level. The adapter rejects nonempty catalogs under an additional inner Omnigent sandbox because the check subprocess would run outside that boundary.
4. On the controller, use `h2 diff SESSION_ID`, `h2 show SESSION_ID`, `h2 save` and `h2 promote` as in the [standalone example](../README.md#save-a-harness-from-the-shell). For a clean comparison, provision another Omnigent session and bind it with `--clean --frozen`.

## Podman and K3s

Build the same wheel into your server and runner images. Supply the model configuration through runner secrets and restrict access to the model endpoint. A loopback address reaches only the runner's own network namespace. Keep database credentials on the controller.

The entry point registers the executor with compatible Omnigent installations. Some releases have separate allowlists for managed inference and runner capability reporting. Check the installed registry and the runner's advertised harnesses before routing managed jobs. This plugin uses its own direct model connection. It does not add a managed inference settings page, change provider allowlists, or automate session provisioning and Secret mounts. Those remain deployment steps.
