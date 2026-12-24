# Learning and reviewing harness changes

Harness² keeps learning in a private draft pinned to a project version. `inspect` shows the draft and its digest. `propose_patch` takes a schema 1 patch whose `base` is that digest. A stale base is rejected. Saving creates an immutable project version that can be evaluated, promoted, or used as the starting point for another draft. [Rules and check catalogs](rules.md)

## Skills, workflows and tool hooks

Alongside `add_rules` and `policy`, a patch can add skills, workflows, or hooks. Each collection has its own unique IDs. A snapshot can hold up to 16 entries in each collection, and a patch can add up to eight entries across all collections.

```json
{
  "schema": 1,
  "base": "<current digest>",
  "add_skills": [
    {
      "id": "invoice-contract",
      "description": "Review changes to invoice serialization.",
      "guidance": "Keep amount_minor an integer and check both invoice consumers."
    }
  ],
  "add_workflows": [
    {
      "id": "verify-invoice",
      "description": "Check the web and worker invoice contracts.",
      "actions": [{"check": "web.money_contract"}, {"check": "worker.invoice_contract"}]
    }
  ],
  "add_hooks": [
    {
      "id": "verify-money-edit",
      "tool": "edit_file",
      "phase": "after",
      "when": {"changed_paths": ["packages/money/**"]},
      "actions": [{"check": "web.money_contract"}]
    }
  ]
}
```

A skill supplies advisory text when selected. Its description is optional, and guidance can be up to 1,500 characters. A workflow requires a description and plans its checks in declaration order. Workflows and hooks each accept one to eight catalog check IDs as actions. The operator's catalog supplies the executable and arguments.

Hooks apply before or after `list_files`, `read_file`, `edit_file`, `edit_files`, `create_file`, `move_file`, `delete_file` or `mkdir`. Batch edits also honor single-edit hooks. Moves consider both paths. Omnigent checks matching upstream tools after the tool policy has approved their arguments. The standalone journal records pending checks before dispatch, so recovery verifies unfinished hooks even after a restart. `when` is optional. If present, it filters the operation paths using the same glob syntax as completion rules. Matching hooks with the same phase and tool combine their checks in first occurrence order. Completion rules continue to plan their own checks at the end of the task.

## Learning budgets

The default allows two accepted patches in a session. A controller can configure an integer total or set narrower limits for particular changes. Give `Store.new` or `Store.fork` a `learning_budget` argument such as `{"total": 4, "rules": 2, "hooks": 0}`. Scope keys are `rules`, `policy`, `skills`, `workflows`, and `hooks`. Limits range from 0 to 64, and each scope defaults to the total. A frozen session blocks proposals regardless of its budget.

An accepted patch spends one unit from the total and one unit from each scope actually changed. Rejected and no-op proposals spend zero. A revert restores the previous draft and keeps the usage already charged. Resuming a session or forking its private chat carries its budget and usage forward. Starting a branch from a saved version gives the new session its own budget.

## Compare a candidate with its parent

Supply an array of fixtures to `Store.evaluate(project, candidate, fixtures, allowed_checks)` or use `harness2.learning.evaluate_fixtures` with two snapshots. Positive fixtures require listed checks to appear. Negative fixtures require them to be absent. Each fixture has a unique name and uses catalog check IDs.

```json
[
  {
    "name": "invoice changes run the full workflow",
    "kind": "positive",
    "target": "workflow",
    "id": "verify-invoice",
    "checks": ["web.money_contract", "worker.invoice_contract"]
  },
  {
    "name": "documentation edit skips invoice checks",
    "kind": "negative",
    "target": "after",
    "id": "edit_file",
    "changed_paths": ["docs/guide.md"],
    "checks": ["web.money_contract"]
  }
]
```

The default target `finish` exercises completion rules and accepts `changed_paths`. The `before` and `after` targets take a file tool name as `id` and optionally take paths. The `workflow` target takes the workflow ID. The report shows each plan, unmet requirements, and forbidden checks for both snapshots. It identifies fixtures that improved or regressed and marks whether all candidate fixtures passed. The evaluation tests planning behavior without running catalog commands.

## Move, branch or roll back a version

- `Store.history(project)` lists saved versions with their parent names and digests, plus the chronological promotion history. `Store.draft_history(session_id)` shows accepted proposals and reverts recorded for that draft.
- `Store.fork(project, new_session_id, source_version, allowed_checks)` starts a private draft from a named saved version or digest. Saving that draft records its starting version as the parent.
- `Store.export_version(project, version, allowed_checks)` returns a JSON bundle of a version and its ancestors. `Store.import_version(project, name, bundle, allowed_checks)` validates the ancestry and check IDs against the destination catalog before writing the branch as one transaction. Bundles contain version snapshots, names, and digests. Catalog commands, conversations, and runner credentials stay with their installations.
- `Store.rollback(project, expected_generation)` restores the previous project head and records a new generation. The expected generation prevents rollback from overwriting a concurrent promotion. Existing sessions keep their pinned versions.
