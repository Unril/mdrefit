"""Model Context Protocol adapter for mdrefit."""

from .server import create_server, run_server
from .workspace import McpDependencies

__all__ = ["McpDependencies", "create_server", "run_server"]
