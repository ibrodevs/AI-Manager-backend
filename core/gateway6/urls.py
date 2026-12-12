from django.urls import path

from .views import GatewayInvokeView, GatewayStartView, GatewayStatusView

urlpatterns = [
    path("status/", GatewayStatusView.as_view(), name="ai-gateway-status"),
    path("start/", GatewayStartView.as_view(), name="ai-gateway-start"),
    path("invoke/", GatewayInvokeView.as_view(), name="ai-gateway-invoke"),
]
