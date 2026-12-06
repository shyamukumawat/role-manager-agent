"""Feature-module discovery.

Each feature module may provide `models.py` (tables) and `api.py` (exposing `router`).
main.py and alembic use this list so agents can add modules without editing shared files.
A module that doesn't exist yet is skipped; a module that exists but fails to import raises.
"""

import importlib
import importlib.util
from types import ModuleType

FEATURE_MODULES: tuple[str, ...] = (
    "audit",
    "jobs",
    "auth",
    "people",
    "connections",
    "inventory",
    "snapshot",
    "chat",
    "setup",
)


def _import_if_present(name: str) -> ModuleType | None:
    try:
        spec = importlib.util.find_spec(name)
    except ModuleNotFoundError:
        return None
    if spec is None:
        return None
    return importlib.import_module(name)


def import_all_models() -> None:
    for mod in FEATURE_MODULES:
        _import_if_present(f"src.{mod}.models")


def api_modules() -> list[ModuleType]:
    found = []
    for mod in FEATURE_MODULES:
        m = _import_if_present(f"src.{mod}.api")
        if m is not None and hasattr(m, "router"):
            found.append(m)
    return found
