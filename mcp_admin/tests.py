from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from common.models import SupportEnquiry
from items.models import Category, Product, ProductReview, SellerProfile
from orders.models import Order, OrderItem, ReturnRequest, SellerSettlement
from mcp_admin.registry import execute_tool, get_all_tools


User = get_user_model()


class AdminMCPTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            phone='+919999000001',
            email='admin@stallcart.test',
            full_name='Admin User',
            password='pass1234',
        )
        self.seller_user = User.objects.create_user(
            phone='+919999000002',
            email='seller@stallcart.test',
            full_name='Seller One',
            role='seller',
            is_verified=False,
        )
        self.customer = User.objects.create_user(
            phone='+919999000003',
            email='cust@stallcart.test',
            full_name='Customer One',
            role='customer',
            is_verified=True,
        )
        self.seller = SellerProfile.objects.create(
            user=self.seller_user,
            shop_name='Test Shop',
            is_verified=False,
            pan_verification_status='rejected',
        )
        self.category = Category.objects.create(name='Electronics', slug='electronics')
        self.product = Product.objects.create(
            seller=self.seller,
            category=self.category,
            name='Wireless Earbuds',
            slug='wireless-earbuds',
            sku='EAR-001',
            price=999,
            mrp=1999,
            stock=2,
            low_stock_threshold=5,
            status='published',
            is_active=True,
        )
        self.order = Order.objects.create(
            unique_order_id='SC-TEST-1001',
            user=self.customer,
            shipping_address={'city': 'Mumbai'},
            total_amount=999,
            payment_method='upi',
            payment_status='paid',
            status='confirmed',
        )
        self.order_item = OrderItem.objects.create(
            order=self.order,
            product=self.product,
            seller=self.seller,
            quantity=2,
            price=999,
            total=1998,
            status='confirmed',
        )
        Order.objects.filter(id=self.order.id).update(
            created_at=timezone.now() - timezone.timedelta(hours=72)
        )
        ProductReview.objects.create(
            product=self.product,
            user=self.customer,
            rating=5,
            title='Great',
            review='Contact me on whatsapp for free money',
            is_verified_purchase=False,
        )
        SupportEnquiry.objects.create(
            name='Customer One',
            phone='+919999000003',
            message='Where is my order SC-TEST-1001?',
            is_resolved=False,
        )
        ReturnRequest.objects.create(
            order_item=self.order_item,
            user=self.customer,
            quantity=1,
            reason='Damaged',
            status='requested',
            refund_amount=999,
        )
        SellerSettlement.objects.create(
            seller=self.seller,
            settlement_id='SET-TEST-1',
            amount=1500,
            status='pending',
        )

    def test_all_tools_registered(self):
        tools = get_all_tools()
        self.assertGreaterEqual(len(tools), 11)

    def test_analytics_tools(self):
        res_items = execute_tool('get_top_selling_items', {'days': 30, 'limit': 5})
        self.assertTrue(res_items['ok'])
        self.assertEqual(res_items['count'], 1)
        self.assertEqual(res_items['items'][0]['units_sold'], 2)

        res_sellers = execute_tool('get_top_sellers', {'days': 30})
        self.assertTrue(res_sellers['ok'])
        self.assertEqual(res_sellers['count'], 1)

        res_sum = execute_tool('get_sales_summary', {'days': 30})
        self.assertTrue(res_sum['ok'])
        self.assertEqual(res_sum['total_orders'], 1)

    def test_trust_and_safety_tools(self):
        res_fake = execute_tool('detect_suspicious_sellers', {'days': 60, 'min_risk_score': 20})
        self.assertTrue(res_fake['ok'])
        self.assertEqual(res_fake['flagged_count'], 1)
        self.assertGreaterEqual(res_fake['sellers'][0]['risk_score'], 40)

        res_act = execute_tool('detect_inappropriate_activity', {'days': 30})
        self.assertTrue(res_act['ok'])
        self.assertEqual(len(res_act['flagged_reviews']), 1)

        res_kyc = execute_tool('get_pending_kyc_sellers', {})
        self.assertTrue(res_kyc['ok'])
        self.assertEqual(res_kyc['count'], 1)

    def test_inventory_and_dry_run_notify(self):
        res_low = execute_tool('get_low_stock_products', {})
        self.assertTrue(res_low['ok'])
        self.assertEqual(res_low['total_low_stock_items'], 1)

        res_dry = execute_tool('notify_low_stock_sellers', {'dry_run': True})
        self.assertTrue(res_dry['ok'])
        self.assertTrue(res_dry['dry_run'])
        self.assertEqual(res_dry['sellers_targeted'], 1)

    def test_customer_care_tools(self):
        res_360 = execute_tool('lookup_customer_360', {'query': 'SC-TEST-1001'})
        self.assertTrue(res_360['found'])
        self.assertEqual(len(res_360['recent_orders']), 1)
        self.assertEqual(len(res_360['support_enquiries']), 1)

        res_stuck = execute_tool('get_delayed_or_stuck_orders', {'hours_threshold': 48})
        self.assertEqual(res_stuck['count'], 1)

        res_enq = execute_tool('get_open_support_enquiries', {})
        self.assertEqual(res_enq['count'], 1)

        res_ops = execute_tool('get_pending_operations_queue', {})
        self.assertEqual(res_ops['pending_returns_count'], 1)
        self.assertEqual(res_ops['pending_settlements_count'], 1)

        res_cust_dry = execute_tool(
            'notify_customer_order_update',
            {'order_id': 'SC-TEST-1001', 'title': 'Order Update', 'message': 'Shipping today', 'dry_run': True},
        )
        self.assertTrue(res_cust_dry['ok'])
        self.assertTrue(res_cust_dry['dry_run'])

    def test_admin_copilot_views_require_admin_or_staff(self):
        from django.urls import reverse

        copilot_url = reverse('mcp_admin:copilot')
        execute_url = reverse('mcp_admin:execute_tool')
        query_url = reverse('mcp_admin:smart_query')
        self.assertEqual(copilot_url, '/accounts/admin/mcp-copilot/')

        client = Client(HTTP_HOST='localhost')
        self.assertEqual(client.get(copilot_url).status_code, 302)

        # Customer blocked (302 on page, 403 on APIs)
        client.force_login(self.customer)
        self.assertEqual(client.get(copilot_url).status_code, 302)
        self.assertEqual(
            client.post(execute_url, data='{"tool": "get_sales_summary"}', content_type='application/json').status_code,
            403,
        )

        # Admin user allowed & renders StallCart Business Copilot UI (no JSON/dev clutter)
        client.force_login(self.admin)
        resp = client.get(copilot_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('StallCart Business Copilot', html)
        self.assertIn('/accounts/admin/dashboard/', html)
        self.assertNotIn('Raw JSON Response', html)
        self.assertNotIn('Copy JSON', html)
        self.assertNotIn('MCP Tool Runner', html)

        # Staff role user (even without is_staff=True) allowed in Business Copilot, blocked from Dev JSON Console
        staff_user = User.objects.create_user(
            phone='+919999000099',
            email='staff@stallcart.test',
            full_name='Staff Ops',
            role='staff',
            is_verified=True,
        )
        client.force_login(staff_user)
        self.assertEqual(client.get(copilot_url).status_code, 200)
        self.assertEqual(client.get('/admin/mcp-dev/').status_code, 302)

        # Superuser allowed in Django Admin Dev MCP Console
        client.force_login(self.admin)
        dev_resp = client.get('/admin/mcp-dev/')
        self.assertEqual(dev_resp.status_code, 200)
        self.assertIn('Developer MCP Console', dev_resp.content.decode('utf-8'))

        exec_resp = client.post(
            execute_url,
            data='{"tool": "get_top_selling_items", "arguments": {"days": 30}}',
            content_type='application/json',
        )
        self.assertEqual(exec_resp.status_code, 200)
        self.assertTrue(exec_resp.json()['result']['ok'])

        query_resp = client.post(
            query_url,
            data='{"query": "find fake sellers"}',
            content_type='application/json',
        )
        self.assertEqual(query_resp.status_code, 200)
        self.assertEqual(query_resp.json()['matched_tool'], 'detect_suspicious_sellers')
