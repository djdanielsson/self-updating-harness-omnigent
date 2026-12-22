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

The controller accepts up to two patches per session. Each proposal names the current rules digest. Revert uses the reviewed current digest to restore the previous draft once, and the original patch still counts toward the session limit. Frozen bindings retain a fixed spec.

## Publication

`h2 diff SESSION` shows changes against the original pin. `h2 save SESSION --as NAME --expect DIGEST` creates an immutable version under the session's project. Retrying the same session, name and digest returns the original version, even if the draft has since changed. The controller reserves `baseline` and names shaped like a SHA-256 hex digest.

Before adopting a candidate, review its rules and run the relevant checks under trusted operator control. The store validates rule structure and check names. The operator makes the publication decision after reviewing evidence.

Use `h2 head PROJECT` to read the project generation. Pass that generation to `h2 promote PROJECT NAME --expect GENERATION` or `h2 restore PROJECT NAME --expect GENERATION`. The controller updates the head and appends its history entry in one transaction. A competing change causes a conflict, after which the saved versions remain available for review. Restore updates the default that later Project bindings resolve.

## Access

Run owner CLI commands from a trusted shell or private operator channel. Database access grants authority to manage installations, so pass only the session capability to a runner. The HTTP API exposes an active capability's snapshot, patch and revert. A capability expires after 12 hours, and refresh or revoke fences the previous runner generation. Capabilities are generated randomly and the store retains their hashes.

Use a private capability file for each runner instance and protect the transport outside loopback. Keep capability files outside project directories and rotate them after runner replacement.

## Verification

Run `python -m unittest discover -s tests -v` with the controller installed. To repeat the storage tests on PostgreSQL, set `H2_TEST_DATABASE_URL` to a disposable dedicated database. The tests use unique project and session IDs and leave their rows for inspection.
