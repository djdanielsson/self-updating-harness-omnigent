"""Validate and evaluate versioned rules against an operator-owned check catalog."""

import json
import os
import re
import subprocess
from copy import deepcopy
from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from time import monotonic
from unicodedata import category

_RULE_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_CHECK_ID = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*")
_DIGEST = re.compile(r"[0-9a-f]{64}")

MAX_RULES = 32
MAX_ADDITIONS = 8
MAX_PATTERNS = 8
MAX_ACTIONS = 8
MAX_CHECKS = 32
MAX_CATALOG = 128
MAX_PATHS = 10_000
MAX_PATH_LENGTH = 4096
MAX_STATUS_BYTES = 4 * 1024 * 1024
GIT_TIMEOUT = 10
CHECK_TIMEOUT = 30
PLAN_TIMEOUT = 120
MAX_COMPONENTS = 16
HOOK_TOOLS = frozenset({"list_files", "read_file", "edit_file", "create_file"})
PATCH_ADDITIONS = {
    "add_rules": "rules",
    "add_skills": "skills",
    "add_workflows": "workflows",
    "add_hooks": "hooks",
}


def baseline() -> dict:
    return {"schema": 1, "rules": []}


def digest(spec: dict) -> str:
    """Hash compact JSON with sorted object keys and default ASCII escaping."""
    if not isinstance(spec, dict):
        raise ValueError("the spec must be a JSON object")  # noqa: TRY004
    try:
        canonical = json.dumps(
            spec, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("the spec cannot be encoded as canonical JSON") from exc
    return sha256(canonical.encode("ascii")).hexdigest()


def _fields(
    value: object,
    expected: set[str],
    label: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    if (
        not isinstance(value, dict)
        or not expected <= value.keys() <= expected | optional
    ):
        extras = f" with optional {', '.join(sorted(optional))}" if optional else ""
        raise ValueError(f"{label} must contain {', '.join(sorted(expected))}{extras}")


def _schema(value: object) -> None:
    if type(value) is not int or value != 1:
        raise ValueError("schema must be the integer 1")


def _identifier(value: object, pattern: re.Pattern, label: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) > 64
        or pattern.fullmatch(value) is None
    ):
        raise ValueError(f"invalid {label}")


def _list(value: object, maximum: int, label: str, *, minimum: int = 1) -> None:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"{label} must be a list with {minimum} to {maximum} entries")


def _validate_utf8(value: str, label: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} must be valid UTF-8") from exc


def _relative_parts(value: object, maximum: int, label: str) -> list[str]:
    if not isinstance(value, str) or len(value) > maximum or "\0" in value:
        raise ValueError(f"invalid {label}")
    _validate_utf8(value, label)
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{label} must be a normalized relative POSIX path")
    return parts


def _validate_pattern(value: object) -> None:
    parts = _relative_parts(value, 256, "changed_paths pattern")
    if (
        len(parts) > 32
        or any(char in value for char in "\\:[]")
        or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)
        or any("**" in part and part != "**" for part in parts)
    ):
        raise ValueError("invalid changed_paths glob")


def _validate_text(value: object, maximum: int, label: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(
            category(char) in {"Cc", "Cf", "Cs"} and char not in "\n\t"
            for char in value
        )
    ):
        raise ValueError(f"{label} must be 1 to {maximum} printable characters")


def _validate_when(when: object, owner: str) -> None:
    _fields(when, {"changed_paths"}, "when")
    patterns = when["changed_paths"]
    _list(patterns, MAX_PATTERNS, "changed_paths patterns")
    for pattern in patterns:
        _validate_pattern(pattern)
    if len(set(patterns)) != len(patterns):
        raise ValueError(f"duplicate changed_paths pattern in {owner}")


def _validate_actions(
    actions: object, allowed_checks: set[str], owner: str
) -> list[str]:
    _list(actions, MAX_ACTIONS, "actions")
    names = {}
    for action in actions:
        _fields(action, {"check"}, "action")
        name = action["check"]
        _identifier(name, _CHECK_ID, "check ID")
        if name not in allowed_checks:
            raise ValueError(f"unknown check: {name}")
        if name in names:
            raise ValueError(f"duplicate action in {owner}: {name}")
        names[name] = None
    return list(names)


def _validate_policy(policy: object) -> None:
    if not isinstance(policy, dict) or not policy:
        raise ValueError("policy must be a nonempty object")
    if not policy.keys() <= {"guidance", "context_messages", "planning"}:
        raise ValueError("policy fields are guidance, context_messages and planning")
    if "guidance" in policy:
        _validate_text(policy["guidance"], 1500, "guidance")
    if "context_messages" in policy:
        messages = policy["context_messages"]
        if type(messages) is not int or not 4 <= messages <= 60:
            raise ValueError("context_messages must be an integer from 4 to 60")
    if "planning" in policy and policy["planning"] not in ("direct", "plan_first"):
        raise ValueError("planning must be 'direct' or 'plan_first'")


def _validate_components(spec: dict, allowed_checks: set[str]) -> set[str]:
    checks = set()
    for collection, label, fields, optional in (
        ("skills", "skill", {"id", "guidance"}, frozenset({"description"})),
        ("workflows", "workflow", {"id", "description", "actions"}, frozenset()),
        ("hooks", "hook", {"id", "tool", "phase", "actions"}, frozenset({"when"})),
    ):
        items = spec.get(collection, [])
        _list(items, MAX_COMPONENTS, collection, minimum=0)
        ids = set()
        for item in items:
            _fields(item, fields, label, optional=optional)
            item_id = item["id"]
            _identifier(item_id, _RULE_ID, f"{label} ID")
            if item_id in ids:
                raise ValueError(f"duplicate {label} ID: {item_id}")
            ids.add(item_id)
            if "description" in item:
                _validate_text(item["description"], 240, f"{label} description")
            if collection == "skills":
                _validate_text(item["guidance"], 1500, "skill guidance")
                continue
            if collection == "hooks":
                _validate_hook_target(item["tool"], item["phase"])
                if "when" in item:
                    _validate_when(item["when"], f"hook {item_id}")
            checks.update(
                _validate_actions(item["actions"], allowed_checks, f"{label} {item_id}")
            )
    return checks


def _validate_hook_target(tool: object, phase: object) -> None:
    if not isinstance(tool, str) or tool not in HOOK_TOOLS:
        raise ValueError("hooks must target a workspace file tool")
    if phase not in ("before", "after"):
        raise ValueError("hook phase must be 'before' or 'after'")


def validate_spec(spec: dict, allowed_checks: set[str]) -> None:
    """Validate an entire snapshot before it can be pinned, patched or planned."""
    if (
        not isinstance(allowed_checks, (set, frozenset))
        or len(allowed_checks) > MAX_CATALOG
    ):
        raise ValueError(
            f"allowed_checks must be a set of at most {MAX_CATALOG} check IDs"
        )
    for name in allowed_checks:
        _identifier(name, _CHECK_ID, "check ID")
    _fields(
        spec,
        {"schema", "rules"},
        "spec",
        optional=frozenset({"policy", "skills", "workflows", "hooks"}),
    )
    _schema(spec["schema"])
    if "policy" in spec:
        _validate_policy(spec["policy"])
    _list(spec["rules"], MAX_RULES, "rules", minimum=0)
    rule_ids = set()
    retry_by_check = {}
    for rule in spec["rules"]:
        _fields(rule, {"id", "when", "before", "actions", "on_failure"}, "rule")
        rule_id = rule["id"]
        _identifier(rule_id, _RULE_ID, "rule ID")
        if rule_id in rule_ids:
            raise ValueError(f"duplicate rule ID: {rule_id}")
        rule_ids.add(rule_id)
        if rule["before"] != "finish":
            raise ValueError("before must be 'finish'")
        _validate_when(rule["when"], f"rule: {rule_id}")
        failure = rule["on_failure"]
        _fields(failure, {"return_to", "max_retries", "exhausted"}, "on_failure")
        if failure["return_to"] != "repair" or failure["exhausted"] != "report_blocked":
            raise ValueError(
                "on_failure must route to repair and report blocked when exhausted"
            )
        retries = failure["max_retries"]
        if type(retries) is not int or retries not in (0, 1):
            raise ValueError("max_retries must be the integer 0 or 1")
        for name in _validate_actions(
            rule["actions"], allowed_checks, f"rule {rule_id}"
        ):
            if retry_by_check.setdefault(name, retries) != retries:
                raise ValueError(f"conflicting retry limits for check: {name}")
    component_checks = _validate_components(spec, allowed_checks)
    if len(component_checks.union(retry_by_check)) > MAX_CHECKS:
        raise ValueError(f"the spec may refer to at most {MAX_CHECKS} distinct checks")


def apply_patch(spec: dict, patch: dict, allowed_checks: set[str]) -> dict:
    """Append learned components and merge policy on an exact validated base."""
    validate_spec(spec, allowed_checks)
    _fields(
        patch,
        {"schema", "base"},
        "patch",
        optional=frozenset(PATCH_ADDITIONS) | {"policy"},
    )
    _schema(patch["schema"])
    base = patch["base"]
    if not isinstance(base, str) or _DIGEST.fullmatch(base) is None:
        raise ValueError("base must be a lowercase SHA-256 hex digest")
    if base != digest(spec):
        raise ValueError("patch base is stale")
    updated = dict(spec)
    additions = 0
    for field, collection in PATCH_ADDITIONS.items():
        if field not in patch:
            continue
        added = patch[field]
        _list(added, MAX_ADDITIONS, field, minimum=0)
        if added:
            updated[collection] = spec.get(collection, []) + added
            additions += len(added)
    if additions > MAX_ADDITIONS:
        raise ValueError(f"a patch may add at most {MAX_ADDITIONS} entries")
    if not additions and "policy" not in patch:
        raise ValueError("a patch must add an entry or update policy")
    if "policy" in patch:
        _validate_policy(patch["policy"])
        updated["policy"] = spec.get("policy", {}) | patch["policy"]
    validate_spec(updated, allowed_checks)
    return deepcopy(updated)


def _glob_matches(pattern: list[str], path: list[str]) -> bool:
    pattern_index = 0
    path_index = 0
    recursive_index = None
    recursive_end = 0
    while path_index < len(path):
        if pattern_index < len(pattern):
            part = pattern[pattern_index]
            if part == "**":
                if pattern_index == len(pattern) - 1:
                    return True
                recursive_index = pattern_index
                recursive_end = path_index
                pattern_index += 1
                continue
            if fnmatchcase(path[path_index], part):
                pattern_index += 1
                path_index += 1
                continue
        if recursive_index is None:
            return False
        # Let the last ** consume one more path component before trying its suffix again.
        recursive_end += 1
        path_index = recursive_end
        pattern_index = recursive_index + 1
    return all(part == "**" for part in pattern[pattern_index:])


def _changed_path_parts(changed_paths: list[str]) -> list[list[str]]:
    _list(changed_paths, MAX_PATHS, "changed paths", minimum=0)
    return [
        _relative_parts(path, MAX_PATH_LENGTH, "changed path") for path in changed_paths
    ]


def _matches(when: dict, paths: list[list[str]]) -> bool:
    patterns = [pattern.split("/") for pattern in when["changed_paths"]]
    return any(_glob_matches(pattern, path) for pattern in patterns for path in paths)


def plan(spec: dict, changed_paths: list[str], allowed_checks: set[str]) -> list[str]:
    """Return matched completion checks in their first occurrence order."""
    validate_spec(spec, allowed_checks)
    paths = _changed_path_parts(changed_paths)
    checks = {}
    for rule in spec["rules"]:
        if _matches(rule["when"], paths):
            for action in rule["actions"]:
                checks[action["check"]] = None
    return list(checks)


def skill_guidance(spec: dict, skill_id: str, allowed_checks: set[str]) -> str:
    """Look up a learned skill's advisory text by ID."""
    validate_spec(spec, allowed_checks)
    _identifier(skill_id, _RULE_ID, "skill ID")
    for skill in spec.get("skills", []):
        if skill["id"] == skill_id:
            return skill["guidance"]
    raise ValueError(f"unknown skill: {skill_id}")


def workflow_plan(spec: dict, workflow_id: str, allowed_checks: set[str]) -> list[str]:
    """Return the check IDs in a learned workflow's execution order."""
    validate_spec(spec, allowed_checks)
    workflow = _find_workflow(spec, workflow_id)
    if workflow is None:
        raise ValueError(f"unknown workflow: {workflow_id}")
    return [action["check"] for action in workflow["actions"]]


def _find_workflow(spec: dict, workflow_id: str) -> dict | None:
    _identifier(workflow_id, _RULE_ID, "workflow ID")
    return next(
        (item for item in spec.get("workflows", []) if item["id"] == workflow_id),
        None,
    )


def hook_plan(
    spec: dict,
    tool: str,
    phase: str,
    changed_paths: list[str],
    allowed_checks: set[str],
) -> list[str]:
    """Return matching before or after tool checks in first occurrence order."""
    validate_spec(spec, allowed_checks)
    _validate_hook_target(tool, phase)
    paths = _changed_path_parts(changed_paths)
    checks = {}
    for hook in spec.get("hooks", []):
        if (
            hook["tool"] == tool
            and hook["phase"] == phase
            and ("when" not in hook or _matches(hook["when"], paths))
        ):
            for action in hook["actions"]:
                checks[action["check"]] = None
    return list(checks)


def _workspace(workspace: Path) -> Path:
    try:
        directory = Path(workspace).resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("workspace must be an existing directory") from exc
    if not directory.is_dir():
        raise ValueError("workspace must be an existing directory")
    return directory


def _environment() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"}


def changed_paths(workspace: Path, *, include: set[str] | None = None) -> list[str]:
    """Read Git's repo-relative staged, unstaged and untracked paths."""
    directory = _workspace(workspace)
    env = _environment() | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
    }
    with TemporaryFile() as output:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--no-renames",
                    "--ignore-submodules=none",
                ],
                cwd=directory,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=GIT_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("could not read changed paths with Git status") from exc
        if result.returncode != 0:
            raise ValueError("Git status failed in the workspace")
        output.seek(0)
        records = output.read(MAX_STATUS_BYTES + 1)
    if len(records) > MAX_STATUS_BYTES:
        raise ValueError("Git status exceeded the output limit")
    try:
        paths = sorted(
            {record[3:].decode("utf-8") for record in records.split(b"\0") if record}
        )
    except UnicodeDecodeError as exc:
        raise ValueError("Git status contains a path that is not valid UTF-8") from exc
    if include:
        # Git status uses repo-relative paths even when invoked in a subdirectory.
        try:
            prefix = (
                subprocess.check_output(
                    ["git", "rev-parse", "--show-prefix"],
                    cwd=directory,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=GIT_TIMEOUT,
                )
                .decode("utf-8")
                .removesuffix("\n")
            )
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise ValueError(
                "could not resolve workspace within Git repository"
            ) from exc
        paths = sorted(set(paths).union(prefix + path for path in include))
    _list(paths, MAX_PATHS, "changed paths", minimum=0)
    return paths


def validate_catalog(catalog: dict[str, list[str]]) -> None:
    """Validate the shape of an operator-controlled argument-vector catalog."""
    if not isinstance(catalog, dict) or len(catalog) > MAX_CATALOG:
        raise ValueError(f"catalog must be an object with at most {MAX_CATALOG} checks")
    for name, command in catalog.items():
        _identifier(name, _CHECK_ID, "check ID")
        _list(command, 32, "catalog command arguments")
        for arg in command:
            if not isinstance(arg, str) or len(arg) > 4096 or "\0" in arg:
                raise ValueError(f"invalid catalog arguments for check: {name}")
            _validate_utf8(arg, "catalog argument")
        if not command[0].strip():
            raise ValueError(f"catalog executable is empty for check: {name}")


def _run_check(command, directory, timeout, cancelled, capture):
    from .process import execute

    return execute(command, directory, timeout, cancelled, capture=capture, limit=4096)


def run_checks(
    names: list[str],
    catalog: dict[str, list[str]],
    workspace: Path,
    *,
    cancelled: Event | None = None,
    include_output: bool = False,
) -> list[dict]:
    """Run approved argument vectors in order and return exit status receipts."""
    validate_catalog(catalog)
    _list(names, MAX_CHECKS, "check plan", minimum=0)
    seen = set()
    for name in names:
        _identifier(name, _CHECK_ID, "check ID")
        if name not in catalog:
            raise ValueError(f"unknown check: {name}")
        if name in seen:
            raise ValueError(f"duplicate check in plan: {name}")
        seen.add(name)
    directory = _workspace(workspace)
    deadline = monotonic() + PLAN_TIMEOUT
    receipts = []
    for name in names:
        timeout = min(CHECK_TIMEOUT, deadline - monotonic())
        exit_code, output = (
            _run_check(catalog[name], directory, timeout, cancelled, include_output)
            if timeout > 0 and not (cancelled and cancelled.is_set())
            else (None, "Plan deadline reached")
        )
        receipt = {"name": name, "ok": exit_code == 0, "exit_code": exit_code}
        if include_output and output:
            receipt["output"] = output
        receipts.append(receipt)
    return receipts
