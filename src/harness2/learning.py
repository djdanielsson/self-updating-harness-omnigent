"""Operator-controlled learning budgets and replayable harness fixtures."""

from . import engine

DEFAULT_LEARNING_BUDGET = 2
MAX_LEARNING_BUDGET = 64
MAX_FIXTURES = 64
MAX_FIXTURE_PATHS = 128
SCOPES = ("total", *engine.PATCH_ADDITIONS.values(), "policy")


class LearningLimit(ValueError):
    """A proposal would exhaust its session's learning budget."""


def learning_budget(value: int | dict[str, int] | None = None) -> dict[str, int]:
    """Normalize an operator's total and optional per-scope limits."""
    if value is None:
        value = DEFAULT_LEARNING_BUDGET
    if type(value) is int:
        value = {"total": value}
    engine._fields(value, {"total"}, "learning budget", optional=frozenset(SCOPES))
    if any(
        type(limit) is not int or not 0 <= limit <= MAX_LEARNING_BUDGET
        for limit in value.values()
    ):
        raise ValueError(
            f"learning limits must be integers from 0 to {MAX_LEARNING_BUDGET}"
        )
    if any(limit > value["total"] for limit in value.values()):
        raise ValueError("a learning scope cannot exceed the total budget")
    return dict(value)


def learning_usage(total: int = 0) -> dict[str, int]:
    return dict.fromkeys(SCOPES, 0) | {"total": total}


def charge(
    budget: dict[str, int], usage: dict[str, int], previous: dict, candidate: dict
) -> tuple[dict[str, int], list[str]]:
    """Charge one accepted patch and one unit for each area it changes."""
    touched = [
        "total",
        *(scope for scope in SCOPES[1:] if previous.get(scope) != candidate.get(scope)),
    ]
    for scope in touched:
        if usage[scope] >= budget.get(scope, budget["total"]):
            if scope == "total":
                raise LearningLimit("session patch limit reached")
            raise LearningLimit(f"session learning limit reached for {scope}")
    return usage | {scope: usage[scope] + 1 for scope in touched}, touched[1:]


def _fixture_target(fixture: dict) -> tuple[str, str | None, list[str]]:
    target = fixture.get("target", "finish")
    target_id = fixture.get("id")
    paths = fixture.get("changed_paths", [])
    engine._list(paths, MAX_FIXTURE_PATHS, "fixture changed_paths", minimum=0)
    if target == "finish":
        if "id" in fixture:
            raise ValueError("finish fixtures do not accept an ID")
    elif target == "workflow":
        engine._identifier(target_id, engine._RULE_ID, "fixture workflow ID")
        if "changed_paths" in fixture:
            raise ValueError("workflow fixtures do not accept changed_paths")
    elif target in ("before", "after"):
        engine._validate_hook_target(target_id, target)
    else:
        raise ValueError("fixture target must be finish, workflow, before or after")
    return target, target_id, paths


def _evaluate_fixture(
    spec: dict,
    target: str,
    target_id: str | None,
    paths: list[str],
    allowed_checks: set[str],
    expected: list[str],
    kind: str,
) -> dict:
    if target == "finish":
        checks = engine.plan(spec, paths, allowed_checks)
    elif target == "workflow":
        workflow = engine._find_workflow(spec, target_id)
        checks = [action["check"] for action in workflow["actions"]] if workflow else []
    else:
        checks = engine.hook_plan(spec, target_id, target, paths, allowed_checks)
    present = set(checks)
    missing = (
        [name for name in expected if name not in present] if kind == "positive" else []
    )
    forbidden = (
        [name for name in expected if name in present] if kind == "negative" else []
    )
    return {
        "checks": checks,
        "missing": missing,
        "forbidden": forbidden,
        "passed": not (missing or forbidden),
    }


def evaluate_fixtures(
    parent: dict, candidate: dict, fixtures: list[dict], allowed_checks: set[str]
) -> dict:
    """Compare two snapshots on operator-supplied required and forbidden checks."""
    engine.validate_spec(parent, allowed_checks)
    engine.validate_spec(candidate, allowed_checks)
    engine._list(fixtures, MAX_FIXTURES, "fixtures")
    results = []
    seen = set()
    for fixture in fixtures:
        engine._fields(
            fixture,
            {"name", "kind", "checks"},
            "fixture",
            optional=frozenset({"target", "id", "changed_paths"}),
        )
        name, kind, expected = fixture["name"], fixture["kind"], fixture["checks"]
        engine._validate_text(name, 100, "fixture name")
        if name in seen:
            raise ValueError(f"duplicate fixture name: {name}")
        seen.add(name)
        if kind not in ("positive", "negative"):
            raise ValueError("fixture kind must be positive or negative")
        engine._list(expected, engine.MAX_CHECKS, "fixture checks")
        checks_seen = set()
        for check in expected:
            engine._identifier(check, engine._CHECK_ID, "fixture check ID")
            if check not in allowed_checks:
                raise ValueError(f"unknown fixture check: {check}")
            if check in checks_seen:
                raise ValueError(f"duplicate fixture check: {check}")
            checks_seen.add(check)
        target, target_id, paths = _fixture_target(fixture)
        arguments = (target, target_id, paths, allowed_checks, expected, kind)
        results.append(
            {
                "name": name,
                "kind": kind,
                "target": target,
                "parent": _evaluate_fixture(parent, *arguments),
                "candidate": _evaluate_fixture(candidate, *arguments),
            }
        )
    parent_passed = sum(item["parent"]["passed"] for item in results)
    candidate_passed = sum(item["candidate"]["passed"] for item in results)
    return {
        "passed": candidate_passed == len(results),
        "parent_passed": parent_passed,
        "candidate_passed": candidate_passed,
        "improvements": [
            item["name"]
            for item in results
            if not item["parent"]["passed"] and item["candidate"]["passed"]
        ],
        "regressions": [
            item["name"]
            for item in results
            if item["parent"]["passed"] and not item["candidate"]["passed"]
        ],
        "fixtures": results,
    }
