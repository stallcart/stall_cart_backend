from django.urls import path
from . import views

app_name = 'mcp_admin'

urlpatterns = [
    path('', views.mcp_copilot_view, name='copilot'),
    path('api/execute/', views.mcp_execute_tool_api, name='execute_tool'),
    path('api/query/', views.mcp_smart_query_api, name='smart_query'),
]
