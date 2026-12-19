"""
Inventory & Low-Stock Alert MCP Tools for StallCart Admin.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.db.models import F

from common.notification_service import NotificationPayload, send_to_user
from items.models import Product, ProductVariant, SellerProfile
from orders.models import SystemActivityLog

from .registry import ToolParam, register_tool


def _collect_low_stock_by_seller(
    threshold_override: int | None = None,
    seller_ids: list[int] | None = None,
    include_out_of_stock: bool = True,
    limit: int = 100,
) -> dict[int, dict[str, Any]]:
    prod_qs = Product.objects.filter(
        is_deleted=False,
        is_active=True,
        status__in=['published', 'out_of_stock'],
        seller__isnull=False,
    ).select_related('seller', 'seller__user')

    if seller_ids:
        prod_qs = prod_qs.filter(seller_id__in=seller_ids)

    if threshold_override is not None:
        prod_qs = prod_qs.filter(stock__lte=threshold_override)
    else:
        prod_qs = prod_qs.filter(stock__lte=F('low_stock_threshold'))

    if not include_out_of_stock:
        prod_qs = prod_qs.filter(stock__gt=0)

    grouped: dict[int, dict[str, Any]] = defaultdict(lambda: {
        'seller_id': None,
        'shop_name': '',
        'owner_email': '',
        'owner_phone': '',
        'user_obj': None,
        'items': [],
    })

    for p in prod_qs.order_by('stock')[:limit]:
        entry = grouped[p.seller_id]
        entry['seller_id'] = p.seller_id
        entry['shop_name'] = p.seller.shop_name
        entry['owner_email'] = p.seller.user.email
        entry['owner_phone'] = p.seller.phone or p.seller.user.phone
        entry['user_obj'] = p.seller.user
        entry['items'].append({
            'type': 'product',
            'product_id': p.id,
            'name': p.name,
            'sku': p.sku,
            'stock': p.stock,
            'threshold': threshold_override if threshold_override is not None else p.low_stock_threshold,
        })

    # Also check ProductVariant low stock
    var_threshold = threshold_override if threshold_override is not None else 5
    var_qs = ProductVariant.objects.filter(
        is_deleted=False,
        is_active=True,
        product__is_deleted=False,
        product__is_active=True,
        product__seller__isnull=False,
        stock__lte=var_threshold,
    ).select_related('product', 'product__seller', 'product__seller__user')

    if seller_ids:
        var_qs = var_qs.filter(product__seller_id__in=seller_ids)
    if not include_out_of_stock:
        var_qs = var_qs.filter(stock__gt=0)

    for v in var_qs.order_by('stock')[:limit]:
        seller = v.product.seller
        entry = grouped[seller.id]
        entry['seller_id'] = seller.id
        entry['shop_name'] = seller.shop_name
        entry['owner_email'] = seller.user.email
        entry['owner_phone'] = seller.phone or seller.user.phone
        entry['user_obj'] = seller.user
        entry['items'].append({
            'type': 'variant',
            'product_id': v.product_id,
            'variant_id': v.id,
            'name': f"{v.product.name} ({v.size_value or ''} {v.color or ''})".strip(),
            'sku': v.sku,
            'stock': v.stock,
            'threshold': var_threshold,
        })

    return grouped


@register_tool(
    name='get_low_stock_products',
    title='Low Stock Products & Variants',
    category='inventory',
    risk_level='read',
    description='Finds published products and active variants whose stock is at or below threshold, grouped by seller.',
    params=[
        ToolParam('threshold_override', 'int', 'Optional stock threshold override (uses product low_stock_threshold if empty)', default=None),
        ToolParam('seller_id', 'int', 'Optional Seller ID filter', default=None),
        ToolParam('include_out_of_stock', 'bool', 'Include 0-stock items', default=True),
        ToolParam('limit', 'int', 'Maximum items to scan', default=50),
    ],
)
def get_low_stock_products(
    threshold_override: int | None = None,
    seller_id: int | None = None,
    include_out_of_stock: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    limit = max(1, min(limit, 200))
    seller_ids = [seller_id] if seller_id else None
    grouped = _collect_low_stock_by_seller(
        threshold_override=threshold_override,
        seller_ids=seller_ids,
        include_out_of_stock=include_out_of_stock,
        limit=limit,
    )

    sellers_out = []
    total_items = 0
    for data in grouped.values():
        total_items += len(data['items'])
        sellers_out.append({
            'seller_id': data['seller_id'],
            'shop_name': data['shop_name'],
            'owner_phone': data['owner_phone'],
            'owner_email': data['owner_email'],
            'low_stock_count': len(data['items']),
            'items': data['items'],
        })

    sellers_out.sort(key=lambda x: x['low_stock_count'], reverse=True)
    return {
        'seller_count': len(sellers_out),
        'total_low_stock_items': total_items,
        'sellers': sellers_out,
        'summary': f"Found {total_items} low-stock product/variant(s) across {len(sellers_out)} seller(s).",
    }


@register_tool(
    name='notify_low_stock_sellers',
    title='Notify Sellers of Low Stock',
    category='inventory',
    risk_level='action',
    description=(
        'Notifies sellers with low-stock items via FCM push notification and/or email. '
        'Defaults to dry_run=True to preview recipients before actually sending.'
    ),
    params=[
        ToolParam('seller_ids', 'list', 'Optional comma-separated Seller IDs (empty = all affected sellers)', default=None),
        ToolParam('threshold_override', 'int', 'Optional stock threshold override', default=None),
        ToolParam('channel', 'str', 'Notification channel: push, email, or both', default='both', choices=['push', 'email', 'both']),
        ToolParam('dry_run', 'bool', 'Preview only without sending (set False to actually notify)', default=True),
    ],
)
def notify_low_stock_sellers(
    seller_ids: list[str | int] | None = None,
    threshold_override: int | None = None,
    channel: str = 'both',
    dry_run: bool = True,
) -> dict[str, Any]:
    parsed_ids = [int(x) for x in seller_ids] if seller_ids else None
    grouped = _collect_low_stock_by_seller(
        threshold_override=threshold_override,
        seller_ids=parsed_ids,
        include_out_of_stock=True,
        limit=200,
    )

    results = []
    for seller_id, data in grouped.items():
        items = data['items']
        top_names = ', '.join(f"{i['name']} ({i['stock']} left)" for i in items[:3])
        extra = f" +{len(items) - 3} more" if len(items) > 3 else ""
        msg_body = f"Low stock alert for {data['shop_name']}: {top_names}{extra}. Please restock soon."

        record = {
            'seller_id': seller_id,
            'shop_name': data['shop_name'],
            'low_stock_count': len(items),
            'preview_message': msg_body,
            'push_sent': 0,
            'email_sent': False,
        }

        if not dry_run:
            user = data['user_obj']
            if channel in ('push', 'both') and user:
                try:
                    push_res = send_to_user(
                        user,
                        NotificationPayload(
                            title='⚠️ Low Stock Alert — StallCart',
                            body=msg_body[:180],
                            click_action='/items/seller/dashboard/',
                            tag=f'low-stock-{seller_id}',
                            data={'type': 'low_stock_alert', 'seller_id': seller_id},
                        ),
                    )
                    record['push_sent'] = push_res.get('sent', 0)
                except Exception as exc:
                    record['push_error'] = str(exc)

            if channel in ('email', 'both') and data['owner_email']:
                try:
                    lines = "\n".join(
                        f"- {i['name']} (SKU: {i['sku']}): {i['stock']} left (threshold: {i['threshold']})"
                        for i in items[:20]
                    )
                    send_mail(
                        subject=f"[StallCart] Low Stock Alert ({len(items)} items) — {data['shop_name']}",
                        message=f"Hello {data['shop_name']},\n\nThe following items are running low on stock:\n\n{lines}\n\nPlease update inventory in your Seller Dashboard.\n\n— StallCart Admin",
                        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@stallcart.in'),
                        recipient_list=[data['owner_email']],
                        fail_silently=False,
                    )
                    record['email_sent'] = True
                except Exception as exc:
                    record['email_error'] = str(exc)

        results.append(record)

    if not dry_run and results:
        SystemActivityLog.objects.create(
            event_type='admin_mcp_low_stock_notify',
            status='success',
            description=f"Sent low-stock alerts ({channel}) to {len(results)} seller(s).",
            metadata={'seller_ids': [r['seller_id'] for r in results], 'channel': channel},
        )

    mode_label = 'DRY RUN PREVIEW' if dry_run else 'SENT'
    return {
        'dry_run': dry_run,
        'channel': channel,
        'sellers_targeted': len(results),
        'results': results,
        'summary': f"[{mode_label}] Low-stock alert prepared for {len(results)} seller(s) via {channel}.",
    }
