"""
Customer Care, Satisfaction & Operations MCP Tools for StallCart Admin.
Helps admins resolve customer issues fast with 360-degree lookup, stuck-order detection,
open support enquiries, and proactive customer notifications.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Q
from django.utils import timezone

from accounts.models import User, Wallet
from common.models import SupportEnquiry
from common.notification_service import NotificationPayload, send_to_user
from orders.models import Order, ReturnRequest, SellerSettlement, SystemActivityLog

from .registry import ToolParam, register_tool


@register_tool(
    name='lookup_customer_360',
    title='Customer 360° Support Lookup',
    category='customer_care',
    risk_level='read',
    description=(
        'Looks up a customer by phone, email, name, or Order ID (unique_order_id) and returns their profile, '
        'wallet balance, recent orders with tracking, return requests, and support enquiries.'
    ),
    params=[
        ToolParam('query', 'str', 'Customer phone, email, name, or unique_order_id', required=True),
    ],
)
def lookup_customer_360(query: str) -> dict[str, Any]:
    q = query.strip()
    user = None

    # Check if query is an order ID first
    matched_order = Order.objects.filter(
        is_deleted=False, unique_order_id__iexact=q
    ).select_related('user').first()

    if matched_order and matched_order.user:
        user = matched_order.user
    else:
        user = User.objects.filter(
            Q(phone__icontains=q) | Q(email__iexact=q) | Q(full_name__icontains=q)
        ).first()

    if not user and not matched_order:
        return {
            'ok': True,
            'found': False,
            'query': q,
            'summary': f"No customer or order found matching '{q}'.",
        }

    orders_qs = Order.objects.filter(is_deleted=False)
    if user:
        orders_qs = orders_qs.filter(user=user)
    else:
        orders_qs = orders_qs.filter(id=matched_order.id)

    recent_orders = [
        {
            'order_id': o.id,
            'unique_order_id': o.unique_order_id,
            'status': o.status,
            'payment_status': o.payment_status,
            'payment_method': o.payment_method,
            'total_amount': float(o.total_amount),
            'tracking_number': o.tracking_number,
            'courier_name': o.courier_name,
            'created_at': o.created_at.isoformat() if o.created_at else None,
        }
        for o in orders_qs.order_by('-created_at')[:10]
    ]

    returns = []
    enquiries = []
    wallet_balance = 0.0

    if user:
        wallet = Wallet.objects.filter(user=user, is_deleted=False).first()
        wallet_balance = float(wallet.balance) if wallet else 0.0

        returns = [
            {
                'return_id': r.id,
                'order_id': r.order_item.order.unique_order_id,
                'product': r.order_item.product.name,
                'status': r.status,
                'refund_status': r.refund_status,
                'refund_amount': float(r.refund_amount or 0),
                'reason': r.reason,
                'created_at': r.created_at.isoformat() if r.created_at else None,
            }
            for r in ReturnRequest.objects.filter(user=user, is_deleted=False)
            .select_related('order_item__order', 'order_item__product')
            .order_by('-created_at')[:10]
        ]

        enquiries = [
            {
                'enquiry_id': e.id,
                'phone': e.phone,
                'message': e.message,
                'is_resolved': e.is_resolved,
                'resolved_notes': e.resolved_notes,
                'created_at': e.created_at.isoformat() if e.created_at else None,
            }
            for e in SupportEnquiry.objects.filter(phone__icontains=user.phone[-10:]).order_by('-created_at')[:10]
        ]

    profile = (
        {
            'user_id': user.id,
            'full_name': user.full_name,
            'phone': user.phone,
            'email': user.email,
            'role': user.role,
            'is_verified': user.is_verified,
            'wallet_balance': wallet_balance,
        }
        if user
        else {
            'guest_email': matched_order.guest_email,
            'guest_phone': matched_order.guest_phone,
        }
    )

    return {
        'found': True,
        'profile': profile,
        'recent_orders': recent_orders,
        'return_requests': returns,
        'support_enquiries': enquiries,
        'summary': (
            f"Customer 360° loaded: {len(recent_orders)} recent orders, "
            f"{len(returns)} return requests, {len(enquiries)} support enquiries."
        ),
    }


@register_tool(
    name='get_delayed_or_stuck_orders',
    title='Delayed / Stuck Customer Orders',
    category='customer_care',
    risk_level='read',
    description='Finds orders stuck in pending/confirmed/processing/failed-pickup beyond threshold hours so support can intervene proactively.',
    params=[
        ToolParam('hours_threshold', 'int', 'Minimum age in hours to consider stuck', default=48),
        ToolParam('limit', 'int', 'Maximum orders to return', default=30),
    ],
)
def get_delayed_or_stuck_orders(hours_threshold: int = 48, limit: int = 30) -> dict[str, Any]:
    hours_threshold = max(1, min(hours_threshold, 720))
    limit = max(1, min(limit, 100))
    cutoff = timezone.now() - timedelta(hours=hours_threshold)

    stuck_statuses = ['pending', 'confirmed', 'processing', 'courier_failed_pickup', 'seller_unresponsive']
    qs = (
        Order.objects.filter(
            is_deleted=False,
            status__in=stuck_statuses,
            created_at__lte=cutoff,
        )
        .select_related('user')
        .order_by('created_at')[:limit]
    )

    now = timezone.now()
    orders = []
    for o in qs:
        age_hours = round((now - o.created_at).total_seconds() / 3600, 1)
        orders.append({
            'order_id': o.id,
            'unique_order_id': o.unique_order_id,
            'customer_name': o.user.full_name if o.user else 'Guest',
            'customer_phone': o.user.phone if o.user else o.guest_phone,
            'status': o.status,
            'payment_status': o.payment_status,
            'total_amount': float(o.total_amount),
            'age_hours': age_hours,
            'tracking_number': o.tracking_number,
            'courier_name': o.courier_name,
        })

    return {
        'hours_threshold': hours_threshold,
        'count': len(orders),
        'orders': orders,
        'summary': f"Found {len(orders)} order(s) stuck/unshipped for >= {hours_threshold} hours.",
    }


@register_tool(
    name='get_open_support_enquiries',
    title='Open Customer Support Enquiries',
    category='customer_care',
    risk_level='read',
    description='Lists unresolved SupportEnquiry tickets with customer context.',
    params=[
        ToolParam('include_resolved', 'bool', 'Include resolved enquiries too', default=False),
        ToolParam('limit', 'int', 'Maximum enquiries to return', default=30),
    ],
)
def get_open_support_enquiries(include_resolved: bool = False, limit: int = 30) -> dict[str, Any]:
    limit = max(1, min(limit, 100))
    qs = SupportEnquiry.objects.all()
    if not include_resolved:
        qs = qs.filter(is_resolved=False)

    enquiries = [
        {
            'enquiry_id': e.id,
            'name': e.name,
            'phone': e.phone,
            'message': e.message,
            'is_resolved': e.is_resolved,
            'resolved_notes': e.resolved_notes,
            'created_at': e.created_at.isoformat() if e.created_at else None,
        }
        for e in qs.order_by('-created_at')[:limit]
    ]

    return {
        'count': len(enquiries),
        'enquiries': enquiries,
        'summary': f"Found {len(enquiries)} {'total' if include_resolved else 'open'} support enquiry(ies).",
    }


@register_tool(
    name='get_pending_operations_queue',
    title='Pending Returns & Settlements Queue',
    category='customer_care',
    risk_level='read',
    description='Surfaces pending ReturnRequests and pending/failed SellerSettlements needing admin action.',
    params=[
        ToolParam('limit', 'int', 'Max items per queue', default=25),
    ],
)
def get_pending_operations_queue(limit: int = 25) -> dict[str, Any]:
    limit = max(1, min(limit, 100))

    pending_returns = [
        {
            'return_id': r.id,
            'order_id': r.order_item.order.unique_order_id,
            'customer_phone': r.user.phone,
            'product': r.order_item.product.name,
            'status': r.status,
            'refund_status': r.refund_status,
            'refund_amount': float(r.refund_amount or 0),
            'reason': r.reason,
            'created_at': r.created_at.isoformat() if r.created_at else None,
        }
        for r in ReturnRequest.objects.filter(
            is_deleted=False,
            status__in=['requested', 'approved', 'pickup_scheduled', 'picked_up', 'received', 'refund_initiated'],
        )
        .select_related('user', 'order_item__order', 'order_item__product')
        .order_by('created_at')[:limit]
    ]

    pending_settlements = [
        {
            'settlement_id': s.settlement_id,
            'seller_shop': s.seller.shop_name,
            'amount': float(s.amount),
            'status': s.status,
            'created_at': s.created_at.isoformat() if s.created_at else None,
        }
        for s in SellerSettlement.objects.filter(
            is_deleted=False, status__in=['pending', 'failed']
        )
        .select_related('seller')
        .order_by('created_at')[:limit]
    ]

    return {
        'pending_returns_count': len(pending_returns),
        'pending_returns': pending_returns,
        'pending_settlements_count': len(pending_settlements),
        'pending_settlements': pending_settlements,
        'summary': (
            f"Operations queue: {len(pending_returns)} active return request(s), "
            f"{len(pending_settlements)} pending/failed seller settlement(s)."
        ),
    }


@register_tool(
    name='notify_customer_order_update',
    title='Send Customer Care Order Update',
    category='customer_care',
    risk_level='action',
    description=(
        'Sends a proactive support/tracking/apology update to a customer for a specific Order ID via FCM push and/or email. '
        'Defaults to dry_run=True to preview before sending.'
    ),
    params=[
        ToolParam('order_id', 'str', 'Order unique_order_id (e.g. SC-...) or numeric ID', required=True),
        ToolParam('title', 'str', 'Notification / Email subject', required=True),
        ToolParam('message', 'str', 'Helpful message to the customer', required=True),
        ToolParam('channel', 'str', 'Notification channel: push, email, or both', default='both', choices=['push', 'email', 'both']),
        ToolParam('dry_run', 'bool', 'Preview only without sending (set False to actually send)', default=True),
    ],
)
def notify_customer_order_update(
    order_id: str,
    title: str,
    message: str,
    channel: str = 'both',
    dry_run: bool = True,
) -> dict[str, Any]:
    order = Order.objects.filter(is_deleted=False, unique_order_id__iexact=order_id).select_related('user').first()
    if not order and order_id.isdigit():
        order = Order.objects.filter(is_deleted=False, id=int(order_id)).select_related('user').first()

    if not order:
        return {'ok': False, 'error': f"Order '{order_id}' not found."}

    recipient_email = (order.user.email if order.user else None) or order.guest_email
    recipient_name = (order.user.full_name if order.user else None) or 'Customer'

    result = {
        'dry_run': dry_run,
        'unique_order_id': order.unique_order_id,
        'recipient_name': recipient_name,
        'recipient_email': recipient_email,
        'channel': channel,
        'title': title,
        'message': message,
        'push_sent': 0,
        'email_sent': False,
    }

    if not dry_run:
        if channel in ('push', 'both') and order.user:
            try:
                push_res = send_to_user(
                    order.user,
                    NotificationPayload(
                        title=title[:80],
                        body=message[:180],
                        click_action=f'/orders/detail/{order.unique_order_id}/',
                        tag=f'support-{order.unique_order_id}',
                        data={'type': 'customer_support_update', 'order_id': order.unique_order_id},
                    ),
                )
                result['push_sent'] = push_res.get('sent', 0)
            except Exception as exc:
                result['push_error'] = str(exc)

        if channel in ('email', 'both') and recipient_email:
            try:
                send_mail(
                    subject=f"[StallCart Support] {title} (Order #{order.unique_order_id})",
                    message=f"Hi {recipient_name},\n\n{message}\n\nOrder ID: {order.unique_order_id}\nCurrent Status: {order.get_status_display()}\n\n— StallCart Customer Care",
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@stallcart.in'),
                    recipient_list=[recipient_email],
                    fail_silently=False,
                )
                result['email_sent'] = True
            except Exception as exc:
                result['email_error'] = str(exc)

        SystemActivityLog.objects.create(
            event_type='admin_mcp_customer_notify',
            order=order,
            user=order.user,
            status='success',
            description=f"Sent customer care update ({channel}) for order {order.unique_order_id}: {title}",
            metadata={'channel': channel, 'title': title},
        )

    mode_label = 'DRY RUN PREVIEW' if dry_run else 'SENT'
    result['summary'] = f"[{mode_label}] Customer update for Order {order.unique_order_id} ({recipient_name})."
    return result
