"""
Shared Tool Registry for StallCart Admin MCP.
Serves as the single source of truth for both:
1. The standalone MCP Server (stdio)
2. The Django Admin MCP Copilot UI
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class ToolParam:
    name: str
    param_type: str  # 'int', 'str', 'bool', 'list'
    description: str
    default: Any = None
    required: bool = False
    choices: list[str] | None = None


@dataclass
class AdminTool:
    name: str
    title: str
    category: str  # 'analytics', 'trust_safety', 'inventory', 'customer_care'
    risk_level: str  # 'read' or 'action'
    description: str
    handler: Callable[..., dict[str, Any]]
    params: list[ToolParam] = field(default_factory=list)


_TOOL_REGISTRY: dict[str, AdminTool] = {}


def register_tool(
    *,
    name: str,
    title: str,
    category: str,
    description: str,
    risk_level: str = 'read',
    params: list[ToolParam] | None = None,
):
    """Decorator to register an admin MCP tool."""
    def decorator(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        _TOOL_REGISTRY[name] = AdminTool(
            name=name,
            title=title,
            category=category,
            risk_level=risk_level,
            description=description,
            handler=fn,
            params=params or [],
        )
        return fn
    return decorator


def get_all_tools() -> dict[str, AdminTool]:
    """Ensure all tool modules are imported and return the registry."""
    from . import tools_analytics  # noqa: F401
    from . import tools_trust_safety  # noqa: F401
    from . import tools_inventory  # noqa: F401
    from . import tools_customer_care  # noqa: F401
    return _TOOL_REGISTRY


def execute_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute a registered tool with type coercion for safety."""
    tools = get_all_tools()
    tool = tools.get(name)
    if not tool:
        return {'ok': False, 'error': f"Unknown tool: '{name}'"}

    raw_args = arguments or {}
    coerced_args: dict[str, Any] = {}

    for param in tool.params:
        if param.name not in raw_args or raw_args[param.name] in ('', None):
            if param.required:
                return {'ok': False, 'error': f"Missing required parameter: '{param.name}'"}
            coerced_args[param.name] = param.default
            continue

        val = raw_args[param.name]
        try:
            if param.param_type == 'int':
                coerced_args[param.name] = int(val)
            elif param.param_type == 'bool':
                if isinstance(val, bool):
                    coerced_args[param.name] = val
                elif isinstance(val, str):
                    coerced_args[param.name] = val.strip().lower() in ('true', '1', 'yes', 'on')
                else:
                    coerced_args[param.name] = bool(val)
            elif param.param_type == 'list':
                if isinstance(val, list):
                    coerced_args[param.name] = val
                elif isinstance(val, str):
                    coerced_args[param.name] = [x.strip() for x in val.split(',') if x.strip()]
                else:
                    coerced_args[param.name] = list(val)
            else:
                coerced_args[param.name] = str(val).strip()
        except (ValueError, TypeError) as exc:
            return {'ok': False, 'error': f"Invalid value for '{param.name}': {exc}"}

        if param.choices and coerced_args[param.name] not in param.choices:
            return {
                'ok': False,
                'error': f"Invalid choice for '{param.name}'. Allowed: {param.choices}",
            }

    result = tool.handler(**coerced_args)
    if isinstance(result, dict):
        result.setdefault('ok', True)
    return result
