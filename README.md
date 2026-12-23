# Harness² for Omnigent

Harness² runs its own model and tool loop. Use it from the terminal with `h2 run` or select `harness2` as an Omnigent agent's executor. It calls an OpenAI-compatible Chat Completions endpoint directly. No other coding agent, MCP server or controller is required for standalone use.

The model can change its private draft while it works. It can add checks for changed paths, write project guidance, change how much conversation it keeps and request a planning step. Harness² validates each change, applies it on the next model request and checks the workspace before accepting completion. You decide what to save and which version future sessions inherit.

## Try it offline

Use Python 3.11 or newer, Git and a POSIX environment such as Linux or macOS. From the repository root, run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade .
h2 demo
```

Look for `FAIL  invoice.contract`, a repair, then `PASS  invoice.contract`. A new project session inherits one check and a clean session runs zero. The demo uses scripted model replies. It performs real file edits, check execution, saving and promotion in a temporary Git repository and database. It needs no model credentials and removes its test data.

## Run with a model

Choose a model that supports function calling. This example assumes a local Ollama server with `qwen3:8b` already installed. Substitute your provider's API root and model ID. Use HTTPS outside loopback and set `H2_API_KEY` through your environment if the endpoint needs a bearer token. Harness² appends `/chat/completions` to the base URL.

```sh
export H2_BASE_URL=http://127.0.0.1:11434/v1
export H2_MODEL=qwen3:8b
h2 run --project myapp --session first \
  'Read README.md. Use propose_patch to add a short project testing guideline to policy.guidance. Summarize it.'
h2 diff first
```

Run from the desired checkout or pass `--workspace PATH`. Use a fresh session name each time or omit `--session` to generate one. If the model skips the proposal, the diff is empty. Use `h2 run --project myapp --resume first '…'` to continue with the same draft and fresh conversation.

- File tools list and read by default. Add `--write` to create files or edit text after a digest check. Review changes with Git.
- To authorize checks, pass `--catalog /trusted/checks.json`. The model chooses from these IDs. The catalog maps IDs to commands and must stay outside writable workspaces. Reuse it when loading rules that require those checks.
- A failing required check triggers at most one repair attempt, according to its rule. A failed or unverifiable completion exits nonzero. Use `--json` for structured output and `--max-turns` to adjust the default 12 model requests.
- Use a disposable, isolated checkout for untrusted work. File tools send requested contents to the provider. Keep secrets outside the checkout. Approved programs may execute project code even with file editing disabled.

## Keep a harness for one app

Review `h2 show first` and `h2 diff first` before publishing. Save an immutable version with the reviewed digest. Promotion changes the default for **new** sessions only. The first generation for an app is 0. For an existing app use the generation printed by `h2 head myapp`.

```sh
digest=$(h2 show first | python -c 'import json,sys; print(json.load(sys.stdin)["digest"])')
h2 save first --as v1 --expect "$digest"
h2 head myapp
h2 promote myapp v1 --expect 0
h2 run --project myapp 'Inspect your current harness and summarize its guidance.'
h2 run --project myapp --clean --frozen 'Inspect your current harness and summarize its guidance.'
```

| Start option | Initial harness |
| --- | --- |
| `--project myapp` | Current app default, or baseline if unpublished |
| `--project myapp --clean` | Empty baseline, with adaptation enabled |
| `--project myapp --version v1` | Exact saved revision |
| `--frozen` with any new session | Keep the starting harness fixed |

Clean mode leaves the checkout untouched when starting the session. Use separate worktrees if you also need isolated files. Without `--project`, the resolved workspace path determines the app key. Local state lives in `$XDG_STATE_HOME/harness2/state.sqlite3` (default `~/.local/state/harness2/state.sqlite3`). `H2_DATABASE_URL` overrides it. Use `h2 list myapp` to see versions and `h2 restore myapp baseline --expect 1` to undo the example promotion.

## Omnigent and testing

- [Install the Omnigent harness and run the sample agent](docs/omnigent.md)
- [Deploy a persistent controller for Podman Compose or K3s](docs/deployment.md)
- [Review storage, versioning and scoped runner access](docs/storage.md)
- [Define checks and adaptive policy](docs/rules.md)
- [Optional MCP compatibility for other agents](docs/companion.md)

For the full local suite install `python -m pip install '.[controller]'` and run `H2_RUN_E2E=1 python -m unittest discover -s tests -v`. This includes a temporary HTTP model endpoint. PostgreSQL tests use a separate disposable database specified by `H2_TEST_DATABASE_URL`. The Omnigent integration test is opt-in as described in the installation guide.
