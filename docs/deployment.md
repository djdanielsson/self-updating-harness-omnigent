# Deploy a private controller

Install the same pinned Harness² release in the controller and runner images. The controller needs the `[controller]` extra and the runners need the base package on PATH for `h2-mcp`. Use a durable database and a private operator channel per installation. Reuse Omnigent's existing sandbox provider and model credentials.

## Podman Compose

1. Add a trusted controller service to the server-side Compose stack. Give it a dedicated PostgreSQL database or schema and inject `H2_DATABASE_URL` there. For a single controller on one host, a private persistent volume with file-backed SQLite also works.
2. Start `h2 serve` on the controller. Make its runner API reachable through a private HTTPS endpoint with a certificate the runner trusts. Perform owner operations through a trusted local shell, such as `podman compose exec` into the controller. Use a database network accessible only to trusted services.
3. Stage a read-only check catalog and session-specific capability for each disposable sandbox. Give the runner the controller URL, capability path, catalog path and checkout path. Mount each capability outside the checkout. Refresh the runner image as well as the controller image when updating a release.

## K3s and Kubernetes Jobs

1. Run the controller as a trusted Deployment, with a PostgreSQL database or schema dedicated to this installation. Inject the connection URL from a Secret mounted or referenced only by the controller. Route runner requests through a private TLS endpoint and constrain controller and database access with the cluster's network policy.
2. Use an authorized operator or provisioner to create a session-specific Secret from the issued capability file. Mount it read-only in the matching runner container with file permissions that allow its user to read it. Give runner service accounts only the permissions they already need. Kubernetes can mount the Secret without granting the runner API permission to read Secrets.
3. When replacing a Job, issue a fresh capability for the same session, mount a fresh Secret, and remove the old Secret after replacement. Verify the repository and commit in the new checkout, including how outstanding edits were restored, before resuming edits. Store source checkpoints using the deployment's existing recovery mechanism.

## Provision and release a runner

Once Omnigent has allocated the session ID and before the first task, use the trusted controller to bind the version choice. Stage the token file in a private operator directory first.

```sh
h2 new PROJECT --session SESSION_ID --catalog /private/checks.json \
  --token-file /private/SESSION_ID.token
```

Use `--clean`, `--version NAME` or `--frozen` as appropriate. Deliver the capability file through the provider's protected mount or Secret path and configure the companion. Pass the four runner settings described in the companion guide. Keep the database URL and other sessions' capabilities in the controller trust domain. Remove the staging copy after successful delivery. [Companion configuration](companion.md)

On reconnect, run `h2 resume SESSION_ID --token-file NEW_PRIVATE_PATH`. It preserves the pin and private draft and invalidates the old capability. Revoke the final capability with `h2 revoke SESSION_ID` and remove the mounted and staged copies when releasing the runner. Keep the database and its backups independent of disposable runners. [Storage and publication](storage.md)

The operator provisions the binding, distributes and revokes capabilities, registers the MCP tools, verifies the workspace, and reviews versions before publishing. The deployment supplies identity and project authorization, TLS, backup and restore, and lifecycle hooks if it wants to automate those steps. Omnigent continues to own session creation and conversation history. Check enforcement in native agents depends on the agent calling the companion.
