# Harness² rules and checks

A schema 1 snapshot is a JSON object with required `schema` and `rules` and an optional `policy`. The shipped baseline is `{"schema":1,"rules":[]}`. Its digest is SHA-256 over compact JSON with sorted object keys, ASCII escaping, no extra whitespace and no trailing newline. Rule, pattern and action list order is preserved.

## Propose a rule

A patch must supply `schema`, `base` and at least one of `add_rules`, `policy`, `add_skills`, `add_workflows` or `add_hooks`. `schema` is the integer `1`, `base` is the lowercase SHA-256 hex digest of the current snapshot, and `add_rules` contains one to eight new rules. The billing patch uses the baseline digest and calls two checks already registered by the operator. [Billing patch](../examples/billing/patch.json)

```json
{
  "id": "verify-money-contract",
  "when": {"changed_paths": ["packages/money/**"]},
  "before": "finish",
  "actions": [
    {"check": "web.money_contract"},
    {"check": "worker.invoice_contract"}
  ],
  "on_failure": {"return_to": "repair", "max_retries": 1, "exhausted": "report_blocked"}
}
```

| Field | Accepted values |
| --- | --- |
| `id` | Unique rule ID of at most 64 characters. Starts with `a`–`z` and uses lowercase ASCII letters, digits and single hyphens between alphanumeric groups. |
| `when.changed_paths` | One to eight distinct patterns. A rule matches when any pattern matches any changed path. |
| `before` | `finish` |
| `actions` | One to eight distinct `{"check": "check.id"}` objects. Every check must appear in the operator catalog. |
| `on_failure.return_to` | `repair` |
| `on_failure.max_retries` | Integer `0` or `1`. Rules sharing a check must agree on this value. |
| `on_failure.exhausted` | `report_blocked` |

Patterns are case-sensitive and match complete Git-root-relative POSIX paths. `*` matches zero or more characters within a component, `?` matches one character within a component, and a whole component of `**` matches zero or more components. `packages/money/**` matches files directly inside `packages/money` and files in its subdirectories. Patterns are limited to 256 characters and 32 components. Absolute paths, empty components, `.` and `..`, colons, backslashes, brackets and control characters are rejected.

The interpreter validates the entire snapshot and patch. It rejects unknown fields, unknown checks, duplicate IDs, stale digests and apps that exceed 32 rules or 32 distinct checks. A patch appends rules. The runtime returns planned checks in first occurrence order and runs shared checks once per plan. Harness² re-evaluates the current rules on each completion request. A failed check must pass on retry. Removing a failed check from the plan blocks completion. The optional MCP companion depends on its host for enforcement.

## Update workflow policy

A policy patch merges the supplied fields with the existing draft. Omitted fields retain their values. For example, send this object as the `patch` argument to `propose_patch` after replacing the placeholder with the digest returned by `inspect`.

```json
{
  "schema": 1,
  "base": "<current digest>",
  "policy": {
    "guidance": "Keep invoice amounts in integer minor units.",
    "planning": "plan_first",
    "context_messages": 16
  }
}
```

Guidance is advisory text of up to 1,500 characters. Planning defaults to `direct`. The `plan_first` setting spends one model response planning without tools before continuing. The recent message budget ranges from 4 to 60 and defaults to 32. The runtime keeps tool exchanges together and always includes the current task. Policy cannot enable new tools, authorize commands, change the model or publish a version. The default [learning budget](learning.md) allows two changes. A revert still counts the original change toward this limit.

## Register checks

The operator catalog maps check IDs to argument arrays. Check IDs are limited to 64 characters and consist of dot-separated segments that start with a lowercase ASCII letter and contain lowercase letters, digits, underscores and hyphens. A catalog supports up to 128 checks, each configured with one to 32 string arguments of at most 4,096 characters. The first argument names the executable. [Billing catalog](../examples/billing/checks.json)

The runner executes the catalog argument vector directly in the workspace. It passes `PATH`, `LC_ALL=C`, and safe host settings such as `HOME`, `TMPDIR` and certificate locations, never credential families. Operators can add check-specific variables in the Harness² TOML file. Standard input is disabled. Standalone coding sessions capture a bounded tail of combined output for troubleshooting and send failed check diagnostics to the model during repair. Keep credentials out of test logs. Checks wait up to 120 seconds per check and 600 seconds per plan by default. Configure limits with `[checks]` `timeout` and `plan_timeout` in the Harness² TOML file or with `H2_CHECK_TIMEOUT` and `H2_PLAN_TIMEOUT`. On POSIX a timed-out check's process group receives `SIGKILL`. A receipt contains `name`, `ok` and `exit_code`. A launch error, timeout or exhausted plan budget yields `ok: false` with `exit_code: null`.

Keep the catalog and its filesystem permissions under operator control. Use a sandbox with filesystem and network restrictions, resource limits and no credentials when checking untrusted code. The check program and the code it loads can access anything available to the runner account. Git may also read local repository configuration while collecting changed paths.

`changed_paths` reads pending staged changes, unstaged changes and Git-visible untracked paths. It includes both sides of a pending rename, excludes ignored untracked paths, and returns sorted paths relative to the repository root. Standalone file edits during the current run also count, even for ignored files. A checkout with only committed changes and no edits during this run yields no paths. Invalid UTF-8, more than 10,000 paths, or Git status exceeding 4 MiB or 10 seconds produces an error.

## Try the billing example

Install the package locally, then copy the fixture to a temporary Git checkout. The fixture represents the web and worker contracts as two separate named checks.

```sh
python -m pip install .
BILLING_WORKSPACE=$(mktemp -d)
export BILLING_WORKSPACE
cp -R examples/billing/. "$BILLING_WORKSPACE/"
git -C "$BILLING_WORKSPACE" init -q
git -C "$BILLING_WORKSPACE" add .
git -C "$BILLING_WORKSPACE" -c user.name=Fixture -c user.email=fixture@example.invalid \
  -c commit.gpgSign=false commit -qm 'Billing fixture'
```

Change the invoice payload to serialize `amount_minor` as a string, then evaluate the baseline and patched snapshot against that pending edit.

```sh
python - <<'PY'
import json
import os
from pathlib import Path

from harness2.engine import apply_patch, baseline, changed_paths, plan, run_checks

workspace = Path(os.environ["BILLING_WORKSPACE"])
catalog = json.loads((workspace / "checks.json").read_text(encoding="utf-8"))
proposal = json.loads((workspace / "patch.json").read_text(encoding="utf-8"))
money = workspace / "packages/money/__init__.py"
original = money.read_text(encoding="utf-8")
money.write_text(original.replace('"amount_minor": amount_minor', '"amount_minor": str(amount_minor)'), encoding="utf-8")

clean = baseline()
adapted = apply_patch(clean, proposal, set(catalog))
paths = changed_paths(workspace)
print("Clean plan", plan(clean, paths, set(catalog)))
print("Adapted receipts", run_checks(plan(adapted, paths, set(catalog)), catalog, workspace))
PY
```

The clean plan is empty. In the adapted receipts, `web.money_contract` passes because the web display accepts a numeric string. `worker.invoice_contract` fails because invoices require an integer minor-unit amount. Run `cd "$BILLING_WORKSPACE" && python3 -B -m unittest checks.contracts` for the assertion output.
