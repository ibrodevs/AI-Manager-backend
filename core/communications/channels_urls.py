from django.urls import path
from .channels import Connection, Connections, Webhook

urlpatterns = [
    path("", Connections.as_view(), name="channel-connections"),
    path("webhooks/<uuid:company_id>/<uuid:binding_id>/", Webhook.as_view(), name="channel-webhook"),
    path("<str:provider>/", Connection.as_view(), name="channel-connection"),
]
