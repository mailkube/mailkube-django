"""URL configuration for the Anymail tracking view, the route the README publishes.

Loaded only through ``pytest.mark.urls("anymail_urls")`` from a test module that skips itself
without the ``[anymail]`` extra, so the zero-extra run never imports it.
"""

from __future__ import annotations

from django.urls import path

from mailkube_django.anymail_webhooks import MailkubeTrackingWebhookView

urlpatterns = [
    path("anymail/mailkube/tracking/", MailkubeTrackingWebhookView.as_view(), name="mailkube_tracking_webhook"),
]
