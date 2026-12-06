"""The agent's tools, in a fixed order (the order is part of the cached prompt prefix)."""

from __future__ import annotations

from src.agent.llm.base import ToolSpec
from src.agent.tools import iam, setup
from src.agent.tools.base import Tool, ToolOutput
from src.auth.deps import CurrentUser

_ORDERED: list[Tool] = [
    *setup.TOOLS,  # get_setup_status, get_setup_guide, list_accounts
    *iam.TOOLS,  # find_principals, get_principal_access, get_policy, find_access_key_issues,
    #              list_people
    setup.REFRESH_TOOL,
    setup.CREDENTIALS_TOOL,
]

REGISTRY: dict[str, Tool] = {t.name: t for t in _ORDERED}
TOOL_NAMES: tuple[str, ...] = tuple(REGISTRY)


def tools_for(user: CurrentUser) -> tuple[str, ...]:
    """Names of the tools this user may use, in registry order."""
    return tuple(t.name for t in _ORDERED if user.can(t.capability))


def tool_specs(names: tuple[str, ...] | list[str]) -> list[ToolSpec]:
    """Definitions for exactly `names`, in that order (unknown names are skipped)."""
    return [ToolSpec(name=t.name, description=t.description, input_schema=t.input_schema())
            for n in names if (t := REGISTRY.get(n)) is not None]


__all__ = ["REGISTRY", "TOOL_NAMES", "Tool", "ToolOutput", "tool_specs", "tools_for"]
