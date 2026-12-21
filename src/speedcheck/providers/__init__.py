"""Speed-test providers. Each module defines one ``Provider`` subclass."""

from .base import (
    Availability,
    Capability,
    ProgressCallback,
    ProgressEvent,
    Provider,
    Requirement,
    RunOptions,
)

__all__ = [
    "Availability",
    "Capability",
    "ProgressCallback",
    "ProgressEvent",
    "Provider",
    "Requirement",
    "RunOptions",
]
