"""
Django Admin Copilot Views for StallCart Admin MCP.
Strictly staff-only (@staff_member_required). Zero impact on customer/seller views.
"""
from __future__ import annotations

import json
import re
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .registry import execute_tool, get_all_tools


def _is_admin_or_staff(user) -> bool:
    return bool(
        user.is_authenticated
        and (
            user.is_superuser
            or user.is_staff
            or getattr(user, 'role', None) in ('admin', 'staff')
        )
    )


def _serialize_tools() -> list[dict[str, Any]]:
    tools = get_all_tools()
    return [
        {
            'name': t.name,
            'title': t.title,
            'category': t.category,
            'risk_level': t.risk_level,
            'description': t.description,
            'params': [
                {
                    'name': p.name,
                    'param_type': p.param_type,
                    'description': p.description,
                    'default': p.default,
                    'required': p.required,
                    'choices': p.choices,
                }
                for p in t.params
            ],
        }
        for t in tools.values()
    ]


@login_required
def mcp_copilot_view(request):
    """Render the Business Admin AI Copilot inside StallCart's Admin Panel."""
    if not _is_admin_or_staff(request.user):
        messages.error(request, "🔐 Access Denied: Admin or Staff privileges required.")
        return redirect('shop:home')

    tools_list = _serialize_tools()
    return render(
        request,
        'mcp_admin/copilot.html',
        {
            'title': 'AI Business Copilot',
            'tools': tools_list,
            'tools_count': len(tools_list),
        },
    )


@login_required
def mcp_dev_console_view(request):
    """Superuser-only Developer MCP Console inside Django Admin for raw JSON debugging."""
    if not request.user.is_superuser:
        return redirect('/admin/login/?next=' + request.path)

    tools_list = _serialize_tools()
    return render(
        request,
        'admin/mcp_admin/dev_console.html',
        {
            'title': 'Developer MCP Console',
            'tools': tools_list,
            'tools_count': len(tools_list),
        },
    )


@login_required
@require_POST
def mcp_execute_tool_api(request):
    """Execute a specific MCP tool with JSON arguments."""
    if not _is_admin_or_staff(request.user):
        return JsonResponse({'ok': False, 'error': 'Access Denied: Admin or Staff privileges required.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON body'}, status=400)

    tool_name = payload.get('tool', '').strip()
    arguments = payload.get('arguments') or {}
    if not tool_name:
        return JsonResponse({'ok': False, 'error': 'Missing tool name'}, status=400)

    result = execute_tool(tool_name, arguments)
    status_code = 200 if result.get('ok', True) else 400
    return JsonResponse({'tool': tool_name, 'result': result}, status=status_code)


def _route_smart_query(query: str) -> tuple[str, dict[str, Any]]:
    """Deterministic natural-language router to map admin questions to MCP tools."""
    q = query.strip()
    ql = q.lower()

    days_match = re.search(r'(\d+)\s*day', ql)
    days = int(days_match.group(1)) if days_match else 30

    if any(k in ql for k in ('fake seller', 'suspicious seller', 'fraud seller', 'scam seller')):
        return 'detect_suspicious_sellers', {'days': days}

    if any(k in ql for k in ('inappropriate', 'spam', 'review', 'abuse', 'anomal')):
        return 'detect_inappropriate_activity', {'days': days}

    if any(k in ql for k in ('kyc', 'pan ', 'pending verification', 'unverified seller')):
        return 'get_pending_kyc_sellers', {}

    if any(k in ql for k in ('notify', 'alert seller', 'send low stock')):
        return 'notify_low_stock_sellers', {'dry_run': True}

    if any(k in ql for k in ('low stock', 'out of stock', 'stock', 'inventory')):
        return 'get_low_stock_products', {}

    if any(k in ql for k in ('top seller', 'best seller', 'top vendor', 'highest seller')):
        return 'get_top_sellers', {'days': days}

    if any(k in ql for k in ('most selling', 'top selling', 'best selling', 'top item', 'top product')):
        return 'get_top_selling_items', {'days': days}

    if any(k in ql for k in ('sales summary', 'gmv', 'revenue', 'total orders')):
        return 'get_sales_summary', {'days': days}

    if any(k in ql for k in ('stuck', 'delayed', 'late order', 'unshipped')):
        return 'get_delayed_or_stuck_orders', {}

    if any(k in ql for k in ('enquiry', 'enquiries', 'ticket', 'support')):
        return 'get_open_support_enquiries', {}

    if any(k in ql for k in ('return', 'settlement', 'queue', 'pending ops')):
        return 'get_pending_operations_queue', {}

    # Customer 360 lookup if phone, email, order ID, or "customer/lookup/find"
    order_match = re.search(r'(SC[-_A-Z0-9]+)', q, re.IGNORECASE)
    if order_match:
        return 'lookup_customer_360', {'query': order_match.group(1)}

    phone_match = re.search(r'(\+?\d{10,13})', q)
    if phone_match:
        return 'lookup_customer_360', {'query': phone_match.group(1)}

    if any(k in ql for k in ('customer', 'lookup', 'find user', 'order ')):
        cleaned = re.sub(r'\b(lookup|find|customer|user|details|for|about)\b', '', q, flags=re.IGNORECASE).strip()
        if cleaned:
            return 'lookup_customer_360', {'query': cleaned}

    return 'get_sales_summary', {'days': days}


@login_required
@require_POST
def mcp_smart_query_api(request):
    """Route a natural-language admin query to the best matching MCP tool."""
    if not _is_admin_or_staff(request.user):
        return JsonResponse({'ok': False, 'error': 'Access Denied: Admin or Staff privileges required.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON body'}, status=400)

    query = (payload.get('query') or '').strip()
    if not query:
        return JsonResponse({'ok': False, 'error': 'Please enter a query.'}, status=400)

    tool_name, args = _route_smart_query(query)
    result = execute_tool(tool_name, args)
    return JsonResponse({
        'query': query,
        'matched_tool': tool_name,
        'arguments': args,
        'result': result,
    })
