"""Receive inbound webhooks in a Django view.

The SDK already owns signature verification and event parsing, so this module is
deliberately thin: it adapts an ``HttpRequest`` to the SDK's verifier and dispatches a
Django signal. Do not re-implement the HMAC check or the payload decoding here.

Wire it up::

    from mailkube_django.webhooks import WebhookView

    urlpatterns = [path("webhooks/mailkube/", WebhookView.as_view())]

Then receive events::

    from mailkube import EmailSentEvent
    from mailkube_django.webhooks import webhook_received

    @receiver(webhook_received)
    def handle(sender, event, **kwargs):
        if isinstance(event, EmailSentEvent):
            print(event.data.email_id)

``event`` is a typed :class:`~mailkube.WebhookEvent`. An event type the installed SDK does
not recognize arrives as :class:`~mailkube.UnknownEvent` rather than raising, so a new
platform event never breaks a receiver.

The view also answers Mailkube's registration handshake (a ``GET`` echoing ``hub.challenge``),
so the URL can be registered as it stands. See :class:`~mailkube_django._webhook.MailkubeChallengeMixin`.
"""

from __future__ import annotations

from typing import Any

import django.dispatch
from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse

from ._webhook import InvalidWebhookError, MailkubeChallengeMixin, read_event

#: Sent once per verified webhook, with the parsed ``event`` (a ``WebhookEvent``).
webhook_received = django.dispatch.Signal()


class WebhookView(MailkubeChallengeMixin):
    """Verify an inbound webhook and dispatch :data:`webhook_received`.

    The signing secret comes from the ``MAILKUBE_WEBHOOK_SECRET`` setting.
    """

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:  # noqa: ARG002
        """Verify the signature over the raw body, then dispatch the parsed event.

        Args:
            request: The inbound request.
            *args: Unused positional arguments from the URL resolver.
            **kwargs: Unused keyword arguments from the URL resolver.

        Returns:
            ``200`` once the event has been dispatched, ``400`` if verification failed or
            the body is not a readable event, ``500`` if no secret is configured.
        """
        secret = getattr(settings, "MAILKUBE_WEBHOOK_SECRET", None)
        if not secret:
            return JsonResponse({"detail": "Webhook secret is not configured."}, status=500)

        try:
            event = read_event(request, secret)
        except InvalidWebhookError as exc:
            return JsonResponse({"detail": str(exc)}, status=400)

        webhook_received.send(sender=self.__class__, event=event)
        return JsonResponse({"detail": "ok"})
