"""
Standalone MCP (Model Context Protocol) stdio Server for StallCart Admin.
Works out-of-the-box over JSON-RPC 2.0 stdio with zero extra dependencies.

Usage (from project root):
    ./venv/bin/python -m mcp_admin.server
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# Ensure project root is on sys.path and Django is initialized
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'stall_cart.settings')

import django  # noqa: E402

_real_stdout = sys.stdout
sys.stdout = sys.stderr
try:
    django.setup()
finally:
    sys.stdout = _real_stdout

from mcp_admin.registry import AdminTool, execute_tool, get_all_tools  # noqa: E402

SERVER_INFO = {
    'name': 'stallcart-admin-mcp',
    'version': '1.0.0',
}
PROTOCOL_VERSION = '2024-11-05'


def _param_json_schema(tool: AdminTool) -> dict[str, Any]:
    type_map = {
        'int': 'integer',
        'str': 'string',
        'bool': 'boolean',
        'list': 'array',
    }
    properties: dict[str, Any] = {}
    required: list[str] = []

    for p in tool.params:
        prop: dict[str, Any] = {
            'type': type_map.get(p.param_type, 'string'),
            'description': p.description,
        }
        if p.param_type == 'list':
            prop['items'] = {'type': 'string'}
        if p.default is not None:
            prop['default'] = p.default
        if p.choices:
            prop['enum'] = p.choices
        properties[p.name] = prop
        if p.required:
            required.append(p.name)

    return {
        'type': 'object',
        'properties': properties,
        'required': required,
    }


def _handle_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get('id')
    method = msg.get('method', '')
    params = msg.get('params') or {}

    if method == 'initialize':
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {'tools': {}},
                'serverInfo': SERVER_INFO,
            },
        }

    if method.startswith('notifications/'):
        return None

    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {}}

    if method == 'tools/list':
        tools = get_all_tools()
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'tools': [
                    {
                        'name': t.name,
                        'description': f"[{t.category} | {t.risk_level}] {t.description}",
                        'inputSchema': _param_json_schema(t),
                    }
                    for t in tools.values()
                ]
            },
        }

    if method == 'tools/call':
        name = params.get('name', '')
        arguments = params.get('arguments') or {}
        try:
            result = execute_tool(name, arguments)
            is_error = not result.get('ok', True)
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'content': [{'type': 'text', 'text': json.dumps(result, indent=2, default=str)}],
                    'isError': is_error,
                },
            }
        except Exception as exc:
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'content': [{'type': 'text', 'text': json.dumps({'ok': False, 'error': str(exc)})}],
                    'isError': True,
                },
            }

    if req_id is None:
        return None

    return {
        'jsonrpc': '2.0',
        'id': req_id,
        'error': {'code': -32601, 'message': f"Method not found: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            resp = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': str(exc)}}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()
            continue

        resp = _handle_request(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, default=str) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
