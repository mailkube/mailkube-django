"""Send verified Mailkube webhooks to Anymail's ``tracking`` signal.

Requires the ``anymail`` extra::

    # urls.py
    from mailkube_django.anymail_webhooks import MailkubeTrackingWebhookView

    urlpatterns = [
        path("anymail/mailkube/tracking/", MailkubeTrackingWebhookView.as_view(), name="mailkube_tracking_webhook"),
    ]

    # settings.py
    MAILKUBE_WEBHOOK_SECRET = "whsec_..."   # or ANYMAIL = {"MAILKUBE_WEBHOOK_SECRET": ...}

Each delivery becomes zero or more ``AnymailTrackingEvent``, the way Anymail's built-in ESPs
report theirs, so a receiver written for ``anymail.signals.tracking`` works unchanged.

Why ``AnymailCoreWebhookView`` and not ``AnymailBaseWebhookView``: the Base class adds HTTP basic
auth from ``ANYMAIL["WEBHOOK_SECRET"]``, a setting Anymail shares across every ESP. Mailkube
refuses endpoint URLs that carry credentials, so basic auth could never pass, and on a host that
set the shared secret for another ESP the Base class would refuse every Mailkube delivery. The
webhook signature, checked by the SDK, is the security.

Only events about a sent message are tracked. ``domain.status``, ``webhook.status`` and an
unknown type carrying no ``data.email_id`` produce nothing here: they still reach
``mailkube_django.webhooks.webhook_received`` through ``WebhookView``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from anymail.exceptions import AnymailConfigurationError, AnymailWebhookValidationFailure
from anymail.signals import AnymailTrackingEvent, EventType, RejectReason, tracking
from anymail.utils import get_anymail_setting
from anymail.webhooks.base import AnymailCoreWebhookView
from django.utils.dateparse import parse_datetime
from mailkube import (
    EmailBouncedEvent,
    EmailClickedEvent,
    EmailComplainedEvent,
    EmailDeliveredEvent,
    EmailDeliveryDelayedEvent,
    EmailFailedEvent,
    EmailOpenedEvent,
    EmailScheduledEvent,
    EmailSentEvent,
    EmailSuppressedEvent,
    UnknownEvent,
)
from mailkube.types import (
    ClickContext,
    ComplaintContext,
    DeliveryContext,
    EngagementContext,
    FailureContext,
    MessageContext,
    SendFailureContext,
    SuppressionContext,
)

from ._webhook import InvalidWebhookError, MailkubeChallengeMixin, read_event
from .anymail_backend import EmailBackend

if TYPE_CHECKING:
    from datetime import datetime

    from django.http import HttpRequest
    from mailkube import WebhookEvent

#: Each message event's Anymail type, the attribute of ``data`` holding its block, and the
#: ``reject_reason`` it carries. ``email.suppressed`` is Anymail's "ESP policy suppression":
#: the payload does not say which list matched, so BLOCKED rather than a narrower reason.
_MESSAGE_EVENTS: dict[type[Any], tuple[str, str, str | None]] = {
    EmailScheduledEvent: (EventType.QUEUED, "scheduled", None),
    EmailSentEvent: (EventType.SENT, "sent", None),
    EmailDeliveredEvent: (EventType.DELIVERED, "delivery", None),
    EmailDeliveryDelayedEvent: (EventType.DEFERRED, "delay", None),
    EmailBouncedEvent: (EventType.BOUNCED, "bounce", RejectReason.BOUNCED),
    EmailSuppressedEvent: (EventType.REJECTED, "suppression", RejectReason.BLOCKED),
    EmailFailedEvent: (EventType.FAILED, "failed", None),
    EmailOpenedEvent: (EventType.OPENED, "open", None),
    EmailClickedEvent: (EventType.CLICKED, "click", None),
    EmailComplainedEvent: (EventType.COMPLAINED, "complaint", None),
}


def _timestamp(value: str) -> datetime | None:
    """The envelope's ``created_at`` as an aware datetime, or ``None`` if it cannot be read."""
    try:
        return parse_datetime(value)
    except ValueError:
        return None


def _block_fields(block: object) -> dict[str, Any]:
    """The ``AnymailTrackingEvent`` fields one event block supplies.

    Ordered subclass first: a ``FailureContext`` is a ``DeliveryContext`` and a ``ClickContext``
    an ``EngagementContext``. ``recipient`` comes only from a block that names one; an open or a
    click is reported without one.
    """
    if isinstance(block, FailureContext):
        return {"recipient": block.recipient, "mta_response": f"{block.code} {block.reason}"}
    if isinstance(block, DeliveryContext | ComplaintContext):
        return {"recipient": block.recipient}
    if isinstance(block, ClickContext):
        return {"click_url": block.link, "user_agent": block.user_agent}
    if isinstance(block, EngagementContext):
        return {"user_agent": block.user_agent}
    if isinstance(block, SendFailureContext):
        return {"description": block.reason}
    return {}


def _unknown_events(event: UnknownEvent, event_id: str) -> list[AnymailTrackingEvent]:
    """One UNKNOWN event for an unrecognized type that names a message, else none."""
    email_id = event.data.get("email_id")
    if not isinstance(email_id, str):
        return []
    return [
        AnymailTrackingEvent(
            event_type=EventType.UNKNOWN,
            timestamp=_timestamp(event.created_at),
            event_id=event_id,
            message_id=email_id,
            esp_event=event.model_dump(mode="json", by_alias=True, exclude_unset=True),
        )
    ]


def _tracking_events(event: WebhookEvent, event_id: str) -> list[AnymailTrackingEvent]:
    """Map one parsed Mailkube event onto Anymail's normalized tracking events.

    Args:
        event: The verified, parsed event.
        event_id: The delivery's ``X-Webhook-Id``, stable across retries of the same event.

    Returns:
        One event per message outcome, one per address for ``email.suppressed`` (each with its
        own ``event_id``, so a receiver that dedupes on it keeps them all), and none for an
        event that is not about a sent message.
    """
    if isinstance(event, UnknownEvent):
        return _unknown_events(event, event_id)
    spec = _MESSAGE_EVENTS.get(type(event))
    data = event.data
    if spec is None or not isinstance(data, MessageContext):
        return []
    event_type, block_name, reject_reason = spec
    common: dict[str, Any] = {
        "event_type": event_type,
        "timestamp": _timestamp(event.created_at),
        "message_id": data.email_id,
        "reject_reason": reject_reason,
        # Tag names only: the inverse of the backend's set_tags, which sends each with a blank value.
        "tags": [tag["name"] for tag in data.tags],
        "esp_event": event.model_dump(mode="json", by_alias=True, exclude_unset=True),
    }
    block = getattr(data, block_name)
    if isinstance(block, SuppressionContext):
        return [
            AnymailTrackingEvent(**common, event_id=f"{event_id}:{address}", recipient=address)
            for address in block.recipients
        ]
    return [AnymailTrackingEvent(**common, event_id=event_id, **_block_fields(block))]


class MailkubeTrackingWebhookView(MailkubeChallengeMixin, AnymailCoreWebhookView):
    """Verify a Mailkube webhook and send its events to ``anymail.signals.tracking``.

    Answers the registration handshake like ``WebhookView``. The signing secret is the
    ``MAILKUBE_WEBHOOK_SECRET`` setting, read the way Anymail reads every ESP setting.
    """

    #: The backend's own name, so a receiver filtering on ``esp_name`` matches both.
    esp_name = EmailBackend.esp_name
    signal = tracking

    def parse_events(self, request: HttpRequest) -> list[AnymailTrackingEvent]:
        """Verify the delivery and map it.

        Verification happens here rather than in ``validate_request`` because the SDK checks
        and parses in one call: splitting them would parse twice.

        Args:
            request: The inbound delivery.

        Returns:
            The tracking events the delivery carries, possibly none.

        Raises:
            AnymailConfigurationError: If no signing secret is configured (a ``500``).
            AnymailWebhookValidationFailure: If the signature does not check out or the body is
                not a readable event (a ``400``).
        """
        secret = get_anymail_setting("webhook_secret", esp_name=self.esp_name, default=None, allow_bare=True)
        if not secret:
            raise AnymailConfigurationError(  # noqa: TRY003 — an actionable setup message
                "Set MAILKUBE_WEBHOOK_SECRET, or ANYMAIL['MAILKUBE_WEBHOOK_SECRET'], to the endpoint's signing secret."
            )
        try:
            event = read_event(request, secret)
        except InvalidWebhookError as exc:
            raise AnymailWebhookValidationFailure(str(exc)) from exc
        # Present: verification refuses a delivery without it.
        return _tracking_events(event, request.headers["X-Webhook-Id"])
