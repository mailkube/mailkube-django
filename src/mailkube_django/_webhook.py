"""The step both webhook views share: answer Mailkube's handshake and read a verified delivery.

``webhooks.WebhookView`` and ``anymail_webhooks.MailkubeTrackingWebhookView`` differ in what they
do with an event, not in how they get one, so that part lives here once. This module never
imports ``anymail``: the zero-extra install depends on it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.auth.decorators import login_not_required
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from mailkube import SignatureVerificationError, verify

if TYPE_CHECKING:
    from django.http.response import HttpResponseBase
    from mailkube import WebhookEvent

#: The longest ``hub.challenge`` the handshake echoes. Mailkube sends 32 hex characters.
MAX_CHALLENGE_LENGTH = 256


class InvalidWebhookError(Exception):
    """A delivery that failed verification, or whose verified body is not a readable event.

    The message is safe to return to the sender: it never carries the SDK's internals.
    """


def read_event(request: HttpRequest, secret: str) -> WebhookEvent:
    """Verify ``request`` against ``secret`` and return the event it carries.

    Args:
        request: The inbound delivery.
        secret: The endpoint's signing secret.

    Returns:
        The parsed event. A type the installed SDK predates arrives as ``UnknownEvent``.

    Raises:
        InvalidWebhookError: If the signature does not check out, or the signed body is not an
            event the SDK can read.
    """
    try:
        # request.body is the raw received bytes. Parsing and re-serializing would change them
        # and the signature would not match.
        return verify(request.body, request.headers, secret)
    except SignatureVerificationError as exc:
        raise InvalidWebhookError(str(exc)) from exc
    except ValueError as exc:
        # pydantic's ValidationError is a ValueError, so this catches a signed body the SDK
        # cannot read without importing pydantic here. The event models are lenient by design,
        # so reaching this means the payload really is malformed. The detail is fixed rather
        # than the exception text, which describes the SDK's internals.
        raise InvalidWebhookError("Malformed webhook payload.") from exc  # noqa: TRY003


class MailkubeChallengeMixin(View):
    """Answer Mailkube's registration handshake, and open the endpoint to unauthenticated senders.

    Mailkube keeps an endpoint URL only after ``GET <url>?hub.mode=subscribe&hub.challenge=<token>``
    answers ``200`` with the token as the body, and it follows no redirect. The handshake needs
    no secret, because Mailkube shows the signing secret only once registration has succeeded.

    ``dispatch`` carries ``csrf_exempt`` (the signature authenticates a delivery) and
    ``login_not_required`` (under ``LoginRequiredMiddleware`` the probe and every delivery would
    otherwise be redirected to the login page). Put this class first among the bases. It defines
    no ``__init__``, so the next base's still runs: Anymail's builds its validator list there.
    """

    http_method_names = ["get", "post", "head", "options"]  # noqa: RUF012 — Django's own declaration

    @method_decorator(csrf_exempt)
    @method_decorator(login_not_required)
    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """Dispatch by method; declared here only to carry the two decorators."""
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:  # noqa: ARG002
        """Echo the handshake's challenge.

        Args:
            request: The probe.
            *args: Unused positional arguments from the URL resolver.
            **kwargs: Unused keyword arguments from the URL resolver.

        Returns:
            ``200`` with the challenge as ``text/plain`` when ``hub.mode`` is ``subscribe`` and the
            challenge is 1 to 256 characters, ``400`` otherwise.
        """
        challenge = request.GET.get("hub.challenge", "")
        if request.GET.get("hub.mode") != "subscribe" or not 0 < len(challenge) <= MAX_CHALLENGE_LENGTH:
            return HttpResponseBadRequest("bad handshake")
        return HttpResponse(challenge, content_type="text/plain")
