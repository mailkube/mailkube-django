"""The Anymail tracking view: Mailkube webhooks become ``anymail.signals.tracking`` events.

Skipped entirely without the ``[anymail]`` extra, like ``test_anymail_backend.py``. The mapping
is tested on its own, through payloads the real SDK parses, and then end to end through a
signed delivery.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

pytest.importorskip("anymail")

from anymail.signals import EventType, RejectReason, tracking
from django.test import Client, override_settings
from mailkube import parse_event

from conftest import signed
from mailkube_django.anymail_backend import EmailBackend
from mailkube_django.anymail_webhooks import MailkubeTrackingWebhookView, _tracking_events

pytestmark = pytest.mark.urls("anymail_urls")

URL = "/anymail/mailkube/tracking/"
CREATED = "2026-10-15T08:30:00.000Z"
MESSAGE = {
    "email_id": "56761188-7520-42d8-8898-ff6fc54ce618",
    "created_at": "2026-10-14T16:02:11.000Z",
    "from": "Acme <hello@acme.com>",
    "to": ["alice@example.com"],
    "subject": "Sending this example",
    "domain": "acme.com",
    "tags": [{"name": "campaign", "value": "welcome"}, {"name": "cohort", "value": ""}],
}
EMAIL_ID = MESSAGE["email_id"]
DELIVERY = {"recipient": "alice@example.com", "timestamp": CREATED}
COMPLAINT = {
    "recipient": "alice@example.com",
    "timestamp": "2026-10-15T08:30:00.000Z",
    "feedback_type": "abuse",
    "provider": "yahoo.com",
}
DOMAIN_STATUS = {
    "type": "domain.status",
    "created_at": CREATED,
    "data": {
        "domain": "acme.com",
        "status": "active",
        "onboarding_state": "verified",
        "previous": {"status": "pending", "onboarding_state": "pending"},
    },
}
WEBHOOK_STATUS = {
    "type": "webhook.status",
    "created_at": CREATED,
    "data": {
        "endpoint_url": "https://acme.com/hooks/",
        "is_active": False,
        "is_deleted": False,
        "disabled_reason": "failures",
        "previous": {"is_active": True, "is_deleted": False, "disabled_reason": ""},
    },
}
#: Every field the mapping may set from a block, unset. A row lists only what it sets, and the
#: test asserts the rest stayed empty.
NOTHING = {
    "recipient": None,
    "reject_reason": None,
    "mta_response": None,
    "description": None,
    "click_url": None,
    "user_agent": None,
}


def message_event(event_type: str, block: dict, created_at: str = CREATED) -> dict:
    return {"type": event_type, "created_at": created_at, "data": {**MESSAGE, **block}}


def mapped(payload: dict, event_id: str = "wh_1"):
    return _tracking_events(parse_event(json.dumps(payload)), event_id)


# --- The mapping ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event_type", "block", "expected"),
    [
        (
            "email.scheduled",
            {"scheduled": {"scheduled_at": "2026-10-16T09:00:00.000Z", "batch_id": None}},
            {"event_type": EventType.QUEUED},
        ),
        ("email.sent", {"sent": DELIVERY}, {"event_type": EventType.SENT, "recipient": "alice@example.com"}),
        (
            "email.delivered",
            {"delivery": DELIVERY},
            {"event_type": EventType.DELIVERED, "recipient": "alice@example.com"},
        ),
        (
            "email.delivery_delayed",
            {"delay": {**DELIVERY, "code": 421, "reason": "4.7.0 try again later"}},
            {
                "event_type": EventType.DEFERRED,
                "recipient": "alice@example.com",
                "mta_response": "421 4.7.0 try again later",
            },
        ),
        (
            "email.bounced",
            {"bounce": {**DELIVERY, "code": 550, "reason": "5.1.1 no such user"}},
            {
                "event_type": EventType.BOUNCED,
                "recipient": "alice@example.com",
                "reject_reason": RejectReason.BOUNCED,
                "mta_response": "550 5.1.1 no such user",
            },
        ),
        (
            "email.failed",
            {"failed": {"reason": "suppressed_at_dispatch", "timestamp": CREATED}},
            {"event_type": EventType.FAILED, "description": "suppressed_at_dispatch"},
        ),
        (
            "email.opened",
            {"open": {"timestamp": CREATED, "ipAddress": "192.0.2.1", "country": "FR", "userAgent": "Mail/1.0"}},
            {"event_type": EventType.OPENED, "user_agent": "Mail/1.0"},
        ),
        (
            "email.opened",
            {"open": {"timestamp": CREATED}},
            {"event_type": EventType.OPENED},
        ),
        (
            "email.clicked",
            {"click": {"timestamp": CREATED, "link": "https://acme.com/offer", "userAgent": "Mail/1.0"}},
            {"event_type": EventType.CLICKED, "click_url": "https://acme.com/offer", "user_agent": "Mail/1.0"},
        ),
        (
            "email.complained",
            {"complaint": COMPLAINT},
            {"event_type": EventType.COMPLAINED, "recipient": "alice@example.com"},
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_a_message_event_maps_to_one_tracking_event(event_type, block, expected):
    (tracked,) = mapped(message_event(event_type, block))

    assert tracked.message_id == EMAIL_ID
    assert tracked.event_id == "wh_1"
    assert tracked.timestamp == datetime(2026, 10, 15, 8, 30, tzinfo=UTC)
    # Tag names, the inverse of the backend's set_tags, which sends each name with a blank value.
    assert tracked.tags == ["campaign", "cohort"]
    for name, value in {**NOTHING, **expected}.items():
        assert getattr(tracked, name) == value, name


def test_esp_event_is_the_parsed_event_in_its_wire_form():
    payload = message_event("email.complained", {"complaint": COMPLAINT})

    (tracked,) = mapped(payload)

    # JSON-ready, under the wire's own keys ("from", not the model's "from_"), as Anymail's JSON
    # ESPs hand over their parsed body.
    assert tracked.esp_event == payload


def test_a_suppression_fans_out_into_one_rejection_per_address():
    payload = message_event(
        "email.suppressed", {"suppression": {"recipients": ["a@x.com", "b@x.com"], "timestamp": CREATED}}
    )

    first, second = mapped(payload)

    assert [first.recipient, second.recipient] == ["a@x.com", "b@x.com"]
    # A shared id would make a receiver that dedupes on event_id drop every address after the first.
    assert [first.event_id, second.event_id] == ["wh_1:a@x.com", "wh_1:b@x.com"]
    for tracked in (first, second):
        assert tracked.event_type == EventType.REJECTED
        assert tracked.reject_reason == RejectReason.BLOCKED
        assert tracked.message_id == EMAIL_ID


@pytest.mark.parametrize("created_at", ["not a time", "2026-13-45T08:30:00Z"], ids=["unparseable", "impossible"])
def test_an_unreadable_envelope_time_leaves_the_timestamp_empty(created_at):
    (tracked,) = mapped(message_event("email.delivered", {"delivery": DELIVERY}, created_at=created_at))

    assert tracked.timestamp is None


@pytest.mark.parametrize("payload", [DOMAIN_STATUS, WEBHOOK_STATUS], ids=["domain.status", "webhook.status"])
def test_an_account_event_produces_no_tracking_event(payload):
    # The tracking signal carries events about sent messages. With message_id=None, a receiver
    # that looks rows up by message id would match every row whose id is empty.
    assert mapped(payload) == []


def test_an_unknown_type_about_a_message_is_tracked_as_unknown():
    (tracked,) = mapped({"type": "email.teleported", "created_at": CREATED, "data": {"email_id": EMAIL_ID}})

    assert tracked.event_type == EventType.UNKNOWN
    assert tracked.message_id == EMAIL_ID
    assert tracked.recipient is None


@pytest.mark.parametrize("data", [{}, {"email_id": 42}], ids=["no email_id", "non-string email_id"])
def test_an_unknown_type_without_a_message_id_produces_no_tracking_event(data):
    assert mapped({"type": "account.teleported", "created_at": CREATED, "data": data}) == []


# --- The view, end to end ---------------------------------------------------------------------


@pytest.fixture
def received():
    events = []

    # weak=False: a local function has no other strong reference, and Django's default weak
    # connection would collect it before the view fires the signal.
    def collect(sender, event, esp_name, **kwargs):
        events.append((event, esp_name))

    tracking.connect(collect, weak=False)
    yield events
    tracking.disconnect(collect)


def deliver(payload: dict, headers: dict[str, str] | None = None, client: Client | None = None):
    body = json.dumps(payload).encode()
    return (client or Client()).post(URL, data=body, content_type="application/json", **(headers or signed(body)))


def test_a_verified_delivery_reaches_the_tracking_signal(received):
    response = deliver(message_event("email.delivered", {"delivery": DELIVERY}))

    assert response.status_code == 200
    ((tracked, esp_name),) = received
    assert esp_name == "Mailkube" == EmailBackend.esp_name
    assert tracked.event_type == EventType.DELIVERED
    assert tracked.message_id == EMAIL_ID
    assert tracked.event_id == "wh_1"
    assert tracked.timestamp == datetime(2026, 10, 15, 8, 30, tzinfo=UTC)


def test_a_bad_signature_is_refused_and_nothing_is_signalled(received):
    payload = message_event("email.delivered", {"delivery": DELIVERY})
    headers = signed(json.dumps(payload).encode(), secret="whsec_someone_else")

    assert deliver(payload, headers).status_code == 400
    assert received == []


def test_a_signed_but_unreadable_body_is_refused(received):
    assert deliver({"type": "email.sent", "created_at": CREATED, "data": {}}).status_code == 400
    assert received == []


@override_settings(MAILKUBE_WEBHOOK_SECRET=None)
def test_an_unconfigured_secret_fails_loudly_rather_than_accepting_anything(received):
    response = deliver(
        message_event("email.delivered", {"delivery": DELIVERY}), client=Client(raise_request_exception=False)
    )

    assert response.status_code == 500
    assert received == []


@override_settings(MAILKUBE_WEBHOOK_SECRET=None, ANYMAIL={"MAILKUBE_WEBHOOK_SECRET": "whsec_test"})
def test_the_secret_is_also_read_from_the_anymail_settings_dict(received):
    assert deliver(message_event("email.delivered", {"delivery": DELIVERY})).status_code == 200
    assert len(received) == 1


def test_an_account_event_is_acknowledged_without_a_signal(received):
    assert deliver(DOMAIN_STATUS).status_code == 200
    assert received == []


def test_a_delivery_needs_no_csrf_token(received):
    response = deliver(
        message_event("email.delivered", {"delivery": DELIVERY}), client=Client(enforce_csrf_checks=True)
    )

    assert response.status_code == 200


def test_the_view_is_exempt_from_login_required_middleware():
    assert MailkubeTrackingWebhookView.as_view().login_required is False


# --- The handshake ----------------------------------------------------------------------------


@override_settings(MAILKUBE_WEBHOOK_SECRET=None)
def test_the_handshake_echoes_the_challenge_before_a_secret_is_configured():
    response = Client().get(URL, {"hub.mode": "subscribe", "hub.challenge": "a1b2c3"})

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/plain")
    assert response.content == b"a1b2c3"


def test_a_malformed_handshake_is_refused():
    response = Client().get(URL, {"hub.mode": "subscribe"})

    assert response.status_code == 400
    assert response.content == b"bad handshake"


@override_settings(ANYMAIL={"WEBHOOK_SECRET": "user:pass"})
def test_anymails_shared_basic_auth_secret_does_not_apply(received):
    # Anymail reads ANYMAIL["WEBHOOK_SECRET"] as basic auth for every ESP. Mailkube refuses
    # endpoint URLs carrying credentials, so a view that enforced it would refuse the probe and
    # every delivery on a host that set it for another ESP. The signature is the security.
    assert Client().get(URL, {"hub.mode": "subscribe", "hub.challenge": "a1b2c3"}).status_code == 200
    assert deliver(message_event("email.delivered", {"delivery": DELIVERY})).status_code == 200
    assert len(received) == 1


# --- The acceptance shape ---------------------------------------------------------------------


def test_a_receiver_keyed_on_message_id_sees_each_outcome_on_the_right_row():
    # The shape of a host app that stores sent messages and updates them from tracking events
    # (InvenTree's handle_event, for one): look the row up by message_id, record the event type.
    # A None message_id would match every row with an empty id, so the receiver refuses one.
    rows: dict[str, list[str]] = {EMAIL_ID: []}

    def handle_event(sender, event, esp_name, **kwargs):
        assert event.message_id is not None
        rows[event.message_id].append(event.event_type)

    tracking.connect(handle_event, weak=False)
    try:
        for payload in [
            message_event("email.delivered", {"delivery": DELIVERY}),
            message_event("email.opened", {"open": {"timestamp": CREATED}}),
            message_event("email.clicked", {"click": {"timestamp": CREATED, "link": "https://acme.com/"}}),
            message_event("email.bounced", {"bounce": {**DELIVERY, "code": 550, "reason": "no such user"}}),
            message_event("email.complained", {"complaint": COMPLAINT}),
            DOMAIN_STATUS,
        ]:
            assert deliver(payload).status_code == 200
    finally:
        tracking.disconnect(handle_event)

    assert rows == {
        EMAIL_ID: [EventType.DELIVERED, EventType.OPENED, EventType.CLICKED, EventType.BOUNCED, EventType.COMPLAINED]
    }
