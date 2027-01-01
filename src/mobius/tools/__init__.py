"""Tool implementations and default registry builder."""

from mobius.tools.artifacts import artifact_tools
from mobius.tools.browser import browser_tools
from mobius.tools.fs import fs_tools
from mobius.tools.git import git_tools
from mobius.tools.memory import memory_tools
from mobius.tools.registry import Registry
from mobius.tools.shell import shell_tools
from mobius.tools.web import web_tools


def build_default_registry() -> Registry:
    """Create a Registry preloaded with all Round A+B+C executable tools."""
    registry = Registry()
    for tool in (
        *fs_tools(),
        *shell_tools(),
        *git_tools(),
        *web_tools(),
        *browser_tools(),
        *artifact_tools(),
        *memory_tools(),
    ):
        registry.register(tool)
    return registry


__all__ = ["Registry", "build_default_registry"]
