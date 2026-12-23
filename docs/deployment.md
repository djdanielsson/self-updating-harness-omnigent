# Deploy a private controller

Install the same pinned Harness² release in the controller and runner images. The controller needs the `[controller]` extra and the runners need the base package installed alongside Omnigent. Use a durable database and a private operator channel per installation. Configure [the Omnigent harness](omnigent.md) on each runner.

## Podman Compose

1. Add a trusted controller service to the server-side Compose stack. Give it a dedicated PostgreSQL database or schema and inject `H2_DATABASE_URL` there. For a single controller on one host, a private persistent volume with file-backed SQLite also works.
2. Start `h2 serve` on the controller. Make its runner API reachable through a private HTTPS endpoint with a certificate the runner trusts. Perform owner operations through a trusted local shell, such as `podman compose exec` into the controller. Use a database network accessible only to trusted services.
3. Give the provisioner a private bindings directory on the Podman host. Launch each disposable sandbox with only the volume and environment for its assigned session. Use a runner UID mapping that can read the provisioner's private mount. Refresh the runner image as well as the controller image when updating a release.

## K3s and Kubernetes Jobs

1. Run the controller as a trusted Deployment, with a PostgreSQL database or schema dedicated to this installation. Inject the connection URL from a Secret mounted or referenced only by the controller. Route runner requests through a private TLS endpoint and constrain controller and database access with the cluster's network policy.
2. Give the trusted provisioner `create` and `delete` access to Secrets in the runner namespace. A single Secret is mounted read-only in the container for that session. Kubernetes resolves existing model credentials by reference and mounts the session Secret without giving runner service accounts permission to read Secrets through the API.
3. When replacing a Job, verify the repository and commit in the new checkout, including how outstanding edits were restored, before resuming edits. Store source checkpoints using the deployment's existing recovery mechanism.

## Automate runner bindings

Run `h2-provision` from a trusted lifecycle hook after Omnigent allocates the actual session ID. Set `H2_DATABASE_URL` in the hook's environment. Select the catalog JSON under operator control and configure a controller URL and an inference URL reachable from the runner. To preview provider arguments or a Job patch without connecting to the database or issuing credentials, add `--dry-run`.

### Podman

Run this on the host with access to the provider's bind-mount filesystem. Use an existing model secret registered with Podman, when the inference endpoint requires credentials.

```sh
h2-provision provision podman --session "$SESSION_ID" --project billing \
  --bindings-dir /var/lib/harness2/bindings --catalog /etc/harness2/checks.json \
  --controller-url https://controller.example.invalid \
  --model-base-url https://inference.example.invalid/v1 --model billing-coder \
  --model-secret omnigent-model-key
```

The output's `podman_args` is an argument array. Append it to the provider's `podman run` invocation before the image argument. The provisioner writes a directory with mode `0700` and catalog and capability files with mode `0600`. Podman mounts that directory read-only and applies a private SELinux relabel. The model credential comes from Podman's secret store through `H2_API_KEY`.

### K3s

Use a Kubernetes context for your trusted provisioner. In this example the model Secret `omnigent-model` already exists in the `omnigent-runners` namespace.

```sh
h2-provision provision k3s --session "$SESSION_ID" --project billing \
  --namespace omnigent-runners --container host --catalog /etc/harness2/checks.json \
  --controller-url https://controller.example.invalid \
  --model-base-url https://inference.example.invalid/v1 --model billing-coder \
  --model-secret omnigent-model --model-secret-key api-key
```

The provisioner submits an immutable binding Secret through `kubectl` stdin and returns a `job_patch` with references to the Secret, the mounted catalog and the model Secret key. Merge that patch into the provider's desired Job template before creating the Job. The patch selects the existing container by name and leaves its image, command, volumes and other environment settings available to the provider. Job pod templates are immutable after creation, so apply replacement bindings at Job creation time.

### Version selection, replacement and release

`provision` selects the current project default unless you pass `--clean` or `--version NAME`. Add `--frozen` to prevent learning in that session. The deployment can use `{}` for guidance-only learning when no checks are registered. Add `--provider` for a supported inference transport other than the default Chat Completions transport.

To launch a replacement runner, use `replace` with the same session, backend, destination and catalog IDs. Supply the controller and model options again. Replacement preserves the pinned version and private draft, rotates the capability, delivers a fresh mount, and removes the previous mount source after successful delivery. A failed delivery revokes the undelivered grant. Use `replace` to retry an existing binding. When using `--expect-generation`, pass the last inspected runner generation. Dry runs for `replace` and `release` require that generation.

After the provider retires a runner, revoke access and remove the delivered capability. Use the same backend and binding destination as at provision time.

```sh
h2-provision release podman --session "$SESSION_ID" \
  --bindings-dir /var/lib/harness2/bindings
h2-provision release k3s --session "$SESSION_ID" --namespace omnigent-runners
```

If replacement reports `cleanup_pending`, the prior grant is already invalid. Remove the named previous binding from the same Podman directory or Kubernetes namespace. If Secret creation timed out, release the failed binding to retry cleanup before issuing another replacement. Keep the controller database and its backups independent of disposable runners.

## Manual runner bindings

Once Omnigent has allocated the session ID and before the first task, use the trusted controller to bind the version choice. Stage the token file in a private operator directory first.

```sh
h2 new PROJECT --session SESSION_ID --catalog /private/checks.json \
  --token-file /private/SESSION_ID.token
```

Use `--clean`, `--version NAME` or `--frozen` as appropriate. Deliver the capability file through the provider's protected mount or Secret path and set the runner variables in the harness guide. Keep the database URL and other sessions' capabilities in the controller trust domain. Remove the staging copy after successful delivery. [Harness configuration](omnigent.md)

On reconnect, run `h2 resume SESSION_ID --token-file NEW_PRIVATE_PATH`. It preserves the pin and private draft and invalidates the old capability. Revoke the final capability with `h2 revoke SESSION_ID` and remove the mounted and staged copies when releasing the runner. Keep the database and its backups independent of disposable runners. [Storage and publication](storage.md)

The deployment supplies identity and project authorization, TLS, backup and restore, and the lifecycle hook that calls the provisioner. Omnigent owns session creation and conversation history. Harness² verifies applicable checks at completion.
