# Django Integration

Load this when touching either backend, the payload mapping, the settings surface, the
webhook view, or the system checks.

The framework-neutral rules — thin adapter, one HTTP path, one payload module, one config
module, no persistent state, raw-body webhook verification, error translation, no real host
app in tests — live in [`INTEGRATION_CONTRACT.md`](INTEGRATION_CONTRACT.md) and are not
repeated here. **This file covers only the Django realization**, including the deviations the
integration contract requires be recorded locally.

## The two-backend contract

This is the one structural thing about this package that is not in the shared contract: it ships
**two** entry points in one distribution, and both must keep working.

- **Only the `anymail_*` modules import `anymail`** (`anymail_backend.py`, `anymail_webhooks.py`),
  directly or transitively. Users who install without the `[anymail]` extra depend on that.
  `tests/test_backends.py` imports every other module of the package in a fresh interpreter and
  asserts it rather than trusting it, so a new module is held to the rule the day it lands.
- **`django-anymail` stays in `[project.optional-dependencies]`**, never in `dependencies` or the
  dev group: `uv sync --extra anymail` runs the Anymail tests locally, and the `zero-extra` CI job
  runs the suite *without* the extra to prove the zero-extra path still imports.
- **`__init__.py` imports neither backend.** Django loads a backend from its dotted path, so
  eager re-exports would drag `anymail` into every install.
- Both backends are selectable by `EMAIL_BACKEND` alone. **`INSTALLED_APPS` is optional** and
  only registers the system checks.

## Realizing "one HTTP path" in Anymail

`anymail_backend` subclasses `AnymailBaseBackend`, **not** `AnymailRequestsBackend`. The
requests base is exactly the "framework base class that opens its own HTTP client" the
integration contract forbids: it would re-serialize the payload itself and give this package a
second wire format. Instead the Anymail payload's `set_*` methods accumulate **SDK keyword
arguments** and `post_to_esp` calls the same SDK verb the standalone backend uses.

The error-translation rule lands here concretely: `post_to_esp` **must** turn `MailkubeError`
into `AnymailAPIError`, because Anymail's `fail_silently` only suppresses its own error types.
A test pins it.

## What belongs where

| Concern | Home |
|---|---|
| Django settings to SDK constructor arguments | `_config.py` |
| SDK client creation and release | `_lifecycle.py` |
| Django message to SDK keyword arguments | `_payload.py` |
| Anymail-normalized values to SDK keyword arguments | `anymail_backend.MailkubePayload` |
| The registration handshake, and reading a verified delivery, for both webhook views | `_webhook.py` |
| A parsed Mailkube event to Anymail tracking events | `anymail_webhooks._tracking_events` |
| Wire format, auth, retries, errors, signature verification | the SDK, not this package |

The one conversion both backends genuinely share, turning a single attachment into the SDK's
shape, is `_payload.attachment`. This is the integration contract's "share the conversion they
truly have in common and no more" applied: their inputs differ (raw Django message vs
Anymail-normalized values), so forcing them through one function would obscure both.

## The Anymail tracking view

`anymail_webhooks.MailkubeTrackingWebhookView` turns each verified webhook into
`AnymailTrackingEvent`s on `anymail.signals.tracking`, the way Anymail's built-in ESPs report
theirs. Four things in it depart from how Anymail's own ESP views are built, each for a reason:

- **It builds on `AnymailCoreWebhookView`, not `AnymailBaseWebhookView`.** The Base class adds
  HTTP basic auth read from `ANYMAIL["WEBHOOK_SECRET"]`, which Anymail shares across every ESP.
  Mailkube refuses endpoint URLs carrying `user:pass@`, so basic auth can never pass, and on a
  host that set the shared secret for another ESP the Base class would refuse every Mailkube
  delivery. The signature is the security; a test pins that the shared setting has no effect.
- **It answers `GET`.** Anymail's views allow POST, HEAD and OPTIONS. Mailkube registers a URL
  only after `GET <url>?hub.mode=subscribe&hub.challenge=<token>` echoes the token with a `200`,
  so both views inherit `_webhook.MailkubeChallengeMixin`, which owns that rule once. It sits
  first among the bases and defines no `__init__`, so Anymail's `__init__` still runs.
- **The handshake needs no secret.** Mailkube shows the signing secret only after registration
  succeeds, so the secret is read on POST only.
- **Only events about a sent message are tracked.** `domain.status`, `webhook.status`, and an
  unknown type without a string `data.email_id` produce no event, because the signal carries
  "delivery and tracking events for sent messages" and a receiver that looks rows up by a `None`
  `message_id` matches every row with an empty id. `WebhookView` still delivers them.

Verification runs in `parse_events`, not `validate_request`, because the SDK checks and parses
in one call. The mapping is the pure function `_tracking_events`, so it is tested without a view.
`esp_name` is read from `anymail_backend.EmailBackend`, because receivers filter on it and a
second literal could drift. The secret is the `MAILKUBE_WEBHOOK_SECRET` setting, read through
`get_anymail_setting(..., allow_bare=True)`, which also finds `ANYMAIL["MAILKUBE_WEBHOOK_SECRET"]`;
`_config.py` stays scoped to SDK constructor arguments.

## Django specifics

- **Both backends are synchronous, and use the SDK's sync client.** Django's
  `BaseEmailBackend.send_messages()` and Anymail's `post_to_esp()` are both synchronous hooks,
  and Django offers no async email backend API to implement. Per the integration contract's
  flavour rule, **never reach for `AsyncMailkube` here**, and never wrap it in `asyncio.run()`:
  under ASGI that runs inside a live event loop and raises.
- **The client lifecycle lives once in `_lifecycle.SDKClientMixin`**, mapping Django's
  `open()`/`close()` backend protocol onto the SDK's context-manager lifecycle. Do not
  re-implement `open()`/`close()` in a backend, and do not introduce a module-level client
  singleton: it would leak a connection pool across settings changes and break test isolation.
- **Both webhook views read `request.body`**, Django's accessor for the raw received bytes,
  through `_webhook.read_event`.
- **Both webhook views carry `login_not_required` and `csrf_exempt` on `dispatch`**, through the
  mixin. Under `LoginRequiredMiddleware` a view without the first redirects to the login page,
  and Mailkube follows no redirect.
- **`tests/settings.py` is a minimal settings module and `DATABASES` is deliberately empty**,
  which is how the contract's no-database rule is enforced here.
- Tests exercise the **real** SDK over an `httpx.MockTransport` (see `tests/conftest.py`).
