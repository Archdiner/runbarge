from __future__ import annotations

from typing import TYPE_CHECKING, Any

__version__ = "0.2.0"

if TYPE_CHECKING:
    from .kernel.outcome import Failure, Kind, Outcome
    from .kernel.presets import IMAGE_PRESETS
    from .kernel.spec import BoxSpec
    from .surfaces.sdk.api import Box, Job, run
    from .surfaces.sdk.checkpoint import checkpoint, latest_checkpoint

__all__ = [
    "IMAGE_PRESETS",
    "Box",
    "BoxSpec",
    "Failure",
    "Job",
    "Kind",
    "Outcome",
    "__version__",
    "checkpoint",
    "latest_checkpoint",
    "run",
]


def __getattr__(name: str) -> Any:
    if name == "Box":
        from .surfaces.sdk.api import Box

        return Box
    if name == "Job":
        from .surfaces.sdk.api import Job

        return Job
    if name == "run":
        from .surfaces.sdk.api import run

        return run
    if name == "checkpoint":
        from .surfaces.sdk.checkpoint import checkpoint

        return checkpoint
    if name == "latest_checkpoint":
        from .surfaces.sdk.checkpoint import latest_checkpoint

        return latest_checkpoint
    if name == "IMAGE_PRESETS":
        from .kernel.presets import IMAGE_PRESETS

        return IMAGE_PRESETS
    if name == "BoxSpec":
        from .kernel.spec import BoxSpec

        return BoxSpec
    if name == "Failure":
        from .kernel.outcome import Failure

        return Failure
    if name == "Kind":
        from .kernel.outcome import Kind

        return Kind
    if name == "Outcome":
        from .kernel.outcome import Outcome

        return Outcome
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
