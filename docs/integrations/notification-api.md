# Journey notification webhooks — notification API

The notification API lets a client register the same kind of watch a traveller registers in
`/varsel` — origin, destination, weekdays and a boarding window — and receive one signed HTTPS
webhook per disrupted train, carrying the ready-to-display Norwegian title and body `/varsel` would
have pushed to its own browsers.

This document is the contract. `firebase-bff.md` beside it is the integration guide for the two
vendored TypeScript packages, which is where a client should start; the operating contract — flags,
rollout order, retention clauses checked against the code, and what an operator has to do — is
`../operations/notification-webhooks.md`.

Every path in this document is relative to the base URL of your environment, which is Entur's API
gateway (see [Environments](#environments)): `POST /subscriptions` in dev is
`POST https://api.dev.entur.io/smart-avvik/notifications/v1/subscriptions`. Inside the app the same
routes sit under `/notification-api/v1`, which is not reachable from outside.

The machine-readable contracts are checked in and are the authority where this page and they
disagree:

| file | what it is |
|---|---|
| `contracts/notifications/v1/openapi.json` | the seven routes, hand-authored — six credentialed, and the public journey-keyed read `GET /journey-alerts` (`security: []` on that one operation). Its tags — `notification-subscriptions`, `notification-destinations`, `notification-test`, `notification-journey-alerts` — are the two routers' own, pinned as one vocabulary by a test; a bare `subscriptions` would say nothing among this app's other paths |
| `contracts/notifications/v1/subscription.schema.json` | the subscription request and response |
| `contracts/notifications/v1/event.schema.json` | the event envelope (`additionalProperties: false`) |
| `contracts/notifications/v1/signing-vectors.json` | seven cross-language signing vectors, self-describing |
| `contracts/notifications/v1/test-event-sample.json` | one synthetic event, **generated** from `_synthetic_event` rather than authored — the worked example of a real payload, and what the vendored receiver's end-to-end scenario reads. Regenerate it; do not edit it |

---

## What this is not

**We do not know whether a notification reached a phone.** A 2xx from your BFF is a durable receipt
at your endpoint and nothing more. Everything after it — recipient mapping, consent, FCM/APNs,
presentation — is yours, and no measurement on our side can stand in for it.

**Delivery is at-least-once with no ordering guarantee.** The published contract is *one attempt per
notification pass while the event is valid*. The pass runs on SIRI ingestion changes rather than a
schedule, so the retry **interval** is a measurement (~296 s, 2026-09-08) and not a constant; only
the validity **horizon** is a number. See [Delivery semantics](#delivery-semantics).

**The receiver's guarantee is one *decision*, at-least-once *dispatch*.** The supplied packages make
exactly one suppression decision per event and replay it verbatim; they do not make dispatch
exactly-once, and deliberately so. See [What the packages guarantee](#what-the-packages-guarantee).

**Nothing here is a claim about alert quality**, and nothing anywhere is a claim about any operator
but **Vy rail**. `/historikk` and `/meldinger` score `/varsel`'s decision logic, and **since
2026-09-13 they cover a webhook-only route too**: every journey definition the poller matches is
written, with a `channel` discriminator saying which side was watching. What is still **unscored,
deliberately**, is a definition read through [`GET /journey-alerts`](#the-journey-keyed-read) that
nobody registered. `../operations/notification-webhooks.md` states the five limitations that follow
(KTD12) — the fourth of them now closed — and the enablement condition they impose.

---

## Quickstart

1. **Ask an operator to provision you.** There is no self-service. Provisioning creates the client
   account, one callback destination per environment, and one API credential; every action lands in
   an append-only audit record. See `scripts/manage_notification_client.py` and the operations doc.
   You get back a `key-id` and a secret **shown once** (from `issue-key`), and a `destination_id`.
   **You also need the verification secret your receiver checks signatures with**, and the operator
   prints it for you with `show-signing-secret` — once per live generation, and again after each
   `rotate-signing`. **No route serves it and none ever will**, which is the interesting half: a
   secret fetchable over your own API credential is a secret that credential can be traded for, so
   `GET /destinations/current` gives you the generation *numbers* and never calls the derivation at
   all. The value is derived from the environment's signing root over the destination and
   generation, so nothing stores it and one client's leaked receiver secret forges nothing for
   another. It is a live credential: take it the way you would take a password, not in a ticket or a
   chat message. Environments are separate GCP projects: a dev credential is worthless in prd.
2. **Stand up a receiver.** `firebase-bff.md`. The vendored packages do the signature verification,
   the idempotent inbox, revision ordering and duplicate suppression; you supply recipient lookup,
   an eligibility recheck and native dispatch.
3. **Register a test-only watch.**

   ```http
   POST /smart-avvik/notifications/v1/subscriptions
   Host: api.dev.entur.io
   Authorization: Bearer sman_0123456789abcdef0123.<secret>
   ET-Client-Name: acme-commuterapp
   Content-Type: application/json

   {"subscription_id": "smoke-1", "destination_id": "acme-prod",
    "from_stop": "NSR:StopPlace:337", "to_stop": "NSR:StopPlace:59872",
    "begin": "07:00", "end": "09:00", "days": [0,1,2,3,4],
    "external_ref": "commuter-4711", "test": true}
   ```

   `test: true` is **immutable** — it cannot be set or cleared later, only deleted and re-created.
4. **Fire a synthetic event.** `POST /test-events` with
   `{"subscription_id": "smoke-1"}`. One signed event goes to your callback, nothing is stored on
   our side, and the daily cap is untouched. Six per minute.
5. **Register the real watches** with `test` omitted, and watch for events.

---

## Authentication

```
Authorization: Bearer <key-id>.<secret>
```

- `key-id` is `sman_` + 20 hex characters (`^sman_[0-9a-f]{20}$`, 25 characters).
- `secret` is 256 bits, url-safe base64 without padding (43 characters). It is shown **once**, at
  issue, and stored only as an HMAC-SHA256 hash under a per-environment pepper.
- The separator is `.`, which occurs in neither half.
- A **bearer header, never a cookie**: this app carries one global `CORSMiddleware` with
  `allow_origins=["*"]`, so every endpoint is reachable from every origin and a cookie would be sent
  from all of them.

**Several credentials are live at once** (up to 8 active per client), so a rotation is: issue a new
one, cut over, revoke the old. Revocation takes effect on your next request. A client-level
suspension takes effect within 60 s.

Every failure — missing header, wrong scheme, unknown `key-id`, revoked credential, wrong secret,
expired credential — answers the same **401 `{"detail": "unauthorized"}`** with
`WWW-Authenticate: Bearer`. The reason is logged and never returned: "unknown key id" and "wrong
secret" must not be distinguishable over the wire. A suspended client gets **403 `client_suspended`**.

**Reads are authenticated and throttled exactly like writes.** A GET is a Firestore query like any
other.

**One route is public.** [`GET /journey-alerts`](#the-journey-keyed-read) takes no credential at all:
it is keyed on a stop pair and a period, holds nothing personal, and reads the service's in-process
caches rather than Firestore. It has its own limiter instead, shared by every anonymous caller, and
its contract is its own section below. Everything else on the prefix is authenticated as described
here.

---

## Rate limits and quotas

**The per-client values are pilot defaults, set per client.** Your operator can raise or lower three
of them on your account without a deploy: active subscriptions, requests per minute, and the daily
notification cap per subscription (4 by default, the same as `/varsel`'s per registration). Ask for the
numbers your integration needs when you are provisioned. Two things about them worth knowing: a
subscription ceiling above 10 000 needs work on our side first (the create transaction counts your
live subscriptions by reading them, and past that the count has to become an aggregation), and your
daily cap is copied onto each subscription when you write it, so a raised cap reaches an existing
subscription on your next `POST` of it — the idempotent re-registration is enough.

| limit | value | breach |
|---|---|---|
| gateway, per `ET-Client-Name`, every route | 300 req/min, 20 req/s (the Entur app's BFF: 3 000 req/min, 100 req/s) | `429` with an Apigee `fault` body, `QuotaViolation` or `SpikeArrestViolation` |
| gateway, no `ET-Client-Name`, per client IP | 60 req/min, 5 req/s | same |
| global pre-lookup, process-wide, 60 s sliding | 300 req/min | `429 rate_limited`, `Retry-After: 60` |
| per client, after authentication, 60 s sliding | 120 req/min (default; per client) | `429 rate_limited`, `Retry-After: 60` |
| `POST /test-events`, per client, on top of the above | 6 req/min | `429 test_events_rate_limited`, `Retry-After: 60` |
| active subscriptions per client | 500 (default; per client, at most 10 000) | `429 quota_exceeded`, `Retry-After: 300` |
| alert deliveries per subscription per Oslo day | 4 (default; per client, at most 1 000) | the next is suppressed for the day, not queued |
| active credentials per client | 8 | operator-side `Conflict` |
| active destinations per client | 4 | operator-side `Conflict` |
| list page size | default 100, max 500 | `422` outside 1–500 |
| `GET /journey-alerts`, process-wide, every anonymous caller, 60 s sliding | 3 000 req/min | `429 rate_limited`, `Retry-After: 60` |
| `GET /journey-alerts`, per canonical stop pair, 60 s sliding | 30 req/min | `429 rate_limited`, `Retry-After: 60` |
| `GET /journey-alerts` wordings, every anonymous caller together | 120 / min, 2 000 / h, 10 000 / day | the entry carries the template with `wording.status: rate_limited`; never a 429 |
| `GET /journey-alerts` Journey Planner lookups, every anonymous caller together | 30 / min | the entry carries no alternative with `alternative.status: unanswered`; never a 429 |
| `GET /journey-alerts` wordings per read | 4, soonest departure first, `KIX:PlanRemoved:` trains not counted | the rest carry the template with `wording.status: not_worded`, re-evaluated on every read as the trains ahead depart |
| `GET /journey-alerts` `wait` / `limit` | 0–20 s (default 20) / 1–20 (default 10) | `422` outside those |

The two limiter tiers exist because *verifying a credential is itself store work*: a repeated bad
credential is refused by the global tier and a short-TTL negative cache before any Firestore read, so
it cannot spend a real client's budget. An anonymous flood can still exhaust the global tier, an
accepted trade.

**3 000 a minute is a CEILING, not a throughput promise.** It was 300 until 2026-09-13. What the
process can actually serve depends on how many of your reads hit its per-cycle cache: a read for a
journey definition somebody has registered with us is answered from figures the poller already
built, and one for a definition nobody has registered runs the matcher in the same interpreter the
poller uses. You cannot tell which yours is, and the answer does not say. In practice: poll on a
human cadence (a favourites panel needs one read a minute, not one a second), keep your own cached
answer, and treat a `429` as an ordinary state rather than an error to retry immediately.

**The public read's limiter and allowances are a separate ledger, and a SHARED one.** They are not
the credentialed tiers above and never touch a client's own budget — but they are also not per
caller: the app's BFF has no reserved slice, so one anonymous source at the ceiling holds every
caller at 429, and one at the daily wording allowance holds every caller template-only for the
trailing day. Treat both as ordinary states and serve your cached answer.

`Retry-After` on a quota breach is deliberately 300 s and not 60: a subscription-count ceiling does
not clear when a limiter window rolls over, so telling you to retry in a minute would invite exactly
the retry loop the ceiling exists to stop.

---

## Availability

The router is **mounted unconditionally in every environment**, independent of the channel flag —
gating onboarding on the flag that needs onboarding is circular. Two consequences:

- `/notification-api/v1` appears in the app's public `/docs` (FastAPI's default `docs_url`). Accepted
  rather than overlooked: this surface is publicly reachable by design, with the credential, the
  two-tier limiter and the quotas in front of it. The routes listed there answer `404` on the app's
  host; call them through the gateway.
- A deployment whose store or key pepper is not configured answers **503
  `{"detail": "channel_not_configured"}`** with `Retry-After: 60` on every **credentialed** route —
  never 401. The public read is the exception: it never touches the store or the pepper, so it is
  never `channel_not_configured` — it serves in every environment, with the one 503
  of its own below.
  **Neither environment answers this today: dev and prd have had the pepper since 2026-09-10.** The database name ships in the base chart and is
  inherited everywhere, so the pepper is the only discriminator. Any other store fault answers **503 `store_unavailable`**.
- **The public read has a 503 of its own**: **503 `{"detail": "predictions_not_loaded"}`** with
  `Retry-After: 60` while the process has no predictions loaded. It is deliberately never an empty
  list: an empty list off an empty cache would report an empty process as a calm day. A new
  process loads the predictions the last one built before it takes requests, whatever their age, so
  a deploy or a restart does not produce it; you meet it only when no predictions were ever built
  in that environment, until the first poller cycle. Your own cache carries the panel across it. A failed match answers **503 `matcher_failed`**, likewise retryable.

`NOTIFICATION_WEBHOOKS_ENABLED` gates the *notification pass* — whether the poller matches
subscriptions and delivers events — not the API. With it off you can register watches and read them
back; no event is minted and nothing is delivered.

---

## Routes

All seven sit under the base URL ([Environments](#environments)). On the six credentialed ones both the authentication and
the throttle dependency run before the handler; the seventh, `GET /journey-alerts`, is public and has
[its own section](#the-journey-keyed-read).

### `POST /subscriptions` — create or replace a watch

There is no PUT and no PATCH. Your own `subscription_id` is the idempotency key; the stored document
id is `<client_id>~<your reference>`, so two clients may use the same reference and neither can
address the other's record.

| field | type | required | rule |
|---|---|---|---|
| `subscription_id` | string | yes | 1–128 of `[A-Za-z0-9._:-]` |
| `destination_id` | string | yes | 1–128 of `[A-Za-z0-9._:-]`; must be yours and active |
| `from_stop` | string | yes | `^NSR:StopPlace:[0-9]+$`; a parent (multimodal) StopPlace means every stop under it |
| `to_stop` | string | yes | `^NSR:StopPlace:[0-9]+$`, and different from `from_stop` **after canonicalisation** |
| `begin` | string | yes | `HH:MM`, 24 h |
| `end` | string | yes | `HH:MM`, different from `begin`. Before `begin` is a window over midnight, which belongs to the weekday it **begins** on (see [A window over midnight](#a-window-over-midnight)) |
| `days` | array of int | yes | non-empty subset of 0–6, 0 = Monday. Order and duplicates are normalised |
| `external_ref` | string | no | ≤ 256 characters, opaque to us, echoed on every event |
| `test` | boolean | no | default `false`. **Immutable after creation** |

`If-Match: <version>` is optional optimistic concurrency. A mismatch, or an `If-Match` on a reference
that does not exist, is **409 `version_conflict`**.

Outcomes: **201** on create; **200** when the definition is byte-identical (no store write at all, so
a retry cannot bump the version, reset a horizon or clear a spent cap slot — it only refreshes the
inactivity horizon, because re-POSTing *is* the "still interested" signal); **200** with a bumped
`version` on an amendment.

**A tombstoned reference is never resurrected.** The id is spent and its record is the audit trail:
`409 "subscription id was deleted or has passed one of its horizons; use a new id"`.

The response is the stored subscription: the nine submitted fields (with `subscription_id` as your
bare reference), plus `client_id`, `version`, `status`, `servable`, `servable_checked_at`,
`expires_at`, `created_at`, `updated_at`, and `alerts` — which is **always `null` on this route**.

### `GET /subscriptions` — list

`limit` (1–500, default 100) and `after` (a previous page's `next_cursor`). A cursor the current set
does not contain is **400 `unknown_cursor`**, deliberately rather than an empty page. Alert state for
the whole page comes from one client-scoped query; see [Alert state](#alert-state).

Response: `count`, `limit`, `next_cursor` (`null` on the last page), `subscriptions`.

### `GET /subscriptions/{id}` — one watch

Accepts the bare reference or the namespaced `<client_id>~<reference>` form an event carries.
Missing, tombstoned, expired and another client's are all **404 `not_found`** — the difference
between 403 and 404 would be an enumeration oracle.

### `DELETE /subscriptions/{id}` — stop a watch

Idempotent, and never 404s. See [Retention and deletion](#retention-and-deletion) for what it does and
what `cleanup.state: "pending"` obliges you to do.

Response: `subscription_id`, `status` (always `"deleted"`), `existed`, and `cleanup` — `null` when
`existed: false`, otherwise `{state, passes, deleted_events, deleted_deliveries, deleted_subjects,
residual_hours}`.

### `GET /destinations/current` — your callback and its signing generations

`destination_id`, `callback_url`, `status`, `paused`, `paused_at`, `paused_reason`, `ready`, and
`signing_generations: {active, retiring}` — **generation numbers only**. A signing secret is derived
from a root over `destination_id || generation` and is stored nowhere, so this endpoint has nothing
to leak, and it never calls the derivation either.

`ready` is `active AND not paused AND signing configured in this deployment`.

### `POST /test-events` — one signed synthetic event

`{"subscription_id": "<your reference>"}` — and, like the two path routes, the namespaced
`<client_id>~<reference>` form works too. That matters more than it sounds: the id you have to hand
is usually the one a `GET` response or an event your receiver just handled gave you, and that is the
namespaced form, so accepting only the bare reference meant a 422 from a value this API had itself
just served. Refused with **409 `not_a_test_subscription`** unless the watch was created
`test: true`.

`TestEventRequest.subscription_id` is therefore the one property in `openapi.json` stated inline
rather than `$ref`-ed into `subscription.schema.json`: that file's definition is the **create-side**
constraint (128 characters, no `~`) and is correctly strict there, since a create body must never
name the namespaced form. Until 2026-09-09 this request body referenced it, so a client generating
or validating against the published schema refused the namespaced id client-side — the same bug the
server had already been fixed for, one layer out. **Do not widen the shared definition to reconcile
them**; they are two different constraints.

Sent synchronously and **nothing is stored** — no event, no delivery, no alert subject, no cap slot.
That is not convenience: the pending-event ceiling is exact rather than best-effort *because the emit
path has exactly one writer*, and a route that minted an event would falsify every quota check in the
store.

Answers **200 with the outcome** even when your endpoint rejected it —
`{event_id, subscription_id, destination_id, delivered, status, error, signed_generations}` — because
this is a diagnostic endpoint and the classification is the diagnosis. A refusal on *our* side (not a
test watch, paused destination, signing not configured) is a 4xx/503 as usual.

**A test event is a faithful sample, and it is meant to be the thing you write your receiver
against** — it is the only body you can see before a real disruption. Its `payload` carries the same
keys a real event's does, pinned in both directions by
`test_the_synthetic_payload_has_the_same_shape_as_a_real_one`, and the body is projected through the
delivery pass's own `wire_event` allow-list and serialized by its own `event_body` — the same
allow-list and the same serializer a real delivery goes through, so key order, UTF-8 and timestamp
rendering are identical too.

It is a coherent **confirmed cancellation** rather than an arbitrary sample, because the schema's own
rule is that a `confirmed` event carries probabilities of 1.0 and null delay figures; a synthetic
event stating 1.0 under `predicted` would teach a combination no real event produces. Its
`has_situation` is `false` and truthfully so — no SIRI-SX message named this train, and its
`alert_threshold` is therefore the **no-SX cut** rather than the published one (see
[the payload](#payload)).

Two things still differ, both deliberately: `alert_id` and `event_id` are **random** here, where a
real event derives them from the subject and revision — otherwise the supplied receiver's duplicate
rule would give you exactly one notification however many test events you asked for — and
`journey_ref` is a `KIX:Test:` reference that can never collide with a real subject.

What does *not* change is that `payload` is an **open** object: the schema declares
`additionalProperties: false` on the envelope only, and its sub-objects carry no property list. So a
differently named key inside `payload` would be schema-valid and wrong, which is exactly why that
shape is pinned by a test rather than by the schema.

### `GET /journey-alerts` — the public read

No credential. The alert-worthy trains ahead on a journey definition nobody registered, each carrying
the event's own `payload`. Its parameters, statuses, wait budget, caching rule and the BFF guidance
are [The journey-keyed read](#the-journey-keyed-read) below.

### `GET /journey-status` — every train today, graded

No credential. Every Vy and SJ Norge train in today's window on a definition, and each departure
with a change where those are evaluated, graded as a fact or a forecast. See
[The journey-status read](#the-journey-status-read) below.

### Errors

Every error this module raises itself is `{"detail": "<short stable string>"}`:

| status | `detail` |
|---|---|
| 400 | `if_match_must_be_a_version_integer`, `unknown_cursor` |
| 401 | `unauthorized` |
| 403 | `client_suspended` |
| 404 | `not_found`, `no_destination` |
| 409 | `version_conflict`, `not_a_test_subscription`, `destination_missing`, `destination_paused` |
| 422 | `unknown_destination` |
| 429 | `rate_limited`, `quota_exceeded`, `test_events_rate_limited` — and `rate_limited` from the public read's own limiter |
| 503 | `channel_not_configured`, `store_unavailable`, `signing_not_configured` — and, on the public reads only, `predictions_not_loaded`, `matcher_failed` (`journey-alerts`) and `plan_not_loaded`, `status_failed` (`journey-status`) |

Validation refusals carry prose rather than a code, and it is the prose `/varsel`'s own rules produce:
`"begin and end must differ"`,
`"days must be a non-empty subset of 0..6 (0=Monday)"`, `"begin/end must be HH:MM (24h)"`,
`"from_stop and to_stop must differ"`, `"the test marker is immutable; delete and re-create instead"`,
`"subscription id already exists with a different definition"`, `f"version is {n}, not {m}"`.
The public read adds two of its own, and neither echoes your value:
`"from_stop and to_stop must be NSR:StopPlace:<digits>"`, `"begin and end must be given together"`.

**One shape this page cannot flatten:** a schema-level 422 — an unknown body field under
`extra="forbid"`, a `subscription_id` failing its pattern, `limit` out of range, a path segment over
its 257-character bound — is FastAPI's default, where `detail` is an **array of objects**
(`type`/`loc`/`msg`/`input`, plus `ctx` where there is a constraint to quote), not a string. Parse
`detail` defensively: branch on its type.

The OpenAPI document publishes both shapes rather than promising only the string one, which it did
until 2026-09-09: `ValidationError` is the array shape, `Error` the string, and every documented 422
is one or the other — `oneOf` on `POST /subscriptions` and on `GET /journey-alerts`, the two routes
with a refusal of their own at that status, and `ValidationError` alone on the four routes where the
framework is the only thing that can return it (both subscription `GET`s, the `DELETE`, and
`POST /test-events`). `GET /destinations/current`
documents no 422 because it constrains nothing: no body, no query, no path parameter. Flattening the
array into `Error` would need a `RequestValidationError` handler, and FastAPI registers those per
application rather than per router — this API shares a process with `/varsel-api`, `/historikk-api`
and `/meldinger-api`, whose validation bodies would silently change shape with it. Two honest shapes,
not one uniform shape bought at that price.

---

## Servability

`servable` and `servable_checked_at` answer "can the service alert on any planned trip between these
two places today?", from `/varsel`'s own connectivity check. Where the deployment evaluates trips
with a change (`TRIP_PLANS_ENABLED`, on in dev since 2026-10-28 and off in prd), that is a
direct trip **or** a trip with a change that rides a Vy or SJ Norge train, read off the timetable of
trips with a change the service holds for the pair, today's and tomorrow's. Elsewhere it is a direct
trip only, as before.

- **A pair no direct trip serves is stored, never refused.** Weekend-only and seasonal routes are why
  a refusal would be wrong.
- **`null` means the answer could not be established** — it has not been asked yet, or an outage or a
  timeout prevented an answer. It is never an all-clear, and it is never written as `false`.
- The answer is retired when you amend the definition, and established again on the next sweep.

**A create or a replace answers `servable: null`, always.** It used to ask at registration time, and
does not since 2026-09-13: the question is a BigQuery job, this API exists to onboard an existing
commuter base, and a job per write made the registration path as slow and as expensive as the
question. **A background sweep establishes it instead**, so plan for the field to be `null` on the
response to every write and to become `true`/`false` within the hour. If your UI renders the caveat,
render nothing at all for `null` — the same rule as before, now reached more often.

How long "within the hour" is, concretely: the sweep runs once per poller cycle (~5 minutes) and
writes at most 2 000 records per cycle, so a fresh bulk load of 100 000 subscriptions settles over
roughly 50 cycles — about four hours — and anything smaller settles on the next cycle or two.

**It is then re-asked, and the cadence is `/varsel`'s own: every six hours per record.** A
weekend-only ferry registered on a Friday evening, a seasonal route registered out of season and a
pair whose timetable had not been published yet all answer "no direct service" and start running
later, so the caveat clears by itself. Four properties of that sweep are worth knowing:

- **Only `false` and `null` are re-asked.** A `true` is never re-checked, deliberately: the harm is
  one-directional — a stale `false` shows you a caveat about a watch that is working, while a stale
  `true` renders nothing and publishes its own age in `servable_checked_at`, which is what R6 asks
  for instead of a silent all-clear.
- **The stamp moves on every established answer, including an unchanged `false`.** So
  `servable_checked_at` is the age of the last *answer*, not of the last *change*.
- **A check that could not be established writes nothing at all** — neither the value nor the stamp.
  One BigQuery blip must not become a freshly-stamped non-answer.
- **Where trips with a change are evaluated, a pair no direct trip serves is not answered until its
  timetable of trips with a change is held.** Until then the check is not established, so the
  record keeps `null` (or its last answer) and is asked again on every sweep rather than six hours
  later: a route served only with a change does not carry a `false` for hours after you register it.

**One window where it does not run**, and it is worth knowing during onboarding: the sweep is gated
on the same flag as delivery, so until the webhook channel is enabled in that environment nothing
establishes or refreshes a caveat and every record reads `servable: null`. Re-`POST`ing the
*identical* definition does not ask either — that path is a liveness touch, and it leaves an
established answer alone rather than retiring it.

Related: `/varsel` rewrites stored registrations onto canonical stop refs when the stop registry
rebuilds, and that rewrite reaches its own state blob and **not** Firestore. Your refs are
canonicalised on the way in; re-POSTing re-canonicalises them.

---

## Alert state

The two GET routes carry `alerts` — what we currently hold about this watch, read from committed
events. It is **always `null`** on the create/replace response, so `null` means "not included in this
response", never "nothing standing" (that is `n_active: 0` with `truncated: false`).

```json
{"as_of": "...", "n_active": 6, "n_confirmed": 2, "truncated": false, "subjects": [ ... ]}
```

Each subject: `alert_id`, `phase` (`predicted` or `confirmed` — a withdrawn alert is never listed),
`revision`, `delivered_revision` (`null` = an alert we hold and you have not been sent),
`operator`, `line`, `journey_ref`, `call_date`, `stop_place`, `stop_order`, `updated_at`.

Two bounds, and they answer different questions:

- **At most your daily cap's worth of subjects are enumerated** (4 unless your client's cap is
  higher, never fewer than 4), deliberately: a subject past the cap is one it has already suppressed
  today, so listing it would be reporting what cannot be told to anybody. The **counts are over
  everything read**, so nothing is hidden, only unenumerated.
- **At most 500 subject documents are read per request.** Past that, `truncated: true` and the counts
  are lower bounds. On a list page the flag is set on **every** row when that page's single query was
  bounded, and it fires at 500 live subjects **across the whole client**, not per subscription. Ask
  about one watch individually to scope the read to it.

`truncated: true` also covers a failed read. Beside it, `n_active: 0` means *we could not establish
this* — never all-clear.

Ordering is `confirmed` before `predicted`, then most recently changed, then `alert_id`: a declared
cancellation is never displaced by a freshly-changed forecast, and the order cannot flip between two
requests about unchanged data.

---

## The journey-keyed read

`GET /journey-alerts` answers "what would Smarte reisevarsler be warning about on this
trip right now?" for a definition **nobody registered**, with **no credential**. An example is showing
information about a user's favourite routes: one read per saved route when a user opens the app. The selection is
the notification pass's own — the same trains, the same per-operator bar, the same collapse of
several situations about one train into one entry — and every entry's `payload` is built by the same
assembly the webhook event goes through, so a receiver that renders an event renders this.

### Parameters

| parameter | required | rule | default |
|---|---|---|---|
| `from_stop` | yes | `^NSR:StopPlace:[0-9]+$`, canonicalised as `/varsel` canonicalises a submitted ref | — |
| `to_stop` | yes | same, and a different physical place after canonicalisation | — |
| `begin` | with `end` | `HH:MM`, Europe/Oslo | `00:00` |
| `end` | with `begin` | `HH:MM`, different from `begin`. Before `begin` is a period over midnight (below) | `23:59` |
| `days` | no | **repeated** parameter, `days=0&days=1`, integers 0–6, 0 = Monday. A comma-separated list is a 422 | today's and tomorrow's Oslo weekday |
| `wait` | no | 0–20 seconds to wait for the wording and the alternative | 20 |
| `limit` | no | 1–20 entries | 10 |
| `ET-Client-Name` (header) | no, but send it | `<company>-<application>`, lowercase, no spaces — the header Entur asks of every API consumer. The gateway keys its quota on it (without it you share a small per-IP bucket), and we record it on the read's log record so we can reach you about your traffic; a value outside `[A-Za-z0-9._-]{1,64}` is recorded as `invalid`. It never changes the answer or the app's own limits | — |

`begin`/`end` come together or not at all; no period is the whole day. No `days` is today and
tomorrow, which is every window the prediction cache can carry — a read at 22:00 with no period
lists a 00:30 departure with `departs_tomorrow: true`.

#### A window over midnight

**A period over midnight is one read, one subscription and one `/varsel` journey** (since
2026-09-29, KIX-22). `begin=22:00&end=01:00` is 22:00 until 01:00 the next morning, and belongs to
the weekday it **begins** on: `days=4` is Friday night into Saturday. If you are merging two halves
into one, keep the evening half's weekdays — the after-midnight half's are one day late, and would
return the following night with no error. With no `days` a read also asks about yesterday's
weekday, so at 00:30 the period that began at 22:00 is still in the answer. `summary` covers both
halves, counting tomorrow's trains apart («… i dag og 1 i morgen»). Trains after midnight are
scored once the prediction cache carries them, as they were when the two halves were asked apart.
A subscription registered as two halves keeps working unchanged. One side effect for a
subscription: the per-registration daily cap on alert pushes is per Oslo day, so it starts afresh
at midnight inside the window.

**Send the stop refs your traveller picked, parent or not** (since 2026-09-23). A parent
(multimodal) StopPlace — what Entur's search returns for a station, `NSR:StopPlace:59872` for
Oslo S — stands for every stop under it, whatever its name: Oslo S is 337 and «Oslo S Trelastgata»
(2), Nationaltheatret is the rail station and every Ruter stop beside it. A child ref still
means only itself and its same-named twins. The echoed `journey` keeps the ref you sent. Before this
a parent matched nothing and read `in_timetable_today: false`. The same holds for `journey-status`
and for a subscription's `from_stop`/`to_stop`.

### The answer

```json
{
  "as_of": "2026-09-10T05:12:04+00:00",
  "refreshed_at": "2026-09-10T05:09:31+00:00",
  "complete": true,
  "n_alerts": 1,
  "truncated": false,
  "journey": {"from_stop": "NSR:StopPlace:337", "to_stop": "NSR:StopPlace:59872",
              "begin": "06:30", "end": "09:00", "days": [2, 3]},
  "windows": [{"start": "2026-09-10T04:30:00+00:00", "end": "2026-09-10T07:00:00+00:00"},
              {"start": "2026-09-11T04:30:00+00:00", "end": "2026-09-11T07:00:00+00:00"}],
  "coverage": {"operators": ["ATB", "FIN", "GOA", "KOL", "MOR", "NOR", "RUT", "SJN", "TRO", "VYG"],
               "from_stop_in_timetable_today": true, "to_stop_in_timetable_today": true,
               "transfers": "none"},
  "summary": "Tog L1 Lillestrøm 07:45 er innstilt",
  "summary_en": "Train L1 Lillestrøm 07:45 is cancelled",
  "summary_nn": "Tog L1 Lillestrøm 07:45 er innstilt",
  "alerts": [
    {
      "severity": 1,
      "phase": "confirmed",
      "train": {"operator": "VYG", "line": "VYG:Line:L1", "journey_ref": "VYG:ServiceJourney:L1-2143-20260910",
                "call_date": "2026-09-10", "stop_place": "NSR:StopPlace:337", "stop_order": 4,
                "destination": "Lillestrøm", "mode": "rail"},
      "aimed_departure_time": "2026-09-10T05:45:00+00:00",
      "expected_departure_time": "2026-09-10T05:45:00+00:00",
      "situations": ["KIX:ETCancellation:VYG:ServiceJourney:L1-2143-20260910"],
      "payload": {
        "notification": {"title": "Tog L1 Lillestrøm 07:45 er innstilt",
                         "body": "Oslo S → Lillestrøm\nToget er innstilt. Neste tog L1 Lillestrøm går 07:55 og er fremme 08:16.",
                         "action": null},
        "call": {"stop_place": "NSR:StopPlace:337", "stop_order": 4,
                 "aimed_departure_time": "2026-09-10T05:45:00+00:00", "departs_tomorrow": false},
        "probabilities": {"impact": 1.0, "cancellation": 1.0, "delay_ge10": null, "alert_threshold": 0.85},
        "delay": null,
        "arrival": {"stop_place": "NSR:StopPlace:59872", "stop_order": 9, "aimed_arrival_time": "2026-09-10T06:06:00+00:00",
                    "cancelled": true, "cancellation": 1.0, "delay_ge10": null, "delay": null},
        "effect": "cancelled",
        "destination": "Lillestrøm",
        "mode": "rail",
        "situations": [{"situation_number": "KIX:ETCancellation:VYG:ServiceJourney:L1-2143-20260910",
                        "summary": "Innstilt", "description": null, "has_situation": false}],
        "situations_text": null,
        "situations_text_en": null,
        "situations_text_nn": null,
        "alternative_journey": {"...": "the best remaining way there, see the event's payload"},
        "summary": "Tog L1 Lillestrøm 07:45 er innstilt",
        "summary_en": "Train L1 Lillestrøm 07:45 is cancelled",
        "summary_nn": "Tog L1 Lillestrøm 07:45 er innstilt"
      },
      "wording": {"source": "llm", "status": "ok"},
      "alternative": {"status": "offered"}
    }
  ]
}
```

The values above are illustrative; `payload` is documented under [the event](#payload) and is the
same object, so it is not restated here. What the envelope around it means:

- **`alerts` is soonest expected departure first**, at most `limit` entries; `n_alerts` is the
  total before the cut and `truncated` says whether one was made — the soonest trains are kept.
  **`severity` is a 1-based rank in worst-first order** (the pass's own order: severity, then
  situation number) over every train that survived, assigned before the cut, so a client can re-sort
  worst first and a truncated answer may lack some ranks. Soonest-first is the list order because a
  panel opened on the platform needs the next train first, and on a line suspension where every
  cancellation ties, worst-first would cut a commuter's next train.
- **`summary` is one sentence over every alert-worthy train** — `n_alerts` of them, not only the
  listed ones, so a truncated answer reads the same as a full one — for a favourites row that is
  skimmed rather than read. When every train's `payload.situations` carry the same operator-written
  summary (`has_situation` true; a synthetic `KIX:` summary is never quoted as a cause, nor is
  per-train advice such as «Ta neste tog» or a bare status such as «Forsinket») it leads:
  «Signalfeil ved Asker: 4 tog er innstilt og 2 kan bli forsinket». Otherwise the worst train is
  named as its own `payload.notification.title` names it and the rest are counted per outcome:
  «Tog L1 07:18 er innstilt, 2 til kan bli forsinket» — unless another train shares the worst
  outcome, when the counts stand alone: «4 tog er innstilt, 1 kan bli innstilt og 3 kan bli
  forsinket». A single train is its title alone. A confirmed
  and a forecast train never share a verb, and tomorrow's trains are counted apart, with «i dag» said exactly when
  «i morgen» is («14 tog er innstilt i dag og 2 i morgen»). It is built from the figures, so it is final at `wait=0` and never waits for wording.
  `null` when there is nothing to say — which is never all-clear, for the same reason `n_alerts` of
  zero is not (see `coverage` below). Every entry's `payload` carries the same sentence, and so does
  every webhook event and the journey-status read (since 2026-10-05, KIX-26).
- **`summary_en` is `summary` in English** (since 2026-10-05, KIX-26): the same sentence in the
  same shape, «Train L1 07:18 is cancelled, 2 more may be delayed», «4 trains are cancelled, 1 may be
  cancelled and 3 may be delayed», «14 trains are cancelled today and 2 tomorrow». The cause leads
  only when the operator published it in English too (its situation's `summary_en`); otherwise the
  English line names the trains without it, so the two can differ there and only there. `null`
  exactly when `summary` is.
- **`summary_nn` is `summary` in nynorsk** (since 2026-10-19), built the same way: «Tog L1 07:18 er
  innstilt, 2 til kan bli forseinka», «4 tog er innstilte, 1 kan bli innstilt og 3 kan bli
  forseinka». Nynorsk names a train as bokmål does, so a single train's line differs from
  `summary` only in its verb and in «i morgon». The cause leads only once its situation's
  `summary_nn` has been translated; until then the line names the trains without it, as
  `summary_en` does. `null` exactly when `summary` is.
- **`phase` is `predicted` or `confirmed`** and there is no `withdrawn` entry: a train no longer over
  the gate, or whose expected departure has passed, is simply absent. `confirmed` also covers a Vy
  train missing from today's timetable altogether — it runs on this weekday, is not in today's plan,
  and no cancellation has been published — under the situation `KIX:PlanRemoved:<journey_ref>`. This
  read lists such trains; the webhook channel never mints an event for one.
- **`train`** is the event's own six identity fields; an entry and an event about one train join on
  them without translation. Beside them, `destination` is where the train terminates, the same value
  `payload.notification.title` names it with («Tog R14 Drammen 14:59»), and `null` when we do not
  know it — today every train but Vy's, and every bus. `mode` is the line's transport mode, the
  same value as `payload.mode` (see [the event](#the-event)); filter on it to keep a bus favourite's
  entries to buses. Neither is part of the identity.
  `expected_departure_time` is the aimed time plus the typical delay
  predicted for it — the figure that decides whether the train can still be caught, and the one the
  list is ordered on; equal to the aimed time for a declared cancellation.
- **A departure with a change is one entry, under its first leg** (where the deployment evaluates
  them). `train`, `aimed_departure_time` and `expected_departure_time` are the first leg's boarding
  call, so its `operator` and `mode` can be a bus's when a later leg is the Vy or SJ Norge train. `payload.trip` carries the whole trip — the legs, the changes, the expected arrival and what
  breaks it — and `payload.arrival` is null, since no one vehicle reaches the destination. See
  [the payload](#payload).
- **`journey` and `windows` are what the answer is about** — the canonical refs, the defaults filled
  in, and the boarding windows as UTC instants (today's remaining one and tomorrow's, on the
  definition's weekdays). **Key your cache on `journey` plus `refreshed_at`**, never on the query
  string you sent: two spellings of one place are one answer.
- **`refreshed_at`** is when the prediction cache the figures come from was loaded. It rebuilds only
  when upstream real-time ingestion moves, so a quiet feed leaves a *correct* cache old; the age is
  served rather than refused, and you judge.

### `coverage`, and what an empty list means

`coverage.operators` is the set of operator codespaces the service scores at all — Vy and SJ Norge
rail and the trained bus operators. The two `*_in_timetable_today` flags say whether each canonical
stop appears in today's planned timetable, checked over every ref of the physical place; they **fail
open** (an unloaded timetable reads `true`), because "we do not know" must never render as "not
served".

`coverage.transfers` (since 2026-10-28) says whether the answer judged the departures with a change
— trips where the traveller changes vehicles on the way, watched when one of their legs is a Vy or
SJ Norge train. It is always present:

| value | means |
|---|---|
| `evaluated` | the service holds the timetable's trips with a change for the period ahead, and the watched ones were judged like the direct trains |
| `none` | that timetable has no trip with a change in the period: the direct trains are the whole answer |
| `not_evaluated` | none was judged: the timetable for the period is not held yet, its trips with a change ride no train the service scores, the period reaches past what a read fetches (below), or the deployment does not evaluate trips with a change at all — `TRIP_PLANS_ENABLED` off, as in tst and prd today, where every answer says this |

**A read fetches the timetable it lacks, for the next three hours only** — and an hour past them,
so the reads in the hour after it are served from the same fetch. The service holds the timetable
for every registered definition's windows. For a definition nobody registered, the first read that
misses starts a background fetch on a Journey Planner allowance of its own, into an
in-process cache that is never stored or refreshed — per replica, so a read served by another one
can miss once more. Until the fetch lands the answer is `not_evaluated` with `complete: false`
(`no-store`); the read after it lists the trips with a change. A period reaching more than three
hours ahead, such as the whole-day default, reads `not_evaluated` for as long as its later hours are
not held, and `complete` stays `true`: no later read fetches those hours either, so `false` would
promise an answer that is not coming. It lifts as the hours come within reach, or sooner when a
registered journey on the same stops covers them.

There is deliberately **no servability caveat** on this read: the question costs a BigQuery query per
anonymous pair and writes both refs into a log line, neither of which belongs on a public
unauthenticated path. The `coverage` block is what you render an unknown favourite from — **render a
favourite whose stop reads `false` as unverified, not as calm.**

And read an empty `alerts` for what it is: **no alert-worthy train among the trains the service
scores** — direct trips by the operators in `coverage.operators`, and trips with a change only where
`coverage.transfers` says `evaluated` — and never all-clear. Render `not_evaluated` as unverified,
like a stop that reads `false`: a pair served only with a change may be disrupted with nothing
listed. Nothing here says anything about any other operator; and nothing here is evidence about
alert quality, because a definition nobody registered produces no decision row and is **unscored,
deliberately** (the fifth KTD12 limitation in the operations document).

### The statuses, and which are final

Each entry carries `wording {source, status}` and `alternative {status}`:

| | terminal (a wording is held for the prediction cycle it was written in — see below; an alternative outcome for the Journey Planner cache's 10 min) | transient (expire after ~60 s and are retried on a later read) |
|---|---|---|
| `wording.status` | `ok` (source `llm`), `rejected`, `ungrounded` (the model answered and the answer was unusable for this input — re-asking would learn nothing), `disabled` (this deployment does not deliver the model's prose on this channel, or no backend may be asked — always so for a train missing from today's timetable, `KIX:PlanRemoved:`, whose text is the template), `not_worded` (past the four-per-read wording cap in this read's soonest-first order, where a `KIX:PlanRemoved:` train takes no place; re-evaluated on every read as the trains ahead depart, never cached — terminal for this read only) | `pending`, `capped` (the enrichment queue was full), `rate_limited` (the read's wording allowance), `error` |
| `alternative.status` | `offered`, `suppressed` (the selection kept the traveller on their own train), `none_found`, `not_worth_lookup` (none was issued), `not_looked_up` (past the per-read lookup cap) | `pending`, `capped`, `unanswered` (the Journey Planner did not reply: throttled, an outage, its cooldown) |

**The prose and the figures in an entry are from the same scoring.** `notification.title` and
`notification.body` quote the chance of cancellation and the delay interval, and `probabilities`,
`delay`, `effect` and `phase` publish the same figures as numbers — so the two must agree, and since
2026-09-22 they agree by construction: a wording is cached against the prediction snapshot it was
written from, and a rescoring retires it rather than outliving it. Before that a wording was held
for the situation's life, up to 12 h, and a caller could read «89 % sjanse for innstilling» beside
`probabilities.cancellation: 0.1737` after the forecast had moved from cancellation to delay.
**Render the numbers from the payload, not by parsing the prose** — that is what the fields are for
— but the two will not contradict each other.

`wording.source` is `llm` or `deterministic` and nothing else. **The template is the floor: render
it.** A `deterministic` entry is a complete, correct notification in Norwegian — it is what `/varsel`
sends whenever the model cannot be asked — and every non-`ok` status above is the reason the model's
text is not there instead.

### The wait budget and `complete`

The read is two halves. The **figures** — which trains, which numbers — are served at once from the
service's in-process cache. The **wording and the alternative journey** are fetched on request, in
the background, under the read's own allowances; the request waits up to `wait` seconds for them and
answers with whatever is ready. What is not ready is served as the template and no alternative, with
the statuses above saying why. **The work continues after the request returns**, so the next read of
the same definition finds it.

`complete` is `true` only when every *listed* entry's two statuses are terminal and no timetable of
trips with a change for the next three hours is still being fetched (see
[`coverage`](#coverage-and-what-an-empty-list-means)), and it decides the caching header:

| `complete` | `Cache-Control` |
|---|---|
| `true` | `public, max-age=60` — safe for an intermediary and for your BFF to hold for a minute |
| `false` | `no-store` — the incomplete entries change on the next read |

A warm read within one prediction cycle runs no matcher, no model call and no Journey Planner call.
A cold definition with one alert-worthy train typically completes within one `wait` (a few seconds:
one match with lookups, then the wording), and about three seconds more per further train up to the
four-per-read wording cap.

### Byte-identity with the event, and its exact boundary

When the five fields you pass are **verbatim a registration's** — a browser's or a webhook
subscription's — and the notification pass has already worded that train, the entry serves the
pass's own wording and `payload.notification` is **byte-identical to the event's**, with no pull
wording spent. The boundary is worth stating precisely, because it is narrower than "the same as the
event":

- it is **pair-keyed** (since 2026-09-12; it was exact-key before): the wording cache is keyed on
  the canonical stop PAIR and the train, so a favourite on a corridor the pass has worded is served
  that wording even when `begin`, `end` or `days` differ from any registration's. What still splits
  an entry is the train, the situation, whether it is cancelled, whether it is tomorrow, the
  alternative's identity and the prompt version;
- it is **the notification only**: the figures are live where the event's were its mint-time
  snapshot (a revision is minted only on a lifecycle transition, so the event's numbers may be a
  cycle old), and the alternative can differ in one case the operating contract publishes;
- the situations' **machine-translated English and nynorsk** can differ too: the read assembles them per request,
  so it carries a translation that landed after the event was minted (see [the payload](#payload));
- it is **one channel's**: identity is with the webhook event, and the browser push can differ while
  the two prose switches disagree (see the operations document);
- everywhere else the wording is **the read's own draw from a non-deterministic model**, or the
  template — so two definitions on one pair, or two reads across a re-wording, can carry different
  prose about one train, and that is sampling, not a change in the forecast.

The entry says whether its text is the model's (`wording.source`); it **never says whether the
definition is registered**.

### Three accepted exposures, published rather than closed

1. **The completeness and latency of a first read reveal whether a registration on the same stop
   PAIR exists and is alert-worthy right now** — a registered pair answers complete at once where a
   cold one waits. This WIDENED on 2026-09-12: the wording cache moved from the five fields to the
   canonical pair and the train, so the signal no longer requires a favourite matching a
   registration minute for minute, only one on the same corridor. The mitigation is unchanged and
   still holds at this grain: no status ever says so, and a pair with a period is not a person.
   Where trips with a change are evaluated (since 2026-10-28), a first read's `coverage.transfers`
   and `complete` carry a sharper form of the signal, and they are statuses, so the mitigation above
   does not cover them: a registered pair's plan is already held for the hours its registrations
   cover, so the read answers `evaluated` (or `none`) and complete at once, while an unregistered
   pair, or hours no registration covers, read `not_evaluated` with `complete: false` until the
   read's own fetch lands. A caller probing narrow windows can therefore learn which hours of a
   pair someone registered. Accepted by the owner on 2026-10-28 while trips with a change are
   evaluated in dev only; revisit before they are turned on in production. The fix, if wanted, is to
   judge a public read only from plans fetched for public reads, at one extra plan fetch per pair,
   date and pod.
2. **The global ceiling and the allowances are shared by every anonymous caller**, the app's BFF
   included, with no reserved slice — one source at the ceiling holds every caller at 429; one at
   the daily wording allowance holds every caller template-only for the trailing day. Treat both as
   ordinary states.
3. **The definition rides in a query string.** The service redacts it from its own access log and no
   record it writes carries a ref, a name, a departure time or any prose — but any log outside the
   process (an ingress, a proxy, your own client) may keep the request line, and that is yours to
   govern.

### BFF guidance

- **Serve favourite routes only.** A favourite departure and a favourite stop place carry no
  destination and have nothing to be keyed on here.
- **Collapse identical canonical definitions before calling.** Two users with the same route and
  period are one read; the per-pair ceiling is 30 a minute and period churn on one pair does not buy
  a fresh bucket.
- **Key your cache on the echoed `journey` plus `refreshed_at`**, not on what you sent.
- **From the panel, send `wait=0`** and read again about five seconds later if `complete` was false;
  render the template meanwhile. A patient tool sends the default `wait` and takes the complete
  answer in one request.
- **Render the template on `complete: false`** — it is a real notification, not a placeholder — and
  never a spinner in its place.
- **Render an uncovered or unknown favourite as unverified**, from `coverage`, never as calm; and
  never render an empty list as all-clear.
- **Treat 429, 503 `predictions_not_loaded` and a `rate_limited` status as ordinary states** and
  serve your cached answer. They are the read's bounds binding, not a fault to alarm on.
- **Whether an entry's wording is the model's follows a deployment switch**
  (`NOTIFICATION_WEBHOOK_LLM_ENABLED`, the webhook event's own; on in dev and prd), so
  in an environment where it is off every entry reads `disabled` with the template — correct, and
  complete.

## The journey-status read

`GET /journey-status` answers "how does today look on this trip, all of it?":
every Vy and SJ Norge train in today's window that boards at the origin and lets the traveller off
at the destination, in departure order, the ones that already ran included — and, where the
deployment evaluates trips with a change, every departure with a change the service judges, under
its first leg (below). It is the body behind the
«I dag» strip on `/varsel`, and it takes the same five parameters as `journey-alerts` without `wait`
and `limit`, and the same `ET-Client-Name` header. Validation, canonicalization, the 422 shapes and the echoed `journey` are that read's.
Only today is answered: a today not in `days` is an empty `trains` with `reason: not_a_travel_day`.
A window over midnight is answered as the night it is: from `begin` until `end` the next morning,
and until that end it stays the answer — at 00:30 it is the window that began at 22:00, with `date`
the day it began. Past midnight, once the plan is rebuilt, that night's trains that arrived before
midnight drop out; the ones still running or to come stay.

Each train carries a `state` and a `level`:

| `state` | means | draw it |
|---|---|---|
| `confirmed` | the alighting call is recorded, or the train is declared cancelled and its aimed departure has passed | filled |
| `predicted` | the model has a figure, or a cancellation is announced but not yet due | a ring |
| `unknown` | nothing can be said, including a train no operator message names more than two hours out | a grey ring |

`level` is `red` for cancelled, 10 min or more late, or a forecast over the same bar a notification
fires at, applied to the same pairing of a train's two calls. It is `yellow` for 5–9 min, `green`
below that, and `grey` exactly when nothing can be said. A trip counts as cancelled when either its
boarding or its alighting call is, and notifications treat it the same way: a train that leaves
but never reaches the destination is a confirmed cancellation of the trip. A forecast scored at
only one end of the trip is graded yellow or green at most, with `impact_probability` null,
because no notification can fire on it. `now` is the server's
instant: draw the «now» marker against it, not against the device clock.

**A train taken out of the plan** is listed too: a Vy train that runs on this weekday but is missing
from today's timetable, with no cancellation published, carries `removed_from_plan: true` and is
`cancelled` and `red` like any cancellation, ring before its time and filled after. Say «tatt ut av
rutetabellen» for it rather than «innstilt»: the operator's own channels show no cancellation.
`bus_for_train` is true when Vy has set up a replacement bus for it, and since 2026-11-30 also on a
train Vy has cancelled in its real-time data and set up a bus for («innstilt, buss for tog»). Each train's `mode` is its
line's transport mode, as on journey-alerts: `rail` for every direct train this read lists today.

**A departure with a change** (since 2026-10-28) is one row with `trip` set, under its first leg:
`departure_time`, `operator`, `line`, `jkey` and `mode` are the first leg's boarding call — a bus's,
when a later leg is the Vy or SJ Norge train — while `arrival_time` is the planned arrival at the
destination, and `delay_min` and `delay_p50_min` are at the destination. `trip` is the webhook
event's `payload.trip` (see [the payload](#payload)), so the two render alike. The row is graded end
to end on the verdict a notification fires on: `red` for a forecast exactly where an alert would go,
a broken change that another continuation of the same first train covers within 10 minutes graded
on that continuation's arrival, and `grey` while a leg nothing can judge could change the answer.
`state` follows the table above on the last leg, and a change observed missed is `confirmed` at
once. A bus leg has no recorded calls, so a change missed after one stays `predicted` or `unknown`.
The rows are the departures a notification may be about: one no faster than waiting for the next
direct train is not listed. Every other row carries `trip: null`, and so does every row where trips
with a change are not evaluated.

**Each train's `destination`** is where it terminates (`"Drammen"`), the same value a notification
title and the journey-alerts read name the train with; name it `R14 Drammen 14:59`. It is `null`
when the day's timetable does not say.

**`summary`, `summary_en` and `summary_nn`** (since 2026-10-05, KIX-26; nynorsk since 2026-10-19)
are journey-alerts' sentence for the same definition, from the same figures, so a favourites row can
be drawn from this read alone. They are
over the alert-worthy trains and not over `trains`, so they can count tomorrow's trains, which this
read does not list. All three are `null` when there is nothing to say, and also when the predictions are
not loaded or the matcher failed: those cost the sentence, never the strip, which is still served.

**How old each fact can be** is in `as_of`. The day's timetable (which trains exist, and a
cancellation) is rebuilt hourly. The recorded calls are rebuilt every fifteen minutes; until they
are loaded, the timetable's own recorded calls stand in. The forecasts are rebuilt every prediction
cycle. The answer is `Cache-Control: public, max-age=60`, except while a timetable of trips with a
change is being fetched for it (`coverage.transfers`, below), when it is `no-store`.

**Limits.** The read spends the same global and per-pair buckets as `journey-alerts`, not buckets
of its own. A BFF reading both routes for one favourite therefore spends the per-pair thirty a
minute twice as fast. When the process has no timetable in memory (a first deploy, or one whose last
timetable is more than an hour old) the read answers `503 plan_not_loaded` with `Retry-After` until
the first poller cycle, never an empty list. A grading failure
is `503 status_failed`, also retryable.

**Coverage.** `operators` and `coverage.operators` are `["VYG", "SJN"]`: the timetable behind this
read is Vy and SJ Norge rail only, so every direct row is theirs, and a departure with a change is
listed when one of its legs is. A row's own `operator` can therefore be a bus's, or Go-Ahead's, when
it is a trip's first leg. Any other Go-Ahead or bus departure — direct, or with a change that rides
no Vy or SJ Norge train — is outside the answer: render it as that, never as calm.
`coverage.transfers` is journey-alerts' field, said over this read's one window by the same rule
and fetched the same way (see [`coverage`](#coverage-and-what-an-empty-list-means)): until it is
`evaluated` or `none`, the trips with a change are missing from `trains` rather than calm. An SJ
Norge train's recorded calls come from the hourly timetable rather than the 15-minute actuals, so
for up to about an hour after it has arrived it can still read `predicted` or `unknown`. Nothing
here is scored on `/historikk`, and nothing here notifies anybody.

---

## The event

**Samples**: `samples/notification-webhooks/` holds a real `journey.alert.created` event as the exact
bytes that were signed and sent, and a `POST /test-events` request captured verbatim at a receiver
with its three signing headers — both from dev on 2026-09-10. Both, and the journey-alerts samples
under `samples/notification-pull/`, predate the situations' English (2026-09-24), so their
`payload.situations` entries lack `summary_en`, `description_en` and `en_machine_translated`, and
all of them predate `payload.destination` (2026-09-25), `payload.mode` (2026-09-29) and
`payload.summary`/`summary_en` (2026-10-05) and every nynorsk field (2026-10-19); they are signed
captures and are kept as sent. `contracts/notifications/v1/test-event-sample.json` has
the current shape.

`contracts/notifications/v1/event.schema.json` is the authority. `additionalProperties: false` **on
the envelope**; the nested objects under `payload` are deliberately open.

### Envelope

| field | type | required | notes |
|---|---|---|---|
| `schema_version` | `"1"` | yes | refuse an unknown version rather than mis-parse it |
| `event_id` | string | yes | immutable, deterministic over `(alert_id, revision)`. **Not a capability**: never a lookup key or a bearer credential |
| `type` | enum | yes | `journey.alert.created`, `journey.alert.updated`, `journey.alert.withdrawn` |
| `phase` | enum | yes | `predicted`, `confirmed`, `withdrawn` |
| `alert_id` | string | yes | the per-train subject key — grain **(subscription, train)** |
| `revision` | int ≥ 1 | yes | strictly increasing per `alert_id` |
| `occurred_at` | date-time | yes | when we decided this revision, UTC |
| `valid_until` | date-time | yes | see [Delivery semantics](#delivery-semantics) |
| `subscription_id` | string | yes | the **namespaced** form, `<client_id>~<your reference>` |
| `subscription_version` | int ≥ 1 | yes | the version this event was authorised by |
| `external_ref` | string | no | your opaque reference, echoed unchanged |
| `test` | boolean | yes | inside the signed body, not a header |
| `operator` | string | yes | codespace, e.g. `VYG` |
| `line` | string | yes | |
| `journey_ref` | string | yes | the dated service journey reference as real-time data carries it. For SJ Norge (`operator` `SJN`) that is Bane NOR's `<train number>:<date>`, e.g. `49:2026-10-15`, not a NeTEx id |
| `call_date` | date | yes | |
| `stop_place` | string | yes | the **boarding** stop place |
| `stop_order` | int ≥ 0 | yes | |
| `situations` | array of string | no | contributing SIRI-SX situation numbers |
| `payload` | object | yes | facts plus the Norwegian prose |

**On a departure with a change the train fields are the first leg's** (since 2026-10-28):
`operator`, `line`, `journey_ref`, `stop_place` and `stop_order` name its boarding call, so the
grain below is `(subscription, first train)`. `stop_place` is as the Journey Planner names it, which
can be a child of the parent stop your subscription names, and `stop_order` is the Journey Planner's
position in the pattern plus one, which is the real-time feed's for Vy.

**`alert_id`'s grain is `(subscription, train)` and not the train alone**, and this matters to your
suppression: a per-train key would make "drop a revision not strictly newer" suppress the *second*
commuter's notification about the same cancelled train. The train's own fields ride along for display
and for your joins; they are not the identity.

**A revision is minted only on a lifecycle transition** — none → phase, `predicted` → `confirmed`,
`withdrawn` → `{predicted, confirmed}`. A changed probability, delay figure or wording mints **nothing,
at any size**. There is no materiality threshold to tune, because minting on any changed figure would
turn every poller cycle into a fresh revision and a second notification about the same train.
`confirmed` → `predicted` mints nothing either — enforced a layer before you, so such an event should
not exist.

`withdrawn` means **the forecast changed, not that normal service is guaranteed**, and the wording is
deterministic rather than written by a model, because there is nothing to retract *with*: a retraction
led by "91 % sjanse for innstilling" would say the opposite of what it means. The title is the train
label (or, where no departure is named, the route) followed by «varselet er trukket tilbake», and the
body is the route on its own line then «Vi varsler ikke lenger om denne avgangen. Det betyr ikke at
den er garantert i rute.» — the second sentence being the one a traveller could most easily read as an
all-clear, so it is stated rather than left out.

A `situations` entry with a `KIX:` prefix means **no operator message is behind this alert**:
`KIX:ETCancellation:` is a cancellation the real-time feed declared with no SIRI-SX message naming it,
`KIX:NoSituation:` is a disruption scored from real-time data alone, and
`KIX:Trip:<operator>:<journey>:<date>` (since 2026-10-28) is a leg of a departure with a change that
the Journey Planner's real-time data shows cancelled or missed, on a leg the service does not score.
There is nothing to fetch for any of them. (`KIX:PlanRemoved:`, a Vy train missing from today's
timetable, is never the subject of an event; the journey-alerts read lists it.)

### Payload

`payload.notification` is required and carries `title`, `body` and `action` (`object|null`). **They
are ready to display** — R7's "normal receipt needs no second request to us" is a property of what
this carries. The prose is the same text `/varsel` would have pushed for the same journey, written by
the same assembly, and it is deliberately brand-independent.

Beside it: `call` (`stop_place`, `stop_order`, `aimed_departure_time`, `departs_tomorrow`),
`probabilities` (`impact`, `cancellation`, `delay_ge10`, and `alert_threshold` — the bar this alert
actually cleared, carried so the reason is visible rather than inferred). **`alert_threshold` varies
along two axes, not one.** It is per operator *and* per population: a train **no SIRI-SX message
named** is scored from real-time data alone and is cut at a higher bar than a published disruption —
0.85 against 0.65 for VYG, a difference of 0.20 — because without a message the only signal is the
last hour of observation and the probability decays with the ask horizon far faster. Read the value
off the event; do not assume the published per-operator cut. A `situations` entry whose
`has_situation` is `false` is how you can tell which population an alert came from. Then `delay`
(`{typical_min, worst_case_min}` or `null`), `effect`, `destination`, `mode`, `situations` (objects:
`situation_number`, `summary`, `description`, `summary_en`, `description_en`,
`en_machine_translated`, `summary_nn`, `description_nn`, `nn_machine_translated`, `has_situation`,
`report_type`), `situations_text`, `situations_text_en` and `situations_text_nn` (`string|null`),
`alternative_journey` (`object|null`), `arrival`, `summary`, `summary_en` and `summary_nn`, and on a
departure with a change `trip`.

**`situations_text`** (since 2026-10-18) is the `situations` as one Norwegian text, for showing
in place of every `description` stacked. Half of all alerted Vy trains carry two or more operator
messages, and they repeat each other. The text is the operator's own sentences, never rewritten,
only left out or reordered:

- a forecast Vy has superseded is left out: «Forsinkelse forventes» once «Forsinket» is published
  for the same train;
- a sentence an earlier message already said is left out, which is usually the cause («Dette
  skyldes …»);
- «Ta neste tog …» and «Ta andre tog fra …» are left out whenever the train has another
  message (since 2026-10-27), and kept when they are all the operator said. They are still in
  `situations`.

Only exact repeats go: «Lysaker–Stabekk er stengt» and «Lysaker–Oslo S er stengt» are both
kept. It is built from the situations whose `has_situation` is true, so it is
`null` when there are none, as on the test event. **`situations_text_en`** is the same text in
English, from the same messages. It is `null` until every one of them has its English, so the
line never mixes languages. Present it as a translation when any of those situations has
`en_machine_translated` true. **`situations_text_nn`** (since 2026-10-19) is the same in nynorsk,
by the same rule; every operator message's nynorsk is a machine translation, so present it as one.
Each is absent from an event minted before the field existed.

**`arrival`** (since 2026-10-18) is the same vehicle journey at your subscription's destination stop:
`stop_place`, `stop_order`, `aimed_arrival_time`, `cancelled`, `cancellation`, `delay_ge10` and
`delay` (`{typical_min, worst_case_min}` or `null`). **Everything in `probabilities` and `delay` is
the BOARDING call's**, and a vehicle can leave on time and still never reach your destination. On
2026-10-12 an R14 left Oslo S 36 minutes late with every call from Lysaker to Asker cancelled; a
client rendering `probabilities.cancellation` showed «Sannsynlighet for innstilling: 10 %» to a
traveller going to Asker. It applies to every mode (bus, tram, ferry), not only rail. **Since
2026-10-19 a destination call the feed has declared cancelled makes the event a confirmed
cancellation**: `phase: confirmed`, `effect: "cancelled"`, `probabilities` at 1.0 and the delay
figures null, exactly as for a cancelled boarding call, and it is sent even when the departure
itself looked fine. `call` and `arrival` tell the two cases apart: `arrival.cancelled: true` with
the boarding call running means the vehicle leaves but never gets there. Only a declared
cancellation does this; `arrival.cancellation` as a forecast moves nothing. `null` when the
destination call could not be resolved, and absent from an event minted before the field existed.

**`trip`** (since 2026-10-28, where the deployment evaluates trips with a change) is present only on
a departure with a change — the traveller changes vehicles on the way — and **absent** on a direct
train, so a receiver that never reads it is unaffected. The event is still about the first leg's
boarding call: `call`, `probabilities` and `delay` are that call's, can be calm while a later leg is
not, and are null under `predicted` when the service does not score the first leg. `arrival` is
null, because no one vehicle reaches your destination. `trip` carries:

- `legs`, the ridden legs in travel order, each with its line, stops, aimed times, the Journey
  Planner's live times when it has them, `cancelled`, and `data_source` — what the leg was judged
  from: `prediction` (the service's own figures), `jp_realtime` (the Journey Planner's real-time
  data), `none` (nothing, so the departure cannot be judged on that leg), or null where the leg was
  not judged;
- `transfers`, the changes, each with its stop, the walk and the planned slack. Both lists count
  from 0, and transfer `i` sits between legs `i` and `i + 1`;
- `expected_arrival` at your destination, null when nothing in the plan gets the traveller there,
  and `arrives_via`: set only when a change on the planned route breaks and another continuation of
  the same first train, arriving less than 10 minutes after the planned arrival, still holds — the
  stop where that continuation leaves the planned route;
- `problem`, what breaks the planned ride: `kind` (`departure`, `leg_cancelled`, `leg_departure`,
  `missed_connection` or `leg_removed`), `index` (the leg, or the transfer for
  `missed_connection`), and `probability` and `threshold`, the figure the alert was decided on and
  its bar. **Show that figure for a departure with a change, not `probabilities`.** It can come from
  another continuation of the same first train when that one decided the alert.

`phase` `confirmed` on a departure with a change is a declared cancellation of a leg that no other
continuation of the same first train can replace.

**`situations[].report_type`** (since 2026-10-05) is SIRI-SX's `reportType` as the
operator published it: `INCIDENT` for a disruption, `GENERAL` for general information such as
planned work. It is `null` on a `KIX:` situation, which has no operator message behind it, and
absent from an event minted before the field existed. A change to it mints nothing.

**`destination`** (since 2026-09-25) is where the train terminates, as a departure board names it
(`"Drammen"`), and the same value `notification.title` names the train with («Tog R14 Drammen
14:59»). It is `null` when we do not know it, which today is every train but Vy's and every bus, and
absent from an event minted before the field existed. The journey-alerts read carries the same value twice
in each entry, as `train.destination` and in its `payload`.

**`mode`** (since 2026-09-29) is the transport mode of the train's LINE, in the Journey Planner's own
`TransportMode` vocabulary: `rail`, `bus`, `metro`, `tram`, `water`, `coach`, and so on. It is how you
keep a bus favourite's alerts to buses and a train favourite's to trains: the stop pair alone does
not say, and the service scores Vy and Go-Ahead rail beside the bus, T-bane, tram and boat routes of
other operators. We ask the Journey Planner for every line once a day, so a Ruter T-bane is
`metro` and never `bus`. Because it is the line's mode, a replacement bus on a rail line is `rail`.
It is never `null` for a rail line. For any other line it is `null` only when the Journey Planner
could not be reached as we started, until it answers (normally within a minute), and it is absent from an event minted before the field existed. The journey-alerts read carries the same value
as `train.mode`, and `journey-status` as each train's `mode`.

**`summary`, `summary_en` and `summary_nn`** (since 2026-10-05, KIX-26; nynorsk since 2026-10-19)
are the journey definition's one-sentence summary, in Norwegian, English and nynorsk: the same three
the journey-alerts read serves at its top level,
over every alert-worthy train on the definition when the event was minted and not only this one, for
a favourites row. Every event about the definition minted in one cycle carries the same three. It is a
snapshot: a later change to the definition's trains mints nothing, as a changed figure does not, so
read journey-alerts for the current sentence. `null` when there is nothing to say, which is never
all-clear, and absent from an event minted before the field existed.

**Every situation carries its text in English as well as Norwegian** (since 2026-09-24).
`summary` and `description` are the Norwegian, as before; `summary_en` and `description_en` are the
English, from one of three places, and `en_machine_translated` says which:

| Source | `en_machine_translated` | When |
|---|---|---|
| The operator's own English, from the same SIRI-SX message as the Norwegian | `false` | Vy publishes it on every situation, Ruter on nearly every one |
| Our own English, for a `KIX:` situation whose Norwegian we also wrote | `false` | the no-message, cancellation and removed-train rows |
| A machine translation (Gemini, on Vertex AI in the EU) of the Norwegian | `true` | operators that publish no English — in September 2026 GCO, MOR, NOR, FIN and TRO |

Present a machine translation **as** one: it is not the operator's statement, for the same reason a
`has_situation: false` summary is not. A translation is made in the background, so it can land a
poller cycle or two after the situation first appears; until it does, all three English fields are
`null` and you render the Norwegian. A webhook event keeps what it was minted with (a changed text
mints nothing), so an event minted inside that window carries no English, while the
journey-alerts read, which assembles its payload per request, picks it up on the next read.
`VARSEL_LLM_PROVIDER=off` stops the translations along with every other model call; the operator's
English is unaffected.

**And in nynorsk** (since 2026-10-19): `summary_nn`, `description_nn` and `nn_machine_translated`,
the same way, with one difference. No operator publishes nynorsk (none did in the two weeks to
2026-10-19), so the nynorsk is ours for a `KIX:` situation (`nn_machine_translated: false`) and a
machine translation for every other one (`true`). The same background translation writes both
languages, so the nynorsk lands when the English would and is `null` until then. Text an operator
already wrote in nynorsk is kept as written.

**`payload.call` carries an aimed time and never an expected one, and no boarding or alighting
flags — both by design, and the schema now says so.** The real-time estimate for this call is what
the probabilities and the delay figures beside it are *derived from*; restating it here as a second
time would invite a receiver to display a figure the forecast has already superseded. And the two
SIRI boarding/alighting activities gate the **match** upstream — calling at a stop is not the same as
being usable from it, since long-distance runs are routinely sold boarding-only over their local
stretch — so a call you receive is already one the traveller may board and alight at, and repeating
the flags would publish a rule instead of its result. Putting either on the wire would be a schema
**addition**, not a description change.

**`effect` is `"cancelled"`, `"delayed"`, `"missed_connection"` or `null`**, and since 2026-10-28
the schema enumerates them; before that it declared the field with no values. `cancelled` means the
trip is impossible on this departure: the boarding call cancelled, or (since 2026-10-19) the
destination call cancelled while the vehicle still leaves -- `arrival.cancelled` says which -- or,
on a departure with a change, no continuation gets there. `missed_connection` (since 2026-10-28) is
a departure with a change whose planned ride breaks at a change -- a likely missed connection, or a
later leg cancelled while the other continuations are only predicted to fail -- whatever the first
leg's own delay. `delayed` means a departure delay figure was established; `null` means none of
these. A receiver with a closed list of its own must add `missed_connection`; the typed client's
union has it. More values may be added: treat a value you do not know as other, never as an error or
as one of these.

`alternative_journey` is the **best remaining way there**, not necessarily a faster one. Read
`arrives_before_original` rather than assuming a saving; `minutes_saved` is signed.

A `confirmed` event carries probabilities of 1.0 and **null delay figures** — every delay figure meant
"if it runs". The same rule holds inside `arrival`: when `arrival.cancelled` is true, its
`delay_ge10` and `delay` are null. **`delay_ge10` is conditional on the vehicle running** on both
sides, so it is not the overall chance of being 10 minutes late: with `cancellation` 0.10 and
`delay_ge10` 0.96, about 86 % of such departures run 10+ minutes late and 10 % do not run at all.

---

## Signing

Standard Webhooks. Three headers, on every attempt:

```
webhook-id: 3f9c1e...          the delivery id — STABLE across attempts
webhook-timestamp: 1789000000  Unix seconds — FRESH per attempt
webhook-signature: v1,<b64> v1,<b64>
```

The MAC is HMAC-SHA256 over `webhook-id.webhook-timestamp.<raw body>`, base64-encoded. **Verify over
the raw bytes, before parsing.** The `webhook-id` is the delivery id, which equals the `event_id`:
40 lowercase hex characters, no prefix and no structure — treat it as opaque and do not match on a
shape. The body is serialised once and signed unmodified; re-serialising it
signs a different document as soon as anything reorders a key.

- **`webhook-id` is stable, the timestamp and signature are not.** A retry that reused the first
  attempt's timestamp would land outside your five-minute replay window, and a *correct* receiver
  would drop our own retry as an attack.
- **Several `v1,` entries may be present** — one per live signing generation. Accept if **any** of
  them verifies. That is what makes a rotation a cutover rather than a flag day, and revocation is
  removing one generation. The supplied receivers take a `secrets(request)` **callback** returning
  the live generations, not a fixed array, so a rotation needs no redeploy and one receiver can
  serve several destinations.
- **Five minutes is the reference replay tolerance.**
- Each destination's secret is derived as HMAC-SHA256 of a per-environment root over
  `destination_id || generation`, so we store no signing material and one client's leaked
  verification secret forges nothing for another.
- **The verification secret lives in your functions runtime configuration and never in a mobile
  bundle.** A client that holds it can forge an event for any commuter you serve, and a secret in a
  shipped app cannot be rotated.

`contracts/notifications/v1/signing-vectors.json` carries seven vectors and is self-describing.
Its `how_to_consume.typescript_standardwebhooks` gives the **clock-free** check, because the npm
package's `verify()` reads `Date.now()` and cannot accept a fixed timestamp. The `norwegian-body`
vector disagrees about length between the two languages on purpose (utf8 400, utf16 386): **sign over
bytes, never over string length.**

---

## Delivery semantics

**Validity is the earlier of a 60-minute horizon from `occurred_at`, the train's expected departure,
and the subscription's lifetime** — and the three terms are not enforced in the same place, which the
contract states rather than implies:

- the **60-minute horizon** and the **expected departure** are computed at emit and are what
  `valid_until` carries. Expected, not aimed: the aimed time plus the delay we predict for the train,
  which is the same figure that decides whether it can still be caught, so a train running
  25 minutes late is still valid — and still notified — after its aimed time. An expected departure
  less than two minutes ahead of `occurred_at` when the event is minted (already past included) is
  floored to two minutes ahead, so an observation made moments before the train leaves is attempted
  once rather than expiring unsent — `valid_until` is never earlier than `occurred_at` + 2 min;
- the **subscription's lifetime** is enforced at dispatch, on a live read immediately before the
  attempt. So a published `valid_until` can outlive the subscription by up to an hour, while nothing
  is ever *sent* past its expiry. This is strictly tighter than a snapshot taken at emit would be.

Past validity the event is marked **expired, not failed**, and is not retried.

One attempt per pending event per notification pass; the next pass is the retry. Response handling:

| your answer | ours |
|---|---|
| 2xx | success. The daily cap slot is spent here, on success — a dead endpoint must not burn your day's allowance |
| **410 Gone** | terminal for the event, and the **destination is paused until an operator resumes it** |
| 408, 429, 5xx | retryable. `Retry-After` is honoured, capped at the lesser of the header, the time to departure, and 300 s, and persisted so the backoff survives a pass boundary and a restart |
| other 4xx | terminal for that event only; other events and other destinations are unaffected |
| 3xx | terminal. A redirect is a configuration fault the next attempt would hit again, and following one is what host pinning prevents |
| network error, timeout | retryable |

Per attempt: **5 s total, 2 s connect.** A destination whose cold start exceeds that is **never
delivered to at all** — not merely a cycle late: the first failure skips it for the rest of the cycle,
there is one attempt per cycle, the next cycle repeats the cold start, and the events end as
`expired`, which reads like ordinary expiry rather than a stuck destination. `minInstances: 1` on your
receiver is the fix, and measuring that latency before enablement is a required pre-flight check.

**At most your daily cap's worth of alert notifications per subscription per Oslo day** (four by default), spent soonest-departure-first —
`/varsel`'s own cap at `/varsel`'s own grain. A commuter who registers a morning and an evening watch
has an allowance for each; bounding a traveller's total across their watches is yours to add if you
want one. A suppressed alert is recorded and re-offered on the next pass.

Two honest caveats on that cap:

- **The exemption is decided when the revision is minted, not when it is sent.** A `confirmed` minted
  before its `predicted` was ever delivered is **not** exempt — it is the first notification about
  that train and spends a slot.
- **The exemption is generalised beyond "a confirmation"**: *any* replacement of a revision already
  delivered about that train is exempt, which includes a **withdrawal**. The reasoning is that a
  retraction the cap suppressed leaves the traveller holding a warning we have withdrawn — the same
  argument Rushvarsel's friskmelding rests on. It is wider than the requirement's own wording says,
  and it is flagged as an open product question rather than presented as settled.

**Two SIRI-SX messages about one cancelled departure produce one event**, from the most severe alert,
with every contributing situation number on it. The winner is tie-broken deterministically so it
cannot flip between passes.

---

## What the packages guarantee

The two vendored TypeScript packages implement, so you do not:

1. signature verification over raw bytes, with multiple generations;
2. an idempotent inbox keyed on `event_id`;
3. the three suppression rules, in order — drop a duplicate `event_id`; drop a revision not strictly
   newer than the highest applied for that `alert_id`; never dispatch a `predicted` revision for a
   train already `confirmed`, whatever its revision;
4. a recovery sweep for records a trigger never picked up.

You supply recipient lookup, an eligibility recheck immediately before dispatch, and native dispatch.

**The guarantee is one *decision*, at-least-once *dispatch*.** The ledger makes exactly one
suppression decision per event, atomically, and replays it verbatim on re-entry; it does **not** make
dispatch exactly-once. Two genuinely concurrent workers on one record can both dispatch, and a crash
between your dispatch and the settle re-dispatches. A lease was deliberately not added, because it
trades a duplicate for a *lost* notification whenever a leaseholder dies. Absorb the duplicate with a
per-train collapse key on the device — which is what `/varsel` itself does, one notification tag per
train per registration.

**Both a `confirmed` and a `withdrawn` event default to `silent`**, and only a `predicted` one to
`alert` (`defaultDisplay`). A confirmation replaces a forecast the traveller has already been shown —
presenting it as a second alarm charges them twice for one disruption — and a withdrawal retracts a
warning rather than raising one. Override with the `display` resolver if the app wants otherwise.

Rule 3 tracks the **standing phase**, not "ever confirmed". A cancelled train can be reinstated, we
mint `withdrawn`, and a fresh forecast after that is a real transition; the "ever" reading would
silence every alert about that train for the rest of the day.

Two numbers of the receiver's own, neither of them in the sender's contract:

- **A 64 KiB inbound ceiling.** An abuse bound, not a fit bound — the largest event we can produce is
  low single-digit kilobytes. What matters is *where* it is enforced.
- **A 15-minute processing cutoff, measured from acceptance.** The Functions trigger retries a thrown
  error for up to 24 hours, which is right for a store outage and wrong for a bug: a dispatch that
  throws on some payload would otherwise re-run every few minutes for a day, each run a chance of a
  duplicate about a train that left hours ago. It **cannot tell a bug from an outage** — a store
  outage longer than fifteen minutes expires every event accepted during it, including ones with
  forty minutes of `valid_until` left. It is a product choice, it is overridable per call
  (`processingCutoffMs`), and it is published here rather than left to be discovered.

---

## Retention and deletion

The clauses below are checked against the code that implements them; the clause-by-clause table,
naming the function behind each one, is in `../operations/notification-webhooks.md`.

| what | kept | how |
|---|---|---|
| events, deliveries, alert subjects | **7 days** from creation | a TTL field, plus an explicit expiry test on every read |
| a subscription | the **earlier** of 180 days from creation and 60 days from your last interaction | both horizons stored and tested on read, not TTL alone |
| a deletion tombstone | 7 days | redacted the moment cleanup completes |
| the operator audit record | **indefinitely** | append-only; nothing in this repo updates or deletes a row |

**Deletion is ordered and durable.** `DELETE` writes a tombstone first, in one transactional write
that stops routing, and only then deletes the events, deliveries and alert subjects behind it —
reversed, a partial failure would leave a routable subscription whose events are gone. Cleanup runs in
bounded batches (three passes of 200 documents per request) with an auditable completion state.

**If the response says `cleanup.state: "pending"`, deletion is not finished and there is no background
job that will finish it.** Re-issue the `DELETE` — it is idempotent and resumes — or the remaining
documents fall to TTL. `residual_hours: 24` on that response is the TTL *lag*; the full worst case,
if you never re-issue, is the document's own 7-day retention plus that lag, so up to about **8 days**.

**Two things deletion does not reach, and both are published rather than implied.**

1. **The in-process wording caches.** They key on the *journey definition*, which is exactly what your
   subscription shares with any browser registration on the same route — so removing one
   subscription's wording would remove the other's. Those entries expire with the SIRI-SX situation
   they belong to (up to 12 h from its onset) and are dropped the first pass a subject stops being
   alert-worthy. They hold prose, never a client id, a callback URL or your reference.
2. **Client and event identifiers in cluster logs.** They have their own retention and access
   policy, which the operations doc states. No log line on this path carries an origin, a
   destination, a departure time, a full callback URL or any notification prose. Three things do
   reach a log line and are named rather than glossed: your `external_ref` never does, but your
   **`subscription_id`** does (as `<client_id>~<your reference>`, on `notification_subscription` and
   `notification_cleanup`) and is hashed into `alert_id`; a **refused destination's hostname and its
   resolved IP addresses** do, on `webhook_delivery_refused`; and an operator's own email address
   does, on `notification_admin`.

**The seven-day event retention is shorter than the ten-day window the nightly outcome-labelling job
uses, and since 2026-09-13 that forecloses nothing.** Your alerts are scored at journey-DEFINITION
grain in the decision log, which reads no event and holds no client identity — so the labelling
window is bounded by that table's own year-long retention rather than by this one. What the seven
days do foreclose is scoring an **event** retrospectively, and nothing does. It is a published
contract either way, so lengthening it later is a contract change rather than a tuning edit.

---

## Environments

| environment | base URL |
|---|---|
| dev | `https://api.dev.entur.io/smart-avvik/notifications/v1` |
| prd | `https://api.entur.io/smart-avvik/notifications/v1` |

Both go through Entur's API gateway (Apigee proxy `smart-avvik-notifications-v1`), which forwards
every route, the `Authorization` header included, to the app. Send `ET-Client-Name` on every
request: the gateway's quota is keyed on it (see [Rate limits and quotas](#rate-limits-and-quotas)).
The app's own host (`https://smart-avvik[.dev].entur.io/notification-api/v1`) answers `404` since
2026-12-01; the gateway is the only way in.

Each is a separate GCP project with its own runtime identity, its own Firestore database, its own
signing root and its own key pepper. Credentials, destinations, subscriptions and events do not cross
between them — that isolation is what the project boundary enforces, not an application check.

---

## Changes to the contract

Listed here from 2026-10-28; earlier additions are dated where they are described ("since …").

**2026-12-01: the app's own host no longer serves the API.**
`https://smart-avvik.entur.io/notification-api/v1` and
`https://smart-avvik.dev.entur.io/notification-api/v1` answer `404`. Use the gateway base URLs
from 2026-11-30 below. Nothing else changes. The paths in this document are now written relative to
the base URL.

**2026-11-30 — the API is served through Entur's API gateway.** The base URLs are now
`https://api.entur.io/smart-avvik/notifications/v1` and
`https://api.dev.entur.io/smart-avvik/notifications/v1`. Routes, bodies and credentials are
unchanged; only the base URL moves. The gateway adds a quota per `ET-Client-Name` in front of the
app's own limits, so send the header. A gateway `429` carries an Apigee `fault` body rather than
`{"detail": ...}` and no `Retry-After`; treat it like the app's. The tst server is gone from the
contract: there is no tst deployment.

**2026-11-16 — a Vy «Innstilt A–B» message is a declared cancellation.** Vy publishes a
cancellation as a SIRI-SX message «Innstilt A–B» naming each train, often an hour or more before its
real-time timetable (SIRI-ET) marks the calls. A call that message covers is now treated exactly as
one ET has declared cancelled: `phase: confirmed`, `effect: "cancelled"`, probabilities at 1.0 and
delay figures null, on journey-alerts and on events alike. "Covers" means strictly between A and B
on that train, or A where the train starts there, or B where it ends there; a call ET has recorded as
served is never covered. Of the calls this confirms before ET has cancelled them (measured on
9–16 November 2026), 95 % were in the end cancelled on ordinary days, and 72 % on a disrupted day
(2026-11-13), when trains still named in an «Innstilt» message ran. No field changed; expect `confirmed` earlier and more often for Vy
trains, and a `predicted` → `confirmed` transition on trains that already had a warning. If Vy then
narrows or closes the message, or the train runs after all, journey-alerts goes back to the forecast
(`predicted`, or no entry below the alert threshold), while an event already sent as `confirmed` is
never revised to `predicted`; it is
`withdrawn` only if the forecast then falls below the alert threshold.

**2026-10-28 — departures with a change**
(`docs/plans/2026-10-24-001-feat-multi-leg-journeys-plan.md`), where the deployment evaluates them
(`TRIP_PLANS_ENABLED`: dev on, prd off):

- **Two strict-schema additions**, present in every environment including those where the flag is
  off. `coverage.transfers` on journey-alerts and journey-status (`not_evaluated` with the flag
  off), and `TrainStatus.trip` on journey-status (`null` on every train with the flag off). Both
  response models forbid unknown fields and list every property as required, so a client that
  validates against the previous `openapi.json` with `additionalProperties: false` rejects these
  answers until it takes the new contract.
- **Additive on the event:** `payload.trip`, absent on a direct train and everywhere with the flag
  off; `payload.arrival` is null on an event that carries it. The envelope's fields keep their
  meaning and name the first leg's train.
- **A new `effect` value**, `missed_connection`, and the schema now enumerates `effect`. Additive on
  the wire, but a receiver with a closed list of values must add it. The list may grow again: treat
  a value you do not know as other, never as an error.
- **`servable`** also counts a trip with a change on a Vy or SJ Norge train, where the flag is on.
- A new synthetic situation, `KIX:Trip:<operator>:<journey>:<date>`.

---

## Not in scope

Deferred, and named so nobody plans around a promise that was not made: exact dated itinerary
subscriptions and a dated-departure identity contract; cross-source arbitration against the existing
Ukur cancellation feed; the companion BFF integration and native enrollment work — **you own the
surface a commuter registers a journey on**, and the subscription shape assumes it captures origin,
destination, weekdays and hours as `/varsel`'s does; notifications tied to a specific ticket rather
than a registered journey; publishing the helper packages to a registry; a delivery-status API or
dashboard for clients; scored outcomes **for definitions read through `GET /journey-alerts`** that
nobody registered (a webhook-only route IS scored since 2026-09-13, on `/historikk` and
`/meldinger`, which are Entur-internal surfaces rather than anything this API exposes);
destination-ownership verification; additional languages;
self-service onboarding; new model or operator coverage.

And for the public read specifically: a favourite **departure** (a line at a stop) and a favourite
**stop place** carry no destination and are not served — the read is keyed on a pair and serves
favourite **routes** only; a trip with a change that rides no Vy or SJ Norge train, which is never
judged (`coverage.transfers` says so rather than reading calm); the per-subscription pull with an
unguessable token, for a client that wants the full event envelope rather than the payload; and a
pull helper in the vendored package.
