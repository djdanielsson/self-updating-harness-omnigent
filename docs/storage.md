# Controller storage

Give each installation its own database or schema and a dedicated database role. Set `H2_DATABASE_URL` only in the controller and trusted operator shell. Keep the database file, credentials and backups outside runner workspaces.

| Backend | Example controller URL |
| --- | --- |
| SQLite 3.35+ on a local disk | `sqlite:////var/lib/harness2/controller.sqlite` |
| PostgreSQL through psycopg | `postgresql+psycopg://harness2@db/harness2` |

For a PostgreSQL schema in a shared database, provision the schema for this role and set the connection search path, for example by appending `?options=-csearch_path%3Dharness2` to the URL. The role needs to create tables at initial startup. Start one controller to initialize the schema before starting additional controller processes. Back up the database consistently using the backend's backup facility.

## Pins and drafts

- **Project** resolves the default when the session is bound, or uses the shipped baseline when the project has no default.
- **Clean** reads the shipped baseline directly. Adaptive Clean sessions can develop a draft that an operator can explicitly save.
- **Saved version** selects a project-scoped name or exact rules digest. Multiple names can refer to identical rules. A digest selection uses the first matching name in database sort order.

An existing binding keeps its starting rules and private draft across process restarts and default changes. Reconnect using the same session ID and rotate its runner capability with `h2 resume SESSION --token-file NEW_PATH`. If a binding succeeded but delivering its first token failed, use this rotation to recover the binding. If the runner was replaced, independently verify that the expected checkout and edits are available before continuing.

The default [learning budget](learning.md) allows two accepted patches per session. Each proposal names the current rules digest. Revert uses the reviewed current digest to restore the previous draft once, and the original patch still counts toward the session limit. Frozen bindings retain a fixed spec.

## Standalone conversations

`h2` and `h2 run` store completed prompt and final answer pairs in `h2_chat_turns`. The related `h2_chats` row holds the title, initially derived from the first prompt, last activity, summary and the number of turns it covers. Both tables are created automatically alongside older installations. `h2_session_settings` remembers the model and thinking level last chosen with `/model` so resuming or forking a conversation restores them. The database stores text in plaintext, so protect its permissions and backups and avoid putting secrets in prompts. Slash commands, tool payloads, provisional output, cancelled turns and blocked answers are excluded from the transcript. Harness edits made during interrupted turns can still be present in the draft.

The separate `h2_runs` journal stores task prompts, steering text, model tool requests, bounded tool replies, usage and failure counts, including interrupted work. Replies can contain source code, command output and retrieved data. The next model request may include recent tool history. Image bytes are sent with the current task and omitted from the journal. File checkpoints contain before and after copies on local disk. They are stored under the SQLite database's parent when outside the checkout, otherwise under the local Harness² state directory. Protect these files and the database as carefully as the checkout.

Resume with the original project and the same authorized check IDs. Opening a session rotates its grant and prevents an older process from writing more turns. Choose the model, endpoint and file editing permissions at launch. The model receives the saved context when you continue or compress. Review your provider configuration before switching back to a sensitive project.

Use `/new` to set aside the current conversation and `/clear` only to erase the current stored transcript, summary and task journal. File checkpoints survive clearing the chat. Clearing preserves the pin, draft and saved versions. Compression retains the original transcript. Saved harness versions never include messages or summaries. The Omnigent adapter uses Omnigent's conversation history and does not duplicate those messages in the standalone tables.

## Publication

`h2 diff SESSION` shows changes against the original pin. `h2 save SESSION --as NAME --expect DIGEST` creates an immutable version under the session's project. Retrying the same session, name and digest returns the original version, even if the draft has since changed. The controller reserves `baseline` and names shaped like a SHA-256 hex digest.

Before adopting a candidate, review its rules and run the relevant checks under trusted operator control. The store validates rule structure and check names. The operator makes the publication decision after reviewing evidence.

Use `h2 head PROJECT` to read the project generation. Pass that generation to `h2 promote PROJECT NAME --expect GENERATION` or `h2 restore PROJECT NAME --expect GENERATION`. The controller updates the head and appends its history entry in one transaction. A competing change causes a conflict, after which the saved versions remain available for review. Restore updates the default that later Project bindings resolve.

## Access

Run owner CLI commands from a trusted shell or private operator channel. Database access grants authority to manage installations, so pass only the session capability to a runner. The HTTP API exposes an active capability's snapshot, patch and revert. A capability expires after 12 hours, and refresh or revoke fences the previous runner generation. Capabilities are generated randomly and the store retains their hashes.

Use a private capability file for each runner instance and protect the transport outside loopback. Keep capability files outside project directories and rotate them after runner replacement.

## Verification

Run `python -m unittest discover -s tests -v` with the controller installed. To repeat the storage tests on PostgreSQL, set `H2_TEST_DATABASE_URL` to a disposable dedicated database. The tests use unique project and session IDs and leave their rows for inspection.
