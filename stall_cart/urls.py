"""
URL configuration for stall_cart project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from common.views import custom_404, custom_403, custom_500, custom_400,firebase_sw
from common import views as common_views
from django.views.static import serve
from django.views.generic import RedirectView
from items import views as items_views
from mcp_admin import views as mcp_admin_views

handler404 = 'common.views.custom_404'
handler403 = 'common.views.custom_403'
handler500 ='common.views.custom_500'
handler400 = 'common.views.custom_400'
urlpatterns = [

    path('accounts/admin/mcp-copilot/', include('mcp_admin.urls')),
    path('admin/mcp-dev/', mcp_admin_views.mcp_dev_console_view, name='mcp_dev_console'),
    path('admin/', admin.site.urls),
    path('', include('shop.urls')),           # Main shop
    path('accounts/', include('accounts.urls')), # Auth
    path('orders/', include('orders.urls')),   # Orders
    path('delivery/', include('delivery.urls')), # ← Delivery app (this file)
    path('blog/', include('blog.urls')),       # Blog
    path('items/', include('items.urls')),     # Products
    path('common/', include('common.urls')),   
    path('firebase-messaging-sw.js', firebase_sw, name='firebase_sw'),
    path('sw.js', firebase_sw, name='sw_js'),

    # Direct mapping to prevent 404 on root-level urls (e.g. from banner/collection links)
    path('products/', items_views.product_list, name='product_list_direct'),
    path('store/<str:seller_identifier>/', items_views.seller_storefront, name='seller_storefront_direct'),
    path('seller/<str:seller_identifier>/', items_views.seller_storefront, name='seller_store_direct'),
    path('product/<slug:slug>/', items_views.product_detail, name='product_detail_direct'),
    path('wishlist/', items_views.wishlist_page, name='wishlist_direct'),
    # Universal app download & APK routes
    path('download/app/', common_views.download_app_view, name='download_app'),
    path('download/apk/', common_views.download_apk_view, name='download_apk'),
    path('download/seller-manual/', common_views.download_seller_manual_view, name='download_seller_manual'),
    path('seller-manual/', common_views.download_seller_manual_view, name='seller_manual_direct'),

    # App icons & Web Manifest for Chrome shortcuts & PWAs
    path('favicon.ico', RedirectView.as_view(url=settings.STATIC_URL + 'favicon.ico', permanent=True), name='favicon_ico'),
    path('manifest.json', RedirectView.as_view(url=settings.STATIC_URL + 'manifest.json', permanent=True), name='manifest_json'),
    path('site.webmanifest', RedirectView.as_view(url=settings.STATIC_URL + 'site.webmanifest', permanent=True), name='site_webmanifest'),
    path('apple-touch-icon.png', RedirectView.as_view(url=settings.STATIC_URL + 'apple-touch-icon.png', permanent=True), name='apple_touch_icon_root'),
    path('apple-touch-icon-precomposed.png', RedirectView.as_view(url=settings.STATIC_URL + 'apple-touch-icon-precomposed.png', permanent=True), name='apple_touch_icon_precomposed_root'),
]


# ✅ Register custom error handlers


# urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)