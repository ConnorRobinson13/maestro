"""Engine adapters — the keystone seam (DESIGN.md §4.1).

The core depends only on the abstract `EngineAdapter` interface. Each
orchestration engine ships one concrete implementation. New engines = new
adapter implementations only; nothing engine-specific leaks into the core.
"""

from .base import (
    Capability,
    EngineAdapter,
    EngineConflict,
    NotSupported,
    Proposal,
    Runnable,
    RunnableNotFound,
    RunRecord,
    Source,
)
from .windmill import WindmillAdapter, WindmillConfig

__all__ = [
    "Capability",
    "EngineAdapter",
    "EngineConflict",
    "NotSupported",
    "Proposal",
    "Runnable",
    "RunnableNotFound",
    "RunRecord",
    "Source",
    "WindmillAdapter",
    "WindmillConfig",
]
