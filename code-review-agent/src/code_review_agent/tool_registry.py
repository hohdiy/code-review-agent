from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Callable

from .models import FileDiff
from .tools.base import ToolResult, ToolSpec

logger = logging.getLogger(__name__)

_REGISTRY: dict[str, ToolSpec] = {}
# Names of modules that were imported but contributed no @register_tool entries
_INVALID_MODULES: list[str] = []


def register_tool(
    name: str,
    description: str,
    file_extensions: list[str] | None = None,
) -> Callable:
    def decorator(func: Callable[[FileDiff], ToolResult]) -> Callable:
        _REGISTRY[name] = ToolSpec(
            name=name,
            description=description,
            file_extensions=file_extensions or ["*"],
            func=func,
        )
        return func
    return decorator


def get_tool(name: str) -> ToolSpec | None:
    return _REGISTRY.get(name)


def list_tools() -> list[ToolSpec]:
    return list(_REGISTRY.values())


def get_invalid_modules() -> list[str]:
    """Return modules that were scanned but registered no tools."""
    return list(_INVALID_MODULES)


def _scan_and_register(disabled: list[str]) -> None:
    """Import every module under tools/, let @register_tool decorators run."""
    from . import tools as tools_pkg

    for module_info in pkgutil.iter_modules(tools_pkg.__path__):
        module_name = module_info.name
        if module_name.startswith("_") or module_name == "base":
            continue
        full_name = f"{tools_pkg.__name__}.{module_name}"
        before = set(_REGISTRY.keys())
        try:
            mod = importlib.import_module(full_name)
            # Force re-execution of decorators when the module was already cached
            importlib.reload(mod)
        except Exception as exc:
            logger.warning("tool_registry: failed to import %s: %s", full_name, exc)
            _INVALID_MODULES.append(module_name)
            continue
        added = set(_REGISTRY.keys()) - before
        if not added:
            _INVALID_MODULES.append(module_name)

    for name in disabled:
        _REGISTRY.pop(name, None)


def init_registry(disabled: list[str] | None = None) -> None:
    _REGISTRY.clear()
    _INVALID_MODULES.clear()
    _scan_and_register(disabled or [])
