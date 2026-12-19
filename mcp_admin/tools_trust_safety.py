"""
Trust, Safety & Fraud Detection MCP Tools for StallCart Admin.
Detects potential fake sellers, KYC gaps, pricing anomalies, review spam, and suspicious order/system activity.
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from django.db.models import Count, F, Q
from django.utils import timezone

from items.models import Product, ProductReview, SellerProfile, SellerReview
from orders.models import Order, OrderItem, SystemActivityLog

from .registry import ToolParam, register_tool

SPAM_PATTERNS = re.compile(
    r'\b(whatsapp|telegram|scam|fraud|fake|contact me on|call me|free money|http://|https://|bit\.ly)\b',
    re.IGNORECASE,
)


@register_tool(
    name='detect_suspicious_sellers',
    title='Detect Fake / Suspicious Sellers',
    category='trust_safety',
    risk_level='read',
    description=(
        'Scans SellerProfile, Product, OrderItem, and Reviews to score and flag potentially fake or risky sellers '
        '(unverified/rejected PAN with active listings, duplicate bank/GST accounts, high unresponsive/cancel rates, '
        'pricing below cost or extreme discounts, and unverified review bursts).'
    ),
    params=[
        ToolParam('days', 'int', 'Lookback window for order/review signals (1-365)', default=60),
        ToolParam('min_risk_score', 'int', 'Minimum risk score (0-100) to include', default=20),
    ],
)
def detect_suspicious_sellers(days: int = 60, min_risk_score: int = 20) -> dict[str, Any]:
    days = max(1, min(days, 365))
    since = timezone.now() - timedelta(days=days)

    sellers = SellerProfile.objects.filter(is_deleted=False).select_related('user')

    # Pre-compute duplicate bank accounts and GST numbers
    dup_accounts = set(
        SellerProfile.objects.filter(is_deleted=False)
        .exclude(account_number__isnull=True)
        .exclude(account_number='')
        .values('account_number')
        .annotate(c=Count('id'))
        .filter(c__gt=1)
        .values_list('account_number', flat=True)
    )
    dup_gsts = set(
        SellerProfile.objects.filter(is_deleted=False)
        .exclude(gst_number__isnull=True)
        .exclude(gst_number='')
        .values('gst_number')
        .annotate(c=Count('id'))
        .filter(c__gt=1)
        .values_list('gst_number', flat=True)
    )

    flagged = []
    for seller in sellers:
        score = 0
        reasons: list[str] = []

        published_count = Product.objects.filter(
            seller=seller, is_deleted=False, is_active=True, status='published'
        ).count()

        # 1. KYC / PAN mismatches
        if seller.pan_verification_status == 'rejected' and published_count > 0:
            score += 40
            reasons.append(f'PAN rejected but has {published_count} published products')
        elif not seller.is_verified and published_count > 0:
            score += 25
            reasons.append(f'Unverified seller with {published_count} published products')

        if not seller.user.is_verified:
            score += 15
            reasons.append('Owner user account phone/email not verified')

        # 2. Duplicate bank account or GST across different sellers
        if seller.account_number and seller.account_number in dup_accounts:
            score += 35
            reasons.append('Duplicate bank account number shared with another seller')
        if seller.gst_number and seller.gst_number in dup_gsts:
            score += 30
            reasons.append('Duplicate GST number shared with another seller')

        # 3. Order fulfillment & unresponsive rate
        item_stats = OrderItem.objects.filter(
            seller=seller, is_deleted=False, created_at__gte=since
        ).aggregate(
            total=Count('id'),
            unresponsive=Count('id', filter=Q(status='seller_unresponsive')),
            cancelled_rto=Count('id', filter=Q(status__in=['cancelled', 'returned_to_source', 'courier_failed_pickup'])),
        )
        total_items = item_stats['total'] or 0
        if total_items >= 3:
            unresp_rate = (item_stats['unresponsive'] or 0) / total_items
            bad_rate = (item_stats['cancelled_rto'] or 0) / total_items
            if unresp_rate >= 0.2:
                score += 30
                reasons.append(f"High seller_unresponsive rate: {unresp_rate:.0%} ({item_stats['unresponsive']}/{total_items})")
            if bad_rate >= 0.35:
                score += 20
                reasons.append(f"High cancel/RTO/failed-pickup rate: {bad_rate:.0%}")

        # 4. Pricing anomalies (below cost or >=90% discount)
        weird_prices = Product.objects.filter(
            seller=seller, is_deleted=False, status='published'
        ).filter(
            Q(cost_price__isnull=False, price__lt=F('cost_price')) | Q(discount_percent__gte=90)
        ).count()
        if weird_prices > 0:
            score += 20
            reasons.append(f'{weird_prices} published product(s) priced below cost or >=90% discount')

        # 5. Unverified-purchase review bursts
        unverified_5star = SellerReview.objects.filter(
            seller=seller, is_deleted=False, is_verified_purchase=False, rating=5, created_at__gte=since
        ).count()
        if unverified_5star >= 5:
            score += 20
            reasons.append(f'{unverified_5star} unverified-purchase 5-star seller reviews in {days}d')

        if score >= min_risk_score:
            flagged.append({
                'seller_id': seller.id,
                'shop_name': seller.shop_name,
                'owner_phone': seller.user.phone,
                'owner_email': seller.user.email,
                'is_verified': seller.is_verified,
                'pan_status': seller.pan_verification_status,
                'published_products': published_count,
                'risk_score': min(score, 100),
                'reasons': reasons,
            })

    flagged.sort(key=lambda x: x['risk_score'], reverse=True)
    return {
        'window_days': days,
        'min_risk_score': min_risk_score,
        'flagged_count': len(flagged),
        'sellers': flagged,
        'summary': f"Scanned {sellers.count()} sellers; flagged {len(flagged)} with risk score >= {min_risk_score}.",
    }


@register_tool(
    name='detect_inappropriate_activity',
    title='Detect Inappropriate / Suspicious Activity',
    category='trust_safety',
    risk_level='read',
    description=(
        'Detects suspicious reviews (spam/links/contact solicitation), high-cancellation/failed-payment customer accounts, '
        'and recent SystemActivityLog error/warning spikes.'
    ),
    params=[
        ToolParam('days', 'int', 'Lookback window in days (1-180)', default=30),
        ToolParam('limit', 'int', 'Max items per category', default=20),
    ],
)
def detect_inappropriate_activity(days: int = 30, limit: int = 20) -> dict[str, Any]:
    days = max(1, min(days, 180))
    limit = max(1, min(limit, 100))
    since = timezone.now() - timedelta(days=days)

    # 1. Suspicious product reviews
    flagged_reviews = []
    recent_reviews = ProductReview.objects.filter(
        is_deleted=False, created_at__gte=since
    ).select_related('product', 'user').order_by('-created_at')[:300]

    for rev in recent_reviews:
        text = f"{rev.title or ''} {rev.review or ''}"
        match = SPAM_PATTERNS.search(text)
        if match:
            flagged_reviews.append({
                'review_id': rev.id,
                'product_id': rev.product_id,
                'product_name': rev.product.name,
                'user_phone': rev.user.phone,
                'rating': rev.rating,
                'is_verified_purchase': rev.is_verified_purchase,
                'matched_keyword': match.group(0),
                'snippet': text.strip()[:140],
            })
            if len(flagged_reviews) >= limit:
                break

    # 2. High-cancellation or repeated failed-payment customers
    suspicious_buyers = list(
        Order.objects.filter(is_deleted=False, created_at__gte=since, user__isnull=False)
        .values('user_id', 'user__full_name', 'user__phone')
        .annotate(
            total_orders=Count('id'),
            cancelled=Count('id', filter=Q(status='cancelled')),
            failed_payments=Count('id', filter=Q(payment_status='failed')),
        )
        .filter(Q(cancelled__gte=3) | Q(failed_payments__gte=3))
        .order_by('-cancelled', '-failed_payments')[:limit]
    )

    # 3. SystemActivityLog errors/warnings
    system_anomalies = list(
        SystemActivityLog.objects.filter(
            is_deleted=False, created_at__gte=since
        )
        .filter(Q(status__icontains='fail') | Q(status__icontains='error') | Q(event_type__icontains='error'))
        .values('id', 'event_type', 'status', 'description', 'created_at')
        .order_by('-created_at')[:limit]
    )
    for row in system_anomalies:
        row['created_at'] = row['created_at'].isoformat() if row['created_at'] else None

    return {
        'window_days': days,
        'flagged_reviews': flagged_reviews,
        'suspicious_buyers': suspicious_buyers,
        'system_anomalies': system_anomalies,
        'summary': (
            f"Last {days}d: {len(flagged_reviews)} suspicious reviews, "
            f"{len(suspicious_buyers)} high-cancel/failed-payment buyers, "
            f"{len(system_anomalies)} system error/failure logs."
        ),
    }


@register_tool(
    name='get_pending_kyc_sellers',
    title='Pending Seller KYC & Verifications',
    category='trust_safety',
    risk_level='read',
    description='Lists sellers awaiting PAN/shop verification or missing bank payout details.',
    params=[
        ToolParam('limit', 'int', 'Maximum number of sellers to return', default=25),
    ],
)
def get_pending_kyc_sellers(limit: int = 25) -> dict[str, Any]:
    limit = max(1, min(limit, 100))
    qs = (
        SellerProfile.objects.filter(is_deleted=False)
        .filter(
            Q(is_verified=False)
            | ~Q(pan_verification_status='verified')
            | Q(account_number__isnull=True)
            | Q(account_number='')
        )
        .select_related('user')
        .order_by('-created_at')[:limit]
    )

    sellers = [
        {
            'seller_id': s.id,
            'shop_name': s.shop_name,
            'owner_name': s.user.full_name,
            'phone': s.phone or s.user.phone,
            'is_verified': s.is_verified,
            'pan_status': s.pan_verification_status,
            'has_bank_details': bool(s.account_number and s.ifsc_code),
            'created_at': s.created_at.isoformat() if s.created_at else None,
        }
        for s in qs
    ]

    return {
        'count': len(sellers),
        'sellers': sellers,
        'summary': f"Found {len(sellers)} seller(s) with pending KYC, PAN, or bank details.",
    }
