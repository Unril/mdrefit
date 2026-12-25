"""Command-line interface package built with Cyclopts v5 and Rich."""

from .commands import app, main
from .context import ExitCode

__all__ = ["ExitCode", "app", "main"]
