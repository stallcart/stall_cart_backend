# orders/views.py
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_POST, require_GET
from django.db import transaction, models
from django.utils import timezone
from django.template.loader import render_to_string
from django.contrib.auth import get_user_model
import razorpay
import json
import logging
from decimal import Decimal
from io import BytesIO
from common.decorators import *
from .models import Order, OrderItem, ReturnRequest, OrderStatusLog, OrderReturnImage, SellerSettlement, SHIPROCKET_STATUS_MAP
from items.models import Product, SellerProfile
from delivery.models import DeliveryPartner
from django.conf import settings
import hmac, hashlib, json
from django.views.decorators.csrf import csrf_exempt
logger = logging.getLogger(__name__)
User = get_user_model()

from common.notification_service import (
    notify_order_placed,
    notify_order_shipped,
    notify_order_out_for_delivery,
    notify_order_delivered
)

# ==================== RAZORPAY CLIENT ====================
razorpay_client = razorpay.Client(auth=(
    settings.RAZORPAY_KEY_ID,
    settings.RAZORPAY_KEY_SECRET
))

def get_friendly_remark(status, remarks):
    """
    Returns a customer-friendly description for the timeline status log.
    If the remark is a developer/system debug string or empty, we return a professional status description.
    """
    remarks_lower = (remarks or "").lower()
    
    # Check if the remark is system-generated / debug
    is_system = (
        not remarks
        or "automatically updated" in remarks_lower
        or "automatic synchronization" in remarks_lower
        or "automatically synced" in remarks_lower
        or "overall status updated" in remarks_lower
        or "automatically pushed" in remarks_lower
        or "failed to auto-push" in remarks_lower
        or "sent manual awb" in remarks_lower
        or "awaiting tracking" in remarks_lower
    )
    
    if is_system:
        # Return friendly status defaults
        friendly_defaults = {
            'pending': 'Your order has been placed successfully.',
            'confirmed': 'Your order has been confirmed by the seller.',
            'processing': 'Your order is being packed and prepared for pickup.',
            'shipped': 'Your package is in transit with our courier partner.',
            'out_for_delivery': 'Your package is out for delivery and will reach you today.',
            'delivered': 'Your package has been delivered successfully.',
            'cancelled': 'Your order has been cancelled.',
            'returned_to_source': 'Your package is returning to the source (RTO).',
            'returned': 'The return was completed successfully.',
            'refund_initiated': 'Refund has been initiated for your order.',
            'refunded': 'Refund has been successfully credited.',
            'courier_failed_pickup': 'Courier partner failed to pick up your package. Refund has been initiated to your source account (should reflect within 3-5 business days).',
            'seller_unresponsive': 'Seller did not proceed with fulfilling your order. Refund has been initiated to your source account (should reflect within 3-5 business days).',
        }
        return friendly_defaults.get(status, '')
        
    return remarks


def build_cleaned_timeline(order):
    """
    Builds a list of status log entries for public/seller timelines.
    Excludes internal developer debug logs (where status didn't transition)
    and logs containing technical/system messages (like API payloads or alert emails).
    """
    status_logs = order.cleaned_status_logs
    status_labels = {
        'pending': 'Order Placed', 
        'confirmed': 'Order Confirmed',
        'processing': 'Processing', 
        'shipped': 'Shipped',
        'out_for_delivery': 'Out for Delivery', 
        'delivered': 'Delivered',
        'returned_to_source': 'Returned to Source (RTO)',
        'returned': 'Returned & Refunded',
        'cancelled': 'Cancelled',
        'courier_failed_pickup': 'Pickup Failed (Courier)',
        'seller_unresponsive': 'Seller Unresponsive',
    }
    
    cleaned_timeline = []
    for log in status_logs:
        # Skip explicit developer debug/error remarks
        remarks = log.remarks or ""
        if remarks.startswith("❌") or remarks.startswith("⚠️") or "API Request Payload" in remarks or "Failed to auto-push" in remarks:
            continue
            
        cleaned_timeline.append({
            'status': log.new_status,
            'label': status_labels.get(log.new_status, log.new_status),
            'get_new_status_display': log.get_new_status_display(),
            'timestamp': log.timestamp,
            'remarks': get_friendly_remark(log.new_status, remarks),
        })
    return cleaned_timeline

# ==================== CUSTOMER VIEWS ====================

# orders/views.py
@customer_only
def my_orders(request):
    """Customer: View all orders with tracking"""
    # ✅ Ensure we filter by logged-in user only
    orders = Order.objects.filter(
        user=request.user
    
    ).prefetch_related(
        'items__product', 
        'items__product__seller',
        'status_logs'
    ).order_by('-created_at')
    
    # ✅ Pass clear context to template
    context = {
        'orders': orders,
        'total_orders': orders.count(),
        'delivered_orders': orders.filter(status='delivered').count(),
        'in_progress_orders': orders.filter(
            status__in=['pending','confirmed','processing','shipped','out_for_delivery']
        ).count(),
    }
    return render(request, 'orders/my_orders.html', context)

def sync_shiprocket_tracking(order):
    """
    Sync order status dynamically from Shiprocket live tracking.
    Returns shiprocket_tracking dict or None.
    """
    shiprocket_tracking = None
    terminal_statuses = (
        'delivered', 'cancelled', 'returned', 'returned_to_source',
        'refund_initiated', 'refunded', 'courier_failed_pickup', 'seller_unresponsive'
    )
    if order.status in terminal_statuses:
        return None

    status_ranks = {
        'pending': 1,
        'confirmed': 2,
        'processing': 3,
        'shipped': 4,
        'out_for_delivery': 5,
        'delivered': 6,
    }

    from delivery.delivery_services import ShiprocketService
    from orders.models import OrderStatusLog, OrderItem
    from django.utils import timezone
    import logging
    logger = logging.getLogger(__name__)

    # 1. Sync parent tracking if present
    if order.tracking_number and order.status not in terminal_statuses:
        try:
            srv = ShiprocketService()
            shiprocket_tracking = srv.get_tracking(order.tracking_number)
            if shiprocket_tracking and shiprocket_tracking.get('current_status'):
                sr_status = shiprocket_tracking['current_status'].strip()
                status_map = SHIPROCKET_STATUS_MAP
                new_local_status = status_map.get(sr_status.lower())
                
                # Update matching items sharing parent tracking number
                items_to_update = order.items.filter(tracking_number=order.tracking_number)
                for item in items_to_update:
                    item_updated = False
                    if item.shiprocket_status != sr_status:
                        item.shiprocket_status = sr_status
                        item_updated = True

                    allow_item_transition = True
                    current_rank = status_ranks.get(item.status)
                    target_rank = status_ranks.get(new_local_status)

                    if item.status == 'delivered':
                        allow_item_transition = False
                    elif new_local_status == 'delivered':
                        allow_item_transition = item.status not in ('cancelled', 'refund_initiated', 'refunded')
                    elif current_rank and target_rank and target_rank < current_rank:
                        allow_item_transition = False
                    elif item.status in ('cancelled', 'refund_initiated', 'refunded', 'returned'):
                        allow_item_transition = False
                    elif new_local_status == 'cancelled' and item.status in ('confirmed', 'processing', 'shipped', 'out_for_delivery'):
                        allow_item_transition = False
                    elif new_local_status == 'returned_to_source' and item.status in ('shipped', 'out_for_delivery'):
                        if sr_status.lower() not in ('rto delivered', 'rto_delivered', 'rto acknowledged', 'rto_acknowledged'):
                            allow_item_transition = False

                    if new_local_status and allow_item_transition and item.status != new_local_status:
                        item.status = new_local_status
                        if new_local_status == 'delivered':
                            item.delivered_at = timezone.now()
                        elif new_local_status == 'shipped' and not item.shipped_at:
                            item.shipped_at = timezone.now()
                        item_updated = True
                    if item_updated:
                        item.save()

                # Order-level transition check
                allow_order_transition = True
                curr_order_rank = status_ranks.get(order.status)
                target_order_rank = status_ranks.get(new_local_status)

                if order.status == 'delivered':
                    allow_order_transition = False
                elif new_local_status == 'delivered':
                    allow_order_transition = order.status not in ('cancelled', 'refund_initiated', 'refunded')
                elif curr_order_rank and target_order_rank and target_order_rank < curr_order_rank:
                    allow_order_transition = False
                elif order.status in ('cancelled', 'refund_initiated', 'refunded', 'returned'):
                    allow_order_transition = False
                elif new_local_status == 'cancelled' and order.status in ('confirmed', 'processing', 'shipped', 'out_for_delivery'):
                    allow_order_transition = False
                elif new_local_status == 'returned_to_source' and order.status in ('shipped', 'out_for_delivery'):
                    if sr_status.lower() not in ('rto delivered', 'rto_delivered', 'rto acknowledged', 'rto_acknowledged'):
                        allow_order_transition = False

                if new_local_status and allow_order_transition and new_local_status != order.status:
                    old_status = order.status
                    order.status = new_local_status
                    if new_local_status == 'delivered':
                        order.delivered_at = timezone.now()
                    order.shiprocket_status = sr_status
                    order.save(update_fields=['status', 'delivered_at', 'shiprocket_status', 'updated_at'])
                    
                    # Create status change log
                    OrderStatusLog.objects.create(
                        order=order,
                        old_status=old_status,
                        new_status=new_local_status,
                        remarks=f"Automatic synchronization from Shiprocket (Status: {sr_status})"
                    )
                elif order.shiprocket_status != sr_status:
                    order.shiprocket_status = sr_status
                    order.save(update_fields=['shiprocket_status', 'updated_at'])
        except Exception as e:
            logger.warning(f"Shiprocket live status synchronization failed for order {order.id}: {e}")
            
    # If fallback case, but tracking number exists, try to get live cached tracking anyway
    elif order.tracking_number and order.status not in terminal_statuses:
        try:
            srv = ShiprocketService()
            shiprocket_tracking = srv.get_tracking(order.tracking_number)
        except Exception:
            pass

    # 2. Sync item-level trackings for each unique active tracking number
    active_item_trackings = order.items.exclude(
        status__in=terminal_statuses
    ).exclude(
        tracking_number__isnull=True
    ).exclude(
        tracking_number=''
    ).values_list('tracking_number', flat=True).distinct()

    for tracking_number in active_item_trackings:
        # Don't re-query if it's the same as parent order tracking (already synced above)
        if tracking_number == order.tracking_number:
            continue
        try:
            srv = ShiprocketService()
            tracking_data = srv.get_tracking(tracking_number)
            sr_status = tracking_data.get("current_status")
            if sr_status:
                sr_status = sr_status.strip()
                status_map = SHIPROCKET_STATUS_MAP
                new_local_status = status_map.get(sr_status.lower())
                
                items_to_update = order.items.filter(tracking_number=tracking_number)
                for item in items_to_update:
                    item_updated = False
                    if item.shiprocket_status != sr_status:
                        item.shiprocket_status = sr_status
                        item_updated = True

                    allow_item_transition = True
                    current_rank = status_ranks.get(item.status)
                    target_rank = status_ranks.get(new_local_status)

                    if item.status == 'delivered':
                        allow_item_transition = False
                    elif new_local_status == 'delivered':
                        allow_item_transition = item.status not in ('cancelled', 'refund_initiated', 'refunded')
                    elif current_rank and target_rank and target_rank < current_rank:
                        allow_item_transition = False
                    elif item.status in ('cancelled', 'refund_initiated', 'refunded', 'returned'):
                        allow_item_transition = False
                    elif new_local_status == 'cancelled' and item.status in ('confirmed', 'processing', 'shipped', 'out_for_delivery'):
                        allow_item_transition = False
                    elif new_local_status == 'returned_to_source' and item.status in ('shipped', 'out_for_delivery'):
                        if sr_status.lower() not in ('rto delivered', 'rto_delivered', 'rto acknowledged', 'rto_acknowledged'):
                            allow_item_transition = False

                    if new_local_status and allow_item_transition and item.status != new_local_status:
                        item.status = new_local_status
                        if new_local_status == 'delivered':
                            item.delivered_at = timezone.now()
                        elif new_local_status == 'shipped' and not item.shipped_at:
                            item.shipped_at = timezone.now()
                        item_updated = True
                    if item_updated:
                        item.save()
                        
                # Keep parent order status computed correctly
                order.update_overall_status()
        except Exception as e:
            logger.warning(f"Shiprocket live status synchronization failed for tracking {tracking_number}: {e}")
            
    return shiprocket_tracking


@customer_only
def order_detail(request, order_id):
    """Customer: View single order with tracking timeline"""
    order = get_object_or_404(Order, unique_order_id=order_id, user=request.user)
    
    # Live Shiprocket sync
    shiprocket_tracking = sync_shiprocket_tracking(order)
    
    timeline = build_cleaned_timeline(order)
    
    # Compile a list of distinct shipments in the order for display
    shipments_list = []
    all_tracking_numbers = list(order.items.exclude(tracking_number__isnull=True).exclude(tracking_number='').values_list('tracking_number', flat=True).distinct())
    
    if order.tracking_number and order.tracking_number not in all_tracking_numbers:
        all_tracking_numbers.append(order.tracking_number)
        
    for t_num in all_tracking_numbers:
        courier_name = "Shiprocket"
        shiprocket_status = None
        tracking_url = f"https://shiprocket.co/tracking/{t_num}"
        
        if order.tracking_number == t_num:
            courier_name = order.courier_name or courier_name
            shiprocket_status = order.shiprocket_status
            tracking_url = order.tracking_url
            
        item_match = order.items.filter(tracking_number=t_num).first()
        if item_match:
            courier_name = item_match.courier_name or courier_name
            shiprocket_status = item_match.shiprocket_status or shiprocket_status
            tracking_url = item_match.tracking_url or tracking_url
            
        shipments_list.append({
            'tracking_number': t_num,
            'courier_name': courier_name,
            'shiprocket_status': shiprocket_status,
            'tracking_url': tracking_url,
        })
        
    context = {
        'order': order,
        'timeline': timeline,
        'delivery': getattr(order, 'delivery_task', None),
        'shiprocket_tracking': shiprocket_tracking,
        'shipments_list': shipments_list,
    }
    return render(request, 'orders/order_detail.html', context)

@require_POST
@login_required
def cancel_order(request, order_id):
    """Customer: Cancel order (if eligible)"""
    order = get_object_or_404(Order, unique_order_id=order_id, user=request.user)
    
    if not order.is_cancellable:
        return JsonResponse({'error': 'Order cannot be cancelled at this stage'}, status=400)
    
    data = json.loads(request.body)
    reason = data.get('reason', 'other')
    remarks = data.get('remarks', '')
    
    with transaction.atomic():
        old_status = order.status
        order.status = 'cancelled'
        order.cancelled_at = timezone.now()
        order.cancellation_reason = reason
        order.cancellation_remarks = remarks
        order.save()
        order.items.all().update(status='cancelled')
        
        OrderStatusLog.objects.create(
            order=order, old_status=old_status, new_status='cancelled',
            changed_by=request.user, remarks=f'Cancelled by customer: {remarks}'
        )
    
    messages.success(request, f"Order {order.unique_order_id} cancelled successfully")
    return JsonResponse({'status': 'success', 'redirect': '/orders/'})

@login_required
def request_return(request, order_item_id):
    """Customer: Request return for an item"""
    order_item = get_object_or_404(OrderItem, id=order_item_id, order__user=request.user)
    
    if not order_item.product.is_returnable:
        messages.error(request, "This item is non-returnable")
        return redirect('orders:order_detail', order_id=order_item.order.unique_order_id)
        
    if not order_item.order.is_returnable:
        messages.error(request, "Return window has closed for this order")
        return redirect('orders:order_detail', order_id=order_item.order.unique_order_id)
    
    if request.method == 'POST':
        try:
            quantity = int(request.POST.get('quantity', 1))
        except ValueError:
            quantity = 1
            
        reason = request.POST.get('reason')
        remarks = request.POST.get('remarks', '')
        
        if quantity < 1 or quantity > order_item.remaining_quantity:
            messages.error(request, "Invalid return quantity")
            return redirect('orders:order_detail', order_id=order_item.order.unique_order_id)
            
        with transaction.atomic():
            return_req = ReturnRequest.objects.create(
                order_item=order_item,
                user=request.user,
                quantity=quantity,
                reason=reason,
                remarks=remarks,
                refund_amount=order_item.price * quantity,
            )
            
            # Save uploaded images
            files = request.FILES.getlist('images')
            for i, f in enumerate(files[:3]):  # Limit to 3 images
                OrderReturnImage.objects.create(
                    return_request=return_req,
                    image=f,
                    caption=f"Evidence {i+1}",
                    is_primary=(i == 0)
                )
                
        messages.success(request, "Return request submitted successfully.")
        return redirect('orders:return_detail', return_id=return_req.id)
        
    context = {
        'order_item': order_item,
        'reasons': Order.RETURN_REASONS,
        'remaining_quantity': order_item.remaining_quantity
    }
    return render(request, 'orders/return_form.html', context)

@login_required
def return_detail(request, return_id):
    """View return request status (Customer, Seller of item, or Admin)"""
    return_req = get_object_or_404(ReturnRequest, id=return_id)
    
    # Check permissions:
    is_authorized = False
    if request.user == return_req.user or request.user.is_staff or request.user.is_superuser:
        is_authorized = True
    elif hasattr(request.user, 'seller_profile') and return_req.order_item.product.seller == request.user.seller_profile:
        is_authorized = True
        
    if not is_authorized:
        from django.http import Http404
        raise Http404("You are not authorized to view this return request.")
        
    context = {'return_request': return_req}
    return render(request, 'orders/return_detail.html', context)

# Add this view in orders/views.py under CUSTOMER VIEWS section

# Add this under CUSTOMER VIEWS section in orders/views.py

@require_POST
@customer_only
def reorder_order(request, order_id):
    """
    Customer: Reorder by redirecting to first available product's detail page.
    No session manipulation - pure DB lookup + redirect.
    """
    # Fetch order - ensure it belongs to logged-in user
    order = get_object_or_404(
        Order.objects.select_related('user'),
        unique_order_id=order_id,
        user=request.user
    )
    
    # Only allow reorder for delivered or cancelled orders
    if order.status not in ['delivered', 'cancelled']:
        messages.warning(request, "Only delivered or cancelled orders can be reordered.")
        return redirect('orders:order_detail', order_id=order_id)
    
    # Find first available, active product from this order
    first_available_item = order.items.filter(
        product__is_active=True,
        product__status='published'  # assuming you have this field
    ).select_related('product').first()
    
    if first_available_item and first_available_item.product:
        product = first_available_item.product
        
        # Build redirect URL with reorder context
        redirect_url = f"{product.get_absolute_url()}?reorder_from={order.unique_order_id}"
        
        return JsonResponse({
            'status': 'success',
            'redirect_url': redirect_url,
            'message': f'Redirecting to "{product.name}"',
            'product_name': product.name,
            'order_id': order.unique_order_id,
            'total_items': order.items.count()
        })
    
    # Fallback: no available items
    return JsonResponse({
        'status': 'error',
        'message': 'No available items to reorder. Products may be out of stock or unpublished.'
    }, status=400)
def get_invoice_context(request, order):
    """
    Build context for the invoice.html template.
    If the user is a seller, filter the items and calculate seller-specific totals
    so they only see their own products/totals and no commission/earnings leak.
    """
    from decimal import Decimal
    role = getattr(request.user, 'role', 'customer')
    is_seller = (role == 'seller')
    
    if is_seller and hasattr(request.user, 'seller_profile'):
        order_items = order.items.filter(seller__user=request.user).select_related('product', 'variant')
        items_subtotal = sum(item.total for item in order_items)
        items_commission = sum(item.commission_amount for item in order_items)
        items_earnings = sum(item.seller_earnings for item in order_items)
        invoice_sellers = [request.user.seller_profile]
    else:
        order_items = order.items.all().select_related('product', 'variant', 'seller')
        items_subtotal = order.mrp_subtotal
        items_commission = Decimal('0.00')
        items_earnings = Decimal('0.00')
        
        # Get all distinct sellers in order_items
        distinct_sellers = []
        seen_seller_ids = set()
        for item in order_items:
            if item.seller and item.seller.id not in seen_seller_ids:
                distinct_sellers.append(item.seller)
                seen_seller_ids.add(item.seller.id)
        invoice_sellers = distinct_sellers
        
    return {
        'order': order,
        'order_items': order_items,
        'is_seller': is_seller,
        'items_subtotal': items_subtotal,
        'items_commission': items_commission,
        'items_earnings': items_earnings,
        'invoice_seller': invoice_sellers[0] if invoice_sellers else None,
        'invoice_sellers': invoice_sellers,
    }


@login_required
def download_invoice(request, order_id):
    """
    Generate & download PDF invoice using xhtml2pdf (macOS compatible).
    Falls back to HTML download if PDF generation fails.
    """
    # 1. Fetch order with related data based on user role (prevent N+1)
    role = getattr(request.user, 'role', 'customer')
    if role == 'seller':
        order = get_object_or_404(
            Order.objects.filter(items__seller__user=request.user).prefetch_related('items__product', 'items__seller').distinct(),
            unique_order_id=order_id
        )
    elif request.user.is_staff or request.user.is_superuser:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product', 'items__seller'),
            unique_order_id=order_id
        )
    else:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product', 'items__seller'),
            unique_order_id=order_id,
            user=request.user
        )
    
    context = get_invoice_context(request, order)
    
    # 2. Render template WITH request for context processors
    try:
        html_string = render_to_string(
            'orders/invoice.html',
            context,
            request=request  # 🔑 Critical for site_settings context processor
        )
    except Exception as e:
        logger.error(f"Template render error for invoice {order_id}: {e}")
        messages.error(request, "Could not generate invoice. Please try again.")
        return redirect('orders:order_detail', order_id=order_id)
    
    # 3. Generate PDF using xhtml2pdf
    try:
        from xhtml2pdf import pisa
        
        # Create response with PDF content type
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="invoice-{order.unique_order_id}.pdf"'
        
        # Generate PDF - dest=response writes directly to HttpResponse
        pdf_result = pisa.CreatePDF(
            src=html_string,
            dest=response,
            encoding='utf-8',
            # Optional: Handle relative image URLs
            link_callback=lambda uri, rel: _link_callback(uri, rel, request)
        )
        
        # Check for errors
        if pdf_result.err:
            logger.error(f"xhtml2pdf errors: {pdf_result.err}")
            messages.error(request, "Could not generate PDF. Downloading as HTML instead.")
            return _download_invoice_html(request, order)
        
        # Success - PDF is already in response
        return response
        
    except ImportError:
        logger.error("xhtml2pdf not installed. Run: pip install xhtml2pdf")
        messages.error(
            request, 
            "PDF generation requires xhtml2pdf. Please contact support or download as HTML."
        )
        return _download_invoice_html(request, order)
        
    except Exception as e:
        logger.error(f"PDF generation failed for order {order_id}: {e}", exc_info=True)
        messages.error(request, f"Could not generate PDF: {str(e)[:100]}")
        return _download_invoice_html(request, order)



def _link_callback(uri, rel, request):
    """
    Convert relative media URLs to absolute paths for xhtml2pdf.
    Handles static files and user uploads.
    """
    from django.contrib.staticfiles.storage import staticfiles_storage
    from django.conf import settings
    import os
    
    # Strip protocol and host if pointing to our own server to avoid loopback deadlock
    host = request.get_host()
    if uri.startswith(f"http://{host}"):
        uri = uri[len(f"http://{host}"):]
    elif uri.startswith(f"https://{host}"):
        uri = uri[len(f"https://{host}"):]
    
    # Handle static files
    if uri.startswith(settings.STATIC_URL):
        path = uri.replace(settings.STATIC_URL, '', 1)
        try:
            return staticfiles_storage.path(path)
        except:
            return None
    
    # Handle media files
    if uri.startswith(settings.MEDIA_URL):
        path = uri.replace(settings.MEDIA_URL, '', 1)
        media_path = os.path.join(settings.MEDIA_ROOT, path)
        if os.path.exists(media_path):
            return media_path
        return None
    
    # Handle absolute URLs - try to download
    if uri.startswith('http'):
        import urllib.request
        import tempfile
        try:
            with urllib.request.urlopen(uri) as response:
                with tempfile.NamedTemporaryFile(delete=False, suffix='.jpg') as tmp:
                    tmp.write(response.read())
                    return tmp.name
        except:
            pass
    
    return None


def _download_invoice_html(request, order):
    """Fallback: Download invoice as HTML file for browser PDF conversion"""
    context = get_invoice_context(request, order)
    html_string = render_to_string('orders/invoice.html', context, request=request)
    
    response = HttpResponse(html_string, content_type='text/html')
    response['Content-Disposition'] = f'attachment; filename="invoice-{order.unique_order_id}.html"'
    messages.info(
        request, 
        "Downloaded as HTML. Open the file in your browser and use 'Print → Save as PDF'."
    )
    return response


@login_required
def export_invoice_csv(request, order_id):
    """
    Export single order invoice details as CSV for the seller, customer, or admin.
    """
    role = getattr(request.user, 'role', 'customer')
    if role == 'seller':
        order = get_object_or_404(
            Order.objects.filter(items__seller__user=request.user).prefetch_related('items__product', 'items__seller').distinct(),
            unique_order_id=order_id
        )
    elif request.user.is_staff or request.user.is_superuser:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product', 'items__seller'),
            unique_order_id=order_id
        )
    else:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product', 'items__seller'),
            unique_order_id=order_id,
            user=request.user
        )
        
    import csv
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="invoice-{order.unique_order_id}.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['INVOICE / BILL DETAILS'])
    writer.writerow([])
    writer.writerow(['Order ID', order.unique_order_id])
    writer.writerow(['Order Date', order.created_at.strftime('%Y-%m-%d %I:%M %p')])
    writer.writerow([])
    
    # Billing Info
    billing = order.billing_address
    writer.writerow(['BILL TO'])
    writer.writerow(['Name', billing.name if billing else (order.user.full_name if order.user else order.guest_email)])
    writer.writerow(['Address Line 1', billing.address_line1 if billing else ''])
    writer.writerow(['Address Line 2', billing.address_line2 if billing else ''])
    writer.writerow(['City', billing.city if billing else ''])
    writer.writerow(['State', billing.state if billing else ''])
    writer.writerow(['Postal Code', billing.postal_code if billing else ''])
    writer.writerow(['Country', billing.country if billing else 'India'])
    writer.writerow(['Phone', billing.phone if billing else (order.guest_phone or (order.user.phone if order.user else ''))])
    writer.writerow([])
    
    # Seller Info (use logged-in seller if seller is viewing, otherwise default to first item's seller)
    if role == 'seller' and hasattr(request.user, 'seller_profile'):
        seller = request.user.seller_profile
    else:
        seller = order.items.first().seller if order.items.exists() else None

    if seller:
        writer.writerow(['SELLER DETAILS'])
        writer.writerow(['Shop Name', seller.shop_name])
        writer.writerow(['GSTIN', seller.gst_number if seller.gst_number else 'N/A'])
        writer.writerow([])
        
    # Write Items
    writer.writerow(['ORDER ITEMS'])
    writer.writerow(['Product Name', 'SKU', 'Seller', 'Price (Rs.)', 'Quantity', 'Total (Rs.)'])
    
    items = order.items.all()
    if role == 'seller':
        items = items.filter(seller__user=request.user)
        
    for item in items:
        writer.writerow([
            item.product.name,
            item.product.sku or 'N/A',
            item.seller.shop_name if item.seller else 'StallCart',
            f"{item.price:.2f}",
            item.quantity,
            f"{item.total:.2f}"
        ])
    
    writer.writerow([])
    
    # Summary
    if role == 'seller':
        subtotal = sum(i.total for i in items)
        commission = sum(i.commission_amount for i in items)
        earnings = sum(i.seller_earnings for i in items)
        writer.writerow(['SUMMARY (YOUR ITEMS)'])
        writer.writerow(['Items Total', f"Rs. {subtotal:.2f}"])
        writer.writerow(['Platform Commission', f"-Rs. {commission:.2f}"])
        writer.writerow(['Your Earnings', f"Rs. {earnings:.2f}"])
    else:
        writer.writerow(['SUMMARY'])
        writer.writerow(['MRP Subtotal', f"Rs. {order.mrp_subtotal:.2f}"])
        if order.discount_amount:
            writer.writerow(['Discount', f"-Rs. {order.discount_amount:.2f}"])
        if order.delivery_charge:
            writer.writerow(['Delivery Charge', f"Rs. {order.delivery_charge:.2f}"])
        tax_amount = getattr(order, 'tax_amount', 0) or 0
        if tax_amount:
            writer.writerow(['Tax (GST)', f"Rs. {tax_amount:.2f}"])
        writer.writerow(['Grand Total', f"Rs. {order.total_amount:.2f}"])
        
    return response


@login_required
def preview_invoice(request, order_id):
    """
    Preview invoice in browser (HTML) for client-side PDF export.
    Add ?print=1 to URL to auto-open print dialog.
    """
    role = getattr(request.user, 'role', 'customer')
    if role == 'seller':
        order = get_object_or_404(
            Order.objects.filter(items__seller__user=request.user).prefetch_related('items__product').distinct(),
            unique_order_id=order_id
        )
    elif request.user.is_staff or request.user.is_superuser:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product'),
            unique_order_id=order_id
        )
    else:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product'),
            unique_order_id=order_id,
            user=request.user
        )
    
    context = get_invoice_context(request, order)
    html_string = render_to_string(
        'orders/invoice.html',
        context,
        request=request
    )
    
    return HttpResponse(html_string)


@login_required
def debug_invoice(request, order_id):
    """
    Debug endpoint to test invoice generation.
    Access: /orders/order/ORD-XXXXXX/invoice/debug/
    """
    role = getattr(request.user, 'role', 'customer')
    if role == 'seller':
        order = get_object_or_404(
            Order.objects.filter(items__seller__user=request.user).distinct(),
            unique_order_id=order_id
        )
    elif request.user.is_staff or request.user.is_superuser:
        order = get_object_or_404(Order, unique_order_id=order_id)
    else:
        order = get_object_or_404(Order, unique_order_id=order_id, user=request.user)
    
    # Test 1: Template render
    try:
        context = get_invoice_context(request, order)
        html = render_to_string('orders/invoice.html', context, request=request)
        test1 = "✅ Template rendered"
    except Exception as e:
        return JsonResponse({'error': f'Template render failed: {str(e)}'}, status=500)
    
    # Test 2: xhtml2pdf import
    try:
        from xhtml2pdf import pisa
        test2 = "✅ xhtml2pdf imported"
    except ImportError as e:
        return JsonResponse({'error': f'xhtml2pdf not installed: {str(e)}'}, status=500)
    
    # Test 3: PDF generation
    try:
        dest = BytesIO()
        result = pisa.CreatePDF(html, dest=dest, encoding='utf-8')
        if result.err:
            return JsonResponse({'error': f'PDF errors: {result.err}'}, status=500)
        test3 = f"✅ PDF generated ({len(dest.getvalue())} bytes)"
    except Exception as e:
        return JsonResponse({'error': f'PDF generation failed: {str(e)}'}, status=500)
    
    return JsonResponse({
        'order_id': order.unique_order_id,
        'status': 'success',
        'tests': [test1, test2, test3],
        'message': 'All checks passed! PDF should download correctly.',
        'download_url': request.build_absolute_uri(
            f"/orders/order/{order_id}/invoice/download/"
        )
    })
# ==================== SELLER VIEWS ====================

@seller_only
def seller_orders(request):
    """Seller: View all orders containing their products"""
    if not ((request.user.role == 'seller' or request.user.is_admin) and hasattr(request.user, 'seller_profile')):
        messages.error(request, "Only sellers and staff can view this page.")
        return redirect('shop:home')
    
    seller = request.user.seller_profile
    order_items = OrderItem.objects.filter(
        product__seller=seller
    ).select_related('order', 'product', 'order__user').prefetch_related(
        'order__items__product'
    ).order_by('-order__created_at')
    
    # ── Search & Filter ──────────────────────────────────────────
    from django.db.models import Q
    from datetime import datetime
    
    q = request.GET.get('q', '').strip()
    if q:
        query = Q(order__unique_order_id__icontains=q) | \
                Q(order__user__full_name__icontains=q) | \
                Q(order__user__phone__icontains=q) | \
                Q(order__guest_email__icontains=q) | \
                Q(order__guest_phone__icontains=q)
        
        # Support inline date search (e.g. YYYY-MM-DD)
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(q, fmt).date()
                query |= Q(order__created_at__date=dt)
                break
            except ValueError:
                continue
        order_items = order_items.filter(query)
        
    date_filter = request.GET.get('date', '').strip()
    if date_filter:
        try:
            dt = datetime.strptime(date_filter, "%Y-%m-%d").date()
            order_items = order_items.filter(order__created_at__date=dt)
        except ValueError:
            pass
            
    status_filter = request.GET.get('status')
    if status_filter:
        order_items = order_items.filter(status=status_filter)
        
    pending_count = order_items.filter(status='pending').count()
    delivered_count = order_items.filter(status='delivered').count()
    pending_returns = ReturnRequest.objects.filter(
        order_item__product__seller=seller,
        status__in=['requested', 'approved', 'pickup_scheduled', 'picked_up', 'received']
    ).select_related('order_item__product', 'order_item__order', 'order_item__variant').order_by('-created_at')

    order_items = order_items.prefetch_related('settlements')

    # Financial Summary
    amount_received = SellerSettlement.objects.filter(
        seller=seller, status='processed'
    ).aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    pending_settlements_amount = SellerSettlement.objects.filter(
        seller=seller, status='pending'
    ).aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    all_seller_items = list(OrderItem.objects.filter(product__seller=seller).prefetch_related('settlements'))
    unsettled_delivered = [
        it for it in all_seller_items 
        if it.status == 'delivered' and not it.is_returned and it.payout_status == 'due'
    ]
    unsettled_delivered_amount = sum((it.seller_earnings for it in unsettled_delivered), Decimal('0.00'))
    amount_due = pending_settlements_amount + unsettled_delivered_amount
    total_profit = amount_received + amount_due

    context = {
        'order_items':      order_items,
        'seller':           seller,
        'filters':          request.GET.dict(),
        'pending_count':    pending_count,
        'delivered_count':  delivered_count,
        'pending_returns':  pending_returns,
        'amount_received':  amount_received,
        'amount_due':       amount_due,
        'total_profit':     total_profit,
    }
    return render(request, 'orders/seller_order.html', context)

@login_required
def seller_order_detail(request, order_id):
    """Seller: View details of a specific order containing their products"""
    if not ((request.user.role == 'seller' or request.user.is_admin) and hasattr(request.user, 'seller_profile')):
        messages.error(request, "Only sellers and staff can view this page.")
        return redirect('shop:home')
    
    seller = request.user.seller_profile
    order = get_object_or_404(
        Order.objects.prefetch_related('items__product'),
        unique_order_id=order_id
    )
    
    seller_items = order.items.filter(product__seller=seller).select_related('product')
    if not seller_items.exists():
        messages.error(request, "You are not authorized to view this order.")
        return redirect('shop:home')
    
    # Calculate financial totals for the seller
    seller_items_total = Decimal('0.00')
    seller_commission_total = Decimal('0.00')
    seller_earnings_total = Decimal('0.00')
    
    for item in seller_items:
        seller_items_total += item.total
        seller_commission_total += item.commission_amount
        seller_earnings_total += item.seller_earnings

    # Live Shiprocket sync
    shiprocket_tracking = sync_shiprocket_tracking(order)

    timeline = build_cleaned_timeline(order)
    
    pending_returns = ReturnRequest.objects.filter(
        order_item__order=order,
        order_item__product__seller=seller,
        status__in=['requested', 'approved', 'pickup_scheduled', 'picked_up', 'received']
    ).select_related('order_item__product', 'order_item__order', 'order_item__variant')
    
    context = {
        'order': order, 'seller_items': seller_items, 'timeline': timeline,
        'delivery': getattr(order, 'delivery_task', None),
        'seller_items_total': seller_items_total,
        'seller_commission_total': seller_commission_total,
        'seller_earnings_total': seller_earnings_total,
        'pending_returns': pending_returns,
        'shiprocket_tracking': shiprocket_tracking,
    }
    return render(request, 'orders/seller_order_detail.html', context)


@require_POST
@login_required
def seller_update_status(request, order_id):
    """Seller: Update order status (e.g., mark as shipped/delivered/returned)"""
    if not (is_seller_or_admin(request.user)):
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    
    order = get_object_or_404(Order, unique_order_id=order_id)
    
    # If seller, verify they own items in the order
    if not request.user.is_superuser:
        seller = request.user.seller_profile
        if not order.items.filter(product__seller=seller).exists():
            return JsonResponse({'error': 'Unauthorized'}, status=403)
    
    if order.status not in ['pending', 'confirmed', 'processing', 'shipped', 'delivered']:
        return JsonResponse({'error': 'Order cannot be updated at this stage'}, status=400)
    
    data = json.loads(request.body)
    new_status = data.get('status')
    
    if new_status not in ['processing', 'shipped', 'delivered', 'returned']:
        return JsonResponse({'error': 'Invalid status transition'}, status=400)
    
    with transaction.atomic():
        old_status = order.status
        
        # Identify items to update
        if request.user.is_superuser:
            items_to_update = order.items.all()
        else:
            items_to_update = order.items.filter(seller=request.user.seller_profile)
            
        # Update items
        for item in items_to_update:
            item.status = new_status
            item.shiprocket_status = None
            if new_status == 'shipped':
                item.shipped_at = timezone.now()
            elif new_status == 'delivered':
                item.delivered_at = timezone.now()
            item.save(update_fields=['status', 'shipped_at', 'delivered_at', 'shiprocket_status', 'updated_at'])
            
        # Update overall order status
        order.update_overall_status()
        # Clear overall order shiprocket status since seller overrode items manually
        order.shiprocket_status = None
        order.save(update_fields=['shiprocket_status', 'updated_at'])
        
        OrderStatusLog.objects.create(
            order=order, old_status=old_status, new_status=new_status,
            changed_by=request.user, remarks=f'Updated to {new_status} for seller items.'
        )
        
        if new_status in ['confirmed', 'processing']:
            from delivery.delivery_services import auto_push_order_to_shiprocket
            transaction.on_commit(lambda: auto_push_order_to_shiprocket(order))
    
    if new_status == 'shipped':
        try:
            first_item = items_to_update.first()
            tracking_no = first_item.tracking_number if first_item else order.tracking_number
            notify_order_shipped(order, tracking_no)
        except Exception as e:
            logger.error(f"[FCM] Seller update shipped notification failed for order {order.id}: {e}")
    
    return JsonResponse({'status': 'success', 'new_status': order.get_status_display()})

@require_POST
@login_required
def seller_add_tracking(request, order_id):
    """Seller/Admin: Add or edit courier tracking number"""
    if not (is_seller_or_admin(request.user)):
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    
    order = get_object_or_404(Order, unique_order_id=order_id)
    data = json.loads(request.body)
    tracking_number = data.get('tracking_number')
    courier_name = data.get('courier_name', 'Shiprocket')
    target_seller_id = data.get('seller_id')
    
    # If seller, verify they own items in the order
    if not request.user.is_superuser:
        seller = request.user.seller_profile
        items_to_update = order.items.filter(seller=seller)
        if not items_to_update.exists():
            return JsonResponse({'error': 'Unauthorized'}, status=403)
    else:
        if target_seller_id:
            items_to_update = order.items.filter(seller_id=target_seller_id)
        else:
            items_to_update = order.items.all()
            
    # Update tracking details at the item level
    for item in items_to_update:
        item.tracking_number = tracking_number
        item.courier_name = courier_name
        item.save(update_fields=['tracking_number', 'courier_name', 'updated_at'])
    
    # For compatibility/fallback: update parent order if there's only 1 seller or if target_seller_id is not specified and user is admin
    seller_count = order.items.values_list('seller_id', flat=True).distinct().count()
    if seller_count == 1 or (request.user.is_superuser and not target_seller_id):
        order.tracking_number = tracking_number
        order.courier_name = courier_name
        order.save(update_fields=['tracking_number', 'courier_name', 'updated_at'])
        
    return JsonResponse({'status': 'success', 'message': 'Tracking updated'})


@login_required
def print_shipping_label(request, order_id):
    """
    Seller/Admin: Print a clean shipping label for a specific order.
    Pulls official Shiprocket label if shipment is registered,
    otherwise falls back to custom label with full Shiprocket tracking details.
    """
    role = getattr(request.user, 'role', 'customer')
    if role == 'seller':
        if not hasattr(request.user, 'seller_profile'):
            messages.error(request, "Only verified sellers can access this page.")
            return redirect('shop:home')
        seller = request.user.seller_profile
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product', 'items__seller'),
            unique_order_id=order_id
        )
        # Verify the seller has items in this order
        seller_items = order.items.filter(product__seller=seller)
        if not seller_items.exists():
            messages.error(request, "You are not authorized to print the label for this order.")
            return redirect('shop:home')
    elif request.user.is_staff or request.user.is_superuser:
        order = get_object_or_404(
            Order.objects.prefetch_related('items__product', 'items__seller'),
            unique_order_id=order_id
        )
        seller_id = request.GET.get('seller_id')
        from items.models import SellerProfile
        if seller_id:
            seller = SellerProfile.objects.filter(pk=seller_id).first()
            seller_items = order.items.filter(seller=seller)
        else:
            seller = order.items.first().seller if order.items.exists() else None
            seller_items = order.items.all()
    else:
        messages.error(request, "Access denied.")
        return redirect('shop:home')

    # Resolve shipment_id, tracking_number, shiprocket_order_id, and courier_name from seller_items
    shipment_id = None
    tracking_number = None
    shiprocket_order_id = None
    courier_name = None
    if seller_items.exists():
        item_with_shipment = seller_items.exclude(shipment_id__isnull=True).exclude(shipment_id='').first()
        if item_with_shipment:
            shipment_id = item_with_shipment.shipment_id
            tracking_number = item_with_shipment.tracking_number
            shiprocket_order_id = item_with_shipment.shiprocket_order_id
            courier_name = item_with_shipment.courier_name
        else:
            first_item = seller_items.first()
            shipment_id = first_item.shipment_id
            tracking_number = first_item.tracking_number
            shiprocket_order_id = first_item.shiprocket_order_id
            courier_name = first_item.courier_name

    # Fallback to parent order if still empty
    if not shipment_id:
        shipment_id = order.shipment_id
    if not tracking_number:
        tracking_number = order.tracking_number
    if not shiprocket_order_id:
        shiprocket_order_id = order.shiprocket_order_id
    if not courier_name:
        courier_name = order.courier_name

    # Try to fetch official Shiprocket label PDF if Shiprocket is configured
    from django.conf import settings
    from delivery.delivery_services import ShiprocketService

    shiprocket_email = getattr(settings, 'SHIPROCKET_EMAIL', None)
    shiprocket_password = getattr(settings, 'SHIPROCKET_PASSWORD', None)

    if shiprocket_email and shiprocket_password:
        try:
            srv = ShiprocketService()

            # If shipment_id is not stored, try to retrieve it dynamically from Shiprocket
            if not shipment_id:
                seller_count = order.items.values_list('seller_id', flat=True).distinct().count()
                payload_order_id = f"{order.unique_order_id}-S{seller.id}" if (seller_count > 1 and seller) else order.unique_order_id
                
                details = srv.fetch_shipment_details_by_channel_order_id(payload_order_id)
                if details:
                    seller_items.update(
                        shiprocket_order_id=details.get("shiprocket_order_id"),
                        shipment_id=details.get("shipment_id"),
                        tracking_number=details.get("awb"),
                        courier_name=details.get("courier_name") or 'Shiprocket',
                        updated_at=timezone.now()
                    )
                    # Also update parent order for backwards compatibility/test consistency
                    order.shiprocket_order_id = details.get("shiprocket_order_id")
                    order.shipment_id = details.get("shipment_id")
                    if not order.tracking_number:
                        order.tracking_number = details.get("awb")
                        order.courier_name = details.get("courier_name") or 'Shiprocket'
                    order.save(update_fields=["shiprocket_order_id", "shipment_id", "tracking_number", "courier_name", "updated_at"])
                    
                    shipment_id = details.get("shipment_id")
                    tracking_number = details.get("awb")
                    shiprocket_order_id = details.get("shiprocket_order_id")
                    courier_name = details.get("courier_name") or 'Shiprocket'

            if shipment_id:
                label_url = srv.get_label_url(shipment_id)
                if label_url:
                    # Redirect directly to official PDF label
                    return redirect(label_url)
        except Exception as e:
            # Log error and fall back gracefully to custom label template
            import logging
            logging.getLogger(__name__).error(f"Error fetching Shiprocket label PDF for order {order.unique_order_id}: {e}")

    # Calculate total quantity of seller's items in this order
    total_qty = sum(item.quantity for item in seller_items)

    # Format the seller address
    if seller and hasattr(seller, 'shop_address') and seller.shop_address:
        shop_addr = seller.shop_address
        address_parts = [shop_addr.address_line1]
        if shop_addr.address_line2:
            address_parts.append(shop_addr.address_line2)
        from_details = {
            'name': shop_addr.shop_name or seller.shop_name,
            'address': ", ".join(address_parts),
            'city': shop_addr.city,
            'state': shop_addr.state,
            'pincode': shop_addr.postal_code,
            'phone': '',
        }
    else:
        seller_addr = seller.address if seller else {}
        from_details = {
            'name': seller.shop_name if seller else 'StallCart Seller',
            'address': seller_addr.get('address', ''),
            'city': seller_addr.get('city', ''),
            'state': seller_addr.get('state', ''),
            'pincode': seller_addr.get('postalCode', '') or seller_addr.get('pincode', ''),
            'phone': '',
        }

    # Format the customer address
    to_details = {
        'name': order.shipping_address.get('name', ''),
        'address_line1': order.shipping_address.get('address_line1', ''),
        'address_line2': order.shipping_address.get('address_line2', ''),
        'city': order.shipping_address.get('city', ''),
        'state': order.shipping_address.get('state', ''),
        'pincode': order.shipping_address.get('postal_code', ''),
        'phone': order.shipping_address.get('phone', ''),
    }

    # Generate vector barcode bars pattern based on AWB/Tracking number or Order ID
    bars = []
    barcode_val = tracking_number or order.unique_order_id
    barcode_str = f"*{barcode_val}*"
    for char in barcode_str:
        val = ord(char)
        # Output 9 binary bars/spaces per character for Code 39-like look
        for i in range(9):
            bars.append(1 if (val & (1 << (i % 8))) else 0)
            bars.append(0)

    context = {
        'order': order,
        'from_details': from_details,
        'to_details': to_details,
        'total_qty': total_qty,
        'bars': bars,
        'barcode_val': barcode_val,
        'tracking_number': tracking_number,
        'shipment_id': shipment_id,
        'shiprocket_order_id': shiprocket_order_id,
        'courier_name': courier_name,
    }
    return render(request, 'orders/shipping_label.html', context)


@login_required
def print_handover_manifest(request):
    """
    Seller/Admin: Generate and print a Courier Handover Manifest (Handover Sheet)
    for selected orders.
    """
    role = getattr(request.user, 'role', 'customer')
    
    order_ids = request.GET.getlist('selected_orders')
    if not order_ids and 'selected_orders' in request.GET:
        val = request.GET.get('selected_orders')
        if val:
            order_ids = [x.strip() for x in val.split(',') if x.strip()]

    if not order_ids:
        messages.error(request, "No orders selected for handover manifest.")
        if role == 'seller':
            return redirect('orders:seller_orders')
        return redirect('orders:admin_orders')

    from items.models import SellerProfile
    
    filter_seller = None
    if role == 'seller':
        if not hasattr(request.user, 'seller_profile'):
            messages.error(request, "Only verified sellers can access this page.")
            return redirect('shop:home')
        seller = request.user.seller_profile
        filter_seller = seller
        orders = Order.objects.filter(
            unique_order_id__in=order_ids,
            items__seller=seller
        ).distinct().prefetch_related('items__product', 'items__seller')
    elif request.user.is_staff or request.user.is_superuser:
        seller_id = request.GET.get('seller_id')
        if seller_id:
            seller = get_object_or_404(SellerProfile, pk=seller_id)
            filter_seller = seller
            orders = Order.objects.filter(
                unique_order_id__in=order_ids,
                items__seller=seller
            ).distinct().prefetch_related('items__product', 'items__seller')
        else:
            orders = Order.objects.filter(
                unique_order_id__in=order_ids
            ).distinct().prefetch_related('items__product', 'items__seller')
            seller = orders.first().items.first().seller if orders.exists() and orders.first().items.exists() else None
            filter_seller = None
    else:
        messages.error(request, "Access denied.")
        return redirect('shop:home')

    if not orders.exists():
        messages.error(request, "No matching orders found.")
        if role == 'seller':
            return redirect('orders:seller_orders')
        return redirect('orders:admin_orders')

    # Gather seller address info (Ship From details)
    from_details = {}
    if seller:
        shop_addr = getattr(seller, 'shop_address', None)
        if shop_addr:
            address_parts = [shop_addr.address_line1]
            if shop_addr.address_line2:
                address_parts.append(shop_addr.address_line2)
            from_details = {
                'name': shop_addr.shop_name or seller.shop_name,
                'address': ", ".join(address_parts),
                'city': shop_addr.city,
                'state': shop_addr.state,
                'pincode': shop_addr.postal_code,
                'phone': seller.phone or request.user.phone,
            }
        else:
            seller_addr = seller.address or {}
            from_details = {
                'name': seller.shop_name,
                'address': seller_addr.get('address', ''),
                'city': seller_addr.get('city', ''),
                'state': seller_addr.get('state', ''),
                'pincode': seller_addr.get('postalCode', '') or seller_addr.get('pincode', ''),
                'phone': seller.phone or request.user.phone,
            }
    else:
        # Default fallback
        from django.conf import settings
        from_details = {
            'name': 'StallCart Center',
            'address': 'StallCart main hub office',
            'city': 'Mumbai',
            'state': 'Maharashtra',
            'pincode': '400001',
            'phone': '—',
        }

    manifest_items = []
    total_qty = 0
    import datetime
    
    for order in orders:
        if filter_seller:
            items = order.items.filter(seller=filter_seller)
        else:
            items = order.items.all()
            
        for item in items:
            tracking_number = item.tracking_number or order.tracking_number
            courier_name = item.courier_name or order.courier_name or 'Shiprocket'
            
            # Generate Code 39-like vector barcode bars
            barcode_val = tracking_number or order.unique_order_id
            barcode_str = f"*{barcode_val}*"
            bars = []
            for char in barcode_str:
                val = ord(char)
                for i in range(9):
                    bars.append(1 if (val & (1 << (i % 8))) else 0)
                    bars.append(0)
            
            total_qty += item.quantity
            manifest_items.append({
                'order': order,
                'item': item,
                'product': item.product,
                'variant': item.variant,
                'quantity': item.quantity,
                'awb': tracking_number or '—',
                'courier': courier_name,
                'customer_name': order.shipping_address.get('name') if order.shipping_address else (order.billing_address.get('name') if order.billing_address else '—'),
                'destination': f"{order.shipping_address.get('city')}, {order.shipping_address.get('state')} - {order.shipping_address.get('postal_code')}" if order.shipping_address else '—',
                'bars': bars,
                'barcode_val': barcode_val,
            })

    # Sort items by courier name then order id for clean layout
    manifest_items.sort(key=lambda x: (x['courier'], x['order'].unique_order_id))

    manifest_date = datetime.datetime.now()
    manifest_id = f"MNF-{manifest_date.strftime('%Y%m%d%H%M')}-{seller.id if seller else '0'}"

    context = {
        'seller': seller,
        'from_details': from_details,
        'manifest_id': manifest_id,
        'manifest_date': manifest_date,
        'manifest_items': manifest_items,
        'total_shipments': len(manifest_items),
        'total_qty': total_qty,
    }
    return render(request, 'orders/handover_manifest.html', context)


# ==================== ADMIN VIEWS ====================

# @login_required
# @user_passes_test(lambda u: u.is_superuser)
@admin_only
def admin_orders(request):
    """Admin: View all orders system-wide"""
    orders = Order.objects.select_related('user', 'delivery_task__partner').prefetch_related('items__product').order_by('-created_at')
    
    # ── Search & Filter ──────────────────────────────────────────
    from django.db.models import Q
    from datetime import datetime
    
    q = request.GET.get('q', '').strip()
    if q:
        query = Q(unique_order_id__icontains=q) | \
                Q(user__full_name__icontains=q) | \
                Q(user__phone__icontains=q) | \
                Q(guest_email__icontains=q) | \
                Q(guest_phone__icontains=q)
        
        # Support inline date search (e.g. YYYY-MM-DD)
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(q, fmt).date()
                query |= Q(created_at__date=dt)
                break
            except ValueError:
                continue
        orders = orders.filter(query)
        
    date_filter = request.GET.get('date', '').strip()
    if date_filter:
        try:
            dt = datetime.strptime(date_filter, "%Y-%m-%d").date()
            orders = orders.filter(created_at__date=dt)
        except ValueError:
            pass
            
    status = request.GET.get('status')
    if status:
        orders = orders.filter(status=status)
        
    pending_count = Order.objects.filter(status='pending').count()
    delivered_count = Order.objects.filter(status='delivered').count()
    
    pending_returns = ReturnRequest.objects.filter(
        status__in=['requested', 'approved', 'pickup_scheduled', 'picked_up', 'received']
    ).select_related('order_item__product', 'order_item__order', 'order_item__variant').order_by('-created_at')
    
    context = {
        'orders': orders, 
        'filters': request.GET.dict(),
        'pending_returns': pending_returns,
        'pending_count': pending_count,
        'delivered_count': delivered_count,
    }
    return render(request, 'orders/admin_orders.html', context)

@admin_only
def admin_order_detail(request, order_id):
    """Admin: Full order detail view"""
    order = get_object_or_404(Order, unique_order_id=order_id)
    
    # Live Shiprocket sync (syncs item levels too!)
    sync_shiprocket_tracking(order)
    
    # Compile a list of distinct shipments in the order for display
    shipments_list = []
    all_tracking_numbers = list(order.items.exclude(tracking_number__isnull=True).exclude(tracking_number='').values_list('tracking_number', flat=True).distinct())
    
    if order.tracking_number and order.tracking_number not in all_tracking_numbers:
        all_tracking_numbers.append(order.tracking_number)
        
    for t_num in all_tracking_numbers:
        courier_name = "Shiprocket"
        shiprocket_status = None
        tracking_url = f"https://shiprocket.co/tracking/{t_num}"
        
        if order.tracking_number == t_num:
            courier_name = order.courier_name or courier_name
            shiprocket_status = order.shiprocket_status
            tracking_url = order.tracking_url
            
        item_match = order.items.filter(tracking_number=t_num).first()
        if item_match:
            courier_name = item_match.courier_name or courier_name
            shiprocket_status = item_match.shiprocket_status or shiprocket_status
            tracking_url = item_match.tracking_url or tracking_url
            
        shipments_list.append({
            'tracking_number': t_num,
            'courier_name': courier_name,
            'shiprocket_status': shiprocket_status,
            'tracking_url': tracking_url,
        })

    # Compile per-seller financial & settlement summaries for this order
    from collections import defaultdict
    seller_payout_summaries = {}
    items_by_seller = defaultdict(list)
    for it in order.items.select_related('seller', 'seller__user', 'product', 'product__category', 'variant').prefetch_related('settlements', 'return_requests'):
        items_by_seller[it.seller].append(it)
        
    unsettled_sellers_count = 0
    for seller, s_items in items_by_seller.items():
        # Exclude returned, cancelled, or returning items from payout calculations
        payable_items = [it for it in s_items if not it.is_return_or_cancelled]
        returned_or_cancelled_items = [it for it in s_items if it.is_return_or_cancelled]

        total_val = sum((it.total for it in payable_items), Decimal('0.00'))
        total_comm = sum((it.commission_amount for it in payable_items), Decimal('0.00'))
        net_payout = sum((it.seller_earnings for it in payable_items), Decimal('0.00'))
        
        # Check settlements
        settled_items = [it for it in s_items if it.payout_status == 'received']
        pending_items = [it for it in s_items if it.payout_status == 'pending']
        due_items = [it for it in payable_items if it.payout_status == 'due']
        in_transit_items = [it for it in payable_items if it.payout_status == 'in_transit']
        not_shipped_items = [it for it in payable_items if it.payout_status == 'not_shipped']
        
        latest_sett = None
        for it in s_items:
            s = it.latest_settlement
            if s:
                latest_sett = s
                break
                
        if len(settled_items) == len(payable_items) and len(payable_items) > 0:
            payout_status = 'settled'
        elif len(pending_items) > 0:
            payout_status = 'pending'
        elif len(returned_or_cancelled_items) == len(s_items) or (net_payout <= Decimal('0.00') and len(settled_items) == 0):
            payout_status = 'cancelled'  # No payout due: all items returned, RTO, not picked, or cancelled
        elif len(due_items) > 0:
            payout_status = 'due'  # Delivered items awaiting payout
            unsettled_sellers_count += 1
        elif len(in_transit_items) > 0:
            payout_status = 'in_transit'  # Shipped / In transit (payable after delivery)
        elif len(not_shipped_items) > 0:
            payout_status = 'not_shipped'  # Not yet shipped or picked
        else:
            payout_status = 'cancelled'
            
        has_bank = bool(seller.bank_name and seller.account_number and seller.ifsc_code)
        
        seller_payout_summaries[seller.id] = {
            'seller': seller,
            'items': s_items,
            'items_count': len(s_items),
            'payable_items_count': len(payable_items),
            'has_returned_items': len(returned_or_cancelled_items) > 0,
            'returned_items_count': len(returned_or_cancelled_items),
            'gross_total': total_val,
            'commission': total_comm,
            'net_payout': net_payout,
            'status': payout_status,
            'latest_settlement': latest_sett,
            'has_bank_details': has_bank,
            'unsettled_item_ids': [it.id for it in payable_items if it.payout_status in ('due', 'in_transit')],
        }
        
    activity_logs = order.activity_logs.all().order_by('-created_at')
    all_status_logs = order.status_logs.all().order_by('-timestamp')

    context = {
        'order': order,
        'shipments_list': shipments_list,
        'seller_payout_summaries': seller_payout_summaries,
        'seller_payout_list': list(seller_payout_summaries.values()),
        'unsettled_sellers_count': unsettled_sellers_count,
        'activity_logs': activity_logs,
        'all_status_logs': all_status_logs,
    }
    return render(request, 'orders/admin_order_detail.html', context)

@require_POST
@admin_only
def admin_update_status(request, order_id):
    """Admin: Update any order status"""
    order = get_object_or_404(Order, unique_order_id=order_id)
    data = json.loads(request.body)
    new_status = data.get('status')
    
    if new_status not in dict(Order.STATUS_CHOICES) or new_status == 'cancelled':
        return JsonResponse({'error': 'Invalid status'}, status=400)
    
    with transaction.atomic():
        old_status = order.status
        order.status = new_status
        order.shiprocket_status = None
        order.status_updated_at = timezone.now()
        if new_status == 'delivered':
            order.delivered_at = timezone.now()
        order.save()
        
        # Propagate status to all items
        for item in order.items.all():
            item.status = new_status
            item.shiprocket_status = None
            if new_status == 'shipped':
                item.shipped_at = timezone.now()
            elif new_status == 'delivered':
                item.delivered_at = timezone.now()
            item.save(update_fields=['status', 'shipped_at', 'delivered_at', 'shiprocket_status', 'updated_at'])
        
        OrderStatusLog.objects.create(
            order=order, old_status=old_status, new_status=new_status,
            changed_by=request.user, remarks='Updated by admin'
        )
        
        if new_status in ['confirmed', 'processing']:
            from delivery.delivery_services import auto_push_order_to_shiprocket
            transaction.on_commit(lambda: auto_push_order_to_shiprocket(order))
    
    if new_status != old_status:
        try:
            if new_status in ['pending', 'confirmed']:
                notify_order_placed(order)
            elif new_status == 'shipped':
                notify_order_shipped(order, order.tracking_number)
            elif new_status == 'out_for_delivery':
                notify_order_out_for_delivery(order)
            elif new_status == 'delivered':
                notify_order_delivered(order)
        except Exception as e:
            logger.error(f"[FCM] Admin update notification failed for order {order.id} (status: {new_status}): {e}")
    
    return JsonResponse({'status': 'success'})

# ==================== WEBHOOKS ====================

# @require_POST
# def razorpay_webhook(request):
#     """Handle Razorpay payment events"""
#     signature = request.META.get('HTTP_X_RAZORPAY_SIGNATURE')
#     body = request.body
    
#     try:
#         razorpay_client.utility.verify_webhook_signature(
#             body.decode('utf-8'), signature, settings.RAZORPAY_WEBHOOK_SECRET
#         )
        
#         event = json.loads(body)
#         if event.get('event') == 'payment.captured':
#             payment = event['payload']['payment']['entity']
#             order = Order.objects.filter(razorpay_payment_id=payment['id']).first()
            
#             if order:
#                 with transaction.atomic():
#                     order.payment_status = 'paid'
#                     if order.status == 'pending':
#                         order.status = 'confirmed'
#                         order.status_updated_at = timezone.now()
#                         OrderStatusLog.objects.create(
#                             order=order, old_status='pending', new_status='confirmed',
#                             remarks='Payment captured via Razorpay'
#                         )
#                     order.save()
                    
#                     for item in order.items.all():
#                         item.product.stock -= item.quantity
#                         item.product.save()
        
#         return HttpResponse(status=200)
#     except Exception as e:
#         logger.error(f"Razorpay webhook error: {e}")
#         return HttpResponse(status=400)


@csrf_exempt  # Razorpay webhooks don't send CSRF
def razorpay_webhook(request):
    """
    Handle Razorpay webhook events:
    - payment.captured (for order confirmation fallback)
    - refund.processed (mark refund as completed)
    - refund.failed (alert admin)
    """
    
    
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    # Verify webhook signature
    signature = request.META.get('HTTP_X_RAZORPAY_SIGNATURE')
    if not signature or not hasattr(settings, 'RAZORPAY_WEBHOOK_SECRET'):
        return JsonResponse({'error': 'Missing signature or secret'}, status=400)
    
    expected_signature = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode(),
        request.body,
        hashlib.sha256
    ).hexdigest()
    
    if not hmac.compare_digest(signature, expected_signature):
        logger.warning("Razorpay webhook signature mismatch")
        return JsonResponse({'error': 'Invalid signature'}, status=400)
    
    try:
        event = json.loads(request.body)
        entity = event.get('payload', {}).get('refund', {}).get('entity', {})
        event_type = event.get('event', '')
        
        if event_type == 'refund.processed' and entity.get('status') == 'processed':
            razorpay_refund_id = entity.get('id')
            return_req = ReturnRequest.objects.filter(
                razorpay_refund_id=razorpay_refund_id
            ).first()
            
            if return_req:
                return_req.refund_status = 'completed'
                return_req.save(update_fields=['refund_status', 'updated_at'])
                logger.info(f"Refund {razorpay_refund_id} marked as completed")
                # Optional: Notify customer refund completed
                # send_refund_completed_notification(return_req)
        
        elif event_type == 'refund.failed':
            razorpay_refund_id = entity.get('id')
            return_req = ReturnRequest.objects.filter(
                razorpay_refund_id=razorpay_refund_id
            ).first()
            if return_req:
                return_req.refund_status = 'failed'
                return_req.refund_failure_reason = entity.get('error', {}).get('description', 'Unknown error')
                return_req.save(update_fields=['refund_status', 'refund_failure_reason', 'updated_at'])
                logger.error(f"Refund {razorpay_refund_id} failed: {return_req.refund_failure_reason}")
                # Optional: Alert admin
                # send_admin_alert(f"Refund failed for Return #{return_req.id}")
        
        return JsonResponse({'status': 'ok'}, status=200)
        
    except Exception as e:
        logger.exception(f"Error processing Razorpay webhook: {e}")
        return JsonResponse({'error': 'Internal error'}, status=500)
@csrf_exempt
@require_POST
def shiprocket_webhook(request):
    """Handle Shiprocket delivery tracking updates"""
    try:
        data = json.loads(request.body)
        
        # Extract AWB and Order ID
        awb = data.get('awb')
        order_id = data.get('order_id')
        sr_status = data.get('current_status')
        
        if not awb and not order_id:
            logger.warning("Shiprocket webhook received with no AWB or Order ID.")
            return HttpResponse("Missing AWB or Order ID", status=400)
            
        if not sr_status:
            logger.warning("Shiprocket webhook received with no current_status.")
            return HttpResponse("Missing current_status", status=400)
            
        # Find Order or OrderItem
        order_item = None
        order = None
        if awb:
            order_item = OrderItem.objects.filter(tracking_number=awb).first()
            if order_item:
                order = order_item.order
            else:
                order = Order.objects.filter(tracking_number=awb).first()
        if not order and order_id:
            order = Order.objects.filter(unique_order_id=order_id).first()
            
        if not order:
            logger.warning(f"Shiprocket webhook: Order not found for AWB={awb}, OrderID={order_id}")
            return HttpResponse("Order not found", status=404)
            
        status_map = SHIPROCKET_STATUS_MAP
        new_local_status = status_map.get(sr_status.lower())
        
        # Rank forward progression: pending(1) -> confirmed(2) -> processing(3) -> shipped(4) -> out_for_delivery(5) -> delivered(6)
        status_ranks = {
            'pending': 1,
            'confirmed': 2,
            'processing': 3,
            'shipped': 4,
            'out_for_delivery': 5,
            'delivered': 6,
        }
        
        with transaction.atomic():
            order.shiprocket_status = sr_status
            order.save(update_fields=['shiprocket_status', 'updated_at'])
            
            if new_local_status:
                if order_item:
                    # Update status of specific order item
                    order_item.shiprocket_status = sr_status
                    
                    # Prevent downgrading terminal or more advanced statuses
                    allow_item_transition = True
                    current_rank = status_ranks.get(order_item.status)
                    target_rank = status_ranks.get(new_local_status)
                    
                    if order_item.status == 'delivered':
                        allow_item_transition = False
                    elif new_local_status == 'delivered':
                        allow_item_transition = order_item.status not in ('cancelled', 'refund_initiated', 'refunded')
                    elif current_rank and target_rank and target_rank < current_rank:
                        allow_item_transition = False
                    elif order_item.status in ('cancelled', 'refund_initiated', 'refunded', 'returned'):
                        allow_item_transition = False
                    elif new_local_status == 'cancelled' and order_item.status in ('confirmed', 'processing', 'shipped', 'out_for_delivery'):
                        allow_item_transition = False
                        logger.warning(f"Shiprocket Webhook reported 'cancelled' for active item {order_item.id} on order {order.unique_order_id}. Preventing auto-cancellation and auto-refund loop.")
                    elif new_local_status == 'returned_to_source' and order_item.status in ('shipped', 'out_for_delivery'):
                        if sr_status.lower() not in ('rto delivered', 'rto_delivered', 'rto acknowledged', 'rto_acknowledged'):
                            allow_item_transition = False
                            logger.info(f"Shiprocket Webhook reported '{sr_status}' for item {order_item.id}. Keeping active in '{order_item.status}' for reattempt.")

                    if allow_item_transition and order_item.status != new_local_status:
                        old_status = order.status
                        order_item.status = new_local_status
                        if new_local_status == 'delivered':
                            order_item.delivered_at = timezone.now()
                        elif new_local_status == 'shipped' and not order_item.shipped_at:
                            order_item.shipped_at = timezone.now()
                        order_item.save(update_fields=['status', 'shipped_at', 'delivered_at', 'shiprocket_status', 'updated_at'])
                        
                        # Recalculate overall status
                        order.update_overall_status()
                        
                        logger.info(f"Shiprocket Webhook: Updated order item {order_item.id}. Status: {new_local_status}. Order status recalculated to {order.status}")
                    else:
                        order_item.save(update_fields=['shiprocket_status', 'updated_at'])
                else:
                    # Fallback to updating the overall order status and items
                    tracking_updated = False
                    if awb and not order.tracking_number:
                        order.tracking_number = awb
                        tracking_updated = True

                    # Check overall order progression rank
                    allow_order_transition = True
                    current_order_rank = status_ranks.get(order.status)
                    target_order_rank = status_ranks.get(new_local_status)
                    
                    if order.status == 'delivered':
                        allow_order_transition = False
                    elif new_local_status == 'delivered':
                        allow_order_transition = order.status not in ('cancelled', 'refund_initiated', 'refunded')
                    elif current_order_rank and target_order_rank and target_order_rank < current_order_rank:
                        allow_order_transition = False
                    elif order.status in ('cancelled', 'refund_initiated', 'refunded', 'returned'):
                        allow_order_transition = False
                    elif new_local_status == 'cancelled' and order.status in ('confirmed', 'processing', 'shipped', 'out_for_delivery'):
                        allow_order_transition = False
                        logger.warning(f"Shiprocket Webhook reported 'cancelled' for active order {order.unique_order_id}. Preventing auto-cancellation and auto-refund loop.")
                    elif new_local_status == 'returned_to_source' and order.status in ('shipped', 'out_for_delivery'):
                        if sr_status.lower() not in ('rto delivered', 'rto_delivered', 'rto acknowledged', 'rto_acknowledged'):
                            allow_order_transition = False
                            logger.info(f"Shiprocket Webhook reported '{sr_status}' for order {order.unique_order_id}. Keeping active in '{order.status}' for reattempt.")

                    if (allow_order_transition and new_local_status != order.status) or tracking_updated:
                        old_status = order.status
                        update_fields = ['updated_at', 'shiprocket_status']
                        
                        if allow_order_transition and new_local_status != order.status:
                            order.status = new_local_status
                            update_fields.append('status')
                            if new_local_status == 'delivered':
                                order.delivered_at = timezone.now()
                                update_fields.append('delivered_at')
                            elif new_local_status == 'shipped' and not order.shipped_at:
                                order.shipped_at = timezone.now()
                                update_fields.append('shipped_at')
                                
                        if tracking_updated:
                            update_fields.append('tracking_number')
                            
                        order.save(update_fields=update_fields)
                        
                        # Sync down to all order items that don't have separate tracking numbers
                        items_to_sync = order.items.filter(tracking_number__isnull=True) | order.items.filter(tracking_number='')
                        for item in items_to_sync:
                            item_current_rank = status_ranks.get(item.status)
                            if item.status != 'delivered' and not (item_current_rank and target_order_rank and target_order_rank < item_current_rank):
                                item.status = new_local_status
                                if new_local_status == 'shipped':
                                    item.shipped_at = timezone.now()
                                elif new_local_status == 'delivered':
                                    item.delivered_at = timezone.now()
                            item.shiprocket_status = sr_status
                            item.save(update_fields=['status', 'shipped_at', 'delivered_at', 'shiprocket_status', 'updated_at'])

                        if allow_order_transition and new_local_status != old_status:
                            OrderStatusLog.objects.create(
                                order=order,
                                old_status=old_status,
                                new_status=new_local_status,
                                remarks=f"Automatic update via Shiprocket Webhook (AWB: {awb}, status: {sr_status})"
                            )
                            logger.info(f"Shiprocket Webhook: Updated order {order.unique_order_id}. Status: {old_status} -> {order.status}.")
            
        return HttpResponse("OK", status=200)
        
    except json.JSONDecodeError:
        logger.error("Shiprocket webhook: Invalid JSON payload received.")
        return HttpResponse("Invalid JSON", status=400)
    except Exception as e:
        logger.exception(f"Shiprocket webhook error: {e}")
        return HttpResponse(f"Internal Error: {e}", status=500)

# ==================== PUBLIC/UTILITY ====================

@require_GET
def track_order_public(request, order_id):
    """Public order tracking (like Flipkart) - no login required"""
    order = get_object_or_404(Order, unique_order_id=order_id)
    
    if order.status not in ['shipped', 'out_for_delivery', 'delivered']:
        if order.guest_email and order.guest_email != request.GET.get('email'):
            return render(request, 'orders/tracking_not_found.html', {'order_id': order_id})
    
    # Live Shiprocket sync
    shiprocket_tracking = sync_shiprocket_tracking(order)
    
    timeline = build_cleaned_timeline(order)
    context = {
        'order': order, 
        'timeline': timeline,
        'shiprocket_tracking': shiprocket_tracking
    }
    return render(request, 'orders/track_public.html', context)

def order_success(request, order_id):
    """Order success page after payment"""
    order = get_object_or_404(Order, unique_order_id=order_id)
    
    # Optional: Log payment_id from query param for audit
    payment_id = request.GET.get('payment_id')
    if payment_id and order.razorpay_payment_id != payment_id:
        logger.warning(f"Payment ID mismatch for order {order_id}: DB={order.razorpay_payment_id}, URL={payment_id}")
    
    context = {'order': order}
    return render(request, 'orders/order_success.html', context)

def order_failed(request):
    """Order failed/cancelled page"""
    return render(request, 'orders/order_failed.html')



# Initialize Razorpay client (lazy load to avoid startup errors)
def get_razorpay_client():
    if not hasattr(settings, 'RAZORPAY_KEY_ID') or not settings.RAZORPAY_KEY_ID:
        return None
    return razorpay.Client(
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
        timeout=30
    )


def is_seller_or_admin(user):
    """Check if user is admin or seller"""
    return user.is_authenticated and (user.is_staff or user.is_superuser or getattr(user, 'role', None) == 'seller')


@login_required
@user_passes_test(is_seller_or_admin)
@require_POST
def approve_return(request, return_id):
    """
    Approve, reject, mark received, or approve refund for a return request.
    
    POST payload:
    {
        "action": "approve" | "reject" | "mark_received" | "approve_refund",
        "rejection_reason": "string (required if action=reject)"
    }
    """
    try:
        import json
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload'}, status=400)
    
    action = data.get('action', '').lower()
    if action not in ['approve', 'reject', 'mark_received', 'approve_refund']:
        return JsonResponse({'status': 'error', 'message': 'Invalid action. Use "approve", "reject", "mark_received", or "approve_refund"'}, status=400)
    
    # Get return request with related objects
    return_req = get_object_or_404(
        ReturnRequest.objects.select_related(
            'order_item', 
            'order_item__order',
            'order_item__product',
            'order_item__variant'
        ),
        id=return_id
    )
    
    # Permission check: seller can only manage returns for their own products
    if not request.user.is_staff and not request.user.is_superuser:
        if not hasattr(request.user, 'seller_profile') or return_req.order_item.product.seller != request.user.seller_profile:
            return JsonResponse(
                {'status': 'error', 'message': 'You can only manage returns for your own products'}, 
                status=403
            )
            
    order_item = return_req.order_item
    order = order_item.order
    product = order_item.product
    variant = order_item.variant
    
    # === REJECT FLOW ===
    if action == 'reject':
        if return_req.status not in ['requested', 'received']:
            return JsonResponse({'status': 'error', 'message': f'Return request cannot be rejected from status {return_req.status}'}, status=400)
        rejection_reason = data.get('rejection_reason', '').strip()
        if not rejection_reason:
            return JsonResponse({'status': 'error', 'message': 'Rejection reason is required'}, status=400)
        
        return_req.status = 'rejected'
        return_req.rejection_reason = rejection_reason
        return_req.actioned_by = request.user
        return_req.actioned_at = timezone.now()
        return_req.save(update_fields=['status', 'rejection_reason', 'actioned_by', 'actioned_at', 'updated_at'])
        
        logger.info(f"Return #{return_id} rejected by {request.user}: {rejection_reason}")
        return JsonResponse({
            'status': 'success',
            'message': 'Return request rejected',
            'return_id': return_req.id,
            'new_status': 'rejected'
        })
        
    # === APPROVE RETURN REQUEST FLOW ===
    elif action == 'approve':
        if return_req.status != 'requested':
            return JsonResponse({'status': 'error', 'message': f'Return request is already {return_req.status}'}, status=400)
            
        return_req.status = 'approved'
        return_req.actioned_by = request.user
        return_req.actioned_at = timezone.now()
        return_req.save(update_fields=['status', 'actioned_by', 'actioned_at', 'updated_at'])
        
        logger.info(f"Return #{return_id} approved (pickup authorized) by {request.user}")
        return JsonResponse({
            'status': 'success',
            'message': 'Return request approved. Courier pickup authorized.',
            'return_id': return_req.id,
            'new_status': 'approved'
        })

    # === MARK RECEIVED FLOW ===
    elif action == 'mark_received':
        if return_req.status not in ['approved', 'pickup_scheduled', 'picked_up']:
            return JsonResponse({'status': 'error', 'message': f'Return request cannot be marked as received from status {return_req.status}'}, status=400)
            
        return_req.status = 'received'
        return_req.save(update_fields=['status', 'updated_at'])
        
        logger.info(f"Return #{return_id} marked as received at warehouse by {request.user}")
        return JsonResponse({
            'status': 'success',
            'message': 'Return marked as received at warehouse.',
            'return_id': return_req.id,
            'new_status': 'received'
        })

    # === APPROVE REFUND FLOW ===
    elif action == 'approve_refund':
        if return_req.status != 'received':
            return JsonResponse({'status': 'error', 'message': f'Refund can only be approved for received returns. Current status: {return_req.status}'}, status=400)
            
        with transaction.atomic():
            # 1. Restock the product/variant
            qty_to_restock = return_req.quantity
            if variant:
                variant.stock = (variant.stock or 0) + qty_to_restock
                variant.save(update_fields=['stock', 'updated_at'])
                logger.info(f"Restocked {qty_to_restock} units of variant #{variant.id}")
            else:
                product.stock = (product.stock or 0) + qty_to_restock
                product.save(update_fields=['stock', 'updated_at'])
                logger.info(f"Restocked {qty_to_restock} units of product #{product.id}")
            
            # 2. Mark order item as returned
            order_item.is_returned = True
            order_item.returned_quantity = (order_item.returned_quantity or 0) + qty_to_restock
            order_item.save(update_fields=['is_returned', 'returned_quantity', 'updated_at'])
            
            # 3. Update return request status
            return_req.status = 'completed'
            return_req.refund_initiated_at = timezone.now()
            return_req.save(update_fields=['status', 'refund_initiated_at', 'updated_at'])
            
            # 4. Process refund based on payment method
            refund_result = _process_refund(order, return_req, qty_to_restock)
            
            # 5. Update order status if all items are returned
            _update_order_status_if_fully_returned(order)
            
        logger.info(f"Refund for return #{return_id} approved & processed by {request.user}, result: {refund_result}")
        return JsonResponse({
            'status': 'success',
            'message': 'Refund approved & processed successfully.',
            'return_id': return_req.id,
            'new_status': 'completed',
            'refund': refund_result,
            'restocked': {
                'product': product.name,
                'variant': variant.name if variant else None,
                'quantity': qty_to_restock
            }
        })



def _process_refund(order, return_req, qty_to_restock):
    """
    Internal helper: Process refund via Razorpay, Wallet, or credit to Wallet for COD.
    """
    payment_method = order.payment_method.lower()
    razorpay_payment_id = order.razorpay_payment_id
    refund_amount = return_req.refund_amount
    
    result = {
        'amount': float(refund_amount),
        'currency': 'INR',
        'method': payment_method,
        'status': 'pending',
        'razorpay_refund_id': None
    }
    
    # 1. Wallet Payment: Wallet concept is commented out/disabled; redirect to manual bank transfer
    if payment_method == 'wallet':
        return_req.refund_status = 'manual_pending'
        return_req.refund_method = 'bank'
        return_req.save(update_fields=['refund_status', 'refund_method', 'updated_at'])
        result['status'] = 'manual_pending'
        result['method'] = 'bank'
        result['note'] = 'Wallet payments are disabled; refund marked for manual bank transfer'
        return result
        
    # 2. Razorpay Payment: Try Razorpay API refund to source. Do NOT fallback to Wallet.
    elif payment_method == 'razorpay' and razorpay_payment_id:
        client = get_razorpay_client()
        if client:
            try:
                refund_data = {
                    'payment_id': razorpay_payment_id,
                    'amount': int(refund_amount * 100),
                    'notes': {
                        'return_id': return_req.id,
                        'order_id': order.id,
                        'reason': return_req.reason,
                        'initiated_by': return_req.actioned_by.phone if return_req.actioned_by else 'system'
                    }
                }
                razorpay_refund = client.refund.create(refund_data)
                return_req.razorpay_refund_id = razorpay_refund.get('id')
                return_req.refund_status = 'processing'
                return_req.refund_method = 'original'
                return_req.save(update_fields=['razorpay_refund_id', 'refund_status', 'refund_method', 'updated_at'])
                result['status'] = 'processing'
                result['razorpay_refund_id'] = razorpay_refund.get('id')
                return result
            except Exception as e:
                logger.error(f"Razorpay refund failed for returned item RTN-{return_req.id}: {e}")
                
        # Set status to failed instead of falling back to wallet
        return_req.refund_status = 'failed'
        return_req.refund_method = 'original'
        return_req.save(update_fields=['refund_status', 'refund_method', 'updated_at'])
        result['status'] = 'failed'
        result['note'] = 'Razorpay refund failed/skipped; marked as failed'
        return result
        
    # 3. COD Payment: COD has no online source, mark for manual bank transfer instead of wallet deposit
    elif payment_method == 'cod':
        return_req.refund_status = 'manual_pending'
        return_req.refund_method = 'bank'
        return_req.save(update_fields=['refund_status', 'refund_method', 'updated_at'])
        result['status'] = 'manual_pending'
        result['method'] = 'bank'
        result['note'] = 'COD order: refund marked for manual bank transfer'
        return result
        
    else:
        # Unknown/unsupported payment method: set to failed
        return_req.refund_status = 'failed'
        return_req.save(update_fields=['refund_status', 'updated_at'])
        result['status'] = 'failed'
        result['note'] = 'Unsupported payment method; marked as failed'
        return result


def _update_order_status_if_fully_returned(order):
    """
    Internal helper: If all items in an order are returned, 
    update order status to 'returned'.
    """
    total_items = order.items.count()
    returned_items = order.items.filter(is_returned=True).count()
    
    if total_items > 0 and total_items == returned_items:
        old_status = order.status
        order.status = 'returned'
        order.save(update_fields=['status', 'updated_at'])
        logger.info(f"Order #{order.id} status updated: {old_status} → returned (all items returned)")


@login_required
@user_passes_test(is_seller_or_admin)
@require_POST
def confirm_rto_refund(request, order_id):
    """
    Seller/Admin: Confirm returned items receipt at source and process refund to customer wallet.
    """
    order = get_object_or_404(Order, unique_order_id=order_id)
    
    # Permission check: seller can only manage their own products in that order
    is_seller = not request.user.is_staff and not request.user.is_superuser
    if is_seller:
        if not hasattr(request.user, 'seller_profile'):
            return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)
        seller = request.user.seller_profile
        items_to_rto = order.items.filter(seller=seller)
        if not items_to_rto.exists():
            return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)
    else:
        items_to_rto = order.items.all()
        
    if order.status != 'returned_to_source':
        has_rto_item = items_to_rto.filter(status='returned_to_source').exists()
        if not has_rto_item:
            return JsonResponse({'status': 'error', 'message': f'Order is in {order.status} state, and no items are in returned_to_source state'}, status=400)
        
    with transaction.atomic():
        # 1. Restock products/variants and update status to returned
        refund_amount = Decimal('0.00')
        for item in items_to_rto:
            if not item.is_returned:
                qty = item.quantity
                if item.variant:
                    item.variant.stock = (item.variant.stock or 0) + qty
                    item.variant.save(update_fields=['stock', 'updated_at'])
                else:
                    item.product.stock = (item.product.stock or 0) + qty
                    item.product.save(update_fields=['stock', 'updated_at'])
                    
                item.is_returned = True
                item.returned_quantity = qty
                item.status = 'returned'
                item.save(update_fields=['is_returned', 'returned_quantity', 'status', 'updated_at'])
                refund_amount += item.total
                
        if refund_amount <= 0:
            return JsonResponse({'status': 'error', 'message': 'No items to refund'}, status=400)
            
        # 2. Refund to customer
        refund_note = ""
        payment_method = order.payment_method.lower()
        if payment_method == 'wallet':
            order.payment_status = 'refunded'
            order.refund_amount = (order.refund_amount or Decimal('0.00')) + refund_amount
            order.refund_at = timezone.now()
            refund_note = f"RTO Refund: pending manual bank transfer of Rs. {refund_amount} (wallet disabled)"
        elif payment_method == 'razorpay' and order.razorpay_payment_id:
            client = get_razorpay_client()
            if client:
                try:
                    razorpay_refund = client.refund.create({
                        'payment_id': order.razorpay_payment_id,
                        'amount': int(refund_amount * 100),
                        'notes': {'order_id': order.unique_order_id, 'reason': 'RTO'}
                    })
                    order.razorpay_refund_id = razorpay_refund.get('id')
                    order.payment_status = 'refunded'
                    order.refund_amount = (order.refund_amount or Decimal('0.00')) + refund_amount
                    order.refund_at = timezone.now()
                    refund_note = f"refunded Rs. {refund_amount} to original source (Razorpay ID: {razorpay_refund.get('id')})"
                except Exception as e:
                    logger.error(f"RTO Razorpay refund failed for {order.unique_order_id}: {e}")
                    order.payment_status = 'failed'
                    refund_note = f"Razorpay refund of Rs. {refund_amount} failed; manual refund required"
            else:
                logger.error(f"RTO Razorpay refund failed for {order.unique_order_id}: Razorpay client not configured")
                order.payment_status = 'failed'
                refund_note = f"Razorpay client not configured; manual refund of Rs. {refund_amount} required"
        elif payment_method == 'cod':
            order.payment_status = 'refunded'
            order.refund_amount = (order.refund_amount or Decimal('0.00')) + refund_amount
            refund_note = f"COD refund: pending manual bank transfer of Rs. {refund_amount}"
        else:
            order.payment_status = 'failed'
            refund_note = f"Unsupported payment method; manual refund of Rs. {refund_amount} required"
        
        # 3. Update Order Status
        old_status = order.status
        order.update_overall_status()
        
        order.save(update_fields=['payment_status', 'refund_amount', 'refund_at', 'razorpay_refund_id', 'updated_at'])
        
        # 4. Log status change
        OrderStatusLog.objects.create(
            order=order,
            old_status=old_status,
            new_status=order.status,
            changed_by=request.user,
            remarks=f"RTO refund processed: {refund_note}"
        )
        
    return JsonResponse({
        'status': 'success',
        'message': f'RTO receipt confirmed. Refund details: {refund_note}.',
        'new_status': order.get_status_display()
    })


@login_required
@admin_only
@require_POST
def admin_trigger_payout_ajax(request, settlement_id):
    """Trigger RazorpayX payout for a settlement with strict anti-repayout checks."""
    from django.db import transaction
    with transaction.atomic():
        settlement = SellerSettlement.objects.select_for_update().filter(id=settlement_id).first()
        if not settlement:
            return JsonResponse({'status': 'error', 'message': 'Settlement not found'}, status=404)
        
        # Prevent duplicate payout
        if settlement.status == 'processed':
            return JsonResponse({'status': 'error', 'message': f'Settlement {settlement.settlement_id} is already processed/paid. Repayout is prevented.'}, status=400)

        if settlement.settled_at is not None:
            return JsonResponse({'status': 'error', 'message': f'Settlement {settlement.settlement_id} was already settled on {settlement.settled_at.strftime("%Y-%m-%d %H:%M")}. Repayout is prevented.'}, status=400)
        
        if settlement.razorpay_payout_id:
            return JsonResponse({'status': 'error', 'message': f'Payout has already been initiated for this settlement (Payout ID: {settlement.razorpay_payout_id}). Repayout is prevented.'}, status=400)

        if settlement.payment_reference and settlement.status != 'failed':
            return JsonResponse({'status': 'error', 'message': f'Settlement {settlement.settlement_id} already has a payment reference ({settlement.payment_reference}). Repayout is prevented.'}, status=400)
            
        try:
            req_data = json.loads(request.body) if request.body else {}
        except Exception:
            req_data = {}
        simulate = req_data.get('simulate') is True or request.GET.get('simulate') == '1'

        if simulate:
            from django.utils import timezone
            import uuid
            payout_id = f"pout_test_{uuid.uuid4().hex[:14]}"
            settlement.status = 'processed'
            settlement.razorpay_payout_id = payout_id
            settlement.payment_reference = payout_id
            settlement.settled_at = timezone.now()
            settlement.save()
            
            from orders.models import SystemActivityLog
            SystemActivityLog.log(
                event_type='settlement_processed',
                description=f"Simulated RazorpayX payout of ₹{settlement.amount} for seller {settlement.seller.shop_name} (Settlement ID: {settlement.settlement_id}). Test Payout ID: {payout_id}.",
                settlement=settlement,
                status='success'
            )
            settlement.send_notification_email()
            return JsonResponse({
                'status': 'success',
                'message': f"✅ [TEST MODE] Razorpay payout simulated successfully! Payout ID: {payout_id}. Email dispatched to seller."
            })

        from .razorpayx_service import initiate_payout
        success, msg = initiate_payout(settlement)
        
    if success:
        return JsonResponse({'status': 'success', 'message': msg})
    return JsonResponse({'status': 'error', 'message': msg}, status=400)


@login_required
@admin_only
@require_POST
def admin_mark_settlement_paid_ajax(request, settlement_id):
    """Admin: Mark a settlement as manually paid / settled with reference / UTR ID with strict anti-repayout checks."""
    from django.db import transaction
    try:
        data = json.loads(request.body)
    except Exception:
        data = request.POST
    
    payment_mode = (data.get('payment_mode') or 'Direct Bank Transfer / UPI').strip()
    reference = (data.get('payment_reference') or '').strip()
    notes = (data.get('notes') or '').strip()

    if not reference:
        mode_prefix = 'UPI' if 'UPI' in payment_mode.upper() else 'BANK'
        reference = f"{mode_prefix}-{timezone.now().strftime('%Y%m%d%H%M%S')}"
    elif payment_mode and not any(reference.upper().startswith(p) for p in ['UPI-', 'IMPS-', 'NEFT-', 'RTGS-', 'CASH-', 'MANUAL-']):
        mode_clean = payment_mode.split()[0].upper()
        reference = f"{mode_clean}-{reference}"

    with transaction.atomic():
        settlement = SellerSettlement.objects.select_for_update().filter(id=settlement_id).first()
        if not settlement:
            return JsonResponse({'status': 'error', 'message': 'Settlement not found'}, status=404)

        if settlement.status == 'processed':
            return JsonResponse({'status': 'error', 'message': f'Settlement {settlement.settlement_id} is already marked as processed/paid. Repayout is prevented.'}, status=400)

        if settlement.settled_at is not None:
            return JsonResponse({'status': 'error', 'message': f'Settlement {settlement.settlement_id} was already settled on {settlement.settled_at.strftime("%Y-%m-%d %H:%M")}. Repayout is prevented.'}, status=400)

        if settlement.razorpay_payout_id and settlement.status == 'processed':
            return JsonResponse({'status': 'error', 'message': f'Settlement {settlement.settlement_id} already has an active RazorpayX payout ({settlement.razorpay_payout_id}). Repayout is prevented.'}, status=400)

        if not (data.get('payment_reference') or '').strip() and settlement.payment_reference:
            # Use existing payment_reference if none was submitted in request
            reference = settlement.payment_reference

        if settlement.amount <= Decimal('0.00') and settlement.order_items.exists():
            settlement.recalculate_totals(save=False)

        settlement.status = 'processed'
        settlement.payment_reference = reference
        settlement.settled_at = timezone.now()
        settlement.save()
        
        from orders.models import SystemActivityLog
        log_desc = f"Admin {request.user.phone} marked settlement {settlement.settlement_id} as paid (₹{settlement.amount}) via {payment_mode} for {settlement.seller.shop_name}. Ref: {reference}."
        if notes:
            log_desc += f" Note: {notes}"
        SystemActivityLog.log(
            event_type='settlement_processed',
            description=log_desc,
            settlement=settlement,
            status='success'
        )
        
        settlement.send_notification_email()
        
    return JsonResponse({
        'status': 'success',
        'message': f'Settlement {settlement.settlement_id} marked as Paid successfully ({reference})!'
    })


@login_required
@admin_only
@require_POST
def admin_revert_settlement_ajax(request, settlement_id):
    """Admin: Revert a settlement back to pending state so it can be re-triggered via Razorpay or paid via another method."""
    from django.db import transaction
    from .models import SystemActivityLog
    
    try:
        data = json.loads(request.body) if request.body else {}
        reason = data.get('reason') or request.POST.get('reason') or ''
    except Exception:
        reason = request.POST.get('reason') or ''

    with transaction.atomic():
        settlement = SellerSettlement.objects.select_for_update().filter(id=settlement_id).first()
        if not settlement:
            return JsonResponse({'status': 'error', 'message': 'Settlement not found'}, status=404)

        prev_status = settlement.status
        prev_ref = settlement.payment_reference
        
        settlement.status = 'pending'
        settlement.settled_at = None
        settlement.payment_reference = None
        settlement.razorpay_payout_id = None
        settlement.email_sent = False
        settlement.save()

        log_msg = f"Admin {request.user.phone} reverted settlement {settlement.settlement_id} (was {prev_status}, ref {prev_ref}) back to pending."
        if reason:
            log_msg += f" Reason: {reason}"

        SystemActivityLog.log(
            event_type='settlement_reverted',
            description=log_msg,
            settlement=settlement,
            status='info'
        )

    return JsonResponse({
        'status': 'success',
        'message': f"Settlement {settlement.settlement_id} has been reset to Pending. You can now pay via Razorpay or Direct Bank Transfer."
    })


@login_required
@admin_only
@require_POST
def admin_delete_settlement_ajax(request, settlement_id):
    """Admin: Safely delete an empty (0 items) or unneeded pending settlement."""
    from .models import SystemActivityLog
    settlement = get_object_or_404(SellerSettlement, id=settlement_id)
    if settlement.status == 'processed' and settlement.order_items.count() > 0:
        return JsonResponse({'status': 'error', 'message': 'Cannot delete a processed settlement with items. Revert it first.'}, status=400)
    
    code = settlement.settlement_id
    item_count = settlement.order_items.count()
    settlement.delete()

    SystemActivityLog.log(
        event_type='settlement_deleted',
        description=f"Admin {request.user.phone} deleted settlement {code} ({item_count} items).",
        status='info'
    )
    return JsonResponse({'status': 'success', 'message': f'Settlement {code} deleted successfully.'})


@login_required
@admin_only
@require_POST
def admin_create_settlement_ajax(request, seller_id):
    """Create a new SellerSettlement and link the specified order items."""
    from items.models import SellerProfile
    seller = get_object_or_404(SellerProfile, id=seller_id)
    
    try:
        data = json.loads(request.body)
        order_item_ids = data.get('order_item_ids', [])
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload'}, status=400)
        
    if not order_item_ids:
        return JsonResponse({'status': 'error', 'message': 'No order items selected'}, status=400)
        
    from orders.models import OrderItem, SellerSettlement
    from django.utils import timezone
    from decimal import Decimal
    
    with transaction.atomic():
        from django.db.models import Q
        items = OrderItem.objects.select_for_update().filter(
            id__in=order_item_ids,
            seller=seller,
            is_returned=False
        ).filter(
            Q(status='delivered') | Q(order__status='delivered')
        ).exclude(
            settlements__status__in=['pending', 'processed']
        ).exclude(
            status__in=['cancelled', 'rto', 'rto_in_transit', 'rto_delivered', 'returned', 'failed', 'returned_to_source', 'refund_initiated', 'refunded', 'courier_failed_pickup', 'seller_unresponsive']
        ).exclude(
            order__status__in=['cancelled', 'failed', 'returned', 'returned_to_source', 'refund_initiated', 'refunded']
        ).exclude(
            return_requests__status__in=[
                'requested', 'approved', 'pickup_scheduled', 'picked_up', 
                'received', 'refund_initiated', 'completed'
            ]
        )
        
        valid_items = [it for it in items if not it.is_return_or_cancelled]
        if not valid_items:
            return JsonResponse({'status': 'error', 'message': 'None of the selected order items are eligible for settlement.'}, status=400)

        calc_amount = sum((it.seller_earnings for it in valid_items), Decimal('0.00'))
        calc_comm = sum((it.commission_amount for it in valid_items), Decimal('0.00'))

        settlement = SellerSettlement.objects.create(
            seller=seller,
            amount=calc_amount,
            commission_deducted=calc_comm,
            status='pending'
        )
        settlement.order_items.add(*valid_items)
        
    return JsonResponse({
        'status': 'success',
        'message': f'Settlement {settlement.settlement_id} created successfully with {len(valid_items)} item(s) (₹{calc_amount})!',
        'settlement_id': settlement.id
    })


@csrf_exempt
def razorpayx_webhook(request):
    """Handle RazorpayX Payout webhook events."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        event = json.loads(request.body)
        event_type = event.get('event')
        payload = event.get('payload', {})
        payout = payload.get('payout', {}).get('entity', {})
        
        payout_id = payout.get('id')
        reference_id = payout.get('reference_id')
        
        if event_type and payout_id:
            from orders.models import SellerSettlement
            settlement = SellerSettlement.objects.filter(razorpay_payout_id=payout_id).first()
            if not settlement and reference_id:
                settlement = SellerSettlement.objects.filter(settlement_id=reference_id).first()
                
            if settlement:
                if event_type == 'payout.processed':
                    settlement.status = 'processed'
                    settlement.payment_reference = payout_id
                    settlement.save(update_fields=['status', 'payment_reference', 'updated_at'])
                    settlement.send_notification_email()
                    logger.info(f"Payout {payout_id} processed for settlement {settlement.settlement_id}")
                elif event_type in ('payout.failed', 'payout.reversed'):
                    settlement.status = 'failed'
                    settlement.payment_reference = payout_id
                    settlement.save(update_fields=['status', 'payment_reference', 'updated_at'])
                    logger.error(f"Payout {payout_id} failed/reversed: {payout.get('failure_reason', 'Unknown reason')}")
                    
        return JsonResponse({'status': 'ok'}, status=200)
    except Exception as e:
        logger.exception(f"Error processing RazorpayX webhook: {e}")
        return JsonResponse({'error': 'Internal error'}, status=500)


@admin_only
def admin_toggle_jobs_ajax(request):
    """Admin: Toggle background jobs switch"""
    if not request.user.is_superuser and request.user.role != 'admin':
        return JsonResponse({'error': '🔐 Permission denied. Only superadmins can toggle background jobs.'}, status=403)
    from common.models import SiteSettings
    settings = SiteSettings.get_singleton()
    settings.enable_background_jobs = not settings.enable_background_jobs
    settings.save(update_fields=['enable_background_jobs'])
    return JsonResponse({
        'status': 'success',
        'enable_background_jobs': settings.enable_background_jobs
    })


@require_POST
@login_required
def authorized_cancel_order(request, order_id):
    """
    Unified cancellation endpoint for Admin, Staff, and Sellers.
    - Admin/Staff: Can cancel any active items/orders at any status.
    - Sellers: Can cancel only their own items, only when status is pending, confirmed, or processing.
    - Triggers restocking, live refund (Razorpay/Wallet), and Shiprocket shipment cancellation.
    """
    from decimal import Decimal
    from accounts.models import Wallet
    from delivery.delivery_services import ShiprocketService
    from orders.models import SystemActivityLog
    
    order = get_object_or_404(Order, unique_order_id=order_id)
    
    # 1. Permission check: must be admin/staff or seller
    user = request.user
    is_admin_or_staff = user.is_superuser or user.is_staff or (hasattr(user, 'role') and user.role == 'admin')
    is_seller = hasattr(user, 'role') and user.role == 'seller' and hasattr(user, 'seller_profile')
    
    if not (is_admin_or_staff or is_seller):
        return JsonResponse({'status': 'error', 'message': 'Permission denied. Only admins, staff, or sellers can perform this action.'}, status=403)
        
    try:
        data = json.loads(request.body)
    except Exception:
        data = {}
        
    item_ids = data.get('item_ids', [])
    reason = data.get('reason', 'other')
    remarks = data.get('remarks', '')
    
    active_states = ['pending', 'confirmed', 'processing', 'shipped', 'out_for_delivery']
    
    with transaction.atomic():
        # lock the order for update
        order = Order.objects.select_for_update().get(pk=order.pk)
        
        # 2. Identify and validate items to cancel
        if not item_ids:
            if is_admin_or_staff:
                items_to_cancel = order.items.filter(status__in=active_states)
            else:
                seller = user.seller_profile
                items_to_cancel = order.items.filter(seller=seller, status__in=['pending', 'confirmed', 'processing'])
        else:
            items_to_cancel = order.items.filter(id__in=item_ids)
            if items_to_cancel.count() != len(item_ids):
                return JsonResponse({'status': 'error', 'message': 'Some requested items do not belong to this order.'}, status=400)
                
        if not items_to_cancel.exists():
            return JsonResponse({'status': 'error', 'message': 'No active/cancellable items found to cancel.'}, status=400)
            
        # 3. Role-based constraints validation
        for item in items_to_cancel:
            if is_seller:
                if item.seller != user.seller_profile:
                    return JsonResponse({'status': 'error', 'message': f"You are not authorized to cancel item '{item.product.name}'."}, status=403)
                if item.status not in ['pending', 'confirmed', 'processing']:
                    return JsonResponse({'status': 'error', 'message': f"Cannot cancel item '{item.product.name}' as it is already '{item.get_status_display()}'."}, status=400)
            else:
                if item.status not in active_states:
                    return JsonResponse({'status': 'error', 'message': f"Item '{item.product.name}' is already '{item.get_status_display()}' and cannot be cancelled."}, status=400)
                    
        # 4. Restock, update item status, and calculate refund amount
        refund_amount = Decimal('0.00')
        shiprocket_order_ids = []
        
        for item in items_to_cancel:
            # Restock if not already returned/restocked
            if not item.is_returned:
                qty = item.quantity
                product = item.product
                variant = item.variant
                if variant:
                    variant.stock = (variant.stock or 0) + qty
                    variant.save(update_fields=['stock', 'updated_at'])
                    product.update_stock_from_variants()
                else:
                    product.stock = (product.stock or 0) + qty
                    product.save(update_fields=['stock', 'updated_at'])
                
                item.is_returned = True
                item.returned_quantity = qty
                
            item.status = 'cancelled'
            item.save(update_fields=['status', 'is_returned', 'returned_quantity', 'updated_at'])
            
            refund_amount += item.total
            
            if item.shiprocket_order_id:
                shiprocket_order_ids.append(item.shiprocket_order_id)
                
        # Check if all items in the order are now cancelled / returned / refunded / etc.
        # Use direct model queries to bypass any ORM caching on the order instance
        from orders.models import OrderItem
        all_items = list(OrderItem.objects.filter(order=order))
        total_items = len(all_items)
        cancelled_or_refunded_items = sum(
            1 for item in all_items
            if item.status in ['cancelled', 'returned', 'returned_to_source', 'refund_initiated', 'refunded', 'courier_failed_pickup', 'seller_unresponsive']
        )

        if total_items > 0 and total_items == cancelled_or_refunded_items:
            # Full order cancellation: refund the remaining grand total (including delivery charge and minus discount)
            remaining_to_refund = order.total_amount - (order.refund_amount or Decimal('0.00'))
            if remaining_to_refund > 0:
                refund_amount = remaining_to_refund

        # 5. Process refund to source for prepaid orders
        refund_note = "No refund required (COD/unpaid)."
        payment_method = order.payment_method.lower()
        
        if order.payment_status == 'paid' and refund_amount > 0:
            if payment_method == 'razorpay' and order.razorpay_payment_id:
                client = get_razorpay_client()
                if client:
                    try:
                        razorpay_refund = client.refund.create({
                            'payment_id': order.razorpay_payment_id,
                            'amount': int(refund_amount * 100),
                            'notes': {
                                'order_id': order.unique_order_id,
                                'reason': f'Cancelled by {"Admin" if is_admin_or_staff else "Seller"}: {reason}',
                                'initiated_by': user.phone or user.email or 'system'
                            }
                        })
                        order.razorpay_refund_id = razorpay_refund.get('id')
                        order.refund_amount = (order.refund_amount or Decimal('0.00')) + refund_amount
                        order.refund_at = timezone.now()
                        refund_note = f"Refunded Rs. {refund_amount} to original source (Razorpay ID: {razorpay_refund.get('id')})"
                    except Exception as e:
                        logger.error(f"Razorpay refund failed during cancellation for order {order.unique_order_id}: {e}", exc_info=True)
                        order.payment_status = 'failed'
                        refund_note = f"Razorpay refund of Rs. {refund_amount} failed; manual refund required"
                else:
                    logger.error(f"Razorpay client not configured during cancellation for order {order.unique_order_id}")
                    order.payment_status = 'failed'
                    refund_note = f"Razorpay client not configured; manual refund of Rs. {refund_amount} required"
            elif payment_method == 'wallet':
                try:
                    wallet, created = Wallet.objects.get_or_create(user=order.user)
                    wallet.balance += refund_amount
                    wallet.save()
                    order.refund_amount = (order.refund_amount or Decimal('0.00')) + refund_amount
                    order.refund_at = timezone.now()
                    refund_note = f"Refunded Rs. {refund_amount} to StallCart Wallet."
                except Exception as e:
                    logger.error(f"Wallet refund failed during cancellation for order {order.unique_order_id}: {e}", exc_info=True)
                    refund_note = f"Wallet refund of Rs. {refund_amount} failed; manual refund required"
            elif payment_method == 'cod':
                refund_note = f"COD refund: pending manual refund of Rs. {refund_amount}"
            else:
                refund_note = f"Unsupported payment method; manual refund of Rs. {refund_amount} required"
                
        # Check if all items in the order are now cancelled / returned / refunded
        total_items = order.items.count()
        cancelled_or_refunded_items = order.items.filter(
            status__in=['cancelled', 'returned', 'returned_to_source', 'refund_initiated', 'refunded', 'courier_failed_pickup', 'seller_unresponsive']
        ).count()
        
        if total_items > 0 and total_items == cancelled_or_refunded_items:
            if order.payment_status == 'paid' and refund_amount > 0 and 'failed' not in refund_note:
                order.payment_status = 'refunded'
                
        order.save(update_fields=['payment_status', 'refund_amount', 'refund_at', 'razorpay_refund_id', 'updated_at'])
        
        # 6. Update overall order status
        old_status = order.status
        order.update_overall_status()
        
        if order.status == 'cancelled':
            order.cancelled_at = timezone.now()
            order.cancellation_reason = reason
            order.cancellation_remarks = remarks
            order.save(update_fields=['cancelled_at', 'cancellation_reason', 'cancellation_remarks', 'updated_at'])
            
        # 7. Cancel Shiprocket orders
        shiprocket_note = "No Shiprocket shipments required to cancel."
        if shiprocket_order_ids:
            try:
                srv = ShiprocketService()
                res = srv.cancel_shipment(shiprocket_order_ids)
                if res.get('success'):
                    shiprocket_note = f"Cancelled Shiprocket orders {', '.join(shiprocket_order_ids)} successfully."
                else:
                    err_msg = res.get('error', 'Unknown error')
                    shiprocket_note = f"⚠️ Failed to cancel Shiprocket orders {', '.join(shiprocket_order_ids)}: {err_msg}"
            except Exception as e:
                logger.error(f"Error calling Shiprocket cancel_shipment: {e}", exc_info=True)
                shiprocket_note = f"Error during auto-cancelling Shiprocket orders: {e}"
                
        # 8. Log the status change
        cancelled_item_names = [f"{item.product.name} (x{item.quantity})" for item in items_to_cancel]
        log_remarks = f"Cancelled item(s): {', '.join(cancelled_item_names)}. Reason: {reason}. Remarks: {remarks}."
        if refund_amount > 0:
            log_remarks += f" Refund: {refund_note}."
        log_remarks += f" Shiprocket: {shiprocket_note}."
        
        OrderStatusLog.objects.create(
            order=order,
            old_status=old_status,
            new_status=order.status,
            changed_by=user,
            remarks=log_remarks
        )
        
        SystemActivityLog.log(
            event_type='order_status',
            description=f"Items cancelled for order {order.unique_order_id} by {request.user.role if hasattr(request.user, 'role') else 'admin'}.",
            order=order,
            user=user,
            status='success',
            metadata={
                'cancelled_items': [item.id for item in items_to_cancel],
                'refund_amount': float(refund_amount),
                'shiprocket_order_ids': shiprocket_order_ids,
                'refund_note': refund_note,
                'shiprocket_note': shiprocket_note
            }
        )
        
    return JsonResponse({
        'status': 'success',
        'message': f"Successfully cancelled {items_to_cancel.count()} item(s).",
        'refund_note': refund_note,
        'shiprocket_note': shiprocket_note
    })


@admin_only
def admin_shiprocket_reconcile(request):
    """
    Admin: Manual trigger to reconcile all confirmed/processing orders
    whose items are missing tracking numbers or shiprocket order IDs.
    """
    if not request.user.is_superuser and request.user.role != 'admin':
        return JsonResponse({'error': '🔐 Permission denied. Only superadmins can run reconciliation.'}, status=403)
        
    from django.db.models import Q
    from delivery.delivery_services import auto_push_order_to_shiprocket
    
    # Fetch orders in confirmed/processing state that have any item missing tracking or shiprocket order ID
    orders_to_reconcile = Order.objects.filter(
        status__in=['confirmed', 'processing']
    ).filter(
        Q(items__shiprocket_order_id__isnull=True) | Q(items__shiprocket_order_id='') |
        Q(items__tracking_number__isnull=True) | Q(items__tracking_number='')
    ).distinct()
    
    total_reconciled = 0
    errors = []
    
    for order in orders_to_reconcile:
        try:
            # Trigger auto push (which checks/reconciles atomically per seller)
            auto_push_order_to_shiprocket(order)
            total_reconciled += 1
        except Exception as e:
            errors.append(f"Order {order.unique_order_id}: {str(e)}")
            
    message = f"Reconciliation process complete. Successfully processed {total_reconciled} order(s)."
    if errors:
        message += f" Had {len(errors)} error(s): {', '.join(errors[:5])}"
        
    return JsonResponse({
        'status': 'success',
        'message': message,
        'reconciled_count': total_reconciled,
        'errors_count': len(errors)
    })


@require_POST
@admin_only
def admin_reconcile_refunds_ajax(request):
    """Admin: Trigger refund reconciliation and settlement manually via AJAX"""
    if not request.user.is_superuser and request.user.role != 'admin':
        return JsonResponse({'error': '🔐 Permission denied. Only superadmins can trigger reconciliation.'}, status=403)
        
    from io import StringIO
    from django.core.management import call_command
    
    try:
        out = StringIO()
        call_command('reconcile_refunds', stdout=out)
        result_output = out.getvalue()
        
        # Parse output to make a friendly summary
        lines = result_output.split('\n')
        summary_lines = [line.strip() for line in lines if line.strip() and not line.startswith('=')]
        summary = "\n".join(summary_lines)
        
        return JsonResponse({
            'status': 'success',
            'message': 'Refund reconciliation completed successfully.',
            'output': result_output,
            'summary': summary
        })
    except Exception as e:
        logger.error(f"Error running reconcile_refunds command via AJAX: {e}", exc_info=True)
        return JsonResponse({'error': f"Internal error during reconciliation: {str(e)}"}, status=500)


@require_POST
@login_required
def seller_ready_for_pickup(request, order_id):
    """
    Seller: Explicitly trigger 'Ready for Pickup' on Shiprocket for their items in the order.
    - If already scheduled, returns status info without hitting Shiprocket again.
    - If not yet scheduled, pushes shipment and generates courier pickup on Shiprocket.
    """
    if not (is_seller_or_admin(request.user)):
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)

    order = get_object_or_404(Order, unique_order_id=order_id)
    if order.status in ['shipped', 'out_for_delivery', 'delivered', 'cancelled', 'returned', 'returned_to_source', 'refund_initiated', 'refunded']:
        return JsonResponse({'status': 'error', 'message': f'Cannot schedule pickup for an order that is {order.get_status_display()}.'}, status=400)

    # Determine seller profile
    if request.user.is_superuser or request.user.role == 'admin':
        seller = None
    else:
        if not hasattr(request.user, 'seller_profile'):
            return JsonResponse({'status': 'error', 'message': 'Seller profile not found.'}, status=403)
        seller = request.user.seller_profile
        if not order.items.filter(product__seller=seller).exists():
            return JsonResponse({'status': 'error', 'message': 'Unauthorized for this order.'}, status=403)

    items = order.items.filter(seller=seller) if seller else order.items.all()
    if not items.filter(status__in=['confirmed', 'processing']).exists():
        return JsonResponse({'status': 'error', 'message': 'No items in this order are awaiting courier pickup.'}, status=400)

    from delivery.delivery_services import schedule_seller_order_pickup
    success, msg = schedule_seller_order_pickup(order, seller=seller, force=False)

    if success:
        first_item = order.items.filter(seller=seller).first() if seller else order.items.first()
        token = (first_item.pickup_token_number if first_item else order.pickup_token_number) or ""
        return JsonResponse({
            'status': 'success',
            'message': msg,
            'is_pickup_scheduled': True,
            'pickup_token_number': token,
            'order_status': order.get_status_display()
        })
    else:
        return JsonResponse({'status': 'error', 'message': msg}, status=400)


# ==================== ADMIN SETTLEMENTS & SELLER PAYOUTS ====================

@login_required
@admin_only
@require_POST
def admin_settle_order_seller_ajax(request, order_id, seller_id):
    """
    Admin: Payout & settle order items for a specific seller in an order.
    Supports either RazorpayX automated bank payout or manual transfer (NEFT/RTGS/UPI).
    """
    import uuid
    from items.models import SellerProfile
    from orders.models import SellerSettlement, SystemActivityLog, OrderItem
    order = get_object_or_404(Order, unique_order_id=order_id)
    seller = get_object_or_404(SellerProfile, id=seller_id)

    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    payment_method = (data.get('payment_method') or 'manual').strip().lower()
    payment_mode = (data.get('payment_mode') or 'Direct Bank Transfer (NEFT/RTGS)').strip()
    reference = (data.get('payment_reference') or '').strip()
    notes = (data.get('notes') or '').strip()
    simulate = data.get('simulate') is True or request.GET.get('simulate') == '1'
    allow_override = data.get('override') is True
    custom_amount_str = data.get('custom_amount')

    with transaction.atomic():
        # Select items for this seller in this order that are not returned, not cancelled/failed
        raw_items = list(
            OrderItem.objects.select_for_update()
            .filter(order=order, seller=seller, is_returned=False)
            .exclude(status__in=['cancelled', 'rto', 'rto_in_transit', 'rto_delivered', 'returned', 'failed', 'returned_to_source', 'refund_initiated', 'refunded', 'courier_failed_pickup', 'seller_unresponsive'])
            .exclude(return_requests__status__in=['requested', 'approved', 'pickup_scheduled', 'picked_up', 'received', 'refund_initiated', 'completed'])
        )
        items = [it for it in raw_items if not it.is_return_or_cancelled]

        if not items and not allow_override:
            return JsonResponse({
                'status': 'error',
                'message': f'Cannot settle: All items for {seller.shop_name} in this order are RTO, returned, not picked, or cancelled. No amount is due to seller.'
            }, status=400)

        # Check if already settled
        unsettled_items = []
        for it in (items if items else raw_items):
            if it.latest_settlement and it.latest_settlement.status == 'processed':
                continue
            unsettled_items.append(it)

        if not unsettled_items and not allow_override:
            return JsonResponse({
                'status': 'error',
                'message': f'All items for {seller.shop_name} in this order are already settled and paid.'
            }, status=400)

        # If bank details missing and trying RazorpayX
        if payment_method == 'razorpayx' and not (seller.account_number and seller.ifsc_code):
            return JsonResponse({
                'status': 'error',
                'message': f'Cannot initiate RazorpayX payout: Seller {seller.shop_name} has not completed bank details.'
            }, status=400)

        # Check if a pending settlement already exists for this order & seller to avoid duplicates
        existing_settlement = SellerSettlement.objects.select_for_update().filter(
            seller=seller,
            status='pending',
            order_items__order=order
        ).distinct().first()

        if existing_settlement:
            settlement = existing_settlement
        else:
            valid_unsettled = [it for it in unsettled_items if not it.is_return_or_cancelled]
            items_to_attach = valid_unsettled if valid_unsettled else (unsettled_items if allow_override else [])
            if not items_to_attach:
                return JsonResponse({
                    'status': 'error',
                    'message': f'Cannot settle: All items for {seller.shop_name} in this order are returned, cancelled, or refunded.'
                }, status=400)

            calc_amount = sum((it.seller_earnings for it in items_to_attach), Decimal('0.00'))
            calc_comm = sum((it.commission_amount for it in items_to_attach), Decimal('0.00'))

            settlement = SellerSettlement.objects.create(
                seller=seller,
                amount=calc_amount,
                commission_deducted=calc_comm,
                status='pending'
            )
            settlement.order_items.add(*items_to_attach)

        if custom_amount_str is not None and str(custom_amount_str).strip() != '':
            try:
                custom_amt = Decimal(str(custom_amount_str))
                if custom_amt >= Decimal('0.00'):
                    settlement.amount = custom_amt
                    settlement.save(update_fields=['amount'])
            except Exception:
                pass

        if settlement.amount <= Decimal('0.00') and not allow_override:
            transaction.set_rollback(True)
            return JsonResponse({
                'status': 'error',
                'message': f'Settlement amount for {seller.shop_name} is ₹0.00 (all items returned/cancelled). No payout is due.'
            }, status=400)

        if payment_method == 'razorpayx':
            if simulate:
                payout_id = f"pout_test_{uuid.uuid4().hex[:14]}"
                settlement.status = 'processed'
                settlement.razorpay_payout_id = payout_id
                settlement.payment_reference = payout_id
                settlement.settled_at = timezone.now()
                settlement.save()

                SystemActivityLog.log(
                    event_type='settlement_processed',
                    description=f"Admin {request.user.phone} simulated RazorpayX payout of ₹{settlement.amount} for seller {seller.shop_name} (Order #{order.unique_order_id}). Test Payout ID: {payout_id}.",
                    order=order,
                    settlement=settlement,
                    status='success'
                )
                settlement.send_notification_email()
                return JsonResponse({
                    'status': 'success',
                    'message': f"✅ [TEST MODE] RazorpayX payout of ₹{settlement.amount} simulated successfully for {seller.shop_name}! Ref: {payout_id}.",
                    'settlement_id': settlement.settlement_id,
                    'amount': str(settlement.amount),
                    'payment_reference': payout_id,
                    'payout_status': 'processed'
                })
            else:
                from .razorpayx_service import initiate_payout
                success, msg = initiate_payout(settlement)
                if not success:
                    return JsonResponse({'status': 'error', 'message': f'RazorpayX Payout Error: {msg}'}, status=400)
                return JsonResponse({
                    'status': 'success',
                    'message': f'✅ RazorpayX Payout initiated for ₹{settlement.amount} to {seller.shop_name}!',
                    'settlement_id': settlement.settlement_id,
                    'amount': str(settlement.amount),
                    'payment_reference': settlement.razorpay_payout_id or settlement.payment_reference,
                    'payout_status': settlement.status
                })
        else:
            # Manual Bank Transfer / NEFT / UPI
            if not reference:
                mode_prefix = 'UPI' if 'UPI' in payment_mode.upper() else 'NEFT'
                reference = f"{mode_prefix}-{timezone.now().strftime('%Y%m%d%H%M%S')}"

            settlement.status = 'processed'
            settlement.payment_reference = reference
            settlement.settled_at = timezone.now()
            settlement.save()

            log_desc = f"Admin {request.user.phone} manually settled ₹{settlement.amount} via {payment_mode} for {seller.shop_name} (Order #{order.unique_order_id}). Ref: {reference}."
            if notes:
                log_desc += f" Notes: {notes}"

            SystemActivityLog.log(
                event_type='settlement_processed',
                description=log_desc,
                order=order,
                settlement=settlement,
                status='success'
            )
            settlement.send_notification_email()

            return JsonResponse({
                'status': 'success',
                'message': f'✅ Settle & Payout marked as Paid for ₹{settlement.amount} to {seller.shop_name}! Ref: {reference}',
                'settlement_id': settlement.settlement_id,
                'amount': str(settlement.amount),
                'payment_reference': reference,
                'payout_status': 'processed'
            })


@login_required
@admin_only
@require_POST
def admin_settle_entire_order_ajax(request, order_id):
    """
    Admin: Settle all distinct sellers with unsettled items in an order.
    """
    import uuid
    from orders.models import SellerSettlement, SystemActivityLog, OrderItem
    order = get_object_or_404(Order, unique_order_id=order_id)
    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    payment_method = (data.get('payment_method') or 'manual').strip().lower()
    payment_mode = (data.get('payment_mode') or 'Direct Bank Transfer (NEFT/RTGS)').strip()
    reference_prefix = (data.get('payment_reference') or '').strip()
    simulate = data.get('simulate') is True or request.GET.get('simulate') == '1'

    from collections import defaultdict
    items_by_seller = defaultdict(list)
    for it in order.items.select_related('seller').prefetch_related('settlements', 'return_requests'):
        if it.payout_status in ('due', 'in_transit') and not it.is_return_or_cancelled:
            items_by_seller[it.seller].append(it)

    if not items_by_seller:
        return JsonResponse({
            'status': 'error',
            'message': 'No payable unsettled items found in this order (items may be returned or cancelled).'
        }, status=400)

    settled_results = []
    with transaction.atomic():
        for seller, s_items in items_by_seller.items():
            valid_items = [it for it in s_items if not it.is_return_or_cancelled]
            if not valid_items:
                continue

            calc_amount = sum((it.seller_earnings for it in valid_items), Decimal('0.00'))
            calc_comm = sum((it.commission_amount for it in valid_items), Decimal('0.00'))
            if calc_amount <= Decimal('0.00'):
                continue

            settlement = SellerSettlement.objects.create(
                seller=seller,
                amount=calc_amount,
                commission_deducted=calc_comm,
                status='pending'
            )
            settlement.order_items.add(*valid_items)

            if payment_method == 'razorpayx':
                if simulate:
                    payout_id = f"pout_test_{uuid.uuid4().hex[:14]}"
                    settlement.status = 'processed'
                    settlement.razorpay_payout_id = payout_id
                    settlement.payment_reference = payout_id
                    settlement.settled_at = timezone.now()
                    settlement.save()
                    settlement.send_notification_email()
                    settled_results.append({
                        'seller': seller.shop_name,
                        'amount': str(settlement.amount),
                        'settlement_id': settlement.settlement_id,
                        'ref': payout_id
                    })
                else:
                    from .razorpayx_service import initiate_payout
                    success, msg = initiate_payout(settlement)
                    settled_results.append({
                        'seller': seller.shop_name,
                        'amount': str(settlement.amount),
                        'settlement_id': settlement.settlement_id,
                        'ref': settlement.razorpay_payout_id or 'Initiated'
                    })
            else:
                ref = reference_prefix if reference_prefix else f"BANK-{timezone.now().strftime('%Y%m%d%H%M%S')}-{seller.id}"
                settlement.status = 'processed'
                settlement.payment_reference = ref
                settlement.settled_at = timezone.now()
                settlement.save()
                settlement.send_notification_email()
                settled_results.append({
                    'seller': seller.shop_name,
                    'amount': str(settlement.amount),
                    'settlement_id': settlement.settlement_id,
                    'ref': ref
                })

    return JsonResponse({
        'status': 'success',
        'message': f'Successfully settled {len(settled_results)} seller(s) for Order #{order.unique_order_id}!',
        'settled_results': settled_results
    })


@login_required
@admin_only
def admin_settlements_dashboard(request):
    """
    Dedicated Admin Dashboard for Seller Settlements, Payouts, and Commission Tracking.
    """
    from items.models import SellerProfile
    from orders.models import SellerSettlement, OrderItem

    total_settled_amount = SellerSettlement.objects.filter(
        status='processed'
    ).aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    total_commission_collected = SellerSettlement.objects.filter(
        status='processed'
    ).aggregate(total=models.Sum('commission_deducted'))['total'] or Decimal('0.00')

    pending_settlements_amount = SellerSettlement.objects.filter(
        status='pending'
    ).aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')

    raw_unsettled_delivered_items = OrderItem.objects.filter(
        status='delivered',
        is_returned=False,
        settlements__isnull=True
    ).exclude(
        order__status__in=['cancelled', 'returned', 'returned_to_source', 'refund_initiated', 'refunded']
    ).exclude(
        status__in=['cancelled', 'returned', 'returned_to_source', 'refund_initiated', 'refunded', 'courier_failed_pickup', 'seller_unresponsive']
    ).exclude(
        return_requests__status__in=['requested', 'approved', 'pickup_scheduled', 'picked_up', 'received', 'refund_initiated', 'completed']
    ).select_related('order', 'seller', 'seller__user', 'product', 'product__category').prefetch_related('return_requests')

    unsettled_delivered_items = [it for it in raw_unsettled_delivered_items if not it.is_return_or_cancelled]

    unsettled_delivered_amount = sum(
        (it.seller_earnings for it in unsettled_delivered_items), Decimal('0.00')
    )
    total_due_amount = pending_settlements_amount + unsettled_delivered_amount

    from collections import defaultdict
    unsettled_by_seller = defaultdict(list)
    for it in unsettled_delivered_items:
        unsettled_by_seller[it.seller].append(it)

    unsettled_seller_cards = []
    for sel, items in unsettled_by_seller.items():
        valid_items = [it for it in items if not it.is_return_or_cancelled]
        if not valid_items:
            continue
        gross = sum((it.total for it in valid_items), Decimal('0.00'))
        comm = sum((it.commission_amount for it in valid_items), Decimal('0.00'))
        net = sum((it.seller_earnings for it in valid_items), Decimal('0.00'))
        if net <= Decimal('0.00'):
            continue
        unsettled_seller_cards.append({
            'seller': sel,
            'items': valid_items,
            'items_count': len(valid_items),
            'gross_total': gross,
            'commission': comm,
            'net_payout': net,
            'orders_count': len(set(it.order_id for it in valid_items)),
            'order_ids': sorted(list(set(it.order.unique_order_id for it in valid_items))),
            'item_ids': [it.id for it in valid_items],
            'has_bank_details': bool(sel.bank_name and sel.account_number and sel.ifsc_code),
        })

    settlements_qs = SellerSettlement.objects.select_related(
        'seller', 'seller__user'
    ).prefetch_related('order_items').order_by('-created_at', '-id')

    status_filter = request.GET.get('status', '').strip()
    if status_filter:
        settlements_qs = settlements_qs.filter(status=status_filter)

    search_query = request.GET.get('q', '').strip()
    if search_query:
        settlements_qs = settlements_qs.filter(
            Q(settlement_id__icontains=search_query) |
            Q(seller__shop_name__icontains=search_query) |
            Q(seller__user__phone__icontains=search_query) |
            Q(payment_reference__icontains=search_query) |
            Q(razorpay_payout_id__icontains=search_query)
        )

    from django.core.paginator import Paginator
    paginator = Paginator(settlements_qs, 25)
    page_num = request.GET.get('page', 1)
    settlements_page = paginator.get_page(page_num)

    context = {
        'total_settled_amount': total_settled_amount,
        'total_commission_collected': total_commission_collected,
        'total_due_amount': total_due_amount,
        'pending_settlements_amount': pending_settlements_amount,
        'unsettled_seller_cards': unsettled_seller_cards,
        'unsettled_count': len(unsettled_seller_cards),
        'settlements': settlements_page,
        'filters': {'status': status_filter, 'q': search_query},
        'all_sellers': SellerProfile.objects.filter(is_verified=True).order_by('shop_name'),
    }
    return render(request, 'orders/admin_settlements.html', context)


@require_POST
@admin_only
def admin_ready_for_pickup(request, order_id):
    """
    Admin: Trigger 'Ready for Pickup' on Shiprocket for any or all seller shipments in an order.
    """
    order = get_object_or_404(Order, unique_order_id=order_id)
    if order.status in ['shipped', 'out_for_delivery', 'delivered', 'cancelled', 'returned', 'returned_to_source', 'refund_initiated', 'refunded']:
        return JsonResponse({'status': 'error', 'message': f'Cannot schedule pickup for an order that is {order.get_status_display()}.'}, status=400)

    seller_id = request.POST.get('seller_id') or None
    if not seller_id:
        try:
            body = json.loads(request.body)
            seller_id = body.get('seller_id')
        except Exception:
            pass

    seller = None
    if seller_id:
        from items.models import SellerProfile
        seller = get_object_or_404(SellerProfile, pk=seller_id)

    items = order.items.filter(seller=seller) if seller else order.items.all()
    if not items.filter(status__in=['confirmed', 'processing']).exists():
        return JsonResponse({'status': 'error', 'message': 'No items in this order are awaiting courier pickup.'}, status=400)

    from delivery.delivery_services import schedule_seller_order_pickup
    success, msg = schedule_seller_order_pickup(order, seller=seller, force=False)

    if success:
        first_item = order.items.filter(seller=seller).first() if seller else order.items.first()
        token = (first_item.pickup_token_number if first_item else order.pickup_token_number) or ""
        return JsonResponse({
            'status': 'success',
            'message': msg,
            'is_pickup_scheduled': True,
            'pickup_token_number': token,
            'order_status': order.get_status_display()
        })
    else:
        return JsonResponse({'status': 'error', 'message': msg}, status=400)