"""Compatibility shim: the CLI moved to ``speedcheck.cli`` in 0.1.0."""

from .cli import main

__all__ = ["main"]
