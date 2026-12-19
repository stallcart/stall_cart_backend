"""
Sales & Revenue Analytics MCP Tools for StallCart Admin.
Read-only queries against Order, OrderItem, Product, and SellerProfile.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from items.models import Product, SellerProfile
from orders.models import Order, OrderItem

from .registry import ToolParam, register_tool

EXCLUDED_ORDER_STATUSES = {
    'cancelled',
    'returned',
    'returned_to_source',
    'refund_initiated',
    'refunded',
    'seller_unresponsive',
}


def _dec(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, Decimal):
        return float(round(val, 2))
    return float(val)


@register_tool(
    name='get_top_selling_items',
    title='Top Selling Items',
    category='analytics',
    risk_level='read',
    description='Returns the most-selling products ranked by units sold and revenue over a given number of days.',
    params=[
        ToolParam('days', 'int', 'Lookback window in days (1-365)', default=30),
        ToolParam('limit', 'int', 'Maximum number of products to return', default=10),
        ToolParam('category_id', 'int', 'Optional Category ID filter', default=None),
    ],
)
def get_top_selling_items(days: int = 30, limit: int = 10, category_id: int | None = None) -> dict[str, Any]:
    days = max(1, min(days, 365))
    limit = max(1, min(limit, 100))
    since = timezone.now() - timedelta(days=days)

    qs = (
        OrderItem.objects.filter(
            is_deleted=False,
            order__is_deleted=False,
            order__created_at__gte=since,
        )
        .exclude(order__status__in=EXCLUDED_ORDER_STATUSES)
        .exclude(status__in=EXCLUDED_ORDER_STATUSES)
    )
    if category_id:
        qs = qs.filter(product__category_id=category_id)

    rows = (
        qs.values(
            'product_id',
            'product__name',
            'product__sku',
            'product__category__name',
            'product__price',
            'product__stock',
            'seller__id',
            'seller__shop_name',
        )
        .annotate(
            units_sold=Sum('quantity'),
            gross_revenue=Sum('total'),
            order_count=Count('order_id', distinct=True),
        )
        .order_by('-units_sold', '-gross_revenue')[:limit]
    )

    items = [
        {
            'product_id': r['product_id'],
            'name': r['product__name'],
            'sku': r['product__sku'],
            'category': r['product__category__name'] or 'Uncategorized',
            'seller_id': r['seller__id'],
            'seller_shop': r['seller__shop_name'],
            'current_price': _dec(r['product__price']),
            'current_stock': r['product__stock'],
            'units_sold': r['units_sold'] or 0,
            'gross_revenue': _dec(r['gross_revenue']),
            'order_count': r['order_count'] or 0,
        }
        for r in rows
    ]

    return {
        'window_days': days,
        'count': len(items),
        'items': items,
        'summary': f"Found {len(items)} top-selling items in the last {days} days.",
    }


@register_tool(
    name='get_top_sellers',
    title='Top Performing Sellers',
    category='analytics',
    risk_level='read',
    description='Ranks sellers by GMV revenue or units sold, including delivered rate, cancellation rate, and rating.',
    params=[
        ToolParam('days', 'int', 'Lookback window in days (1-365)', default=30),
        ToolParam('limit', 'int', 'Maximum number of sellers to return', default=10),
        ToolParam('sort_by', 'str', 'Sort metric: revenue or units', default='revenue', choices=['revenue', 'units']),
    ],
)
def get_top_sellers(days: int = 30, limit: int = 10, sort_by: str = 'revenue') -> dict[str, Any]:
    days = max(1, min(days, 365))
    limit = max(1, min(limit, 100))
    since = timezone.now() - timedelta(days=days)

    rows = (
        OrderItem.objects.filter(
            is_deleted=False,
            order__is_deleted=False,
            order__created_at__gte=since,
            seller__isnull=False,
        )
        .values('seller_id', 'seller__shop_name', 'seller__is_verified', 'seller__rating')
        .annotate(
            total_items=Count('id'),
            active_units=Sum('quantity', filter=~Q(status__in=EXCLUDED_ORDER_STATUSES)),
            gross_revenue=Sum('total', filter=~Q(status__in=EXCLUDED_ORDER_STATUSES)),
            delivered_items=Count('id', filter=Q(status='delivered')),
            cancelled_or_rto=Count('id', filter=Q(status__in=['cancelled', 'returned', 'returned_to_source', 'seller_unresponsive'])),
            distinct_orders=Count('order_id', distinct=True),
        )
    )

    order_field = '-gross_revenue' if sort_by == 'revenue' else '-active_units'
    rows = rows.order_by(order_field)[:limit]

    sellers = []
    for r in rows:
        total_items = r['total_items'] or 0
        cancel_rate = round((r['cancelled_or_rto'] / total_items) * 100, 1) if total_items else 0.0
        sellers.append({
            'seller_id': r['seller_id'],
            'shop_name': r['seller__shop_name'],
            'is_verified': r['seller__is_verified'],
            'rating': _dec(r['seller__rating']),
            'distinct_orders': r['distinct_orders'] or 0,
            'units_sold': r['active_units'] or 0,
            'gross_revenue': _dec(r['gross_revenue']),
            'delivered_items': r['delivered_items'] or 0,
            'cancel_or_return_rate_pct': cancel_rate,
        })

    return {
        'window_days': days,
        'sort_by': sort_by,
        'count': len(sellers),
        'sellers': sellers,
        'summary': f"Ranked top {len(sellers)} sellers by {sort_by} over the last {days} days.",
    }


@register_tool(
    name='get_sales_summary',
    title='Platform Sales Summary',
    category='analytics',
    risk_level='read',
    description='Returns overall GMV, order counts by status, payment method split, and cancellation/return rates.',
    params=[
        ToolParam('days', 'int', 'Lookback window in days (1-365)', default=30),
    ],
)
def get_sales_summary(days: int = 30) -> dict[str, Any]:
    days = max(1, min(days, 365))
    since = timezone.now() - timedelta(days=days)

    orders = Order.objects.filter(is_deleted=False, created_at__gte=since)
    total_orders = orders.count()

    valid_orders = orders.exclude(status__in=EXCLUDED_ORDER_STATUSES)
    gmv = valid_orders.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')
    valid_count = valid_orders.count()
    aov = round(float(gmv) / valid_count, 2) if valid_count else 0.0

    by_status = list(
        orders.values('status').annotate(count=Count('id'), amount=Sum('total_amount')).order_by('-count')
    )
    for row in by_status:
        row['amount'] = _dec(row['amount'])

    by_payment = list(
        orders.values('payment_method').annotate(count=Count('id'), amount=Sum('total_amount')).order_by('-count')
    )
    for row in by_payment:
        row['amount'] = _dec(row['amount'])

    active_products = Product.objects.filter(is_deleted=False, is_active=True, status='published').count()
    active_sellers = SellerProfile.objects.filter(is_deleted=False, is_active=True).count()

    return {
        'window_days': days,
        'total_orders': total_orders,
        'valid_orders': valid_count,
        'gmv': _dec(gmv),
        'average_order_value': aov,
        'active_published_products': active_products,
        'active_sellers': active_sellers,
        'status_breakdown': by_status,
        'payment_breakdown': by_payment,
        'summary': f"Last {days} days: {total_orders} total orders, {valid_count} valid orders, GMV ₹{_dec(gmv):,.2f}, AOV ₹{aov:,.2f}.",
    }
