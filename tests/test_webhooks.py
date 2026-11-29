"""The webhook view: verification and parsing are delegated to the SDK, dispatch is Django's.

Deliveries are signed with the SDK's own ``sign`` (see ``conftest.signed``), the mirror of the
verifier the view calls.
"""

from __future__ import annotations

import json

import pytest
from django.test import Client, override_settings
from mailkube import EmailSentEvent, UnknownEvent

from conftest import signed
from mailkube_django.webhooks import WebhookView, webhook_received

EVENT = {
    "type": "email.sent",
    "created_at": "2026-08-19T10:00:00Z",
    "data": {
        "email_id": "abc123",
        "created_at": "2026-08-19T10:00:00Z",
        "domain": "example.com",
        "subject": "Welcome",
        "to": ["rcpt@example.com"],
        "from": "sender@example.com",
        "sent": {"recipient": "rcpt@example.com", "timestamp": "2026-08-19T10:00:01Z"},
    },
}


def post(payload: dict, headers: dict[str, str] | None = None):
    body = json.dumps(payload).encode()
    return Client().post("/webhooks/", data=body, content_type="application/json", **(headers or signed(body)))


@pytest.fixture
def received():
    events = []

    # weak=False: a local function has no other strong reference, and Django's default
    # weak connection would collect it before the view ever fires the signal.
    def collect(sender, event, **kwargs):
        events.append(event)

    webhook_received.connect(collect, weak=False)
    yield events
    webhook_received.disconnect(collect)


def test_a_verified_webhook_dispatches_a_typed_event(received):
    response = post(EVENT)

    assert response.status_code == 200
    (event,) = received
    assert isinstance(event, EmailSentEvent)
    assert event.data.email_id == "abc123"
    assert event.data.sent.recipient == "rcpt@example.com"


def test_an_unrecognized_event_type_still_reaches_the_receiver(received):
    # A platform event this SDK version predates must not 400: receivers keep working and
    # upgrade on their own schedule. The SDK routes it to UnknownEvent rather than raising.
    response = post({"type": "email.teleported", "created_at": "2026-08-19T10:00:00Z", "data": {"whatever": 1}})

    assert response.status_code == 200
    (event,) = received
    assert isinstance(event, UnknownEvent)
    assert event.type == "email.teleported"
    assert event.data == {"whatever": 1}


def test_a_signed_but_unreadable_payload_is_rejected(received):
    # Correct signature, but the body is not an event: the envelope claims email.sent and
    # carries none of its fields. 400, not a 500 from an escaping ValidationError.
    response = post({"type": "email.sent", "created_at": "2026-08-19T10:00:00Z", "data": {}})

    assert response.status_code == 400
    assert response.json()["detail"] == "Malformed webhook payload."
    assert received == []


def test_a_tampered_body_is_rejected(received):
    headers = signed(json.dumps(EVENT).encode())
    response = Client().post("/webhooks/", data=b'{"type":"email.bounced"}', content_type="application/json", **headers)

    assert response.status_code == 400
    assert received == []


def test_missing_signature_headers_are_rejected(received):
    body = json.dumps(EVENT).encode()
    response = Client().post("/webhooks/", data=body, content_type="application/json")

    assert response.status_code == 400
    assert received == []


def test_a_delivery_needs_no_csrf_token(received):
    body = json.dumps(EVENT).encode()
    client = Client(enforce_csrf_checks=True)

    assert client.post("/webhooks/", data=body, content_type="application/json", **signed(body)).status_code == 200


@override_settings(MAILKUBE_WEBHOOK_SECRET=None)
def test_an_unconfigured_secret_fails_loudly_rather_than_accepting_anything(received):
    response = post(EVENT)

    assert response.status_code == 500
    assert received == []


# --- The registration handshake ---------------------------------------------------------------
#
# Mailkube keeps an endpoint URL only after GET <url>?hub.mode=subscribe&hub.challenge=<token>
# answers 200 with the token as the body. The rule is the one the docs published for the
# subclass workaround: mode "subscribe" and a challenge of 1 to 256 characters.


def handshake(query: dict[str, str]):
    return Client().get("/webhooks/", query)


@override_settings(MAILKUBE_WEBHOOK_SECRET=None)
def test_the_handshake_echoes_the_challenge_even_before_a_secret_is_configured():
    # Mailkube reveals the signing secret only after registration succeeds, so the probe
    # cannot depend on it.
    response = handshake({"hub.mode": "subscribe", "hub.challenge": "a1b2c3"})

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/plain")
    assert response.content == b"a1b2c3"


@pytest.mark.parametrize(
    "query",
    [
        {},
        {"hub.mode": "unsubscribe", "hub.challenge": "a1b2c3"},
        {"hub.mode": "subscribe"},
        {"hub.mode": "subscribe", "hub.challenge": ""},
        {"hub.mode": "subscribe", "hub.challenge": "x" * 257},
    ],
)
def test_anything_but_a_well_formed_handshake_is_refused(query):
    response = handshake(query)

    assert response.status_code == 400
    assert response.content == b"bad handshake"


def test_a_challenge_of_exactly_256_characters_is_echoed():
    challenge = "x" * 256

    assert handshake({"hub.mode": "subscribe", "hub.challenge": challenge}).content == challenge.encode()


def test_the_view_is_exempt_from_login_required_middleware():
    # Under Django's LoginRequiredMiddleware a view without this marker redirects to the login
    # page, and Mailkube follows no redirect: neither the probe nor any delivery would land.
    assert WebhookView.as_view().login_required is False
