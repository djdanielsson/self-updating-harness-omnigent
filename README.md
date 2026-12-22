# Harness² for Omnigent

Harness² lets an agent add reusable, path-triggered checks while it works. New sessions can pin a project default, start clean from the shipped baseline, or choose an exact saved version. Each binding has its own draft. An operator can save a draft and separately promote it for future sessions.

The controller persists pins, drafts and saved versions in SQLite or PostgreSQL. The runner-side MCP companion evaluates rules against Git changes and runs checks from an operator-supplied catalog. Omnigent remains responsible for provisioning, chat, authentication and workspaces. This release uses explicit CLI binding and native agents call the companion voluntarily.

## Quickstart

Use Python 3.11 or newer. From a clone, install the controller and companion into a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[controller]'
```

Create an adaptive Clean binding and start the controller on loopback. This example uses a synthetic session ID.

```sh
state=$(mktemp -d)
export H2_DATABASE_URL="sqlite:///$state/controller.sqlite"
h2 new billing --session demo --clean \
  --catalog examples/billing/checks.json --token-file "$state/demo.token"
h2 serve &
controller_pid=$!
```

Once the controller is ready, submit the example patch using the runner capability. Inspect the draft before saving it.

```sh
printf 'Authorization: Bearer %s\n' "$(cat "$state/demo.token")" |
  curl --fail --silent --show-error -H @- -H 'Content-Type: application/json' \
    --data-binary @examples/billing/patch.json http://127.0.0.1:8787/v1/session/patch
h2 diff demo
```

After reviewing the draft, use its digest and the observed head generation to save and promote it. A fresh store starts at generation 0.

```sh
draft_digest=$(h2 show demo | python -c 'import json, sys; print(json.load(sys.stdin)["digest"])')
h2 save demo --as invoice-checks --expect "$draft_digest"
h2 promote billing invoice-checks --expect 0
h2 new billing --session followup \
  --catalog examples/billing/checks.json --token-file "$state/followup.token"
kill "$controller_pid"
```

Use `--clean --frozen` for a baseline control, `--version invoice-checks` to reproduce the saved checks, or `h2 resume demo --token-file PATH` to rotate the capability and reconnect an existing binding. For a local end-to-end test that runs Git and the actual MCP commands, run `H2_RUN_E2E=1 python -m unittest discover -s tests -v`.

## Integration

- [Connect a native agent and use the companion CLI](docs/companion.md)
- [Configure storage and manage runner access](docs/storage.md)
- [Deploy with Podman Compose or Kubernetes Jobs](docs/deployment.md)
- [Write and validate check rules](docs/rules.md)
- [Example Omnigent configuration](examples/omnigent/)
