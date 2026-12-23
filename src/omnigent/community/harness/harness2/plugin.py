"""Community registry entry point and runner spawn settings."""

import os
from pathlib import Path

from omnigent.harness_capabilities import (
    AuthModel,
    EffortFamily,
    Elicitation,
    HarnessCapabilities,
    InstructionDelivery,
    IntegrationMode,
    ModelFamily,
    Resume,
)
from omnigent.harness_plugins import HarnessContribution


def get_contribution() -> HarnessContribution:
    return HarnessContribution(
        name="harness2",
        valid_harnesses=frozenset({"harness2"}),
        harness_modules={"harness2": f"{__package__}.app"},
        harness_labels={"harness2": "Harness²"},
        model_env_keys={"harness2": "HARNESS_HARNESS2_MODEL"},
        spawn_env_builders={"harness2": f"{__name__}:build_spawn_env"},
        capabilities={
            "harness2": HarnessCapabilities(
                integration_mode=IntegrationMode.SDK_IN_PROCESS,
                elicitation=Elicitation.SSE_PERMISSION,
                resume=Resume.COLD_ONLY,
                effort=EffortFamily.NONE,
                model_family=ModelFamily.MULTI,
                auth=AuthModel.OWN_AUTH,
                subagents=False,
                interrupt=True,
                streaming=False,
                steering=False,
                images=False,
                instruction_delivery=InstructionDelivery.COMPOSED_PER_TURN,
            ),
        },
    )


def build_spawn_env(
    spec, *, cwd: Path | None = None, workdir: Path | None = None
) -> dict[str, str]:
    """Forward the resolved workspace and model selection, never spec credentials."""
    env = {
        "HARNESS_HARNESS2_WORKSPACE": str(
            Path(cwd or os.environ.get("H2_WORKSPACE") or Path.cwd()).resolve()
        ),
    }
    executor = getattr(spec, "executor", None)
    model = getattr(executor, "model", None)
    if model:
        env["HARNESS_HARNESS2_MODEL"] = model
    sandbox = getattr(getattr(spec, "os_env", None), "sandbox", None)
    env["HARNESS_HARNESS2_SANDBOXED"] = (
        "1" if sandbox and sandbox.type != "none" else "0"
    )
    return env
