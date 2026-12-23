"""Runner-side stdio tools for a single Harness² session."""

import os
import sys
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from .config import load_catalog
from .engine import changed_paths
from .engine import plan as plan_checks
from .engine import run_checks as execute_checks
from .session_api import SessionAPI


def create_mcp(
    api: SessionAPI, workspace: Path, catalog: dict[str, list[str]]
) -> FastMCP:
    mcp = FastMCP(
        "Harness²",
        instructions=(
            "Inspect the active rules before relying on them. Propose a structured patch only when "
            "you have evidence for a reusable improvement. Before reporting completion, use "
            "run_checks to execute the applicable named checks for the current workspace. Report "
            "check failures, skipped checks and missing verification."
        ),
    )

    def current_plan() -> dict:
        snapshot = api.inspect()
        allowed_checks = set(snapshot["allowed_checks"])
        if allowed_checks != catalog.keys():
            raise ValueError(
                "Runner check catalog does not match this session's authorized checks"
            )
        paths = changed_paths(workspace)
        return {
            "digest": snapshot["digest"],
            "changed_paths": paths,
            "checks": plan_checks(snapshot["spec"], paths, allowed_checks),
        }

    @mcp.tool()
    def inspect() -> dict[str, Any]:
        """Read the active session's pinned revision, private draft and current digest."""
        return api.inspect()

    @mcp.tool()
    def propose_patch(patch: dict[str, Any]) -> dict[str, Any]:
        """Propose a rule addition. Example patch (replace digest, path and check ID):

        {"schema": 1, "base": "<digest from inspect>", "add_rules": [
          {"id": "verify-contract", "when": {"changed_paths": ["packages/money/**"]},
           "before": "finish", "actions": [{"check": "<approved check ID>"}],
           "on_failure": {"return_to": "repair", "max_retries": 1, "exhausted": "report_blocked"}}
        ]}
        """
        return api.propose(patch)

    @mcp.tool()
    def revert(expected_digest: str) -> dict[str, Any]:
        """Undo the latest draft patch using the current digest."""
        return api.revert(expected_digest)

    @mcp.tool()
    def plan() -> dict[str, Any]:
        """Find the approved checks matched by the active rules and Git changes."""
        return current_plan()

    @mcp.tool()
    def run_checks() -> dict[str, Any]:
        """Recompute the plan and run its named checks in the bound workspace."""
        result = current_plan()
        result["receipts"] = execute_checks(result["checks"], catalog, workspace)
        return result

    return mcp


def main() -> None:
    try:
        url = os.environ["H2_URL"]
        workspace = Path(os.environ["H2_WORKSPACE"]).resolve(strict=True)
        catalog = load_catalog(Path(os.environ["H2_CATALOG"]))
        with Path(os.environ["H2_TOKEN_FILE"]).open(encoding="utf-8") as stream:
            token = stream.read(513).strip()
        api = SessionAPI(
            url,
            token,
            allow_insecure_http=os.environ.get("H2_ALLOW_INSECURE_HTTP") == "1",
        )
    except KeyError as exc:
        raise SystemExit(f"h2-mcp: set {exc.args[0]}") from None
    except (OSError, ValueError, httpx.InvalidURL) as exc:
        raise SystemExit(f"h2-mcp: {exc}") from None
    try:
        create_mcp(api, workspace, catalog).run(transport="stdio")
    except KeyboardInterrupt:
        sys.exit(130)
    finally:
        api.close()
