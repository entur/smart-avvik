"""End-to-end checks for the /varsel-api surface, hermetic (no BigQuery, no real push).

Sets a throwaway VAPID keypair + a temp state file BEFORE importing varsel, injects a synthetic
prediction snapshot, stubs the push sender, and drives the router through FastAPI's TestClient.
Covers config, stops, journey CRUD + validation, live-match annotation, notify + dedup, the test
push, and state persistence.

Run: uv run --with pywebpush --with httpx python test_varsel_api.py  (or under pytest)
"""

import base64
import os
import tempfile

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid02

# --- Configure the environment BEFORE importing varsel (it reads env at import). ---
_v = Vapid02()
_v.generate_keys()
_PRIV = base64.urlsafe_b64encode(_v.private_key.private_numbers().private_value.to_bytes(32, "big")).rstrip(b"=").decode()
_PUB = base64.urlsafe_b64encode(
    _v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
).rstrip(b"=").decode()
_STATE_FD, _STATE_PATH = tempfile.mkstemp(prefix="varsel_state_", suffix=".json")
os.close(_STATE_FD)
os.environ.update(
    VAPID_PRIVATE_KEY=_PRIV,
    VAPID_PUBLIC_KEY=_PUB,
    VAPID_SUBJECT="mailto:test@entur.org",
    VARSEL_STATE_PATH=_STATE_PATH,
    # Pin the environment label off (see deployment.environment_label): notification titles carry it on
    # non-prod, so a developer with GOOGLE_CLOUD_PROJECT=ent-smartavvik-dev exported -- routine in this
    # repo -- would otherwise fail the title assertions below. The tests that DO exercise labelling
    # set it themselves via _deployed_as.
    SMART_AVVIK_ENVIRONMENT="prd",
    # Pin the DELIVERY switch on, for the same class of reason (llm_message reads it at import).
    # Since 2026-08-07 it decides which of the two written wordings the push and the card carry, so
    # a developer with VARSEL_LLM_ENABLED=false exported -- prd's own setting, and exactly what
    # somebody reproducing prd behaviour locally would export -- would otherwise fail every
    # assertion that a written message reaches a traveller. The tests that exercise delivery-off
    # monkeypatch llm_message.delivery_enabled themselves, which also states the case they are about
    # instead of leaving it to the ambient environment.
    VARSEL_LLM_ENABLED="true",
    # And pin the GENERATION side on, which needs a project: `llm_message.generation_enabled()` is
    # False without one, and since 2026-08-07 `check_and_notify` checks it BEFORE reaching the
    # writer (so that a cycle asking no backend does not spend a retry attempt). Unpinned, every
    # test that stubs `_write_message` would silently never reach its stub and assert against a
    # deployment that cannot write at all. No client is ever constructed from this value here --
    # the backends are stubbed -- so a placeholder project is enough.
    GOOGLE_CLOUD_PROJECT=os.environ.get("GOOGLE_CLOUD_PROJECT", "ent-smartavvik-test"),
)

import copy
import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta

import alternatives
import impact
import varsel
import varsel_state
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_varsel import (  # reuse the synthetic call shape + the stubbed main
    _OSLO,
    FakeCall,
)

DEVICE = "dev-abc12345"
SUBSCRIPTION = {"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": "k", "auth": "a"}}

# Oslo stops A (order 1) -> B (order 5) on a train flagged by situation S1. The endpoints match
# against the real clock (departed trains are filtered out), so the departure must lie in the
# future: two hours from now, matched by all-day/all-days journey windows below. Whole minutes,
# like a real timetable: the windows end at 23:59, which takes 23:59:00 and drops 23:59:01, so a
# fixture that kept the seconds and landed in that last minute failed a run started near 21-22 Oslo.
DEP = (datetime.now(tz=_OSLO) + timedelta(hours=2)).replace(second=0, microsecond=0)
SNAPSHOT = {
    "S1": [
        FakeCall("t1", "A", 1, DEP, p_cancel=0.82, p_impact_dep=0.9),
        FakeCall("t1", "B", 5, None, aimed_arr=DEP + timedelta(minutes=40)),
    ]
}
# Same shape, but the train left hours ago — must never produce an alert.
SNAPSHOT_DEPARTED = {
    "S1": [
        FakeCall("t1", "A", 1, DEP - timedelta(hours=4), p_cancel=0.82, p_impact_dep=0.9),
        FakeCall("t1", "B", 5, None, aimed_arr=DEP - timedelta(hours=4) + timedelta(minutes=40)),
    ]
}
STOPS = [
    {"stop_place": "A", "stop_name": "Oslo S", "mode": "Tog/Buss", "n_calls": 900},
    {"stop_place": "B", "stop_name": "Lillehammer", "mode": "Tog", "n_calls": 120},
]

# Point varsel at main's real /impact provider over a snapshot the tests can swap. Driving the real
# provider (rather than faking impact responses) means these e2e checks exercise the same matcher
# and severity order the deployed app does.
_active_snapshot = {"value": SNAPSHOT}


def _use_snapshot(snapshot):
    _active_snapshot["value"] = snapshot


# The engine reads its snapshot through an injected provider; the tests own it here so
# _use_snapshot swaps what the real matcher sees.
impact.configure(snapshot_provider=lambda: (_active_snapshot["value"], None))


def _impact_provider(*, from_stop, to_stop, window_start, window_end, catchable_after=None,
                     with_alternative=False, min_impact=0.0, path="poller", plans=None):
    return impact.for_trip(
        from_stop=from_stop,
        to_stop=to_stop,
        window_start=window_start,
        window_end=window_end,
        select="worst",
        catchable_after=catchable_after,
        # Passed THROUGH, not hard-coded: hard-coding False made the suite blind to a Journey Planner
        # call reappearing on the request path. alternatives.fetch_candidates is stubbed in the tests
        # that care, so nothing here reaches the network either way.
        with_alternative=with_alternative,
        min_impact=min_impact,
        # Likewise: a provider that accepts `path` and drops it satisfies the Protocol, and the only
        # thing that can tell is the ledger (test_the_suites_provider_forwards_the_fetch_path).
        path=path,
        # And the day plan (multi-leg U5), which `main._varsel_impact` forwards with the flag on.
        plans=plans,
    )


varsel.configure(impact_provider=_impact_provider, stops_provider=lambda: STOPS)
# The stop REGISTRY the message input resolves its place names from, wired exactly as `main` wires
# it (`llm_message.configure(stop_name_provider=_varsel_stops)`). Unwired, every `reise.fra` here
# read as the bare ref -- which the browser push hid behind the registration's own typed names and
# the webhook event, which must never use those, does not.
import llm_message

llm_message.configure(stop_name_provider=lambda: STOPS)

# Suite-wide: this provider calls the REAL impact.for_trip, which calls
# alternatives.fetch_candidates whenever with_alternative=True. Individual tests stubbing it are not
# enough — any test that exercises the poller path without stubbing it would issue a live HTTPS
# request to api.entur.io from CI and eat the 3 s timeout, failing open so nobody would notice. Make
# it structurally impossible.
#
# This stub names a function, so re-pointing the call chain under it silently disarms it — which is
# exactly what happened when the single-call lookup became fetch -> score -> select. The second line
# of defence does not depend on anyone remembering: alternatives._post_json refuses to open a socket
# from a test process at all (test_a_forgotten_stub_cannot_reach_the_network pins it).
# Kept before the stub: `impact.alternatives` IS this module object, so the line below REPLACES the
# real function for the whole process and there is no other reference left to it. The Journey
# Planner sharing pin (U3) has to drive the real one -- a stub sits ABOVE `alternatives._cache`, so
# a pin taken through it would count one call per definition and prove nothing.
_REAL_FETCH_CANDIDATES = alternatives.fetch_candidates
impact.alternatives.fetch_candidates = lambda *a, **k: []

app = FastAPI()
app.include_router(varsel.router)
client = TestClient(app)


def _wording(payload: dict) -> str:
    """The wording part of a push body (2026-09-02: the body leads with the route on its own line,
    so the title can carry the fact about the train). The wording is what the decision log records
    and what the two writers are compared on, so that is what these checks read."""
    route, _, wording = payload["body"].partition("\n")
    assert " → " in route, f"the body must lead with the route line, got {route!r}"
    return wording


def _expected_title(state: str = "kan bli innstilt", prefix: str = "") -> str:
    """The SNAPSHOT train's push title. DEP is clock-relative, so the time is formatted here rather
    than written out -- and run between 22:00 and 24:00 Oslo the train departs tomorrow, which the
    title then says (design review 2026-09-01, finding 48)."""
    tomorrow = " i morgen" if DEP.date() > datetime.now(tz=_OSLO).date() else ""
    return f"{prefix}Tog R10 {DEP:%H:%M}{tomorrow} {state}"


def _reset_state():
    # The subscription mirror is module state like every cache below, and the store-backend tests
    # seed it. Cleared here rather than only in `_store_backend` so a seeded mirror cannot reach a
    # test that never asked for one -- the runner orders tests by NAME, so "the store tests are at
    # the end of the file" is not the ordering that runs.
    varsel_state.notification_store.subscription_mirror().reset()
    with varsel._state_lock:
        varsel._devices.clear()
        varsel._journeys.clear()
        varsel._notified.clear()
        varsel._messages.clear()
        varsel._alternatives.clear()
        varsel._message_attempts.clear()
        # Both retry counters. Forgetting this one leaks a partially-spent transient budget into the
        # next test, which then gives up early for a reason that has nothing to do with what it is
        # checking -- it reads as the give-up bug rather than as pollution.
        varsel._message_errors.clear()
        varsel._message_meta.clear()
        # The decision log's thinning ledger (U4, 2026-09-12). Leaked, a subject from the previous
        # test is already "seen", so the next test's first observation is thinned away and the log
        # simply has one fewer row than the test asserts -- which reads as the rule misfiring rather
        # than as pollution. It also leaves a closing row owed for a subject nothing will retire.
        varsel._decision_ledger.clear()
        # The per-train push memory and the daily cap ledger (2026-09-02). A leaked count reads
        # exactly like the cap firing for no reason.
        varsel._pushed_trains.clear()
        varsel._daily_pushes.clear()
        # Why a record went away (2026-09-04). A leaked tombstone makes a fresh registration in the
        # next test inherit an old `created_ts`, which reads like the restore logic misfiring.
        varsel._device_tombstones.clear()
        # What each departure with a change last alerted on (multi-leg U5, KTD8). Leaked, a later
        # test's subject inherits a reason it never had, which reads as the withdrawal hold
        # misfiring.
        varsel._trip_reasons.clear()
    # The card caches' store handle, baseline and watermark (translation store U7). A leaked baseline
    # reads exactly like a flush that silently stopped writing.
    varsel.configure_card_store(None)
    varsel.reset_card_store_state()
    # llm_message's backend latch is PROCESS-global and survives a monkeypatch undo, so a test that
    # drives both backends into `_latched_off` (the 404/configuration path) silently disables
    # generation for every test that runs after it. That was invisible until 2026-08-07, when
    # `check_and_notify` began consulting `generation_enabled()` before reaching the writer -- at
    # which point the leak turned into "the writer is never called" in unrelated tests, which reads
    # exactly like the give-up bug those tests exist to pin. Clear it here, like test_llm_message's
    # own `_reset` does -- which since 2026-08-21 means replacing the HOLDER the latch lives in, not
    # rebinding module globals that nothing would read any more.
    import llm_message

    llm_message._STATE = llm_message._LatchState()
    # `notification_wording`'s per-surface allowance and latch holders, for exactly the same reason
    # one line up and with the same failure (U1, 2026-09-08). The module is not on the browser push
    # path -- its browser slot is empty by construction -- so nothing this suite drives spends it
    # today; it is registered here because the house rule is that every module-level budget a
    # notification surface owns is reset from this one function, and because a suite that leaves a
    # partly-spent allowance or a latched-off client holder behind reads exactly like the give-up
    # bug the tests downstream of it exist to pin.
    import notification_wording

    notification_wording.reset_state()
    # `impact`'s per-generation index (U2). This suite swaps the snapshot DICT rather than refilling
    # one, so the generation check sees every change on its own — but the house rule is that every
    # module-level cache is dropped from this one function, and the failure if a future test starts
    # refilling in place is the matcher silently answering off the previous test's situations.
    impact.invalidate_generation()
    # The webhook channel's two INJECTED SEAMS (U2, 2026-09-08). Not a ledger -- the pass holds no
    # notification state at module level, deliberately (KTD3: Firestore is the only dedup ledger for that
    # channel, and the snapshot `check_and_notify` matches from is pass-local) -- but a leaked stub
    # store is the same class of pollution as a leaked budget and worse to read: every later test
    # would quietly match one extra journey_key group, so a wording count or an /impact call count
    # would be off by one with nothing in that test mentioning clients. Reset to the off default,
    # which is what an un-wired deployment holds.
    varsel._webhook_enabled = None
    varsel._webhook_provider = None
    # The trip-plan reader (multi-leg U5), off like the two above: a leaked one would hand a later
    # test a plan nobody in it set up.
    varsel._trip_plans = None
    # The tracing seam (U1, 2026-09-12), reset for the same reason and with a sharper failure: a
    # recorder left behind by an earlier test keeps appending to a list that test still holds, so
    # its assertions about span counts drift with the order the suite happens to run in.
    varsel._span_provider = None
    # The liveness seam (U2), beside it and for the same reason: a `beat` recorder left behind keeps
    # appending to a list an earlier test still holds, so its counts drift with the run order.
    varsel._beat_provider = None
    varsel.set_stop_aliases({})
    _use_snapshot(SNAPSHOT)



def _subjects(outcome: object) -> list:
    """Every (recipient, train) the pass observed, materialised as `notification_events` does.

    The pass hands over one observation per (definition, train) with its recipients since U9 --
    1.3 million dataclasses on a 100 000-subscription corridor is why -- so a test that wants to
    read one recipient's subject asks for it the same way the emit loop does.
    """
    return [
        observation.subject(recipient)
        for observation in outcome.webhook_observations
        for recipient in observation.recipients
    ]

def test_the_shared_reset_clears_the_notification_wording_allowance_and_holders():
    """U1 scenario 7: one seam, called from this suite's own `_reset_state`.

    Both halves leak, and only one of them is obvious. A partly-spent trailing hour makes a later
    webhook wording fall back to the template for a reason having nothing to do with what is being
    checked; a latch holder driven off by a `_ConfigurationError` stays off for
    `llm_message._LATCH_TTL` -- thirty minutes, i.e. the rest of the run -- and reports `disabled`
    with nothing saying why. Asserted through the holder the surface actually hands out rather than
    through the private field, so widening the seam cannot pass this while leaving a caller stale.
    """
    import notification_wording as nw

    _reset_state()
    nw._spend(nw._WEBHOOK_PATH)
    nw._spend(nw._WEBHOOK_PATH)
    before = nw.WEBHOOK.state()
    assert nw.spent(nw._WEBHOOK_PATH) == (2, 2)
    assert before is not None

    _reset_state()

    assert nw.spent(nw._WEBHOOK_PATH) == (0, 0)
    assert nw.spent(nw._BROWSER_PATH) == (0, 0)
    assert nw.WEBHOOK.state() is not before, "the latch holder must be rebuilt, not reused"


def test_config_reports_push_enabled():
    r = client.get("/varsel-api/config")
    assert r.status_code == 200
    body = r.json()
    assert body["push_enabled"] is True
    assert body["vapid_public_key"] == _PUB


def test_config_reports_togvarsel_notify_only_where_wired_on():
    """The PWA's rush-forecast notice follows the delivery gate through /config: a deployment
    without the provider (this suite's configure call, an older image) reads as off, so the page
    can never announce a push class the environment's TOGVARSEL_NOTIFY_ENABLED gate withholds."""
    assert client.get("/varsel-api/config").json()["togvarsel_notify"] is False
    before = varsel._togvarsel_notify_provider
    varsel._togvarsel_notify_provider = lambda: True
    try:
        assert client.get("/varsel-api/config").json()["togvarsel_notify"] is True
    finally:
        varsel._togvarsel_notify_provider = before


def test_config_reports_the_red_only_rule_from_its_flag():
    """The notice words the push rule («rød» or «gul eller rød») from this, so it must follow
    TOGVARSEL_NOTIFY_RED_ONLY, unset reading as the launch rule."""
    before = os.environ.pop("TOGVARSEL_NOTIFY_RED_ONLY", None)
    try:
        assert client.get("/varsel-api/config").json()["togvarsel_red_only"] is False
        os.environ["TOGVARSEL_NOTIFY_RED_ONLY"] = "true"
        assert client.get("/varsel-api/config").json()["togvarsel_red_only"] is True
    finally:
        os.environ.pop("TOGVARSEL_NOTIFY_RED_ONLY", None)
        if before is not None:
            os.environ["TOGVARSEL_NOTIFY_RED_ONLY"] = before


@contextmanager
def _deployed_as(project: str | None, override: str | None = None):
    """Run the body as if the app were deployed in `project` (ambient env, if any, restored after)."""
    before = {k: os.environ.get(k) for k in ("GOOGLE_CLOUD_PROJECT", "SMART_AVVIK_ENVIRONMENT")}
    for key, value in (("GOOGLE_CLOUD_PROJECT", project), ("SMART_AVVIK_ENVIRONMENT", override)):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _environment():
    return client.get("/varsel-api/config").json()["environment"]


def test_config_names_the_non_prod_environment():
    """The PWA shows this behind its title: dev and prd sit side by side on one phone and are
    otherwise identical, down to the home-screen name (one image, one manifest, every environment)."""
    with _deployed_as("ent-smartavvik-dev"):
        assert _environment() == "dev"
    with _deployed_as("ent-smartavvik-tst"):
        assert _environment() == "tst"
    with _deployed_as("ent-smartavvik-prd", override="local"):
        assert _environment() == "local"  # SMART_AVVIK_ENVIRONMENT wins, for local runs


def test_config_leaves_production_unlabelled():
    """prd is the public, traveller-facing host, so it carries no environment token -- and neither
    does a deployment whose project we cannot read: guessing risks a stray label in prd."""
    with _deployed_as("ent-smartavvik-prd"):
        assert _environment() is None
    with _deployed_as(None):
        assert _environment() is None


def test_stops():
    r = client.get("/varsel-api/stops")
    assert r.status_code == 200
    body = r.json()
    assert {s["stop_place"] for s in body} == {"A", "B"}
    assert {s["mode"] for s in body} == {"Tog/Buss", "Tog"}
    assert all(s["n_calls"] > 0 for s in body)
    # A provider row without the grouping fields (an un-refreshed cache, or a deploy whose stop
    # registry read failed) still yields a usable place id: itself.
    assert all(s["place_id"] == s["stop_place"] and s["region"] is None for s in body)


def test_stops_pass_through_place_and_region(monkeypatch):
    """The picker appends the county only where a name belongs to more than one place, so both
    fields have to survive the hop."""
    monkeypatch.setattr(
        varsel,
        "_stops_provider",
        lambda: [{"stop_place": "A", "stop_name": "Sentrum", "mode": "Buss", "n_calls": 9,
                  "place_id": "parent-1", "region": "Trøndelag"}],
    )
    body = client.get("/varsel-api/stops").json()
    assert body[0]["place_id"] == "parent-1"
    assert body[0]["region"] == "Trøndelag"


def test_registration_is_canonicalized_onto_the_primary_stop():
    """A ref the server has collapsed must not be stored: the trip does not call there, and the
    journey would report "no active disruptions" for its whole life. The client may hold a stale
    stop list, and anything can POST to this API."""
    _reset_state()
    varsel.set_stop_aliases({"A2": "A"})
    r = client.post(
        "/varsel-api/journeys",
        json={"device_id": DEVICE, "from_stop": "A2", "from_name": "Oslo S", "to_stop": "B",
              "to_name": "Lillehammer", "begin": "00:00", "end": "23:59",
              "days": [0, 1, 2, 3, 4, 5, 6]},
    )
    assert r.status_code == 200, r.text
    created = r.json()
    assert created["from_stop"] == "A", "stored on the primary ref, not the one that was posted"
    # And therefore it matches: this is the whole point of rewriting it.
    assert [a["situation_number"] for a in created["alerts"]] == ["S1"]


def test_existing_journeys_are_rewritten_when_the_registry_lands():
    """Registrations made before the grouping existed are on whichever twin the traveller picked.
    They are healed on the next stop refresh rather than left as permanent silence."""
    _reset_state()
    r = client.post(
        "/varsel-api/journeys",
        json={"device_id": DEVICE, "from_stop": "A2", "from_name": "Nyvoll", "to_stop": "B",
              "to_name": "Lillehammer", "begin": "00:00", "end": "23:59",
              "days": [0, 1, 2, 3, 4, 5, 6]},
    )
    jid = r.json()["journey_id"]
    assert r.json()["alerts"] == [], "the wrong-twin registration matches nothing (the bug)"

    varsel.set_stop_aliases({"A2": "A"})  # as refresh_varsel_stops does after reading the registry

    with varsel._state_lock:
        assert varsel._journeys[jid]["from_stop"] == "A"
    listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    assert [a["situation_number"] for a in listed[0]["alerts"]] == ["S1"]


def _use_connectivity(verdict, seen=None, jobs=None):
    """Install a connectivity provider returning `verdict`, recording the refs it was asked about.

    Both forms, from one answer: the single-pair seam a registration asks through, and the BATCH
    seam `recheck_service` asks through since U10. Recording the batch's pairs into the SAME `seen`
    list keeps every "what was asked" assertion below meaning what it meant; `jobs` counts the
    batch CALLS, which is the thing the unit is about.
    """

    def provider(from_refs, to_refs):
        if seen is not None:
            seen.append((tuple(from_refs), tuple(to_refs)))
        return verdict

    def batch(pairs):
        if jobs is not None:
            jobs.append(len(pairs))
        return [provider(from_refs, to_refs) for from_refs, to_refs in pairs]

    varsel.configure(
        impact_provider=_impact_provider, stops_provider=lambda: STOPS,
        connectivity_provider=provider,
        connectivity_batch_provider=batch,
    )


def _no_connectivity():
    varsel.configure(impact_provider=_impact_provider, stops_provider=lambda: STOPS)


_JOURNEY = {"device_id": DEVICE, "from_stop": "A", "from_name": "Oslo S", "to_stop": "B",
            "to_name": "Lillehammer", "begin": "00:00", "end": "23:59",
            "days": [0, 1, 2, 3, 4, 5, 6]}


def test_a_pair_served_only_the_other_way_says_so_by_name():
    """Near-proof that from and to were swapped: the two stops ARE connected, just not in the
    direction asked for — so the caveat names both stops and asks the question outright, instead of
    the generic wording. Still not a refusal: a return leg can run on different days from the outward
    one, and an unregisterable journey would be worse than a registered one with a caveat."""
    _reset_state()
    _use_snapshot({})
    _use_connectivity((False, True))
    try:
        r = client.post("/varsel-api/journeys", json=_JOURNEY)
    finally:
        _no_connectivity()
        _use_snapshot(SNAPSHOT)
    assert r.status_code == 200, r.text
    warning = r.json()["warning"] or ""
    assert "motsatt vei" in warning
    assert "Oslo S" in warning and "Lillehammer" in warning
    with varsel._state_lock:
        assert len(varsel._journeys) == 1, "warned, not refused"


def test_a_pair_served_neither_way_registers_with_a_warning():
    """NOT refused: a weekend-only or seasonal route is legitimately absent from today's timetable,
    and refusing it would make the app wrong about a journey the traveller knows exists. The warning
    is what the old silence lacked."""
    _reset_state()
    _use_snapshot({})  # nothing matching, so the card would otherwise say "ingen aktive avvik"
    _use_connectivity((False, False))
    try:
        r = client.post("/varsel-api/journeys", json=_JOURNEY)
        assert r.status_code == 200, r.text
        assert "ingen direkteavganger" in (r.json()["warning"] or "")
        listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    finally:
        _no_connectivity()
        _use_snapshot(SNAPSHOT)
    assert "ingen direkteavganger" in (listed[0]["warning"] or ""), "it persists on the card"


def test_a_served_pair_carries_no_warning():
    _reset_state()
    _use_connectivity((True, False))
    try:
        r = client.post("/varsel-api/journeys", json=_JOURNEY)
    finally:
        _no_connectivity()
    assert r.status_code == 200, r.text
    assert r.json()["warning"] is None
    with varsel._state_lock:
        assert "no_direct_service" not in next(iter(varsel._journeys.values()))


def test_the_check_asks_about_every_ref_of_both_places():
    """Same reason match_journey does: each feed records its calls on its own ref, so checking only
    the canonical one would report "no service" for a trip that plainly exists — the validation would
    then invent the very failure it exists to catch."""
    _reset_state()
    seen: list = []
    varsel.set_stop_aliases({"A2": "A"})
    _use_connectivity((True, False), seen)
    try:
        client.post("/varsel-api/journeys", json=_JOURNEY)
    finally:
        _no_connectivity()
        varsel.set_stop_aliases({})
    assert seen == [(("A", "A2"), ("B",))]


def test_an_unavailable_check_never_blocks_a_registration():
    """None means "could not establish", not "no service": a BigQuery outage, a timeout or the rate
    limit must not stop a traveller registering, nor put a warning on a healthy journey."""
    _reset_state()
    _use_connectivity(None)
    try:
        r = client.post("/varsel-api/journeys", json=_JOURNEY)
    finally:
        _no_connectivity()
    assert r.status_code == 200, r.text
    assert r.json()["warning"] is None
    with varsel._state_lock:
        rec = next(iter(varsel._journeys.values()))
    assert "no_direct_service" not in rec and "service_checked_ts" not in rec


def test_a_raising_check_never_blocks_a_registration():
    _reset_state()

    def boom(from_refs, to_refs):
        raise RuntimeError("BigQuery is down")

    varsel.configure(impact_provider=_impact_provider, stops_provider=lambda: STOPS,
                     connectivity_provider=boom)
    try:
        r = client.post("/varsel-api/journeys", json=_JOURNEY)
    finally:
        _no_connectivity()
    assert r.status_code == 200, r.text
    assert r.json()["warning"] is None


def test_the_warning_yields_to_an_actual_alert():
    """A card cannot say "we found no departures between these stops" directly above a disruption on
    one of them. Whatever the timetable said, a match is the stronger evidence."""
    _reset_state()
    _use_connectivity((False, False))
    try:
        r = client.post("/varsel-api/journeys", json=_JOURNEY)
    finally:
        _no_connectivity()
    assert len(r.json()["alerts"]) == 1, "the synthetic situation still matches"
    assert r.json()["warning"] is None


def test_service_that_appears_later_clears_the_warning():
    """The weekend route registered on a Friday. Re-checked on the poller's cycle, not left to carry a
    warning that has stopped being true."""
    _reset_state()
    _use_snapshot({})
    _use_connectivity((False, False))
    try:
        client.post("/varsel-api/journeys", json=_JOURNEY)
        with varsel._state_lock:
            jid = next(iter(varsel._journeys))
            assert varsel._journeys[jid]["no_direct_service"] is True
            # Backdate the stamp: the re-check is due once per _SERVICE_RECHECK, not every cycle.
            varsel._journeys[jid]["service_checked_ts"] = (
                datetime.now(UTC) - varsel._SERVICE_RECHECK - timedelta(minutes=1)
            ).isoformat()
        _use_connectivity((True, False))
        varsel.recheck_service()
        with varsel._state_lock:
            assert "no_direct_service" not in varsel._journeys[jid]
        listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    finally:
        _no_connectivity()
        _use_snapshot(SNAPSHOT)
    assert listed[0]["warning"] is None


def test_a_fresh_verdict_is_not_re_asked_every_cycle():
    """The poller runs this on every refresh; without the interval it would issue a BigQuery query per
    flagged journey per cycle, forever."""
    _reset_state()
    seen: list = []
    _use_connectivity((False, False))
    try:
        client.post("/varsel-api/journeys", json=_JOURNEY)
        _use_connectivity((True, False), seen)
        varsel.recheck_service()
    finally:
        _no_connectivity()
    assert seen == [], "the verdict is minutes old; nothing to re-ask"
    with varsel._state_lock:
        assert next(iter(varsel._journeys.values()))["no_direct_service"] is True


def _flag(jid, *, from_stop="A", to_stop="B", checked_ts=None):
    """Put one flagged, due journey straight into the state, for the sweep's own checks.

    Registering through the route would ask the registration seam as well, which is a different
    question from the one these are about.
    """
    varsel._journeys[jid] = {
        "device_id": DEVICE,
        "from_stop": from_stop,
        "to_stop": to_stop,
        "begin": "00:00",
        "end": "23:59",
        "days": [0, 1, 2, 3, 4, 5, 6],
        "no_direct_service": True,
        **({"service_checked_ts": checked_ts} if checked_ts else {}),
    }


def test_every_flagged_journey_on_one_corridor_costs_one_question():
    """U10: the sweep asks about PAIRS, and a corridor is one pair however many watch it.

    It used to issue one serial BigQuery job per flagged journey, on the ingestion thread, with no
    per-cycle bound -- invisible at a pilot's few hundred and a stalled cycle at a hundred thousand.
    """
    _reset_state()
    jobs: list = []
    seen: list = []
    with varsel._state_lock:
        for i in range(25):
            _flag(f"j{i}")
        _flag("other", to_stop="C")
    _use_connectivity((True, False), seen, jobs)
    try:
        varsel.recheck_service()
    finally:
        _no_connectivity()
    assert jobs == [2], f"one job, two distinct pairs, not one per journey: {jobs}"
    assert len(seen) == 2
    with varsel._state_lock:
        assert all("no_direct_service" not in rec for rec in varsel._journeys.values())


def test_the_re_check_is_bounded_per_cycle_and_the_rest_stay_due():
    """A bound nobody can see binding is not a bound anybody can size, and this one had none.

    The journeys it does not reach keep their old stamp, so they are still due next cycle -- which
    is the state they were already in.
    """
    _reset_state()
    old_stamp = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    with varsel._state_lock:
        for i in range(6):
            _flag(f"j{i}", to_stop=f"S{i}", checked_ts=old_stamp)
    jobs: list = []
    _use_connectivity((True, False), None, jobs)
    before = varsel._MAX_SERVICE_RECHECKS_PER_CYCLE
    varsel._MAX_SERVICE_RECHECKS_PER_CYCLE = 2
    try:
        varsel.recheck_service()
    finally:
        varsel._MAX_SERVICE_RECHECKS_PER_CYCLE = before
        _no_connectivity()
    assert jobs == [2], f"only the admitted journeys' pairs are asked about: {jobs}"
    with varsel._state_lock:
        answered = [j for j, r in varsel._journeys.items() if "no_direct_service" not in r]
        untouched = [
            j
            for j, r in varsel._journeys.items()
            if r.get("service_checked_ts") == old_stamp
        ]
    assert len(answered) == 2 and len(untouched) == 4, (answered, untouched)


def test_the_browser_re_check_reserves_the_question_rather_than_measuring_elapsed_time():
    """A ceiling on when the step ENDS, not on when its question starts.

    What can eat the budget before the question is the `_state_lock` wait and the scan itself -- at
    a hundred thousand registrations this walks every one of them, under a lock the pass also takes
    -- and the clock is driven here rather than slept on, because that is the only way to prove the
    guard CAN fire. A reservation nothing can make bind is indistinguishable from no reservation.
    """
    _reset_state()
    old_stamp = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    with varsel._state_lock:
        _flag("j1", checked_ts=old_stamp)
    jobs: list = []
    _use_connectivity((True, False), None, jobs)
    clock = {"t": 0.0}
    original = varsel.monotonic

    def creeping():
        # Every reading costs all but a second of the budget, so the FIRST thing the pass does
        # after starting its clock is already too late to ask.
        reading = clock["t"]
        clock["t"] += varsel._SERVICE_RECHECK_DEADLINE_S - 1.0
        return reading

    varsel.monotonic = creeping
    try:
        varsel.recheck_service()
    finally:
        varsel.monotonic = original
        _no_connectivity()
    assert jobs == [], "a question that cannot finish inside the deadline must not start"
    with varsel._state_lock:
        rec = varsel._journeys["j1"]
    assert rec["no_direct_service"] is True and rec["service_checked_ts"] == old_stamp


def test_an_unestablished_verdict_leaves_the_flag_and_the_stamp_alone():
    """`None` is "could not be established" and must never become a stamped non-answer: stamping it
    would take the journey out of the due set for six hours on the strength of an outage."""
    _reset_state()
    old_stamp = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    with varsel._state_lock:
        _flag("j1", checked_ts=old_stamp)
    _use_connectivity(None)
    try:
        varsel.recheck_service()
    finally:
        _no_connectivity()
    with varsel._state_lock:
        rec = varsel._journeys["j1"]
    assert rec["no_direct_service"] is True
    assert rec["service_checked_ts"] == old_stamp


def test_an_unchanged_false_is_stamped_and_the_sweep_saves_it():
    """R6's freshness half, and the reason the save moved.

    The stamp is what takes a still-unservable journey out of the due set for six hours. It used to
    be written in memory and persisted only when something CLEARED, so a cycle that established
    nothing new left every stamp unsaved and a restart re-asked them all.
    """
    _reset_state()
    old_stamp = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    with varsel._state_lock:
        _flag("j1", checked_ts=old_stamp)
    saves: list = []
    before = varsel._save_state
    varsel._save_state = lambda *a, **k: saves.append(1)
    _use_connectivity((False, True))
    try:
        varsel.recheck_service()
    finally:
        varsel._save_state = before
        _no_connectivity()
    with varsel._state_lock:
        rec = varsel._journeys["j1"]
    assert rec["no_direct_service"] is True, "a false verdict keeps the caveat"
    assert rec["service_checked_ts"] != old_stamp, "an established answer always moves the stamp"
    assert rec["service_reverse_only"] is True
    assert saves == [1], "one save for the whole sweep, and it must happen"


def test_a_journey_whose_ends_are_one_place_is_refused():
    """Two refs for one physical place look like two stops in an older list; after canonicalization
    they are the same stop, which JourneyIn's from != to check ran too early to see."""
    _reset_state()
    varsel.set_stop_aliases({"B2": "A"})
    r = client.post(
        "/varsel-api/journeys",
        json={"device_id": DEVICE, "from_stop": "A", "from_name": "Oslo S", "to_stop": "B2",
              "to_name": "Oslo S", "begin": "00:00", "end": "23:59",
              "days": [0, 1, 2, 3, 4, 5, 6]},
    )
    assert r.status_code == 422, r.text
    with varsel._state_lock:
        assert varsel._journeys == {}


def test_a_stored_journey_is_not_collapsed_into_itself():
    """If both ends of an existing registration resolve to one place, rewriting it would store a
    record the API rejects. It is left alone and logged instead."""
    _reset_state()
    r = client.post(
        "/varsel-api/journeys",
        json={"device_id": DEVICE, "from_stop": "A", "from_name": "Oslo S", "to_stop": "B",
              "to_name": "Lillehammer", "begin": "00:00", "end": "23:59",
              "days": [0, 1, 2, 3, 4, 5, 6]},
    )
    jid = r.json()["journey_id"]
    varsel.set_stop_aliases({"B": "A"})
    with varsel._state_lock:
        assert (varsel._journeys[jid]["from_stop"], varsel._journeys[jid]["to_stop"]) == ("A", "B")


def test_a_follower_publishes_the_aliases_without_rewriting_stored_journeys():
    """Zero-downtime U3: a follower pod loads the stop list too, so its request path canonicalizes a
    new registration, but rewriting what is STORED is the lease holder's -- N pods healing the same
    registrations would be N writers of one record."""
    _reset_state()
    try:
        r = client.post(
            "/varsel-api/journeys",
            json={"device_id": DEVICE, "from_stop": "A2", "from_name": "Oslo S", "to_stop": "B",
                  "to_name": "Lillehammer", "begin": "00:00", "end": "23:59",
                  "days": [0, 1, 2, 3, 4, 5, 6]},
        )
        jid = r.json()["journey_id"]
        varsel.set_stop_aliases({"A2": "A"}, heal=False)
        assert varsel.canonical_stop("A2") == "A", "the alias is published"
        with varsel._state_lock:
            assert varsel._journeys[jid]["from_stop"] == "A2", "but nothing stored was rewritten"
        varsel.set_stop_aliases({"A2": "A"})
        with varsel._state_lock:
            assert varsel._journeys[jid]["from_stop"] == "A"
    finally:
        varsel.set_stop_aliases({})


def test_journey_crud_and_live_match():
    _reset_state()
    payload = {
        "device_id": DEVICE,
        "from_stop": "A",
        "from_name": "Oslo S",
        "to_stop": "B",
        "to_name": "Lillehammer",
        "begin": "00:00",
        "end": "23:59",
        "days": [0, 1, 2, 3, 4, 5, 6],
    }
    r = client.post("/varsel-api/journeys", json=payload)
    assert r.status_code == 200, r.text
    created = r.json()
    jid = created["journey_id"]
    # The synthetic in-two-hours situation should show up as a live match on this journey.
    assert len(created["alerts"]) == 1
    assert created["alerts"][0]["situation_number"] == "S1"
    assert created["alerts"][0]["alertworthy"] is True

    # Validation: identical stops rejected.
    bad = client.post("/varsel-api/journeys", json={**payload, "to_stop": "A"})
    assert bad.status_code == 422

    # Validation: an empty window rejected (one over midnight is accepted: see the loader parity test).
    bad2 = client.post("/varsel-api/journeys", json={**payload, "begin": "10:00", "end": "10:00"})
    assert bad2.status_code == 422 and "begin and end must differ" in bad2.text

    # A window over midnight is registered as one journey (KIX-22), then removed so the listing
    # below is unchanged.
    night = client.post("/varsel-api/journeys", json={**payload, "begin": "22:00", "end": "01:00"})
    assert night.status_code == 200, night.text
    assert (night.json()["begin"], night.json()["end"]) == ("22:00", "01:00")
    night_id = night.json()["journey_id"]
    assert client.delete(f"/varsel-api/journeys/{night_id}?device_id={DEVICE}").status_code == 200

    listing = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()
    assert [j["journey_id"] for j in listing["journeys"]] == [jid]
    assert listing["journeys"][0]["alerts"][0]["cancel_probability"] == 0.82

    # Delete requires the owning device.
    assert client.delete(f"/varsel-api/journeys/{jid}?device_id=someone-else").status_code == 404
    assert client.delete(f"/varsel-api/journeys/{jid}?device_id={DEVICE}").status_code == 200
    assert client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"] == []


def test_the_pass_opens_one_span_per_sub_pass_carrying_only_counts(monkeypatch):
    """R16's trace half, and the span-attribute redaction rule at the call sites.

    Until this existed a dev trace showed `varsel_notify` as one opaque phase with the decision
    log's insert under it and nothing else, so "where does the pass spend its time" could only be
    answered by adding log lines. The five children are the pass's own structure: match (16-wide),
    reconcile (sequential), write wordings (16-wide), deliver (32-wide) and the decision rows.

    Two things are asserted, and the second is the one that matters more. The spans exist and nest
    under whatever the caller opened — and every attribute they carry is a COUNT from
    `tracing_setup.SPAN_ATTRIBUTE_NAMES`. A span is exported to Cloud Trace, which project IAM is
    the only gate on, and these five are opened exactly where the stop refs, the place names, the
    departure times and the wordings are.

    `varsel` must reach the tracer through an injected callable and never import `tracing_setup`
    or `main` — the seam every other capability here uses — which is what this test drives.
    """
    import tracing_setup

    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    opened: list[tuple[str, dict]] = []

    @contextmanager
    def _recorder(name, attributes=None, **kwargs):
        opened.append((name, dict(attributes or {})))
        yield None

    varsel.configure(
        impact_provider=varsel._impact_provider,
        stops_provider=varsel._stops_provider,
        span=_recorder,
    )
    try:
        client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
        client.post(
            "/varsel-api/journeys",
            json={
                "device_id": DEVICE,
                "from_stop": "A",
                "from_name": "Oslo S",
                "to_stop": "B",
                "to_name": "Lillehammer",
                "begin": "00:00",
                "end": "23:59",
                "days": [0, 1, 2, 3, 4, 5, 6],
            },
        )
        opened.clear()  # the registration's own connectivity work is not what this checks
        varsel.check_and_notify(SNAPSHOT)
    finally:
        varsel.configure(
            impact_provider=varsel._impact_provider, stops_provider=varsel._stops_provider
        )
    names = [name for name, _ in opened]
    assert names == [
        "varsel_match",
        "varsel_reconcile",
        "varsel_write_wordings",
        "varsel_deliver",
        "varsel_record_decisions",
    ], names
    for name, attributes in opened:
        assert attributes, f"{name} carries no counts, so the trace says nothing about it"
        for key, value in attributes.items():
            assert key in tracing_setup.SPAN_ATTRIBUTE_NAMES, f"{name}: {key}"
            assert isinstance(value, (int, float)), f"{name}: {key}={value!r}"


def test_an_unwired_span_seam_leaves_the_pass_exactly_as_it_was(monkeypatch):
    """The default is off, and the pass must not know the difference.

    Every seam in this module defaults to absent so an un-wired deployment is byte-for-byte the
    code before the seam existed; a tracing seam is the one where a lazy default (import the tracer
    here) would also break `varsel`'s import isolation. Driven rather than asserted in prose: the
    same cycle with no provider still pushes.
    """
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    assert varsel._span_provider is None, "_reset_state must return the seam to its off default"
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    client.post(
        "/varsel-api/journeys",
        json={
            "device_id": DEVICE,
            "from_stop": "A",
            "from_name": "Oslo S",
            "to_stop": "B",
            "to_name": "Lillehammer",
            "begin": "00:00",
            "end": "23:59",
            "days": [0, 1, 2, 3, 4, 5, 6],
        },
    )
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1


def test_notify_pushes_once_then_dedups(monkeypatch):
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    journey_response = client.post(
        "/varsel-api/journeys",
        json={
            "device_id": DEVICE,
            "from_stop": "A",
            "from_name": "Oslo S",
            "to_stop": "B",
            "to_name": "Lillehammer",
            "begin": "00:00",
            "end": "23:59",
            "days": [0, 1, 2, 3, 4, 5, 6],
        },
    )
    journey_id = journey_response.json()["journey_id"]
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    assert sent[0]["title"] == _expected_title()
    assert sent[0]["body"].startswith("Oslo S → Lillehammer\n")
    assert sent[0]["url"] == (
        f"/varsel/?journey={journey_id}&situation=S1"
    )
    assert "82 % sjanse for innstilling" in sent[0]["body"]
    assert "min forsinket" not in sent[0]["body"]
    # Second pass: already notified -> no new push.
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    # Situation ends (empty snapshot) -> notified pruned; it re-alerts if it returns.
    varsel.check_and_notify({})
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 2


# ---- brand ------------------------------------------------------------------------------------
# ?brand=none renders /varsel unbranded. The PAGE reskins itself, but a NOTIFICATION is drawn by
# the OS from what the server sends, so the brand has to survive registration and come back out in
# the payload — otherwise an unbranded install shows the Entur mark in the tray and taps through to
# the Entur-styled page, which is the whole thing the variant exists to avoid.


def _register_journey(device: str) -> str:
    response = client.post(
        "/varsel-api/journeys",
        json={
            "device_id": device,
            "from_stop": "A",
            "from_name": "Oslo S",
            "to_stop": "B",
            "to_name": "Lillehammer",
            "begin": "00:00",
            "end": "23:59",
            "days": [0, 1, 2, 3, 4, 5, 6],
        },
    )
    return response.json()["journey_id"]


def test_an_unbranded_device_is_pushed_its_own_icon_and_url(monkeypatch):
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post(
        "/varsel-api/devices",
        json={"device_id": DEVICE, "subscription": SUBSCRIPTION, "brand": "none"},
    )
    journey_id = _register_journey(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    assert sent[0]["icon"] == "/varsel/icons/pwa-192-none.png"
    # Tapping through has to land back on the unbranded page, or the notification is neutral and
    # the app it opens is not.
    assert sent[0]["url"] == (
        f"/varsel/?brand=none&journey={journey_id}&situation=S1"
    )
    # The WORDING is brand-independent on purpose: it is what /historikk records, and text that
    # varied by variant would split every wording comparison along a second axis.
    assert sent[0]["title"] == _expected_title()
    assert sent[0]["body"].startswith("Oslo S → Lillehammer\n")
    assert "82 % sjanse for innstilling" in sent[0]["body"]


def test_a_device_that_never_named_a_brand_is_entur(monkeypatch):
    """The default is load-bearing, not cosmetic: every device registered before brands existed has
    a state record with no `brand` key at all, and prd's state blob survives the deploy that adds
    this. Those must keep getting the Entur icon rather than a missing one."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    # Simulate a record written before the field existed, which is what a restored blob looks like.
    with varsel._state_lock:
        varsel._devices[DEVICE].pop("brand", None)
    journey_id = _register_journey(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    assert sent[0]["icon"] == "/varsel/icons/pwa-192.png"
    assert sent[0]["url"] == (
        f"/varsel/?journey={journey_id}&situation=S1"
    )


def test_a_brand_this_server_cannot_draw_falls_back_rather_than_404ing(monkeypatch):
    """A newer PWA build naming a brand this deployment has not shipped yet must still get a
    working notification: an unknown slug picked straight out of _BRAND_ASSETS would KeyError on
    the poller thread and take the whole cycle's alerting with it."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    res = client.post(
        "/varsel-api/devices",
        json={"device_id": DEVICE, "subscription": SUBSCRIPTION, "brand": "vy"},
    )
    assert res.status_code == 200
    _register_journey(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    assert sent[0]["icon"] == "/varsel/icons/pwa-192.png"


def test_reopening_under_another_brand_moves_the_devices_notifications(monkeypatch):
    """Registration is an upsert, and the brand rides along — a traveller who installed the Entur
    variant and later opens ?brand=none should not keep being notified in the old one."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post(
        "/varsel-api/devices",
        json={"device_id": DEVICE, "subscription": SUBSCRIPTION, "brand": "entur"},
    )
    created = varsel._devices[DEVICE]["created_ts"]
    client.post(
        "/varsel-api/devices",
        json={"device_id": DEVICE, "subscription": SUBSCRIPTION, "brand": "none"},
    )
    assert varsel._devices[DEVICE]["brand"] == "none"
    assert varsel._devices[DEVICE]["created_ts"] == created, "an upsert must not reset the age"
    _register_journey(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert sent[0]["icon"] == "/varsel/icons/pwa-192-none.png"


def test_the_test_push_carries_the_brand_too(monkeypatch):
    """The test push is how a traveller confirms the install works, so it is the first notification
    they ever see — showing the Entur mark there would give the variant away immediately."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post(
        "/varsel-api/devices",
        json={"device_id": DEVICE, "subscription": SUBSCRIPTION, "brand": "none"},
    )
    assert client.post("/varsel-api/test", json={"device_id": DEVICE}).status_code == 200
    assert sent[0]["icon"] == "/varsel/icons/pwa-192-none.png"
    assert sent[0]["url"] == "/varsel/?brand=none"


def test_the_brand_survives_a_state_reload():
    """State is persisted to a blob and restored after a redeploy; a brand that did not survive it
    would silently revert every unbranded install to Entur on the next deploy."""
    _reset_state()
    client.post(
        "/varsel-api/devices",
        json={"device_id": DEVICE, "subscription": SUBSCRIPTION, "brand": "none"},
    )
    blob = varsel._serialize_state()
    with varsel._state_lock:
        varsel._devices.clear()
    varsel._apply_state(blob)
    assert varsel._devices[DEVICE]["brand"] == "none"


def test_a_push_endpoint_off_the_known_push_services_is_refused_and_never_dialled():
    """SSRF: the server POSTs to the client-supplied endpoint, so only https URLs on the browser
    push services are accepted -- at registration (422) and again at send (no socket opened)."""
    import pywebpush

    _reset_state()
    keys = {"p256dh": "k", "auth": "a"}
    for endpoint in (
        "http://fcm.googleapis.com/x",  # not https
        "https://10.0.0.1:8080/x",  # internal address
        "https://localhost/x",
        "https://evil.example/x",  # arbitrary host
        "https://fcm.googleapis.com@evil.example/x",  # userinfo
        "https://evil.example\\@fcm.googleapis.com/x",  # backslash parser differential
        "https://fcm.googleapis.com:8080/x",  # port
        "https://fcm.googleapis.com.evil.example/x",  # suffix trick
        "https://fcm.googleapis.com/x\nHost: evil",  # whitespace
    ):
        r = client.post(
            "/varsel-api/devices",
            json={"device_id": DEVICE, "subscription": {"endpoint": endpoint, "keys": keys}},
        )
        assert r.status_code == 422, (endpoint, r.status_code)
    assert DEVICE not in varsel._devices
    for endpoint in (
        "https://fcm.googleapis.com/fcm/send/abc:APA91b-_x",
        "https://updates.push.services.mozilla.com/wpush/v2/gAAAAA",
        "https://wns2-db5p.notify.windows.com/w/?token=BQYAAAB%2b%2f",
        "https://web.push.apple.com/QGx_y-z",
    ):
        assert varsel.push_endpoint_allowed(endpoint), endpoint

    # A record that predates the check (or came in by import) is refused at send, never dialled.
    dialled = []
    before = pywebpush.webpush
    pywebpush.webpush = lambda **kwargs: dialled.append(kwargs)
    try:
        result, detail = varsel._send_push({"endpoint": "http://10.0.0.1/x"}, {"title": "t"})
    finally:
        pywebpush.webpush = before
    assert result == "error" and dialled == []
    assert detail["status"] is None and "refused endpoint" in detail["body"]


def test_push_titles_carry_the_environment_on_non_prod(monkeypatch):
    """Both push kinds, alert and test: a dev push and a prd push arrive in the same tray under the
    same app name (one manifest, every environment), so the title is the only place that can say
    which deployment sent it. Prefixed, because phones truncate titles on the right."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register_matching_journey()
    with _deployed_as("ent-smartavvik-dev"):
        varsel.check_and_notify(SNAPSHOT)
        assert client.post("/varsel-api/test", json={"device_id": DEVICE}).status_code == 200
    assert [p["title"] for p in sent] == [
        _expected_title(prefix="[dev] "),
        "[dev] Varsler er aktivert",
    ]
    assert "[dev]" not in sent[0]["body"]  # the tag belongs in the title, not in the wording


def _register_matching_journey():
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    client.post(
        "/varsel-api/journeys",
        json={
            "device_id": DEVICE, "from_stop": "A", "from_name": "Oslo S",
            "to_stop": "B", "to_name": "Lillehammer",
            "begin": "00:00", "end": "23:59", "days": [0, 1, 2, 3, 4, 5, 6],
        },
    )


JOURNEY_BODY = {
    "from_stop": "A", "from_name": "Oslo S", "to_stop": "B", "to_name": "Lillehammer",
    "begin": "00:00", "end": "23:59", "days": [0, 1, 2, 3, 4, 5, 6],
}


def _register(device_id, **overrides):
    client.post(
        "/varsel-api/devices", json={"device_id": device_id, "subscription": SUBSCRIPTION}
    )
    r = client.post(
        "/varsel-api/journeys", json={"device_id": device_id, **JOURNEY_BODY, **overrides}
    )
    assert r.status_code == 200, r.text
    return r.json()["journey_id"]


def _seed_definitions(n: int) -> None:
    """`n` distinct journey definitions, written straight into the store.

    Straight in rather than through `POST /varsel-api/journeys`, for two reasons a heartbeat test
    cares about: that route renders the card, so it matches on the REQUEST path and would double
    every count a test takes off the poller's pass; and at the hundreds of definitions these
    heartbeat scenarios need, the round trips are most of the run time.

    Each gets its own `begin`, so each is its own `journey_key` -- which is what the pass chunks.
    """
    for i in range(n):
        device = f"{DEVICE}-seed-{i:04d}"
        varsel._devices[device] = {
            "subscription": SUBSCRIPTION, "created_ts": "2026-01-01T00:00:00+00:00"
        }
        varsel._journeys[f"seed-{i:04d}"] = {
            "device_id": device, "from_stop": "A", "to_stop": "B",
            "begin": f"{i % 24:02d}:{(i // 24) % 60:02d}", "end": "23:59",
            "days": [0, 1, 2, 3, 4, 5, 6], "created_ts": "2026-01-01T00:00:00+00:00",
        }


def _count_provider_calls(monkeypatch):
    """Wrap the impact provider so a test can count how many times it is consulted."""
    calls = []
    real = varsel._impact_provider

    def counting(**kw):
        calls.append(kw)
        return real(**kw)

    monkeypatch.setattr(varsel, "_impact_provider", counting)
    return calls


def test_same_journey_on_two_devices_shares_one_impact_call_and_one_message(monkeypatch):
    """R6: two devices watching the same trip get identical text, computed once."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    written = []

    def fake_write(alert, *, journey_key, message_input, **_):
        written.append(journey_key)
        return "Signalfeil ved Asker. Ta R10 kl 08:14 i stedet."

    monkeypatch.setattr(varsel, "_write_message", fake_write)
    provider_calls = _count_provider_calls(monkeypatch)

    _register("dev-first-0001")
    _register("dev-second-002")
    provider_calls.clear()  # registration itself renders each journey; count only the notify pass

    varsel.check_and_notify(SNAPSHOT)

    assert len(sent) == 2, "both devices must be notified"
    assert _wording(sent[0]) == _wording(sent[1]) == "Signalfeil ved Asker. Ta R10 kl 08:14 i stedet."
    assert len(written) == 1, "one written message per journey definition, not per device"
    # No window is scored twice. (A journey can legitimately span more than one window -- today's
    # and tomorrow's -- so the claim is "no duplicated work", not "exactly one call".)
    distinct = {tuple(sorted(kw.items(), key=str)) for kw in provider_calls}
    assert len(provider_calls) == len(distinct), (
        f"{len(provider_calls)} impact calls for {len(distinct)} distinct windows -- "
        "the second device re-drove work the first had already done"
    )


def test_different_journeys_are_computed_separately(monkeypatch):
    """The compute cache keys on the journey definition — different trips must not share it."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)
    provider_calls = _count_provider_calls(monkeypatch)

    _register("dev-first-0001")  # 00:00-23:59
    _register("dev-second-002", begin="06:00", end="10:00")
    provider_calls.clear()

    varsel.check_and_notify(SNAPSHOT)
    starts = {kw["window_start"].astimezone(_OSLO).strftime("%H:%M") for kw in provider_calls}
    assert "00:00" in starts and "06:00" in starts, (
        f"both journey definitions must be scored; saw window starts {sorted(starts)}"
    )


def test_dedup_is_per_device_not_per_journey_definition(monkeypatch):
    """The KTD7 trap: sharing the dedup key would let the first device silently suppress the rest."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)

    first = _register("dev-first-0001")
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    # A second device registers the identical journey after the first was already notified.
    _register("dev-second-002")
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 2, "the second device must still get its own first push"
    # ...and neither is pushed twice.
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 2
    assert any(k.startswith(first) for k in varsel._notified)


def test_message_failure_falls_back_to_the_deterministic_body(monkeypatch):
    """A failing message writer costs wording, never the notification."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)

    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    assert "82 % sjanse for innstilling" in sent[0]["body"]


def test_message_writer_exception_is_contained(monkeypatch):
    """_write_message swallows everything, but assert the notify path survives a raiser too."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")

    def boom(alert, *, journey_key, message_input, **_):
        raise RuntimeError("Vertex exploded")

    monkeypatch.setattr(varsel, "_write_message", boom)
    _register(DEVICE)
    try:
        varsel.check_and_notify(SNAPSHOT)
    except RuntimeError:
        raise AssertionError("a message-writer failure must not break the notify pass") from None
    assert len(sent) == 1, "the push still goes out with the deterministic wording"


def test_llm_call_cap_is_respected(monkeypatch):
    """With the cap at 1 and two alerting journeys, one gets written text and both are pushed."""
    _reset_state()
    _use_snapshot(SNAPSHOT_TWO_PAIRS)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(varsel, "_MAX_LLM_CALLS_PER_CYCLE", 1)
    written = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, *, journey_key, message_input, **_: (
            written.append(journey_key) or "Skrevet melding."
        ),
    )

    _register("dev-first-0001")
    # A DIFFERENT PLACE PAIR, which since KTD9 (2026-09-12) is what "does not share the first one's
    # message cache" means. A second WINDOW on the same corridor used to be a second cache entry and
    # is now the same one -- so written under it this read "one call, two identical bodies", which
    # is the sharing working rather than the cap. The same train serves both pairs
    # (`SNAPSHOT_TWO_PAIRS`), so the cap still has two candidates to choose between.
    _register("dev-second-002", to_stop="C", to_name="Hamar")
    varsel.check_and_notify(SNAPSHOT_TWO_PAIRS)

    assert len(written) == 1, "the cap must bound written messages per cycle"
    assert len(sent) == 2, "both journeys are still pushed"
    bodies = sorted(_wording(p) for p in sent)
    assert bodies[0] != bodies[1], "one written, one deterministic"


def test_a_message_that_cannot_be_written_is_not_retried_forever(monkeypatch):
    """A write that fails for a payload-dependent reason fails the same way every tick. Without a
    give-up point the poller re-issues it every 60 s for the situation's whole life (~720 calls),
    each one burning a slot from the per-cycle cap that a journey which WOULD have succeeded cannot
    then use — and none of it can change anything, because the push already went out with the
    deterministic wording on the first tick.
    """
    _reset_state()
    sent = []
    monkeypatch.setattr(
        varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent"
    )
    attempts = []

    def rejected(*a, outcome=None, **k):
        # The model WAS asked and what came back was unusable for this input. Since 2026-08-22 the
        # stub has to say so: a bare None now means "no backend was asked", which charges nothing.
        attempts.append(1)
        if outcome is not None:
            outcome["status"] = "rejected"

    monkeypatch.setattr(varsel, "_write_message", rejected)
    _register(DEVICE)

    for _ in range(10):  # ten poller cycles on the same live situation
        varsel.check_and_notify(SNAPSHOT)

    assert len(attempts) == varsel._MAX_MESSAGE_ATTEMPTS, (
        f"expected the write to be abandoned after {varsel._MAX_MESSAGE_ATTEMPTS} attempts, "
        f"got {len(attempts)}"
    )
    assert len(sent) == 1, "the push still went out once, with the deterministic wording"


def test_a_transient_failure_does_not_spend_the_payload_retry_budget(monkeypatch):
    """The 2026-08-22 fix, and the measurement that forced it.

    A timeout or a 429 says nothing about the payload, but every `None` used to charge the same
    counter — so three bad minutes at Vertex retired a subject's wording for the situation's whole
    12 h life. Measured in prd over the 14 days to 2026-08-21: of the subjects that ever reached
    `attempts_exhausted`, the statuses preceding it were **290 `error` and zero `rejected` or
    `ungrounded`**. The budget meant for hopeless payloads was, in practice, spent entirely on
    transient failures — while 55 % of subjects that hit an error went on to succeed later.
    """
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    for failure_status in ("error", "truncated"):
        _reset_state()
        calls = []

        def transient(
            *a, outcome=None, _calls=calls, _failure_status=failure_status, **k
        ):
            _calls.append(1)
            if outcome is not None:
                outcome["status"] = _failure_status

        monkeypatch.setattr(varsel, "_write_message", transient)
        _register(DEVICE)

        for _ in range(6):
            varsel.check_and_notify(SNAPSHOT)

        assert len(calls) == 6, (
            f"{failure_status} spent the payload budget and stopped after {len(calls)} retries"
        )


def test_a_transient_failure_is_still_bounded_by_its_own_budget(monkeypatch):
    """Not charging the payload counter must not mean retrying forever. Each transient failure is a
    real call and a real slot from `_MAX_LLM_CALLS_PER_CYCLE`, so a subject failing every cycle for
    12 h would spend ~240 of them — the starvation the give-up rule exists to prevent, just wearing
    a different hat."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    calls = []

    def transient(*a, outcome=None, **k):
        calls.append(1)
        if outcome is not None:
            outcome["status"] = "error"

    monkeypatch.setattr(varsel, "_write_message", transient)
    _register(DEVICE)

    for _ in range(varsel._MAX_TRANSIENT_ATTEMPTS + 5):
        varsel.check_and_notify(SNAPSHOT)

    assert len(calls) == varsel._MAX_TRANSIENT_ATTEMPTS, (
        f"expected {varsel._MAX_TRANSIENT_ATTEMPTS} transient attempts, got {len(calls)}"
    )
    statuses = {k[1]: v.get("status") for k, v in varsel._message_meta.items()}
    assert statuses.get("S1") == "transient_exhausted", (
        f"a transient give-up must not be filed as a verdict on the payload: {statuses}"
    )


def test_a_success_clears_the_transient_count(monkeypatch):
    """A subject that recovers must not still be retired by errors it has demonstrably outlived --
    which is the 55 % of prd's errored subjects that went on to succeed."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    fail = {"on": True}
    calls = []

    def flaky(*a, outcome=None, **k):
        calls.append(1)
        if fail["on"]:
            if outcome is not None:
                outcome["status"] = "error"
            return None
        if outcome is not None:
            outcome["status"] = "ok"
        return "Skrevet til slutt."

    monkeypatch.setattr(varsel, "_write_message", flaky)
    _register(DEVICE)

    for _ in range(varsel._MAX_TRANSIENT_ATTEMPTS - 1):
        varsel.check_and_notify(SNAPSHOT)
    fail["on"] = False
    varsel.check_and_notify(SNAPSHOT)  # the cycle that finally works

    assert not varsel._message_errors, "the error count survived a success"
    # And the subject is genuinely writable again rather than one failure from being retired.
    with varsel._state_lock:
        varsel._messages.clear()
    fail["on"] = True
    before = len(calls)
    for _ in range(3):
        varsel.check_and_notify(SNAPSHOT)
    assert len(calls) == before + 3, "the budget was not actually reset by the success"


def test_generation_being_off_does_not_spend_the_retry_budget(monkeypatch):
    """A cycle that asks no backend must not cost a retry.

    `_write_message` returns None on several paths that never reach a model — generation switched
    off, or every backend latched off after a 404 — and the caller spends an attempt on any None. So
    three such cycles used to exhaust a situation permanently: when `llm_message._LATCH_TTL` expired
    30 minutes later and a backend came back, the situation was already at `_MAX_MESSAGE_ATTEMPTS`
    and was never offered to the writer again for its whole life. In prd that silently thins the
    written-but-withheld population the rollout is judged on.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)

    monkeypatch.setattr(varsel, "_generation_enabled", lambda: False)
    for _ in range(5):  # five cycles with nothing to ask
        varsel.check_and_notify(SNAPSHOT)
    assert not varsel._message_attempts, "no backend was reached, so no attempt may be spent"

    # The backend comes back. The situation must still be offered to the writer.
    written = []
    monkeypatch.setattr(varsel, "_generation_enabled", lambda: True)
    monkeypatch.setattr(
        varsel, "_write_message", lambda *a, **k: written.append(1) or "Toget er innstilt."
    )
    varsel.check_and_notify(SNAPSHOT)
    assert written, "a recovered backend must still get to write this situation's wording"


def test_a_failed_rewrite_keeps_the_previous_snapshots_wording(monkeypatch):
    """Every rebuild re-words every alerting train (the snapshot is in the key), so a transient
    Vertex failure used to drop a card back to the template although the previous snapshot's text
    was still cached. It must now borrow that text -- only for the SAME advice, only within
    `_KEEP_PREVIOUS_WORDING_FOR` -- count as `error_covered`, and still charge the error budget."""
    import types

    import llm_message

    _reset_state()
    calls = []
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)
    monkeypatch.setattr(
        llm_message,
        "write_message_detailed",
        lambda message_input, **kw: calls.append(kw)
        or llm_message.MessageResult(None, provider="gemini", model="g", status="error"),
    )
    alert = types.SimpleNamespace(situation_number="S1")
    advice = (("A", "B"), "S1", "2026-10-12T08:59:00+00:00", False, False, None, "v1")
    old = advice + ("2026-10-12T08:50:00+00:00",)
    now = advice + ("2026-10-12T08:52:00+00:00",)
    varsel._messages[old] = "Tog R14 kan bli 30-54 min forsinket."
    varsel._message_meta[old] = {"status": "ok", "provider": "gemini", "message_input": {"x": 1}}

    outcome = {}
    text = varsel._write_message(alert, journey_key="j", message_input={"x": 2}, message_key=now, outcome=outcome)
    assert text == "Tog R14 kan bli 30-54 min forsinket."
    assert outcome["status"] == varsel._KEPT_PREVIOUS
    assert calls[-1]["covered"] is True
    assert varsel._message_meta[now] == {"status": "ok_cached", "provider": "gemini", "message_input": {"x": 1}}

    # Other advice (a different alternative) is never covered, and neither is a stale snapshot.
    other = advice[:5] + (("alt",), "v1", "2026-10-12T08:52:00+00:00")
    assert varsel._write_message(alert, journey_key="j", message_input={"x": 2}, message_key=other) is None
    assert calls[-1]["covered"] is False
    late = advice + ("2026-10-12T09:01:00+00:00",)
    assert varsel._previous_wording(late) is None, "older than _KEEP_PREVIOUS_WORDING_FOR"
    naive = advice + ("2026-10-12T08:52:00",)  # cannot be compared with an aware key: no raise
    assert varsel._previous_wording(naive) is None
    _reset_state()


def test_a_cached_wording_is_recorded_beside_a_fresh_template(monkeypatch):
    """The `ok_cached` trap, pinned: the two wordings on that row describe different cycles.

    `message_llm` is reused from the cycle that wrote it, while `message_deterministic` is rebuilt
    from THIS cycle's input every time. So on an `ok_cached` row the pair is not a same-input
    comparison, which is why message_wording_comparison.sql filters on `message_status = 'ok'`.
    Documented in three places and, until now, asserted in none.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    _log_every_cycle(monkeypatch)  # two cycles one second apart: see the helper
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(
        llm_message,
        "write_message_detailed",
        lambda message_input, **kw: llm_message.MessageResult(
            "Skrevet i forrige syklus.", provider="gemini", model="g", status="ok"
        ),
    )
    _register(DEVICE)

    varsel.check_and_notify(SNAPSHOT)
    first = [r for r in log.rows if r["message_status"] == "ok"]
    assert first, "the first cycle writes the wording"

    varsel.check_and_notify(SNAPSHOT)  # same live situation, wording served from cache
    cached = [r for r in log.rows if r["message_status"] == "ok_cached"]
    assert cached, "the second cycle reuses it rather than re-asking"
    row = cached[-1]
    assert row["message_llm"] == "Skrevet i forrige syklus.", (
        "the cached row still records the model's wording"
    )
    assert row["message_deterministic"], "and a template wording rebuilt this cycle beside it"
    assert row["message_deterministic"] != row["message_llm"], (
        "the two describe different cycles' inputs -- the reason 'ok' is the same-input filter"
    )


def test_a_written_message_clears_the_failure_count(monkeypatch):
    """The give-up counter must not leak across a recovery: a transient failure followed by a
    success has to leave the journey able to be re-written for the next situation.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        return None if len(calls) == 1 else "Skrevet melding."

    monkeypatch.setattr(varsel, "_write_message", flaky)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)  # fails
    varsel.check_and_notify(SNAPSHOT)  # succeeds
    assert not varsel._message_attempts, "a success must clear the count, not leave it at 1"

    varsel.check_and_notify(SNAPSHOT)  # cached now -- no third call
    assert len(calls) == 2


def test_a_message_written_about_another_train_is_not_shown(monkeypatch):
    """Both caches outlive the train they describe: they are pruned when the SITUATION ends (up to
    its 12 h window), while the alert underneath is re-scored every tick and catchable_after walks
    departed trains out of the result. Keyed on (journey, situation) alone, a message written at
    06:05 about the 07:52 train still headed the card at 08:40, above a freshly computed line about
    the 09:12 one. The key carries the departure so that cannot happen.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: "Om det tidligere toget.")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert len(varsel._messages) == 1
    stale_key = next(iter(varsel._messages))

    # Same pair, same situation, a LATER train: the cached text must not be attached to it. Slot 2
    # is the departure in KTD9's key; everything after it (cancelled, tomorrow, the alternative's
    # identity, the prompt version) has to be carried across unchanged or the miss would be about
    # the wrong element.
    later = (*stale_key[:2], "2099-01-01T06:00:00+00:00", *stale_key[3:])
    varsel._messages[later] = varsel._messages.pop(stale_key)
    r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    alerts = r.json()["journeys"][0]["alerts"]
    assert alerts and alerts[0]["message"] is None, (
        "text written about a different departure must not head this alert"
    )


def test_a_departed_alternative_is_not_offered(monkeypatch):
    """A stale alternative is worse than none: it advises catching a train that has already left."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    journey = next(iter(varsel._journeys.values()))
    key = varsel._subject_key(varsel._pair(journey), varsel.match_journey(journey)[0])
    gone = alternatives.AlternativeJourney(
        departure_time=datetime.now(UTC) - timedelta(hours=1),
        arrival_time=datetime.now(UTC) - timedelta(minutes=20),
        duration_min=40, minutes_saved=15, legs=[],
    )
    varsel._alternatives[key] = gone
    alerts = client.get("/varsel-api/journeys", params={"device_id": DEVICE}).json()[
        "journeys"][0]["alerts"]
    assert alerts and alerts[0]["alternative_journey"] is None


def test_journey_listing_carries_the_pushed_message(monkeypatch):
    """The in-app list says exactly what the push said — read from cache, not re-written."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(
        varsel, "_write_message", lambda *a, **k: "Toget er mest sannsynlig innstilt."
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    assert r.status_code == 200
    alerts = r.json()["journeys"][0]["alerts"]
    assert alerts and alerts[0]["message"] == "Toget er mest sannsynlig innstilt."


def test_the_journey_card_honours_the_delivery_switch(monkeypatch):
    """The card is the OTHER traveller-facing surface, and the one an implementer forgets.

    Since 2026-08-07 the wording is written whenever a backend can be tried, and VARSEL_LLM_ENABLED
    only decides which of the two already-written wordings the traveller gets. Gate the push and
    not this read and prd's card silently starts showing LLM prose the push it sits beside does not
    carry -- a difference nobody would see in a test, because the push assertions would all still
    hold. `message: null` is the state the PWA already renders (it is what "no message yet" has
    always looked like), so delivery-off needs no frontend change.
    """
    import llm_message

    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(
        varsel, "_write_message", lambda *a, **k: "Toget er mest sannsynlig innstilt."
    )
    monkeypatch.setattr(llm_message, "delivery_enabled", lambda: False)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    assert varsel._messages, (
        "generation does not depend on delivery any more: the wording is still written and cached, "
        "which is what U3 records beside the sent one"
    )
    alerts = client.get("/varsel-api/journeys", params={"device_id": DEVICE}).json()[
        "journeys"][0]["alerts"]
    assert alerts and alerts[0]["message"] is None, (
        "with delivery off the card must not show a wording the push did not carry"
    )


def test_journey_listing_omits_the_internal_impact_reference():
    """Alert.impact is a working reference for the message writer, not part of the contract."""
    _reset_state()
    _register(DEVICE)
    r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    alerts = r.json()["journeys"][0]["alerts"]
    assert alerts, "the synthetic snapshot should produce a live match"
    assert "impact" not in alerts[0]


# ---- the alert-decision log -------------------------------------------------------------------
# A situation that matches the same journey but scores well under every operator's threshold, so a
# cycle produces one alerting and one non-alerting decision.
SNAPSHOT_MIXED = {
    "S1": SNAPSHOT["S1"],
    "S2": [
        FakeCall("t2", "A", 1, DEP + timedelta(minutes=10), situation_number="S2",
                 line="VYG:Line:R11", summary="Kort innstilling", p_cancel=0.02,
                 p_impact_dep=0.10),
        FakeCall("t2", "B", 5, None, situation_number="S2", line="VYG:Line:R11",
                 aimed_arr=DEP + timedelta(minutes=50)),
    ],
}


# TWO disrupted departures on one registered journey, each with its own SX message: the shape
# `one_alert_per_train` keeps as two cards and loop 2 delivers as two pushes. Both clear the rail
# gate, and t3 is deliberately the MILDER of the two so a test can tell "the writer served the worst
# train" apart from "the writer served the train that was about to be pushed".
SNAPSHOT_TWO_DISRUPTED = {
    "S1": SNAPSHOT["S1"],
    "S3": [
        FakeCall("t3", "A", 1, DEP + timedelta(minutes=20), situation_number="S3",
                 line="VYG:Line:R11", summary="Solnedgang i sporvekselen", p_cancel=0.40,
                 p_impact_dep=0.75),
        FakeCall("t3", "B", 5, None, situation_number="S3", line="VYG:Line:R11",
                 summary="Solnedgang i sporvekselen", aimed_arr=DEP + timedelta(minutes=60)),
    ],
}


# The 2026-08-05 report: two SX messages about ONE departure. Same journey (t1), same boarding call,
# scored independently under each situation -- which is exactly why the two readings differ (0.90 vs
# 0.87) and why the card showed "91 %" and "87 %" for one train, one box apart.
SNAPSHOT_TWO_NOTICES = {
    "S1": SNAPSHOT["S1"],
    "S2": [
        FakeCall("t1", "A", 1, DEP, situation_number="S2", summary="Innstilt Drammen–Skøyen",
                 p_cancel=0.78, p_impact_dep=0.87, report_type="INCIDENT"),
        FakeCall("t1", "B", 5, None, situation_number="S2", summary="Innstilt Drammen–Skøyen",
                 aimed_arr=DEP + timedelta(minutes=40)),
    ],
}


def test_two_notices_about_one_train_are_one_card():
    """One departure, one box. Both situations are real and both hit this trip, but the traveller
    has one train to catch -- and two boxes meant two different percentages for it."""
    _reset_state()
    _use_snapshot(SNAPSHOT_TWO_NOTICES)
    _register(DEVICE)

    alerts = client.get(
        "/varsel-api/journeys", params={"device_id": DEVICE}
    ).json()["journeys"][0]["alerts"]
    assert len(alerts) == 1
    # The survivor is the more severe reading, not whichever situation was iterated first.
    assert alerts[0]["situation_number"] == "S1"
    assert alerts[0]["impact_probability"] == 0.9


# The two populations on one journey. `n1`/`n2` are calls NO SX message named (predict_calls.sql's
# `nosx` branch, 3/4 of the timetable), scored by the models alone and cut at 0.85; `S2` is an
# operator-published one that scores well under the rail gate of 0.65. Only the no-SX pair is
# gated on the card -- and only the sub-threshold half of it.
SNAPSHOT_NO_SX = {
    "S1": SNAPSHOT["S1"],
    "S2": SNAPSHOT_MIXED["S2"],
    "KIX:NoSituation:n1": [
        FakeCall("n1", "A", 1, DEP + timedelta(minutes=5), situation_number="KIX:NoSituation:n1",
                 line="VYG:Line:R12", summary="Mulig avvik", has_situation=False,
                 p_cancel=0.03, p_impact_dep=0.40),
        FakeCall("n1", "B", 5, None, situation_number="KIX:NoSituation:n1", line="VYG:Line:R12",
                 summary="Mulig avvik", has_situation=False,
                 aimed_arr=DEP + timedelta(minutes=45)),
    ],
    "KIX:NoSituation:n2": [
        FakeCall("n2", "A", 1, DEP + timedelta(minutes=15), situation_number="KIX:NoSituation:n2",
                 line="VYG:Line:R13", summary="Mulig avvik", has_situation=False,
                 p_cancel=0.55, p_impact_dep=0.92),
        FakeCall("n2", "B", 5, None, situation_number="KIX:NoSituation:n2", line="VYG:Line:R13",
                 summary="Mulig avvik", has_situation=False,
                 aimed_arr=DEP + timedelta(minutes=55)),
    ],
}


def test_a_mulig_avvik_card_needs_the_push_threshold_a_published_one_does_not():
    """A no-SX match reaches the card only once it would have been pushed.

    Every call a situation named produces a card whether or not it crosses the gate, because there
    is an operator message on it to read. A call NO situation named produces one only if it clears
    its own (higher) bar: with nothing published behind it the card is the model's numbers and
    nothing else, and every departure on the journey qualifies as a match -- so a quiet morning
    filled the page with "Mulig avvik" cards quoting a few minutes of typical delay and buried the
    disruption worth reading.
    """
    _reset_state()
    _use_snapshot(SNAPSHOT_NO_SX)
    _register(DEVICE)

    alerts = client.get(
        "/varsel-api/journeys", params={"device_id": DEVICE}
    ).json()["journeys"][0]["alerts"]
    shown = {a["situation_number"] for a in alerts}
    assert "KIX:NoSituation:n2" in shown, "0.92 clears the no-SX cut of 0.85"
    assert "KIX:NoSituation:n1" not in shown, "0.40 does not, and has no message to read"
    # Unchanged for anything an operator published: S2 is under the 0.65 rail gate and still shows.
    assert {"S1", "S2"} <= shown
    assert not next(a for a in alerts if a["situation_number"] == "S2")["alertworthy"]


def test_the_card_filter_never_reaches_the_decision_log_or_the_matcher():
    """Display only. `match_journey` still returns the sub-threshold no-SX match, because those
    rows are the lead-time series /historikk measures recall on -- a match that stayed under the
    gate is exactly what a `miss` is made of."""
    _reset_state()
    _use_snapshot(SNAPSHOT_NO_SX)
    _register(DEVICE)

    with varsel._state_lock:
        rec = next(iter(varsel._journeys.values()))
    matched = {a.situation_number for a in varsel.match_journey(rec)}
    assert "KIX:NoSituation:n1" in matched


def test_two_notices_about_two_different_trains_stay_two_cards():
    """The collapse is per departure, not per journey: two trains is still two things to know."""
    _reset_state()
    _use_snapshot(SNAPSHOT_MIXED)  # t1 under S1, t2 under S2
    _register(DEVICE)

    alerts = client.get(
        "/varsel-api/journeys", params={"device_id": DEVICE}
    ).json()["journeys"][0]["alerts"]
    assert {a["situation_number"] for a in alerts} == {"S1", "S2"}


def test_two_notices_about_one_train_are_one_push(monkeypatch):
    """Same defect on the lock screen, one worse: two notifications a minute apart saying the same
    thing about one departure with different numbers."""
    _reset_state()
    _use_snapshot(SNAPSHOT_TWO_NOTICES)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT_TWO_NOTICES)

    assert len(sent) == 1


def test_every_train_a_cycle_pushes_about_gets_its_own_wording(monkeypatch):
    """One wording per TRAIN, because that is what loop 2 delivers (2026-08-21).

    The writing pass used to serve `next(a for a in alerts if a.alertworthy)` -- one train per
    journey -- while delivery pushes per train. So a second disrupted departure went to the lock
    screen with the template while the first carried the model's prose: 604 of dev's 844 pushes over
    14 days, 83 % of everything travellers actually received, filed under
    `message_status = 'not_selected'`.
    """
    _reset_state()
    _use_snapshot(SNAPSHOT_TWO_DISRUPTED)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")

    def fake_write(alert, *, journey_key, message_input, **_):
        return f"Skrevet om {alert.situation_number}."

    monkeypatch.setattr(varsel, "_write_message", fake_write)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT_TWO_DISRUPTED)

    assert len(sent) == 2, "two disrupted trains is two pushes"
    # The point of the fix: BOTH bodies are written prose. Before it the milder train's push carried
    # the deterministic wording, which names the train and quotes the numbers but is not this text.
    assert sorted(_wording(p) for p in sent) == ["Skrevet om S1.", "Skrevet om S3."]


def test_the_writing_budget_follows_the_push_not_the_severity(monkeypatch):
    """Spend it where it can still change what somebody sees.

    Alert-worthy trains are re-scored every tick and run p50 3 / p90 12 per journey-cycle on dev,
    but `_notified` means each reaches a phone once, so PUSHES run p90 1 and 88 % of cycles push
    none at all. Writing for every alert-worthy train would therefore spend a bounded budget
    re-wording trains nobody will be told about again -- and starve the one that is about to be.
    """
    _reset_state()
    written = []

    def fake_write(alert, *, journey_key, message_input, **_):
        written.append(alert.situation_number)
        return f"Skrevet om {alert.situation_number}."

    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", fake_write)
    _register(DEVICE)

    # Cycle 1 knows only about the worst train, and notifies the device about it.
    _use_snapshot(SNAPSHOT)
    varsel.check_and_notify(SNAPSHOT)
    assert written == ["S1"]

    # Forget the cached wording, exactly as _reconcile_caches does when a subject eases off below
    # the gate. Without this the assertion below would hold for the wrong reason -- S1 would be
    # skipped as `ok_cached` whether or not the selection had improved.
    with varsel._state_lock:
        varsel._messages.clear()
    written.clear()

    # Cycle 2 adds a MILDER second train. S1 is more severe and would win any severity-ordered
    # pick, but the device has already been notified about it: no push is coming, and its wording
    # can no longer reach anybody. S3's can.
    _use_snapshot(SNAPSHOT_TWO_DISRUPTED)
    varsel.check_and_notify(SNAPSHOT_TWO_DISRUPTED)

    assert written == ["S3"], (
        "the budget went to the most severe train rather than the one about to be pushed"
    )


# Two disrupted trains where severity and departure DISAGREE: the sooner train is the milder one.
# Every other multi-train fixture here has the worst train leaving first, so it cannot tell an
# ordering by severity apart from an ordering by departure — which is the whole question below.
SNAPSHOT_SOONER_TRAIN_IS_MILDER = {
    "S3": SNAPSHOT_TWO_DISRUPTED["S3"],  # departs DEP + 20 min, p_impact 0.75
    "S5": [
        FakeCall("t5", "A", 1, DEP + timedelta(minutes=45), situation_number="S5",
                 line="VYG:Line:R12", summary="Signalfeil ved Lysaker", p_cancel=0.88,
                 p_impact_dep=0.95),
        FakeCall("t5", "B", 5, None, situation_number="S5", line="VYG:Line:R12",
                 summary="Signalfeil ved Lysaker", aimed_arr=DEP + timedelta(minutes=90)),
    ],
}


def test_the_write_budget_goes_to_the_soonest_departure_when_it_binds(monkeypatch):
    """Soonest first, ACROSS journeys — new on 2026-08-21, because until the budget could actually
    bind across journeys there was nothing to order.

    The queue used to be walked in `_journeys` insertion order, so a cap spent its slots on whichever
    journeys were registered earliest, every cycle, forever. Invisible while ~44 registrations rarely
    reach a cap of 8; indefensible at ten times that, where the same handful of travellers would take
    the whole budget every busy morning.

    Departure order and severity order disagree here on purpose. S5 is the worse train (0.95 vs
    0.75) and wins any severity-ordered pick — but it leaves 25 minutes later, so a wording written
    for it now can be written again on a later cycle, while S3's traveller has to move soon.
    """
    _reset_state()
    _use_snapshot(SNAPSHOT_SOONER_TRAIN_IS_MILDER)
    written = []

    def fake_write(alert, *, journey_key, message_input, **_):
        written.append(alert.situation_number)
        return f"Skrevet om {alert.situation_number}."

    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", fake_write)
    monkeypatch.setattr(varsel, "_MAX_LLM_CALLS_PER_CYCLE", 1)  # exactly one slot to give away
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT_SOONER_TRAIN_IS_MILDER)

    assert written == ["S3"], (
        "the single write slot went to the more severe train rather than the sooner one"
    )


def test_the_capped_train_is_still_recorded_as_capped(monkeypatch):
    """What the ceiling cost has to stay countable on the decision rows, not inferred from a log
    line — the same reason `alt_status` exists. With the calls concurrent, the refusal now happens
    on a worker thread, which is exactly where a status write is easy to drop."""
    _reset_state()
    _use_snapshot(SNAPSHOT_SOONER_TRAIN_IS_MILDER)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda alert, **kw: "Skrevet.")
    monkeypatch.setattr(varsel, "_MAX_LLM_CALLS_PER_CYCLE", 1)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT_SOONER_TRAIN_IS_MILDER)

    statuses = {k[1]: v.get("status") for k, v in varsel._message_meta.items()}
    assert statuses.get("S5") == "capped", f"expected S5 capped, got {statuses}"


def test_the_suppressed_notice_is_still_recorded(monkeypatch):
    """Collapsing is a presentation rule and must not reach the log: "every decision, not every
    push". A situation hidden on the card is still a decision that was made about it, and its row is
    part of the lead-time series the labelling job scores."""
    _reset_state()
    _use_snapshot(SNAPSHOT_TWO_NOTICES)
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT_TWO_NOTICES)

    assert {r["situation_number"] for r in log.rows} == {"S1", "S2"}


class _FakeBQ:
    """Enough of google.cloud.bigquery.Client for the decision log; records what was inserted."""

    def __init__(
        self,
        insert_error: Exception | None = None,
        query_error: Exception | None = None,
        fail_requests: tuple[int, ...] = (),
    ):
        self.rows: list[dict] = []
        self.insert_error = insert_error
        self.query_error = query_error
        self.queries = 0
        # One insert REQUEST per chunk since 2026-09-12, so a cycle can now be PARTLY written —
        # `fail_requests` names the request indices that fail, which is the shape the ledger
        # rollback has to survive. Counted rather than derived from `rows`, since a failed request
        # contributes none.
        self.requests = 0
        self.fail_requests = set(fail_requests)

    def query(self, sql, **kw):  # the CREATE TABLE IF NOT EXISTS
        self.queries += 1
        if self.query_error is not None:
            raise self.query_error

        class _Job:
            # `timeout=` is passed by decisions.ensure_table; the real client accepts it and this
            # fake must too, or the DDL "fails" here and the backoff silences every later test.
            def result(self, timeout=None):
                return None

        return _Job()

    def insert_rows_json(self, table, rows, timeout=None, retry=None):
        index = self.requests
        self.requests += 1
        if self.insert_error is not None:
            raise self.insert_error
        if index in self.fail_requests:
            raise RuntimeError(f"BigQuery refused request {index}")
        self.rows.extend(rows)
        return []


def _use_decision_log(
    monkeypatch, insert_error=None, query_error=None, fail_requests=()
) -> _FakeBQ:
    import decisions

    fake = _FakeBQ(insert_error, query_error, fail_requests)
    monkeypatch.setattr(decisions, "_bq_client", fake)
    monkeypatch.setattr(decisions, "_table_ready", False)
    # The retry backoff is module state that would otherwise leak between tests.
    monkeypatch.setattr(decisions, "_ensure_failed_at", None)
    return fake


def _log_every_cycle(monkeypatch):
    """Turn the thinning rule off, so every cycle writes a row (U4, 2026-09-12).

    For the tests whose subject is what a row SAYS rather than how many there are. They drive two
    or three `check_and_notify` calls back to back on the wall clock, i.e. inside one quarter hour
    with nothing about the subject having moved -- which is precisely the case KTD15 thins, so the
    later cycles would write nothing and the assertion would read as the feature under test having
    broken. Zero is the interval the log ran at until this change, so what these tests pin is
    unchanged; `test_a_thinned_subject_groups_to_the_same_figures_as_an_unthinned_one` is the one
    that asserts the two arms agree.
    """
    monkeypatch.setattr(varsel, "_DECISION_THINNING_INTERVAL_S", 0)


def test_decisions_record_non_alerting_matches_too(monkeypatch):
    """The recall half of the confusion matrix only exists if we write down what we did NOT alert on.

    Recording pushes alone can never produce a `miss`: a journey we stayed silent about leaves no
    trace, so every precision figure would be measured against a population we hand-picked.
    """
    _reset_state()
    _use_snapshot(SNAPSHOT_MIXED)
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT_MIXED)

    by_situation = {r["situation_number"]: r for r in log.rows}
    assert set(by_situation) == {"S1", "S2"}
    assert by_situation["S1"]["alertworthy"] is True
    assert by_situation["S2"]["alertworthy"] is False


def test_decision_row_carries_the_et_join_key(monkeypatch):
    """Without (operator, jkey, call_date, stop_order) the row can never be checked against ET."""
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = log.rows[0]
    assert (row["operator"], row["jkey"], row["stop_order"]) == ("VYG", "t1", 1)
    assert row["call_date"] == DEP.astimezone(_OSLO).date().isoformat()
    assert row["departure_time"] is not None and row["decided_at"] is not None
    # Lead time is the axis alerting quality varies along most, so it must be recoverable.
    assert row["minutes_to_departure"] > 0


def test_decision_row_records_delivery_and_device_count(monkeypatch):
    _reset_state()
    _use_snapshot(SNAPSHOT_MIXED)
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    _register("dev-second12")  # same journey definition, second device
    varsel.check_and_notify(SNAPSHOT_MIXED)

    by_situation = {r["situation_number"]: r for r in log.rows}
    # One row per journey DEFINITION, not per device -- two devices on one trip is still one row.
    assert len(log.rows) == 2
    assert by_situation["S1"]["pushed"] is True
    assert by_situation["S2"]["pushed"] is False
    assert by_situation["S1"]["n_devices"] == 2


def _alert(
    situation: str, departure, *, jkey: str, p_impact: float = 0.9, decided_at=None
) -> varsel.Alert:
    """A minimal Alert for the paths that take a list of them directly."""
    return varsel.Alert(
        situation_number=situation,
        summary="Signalfeil",
        operator="VYG",
        line="VYG:Line:R10",
        departure_time=departure,
        jkey=jkey,
        stop_place="A",
        stop_order=1,
        decided_at=decided_at or datetime.now(UTC),
        cancel_probability=0.8,
        ge10_probability=0.8,
        delay_p50_min=3,
        delay_p90_min=12,
        impact_probability=p_impact,
        alert_threshold=0.65,
        alertworthy=p_impact >= 0.65,
    )


def test_the_pushed_mark_is_keyed_per_departure_not_per_situation(monkeypatch):
    """`pushed` is per TRAIN, and `pushed_keys` was keyed per SITUATION until 2026-09-12.

    The rows this decides are keyed (journey definition x situation x DEPARTURE); the set it was
    read against was keyed (journey definition x situation). One situation reaches 12 h from its
    onset and routinely names several trains, so one push marked EVERY departure under it as
    delivered -- into `pushed_any`, into `varsel_decision_groups`'s quoted-wording pick (which takes
    the FIRST pushed row), and through the nightly job into `varsel_decision_outcomes`, where the
    copy is frozen. KTD4 reads `pushed` as ground truth per train on both channels, so the key has
    to carry the departure before either channel is scored on it.

    Driven through `_record_decisions` directly rather than through a cycle, and that is the honest
    shape: `match_journey` keeps the WORST alert per situation across every window
    (`worst_by_situation`), so one cycle never holds two departures under one situation for one
    definition and the two key shapes agree today. What the fix buys is that they keep agreeing --
    the grain the log is written at is the grain the mark is read at, stated rather than implied by
    a collapse three call levels away.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    _register(DEVICE)
    jid, journey = next(iter(varsel._journeys.items()))
    key = varsel.journey_key(journey)
    first = _alert("S1", DEP, jkey="t1")
    second = _alert("S1", DEP + timedelta(minutes=30), jkey="t4")

    varsel._record_decisions(
        varsel._recipient_view({key: journey}, [(jid, journey)]),
        {key: [first, second]},
        {varsel._decision_key(key, first)},
        {},
        push_on=True,
    )

    rows = sorted(log.rows, key=lambda r: r["departure_time"])
    assert [r["situation_number"] for r in rows] == ["S1", "S1"], "two departures, one situation"
    assert [r["pushed"] for r in rows] == [True, False], (
        "the second departure inherited the first one's push"
    )


# ---- the thinning rule (KTD15, R11) -------------------------------------------------------------
#
# Until 2026-09-12 every matched subject wrote a row on every cycle, and the module said so in
# prose: the repeats ARE the lead-time series. At 226 definitions that is 74 000-93 000 rows a day;
# at 35 000-80 000 it is 14-32 M rows and 14-33 GB a day, which no bytes cap on /historikk can serve.
# KTD15 overrides the intent with a rule that keeps every row the pages' figures are computed from.


class _Clock:
    """A cycle clock the tests advance by hand: the rule is about elapsed minutes."""

    def __init__(self):
        self.now = datetime.now(UTC).replace(microsecond=0)

    def tick(self, minutes: int):
        self.now += timedelta(minutes=minutes)
        return self.now


def _thinning_fixture(monkeypatch):
    """A registered journey plus the decision log, ready for hand-driven cycles."""
    _reset_state()
    log = _use_decision_log(monkeypatch)
    _register(DEVICE)
    jid, journey = next(iter(varsel._journeys.items()))
    return log, jid, journey, varsel.journey_key(journey)


def _decide(key, journey, jid, alerts, *, now, pushed=()):
    varsel._record_decisions(
        varsel._recipient_view({key: journey}, [(jid, journey)]),
        {key: list(alerts)},
        {varsel._decision_key(key, a) for a in pushed},
        {},
        push_on=True,
        now=now,
    )


def test_an_unchanged_subject_writes_at_most_one_row_per_quarter_hour(monkeypatch):
    """t, t+5, t+10, t+15, t+20 with the same class and the same figures: rows at t and t+15.

    This is the case thinning exists for -- 88-95 % of today's rows are sub-threshold no-SX subjects
    re-scored every ~5 minutes with nothing having moved, and every one of them is a row the pages
    read only through aggregates that MIN, MAX or COUNT over it.
    """
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    for minute in (0, 5, 10, 15, 20):
        now = clock.now + timedelta(minutes=minute)
        _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.40, decided_at=now)],
                now=now)

    written = [r["decided_at"] for r in log.rows]
    assert len(written) == 2, f"expected two rows (t and t+15), got {len(written)}: {written}"
    assert written == [
        clock.now.isoformat(),
        (clock.now + timedelta(minutes=15)).isoformat(),
    ]


def test_a_new_maximum_probability_always_writes_a_row(monkeypatch):
    """`max_impact_probability` is a MAX over the rows, so a peak that is not written is a peak the
    page cannot see -- and it is the figure a threshold is tuned on. The rise at t+10 does not cross
    the gate, so no transition fires and only this trigger keeps it."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    for minute, p in ((0, 0.40), (5, 0.35), (10, 0.55)):
        now = clock.now + timedelta(minutes=minute)
        _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=p, decided_at=now)],
                now=now)

    assert [r["impact_probability"] for r in log.rows] == [0.40, 0.55], (
        "a new maximum under the gate was thinned away"
    )
    assert all(r["alertworthy"] is False for r in log.rows)


def test_crossing_the_alert_gate_always_writes_a_row(monkeypatch):
    """`first_alert_at` is MIN(decided_at) over the alerting rows and `alert_lead_min` is computed
    from it, so the cycle a subject crosses the gate can never be thinned. Both directions: easing
    back off is a transition too, and `final_*` describes the class the subject ended in."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    for minute, p in ((0, 0.40), (5, 0.90), (10, 0.40)):
        now = clock.now + timedelta(minutes=minute)
        _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=p, decided_at=now)],
                now=now)

    assert [(r["decided_at"], r["alertworthy"]) for r in log.rows] == [
        (clock.now.isoformat(), False),
        ((clock.now + timedelta(minutes=5)).isoformat(), True),
        ((clock.now + timedelta(minutes=10)).isoformat(), False),
    ]


def test_a_push_always_writes_its_own_row(monkeypatch):
    """`pushed_any` is a LOGICAL_OR and the quoted wording is taken off the FIRST pushed row, so a
    thinned push would lose both the fact and the text. The push lands at t+10, inside the quarter
    hour and with no figure having moved -- nothing else would write it."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    alerts = {}
    for minute in (0, 5, 10):
        now = clock.now + timedelta(minutes=minute)
        alerts[minute] = _alert("S9", DEP, jkey="t1", p_impact=0.90, decided_at=now)
        _decide(key, journey, jid, [alerts[minute]], now=now,
                pushed=[alerts[minute]] if minute == 10 else ())

    pushed = [r for r in log.rows if r["pushed"]]
    assert len(pushed) == 1 and pushed[0]["decided_at"] == (
        clock.now + timedelta(minutes=10)
    ).isoformat()


def test_a_train_that_leaves_the_match_gets_a_closing_row(monkeypatch):
    """A train stops being matched the moment it can no longer be CAUGHT, while its situation lives
    on for hours. Without a closing row the subject's last written figures are up to a quarter hour
    old, and `final_impact_probability` -- "the closest look we got before departure" -- would
    describe a cycle we deliberately skipped."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    for minute, p in ((0, 0.40), (5, 0.38), (10, 0.36)):
        now = clock.now + timedelta(minutes=minute)
        _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=p, decided_at=now)],
                now=now)
    # t+15: the definition still matches, the train does not.
    gone = clock.now + timedelta(minutes=15)
    _decide(key, journey, jid, [], now=gone)

    assert [r["impact_probability"] for r in log.rows] == [0.40, 0.36], (
        "the closing row must carry the LAST scored figures, not the last written ones"
    )
    assert log.rows[-1]["decided_at"] == (clock.now + timedelta(minutes=10)).isoformat(), (
        "the closing row is dated at the cycle it describes, not at the cycle that noticed"
    )
    assert not varsel._decision_ledger, "a retired subject must leave the ledger"


def test_a_situation_the_sweep_retires_gets_a_closing_row(monkeypatch):
    """The other way a subject retires: its situation ends. The stale sweep runs at the TOP of a
    cycle and drops everything keyed on a dead situation, so a closing row left to the end-of-cycle
    absence check would find nothing there to close."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    for minute, p in ((0, 0.40), (5, 0.38)):
        now = clock.now + timedelta(minutes=minute)
        _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=p, decided_at=now)],
                now=now)

    # `(key, entry)` pairs, not bare rows: the entry is what makes a closing row lost to a failed
    # insert restorable, since retiring has already popped it from the ledger.
    closing = varsel._retire_decision_subjects(live={"S1"})
    assert [e["row"]["impact_probability"] for _k, e in closing] == [0.38]
    assert [k for k, _e in closing] == [varsel._decision_key(key, _alert("S9", DEP, jkey="t1"))]
    assert not varsel._decision_ledger
    # The sweep hands its rows to the cycle's single write; it must not write on its own.
    assert [r["impact_probability"] for r in log.rows] == [0.40]


def test_a_subject_whose_last_cycle_was_written_gets_no_closing_duplicate(monkeypatch):
    """The closing row exists to carry figures the log does not already hold. When the last cycle a
    subject was seen on wrote its own row, a second copy of it would be a duplicate that moves
    `n_decisions` and nothing else."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.40, decided_at=clock.now)],
            now=clock.now)
    _decide(key, journey, jid, [], now=clock.now + timedelta(minutes=5))

    assert len(log.rows) == 1, f"the first-seen row was closed over: {log.rows}"


def test_a_lost_write_leaves_the_ledger_where_it_was(monkeypatch):
    """The write fails open, so a row can be lost — and the ledger must not then believe it landed.

    Two consequences if it did, and the second is the one that would go unnoticed: the subject is
    thinned for the next quarter hour though the log holds nothing about it, and `max_impact` has
    advanced past a peak no row carries, so the peak can never be written even after BigQuery
    recovers. `max_impact_probability` is what a threshold is tuned on.
    """
    import decisions

    _reset_state()
    _register(DEVICE)
    jid, journey = next(iter(varsel._journeys.items()))
    key = varsel.journey_key(journey)
    clock = _Clock()

    broken = _use_decision_log(monkeypatch, insert_error=RuntimeError("BigQuery is down"))
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.90, decided_at=clock.now)],
            now=clock.now)
    assert broken.rows == [] and not varsel._decision_ledger, (
        "a lost first-seen row must leave no entry behind"
    )

    healthy = _FakeBQ()
    monkeypatch.setattr(decisions, "_bq_client", healthy)
    later = clock.tick(1)
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.90, decided_at=later)],
            now=later)
    assert len(healthy.rows) == 1, "the subject was thinned against a row that was never written"

    # The same rollback for an ESTABLISHED subject, which is the half the thinned branch does not
    # already cover: this cycle is a new maximum, so it WRITES, and the write is lost. The entry
    # must not go on believing its last look landed -- otherwise the subject retires with no closing
    # row and `final_impact_probability` reads 0.90 (the older successful write) instead of 0.97.
    broken2 = _FakeBQ(insert_error=RuntimeError("BigQuery is down"))
    monkeypatch.setattr(decisions, "_bq_client", broken2)
    lost_at = clock.tick(1)
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.97, decided_at=lost_at)],
            now=lost_at)
    assert broken2.rows == [] and len(healthy.rows) == 1, "the new maximum was offered and lost"

    monkeypatch.setattr(decisions, "_bq_client", healthy)
    _decide(key, journey, jid, [], now=clock.tick(1))
    assert len(healthy.rows) == 2, "the retired subject wrote no closing row for its lost look"
    assert healthy.rows[-1]["impact_probability"] == 0.97, (
        "the closing row carries the older successful write, so final_* understates the peak"
    )


def test_a_partly_written_cycle_advances_the_ledger_for_none_of_it(monkeypatch):
    """A cycle is several insert REQUESTS since 2026-09-12, so "the write landed" is no longer a
    boolean — and the rollback read it as one (`bool(rows) and not accepted`), which is true only
    when NOTHING was accepted. A cycle whose second request was refused therefore returned a
    non-zero count, and every subject of it was marked written: thinned for the next quarter hour
    against rows nobody holds, with `max_impact` advanced past a peak no row in the log carries, so
    the peak can never be written even after BigQuery recovers.

    What the conservative test costs is the other side of the trade, and it is deliberate: on a
    SHORT write the whole cycle is re-offered, so the subjects that did land are written twice.
    That is harmless — every figure `varsel_decision_groups` computes is a MIN, a MAX, a
    LOGICAL_OR or a first/last pick, and `n_decisions` already changed meaning in this same change
    — while losing a peak is not.
    """
    import decisions

    _reset_state()
    log = _use_decision_log(monkeypatch)
    _register(DEVICE)
    jid, journey = next(iter(varsel._journeys.items()))
    key = varsel.journey_key(journey)
    clock = _Clock()
    # One row per request, so the two subjects below are two requests and the second can fail alone.
    monkeypatch.setattr(decisions, "_MAX_ROWS_PER_INSERT", 1)

    def _two(p, now):
        return [
            _alert("S1", DEP, jkey="t1", p_impact=p, decided_at=now),
            _alert("S2", DEP + timedelta(minutes=7), jkey="t2", p_impact=p, decided_at=now),
        ]

    _decide(key, journey, jid, _two(0.40, clock.now), now=clock.now)
    assert [r["impact_probability"] for r in log.rows] == [0.40, 0.40], "control: both landed"

    # Both peak, both write a `new_max` row -- and the second request is refused.
    partial = _use_decision_log(monkeypatch, fail_requests=(1,))
    peak = clock.tick(1)
    _decide(key, journey, jid, _two(0.60, peak), now=peak)
    assert [r["situation_number"] for r in partial.rows] == ["S1"], (
        "control: exactly one of the two requests landed, which is what makes this a SHORT write"
    )

    # Nothing about either subject has moved, so only the rollback can produce a row here.
    healthy = _use_decision_log(monkeypatch)
    again = clock.tick(1)
    _decide(key, journey, jid, _two(0.60, again), now=again)
    assert "S2" in {r["situation_number"] for r in healthy.rows}, (
        "the lost subject's peak was thinned against a row BigQuery refused; "
        "max_impact_probability -- the figure a threshold is tuned on -- can never reach 0.60 now"
    )
    assert [r["situation_number"] for r in healthy.rows] == ["S1", "S2"], (
        "the accepted row is re-offered too, which is the stated cost of the conservative test"
    )


def test_a_closing_row_lost_to_a_failed_write_is_offered_again(monkeypatch):
    """The sweep POPS a retiring subject, so a closing row lost to a failed insert used to be lost
    for good: the entry was already gone, nothing would ever offer the row again, and `final_*`
    then described an older cycle for the life of the table.

    The rollback puts the entry back, so the next cycle's sweep retires it again and the closing row
    lands as soon as BigQuery recovers. The rows travel opaquely here on purpose — this asserts the
    behaviour, not the shape the sweep returns them in.
    """
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.40, decided_at=clock.now)],
            now=clock.now)
    later = clock.tick(5)
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.38, decided_at=later)],
            now=later)
    assert [r["impact_probability"] for r in log.rows] == [0.40], "control: t+5 was thinned"

    # The situation ends. The sweep hands its closing row to the cycle's write, which is lost.
    broken = _use_decision_log(monkeypatch, insert_error=RuntimeError("BigQuery is down"))
    retired = varsel._retire_decision_subjects(live=set())
    assert retired, "control: the sweep had a closing row to hand over"
    varsel._record_decisions(varsel._recipient_view({key: journey}, [(jid, journey)]), {key: []},
                             set(), {}, push_on=True, now=clock.tick(5), closing_rows=retired)
    assert broken.rows == [], "control: the closing row was offered and refused"

    healthy = _use_decision_log(monkeypatch)
    again = varsel._retire_decision_subjects(live=set())
    assert again, (
        "the closing row was dropped for good: the subject is out of the ledger, nothing will ever "
        "offer it again, and final_impact_probability keeps the older successful write (0.40)"
    )
    varsel._record_decisions(varsel._recipient_view({key: journey}, [(jid, journey)]), {key: []},
                             set(), {}, push_on=True, now=clock.tick(5), closing_rows=again)
    assert [r["impact_probability"] for r in healthy.rows] == [0.38], (
        "the retried closing row must carry the LAST look, not the last write"
    )
    assert not varsel._retire_decision_subjects(live=set()), (
        "a subject retires exactly once: a landed closing row leaves nothing behind"
    )


def test_a_closing_row_for_a_train_that_left_the_match_survives_a_failed_write(monkeypatch):
    """The other retirement path, with the same defect and the same fix: a subject this cycle did
    not see is popped inside `_record_decisions` itself, so its closing row was lost with the write
    that carried it. Both paths have to roll back, or half the closing rows are still dropped on a
    BigQuery wobble."""
    log, jid, journey, key = _thinning_fixture(monkeypatch)
    clock = _Clock()
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.40, decided_at=clock.now)],
            now=clock.now)
    later = clock.tick(5)
    _decide(key, journey, jid, [_alert("S9", DEP, jkey="t1", p_impact=0.38, decided_at=later)],
            now=later)
    assert [r["impact_probability"] for r in log.rows] == [0.40], "control: t+5 was thinned"

    # The train can no longer be caught, so it leaves the match while its situation lives on.
    broken = _use_decision_log(monkeypatch, insert_error=RuntimeError("BigQuery is down"))
    _decide(key, journey, jid, [], now=clock.tick(5))
    assert broken.rows == [], "control: the closing row was offered and refused"

    healthy = _use_decision_log(monkeypatch)
    _decide(key, journey, jid, [], now=clock.tick(5))
    assert [r["impact_probability"] for r in healthy.rows] == [0.38], (
        "the closing row went with the failed write, so final_* describes the cycle before it"
    )
    _decide(key, journey, jid, [], now=clock.tick(5))
    assert len(healthy.rows) == 1, "a subject retires exactly once"


def test_the_decision_write_beats_the_poller_heartbeat_between_chunks(monkeypatch):
    """/health's staleness rule means "no STEP has finished in HEALTH_STALE_AFTER_S", and a cycle's
    decision write is now several steps — each able to spend the retry deadline plus an attempt.
    Unbeaten, they are one silence inside the single `varsel_notify` phase, and the restart it earns
    comes up with both ET planned-call tables cold. `decisions.record` takes the beat; this is the
    check that `varsel` actually hands it over, which is the half most likely to drift."""
    import decisions

    log, jid, journey, key = _thinning_fixture(monkeypatch)
    monkeypatch.setattr(decisions, "_MAX_ROWS_PER_INSERT", 1)
    beats: list[int] = []
    monkeypatch.setattr(varsel, "_beat_provider", lambda: beats.append(1))
    now = datetime.now(UTC).replace(microsecond=0)
    _decide(key, journey, jid, [
        _alert("S1", DEP, jkey="t1", p_impact=0.40, decided_at=now),
        _alert("S2", DEP + timedelta(minutes=7), jkey="t2", p_impact=0.40, decided_at=now),
    ], now=now)

    assert len(log.rows) == 2 and log.requests == 2, "control: two rows went as two requests"
    assert len(beats) == 2, (
        f"the write spanned {log.requests} requests and beat {len(beats)} times; a chunk boundary "
        "is a progress point and /health cannot see one that is never reported"
    )


def _group(rows: list[dict]) -> dict:
    """`varsel_decision_groups`' aggregates, transcribed from the view.

    Nothing in this repo executes SQL, so the view is modelled here rather than run. Only the
    figures R11 names are transcribed: the rows are all from one subject, so the GROUP BY is
    implicit.
    """
    ordered = sorted(rows, key=lambda r: r["decided_at"])
    alerting = [r for r in ordered if r["alertworthy"]]
    pushed = [r for r in ordered if r["pushed"] and r["message"] is not None]
    with_text = [r for r in ordered if r["message"] is not None]
    last = ordered[-1]
    return {
        "first_decided_at": ordered[0]["decided_at"],
        "ever_alerted": bool(alerting),
        "first_alert_at": alerting[0]["decided_at"] if alerting else None,
        "et_cancelled": alerting[0]["et_cancelled"] if alerting else any(r["et_cancelled"] for r in ordered),
        "max_impact_probability": max(r["impact_probability"] for r in ordered),
        "pushed_any": any(r["pushed"] for r in ordered),
        "n_devices": max(r["n_devices"] for r in ordered),
        "final_impact_probability": last["impact_probability"],
        "final_cancel_probability": last["cancel_probability"],
        "final_delay_p50_min": last["delay_p50_min"],
        "final_delay_p90_min": last["delay_p90_min"],
        "message": (pushed or with_text[::-1] or [{"message": None, "message_source": None}])[0]["message"],
        "message_source": (pushed or with_text[::-1] or [{"message": None, "message_source": None}])[0]["message_source"],
    }


def test_a_thinned_subject_groups_to_the_same_figures_as_an_unthinned_one(monkeypatch):
    """R11 in one test: the rule keeps every verdict, first-alert time, maximum probability,
    lead-time figure and quoted wording the page computes today.

    One synthetic history, replayed twice -- once with the rule and once with the rule disabled by
    setting the interval to zero, which is exactly what "a row on every cycle" was. `n_decisions` is
    deliberately not compared: it changes meaning, and its description says so.
    """
    history = [
        (0, 0.30, False),
        (5, 0.32, False),
        (10, 0.55, False),
        (15, 0.72, True),   # crosses the gate, and is pushed
        (20, 0.70, False),
        (25, 0.95, False),  # a new maximum
        (30, 0.40, False),
        (35, 0.38, False),
        (40, 0.36, False),
    ]

    # ONE clock for both replays, and that is the test rather than tidiness: `_group` compares
    # `first_decided_at` and `first_alert_at`, which are absolute instants derived from it. A clock
    # per replay reads `datetime.now(UTC)` twice, so the two agree only while both constructions
    # land in the same second -- and the run where a second boundary falls between them fails with
    # a bare `AssertionError` that says nothing about a clock. It is not hypothetical: it failed
    # `cd.yml` on the merge of #176 (2026-09-13 05:12 UTC) and took that deploy to dev with it.
    clock = _Clock()

    def replay(interval_s):
        log, jid, journey, key = _thinning_fixture(monkeypatch)
        monkeypatch.setattr(varsel, "_DECISION_THINNING_INTERVAL_S", interval_s)
        for minute, p, push in history:
            now = clock.now + timedelta(minutes=minute)
            alert = _alert("S9", DEP, jkey="t1", p_impact=p, decided_at=now)
            _decide(key, journey, jid, [alert], now=now, pushed=[alert] if push else ())
        _decide(key, journey, jid, [], now=clock.now + timedelta(minutes=45))
        return list(log.rows)

    thinned = replay(varsel._DECISION_THINNING_INTERVAL_S)
    unthinned = replay(0)

    assert len(thinned) < len(unthinned), "the rule wrote no fewer rows than writing every cycle"
    assert _group(thinned) == _group(unthinned)


def test_a_second_cycle_on_an_unchanged_situation_writes_nothing(monkeypatch):
    """The rule through the REAL cycle, not through `_record_decisions` alone.

    Two `check_and_notify` calls a moment apart on one snapshot: the first pushes and writes, the
    second finds the same class, the same figures and `_notified` already holding the push. That is
    the ordinary shape of every poller tick, and it is what 88-95 % of prd's rows are.
    """
    _reset_state()
    _use_snapshot(SNAPSHOT)
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)

    varsel.check_and_notify(SNAPSHOT)
    after_first = len(log.rows)
    assert after_first == 1 and log.rows[0]["pushed"] is True
    varsel.check_and_notify(SNAPSHOT)
    assert len(log.rows) == after_first, (
        f"the second cycle wrote {len(log.rows) - after_first} row(s) for an unchanged subject"
    )


def test_a_situation_that_ends_closes_its_subjects_through_the_real_cycle(monkeypatch):
    """The sweep's half of the retirement, wired end to end: the situation leaves the snapshot, the
    stale sweep at the top of the next cycle closes the subject, and its last look reaches the log
    in that cycle's single write. The earlier unit test drives `_retire_decision_subjects` directly;
    this one proves `live` and `closing_rows` are actually threaded through `check_and_notify`."""
    _reset_state()
    _use_snapshot(SNAPSHOT)
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)

    varsel.check_and_notify(SNAPSHOT)
    assert len(log.rows) == 1
    varsel.check_and_notify(SNAPSHOT)  # thinned: same class, same figures, push already sent
    assert len(log.rows) == 1
    # The situation is over. Nothing matches this cycle, so the ONLY row it can produce is the
    # closing one -- carrying the second cycle's figures, which nothing else in the log holds.
    _use_snapshot({})
    varsel.check_and_notify({})
    assert not varsel._decision_ledger, "the retired subject is still in the ledger"
    assert len(log.rows) == 2, "the thinned last look never reached the log"
    assert log.rows[1]["decided_at"] > log.rows[0]["decided_at"]
    assert log.rows[1]["pushed"] is False, "a closing row is not a push"
    _use_snapshot(SNAPSHOT)


def test_the_thinning_ledger_is_swept_and_reset_like_every_other_module_budget():
    """The house rule: a module-level ledger that outlives its subjects reads exactly like the
    give-up bug the tests around it exist to pin. Its own structure, deliberately -- riding on
    `_message_meta` would lose the prior class the instant `_forget_message` fires, which is the
    tick a subject eases below the gate and precisely when the rule needs it."""
    import pathlib

    source = pathlib.Path(varsel.__file__).read_text()
    assert "_decision_ledger" in source
    assert "_decision_ledger.clear()" in pathlib.Path(__file__).read_text(), (
        "_reset_state must clear the ledger"
    )
    # The sweep: the ledger is pruned on the same liveness test as `_messages` and `_notified`.
    assert "_retire_decision_subjects" in source


def test_decision_row_holds_no_device_or_journey_identifier(monkeypatch):
    """The log is a record of what was said about a train, not of where a person commutes.

    Keyed on the journey definition plus a count; the traveller's window and weekday pattern are
    deliberately absent, matching why llm_message logs a digest instead of the key.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = log.rows[0]
    assert DEVICE not in json.dumps(row)
    assert not {"device_id", "journey_id", "begin", "end", "days"} & set(row)
    # The digest is what makes a row joinable to its event="llm_message" log line.
    import llm_message

    key = varsel.journey_key(next(iter(varsel._journeys.values())))
    assert row["journey_digest"] == llm_message.key_digest(key)


def test_decision_write_failure_never_blocks_a_push(monkeypatch):
    """A traveller's alert must not depend on the observability that watches it."""
    _reset_state()
    _use_decision_log(monkeypatch, insert_error=RuntimeError("BigQuery is down"))
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)  # must not raise
    assert len(sent) == 1


def test_decisions_are_not_recorded_without_a_client(monkeypatch):
    """No BigQuery client (tests, a failed build) disables recording rather than erroring."""
    import decisions

    _reset_state()
    monkeypatch.setattr(decisions, "_bq_client", None)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)  # must not raise
    assert decisions.enabled() is False


def test_decision_row_stores_the_text_that_was_actually_sent(monkeypatch):
    """prd runs with the LLM off, so a row must carry the deterministic body, not NULL.

    Storing only LLM output left every deterministic push with no message at all -- which is the
    normal case in prd (VARSEL_LLM_ENABLED=false), so /historikk there would have shown a decision
    log with nothing said in it.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)  # LLM unavailable
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_source"] == "deterministic"
    # The same wording the push carried, not an empty column.
    assert "82 % sjanse for innstilling" in row["message"]
    # Nothing was written, so the LLM column is NULL and `message` is the template one -- the third
    # of the three delivery states, and the only one where the pair collapses to a single wording.
    assert row["message_llm"] is None
    assert row["message"] == row["message_deterministic"]


def test_decision_row_labels_a_written_message_as_llm(monkeypatch):
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: "Toget er innstilt.")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert (row["message"], row["message_source"]) == ("Toget er innstilt.", "llm")
    # Delivery is on (the suite pins VARSEL_LLM_ENABLED=true), so the sent text IS the written one --
    # and the template wording is recorded anyway, which is what makes the two comparable on rows
    # where the model's version is the one that went out.
    assert row["message_llm"] == "Toget er innstilt."
    assert "82 % sjanse for innstilling" in row["message_deterministic"]


def test_decisions_are_recorded_even_when_push_is_disabled(monkeypatch):
    """"Every decision, not every push" has to hold when push itself is off.

    An early return on `push_enabled()` meant an environment without VAPID keys recorded nothing,
    so /historikk looked like a broken deployment rather than an un-provisioned one.
    """
    _reset_state()
    _register(DEVICE)  # register while push is still on, so a journey exists
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    varsel.check_and_notify(SNAPSHOT)

    assert sent == [], "push is disabled, so nothing may be delivered"
    assert [r["situation_number"] for r in log.rows] == ["S1"]
    assert log.rows[0]["pushed"] is False


def test_every_decision_records_the_message_input_even_below_the_threshold(monkeypatch):
    """The writer's input is logged for decisions no message was ever written for.

    Those are the majority of rows -- and the ones a miss is made of. Building the input only when
    the writer runs left "what did the model see?" unanswerable for exactly them.
    """
    _reset_state()
    _use_snapshot(
        {
            "S1": [
                FakeCall("t1", "A", 1, DEP, p_cancel=0.02, p_impact_dep=0.10),
                FakeCall("t1", "B", 5, None, aimed_arr=DEP + timedelta(minutes=40)),
            ]
        }
    )
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(_active_snapshot["value"])

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["alertworthy"] is False, "0.10 must not cross the gate -- the point of this row"
    assert row["message_status"] == "not_alertworthy"
    payload = json.loads(row["message_input"])
    assert "reise" in payload and payload["sannsynlighet_prosent"] == 10
    assert row["prompt_version"], "the brief in force must be identifiable afterwards"
    # The wording columns follow the same rule as the input, and for the same reason. No model is
    # asked about a sub-threshold decision, so message_llm is NULL -- but message_deterministic is
    # written for every decision, which is what dates the row as post-2026-08-07. A NULL there means
    # "before the column existed", never "no wording", and these rows are ~83 % of the table.
    assert row["message_llm"] is None
    assert row["message_deterministic"] == row["message"]


def test_the_recorded_input_is_the_object_the_model_was_prompted_with(monkeypatch):
    """One build per decision, shared by the prompt and the row -- not two that resemble each other.

    The row used to hold an input rebuilt *after* the message was written: same code, but a second
    pass, so nothing tied the recorded document to the one the model actually saw. Assert identity,
    not equality -- equality is what a rebuild would also give you on a good day.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    # The GENERATION gate: what decides whether the writer runs at all. Delivery is a separate
    # switch and does not belong here -- this test is about what the model was shown.
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)

    built, prompted = [], []
    real_build = llm_message.build_message_input

    def counting(journey, impact, alert):
        built.append(real_build(journey, impact, alert))
        return built[-1]

    monkeypatch.setattr(llm_message, "build_message_input", counting)
    monkeypatch.setattr(
        llm_message,
        "write_message_detailed",
        lambda message_input, **kw: prompted.append(message_input)
        or llm_message.MessageResult("Toget er innstilt.", provider="gemini", model="g", status="ok"),
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    assert len(built) == 1, "one build per journey definition x situation, not one per consumer"
    assert prompted[0] is built[0], "the model must be prompted with the object that was built"
    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_input"] == llm_message.message_input_json(built[0])


def test_the_deterministic_wording_is_written_from_the_message_input(monkeypatch):
    """The template reads the same document the model is prompted with.

    That is the point of routing it through the input: a figure added for the model is available to
    the fallback wording too, instead of the two drifting apart as one is enriched and the other
    keeps reaching past it to the Alert.
    """
    import llm_message

    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)  # no model wrote anything
    monkeypatch.setattr(
        llm_message,
        "build_message_input",
        lambda *a, **k: {
            "transportmiddel": "Buss",
            "avgang_kl": "09:30",
            "situasjoner": [{"sammendrag": "Veiarbeid"}],
            "forsinkelse_min": {"typisk": 4, "verstefall": 9},
        },
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    # Every part of this body came out of the input above -- none of it off the (rail, 82 %-cancel)
    # alert the snapshot actually produced. The input carries no `linje`, so the train falls back to
    # "Buss kl 09:30": less than the reader wants, but nothing that is untrue.
    assert _wording(sent[0]) == "Veiarbeid\nBuss kl 09:30: Typisk 4–9 min forsinket"


def test_the_push_names_the_train_by_its_line(monkeypatch):
    """"Tog L1 09:24", not "Tog kl 09:24" — the label a departure board would use.

    A registered journey matches whatever lines run between its two stops, so a time on its own
    leaves the reader working out which of them left at 09:24, on a lock screen, minutes before they
    would have to walk to the platform. The line is what makes the notification about *their* train.
    """
    import llm_message

    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)  # no model wrote anything
    monkeypatch.setattr(
        llm_message,
        "build_message_input",
        lambda *a, **k: {
            "transportmiddel": "Tog",
            "linje": "L1",
            "avgang_kl": "09:24",
            "situasjoner": [{"sammendrag": "Signalfeil"}],
            "forsinkelse_min": {"typisk": 4, "verstefall": 9},
        },
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    assert _wording(sent[0]) == "Signalfeil\nTog L1 09:24: Typisk 4–9 min forsinket"


def test_the_wording_falls_back_to_the_alerts_own_line_when_the_input_cannot_be_built():
    """`_message_input_from_alert` stands in for llm_message on the path where importing it failed,
    so it has to reduce the line ref itself. A push that loses the line to a payload problem is the
    failure that fallback exists to prevent, one field further in."""
    _reset_state()
    _register(DEVICE)
    alert = varsel.match_journey(next(iter(varsel._journeys.values())))[0]
    assert alert.line == "VYG:Line:R10", "the snapshot's own ref, unreduced on the Alert"
    assert "Tog R10 " in varsel._deterministic_body(varsel._message_input_from_alert(alert))
    # ...and it names no line rather than inventing one when the alert carries no ref either.
    unknown = varsel._message_input_from_alert(alert.model_copy(update={"line": None}))
    assert "linje" not in unknown
    assert "Tog kl " in varsel._deterministic_body(unknown)


def test_decision_row_records_which_backend_wrote_the_message(monkeypatch):
    """Cloud Logging has this at INFO for successes only, and only for its retention window; the row
    outlives both. Exercises the real _write_message so the wiring is covered, not a fake's opinion.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)
    monkeypatch.setattr(llm_message, "build_message_input", lambda *a, **k: {"reise": {"fra": "A"}})
    monkeypatch.setattr(
        llm_message,
        "write_message_detailed",
        lambda *a, **k: llm_message.MessageResult(
            "Toget er innstilt.", provider="gemini", model="gemini-3.5-flash", status="ok"
        ),
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert (row["message"], row["message_source"]) == ("Toget er innstilt.", "llm")
    assert (row["llm_provider"], row["llm_model"]) == ("gemini", "gemini-3.5-flash")
    assert row["message_status"] == "ok"


def test_a_capped_cycle_is_distinguishable_from_a_disabled_llm(monkeypatch):
    """Both store the deterministic wording. One is a budget the poller imposed on itself and will
    lift next tick; the other is a deployment with no backend it can ask at all. Told apart only by
    message_status.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)
    monkeypatch.setattr(varsel, "_MAX_LLM_CALLS_PER_CYCLE", 0)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_source"] == "deterministic"
    assert row["message_status"] == "capped"


# ---- the two switches: writing a wording vs sending it ----------------------------------------
# Split on 2026-08-07. Until then one flag did both, so prd -- VARSEL_LLM_ENABLED=false -- never
# wrote a message and there was nothing to compare its own pushes against. The single old test
# below has two successors, one per gate, and both are needed: they now describe opposite halves of
# what used to be one setting, and keeping only one of them would leave a whole gate unexercised.


def test_a_deployment_that_can_ask_no_backend_says_so(monkeypatch):
    """VARSEL_LLM_PROVIDER=off, no GCP project, or every backend latched off after a 404.

    Same deterministic wording as a cap or a refusal, different cause -- and a separate test from
    the cap because the cap is checked FIRST, so one cycle cannot show both. The status value is
    still `llm_disabled` (rows written before the split use it), but what it now means is "nothing
    could be asked", never "this deployment sends the template".
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: False)

    def never(*a, **k):
        raise AssertionError("no backend may be called when generation is off")

    monkeypatch.setattr(llm_message, "write_message_detailed", never)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    assert varsel._messages == {}, "nothing was written, so nothing may be cached"
    assert "82 % sjanse for innstilling" in sent[0]["body"], "the push carries the template wording"
    alerts = client.get("/varsel-api/journeys", params={"device_id": DEVICE}).json()[
        "journeys"][0]["alerts"]
    assert alerts[0]["message"] is None, "and the card has no written wording to show either"
    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_source"] == "deterministic"
    assert row["message_status"] == "llm_disabled"
    assert row["llm_provider"] is None


def test_delivery_off_still_writes_the_wording_but_pushes_the_template(monkeypatch):
    """prd's configuration: the model is asked, the traveller gets the deterministic wording.

    This is the whole point of the split. VARSEL_LLM_ENABLED=false used to mean the writer never
    ran, so prd's own traffic produced no LLM wording to compare its pushes against and the
    comparison could only ever be made on dev's handful of journeys. Now both exist for every
    alerting decision, and only the send is gated.

    The push body is asserted byte-identical to `_deterministic_body` over the very object the model
    was prompted with -- not merely "contains 82 %" -- because R5 is that no LLM outcome may change
    a single character of what a delivery-off deployment sends.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)
    monkeypatch.setattr(llm_message, "delivery_enabled", lambda: False)
    prompted = []
    monkeypatch.setattr(
        llm_message,
        "write_message_detailed",
        lambda message_input, **kw: prompted.append(message_input)
        or llm_message.MessageResult(
            "Toget ditt er innstilt. Ta R11 kl 08:24.", provider="gemini", model="g", status="ok"
        ),
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    assert len(prompted) == 1, "the writer runs even though nothing it produces will be sent"
    assert list(varsel._messages.values()) == ["Toget ditt er innstilt. Ta R11 kl 08:24."]
    assert _wording(sent[0]) == varsel._deterministic_body(prompted[0]), (
        "with delivery off the push must be the template wording, to the character"
    )
    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_status"] == "ok", (
        "the write succeeded; that a different wording was sent is not a message_status"
    )


def test_a_withheld_wording_is_recorded_beside_the_one_that_was_sent(monkeypatch):
    """Delivery off: both wordings are on the row, and `message`/`message_source` describe the SEND.

    The discriminator the two columns exist for. Until 2026-08-07 the row stored `written or
    deterministic` and labelled it `llm` whenever anything had been written -- which was harmless
    only because a wording was written exactly when it was sent. With generation and delivery split
    that is wrong three ways at once: /historikk would badge a template push "Skrevet av modellen",
    `label_varsel_decisions.sql` copies the pair into `varsel_decision_outcomes` where it is
    immutable once labelled, and "written but withheld by policy" -- `message_source =
    'deterministic' AND message_llm IS NOT NULL` -- could never match a single row, which is
    precisely the population prd's rollout is measured on.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)
    monkeypatch.setattr(llm_message, "delivery_enabled", lambda: False)
    monkeypatch.setattr(
        llm_message,
        "write_message_detailed",
        lambda *a, **k: llm_message.MessageResult(
            "Toget ditt er innstilt. Ta R11 kl 08:24.", provider="gemini", model="g", status="ok"
        ),
    )
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_llm"] == "Toget ditt er innstilt. Ta R11 kl 08:24.", (
        "the model's wording is recorded even though nobody received it"
    )
    assert row["message_source"] == "deterministic", (
        "message_source says what was SENT, not that a wording exists"
    )
    assert row["message"] == row["message_deterministic"] == _wording(sent[0]), (
        "and `message` is the text the push actually carried, to the character"
    )
    # The write itself went fine, and the row says so: `message_status` describes the WRITER, so it
    # can never be the column that tells a withheld wording from a missing one. That distinction is
    # the message_llm/message_source pair above and nothing else.
    assert (row["message_status"], row["llm_provider"]) == ("ok", "gemini")


def test_delivery_off_survives_a_writer_that_raises(monkeypatch):
    """A backend failure must cost nothing at all when its output was never going to be sent.

    The write now happens on a path prd runs every cycle, so this is no longer a dev-only risk: a
    raise here would take the push with it for a wording nobody would have read.
    """
    import llm_message

    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(llm_message, "generation_enabled", lambda: True)
    monkeypatch.setattr(llm_message, "delivery_enabled", lambda: False)

    def boom(*a, **k):
        raise RuntimeError("Vertex exploded")

    monkeypatch.setattr(llm_message, "write_message_detailed", boom)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    assert len(sent) == 1, "a failed write must not cost the notification"
    assert "82 % sjanse for innstilling" in sent[0]["body"]


def test_the_write_budgets_are_unchanged_by_the_delivery_switch(monkeypatch):
    """The three things that suppress a write still suppress it when delivery is off.

    Turning the flag into a send-time selector widens WHEN the writer runs, and the risk is that it
    widens the budgets with it -- prd would then start spending Vertex calls it never spent before,
    on wordings it does not send. Cap, give-up counter and the "no message writing without push"
    rule are asserted here against a delivery-off deployment, since that is the one about to be
    enabled.
    """
    import llm_message

    monkeypatch.setattr(llm_message, "delivery_enabled", lambda: False)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    writes = []

    def failing_write(*a, outcome=None, **k):
        # `rejected` rather than a bare None: since 2026-08-22 the give-up counter this test is
        # about is the PAYLOAD one, and only a status in `_PAYLOAD_FAILURES` charges it. A bare None
        # now means "no backend was asked", which correctly charges nothing and would retry forever.
        writes.append(1)
        if outcome is not None:
            outcome["status"] = "rejected"

    monkeypatch.setattr(varsel, "_write_message", failing_write)

    _reset_state()
    monkeypatch.setattr(varsel, "_MAX_LLM_CALLS_PER_CYCLE", 0)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert writes == [], "the per-cycle cap still bounds writes"

    _reset_state()
    monkeypatch.setattr(varsel, "_MAX_LLM_CALLS_PER_CYCLE", 8)
    _register(DEVICE)
    for _ in range(10):  # ten poller ticks on one live situation, every write failing
        varsel.check_and_notify(SNAPSHOT)
    assert len(writes) == varsel._MAX_MESSAGE_ATTEMPTS, (
        f"the give-up counter still stops at {varsel._MAX_MESSAGE_ATTEMPTS}, got {len(writes)}"
    )

    writes.clear()
    _reset_state()
    _register(DEVICE)
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    varsel.check_and_notify(SNAPSHOT)
    # Still true after KTD4 (2026-09-08), and the reason is now stated rather than implied: the
    # rule was never "no keypair, no writing" but "no reader, no writing", and with no client
    # channel wired -- this suite's default, and every deployment's until the store lands -- a
    # missing keypair means there is no reader on any channel. The companion case, where a client
    # subscription IS the reader, is
    # `test_a_webhook_subscription_matches_and_is_written_for_without_a_keypair`.
    assert writes == [], "no deliverable recipient on any channel -- text exists to be delivered"
    assert varsel.webhook_channel_enabled() is False


def test_two_devices_share_one_write_with_delivery_off(monkeypatch):
    """R6 does not depend on which wording is sent: one write, and identical text on both devices.

    Worth pinning separately because the delivery gate sits inside the per-device delivery loop --
    the one place a per-device decision could creep back in and give two travellers on one trip two
    different texts.
    """
    import llm_message

    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(llm_message, "delivery_enabled", lambda: False)
    written = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, *, journey_key, message_input, **_: (
            written.append(journey_key) or "Skrevet melding."
        ),
    )
    _register("dev-first-0001")
    _register("dev-second-002")
    varsel.check_and_notify(SNAPSHOT)

    assert len(written) == 1, "one written message per journey definition, not per device"
    assert len(sent) == 2 and _wording(sent[0]) == _wording(sent[1])
    assert _wording(sent[0]) != "Skrevet melding.", "delivery is off; the template is what goes out"


def test_a_broken_message_input_costs_its_own_column_not_the_cycle(monkeypatch):
    """One journey's awkward input must not take the whole cycle's decision log with it -- the
    same rule alternatives.py learned when a malformed reply silently dropped every alert.

    The input now backs the wording too, so this pins both halves: the column is NULL (nothing was
    built, and the row must not claim otherwise) *and* the push still says something, from the
    alert's own figures.
    """
    import llm_message

    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")

    def boom(*a, **k):
        raise ValueError("unserialisable")

    monkeypatch.setattr(llm_message, "build_message_input", boom)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_input"] is None
    assert row["message"], "the decision itself is still recorded in full"
    assert "82 % sjanse for innstilling" in sent[0]["body"], "and the push still carries a body"
    # The degraded wording is recorded as a WORDING and never as an input: it came from
    # `_message_input_from_alert`, which no writer was ever shown, so message_deterministic is
    # populated (it is what the push said) beside a NULL message_input (nothing was built).
    assert row["message_deterministic"] == _wording(sent[0])


def test_ensure_table_backs_off_after_a_failure(monkeypatch):
    """A permanently failing DDL must not re-issue a BigQuery job every 60 s poller tick."""
    import decisions

    _reset_state()
    log = _use_decision_log(monkeypatch, query_error=RuntimeError("permission denied"))
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    varsel.check_and_notify(SNAPSHOT)

    assert log.queries == 1, "the failed CREATE must not be retried on the very next cycle"
    assert decisions._ensure_failed_at is not None
    assert log.rows == [], "no rows are written while the table is not known to exist"


def test_journey_handlers_are_not_coroutines():
    """They reach the impact provider, which can make a blocking Journey Planner call, so FastAPI
    must run them in the anyio threadpool. As `async def` they would block the single-worker event
    loop and freeze /health (review 2026-07-29)."""
    import inspect

    assert not inspect.iscoroutinefunction(varsel.list_journeys)
    assert not inspect.iscoroutinefunction(varsel.create_journey)


def test_request_path_does_not_call_the_journey_planner(monkeypatch):
    """The poller opts into the alternative lookup; the request path must not, or a device with 20
    journeys x 2 windows would fan out ~40 blocking external calls on one GET."""
    _reset_state()
    import alternatives

    calls = []
    monkeypatch.setattr(alternatives, "fetch_candidates", lambda *a, **k: calls.append(1) or [])
    _register(DEVICE)
    calls.clear()
    r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    assert r.status_code == 200
    assert calls == [], "GET /varsel-api/journeys must not consult the Journey Planner"


def test_listing_surfaces_the_alternative_the_poller_found(monkeypatch):
    """The field is populated from the poller's cache. It used to be structurally null here, because
    the request path skips the lookup and nothing carried the result across (review 2026-07-29)."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: "Ta R10 i stedet.")
    fake_alt = alternatives.AlternativeJourney(
        departure_time=DEP, arrival_time=DEP + timedelta(minutes=30),
        duration_min=30, minutes_saved=12, legs=[],
    )
    real_match = varsel.match_journey

    def with_alt(journey, now=None, *, with_alternative=False, standing=None):
        alerts = real_match(journey, now, with_alternative=with_alternative, standing=standing)
        if with_alternative:  # emulate the poller's JP hit
            for a in alerts:
                a.alternative_journey = fake_alt
        return alerts

    monkeypatch.setattr(varsel, "match_journey", with_alt)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    alerts = r.json()["journeys"][0]["alerts"]
    assert alerts and alerts[0]["alternative_journey"] is not None
    assert alerts[0]["alternative_journey"]["minutes_saved"] == 12


def test_an_alternative_found_on_the_canonical_ref_reaches_a_collapsed_refs_alert(monkeypatch):
    """The two records of "is there a faster way?" must not disagree — and only for the same train.

    varsel asks the Journey Planner on the CANONICAL stop ref only (match_journey's
    `pair_index == 0`), so when a situation's worst reading arrives from a collapsed ref -- a
    station's bus side, a ferry berth registered twice -- that alert's own /impact response was asked
    with with_alternative=False and carries none. Building the message input off the response
    recorded the decision with has_alternative=true and alt_lines filled in, beside an input with no
    `alternativ_reise`: the advice worth giving, withheld from the model and from the template both.

    What changed on 2026-08-12 is which alerts the answer may reach. An alternative is selected
    against ONE train's aimed arrival, so it transfers to a collapsed ref's reading of **that same
    train** -- same deadline, same answer -- and to nothing else. The second situation below is the
    other case, and it used to inherit too: a different train, recorded only on the collapsed ref,
    which is the reason that ref is asked about separately at all.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: None)
    varsel.set_stop_aliases({"A2": "A"})  # place_refs("A") == ("A", "A2")

    fake_alt = alternatives.AlternativeJourney(
        departure_time=DEP, arrival_time=DEP + timedelta(minutes=25),
        duration_min=25, minutes_saved=17,
        legs=[alternatives.AlternativeLeg(mode="rail", line="VYG:Line:R10", public_code="R10",
                                          from_name="Oslo S", to_name="Lillehammer")],
    )
    # The selection rule has its own tests; what this one is about is the back-fill, so the whole
    # fetch -> score -> select chain is short-circuited to one known answer.
    monkeypatch.setattr(impact.alternatives, "fetch_candidates", lambda *a, **k: [])
    monkeypatch.setattr(impact.alternatives, "select_best", lambda *a, **k: fake_alt)

    # S1: ONE train, recorded on both refs of the place -- the ordinary shape of a station whose two
    # sides each publish their own call. The canonical ref carries the milder reading and spends the
    # Journey Planner call; the collapsed ref's reading is worse, so it is the one that wins and the
    # response the alert carries has no lookup on it. Same train, so the answer transfers.
    # S2: a train only the collapsed ref records. Nobody ever looked it up.
    _use_snapshot(
        {
            "S1": [
                FakeCall("t1", "A", 1, DEP, p_cancel=0.20, p_impact_dep=0.70),
                FakeCall("t1", "B", 5, None, aimed_arr=DEP + timedelta(minutes=40)),
                FakeCall("t1", "A2", 1, DEP, p_cancel=0.82, p_impact_dep=0.95),
            ],
            "S2": [
                FakeCall("stranger", "A2", 1, DEP, p_cancel=0.82, p_impact_dep=0.95,
                         situation_number="S2"),
                FakeCall("stranger", "B", 5, None, aimed_arr=DEP + timedelta(minutes=45),
                         situation_number="S2"),
            ],
        }
    )
    _register(DEVICE)
    varsel.check_and_notify(_active_snapshot["value"])

    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["jkey"] == "t1"
    assert row["stop_place"] == "A2", "the collapsed ref's reading must be the one that won"
    assert row["has_alternative"] is True
    payload = json.loads(row["message_input"])
    assert payload["alternativ_reise"]["minutter_spart"] == 17, (
        "the flat columns and the input the message was written from must agree"
    )

    stranger = next(r for r in log.rows if r["situation_number"] == "S2")
    assert stranger["jkey"] == "stranger"
    assert stranger["has_alternative"] is False, (
        "a train nobody looked up must not inherit another train's escape route"
    )
    assert stranger["alt_status"] == "not_worth_lookup", (
        "and it is recorded as never asked, not as asked-and-empty"
    )


# ---- a superseded alternative stops being served ----------------------------------------------
# Both poller caches are pruned when the SITUATION ends, which can be 12 h after the tick that
# filled them, while the alerts underneath are re-scored every 60 s. Until 2026-08-06 nothing
# cleared an entry any earlier, because the old selection rule found an alternative "effectively
# never"; both answers are routine now, and one of them ("stay on your own train") contradicts what
# may already be cached and quoted in a written message.

# The train SNAPSHOT describes. A verdict must NAME it, or match_journey strips it as a claim about
# somebody else's train (an alert whose worst reading came from a collapsed ref).
_ALT_SUBJECT = ("VYG", "t1")

# Same train, same departure -- so the same message key -- but eased off well under every gate.
SNAPSHOT_EASED = {
    "S1": [
        FakeCall("t1", "A", 1, DEP, p_cancel=0.06, p_impact_dep=0.30),
        FakeCall("t1", "B", 5, None, aimed_arr=DEP + timedelta(minutes=40)),
    ]
}


def _selection_outcome(monkeypatch, value):
    """Drive /impact's alternative selection to a known `(journey, original_is_best, subject)`.

    Replaces fetch -> score -> select wholesale: the rule has its own hermetic suite, and what these
    checks are about is what the poller does with each of the three answers it can come back with.
    Returns a mutable holder so a test can change the answer between cycles.

    The tuple is widened to an `impact.AlternativeOutcome` here rather than at every call site: the
    three values travel together from the lookup all the way to the decision row, and the field order
    is the same one these tests have always written.
    """
    outcome = {"value": value}
    monkeypatch.setattr(
        impact,
        "_best_remaining_journey",
        lambda cells, **kw: impact.AlternativeOutcome(*outcome["value"]),
    )
    return outcome


def _numbered_messages(monkeypatch):
    """A writer that returns a different text each time, so a reused message is distinguishable from
    a re-written one (both are non-null, which is why counting calls alone is not enough)."""
    written = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda *a, **k: written.append(1) or f"Melding {len(written)}.",
    )
    return written


def _listed_alert():
    r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    assert r.status_code == 200, r.text
    alerts = r.json()["journeys"][0]["alerts"]
    assert alerts, "the synthetic snapshot should keep producing a match"
    return alerts[0]


def _some_alternative(minutes_out=5):
    return alternatives.AlternativeJourney(
        departure_time=DEP + timedelta(minutes=minutes_out),
        arrival_time=DEP + timedelta(minutes=minutes_out + 30),
        duration_min=30, minutes_saved=10, legs=[],
    )


def test_an_alternative_the_selection_has_decided_against_stops_being_offered(monkeypatch):
    """`original_is_best` is the answer that did not meaningfully exist before this change: the
    selection ran, over a real pool, and chose the traveller's own train. Nothing in the caching
    layer had ever been built to clear an alternative, so the card kept offering a superseded escape
    route -- now beside advice that says the opposite."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _numbered_messages(monkeypatch)
    outcome = _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)

    varsel.check_and_notify(SNAPSHOT)
    alert = _listed_alert()
    assert alert["alternative_journey"] is not None
    assert alert["message"] == "Melding 1."

    outcome["value"] = (None, True, _ALT_SUBJECT)  # "bli sittende" -- your own train is still best
    varsel.check_and_notify(SNAPSHOT)
    alert = _listed_alert()
    assert alert["alternative_journey"] is None, (
        "the card must stop advising an alternative the selection has since decided against"
    )
    assert alert["message"] == "Melding 2.", (
        "the text was written from that alternative and names its departure time"
    )
    assert len(written) == 2


def test_a_match_that_eased_below_the_gate_carries_neither_cache(monkeypatch):
    """The commonest way this goes stale, and the one the old code could not reach: when nothing is
    alert-worthy any more, check_and_notify takes its early return -- which sat ABOVE every pop."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _numbered_messages(monkeypatch)
    _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert _listed_alert()["alternative_journey"] is not None

    _use_snapshot(SNAPSHOT_EASED)
    varsel.check_and_notify(SNAPSHOT_EASED)
    alert = _listed_alert()
    assert alert["alertworthy"] is False
    assert alert["alternative_journey"] is None
    assert alert["message"] is None, (
        "last hour's wording must not head a card showing this tick's mild numbers"
    )


def test_an_unchanged_alternative_does_not_re_write_the_message(monkeypatch):
    """Invalidation must not become a per-cycle LLM call: `ok_cached` is what keeps a 12 h situation
    inside _MAX_LLM_CALLS_PER_CYCLE. The alternative is re-selected every tick and the winner is
    stable by construction (select_best's tie-break), so an unchanged answer must reuse the text."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _numbered_messages(monkeypatch)
    _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)

    varsel.check_and_notify(SNAPSHOT)
    varsel.check_and_notify(SNAPSHOT)
    assert len(written) == 1, "an unchanged alternative must not cost a second write"
    assert _listed_alert()["message"] == "Melding 1."
    key = next(iter(varsel._messages))
    assert varsel._message_meta[key]["status"] == "ok_cached"


def test_a_rescoring_re_writes_the_wording_rather_than_reusing_it(monkeypatch):
    """The other half of the test above, and the behavioural half of the key's own suite.

    A wording quotes `innstilling_prosent` and both `forsinkelse_min` figures, and
    `varsel._webhook_payload` publishes exactly those live beside it as `probabilities` and `delay`
    -- so a text reused across a rescoring is a text that contradicts the numbers in its own
    payload. That shipped: a caller of `GET /journey-alerts` read «89 % sjanse for innstilling»
    next to `cancellation: 0.1737` and a 21-38 min delay, because the wording had been written
    hours earlier when cancellation was still the likely outcome.

    `notification_wording.wording_key` carries the prediction snapshot the alert was scored
    against, so moving it alone is a miss -- nothing else about this train changes between the two
    cycles here, which is what makes the snapshot the thing under test. The test above is the
    control: same snapshot, one write, `ok_cached`.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _numbered_messages(monkeypatch)
    _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)

    # The module-level provider stamps `None`, which keys as "" and reuses as it always did -- so
    # every other suite in this file is unaffected and this is the one that moves the stamp.
    stamp = {"value": datetime(2026, 9, 22, 6, 0, tzinfo=UTC)}
    impact.configure(snapshot_provider=lambda: (_active_snapshot["value"], stamp["value"]))
    try:
        varsel.check_and_notify(SNAPSHOT)
        assert len(written) == 1, "the first cycle writes"

        stamp["value"] += timedelta(minutes=5)
        varsel.check_and_notify(SNAPSHOT)
        assert len(written) == 2, (
            "a rescored train reused a wording written against the previous snapshot; the figures "
            "in its payload are this cycle's and the sentence quoting them is not"
        )
        assert all(m["status"] == "ok" for m in varsel._message_meta.values()), (
            "a fresh write must not be filed as `ok_cached` -- that value is what /historikk and "
            "the wording comparison read as 'the text came from an earlier input'"
        )
    finally:
        impact.configure(snapshot_provider=lambda: (_active_snapshot["value"], None))


def test_a_message_whose_alternative_has_departed_is_replaced(monkeypatch):
    """A cached text names a specific departure time and is reused for the situation's whole life.
    Once that train has gone the text is advice to catch something that has already left -- so the
    alternative and the wording built on it go together, and the next cycle writes a fresh one."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _numbered_messages(monkeypatch)
    outcome = _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)

    # Time passes: the offered train leaves, and this cycle establishes nothing new (a Journey
    # Planner outage, the fetch budget, a collapsed ref -- all of them land here).
    key = next(iter(varsel._alternatives))
    varsel._alternatives[key] = alternatives.AlternativeJourney(
        departure_time=datetime.now(UTC) - timedelta(minutes=1),
        arrival_time=datetime.now(UTC) + timedelta(minutes=25),
        duration_min=26, minutes_saved=5, legs=[],
    )
    outcome["value"] = (None, False, _ALT_SUBJECT)
    varsel.check_and_notify(SNAPSHOT)

    assert key not in varsel._alternatives
    assert len(written) == 2, "the text naming the departed train must not be reused"
    assert _listed_alert()["message"] == "Melding 2."


def test_a_failing_cache_reconciliation_costs_the_cache_not_the_cycle(monkeypatch):
    """`_reconcile_caches` was called bare, outside the per-journey guard around `match_journey`.

    A raise there unwound out of check_and_notify entirely: the remaining journeys were never
    scored, loop 2 never ran (NO pushes at all for the cycle) and `_record_decisions` never ran (no
    rows either) -- a strictly larger blast radius than the 2026-07-29 incident this file's
    defence-in-depth exists to prevent. What it touches is duck-typed (a provider's impact response,
    a cached alternative, an aware/naive datetime comparison), so "it cannot raise" is an assumption
    about somebody else's object. Keeping one cycle's stale cache is the smaller failure by far.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")

    def boom(*a, **k):
        raise AttributeError("'ImpactResponse' object has no attribute 'original_is_best'")

    monkeypatch.setattr(varsel, "_reconcile_caches", boom)
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)  # must not raise

    assert len(sent) == 1, "the traveller is still told"
    assert [r["situation_number"] for r in log.rows] == ["S1"], "and the decision is still recorded"


def test_departed_train_produces_no_alerts(monkeypatch):
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _use_snapshot(SNAPSHOT_DEPARTED)
    _register_matching_journey()
    # The situation is still open, but its train left hours ago: no live match, no push.
    varsel.check_and_notify(SNAPSHOT_DEPARTED)
    assert sent == []
    listing = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()
    assert listing["journeys"][0]["alerts"] == []


def test_client_log():
    r = client.post(
        "/varsel-api/client-log",
        json={
            "context": "fetch",
            "message": "GET /varsel-api/journeys: TypeError: Failed to fetch",
            "device_id": DEVICE,
            "url": "/varsel/",
        },
    )
    assert r.status_code == 200 and r.json()["status"] == "ok"
    # Validation: an empty message is rejected.
    assert client.post("/varsel-api/client-log", json={"context": "fetch", "message": ""}).status_code == 422


def test_transient_410_keeps_fresh_device(monkeypatch):
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "gone")
    _register_matching_journey()
    # A 404/410 on a freshly-created subscription is treated as transient -> device kept.
    varsel.check_and_notify(SNAPSHOT)
    assert DEVICE in varsel._devices
    # Age it past the grace window -> a 410 now drops it.
    with varsel._state_lock:
        varsel._devices[DEVICE]["created_ts"] = "2000-01-01T00:00:00+00:00"
    varsel.check_and_notify(SNAPSHOT)
    assert DEVICE not in varsel._devices


def test_a_lease_lost_mid_fan_out_submits_no_new_send_and_marks_the_ones_that_went(monkeypatch):
    """The poller lease inside the fan-out (zero-downtime U2, KTD4). Two journeys on one device are
    sent in order; the lease is lost while the first send is in flight. That send completes and is
    marked like any other; the second is never submitted and nothing is marked for it, so the
    successor offers it again from the store's marks."""
    _reset_state()
    leading = {"yes": True}
    sent = []

    def _send(sub, payload):
        sent.append(payload)
        leading["yes"] = False  # lost while this send was in flight
        return "sent"

    monkeypatch.setattr(varsel, "_send_push", _send)
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    first = _register_journey(DEVICE)
    second = client.post(
        "/varsel-api/journeys",
        json={
            "device_id": DEVICE, "from_stop": "A", "from_name": "Oslo S", "to_stop": "B",
            "to_name": "Lillehammer", "begin": "00:01", "end": "23:59", "days": [0, 1, 2, 3, 4, 5, 6],
        },
    ).json()["journey_id"]
    varsel.check_and_notify(SNAPSHOT, should_continue=lambda: leading["yes"])
    assert len(sent) == 1, "no new send after the lease said stop"
    marked = {k.split("|", 1)[0] for k in varsel._notified}
    assert len(marked & {first, second}) == 1, "the completed send is marked, the withdrawn one not"
    # Asked before the delivery too: a pass that starts already demoted sends nothing at all.
    _reset_state()
    sent.clear()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    varsel.check_and_notify(SNAPSHOT, should_continue=lambda: False)
    assert sent == [] and not varsel._notified


def test_the_fan_out_beats_once_per_completed_send(monkeypatch):
    """A slow push service is progress, not a wedge: each completed send beats the heartbeat the
    lease renews against (U2)."""
    beats = []
    monkeypatch.setattr(varsel, "_beat_provider", lambda: beats.append(1))
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    varsel.deliver_to_devices(
        {"dev-a": [1, 2], "dev-b": [3]}, lambda item: ({"endpoint": "https://p.example/x"}, {})
    )
    assert len(beats) == 3


def test_deliver_to_devices_stops_a_device_at_gone_but_not_the_others(monkeypatch):
    """Direct pin of the extracted fan-out seam (shared with togvarsel_notify): sends stay
    sequential and ordered WITHIN a device, a "gone" stops that device's REMAINING items only,
    and results come back flattened in per-device order — the contract loop 2's dedup and drop
    bookkeeping is written against."""
    calls = []

    def _fake_send(sub, payload):
        calls.append((sub["endpoint"], payload["n"]))
        return "gone" if payload["n"] == "a2" else "sent"

    monkeypatch.setattr(varsel, "_send_push", _fake_send)
    per_device = {
        "dev-a": [("a1", {"n": "a1"}), ("a2", {"n": "a2"}), ("a3", {"n": "a3"})],
        "dev-b": [("b1", {"n": "b1"})],
    }
    results = varsel.deliver_to_devices(
        per_device, lambda item: ({"endpoint": f"https://p.example/{item[0]}"}, item[1])
    )
    # a3 was never attempted: its device died at a2. dev-b is untouched by dev-a's fate.
    assert [(d, i[0], r) for d, i, r, _p, _e in results] == [
        ("dev-a", "a1", "sent"), ("dev-a", "a2", "gone"), ("dev-b", "b1", "sent"),
    ]
    assert sorted(c[1] for c in calls) == ["a1", "a2", "b1"]
    assert varsel.deliver_to_devices({}, lambda item: item) == []  # no pool spun up for nothing


def test_test_push_fresh_410_is_425_not_dropped(monkeypatch):
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "gone")
    r = client.post("/varsel-api/test", json={"device_id": DEVICE})
    assert r.status_code == 425  # "try again shortly", subscription still propagating
    assert DEVICE in varsel._devices  # not dropped


def test_test_push(monkeypatch):
    _reset_state()
    # No device yet -> 404.
    assert client.post("/varsel-api/test", json={"device_id": DEVICE}).status_code == 404
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    r = client.post("/varsel-api/test", json={"device_id": DEVICE})
    assert r.status_code == 200 and r.json()["status"] == "sent"


def test_state_persisted_to_file():
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    with open(_STATE_PATH) as fh:
        data = json.load(fh)
    assert DEVICE in data["devices"]


# ---- delete-all («Slett alt») + consent version -------------------------------------------------
# The privacy plan's two backend halves (docs/plans/2026-08-31-001): a one-request deletion of
# everything keyed to a device (GDPR art. 17), and a provable record of which consent text a
# registration was shown (art. 7). The delete-all endpoint is deliberately NOT delete_device:
# that one is «Skru av» (forget the push subscription, keep the journeys) and gets its own pin
# below so the two contracts cannot quietly merge.

_PAYLOAD = {
    "device_id": DEVICE,
    "from_stop": "A",
    "from_name": "Oslo S",
    "to_stop": "B",
    "to_name": "Lillehammer",
    "begin": "00:00",
    "end": "23:59",
    "days": [0, 1, 2, 3, 4, 5, 6],
}


@contextmanager
def _capture_varsel_logs():
    """Collect varsel's log records so a test can assert on the structured `fields` payloads."""
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collector()
    before_level = varsel.logger.level
    varsel.logger.addHandler(handler)
    varsel.logger.setLevel(logging.INFO)
    try:
        yield records
    finally:
        varsel.logger.removeHandler(handler)
        varsel.logger.setLevel(before_level)


def _events(records, name: str) -> list[dict]:
    return [f for f in (getattr(r, "fields", {}) for r in records) if f.get("event") == name]


def test_delete_all_removes_device_journeys_and_notified_state():
    """The server half of «Slett alt»: one request removes the device record, every journey the
    device registered, and the journeys' _notified dedup keys — from module state AND from the
    persisted state file, which is what a redeploy would restore (R9)."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid1 = _register_journey(DEVICE)
    jid2 = _register_journey(DEVICE)
    with varsel._state_lock:
        varsel._notified.add(f"{jid1}|S1")
        varsel._notified.add(f"{jid2}|S1")
        varsel._save_state()  # the dedup keys must demonstrably reach the state file first
    with _capture_varsel_logs() as records:
        r = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ok", "journeys_deleted": 2}
    assert client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"] == []
    assert DEVICE not in varsel._devices
    assert not any(k.split("|", 1)[0] in {jid1, jid2} for k in varsel._notified)
    with open(_STATE_PATH) as fh:
        data = json.load(fh)
    assert DEVICE not in data["devices"]
    assert jid1 not in data["journeys"] and jid2 not in data["journeys"]
    assert not any(k.split("|", 1)[0] in {jid1, jid2} for k in data["notified"])
    # The art. 17 execution record: exactly one structured line, with the count.
    events = _events(records, "varsel_delete_all")
    assert len(events) == 1
    assert events[0]["device_id"] == DEVICE and events[0]["journeys_deleted"] == 2


def test_delete_all_leaves_other_devices_untouched():
    _reset_state()
    other = "dev-other-98765"
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    client.post("/varsel-api/devices", json={"device_id": other, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    other_jid = _register_journey(other)
    with varsel._state_lock:
        varsel._notified.add(f"{other_jid}|S1")
    r = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert r.status_code == 200 and r.json()["journeys_deleted"] == 1
    assert other in varsel._devices
    listing = client.get(f"/varsel-api/journeys?device_id={other}").json()["journeys"]
    assert [j["journey_id"] for j in listing] == [other_jid]
    assert f"{other_jid}|S1" in varsel._notified


def test_delete_all_unknown_id_is_idempotent_and_does_zero_io(monkeypatch):
    """An unknown device_id answers 200 with zero deletions, twice — and the no-op path must do
    ZERO I/O: every mutation holds _state_lock across a blocking GCS upload, so an unauthenticated
    endpoint that saved state on every random UUID would be free write amplification. No log
    either — nothing happened."""
    _reset_state()
    saves = []
    # `varsel_state.save_state` and not `varsel._save_state`: the erasure persists through the seam,
    # so a patch on the delegator would leave the real write in place and this assertion would pass
    # while the endpoint uploaded a blob per random UUID.
    monkeypatch.setattr(varsel_state, "save_state", lambda: saves.append(1) or True)
    with _capture_varsel_logs() as records:
        for _ in range(2):
            r = client.delete("/varsel-api/devices/dev-nobody-1234/data")
            assert r.status_code == 200
            assert r.json() == {"status": "ok", "journeys_deleted": 0}
    assert saves == []
    assert _events(records, "varsel_delete_all") == []


def test_delete_all_rejects_out_of_bounds_device_ids():
    """The path param mirrors the body models' device_id bounds (8..100). No charset pattern:
    the legacy fallback shape dev-<ts>-<rand> must stay legal."""
    _reset_state()
    assert client.delete(f"/varsel-api/devices/{'x' * 101}/data").status_code == 422
    assert client.delete("/varsel-api/devices/short/data").status_code == 422


def test_every_device_id_parameter_holds_the_body_models_bounds():
    """The list, the journey delete and «Skru av» take device_id outside a body model, so they
    restate DeviceIn's 8..100 themselves: each is a store read (or write) on a public route.
    An empty path segment never reaches the route at all, so only the query form tries ""."""
    _reset_state()
    for bad in ("", "short", "x" * 101):
        assert client.get("/varsel-api/journeys", params={"device_id": bad}).status_code == 422, bad
        assert client.delete("/varsel-api/journeys/j-1", params={"device_id": bad}).status_code == 422, bad
    for bad in ("short", "x" * 101):
        assert client.delete(f"/varsel-api/devices/{bad}").status_code == 422, bad
    assert client.get("/varsel-api/journeys", params={"device_id": "x" * 100}).status_code == 200


def test_a_device_id_carrying_a_slash_is_refused_and_nothing_else_is():
    """A device_id becomes a Firestore document id, and the client splits a document path on "/",
    so "aaaaaaaa/x/bbbbbbbb" would write the nested document devices/aaaaaaaa/x/bbbbbbbb -- outside
    the device ceiling, the TTL policy and the export. Every route that takes the id from a body or
    the query string refuses a "/", and refuses nothing else: the ids the PWA mints, an id with a
    character outside any charset still answer as they did before. (The empty query value is refused
    by the 8..100 bounds, see test_every_device_id_parameter_holds_the_body_models_bounds.)"""
    _reset_state()
    slashed = "aaaaaaaa/x/bbbbbbbb"

    def refused(r):
        assert r.status_code == 422, r.text
        assert r.json()["detail"][0]["loc"][-1] == "device_id", r.text

    refused(client.post("/varsel-api/devices", json={"device_id": slashed, "subscription": SUBSCRIPTION}))
    refused(client.post("/varsel-api/journeys", json={"device_id": slashed, **JOURNEY_BODY}))
    refused(client.post("/varsel-api/test", json={"device_id": slashed}))
    refused(client.get("/varsel-api/journeys", params={"device_id": slashed}))
    refused(client.delete("/varsel-api/journeys/j-unknown", params={"device_id": slashed}))

    for kept in ("0b6f2c1e-3d4a-4f5b-8c9d-0e1f2a3b4c5d", "dev-1760000000000-k3j4h5g6f7", "dev.12345678"):
        r = client.post("/varsel-api/devices", json={"device_id": kept, "subscription": SUBSCRIPTION})
        assert r.status_code == 200, (kept, r.text)
    assert client.get("/varsel-api/journeys", params={"device_id": ""}).status_code == 422


def test_delete_all_without_a_device_record_still_deletes_journeys():
    """Push never enabled → no device record, but the journeys are still the user's data."""
    _reset_state()
    _register_journey(DEVICE)
    r = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert r.status_code == 200 and r.json()["journeys_deleted"] == 1
    assert client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"] == []


def test_delete_device_keeps_journeys():
    """«Skru av» vs «Slett alt»: the existing DELETE /devices/{id} forgets only the push
    subscription — the registered journeys survive it. First-ever pin of that contract, added
    beside delete-all so the two endpoints' semantics cannot quietly merge."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    assert client.delete(f"/varsel-api/devices/{DEVICE}").status_code == 200
    assert DEVICE not in varsel._devices
    listing = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    assert [j["journey_id"] for j in listing] == [jid]


def _age_device(device: str, minutes: int) -> None:
    """Back-date a device record past `_SUBSCRIPTION_GRACE`, so a gone result actually drops it."""
    with varsel._state_lock:
        varsel._devices[device]["created_ts"] = (
            datetime.now(UTC) - timedelta(minutes=minutes)
        ).isoformat()


def test_turning_push_off_leaves_a_tombstone_that_explains_the_kept_journeys():
    """«Skru av» keeps the journeys (previous test) and, since 2026-09-04, records WHY the record
    is gone. Without it the device report cannot tell a traveller who turned notifications off
    from one who never turned them on — and prd's orphaned journeys are mostly the latter."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    signup = varsel._devices[DEVICE]["created_ts"]
    _register_journey(DEVICE)
    _register_journey(DEVICE)
    assert client.delete(f"/varsel-api/devices/{DEVICE}").status_code == 200
    tomb = varsel._device_tombstones[DEVICE]
    assert tomb["reason"] == "turned_off"
    assert tomb["created_ts"] == signup
    assert tomb["journeys"] == 2
    assert tomb["ts"] >= signup


def test_an_expired_subscription_leaves_a_tombstone_with_the_expired_reason():
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    # Inside the grace window a gone result is treated as propagation delay and drops nothing.
    assert varsel.handle_gone_device(DEVICE) is False
    assert DEVICE in varsel._devices and DEVICE not in varsel._device_tombstones
    _age_device(DEVICE, minutes=60)
    assert varsel.handle_gone_device(DEVICE) is True
    assert DEVICE not in varsel._devices
    assert varsel._device_tombstones[DEVICE]["reason"] == "expired"
    assert varsel._device_tombstones[DEVICE]["journeys"] == 1


def test_a_record_with_no_journeys_leaves_no_tombstone():
    """Nothing to explain, so nothing is kept — or the map would accumulate an id per device that
    ever turned notifications off, forever."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    assert client.delete(f"/varsel-api/devices/{DEVICE}").status_code == 200
    assert DEVICE not in varsel._device_tombstones


def test_re_registering_restores_the_original_signup_and_clears_the_tombstone():
    """A lapse — «Skru av» then «Slå på varsler», or an expired subscription the service worker
    renews — must not read as a new signup on the device report."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _age_device(DEVICE, minutes=60)
    signup = varsel._devices[DEVICE]["created_ts"]
    _register_journey(DEVICE)
    client.delete(f"/varsel-api/devices/{DEVICE}")
    assert DEVICE in varsel._device_tombstones
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    assert varsel._devices[DEVICE]["created_ts"] == signup
    assert DEVICE not in varsel._device_tombstones


def test_the_tombstone_goes_with_the_last_journey():
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    first = _register_journey(DEVICE)
    second = _register_journey(DEVICE)
    client.delete(f"/varsel-api/devices/{DEVICE}")
    assert client.delete(f"/varsel-api/journeys/{first}?device_id={DEVICE}").status_code == 200
    assert DEVICE in varsel._device_tombstones, "one journey is still left to explain"
    assert client.delete(f"/varsel-api/journeys/{second}?device_id={DEVICE}").status_code == 200
    assert DEVICE not in varsel._device_tombstones


def test_delete_all_erases_the_tombstone_too():
    """An art. 17 erasure keeps no marker of what it erased — and a stale marker alone is still
    worth a save, so the empty-work shortcut must not skip it."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    client.delete(f"/varsel-api/devices/{DEVICE}")
    assert DEVICE in varsel._device_tombstones
    r = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert r.status_code == 200 and r.json()["journeys_deleted"] == 1
    assert DEVICE not in varsel._device_tombstones
    # Erasing a device that still holds its record writes none either.
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert DEVICE not in varsel._device_tombstones and DEVICE not in varsel._devices


def test_a_failed_erasure_restores_the_tombstone_with_everything_else(monkeypatch):
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    client.delete(f"/varsel-api/devices/{DEVICE}")
    before = dict(varsel._device_tombstones[DEVICE])
    monkeypatch.setattr(varsel_state, "save_state", lambda: False)
    assert client.delete(f"/varsel-api/devices/{DEVICE}/data").status_code == 503
    assert varsel._device_tombstones[DEVICE] == before
    assert len([j for j in varsel._journeys.values() if j["device_id"] == DEVICE]) == 1


def test_tombstones_round_trip_the_state_blob():
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    client.delete(f"/varsel-api/devices/{DEVICE}")
    expected = dict(varsel._device_tombstones)
    blob = varsel._serialize_state()
    assert json.loads(blob)["device_tombstones"] == expected
    varsel._device_tombstones.clear()
    varsel._apply_state(blob)
    assert varsel._device_tombstones == expected
    # A blob written before the key existed loads as "no tombstones", not as an error.
    old = json.loads(blob)
    del old["device_tombstones"]
    varsel._apply_state(json.dumps(old))
    assert varsel._device_tombstones == {}


def test_consent_text_version_is_stored_echoed_and_survives_a_reload():
    _reset_state()
    r = client.post(
        "/varsel-api/journeys", json={**_PAYLOAD, "consent_text_version": "2026-08-31.1"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["consent_text_version"] == "2026-08-31.1"
    jid = r.json()["journey_id"]
    listing = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    assert listing[0]["consent_text_version"] == "2026-08-31.1"
    # The journey record rides the state blob wholesale, so the version must round-trip it: what a
    # redeploy restores is what proves which text this registration was shown.
    blob = varsel._serialize_state()
    with varsel._state_lock:
        varsel._journeys.clear()
    varsel._apply_state(blob)
    assert varsel._journeys[jid]["consent_text_version"] == "2026-08-31.1"


def test_consent_text_version_is_optional_for_old_clients():
    _reset_state()
    r = client.post("/varsel-api/journeys", json=_PAYLOAD)
    assert r.status_code == 200, r.text
    assert r.json()["consent_text_version"] is None


def test_consent_text_version_is_constrained():
    """Every sibling string field on JourneyIn carries bounds; an unbounded client-controlled
    string would ride the state blob on every save and land in a structured log field."""
    _reset_state()
    overlong = "2026-08-31." + "9" * 35  # matches the pattern, blows max_length=40
    r = client.post("/varsel-api/journeys", json={**_PAYLOAD, "consent_text_version": overlong})
    assert r.status_code == 422
    r = client.post(
        "/varsel-api/journeys", json={**_PAYLOAD, "consent_text_version": "not-a-version"}
    )
    assert r.status_code == 422


def test_unknown_extra_fields_on_post_are_still_ignored():
    """Pydantic's default extra='ignore' is what makes the consent rollout safe in both
    directions (old API ignores the field; new API accepts old clients) — pin that no
    model_config tightened it."""
    _reset_state()
    r = client.post("/varsel-api/journeys", json={**_PAYLOAD, "favourite_colour": "red"})
    assert r.status_code == 200, r.text


def test_registration_logs_the_consent_version_but_never_the_route_or_the_digest():
    """The journey_registered event carries consent_text_version and journey_id — never
    from_stop/to_stop or the stop names, and never the journey DIGEST.

    The digest is the point of this test. event="push" already carries device_id + journey_id and
    event="llm_message" carries the digest alone; a record pairing device_id WITH the digest would
    be the first join between the two, and it would make every varsel_decisions row (keyed on that
    same digest) device-linkable through Cloud Logging — while the privacy page this work publishes
    states the decision log «identifiserer ikke enheten din». journey_id identifies the
    registration for consent provenance without minting the cross-log join."""
    _reset_state()
    with _capture_varsel_logs() as records:
        r = client.post(
            "/varsel-api/journeys", json={**_PAYLOAD, "consent_text_version": "2026-08-31.1"}
        )
    assert r.status_code == 200, r.text
    registered = [
        record for record in records
        if getattr(record, "fields", {}).get("event") == "journey_registered"
    ]
    assert len(registered) == 1
    fields = registered[0].fields
    assert fields["consent_text_version"] == "2026-08-31.1"
    assert fields["journey_id"] == r.json()["journey_id"]
    assert fields["device_id"] == DEVICE
    assert "journey_digest" not in fields
    assert "from_stop" not in fields and "to_stop" not in fields
    assert "from_name" not in fields and "to_name" not in fields
    assert all(
        name not in record.getMessage()
        for record in registered
        for name in ("Oslo S", "Lillehammer", '"A"', '"B"')
    )


def test_save_state_reports_the_durable_copy_up_to_date_without_a_bucket():
    """No VARSEL_STATE_BUCKET means there is no durable copy to be stale — the documented
    local-only dev mode — so _save_state reports success. delete_device_data reads this return
    value, and a False here would 503 every erasure in dev and in this suite."""
    _reset_state()
    assert not varsel._STATE_BUCKET, "the suite runs bucket-less; this test is about that mode"
    assert varsel._save_state() is True


def test_save_state_reports_failure_when_a_configured_upload_fails(monkeypatch):
    """The GCS branch keeps its swallow-and-log, but it now SIGNALS. Before this the only trace of
    a failed durable write was a log line nobody reads on the request path, so «Slett alt» could
    answer 200 over a blob that still held everything."""
    _reset_state()

    class _FailingBlob:
        def upload_from_string(self, *a, **k):
            raise RuntimeError("503 backend error")

    monkeypatch.setattr(varsel_state, "_gcs_blob", lambda: _FailingBlob())
    assert varsel._save_state() is False
    # The local file is still written — that half stays best-effort and is unaffected.
    with open(_STATE_PATH) as fh:
        json.load(fh)


def test_delete_all_rolls_back_and_503s_when_the_durable_write_fails(monkeypatch):
    """A GDPR art. 17 erasure must not report success over a durable blob that still holds the
    data: load_state would resurrect it on the next restart, and by then the client has cleared its
    device id, so the resurrected rows are unreachable by the person they belong to.

    The ROLLBACK is what makes the retry correct. Without it the second attempt finds nothing in
    memory, takes the zero-I/O unknown-id path, and answers 200 while the blob is still full."""
    _reset_state()
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid1 = _register_journey(DEVICE)
    jid2 = _register_journey(DEVICE)
    with varsel._state_lock:
        varsel._notified.add(f"{jid1}|S1")
        varsel._notified.add(f"{jid2}|S1")

    real_save = varsel_state.save_state
    durable = {"ok": False}
    monkeypatch.setattr(varsel_state, "save_state", lambda: real_save() and durable["ok"])

    with _capture_varsel_logs() as records:
        r = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert r.status_code == 503, r.text
    assert "Prøv igjen" in r.json()["detail"]
    # Distinct, alertable event — a silently-failed erasure has to be findable in the logs.
    failures = _events(records, "varsel_delete_all_persist_failed")
    assert len(failures) == 1 and failures[0]["device_id"] == DEVICE
    assert _events(records, "varsel_delete_all") == []
    # Everything is still there: memory and the blob agree, which is what lets the retry work.
    assert DEVICE in varsel._devices
    listing = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    assert {j["journey_id"] for j in listing} == {jid1, jid2}
    assert {f"{jid1}|S1", f"{jid2}|S1"} <= varsel._notified

    # The retry, with the durable write healthy again, deletes everything.
    durable["ok"] = True
    r = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ok", "journeys_deleted": 2}
    assert DEVICE not in varsel._devices
    assert client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"] == []
    assert not any(k.split("|", 1)[0] in {jid1, jid2} for k in varsel._notified)


def test_a_journey_deleted_mid_cycle_is_not_pushed_to(monkeypatch):
    """«Slett alt» landing inside the notification fan-out. Loop 2 captures its work items —
    subscription included — before the pool starts, so without a last look just before the send a
    push still reaches the phone after the UI said everything was deleted, and the "sent" result
    writes a _notified key for a journey that no longer exists."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)

    real_deliver = varsel.deliver_to_devices

    def _delete_all_then_deliver(per_device, prepare):
        # The window: the items are collected, the erasure lands, the sends have not gone out.
        assert per_device, "the fan-out must have had something queued for this to be a test"
        assert client.delete(f"/varsel-api/devices/{DEVICE}/data").status_code == 200
        return real_deliver(per_device, prepare)

    monkeypatch.setattr(varsel, "deliver_to_devices", _delete_all_then_deliver)
    varsel.check_and_notify(SNAPSHOT)
    assert sent == []
    assert not any(k.split("|", 1)[0] == jid for k in varsel._notified)


def test_a_single_journey_deleted_mid_cycle_is_not_pushed_to(monkeypatch):
    """The other half of the same window: the device survives («Skru av» was not pressed) but the
    one journey is gone, so the re-check has to look at _journeys and not only at _devices."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)

    real_deliver = varsel.deliver_to_devices

    def _delete_journey_then_deliver(per_device, prepare):
        assert client.delete(f"/varsel-api/journeys/{jid}?device_id={DEVICE}").status_code == 200
        return real_deliver(per_device, prepare)

    monkeypatch.setattr(varsel, "deliver_to_devices", _delete_journey_then_deliver)
    varsel.check_and_notify(SNAPSHOT)
    assert sent == []
    assert DEVICE in varsel._devices
    assert not any(k.split("|", 1)[0] == jid for k in varsel._notified)


# ---------------------------------------------------------------------------- the store backend
# `/varsel` end to end against U12's collections instead of the state blob (U13). The seam's own
# suite covers each method; what these cover is the pair -- `varsel` calling the store backend the
# way it actually calls it -- which is the half neither suite sees on its own. The fake is
# `test_notification_store`'s, for that suite's own reason: it runs the real transaction bodies and
# applies their writes, so what a read sees is what a body wrote.
import test_notification_store as store_suite


def _store_backend(monkeypatch):
    """Point `varsel` at a store-backed seam over a fresh fake. Returns (backend, fake client).

    The three module attributes are recorded through `monkeypatch` BEFORE `_install` overwrites
    them, which is the only ordering that works: `monkeypatch.setattr` remembers what it finds, so
    a call after the install would "restore" the fake permanently. `store_suite._install` has an
    `_uninstall` these tests cannot reach from here, and a leaked fake client is invisible in this
    suite -- these tests want it -- and fails somewhere else entirely.
    """
    ns = varsel_state.notification_store
    monkeypatch.setattr(ns, "_firestore_client", ns._firestore_client)
    monkeypatch.setattr(ns, "_run_transaction", ns._run_transaction)
    monkeypatch.setattr(ns, "_query", ns._query)
    fake = store_suite._FakeClient()
    store_suite._install(fake)
    varsel_state.notification_store.subscription_mirror().reset()
    staged = varsel_state.notification_store._query

    def _restaging_query(name, **kwargs):
        subs = [
            doc
            for path, doc in fake.docs.items()
            if path.startswith(f"{varsel_state.notification_store.SUBSCRIPTIONS}/")
        ]
        devices = [
            doc
            for path, doc in fake.docs.items()
            if path.startswith(f"{varsel_state.notification_store.DEVICES}/")
        ]
        fake.page("device_journeys", varsel_state.notification_store.SUBSCRIPTIONS, subs)
        fake.page("subscription_count", varsel_state.notification_store.SUBSCRIPTIONS, subs)
        fake.page("device_count", varsel_state.notification_store.DEVICES, devices)
        return staged(name, **kwargs)

    varsel_state.notification_store._query = _restaging_query
    return (
        varsel_state.StoreRegistrations(
            client_id=varsel_state.BROWSER_CLIENT_ID, quotas=lambda: (5000, 20000)
        ),
        fake,
    )


def _seed_cycle_mirror(fake) -> None:
    """Seed the subscription mirror from the fake, which is what the poller does before a pass."""
    rows = [
        dict(doc)
        for path, doc in fake.docs.items()
        if path.startswith(f"{varsel_state.notification_store.SUBSCRIPTIONS}/")
    ]
    store_suite._mirror_page(fake, "mirror_seed", rows)
    varsel_state.notification_store.subscription_mirror().seed(now=datetime.now(UTC))


def test_a_journey_registered_against_the_store_is_listed_and_matched(monkeypatch):
    """The request path end to end on the store backend: register a device, register a journey, list
    it back. No cycle has run, so nothing has seeded the mirror -- which is R15's whole point, and
    the failure it prevents is a traveller who registers a journey and is shown an empty list."""
    _reset_state()
    backend, _fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)

    assert client.post(
        "/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION}
    ).status_code == 200
    jid = _register_journey(DEVICE)
    listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    assert [j["journey_id"] for j in listed] == [jid]
    assert listed[0]["from_name"] == "Oslo S" and listed[0]["to_name"] == "Lillehammer"


def test_a_push_against_the_store_marks_the_document_and_the_next_cycle_skips_it(monkeypatch):
    """The plan's second scenario, end to end. The push writes its marks to the journey DOCUMENT,
    and the cycle after it sees them -- from the mirror, which this process's own commit updated,
    which is the reversal of what U12 recorded and the reason it is worth an end-to-end check."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")

    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_cycle_mirror(fake)

    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1, "the store-backed cycle pushed nothing"
    stored = fake.doc(varsel_state.notification_store.SUBSCRIPTIONS, jid)
    assert stored["notified"], "the mark is not on the journey document"
    assert stored["daily_pushes"], "the day's count is not on the journey document"

    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1, "the second cycle pushed again; the mark did not reach the cycle's view"


def test_slett_alt_against_the_store_answers_200_and_leaves_nothing(monkeypatch):
    """The plan's third scenario. One paged transaction rather than a blob rewrite, and the route's
    contract is unchanged: 200 with the count, and the traveller's journeys gone from both the
    request path's view and the cycle's."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    _register_journey(DEVICE)
    _seed_cycle_mirror(fake)

    response = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok", "journeys_deleted": 2}
    assert client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"] == []
    assert varsel._registrations.all_journeys() == [], "the cycle can still see the erased journeys"


def test_a_store_that_cannot_finish_the_erasure_answers_503_rather_than_200(monkeypatch):
    """The other half of that scenario, and the one that matters: an erasure reported as done while
    the store still holds the rows is an art. 17 request quietly undone. `erase_device` reports an
    incomplete run and the route turns that into the 503 the client retries on."""
    _reset_state()
    backend, _fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)

    monkeypatch.setattr(
        varsel_state.notification_store,
        "erase_device",
        lambda **_kw: varsel_state.notification_store.DeviceErasure(
            device_deleted=False, journeys_tombstoned=1, passes=10, complete=False
        ),
    )
    with _capture_varsel_logs() as records:
        response = client.delete(f"/varsel-api/devices/{DEVICE}/data")
    assert response.status_code == 503, response.text
    failures = _events(records, "varsel_delete_all_persist_failed")
    assert len(failures) == 1 and failures[0]["device_id"] == DEVICE


# ---- zero-downtime U5: the leader's mirror beside another pod's writes (R8, F4, AE6) ----------


def _foreign_write(fake, jid, **fields) -> None:
    """Another pod's commit: on the document, never applied to THIS process's mirror."""
    ns = varsel_state.notification_store
    fake.put(ns.SUBSCRIPTIONS, jid, {**fake.doc(ns.SUBSCRIPTIONS, jid), **fields})


def _seed_empty_cycle_mirror(fake) -> None:
    """A leader that seeded before the journeys below were registered on another pod."""
    store_suite._mirror_page(fake, "mirror_seed", [])
    varsel_state.notification_store.subscription_mirror().seed(now=datetime.now(UTC))


def test_a_delete_on_the_leader_of_a_journey_registered_on_another_pod_answers_200(monkeypatch):
    """R8: the ownership check reads the store. The leader's mirror learns another pod's create
    only at its next sync, so a check against it refused the traveller's own delete with a 404."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_empty_cycle_mirror(fake)
    assert backend.get_journey(jid) is None, "the cycle's view was meant to lack this journey"

    response = client.delete(f"/varsel-api/journeys/{jid}?device_id={DEVICE}")
    assert response.status_code == 200, response.text
    assert client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"] == []
    assert client.delete(f"/varsel-api/journeys/{jid}?device_id=someone-else").status_code == 404


def test_a_journey_deleted_on_another_pod_after_the_seed_is_not_pushed(monkeypatch):
    """AE6, first clause: the mirror still holds the journey, the store does not, and the pre-send
    read is what finds out. Nothing is sent and nothing is marked."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_cycle_mirror(fake)
    _foreign_write(fake, jid, status="deleted")

    varsel.check_and_notify(SNAPSHOT)
    assert sent == [], "a journey deleted on another pod was pushed"
    stored = fake.doc(varsel_state.notification_store.SUBSCRIPTIONS, jid)
    assert not stored.get("notified"), "a mark landed on a deleted journey"


def test_a_train_another_pod_already_marked_is_not_pushed_again(monkeypatch):
    """The interim leader's push: its mark is on the document and not in this leader's mirror, so
    the collection queues the train and the pre-send read refuses it."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_cycle_mirror(fake)
    _foreign_write(fake, jid, notified={"S1": datetime.now(UTC) + timedelta(days=1)})
    assert not backend.push_ledger(jid).notified, "the mirror was meant to be the stale one"

    varsel.check_and_notify(SNAPSHOT)
    assert sent == [], "a train the store already marks was pushed again"


def test_the_pre_send_read_is_one_store_read_per_push_and_never_under_the_state_lock(monkeypatch):
    """KTD7: no store I/O enters `_state_lock` from the cycle's journey reads, which stay on the
    mirror, and the pre-send read is the ONE `get_subscription` a push costs, taken outside it.
    The journey present in both is sent and marked once."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_cycle_mirror(fake)

    ns = varsel_state.notification_store
    real_get = ns.get_subscription
    held: list[bool] = []

    def _get(*args, **kwargs):
        held.append(varsel._state_lock._is_owned())
        return real_get(*args, **kwargs)

    monkeypatch.setattr(ns, "get_subscription", _get)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    assert held == [False], held
    assert set(fake.doc(ns.SUBSCRIPTIONS, jid)["notified"]) == {"S1"}

    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1, "marked once means pushed once"


def test_a_delete_on_another_pod_during_the_send_costs_one_push_no_mark_and_no_exception(
    monkeypatch,
):
    """AE6, second clause: past the pre-send read nothing can recall the push, and the mark that
    follows finds the document gone. The store answers NotFound and the seam swallows it."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_cycle_mirror(fake)
    sent: list[dict] = []

    def _send(sub, payload):
        _foreign_write(fake, jid, status="deleted")
        sent.append(payload)
        return "sent"

    monkeypatch.setattr(varsel, "_send_push", _send)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1
    stored = fake.doc(varsel_state.notification_store.SUBSCRIPTIONS, jid)
    assert not stored.get("notified"), "a mark landed on a journey deleted during its send"


def test_a_store_that_fails_the_pre_send_read_withholds_the_push_and_the_cycle_goes_on(monkeypatch):
    """The read runs on the fan-out's worker thread, where a raise would fail the device's whole
    batch. Refused instead, unmarked, so the next cycle offers it again."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    _seed_cycle_mirror(fake)
    ns = varsel_state.notification_store
    real_get = ns.get_subscription

    def _broken(*_a, **_k):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(ns, "get_subscription", _broken)
    varsel.check_and_notify(SNAPSHOT)
    assert sent == []
    monkeypatch.setattr(ns, "get_subscription", real_get)
    varsel.check_and_notify(SNAPSHOT)
    assert len(sent) == 1, "the withheld push was not re-offered"


class _MonkeyPatch:
    """Minimal monkeypatch shim so the tests run standalone (without pytest)."""

    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)


# ---- design review 2026-09-01: one notification per train, and a daily cap --------------------


def _cancelled_notice(situation: str) -> list:
    """A second SX message about the SNAPSHOT train, t1, now DECLARED cancelled by ET."""
    return [
        FakeCall("t1", "A", 1, DEP, situation_number=situation, summary="Innstilt",
                 et_declared_cancelled=True, p_cancel=1.0, p_impact_dep=1.0),
        FakeCall("t1", "B", 5, None, situation_number=situation, summary="Innstilt",
                 aimed_arr=DEP + timedelta(minutes=40)),
    ]


def test_a_cancellation_confirming_an_earlier_forecast_replaces_it_on_the_lock_screen(monkeypatch):
    """Finding 14: the 65 % forecast and «er innstilt» about one train arrived as two unrelated
    notifications. Both pushes now carry the same per-train tag, so the second replaces the first
    (sw.js), its title says «Bekreftet:», and it does not count against the daily cap -- it adds
    nothing to the tray."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    jid = _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert [p["title"] for p in sent] == [_expected_title()]
    assert varsel._daily_pushes[jid][1] == 1

    _use_snapshot({"S1": SNAPSHOT["S1"], "S2": _cancelled_notice("S2")})
    varsel.check_and_notify(_active_snapshot["value"])
    assert len(sent) == 2, "a NEW situation about the same train still reaches the phone"
    assert sent[1]["title"] == _expected_title("er innstilt", prefix="Bekreftet: ")
    assert sent[1]["tag"] == sent[0]["tag"] == f"{jid}|VYG|t1|A|1"
    assert varsel._daily_pushes[jid][1] == 1, "a replacement is not a second notification"
    _use_snapshot(SNAPSHOT)


def test_alert_pushes_per_registration_are_capped_per_day_soonest_first(monkeypatch):
    """Finding 15: six notifications in one day for three journeys, before a single real user. A
    line suspension pushes once per cancelled train in the window; the cap bounds that per
    registration and per Oslo day, spends itself on the soonest departures, records the withheld
    alerts all the same, and forgets yesterday."""
    _reset_state()
    trains = {}
    for i in range(6):
        dep = DEP + timedelta(minutes=10 * i)
        trains[f"S{i + 1}"] = [
            FakeCall(f"t{i + 1}", "A", 1, dep, situation_number=f"S{i + 1}", p_cancel=0.82,
                     p_impact_dep=0.9),
            FakeCall(f"t{i + 1}", "B", 5, None, situation_number=f"S{i + 1}",
                     aimed_arr=dep + timedelta(minutes=40)),
        ]
    _use_snapshot(trains)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    log = _use_decision_log(monkeypatch)
    jid = _register(DEVICE)
    cap = varsel._MAX_ALERT_PUSHES_PER_JOURNEY_PER_DAY
    varsel.check_and_notify(trains)
    assert len(sent) == cap == 4
    assert [p["title"] for p in sent] == [
        f"Tog R10 {DEP + timedelta(minutes=10 * i):%H:%M}"
        f"{' i morgen' if (DEP + timedelta(minutes=10 * i)).date() > datetime.now(tz=_OSLO).date() else ''}"
        " kan bli innstilt"
        for i in range(cap)
    ], "the cap is spent on the soonest departures"
    # Every decision is still recorded; the two withheld ones simply did not push.
    pushed = {r["situation_number"] for r in log.rows if r["pushed"]}
    assert pushed == {"S1", "S2", "S3", "S4"}
    assert {r["situation_number"] for r in log.rows} >= {"S5", "S6"}
    # Re-offered next cycle, still capped today ...
    varsel.check_and_notify(trains)
    assert len(sent) == cap
    # ... and delivered once the ledger says it is a new day.
    with varsel._state_lock:
        varsel._daily_pushes[jid] = ("2000-01-01", cap)
    varsel.check_and_notify(trains)
    assert len(sent) == 6
    _use_snapshot(SNAPSHOT)


# ---- U2: a webhook subscription is a registration with a webhook channel (KTD3/KTD4) ----------
#
# The notification store itself is a later unit, so everything here drives the SEAM with stubs: a list
# of raw documents, a provider that raises, a provider that hangs, and a document this binary
# cannot read. That is deliberate and not a shortcut -- R20's claim is about what the PASS does
# when the store misbehaves, and a stub is the only way to produce those four states on demand.

WEBHOOK_DOC = {
    "recipient_id": "sub-0001",
    "from_stop": "A",
    "to_stop": "B",
    "begin": "00:00",
    "end": "23:59",
    "days": [0, 1, 2, 3, 4, 5, 6],
}
# The same document as the store's `as_recipient_document` actually writes it: the four ROUTING
# fields as well as the five the pass matches on. `WEBHOOK_DOC` above keeps only the matching ones
# on purpose -- it is what a document written by a binary that predates the routing fields looks
# like, and `test_a_subscription_with_no_destination_is_matched_but_never_emitted_for` is the
# assertion that such a document is still matched.
WEBHOOK_DOC_ROUTED = {
    **WEBHOOK_DOC,
    "subscription_id": "sub-0001",
    "client_id": "client-a",
    "destination_id": "dest-a",
    "version": 1,
    "external_ref": "commuter-42",
    "test": False,
}


def _delivered_mark(recipient_id: str, call: FakeCall) -> str:
    """The delivered mark the store writes for this recipient x train: the `alert_id`, derived
    through the one derivation the emit step and the admission test share
    (`notification_events.alert_id_for`). A test that hand-wrote a situation number here would be
    testing the browser ledger's grain against the webhook channel's."""
    import notification_events

    mark = notification_events.alert_id_for(
        recipient_id,
        operator=call.operator,
        line=call.line,
        journey_ref=call.jkey,
        stop_place=call.stop_place,
        stop_order=call.stop_order,
        departure_time=call.aimed_dep,
    )
    assert mark is not None
    return mark


def _use_notification_store(monkeypatch, docs, *, enabled=True):
    """Wire the webhook channel's two seams and return the list its provider appends a call to.

    `docs` may be a list or a zero-argument callable, so a test can make the store raise, hang or
    page. Returns the call log rather than a count, so "the store was never consulted" is an
    assertion about a list and not about a number that could also be zero by accident.
    """
    calls = []

    def provider():
        calls.append(1)
        return docs() if callable(docs) else list(docs)

    monkeypatch.setattr(varsel, "_webhook_enabled", lambda: enabled)
    monkeypatch.setattr(varsel, "_webhook_provider", provider)
    return calls


def _capture_writes(monkeypatch, text="Toget er innstilt. Ta neste tog."):
    """Record every subject EITHER writer is asked about, as (journey_key, situation_number).

    Both, since U6 (2026-09-08): a definition a browser registration holds goes through
    `varsel._write_message` (the browser wording policy) and a **webhook-only** definition goes
    through `notification_wording.write_wording` under `notification_wording.WEBHOOK`, whose prompt
    audit record is suppressed in code — R16 forbids the browser policy's record for client data,
    which `VARSEL_LLM_LOG_PROMPTS=true` would write.

    Stubbing only one of the two would make every webhook-only assertion here read "nothing was
    written for it", which is exactly the shape of the failure these tests exist to catch. Both
    stubs return prose, so the caller caches it as the model's — `write_wording`'s `source` is what
    decides that, so `"llm"` is the value a returned text has to carry.
    """
    import notification_wording

    written = []

    def fake_write(alert, *, journey_key, message_input, **_):
        written.append((journey_key, alert.situation_number))
        return text

    def fake_webhook_write(route, facts, *, subject_id="", message_input=None, **_):
        written.append((subject_id, facts.situation_number))
        return notification_wording.Wording(
            title="Tog L1 07:18 er innstilt",
            body=text,
            source="llm",
            status="ok",
            message_input=message_input or {},
        )

    monkeypatch.setattr(varsel, "_write_message", fake_write)
    monkeypatch.setattr(notification_wording, "write_wording", fake_webhook_write)
    return written


def test_a_registration_with_no_device_record_is_matched_and_written_for(monkeypatch):
    """CHARACTERIZATION, taken before U2 changed anything: this shape already exists at scale.

    79 of prd's 186 registrations sit on a device id with no push subscription behind it — an
    iPhone that opened the link in Safari and never turned notifications on. `_journeys` keys the
    per-recipient ledgers, not `_devices`, so the matcher already runs for such a journey, it is
    already reported pending by `_pending_pushes` (which deliberately does not read device state),
    a wording is already written for it, and only the delivery loop skips it.

    That is exactly the shape a webhook subscription has, which is why KTD3 calls one a
    registration with a channel rather than a device. U2 leaves this behaviour untouched, and this
    test is what says so: if the gate change had been written as "a live browser subscription
    exists" rather than "push is enabled", every one of those 79 registrations would silently stop
    attracting a wording and the in-app card would decay to the template for all of them.

    Verified BOTH ways on 2026-09-08, which is the only thing that makes it characterization rather
    than a description of the new code: it passes against the pre-U2 `varsel`/`main` as well as
    against this one. A characterization test only run forwards proves the new behaviour and says
    nothing about whether it changed.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    written = _capture_writes(monkeypatch)
    provider_calls = _count_provider_calls(monkeypatch)
    jid = _register(DEVICE)
    with varsel._state_lock:
        varsel._devices.pop(DEVICE)  # the journey stays; the device record is gone

    varsel.check_and_notify(SNAPSHOT)

    assert provider_calls, "the matcher still runs for a journey with no device record"
    assert [s for _k, s in written] == ["S1"], "and a wording is still written for it"
    assert sent == [], "but nothing is delivered -- there is no subscription to deliver to"
    assert not varsel._notified, "so no dedup key is written either; the next cycle re-offers it"
    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["pushed"] is False
    assert row["message_llm"] == "Toget er innstilt. Ta neste tog.", (
        "the wording reached the decision log, so it demonstrably exists for the card to read"
    )
    assert jid in varsel._journeys and DEVICE not in varsel._devices


def test_a_webhook_subscription_matches_and_is_written_for_without_a_keypair(monkeypatch):
    """U2 scenario 1 / AE10: no VAPID keypair, and the webhook channel still works.

    `push_enabled()` False is tst's real posture (it holds no keypair) and a webhook-only
    deployment's by construction. Before KTD4 this cycle wrote nothing at all and recorded
    `message_status='push_disabled'` on every row, because the writing pass was gated on the
    keypair rather than on there being a reader.

    Driven with TWO SX messages about one departure, so the collapse is exercised rather than
    assumed: `one_alert_per_train` is what makes the count-of-one meaningful.

    The EVENT half of the scenario ("produces an event") lands in U6, which owns event emission —
    U2 has no event type and deliberately does not invent one. What this asserts is everything the
    unit reaches: the match, the per-train collapse, the written wording, and that no browser
    delivery was attempted.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    written = _capture_writes(monkeypatch)
    calls = _use_notification_store(monkeypatch, [WEBHOOK_DOC])
    _use_snapshot(SNAPSHOT_TWO_NOTICES)

    varsel.check_and_notify(SNAPSHOT_TWO_NOTICES)

    assert calls == [1], "the store is read exactly once per cycle, before pass 1a"
    assert len(written) == 1, f"one wording per TRAIN, not per SX message; got {written}"
    assert written[0][0] == "A|B|00:00|23:59|0,1,2,3,4,5,6", "keyed on the journey DEFINITION"
    assert varsel._messages, "and cached, which is what U6's event will carry"
    assert sent == [], "no keypair means no browser delivery was even attempted"


def test_a_browser_and_a_webhook_registration_share_one_match_and_one_wording(monkeypatch):
    """U2 scenario 2 / AE1: one definition, two channels, ONE match and ONE wording.

    Asserted BY CALL COUNT, which is the only way to assert it: comparing the two channels' outputs
    would pass just as happily if the pass had matched twice and produced two identical answers, and
    the cost R3 buys is precisely that it does not. A webhook subscription costs this pass no
    /impact call and no Vertex call of its own when a browser registration already covers its
    definition; what it costs is one more entry in a list.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC])
    _register(DEVICE)
    # The counters go on AFTER registration, deliberately: `POST /journeys` annotates the created
    # journey by running the matcher on the request path, so counting from before it would charge
    # this cycle a call the cycle never made.
    matches = []
    real_match = varsel.match_journey

    def counting_match(journey, *a, **kw):
        matches.append(varsel.journey_key(journey))
        return real_match(journey, *a, **kw)

    monkeypatch.setattr(varsel, "match_journey", counting_match)
    provider_calls = _count_provider_calls(monkeypatch)

    varsel.check_and_notify(SNAPSHOT)

    key = "A|B|00:00|23:59|0,1,2,3,4,5,6"
    assert matches == [key], f"exactly one matcher call between the two channels; got {matches}"
    assert written == [(key, "S1")], f"and exactly one written wording; got {written}"
    # The verdicts are identical because there is only one set of them: both channels read the same
    # `alerts_by_key` entry, which is what makes "identical verdicts" structural rather than checked.
    assert len(varsel._messages) == 1
    assert len(provider_calls) == len(
        varsel.journey_windows(next(iter(varsel._journeys.values())), datetime.now(UTC))
    ), "one /impact call per boarding window of the ONE group, not two groups' worth"


def test_only_the_train_a_client_still_needs_is_written_for_without_a_keypair(monkeypatch):
    """U2 scenario 3, and the half of KTD4 that is easy to miss and expensive to get wrong.

    Two disrupted departures on one definition, no keypair, and a webhook subscription that has
    already been delivered S1. The wording budget must go to S3 and to nothing else.

    Both halves of the move are under test here. If the gate had been changed WITHOUT withholding
    the browser jids from `_pending_pushes`, the browser registration would report BOTH trains
    pending on every cycle — `_notified` only grows on a successful browser send, and there can
    never be one here — so this cycle would write for two trains it can never deliver, on every
    tick, competing with the one subject the client is actually waiting for. And if the pending
    set had not been extended to webhook recipients at all, S3 would fall through to the
    worst-train fallback, which picks S1 (the more severe) and hands the traveller the template for
    the train they still need to hear about.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(
        monkeypatch,
        [{**WEBHOOK_DOC, "delivered": [_delivered_mark("sub-0001", SNAPSHOT_TWO_DISRUPTED["S1"][0])]}],
    )
    _register(DEVICE)  # a browser registration on the same definition, undeliverable here
    _use_snapshot(SNAPSHOT_TWO_DISRUPTED)

    varsel.check_and_notify(SNAPSHOT_TWO_DISRUPTED)

    assert [s for _k, s in written] == ["S3"], (
        f"only the train the client is still owed; got {written}"
    )


def test_a_second_train_under_a_delivered_situation_is_still_written_for_a_client(monkeypatch):
    """Admission is per TRAIN for a webhook recipient, because that channel mints one event per
    (subscription, train). `match_journey` yields one alert per situation -- the worst train in the
    window -- so the case is two cycles of one situation: the 07:xx was delivered (its mark is on
    the recipient), it has since left, and the same situation now names the next departure. That is
    a NEW event for the client, and it is still owed a wording. Admitting on the situation number
    (as until 2026-09-10) wrote nothing here, so the second train's event went out with the template
    while the first's had carried the model's prose. With the second train's mark present as well,
    nothing is written, which is the other half of the same rule."""
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    first = SNAPSHOT["S1"][0]
    second = FakeCall("t2", "A", 1, DEP + timedelta(minutes=30), p_cancel=0.82, p_impact_dep=0.9)
    later = {
        "S1": [second, FakeCall("t2", "B", 5, None, aimed_arr=DEP + timedelta(minutes=70))]
    }
    written = _capture_writes(monkeypatch)
    _use_notification_store(
        monkeypatch, [{**WEBHOOK_DOC, "delivered": [_delivered_mark("sub-0001", first)]}]
    )
    _use_snapshot(later)
    try:
        varsel.check_and_notify(later)
        assert [s for _k, s in written] == ["S1"], f"the second train is owed; got {written}"
        assert any(key[2] == second.aimed_dep.isoformat() for key in varsel._messages), (
            "the wording written is the SECOND train's",
            list(varsel._messages),
        )

        _reset_state()
        written = _capture_writes(monkeypatch)
        _use_notification_store(
            monkeypatch,
            [
                {
                    **WEBHOOK_DOC,
                    "delivered": [
                        _delivered_mark("sub-0001", first),
                        _delivered_mark("sub-0001", second),
                    ],
                }
            ],
        )
        varsel.check_and_notify(later)
        assert written == [], f"both trains delivered: nothing owed; got {written}"
    finally:
        _use_snapshot(SNAPSHOT)


def test_a_keypair_less_cycle_writes_nothing_once_the_client_has_been_told(monkeypatch):
    """The other side of the same rule: nothing pending on any channel means no write.

    A browser registration is present and disrupted, and it would report pending forever on this
    deployment. It contributes nothing, because the browser channel cannot deliver at all here —
    which is what stops a keypair-less deployment spending its whole budget re-wording trains that
    reach nobody.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(
        monkeypatch, [{**WEBHOOK_DOC, "delivered": [_delivered_mark("sub-0001", SNAPSHOT["S1"][0])]}]
    )
    _register(DEVICE)

    for _ in range(3):  # three poller ticks on one live situation
        varsel.check_and_notify(SNAPSHOT)

    assert written == [], f"no deliverable recipient on any channel; got {written}"


def test_no_deliverable_recipient_on_any_channel_spends_no_vertex_call(monkeypatch):
    """U2 scenario 4: a keypair-less deployment with the client flag unset writes nothing.

    This is the case every deployment is in today, and the one the old `if not push_on: continue`
    got right. The gate had to keep it right while widening: the condition is now "a recipient on
    some channel can receive this", and with no keypair and no notification store there is none.

    `_generation_enabled` is asserted never to be consulted either, because that is where the spend
    would begin — a cycle that reaches the writer's gate has already decided to write.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    log = _use_decision_log(monkeypatch)
    written = _capture_writes(monkeypatch)
    asked = []
    monkeypatch.setattr(
        varsel, "_generation_enabled", lambda: asked.append(1) or True
    )
    _register(DEVICE)

    varsel.check_and_notify(SNAPSHOT)

    assert written == [] and asked == [], "no reader, no spend"
    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["message_status"] == "push_disabled", (
        "and `push_disabled` keeps its meaning for a browser subject -- every row this table gets "
        "is one (KTD10 keeps webhook subjects out), so the value still says exactly why"
    )


def test_the_webhook_flag_unset_never_touches_the_store(monkeypatch):
    """U2 scenario 5: with the flag unset the pass makes no store call at all.

    Enforced in `varsel`, not in whoever wrote the provider: the flag is injected as its own seam
    precisely so "the flag is off, so nothing was read" is a property of the pass. Both shapes of
    off are checked — the flag reading False, and a flag reader that raises, which must also read
    as off (the failure direction of a delivery switch is closed).
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    # The WRITER too, and not because this test cares what it says: push is enabled here, so the
    # cycle reaches pass 1c, and nothing in this suite structurally fences `_write_message` the way
    # `alternatives._post_json` fences the Journey Planner. Left unstubbed it makes a real Vertex
    # call from CI -- two, one per backend, before the latch closes.
    _capture_writes(monkeypatch)
    _register(DEVICE)

    calls = _use_notification_store(monkeypatch, [WEBHOOK_DOC], enabled=False)
    varsel.check_and_notify(SNAPSHOT)
    assert calls == [], "the flag is off, so the store must not be consulted"
    assert varsel.webhook_channel_enabled() is False

    def boom():
        raise RuntimeError("the flag could not be read")

    monkeypatch.setattr(varsel, "_webhook_enabled", boom)
    assert varsel.webhook_channel_enabled() is False, "a raising gate reads as OFF"
    varsel.check_and_notify(SNAPSHOT)
    assert calls == []
    # And with no provider wired at all -- every deployment until the store lands.
    monkeypatch.setattr(varsel, "_webhook_enabled", lambda: True)
    monkeypatch.setattr(varsel, "_webhook_provider", None)
    assert varsel.webhook_channel_enabled() is False


def test_a_broken_notification_store_costs_the_webhook_channel_and_nothing_else(monkeypatch):
    """U2 scenario 7 / AE14: the store raises, hangs, or hands over one unreadable document.

    Three shapes in one test because they share the whole assertion: browser matching, wording,
    delivery, decision recording and state persistence all complete, and only the webhook channel's
    own contribution is lost. Called bare instead of guarded, a raise here unwinds out of
    `check_and_notify` entirely — loop 2 never runs, so no push at all goes out, and
    `_record_decisions` never runs, so the decision log gains a hole no later cycle backfills.
    """
    import pathlib

    # --- 1. the store raises -------------------------------------------------------------------
    _reset_state()
    log = _use_decision_log(monkeypatch)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    written = _capture_writes(monkeypatch)

    def raising():
        raise RuntimeError("Firestore is unreachable")

    calls = _use_notification_store(monkeypatch, raising)
    _register(DEVICE)
    with _capture_varsel_logs() as records:
        varsel.check_and_notify(SNAPSHOT)
    assert calls == [1], "it was tried"
    assert len(sent) == 1 and written and log.rows, "and the browser cycle completed regardless"
    assert varsel._notified, "including the state the save persists"
    assert [e["result"] for e in _events(records, "varsel_webhook_load")] == ["error"]

    # --- 2. the store cannot hang here any more, and that is a claim worth pinning -------------
    # It used to: the provider was a Firestore cursor, so the pass wrapped it in a worker with
    # `_WEBHOOK_LOAD_TIMEOUT_S` and abandoned the thread past it. U6 moved the store read out to its
    # own step (`notification_store.sync_mirrors`, a phase in `main._rebuild_all`) and left this
    # path reading memory -- so the wait went with the read it bounded.
    #
    # The risk that replaces it is a later change quietly pointing the provider back at a query,
    # which would put a socket on the poller thread with nothing bounding it. Checked on the SOURCE,
    # because the failure is "somebody re-added a read" and no behavioural test over an in-memory
    # provider can see it.
    import notification_store as _store

    reader = pathlib.Path(_store.__file__).read_text()
    body = reader.split("def recipient_documents(", 1)[1].split("\ndef ", 1)[0]
    for blocking in ("_query(", "_stream(", "_run_transaction("):
        assert blocking not in body, (
            f"recipient_documents calls {blocking} -- the pass reads this on the poller thread and "
            "nothing bounds it since U6 removed the wait; the store read belongs in sync_mirrors"
        )
    assert "_WEBHOOK_LOAD_TIMEOUT_S" not in pathlib.Path(varsel.__file__).read_text()

    # --- 3. one unreadable document among readable ones ----------------------------------------
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(
        monkeypatch,
        [
            {"recipient_id": "sub-broken"},  # no window, no stops: this binary cannot read it
            {**WEBHOOK_DOC, "recipient_id": "sub-good"},
        ],
    )
    with _capture_varsel_logs() as records:
        varsel.check_and_notify(SNAPSHOT)
    assert [s for _k, s in written] == ["S1"], (
        "the readable subscription was matched and written for: one bad document must never fail "
        "its collection (R20)"
    )
    loads = _events(records, "varsel_webhook_load")
    assert next(e for e in loads if e["result"] == "skipped")["skipped"] == 1
    assert next(e for e in loads if e["result"] == "ok")["n"] == 1
    # R16: the count and the exception class are logged, the document never is.
    assert not any("sub-broken" in str(getattr(r, "msg", "")) for r in records)


def test_a_web_push_document_is_declined_by_the_webhook_pass_and_not_counted_as_unreadable(
    monkeypatch,
):
    """U5. The collection stops being webhook-only at U12, and this pass must not deliver a
    traveller's own registration to a client's destination.

    The store's query already filters on `channel`, so this is the SECOND of two statements and is
    meant to be: U6 replaces that query with a mirror that filters in Python, and "the load path
    forgot the filter" is then a defect whose symptom is a private commute arriving at a client's
    webhook. Two independent refusals is the right number for that failure.

    Counted apart from `skipped`, and that is not bookkeeping. A `web_push` document is not
    unreadable -- it is another channel's, correctly declined -- and from U12 there are tens of
    thousands of them. Folded into the skip counter, every healthy cycle would log a warning naming
    them, which is exactly how a warning that matters stops being read.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(
        monkeypatch,
        [
            {**WEBHOOK_DOC, "recipient_id": "sub-browser", "channel": "web_push"},
            {**WEBHOOK_DOC, "recipient_id": "sub-client", "channel": "webhook"},
        ],
    )
    with _capture_varsel_logs() as records:
        varsel.check_and_notify(SNAPSHOT)

    assert [s for _k, s in written] == ["S1"], "the webhook subscription was still matched"
    loads = _events(records, "varsel_webhook_load")
    ok = next(e for e in loads if e["result"] == "ok")
    assert ok["n"] == 1, ok
    assert ok["unroutable"] == 1, ok
    assert ok["skipped"] == 0, ok
    assert not any(e["result"] == "skipped" for e in loads), "a declined channel is not a warning"

    # And the parser itself. A MISSING or empty channel reads as `webhook` -- what every document
    # written before the field meant -- so this cannot retire the 18 documents already in dev.
    assert varsel._parse_webhook_recipient(WEBHOOK_DOC).recipient_id == "sub-0001"
    assert varsel._parse_webhook_recipient({**WEBHOOK_DOC, "channel": ""}).recipient_id == "sub-0001"
    # Anything else is declined, case included: the value is a query key in the store, so `WEBHOOK`
    # is a document no equality filter there matches either.
    for declined in ("web_push", "WEBHOOK", "sms"):
        try:
            varsel._parse_webhook_recipient({**WEBHOOK_DOC, "channel": declined})
        except varsel.UnroutableChannel:
            continue
        except Exception as exc:  # the exception CLASS is the assertion
            raise AssertionError(
                f"{declined!r} raised {type(exc).__name__}, not UnroutableChannel"
            ) from exc
        raise AssertionError(f"channel {declined!r} was routed as a webhook")


def test_a_cycle_with_webhook_recipients_writes_a_byte_identical_state_blob(monkeypatch):
    """U2 scenario 8, and KTD3's central invariant made testable rather than claimed.

    `_journeys`, `_notified` and the GCS state blob never carry a client id: the client view is
    merged at match time and thrown away with the cycle. That is what makes a rollback to
    pre-feature code safe — `_save_state` writes known keys, so `_state_extra`'s round-trip could
    not have protected notification state that had leaked into the blob, and a rolled-back binary would
    silently erase it on its first save.

    Both cycles start from the SAME serialized state (restored through `_apply_state`), because a
    fresh registration mints a new `journey_id` and the two blobs would then differ for a reason
    having nothing to do with clients.

    U2's scenario says "matched **and delivered**". Webhook deliverY is U6's — this unit has no
    sender and deliberately invents none — so what is asserted here is a cycle in which the
    subscriptions matched, earned a wording and had the browser channel deliver and save beside
    them. U6 re-asserts the same equality across a cycle that also delivered a webhook, which is
    where a client id would most plausibly be written into the blob (its dedup ledger is
    Firestore, and the temptation is to mirror it into `_notified`).
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _capture_writes(monkeypatch)
    _register(DEVICE)
    baseline = varsel._serialize_state()

    def one_cycle() -> str:
        varsel._apply_state(baseline)
        with varsel._state_lock:
            varsel._pushed_trains.clear()  # not in the blob, but it gates the daily cap
            varsel._daily_pushes.clear()
            varsel._messages.clear()
        varsel.check_and_notify(SNAPSHOT)
        return varsel._serialize_state()

    _use_notification_store(
        monkeypatch,
        [
            WEBHOOK_DOC,
            {
                **WEBHOOK_DOC,
                "recipient_id": "sub-0002",
                "delivered": [_delivered_mark("sub-0002", SNAPSHOT["S1"][0])],
            },
        ],
    )
    with_webhooks = one_cycle()
    assert "S1" in with_webhooks, "the cycle must really have delivered, or this proves nothing"

    monkeypatch.setattr(varsel, "_webhook_provider", None)
    without_webhooks = one_cycle()

    assert with_webhooks == without_webhooks
    assert "sub-000" not in with_webhooks, "no client id may reach the blob"
    assert varsel._STATE_KEYS == frozenset(
        {"devices", "journeys", "notified", "togvarsel_rounds", "device_tombstones"}
    ), "the blob's key set is unchanged: the webhook channel persists nothing here"
    assert not any("sub-000" in json.dumps(rec) for rec in varsel._journeys.values())


def test_a_definition_both_channels_share_is_ONE_row_that_says_so(monkeypatch):
    """KTD4's grouping half: one match, one wording, one decision — and one row reading 'both'.

    The alternative was a row per channel, and it is wrong in a way the page would show: two cards
    for one train on one corridor, two verdicts from the nightly job, and every rate over
    `varsel_decision_groups` counting a shared definition twice. So `channel` is a property OF the
    subject and never part of its key.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC])
    _register(DEVICE)  # the SAME definition the webhook document names

    varsel.check_and_notify(SNAPSHOT)

    assert len(log.rows) == 1, f"a shared definition is one subject, not one per channel: {log.rows}"
    row = log.rows[0]
    assert row["channel"] == "both", row["channel"]
    assert (row["n_devices"], row["n_subscriptions"]) == (1, 1), (
        "both counts, each about its own channel"
    )


def test_push_disabled_is_a_browser_answer_and_is_never_a_client_only_subjects(monkeypatch):
    """`message_status` has to name THIS subject's cause, and one value stopped being able to.

    `push_disabled` means "this deployment has no VAPID keypair, so nothing could be delivered to a
    browser and no wording was written". That is the true cause for a browser or shared definition
    and says nothing whatever about one only a client watches — and every row in
    `varsel_decisions` carrying the value since the column existed means the browser reading. Given
    to a webhook-only subject it would be a false cause on a row `/historikk` displays, and the
    value would silently start covering two unlike states.

    Driven through `_record_decisions` with nothing in `_messages`, which is the only way to REACH
    the fallback chain: through a cycle the client earns a wording (KTD4's write gate is "a
    deliverable recipient on ANY channel"), `meta` is set and this branch is never taken — so the
    same assertion on an end-to-end test passes however the branch is written.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    journey = {"from_stop": "A", "to_stop": "B", "begin": "00:00", "end": "23:59",
               "days": [0, 1, 2, 3, 4, 5, 6]}
    key = varsel.journey_key(journey)
    alert = _alert("S1", DEP, jkey="t1")
    view = {
        "client-only": varsel._Recipients(journey, "webhook", n_devices=0, n_subscriptions=1),
        "shared": varsel._Recipients(journey, "both", n_devices=1, n_subscriptions=1),
    }
    del key

    varsel._record_decisions(
        view, {k: [alert] for k in view}, set(), {}, push_on=False, now=datetime.now(UTC)
    )

    by_channel = {r["channel"]: r["message_status"] for r in log.rows}
    assert by_channel["both"] == "push_disabled", (
        "control: a definition WITH a browser side keeps the value and its meaning"
    )
    assert by_channel["webhook"] != "push_disabled", (
        f"a client-only subject was told the browser's cause: {by_channel}"
    )


def test_a_minted_client_notification_marks_its_subject_pushed_on_the_same_cycle(monkeypatch):
    """KTD4's `pushed` half, across the ordering KTD6 imposes.

    Emit runs after `check_and_notify` has returned, so the mint cannot reach the row the pass
    already wrote. `record_minted_decisions` writes its own, copied from the ledger with `pushed`
    flipped and the CLIENT's wording in `message` — the text alone, as the column stores a wording,
    never the event body, which leads with a route line the card prints itself.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])

    outcome = varsel.check_and_notify(SNAPSHOT)

    assert [r["pushed"] for r in log.rows] == [False], "control: the pass itself notifies nobody"
    observation = next(o for o in outcome.webhook_observations if o.decision_key)
    key = observation.decision_key

    written = varsel.record_minted_decisions(outcome, [key])

    assert written == 1, "the mint is one more row for the subject it notified"
    mint = log.rows[-1]
    assert mint["pushed"] is True
    assert mint["situation_number"] == log.rows[0]["situation_number"], "the same subject"
    assert mint["channel"] == "webhook" and mint["n_subscriptions"] == 1
    assert mint["message"] and mint["message"] in observation.body, (
        "the wording the client received, and it is the body's wording rather than the body: the "
        f"body leads with a route line. body={observation.body!r} message={mint['message']!r}"
    )
    assert not mint["message"].startswith(observation.body.split("\n")[0]), (
        "the route line is the event envelope's, not part of the recorded wording"
    )
    assert mint["message_status"] == "ok", (
        "the CONTROL the `ok_cached` demotion must not fire on: this subject was written fresh on "
        "this very cycle, so the row's `message_llm` and the `message_input` beside it genuinely "
        f"are a same-input pair, which is what `ok` claims: {mint['message_status']}"
    )


# Still alert-worthy and no new maximum — only the cancellation figure has eased, which is what
# keeps the subject THINNED on the second cycle (`_thinning_reason` reads `alertworthy` and
# `impact_probability`, neither of which moves here) while its message input genuinely changes.
SNAPSHOT_LESS_LIKELY_CANCELLED = {
    "S1": [
        FakeCall("t1", "A", 1, DEP, p_cancel=0.55, p_impact_dep=0.9),
        FakeCall("t1", "B", 5, None, aimed_arr=DEP + timedelta(minutes=40)),
    ]
}


def test_a_mint_on_a_thinned_cycle_records_that_cycles_input_not_the_ledgers(monkeypatch):
    """The mint row is a copy, and the five wording columns are the ones a copy gets WRONG.

    KTD15 thins a standing subject to one row per 15 min, and between writes the ledger's row is
    re-stated through `decisions.rescored` — which refreshes the prediction figures and carries
    `message_input`, `message_deterministic` and `message_status` from the last row actually
    written. The browser channel never meets that: `pushed` is one of the rule's keep-reasons, so a
    pushed row there is always a fresh `build_row`. A mint is deliberately not in `pushed_keys`, so
    it lands on whatever the rule left behind — and `/meldinger` replays the FIRST pushed row's
    `message_input` and stamps that row's `decided_at` as `would_send_at`. Copied, the page would
    word "what we would send now" from a quarter-hour-old document under this cycle's timestamp,
    beside figures that are not, for every client subject on the page this channel is scored by.

    Driven at the DEFAULT thinning interval, since the whole defect is a cycle the rule skipped.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])

    varsel.check_and_notify(SNAPSHOT)
    assert len(log.rows) == 1, f"control: the first cycle writes the subject's first row: {log.rows}"
    first = log.rows[0]
    assert first["message_status"] == "ok", (
        "control: the first row is a fresh write with a wording of its own -- the status the "
        f"demotion below has something to demote: {first['message_status']}"
    )

    _use_snapshot(SNAPSHOT_LESS_LIKELY_CANCELLED)
    outcome = varsel.check_and_notify(SNAPSHOT_LESS_LIKELY_CANCELLED)
    assert len(log.rows) == 1, (
        f"control: the second cycle is THINNED -- no row, which is what makes this the case: {log.rows}"
    )

    key = next(o.decision_key for o in outcome.webhook_observations if o.decision_key)
    assert varsel.record_minted_decisions(outcome, [key]) == 1

    mint = log.rows[-1]
    assert mint["pushed"] is True
    assert mint["cancel_probability"] != first["cancel_probability"], (
        "control: the two cycles genuinely differ, or nothing below can fail"
    )
    assert mint["message_input"] != first["message_input"], (
        "the replayed document is THIS cycle's, not the one the ledger was carrying"
    )
    assert json.loads(mint["message_input"]) == json.loads(
        varsel._message_input_json(outcome.webhook_wordings[key].message_input)
    ), "and it is the very document the client's wording was written from"
    assert mint["message_deterministic"] == varsel._deterministic_body(
        outcome.webhook_wordings[key].message_input
    ), "the template beside it is worded from the same input, so the pair stays same-input"
    assert mint["message_llm"] and mint["message_status"] == "ok_cached", (
        "a carried model wording was written from an earlier cycle's input than the one now beside "
        f"it, which is exactly what `ok_cached` says: {mint['message_status']}"
    )


def test_a_mint_for_a_subject_the_browser_already_pushed_writes_no_second_row(monkeypatch):
    """One PUSHED row per subject per cycle, which is what keeps the view's wording pick decidable.

    `varsel_decision_groups` quotes the FIRST pushed row. Two of them at one `decided_at` makes the
    ORDER BY a tie, so the card would flip between the browser's wording and the client's between
    two runs of the same query — with nothing having changed. The fact `pushed` carries is already
    recorded by the pass's own row, and `channel` is what says a client was there too.

    Driven through `_record_decisions` rather than a cycle, because what this is about is the state
    the ledger is left in by a successful browser push, and the suite's fake subscription cannot
    produce one end to end.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    _register(DEVICE)
    jid, journey = next(iter(varsel._journeys.items()))
    key = varsel.journey_key(journey)
    alert = _alert("S1", DEP, jkey="t1")
    subject = varsel._decision_key(key, alert)

    varsel._record_decisions(
        varsel._recipient_view({key: journey}, [(jid, journey)]),
        {key: [alert]},
        {subject},
        {},
        push_on=True,
    )

    assert [r["pushed"] for r in log.rows] == [True], "control: the browser push is on the row"
    outcome = varsel.PassOutcome(webhook_wordings={subject: ("klientens ordlyd", "deterministic")})

    assert varsel.record_minted_decisions(outcome, [subject]) == 0
    assert len(log.rows) == 1, "a second pushed row at one instant is what this refuses"
    assert log.rows[0]["message"] != "klientens ordlyd", (
        "and the browser's own wording is the one the page quotes for a shared subject"
    )


def test_a_mint_for_a_subject_that_already_retired_leaves_its_closing_row_alone(monkeypatch):
    """The sweep pops a retiring subject, so there is no ledger row for the mint to copy.

    Writing one anyway would need a second builder, and rebuilding a row from an alert the pass no
    longer holds is how a decision row stops describing a decision. The closing row the sweep
    already wrote is the subject's last look and stands; the mint is counted, not warned per row.

    The counter is `mint_no_row` rather than `mint_retired` because retirement is only one of its
    two causes: a subject whose very first row was lost to a short write commits no ledger entry
    either, and has never had a row to mark.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC])
    _register(DEVICE)

    outcome = varsel.check_and_notify(SNAPSHOT)
    before = len(log.rows)
    varsel._decision_ledger.clear()  # the sweep's effect, without a second cycle

    with _capture_varsel_logs() as records:
        assert varsel.record_minted_decisions(outcome, [("gone", "S1", "")]) == 0
    assert len(log.rows) == before, "nothing is invented for a subject that is over"
    written = _events(records, "varsel_decision_write")
    assert [r["result"] for r in written] == ["mint_no_row"], (
        "a subject with no row is an expected, counted outcome -- not an exception the guard "
        f"swallows, which is what this distinguishes: {written}"
    )


def test_a_webhook_only_route_is_recorded_at_definition_grain_and_names_no_client(monkeypatch):
    """KTD4, and the exact reversal of what KTD10 required until /historikk was authenticated.

    `varsel_decisions` is published with resolved origin and destination names, so while
    /historikk and /meldinger were public a client-app traveller's commute could not go in it and
    `_record_decisions` got that for free by iterating the BROWSER grouping. Both pages are behind
    Entur SSO since 2026-09-10, and at R1's population "a webhook-only route is unscored" would
    have meant the product is unscored — so U16 records them, at the grain both channels already
    share.

    What has to hold is that the grain did not move with it: a row says WHICH channel and HOW MANY
    subscriptions, and nothing that identifies one. The falsification is the same shape as the
    contract test's, applied to a row rather than to a file.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC])  # and NO browser registration

    varsel.check_and_notify(SNAPSHOT)

    assert [s for _k, s in written] == ["S1"], "the subscription was matched and written for"
    assert [r["situation_number"] for r in log.rows] == ["S1"], "and recorded, which it was not before U16"
    row = log.rows[0]
    assert row["channel"] == "webhook", row["channel"]
    assert row["n_subscriptions"] == 1 and row["n_devices"] == 0, (
        "the two counts are per channel; a webhook-only definition has no browser registration"
    )
    blob = json.dumps(row)
    for token in ("sub-0001", "client-a", "dest-a", "commuter-42"):
        assert token not in blob, f"{token!r} reached a decision row; the grain is the definition"


# ---- U6: the pass outcome -- what the notification phase is handed --------------------------------


def test_two_situations_about_one_train_yield_one_webhook_subject_carrying_both(monkeypatch):
    """U6 scenario 1 / AE2, on the varsel side: one TRAIN is one subject, not one per SX message.

    Operators routinely publish several situations about one disruption — Vy sent both "Ta neste
    tog" and "Innstilt Drammen–Skøyen" for the same cancelled 15:03, which is what put "91 %" and
    "87 %" for one train two boxes apart on a card in 2026-08. `one_alert_per_train` collapses them
    for every traveller-facing surface, and the webhook channel is one.

    **Both situation numbers ride on the subject**, and that half is easy to miss and expensive:
    `notification_store._sent_body` writes a delivered mark per situation number, and
    `_pending_pushes` tests the collapsed WINNER's number against those marks. Carrying only the
    winner's would let a winner flip between cycles re-pend a train already delivered and re-spend
    the wording budget on it. R8 calls them "the contributing situations" for the same reason.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _use_snapshot(SNAPSHOT_TWO_NOTICES)

    outcome = varsel.check_and_notify(SNAPSHOT_TWO_NOTICES)

    assert len(_subjects(outcome)) == 1, (
        f"one subject per TRAIN, not per SX message; got {_subjects(outcome)}"
    )
    subject = _subjects(outcome)[0]
    assert set(subject.situations) == {"S1", "S2"}, subject.situations
    assert [s["situation_number"] for s in subject.payload["situations"]] == list(subject.situations)
    # KIX-29: SIRI-SX reportType rides through /impact onto each situation; S1's fixture has none.
    assert {s["situation_number"]: s["report_type"] for s in subject.payload["situations"]} == {
        "S1": None, "S2": "INCIDENT"}
    # Both messages as one text, in the payload's order; neither fixture has a description, so each
    # contributes its summary, and neither has English.
    assert subject.payload["situations_text"] == "Signalfeil. Innstilt Drammen–Skøyen.", subject.payload
    assert subject.payload["situations_text_en"] is None and subject.payload["situations_text_nn"] is None
    # KIX-26: the definition's one-sentence summary, in every language. One train here, so it is the
    # train's own title (prd: no environment tag on any).
    assert subject.payload["summary"] == subject.title, (subject.payload["summary"], subject.title)
    assert subject.payload["summary_en"].startswith("Train "), subject.payload["summary_en"]
    assert subject.payload["summary_nn"].startswith("Tog "), subject.payload["summary_nn"]
    # The subject carries the routing the emit step needs, from the LOAD snapshot's version.
    assert subject.subscription_id == "sub-0001" and subject.subscription_version == 1
    assert subject.alertworthy is True


def test_a_webhook_subject_carries_byte_identical_wording_to_the_web_push(monkeypatch):
    """R7: "the Norwegian title and body /varsel would have pushed", asserted byte for byte.

    Both go through `varsel.notification_wording_for`, which is what makes this true by
    construction rather than by two f-strings that agree today: the route on the body's own first
    line, the environment tag on the title only, and the wording itself untouched.

    **Two documented divergences, and both are deliberate.** The ROUTE's names: the event always
    carries the stop REGISTRY's names, never a browser registration's typed `from_name`/`to_name`
    (those are unauthenticated free text and would otherwise reach a client's notification through
    a shared definition -- `test_a_browser_registrations_typed_stop_name_never_reaches_a_client_event`),
    so the two agree byte for byte exactly when the traveller typed the registry's name, as this
    registration does. And the WORDING, while the two delivery switches disagree — the rollout turns
    the webhook channel on with the template first (`NOTIFICATION_WEBHOOK_LLM_ENABLED` unset) while
    the PWA is already receiving the model's prose, so during that window the event carries the
    template and the push does not. Both switches are on below, which is the state R7's claim is
    about, and the second half of this test asserts the divergence rather than pretending it does
    not exist.
    """
    import notification_wording

    _reset_state()
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: True)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)

    outcome = varsel.check_and_notify(SNAPSHOT)

    assert len(sent) == 1 and len(_subjects(outcome)) == 1
    subject = _subjects(outcome)[0]
    assert subject.title == sent[0]["title"], (subject.title, sent[0]["title"])
    assert subject.body == sent[0]["body"], (subject.body, sent[0]["body"])
    assert subject.body.startswith("Oslo S → Lillehammer\n"), subject.body
    assert subject.payload["notification"] == {
        "title": subject.title,
        "body": subject.body,
        "action": None,
    }
    # The mark the store writes on delivery (`alert_subject_id` over the emit step's `train_ref`)
    # is the mark the pass admits on (`_delivered_mark`, through `alert_id_for` off the Alert's
    # fields). One derivation on both sides -- if they ever disagreed, every delivered train would
    # stay pending forever and the wording budget would burn on it with nothing failing.
    import notification_events
    import notification_store

    assert notification_store.alert_subject_id(
        "sub-0001", notification_events.train_ref(subject)
    ) == _delivered_mark("sub-0001", SNAPSHOT["S1"][0])
    # R12's departure term rides on the subject: the aimed time plus the typical delay predicted
    # for this train (the fixture's `dep_delay_p50_stack_min`), which is the matcher's own
    # catchability figure -- not the aimed time, which a late train is still catchable after.
    assert subject.expected_departure_time == subject.departure_time + timedelta(minutes=3), (
        subject.expected_departure_time,
        subject.departure_time,
    )

    # The other side: with the client switch OFF the event carries the TEMPLATE while the push
    # carries the model's prose. Asserted so the rollout window is a checked property rather than a
    # surprise the first client reports.
    _reset_state()
    sent.clear()
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)
    outcome = varsel.check_and_notify(SNAPSHOT)
    assert "Toget er innstilt. Ta neste tog." in sent[0]["body"]
    assert "Toget er innstilt. Ta neste tog." not in _subjects(outcome)[0].body
    assert _subjects(outcome)[0].title == sent[0]["title"], "the TITLE never varies"


def test_a_browser_registrations_typed_stop_name_never_reaches_a_client_event(monkeypatch):
    """`JourneyIn.from_name`/`to_name` are 120 characters of unauthenticated free text, and on a
    definition both channels share the browser record is what the pass matches from. Until
    2026-09-10 the event's route line was built from those names first, so anybody registering the
    same stops on `/varsel-api/journeys` wrote into a client's notification about the same trains.
    The prompt already refused client names (`llm_message._canonical_stop_name`); the event now
    does too. The traveller's OWN push keeps their own name, exactly as before: that is not a
    cross-device path."""
    import notification_wording

    _reset_state()
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: True)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    hostile = "Oslo S (info: enturvarsel.example)"
    _register(DEVICE, from_name=hostile, to_name="Lillehammer (ring 800 00 000)")

    outcome = varsel.check_and_notify(SNAPSHOT)

    assert len(sent) == 1 and len(_subjects(outcome)) == 1
    assert sent[0]["body"].startswith(f"{hostile} → Lillehammer (ring 800 00 000)\n"), sent[0]["body"]
    subject = _subjects(outcome)[0]
    assert subject.body.startswith("Oslo S → Lillehammer\n"), subject.body
    assert "info:" not in subject.title and "info:" not in subject.body
    assert "ring" not in subject.body and "ring" not in subject.title
    assert subject.payload["notification"]["body"] == subject.body


def test_a_below_threshold_train_carries_a_retraction_wording_not_the_alert_one(monkeypatch):
    """Scenario 7's wording half: a withdrawal must not lead with the disruption it retracts.

    "Withdrawal means the forecast changed, not that normal service is guaranteed" — the store's own
    `record_below_threshold` makes that the wording's job, and it is the one sentence a traveller
    could most easily read as an all-clear. A retraction worded from the alert template would open
    "82 % sjanse for innstilling", which is the opposite of what it means.

    The train is still named exactly as every other notification names it, because the retraction is
    about a specific departure and a client has to be able to match it to the alert it replaces.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    # A snapshot whose one call is well below the alert gate.
    mild = {
        "S1": [
            FakeCall("t1", "A", 1, DEP, p_cancel=0.02, p_impact_dep=0.05),
            FakeCall("t1", "B", 5, None, aimed_arr=DEP + timedelta(minutes=40)),
        ]
    }
    _use_snapshot(mild)

    outcome = varsel.check_and_notify(mild)

    assert len(_subjects(outcome)) == 1
    subject = _subjects(outcome)[0]
    assert subject.alertworthy is False
    assert varsel._WEBHOOK_WITHDRAWAL_TITLE in subject.title, subject.title
    # The stop REGISTRY's names, exactly as the alert wording's route line: a webhook-only route
    # has no traveller-supplied name, and since 2026-09-10 the event never uses one anyway.
    assert subject.body == f"Oslo S → Lillehammer\n{varsel._WEBHOOK_WITHDRAWAL_DETAIL}", subject.body
    assert "innstilling" not in subject.body and "%" not in subject.body


def test_a_declared_cancellation_carries_no_delay_figures_in_its_payload(monkeypatch):
    """The three-way split every writer in this module makes, applied to the event payload.

    When ET has already declared the call cancelled the probabilities are 1.0 by construction
    (`impact._cancelled_prediction`) and every delay figure meant "if it runs" — so `delay` is
    null, exactly as `event.schema.json` states for `phase: confirmed` and exactly as
    `_deterministic_body` and the message input already do it.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    cancelled = {"S1": _cancelled_notice("S1")}
    _use_snapshot(cancelled)

    outcome = varsel.check_and_notify(cancelled)

    [subject] = _subjects(outcome)
    assert subject.cancelled is True
    assert subject.payload["delay"] is None
    assert subject.payload["probabilities"]["cancellation"] == 1.0
    assert subject.payload["effect"] == "cancelled"


def test_the_event_payload_carries_the_destination_its_title_names(monkeypatch):
    """`payload.destination` is the value the title names the train with, and null when the spine
    has no terminus for it -- the same field the journey-alerts read carries, from one builder."""
    import journey_status

    for destination in ("Drammen", None):
        _reset_state()
        monkeypatch.setattr(varsel, "push_enabled", lambda: False)
        monkeypatch.setattr(journey_status, "destination", lambda operator, jkey, d=destination: d)
        _capture_writes(monkeypatch)
        _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
        cancelled = {"S1": _cancelled_notice("S1")}
        _use_snapshot(cancelled)

        [subject] = _subjects(varsel.check_and_notify(cancelled))
        assert subject.payload["destination"] == destination
        assert subject.payload["mode"] == "rail", "KIX-23: a Vy train's line mode"
        assert (" Drammen " in subject.payload["notification"]["title"]) == (destination is not None)
    _use_snapshot(SNAPSHOT)


def test_a_webhook_delivery_can_never_enter_pushed_keys(monkeypatch):
    """U6 scenario 5 / KTD10's second leak, closed structurally rather than by care.

    `pushed_keys` is journey-DEFINITION grain, so a webhook delivery recorded there would mark a
    browser registration's row `pushed` with no browser push behind it — and
    `varsel_decision_groups` picks the wording /historikk quotes off the FIRST pushed row, so the
    page would quote a wording nobody received. That is the 2026-08-21 defect, re-created from the
    other side.

    What makes it impossible is WHERE the delivery happens: `check_and_notify` returns before any
    notification event is sent, so there is no moment at which a client outcome could reach that set.
    Asserted both ways — a shared definition with push off records `pushed=False` while the client
    subject exists, and the source of the delivery module names neither symbol.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)  # a browser registration on the SAME definition

    outcome = varsel.check_and_notify(SNAPSHOT)

    assert _subjects(outcome), "the webhook subject exists"
    row = next(r for r in log.rows if r["situation_number"] == "S1")
    assert row["pushed"] is False, (
        "the browser row must not read `pushed` on the strength of a webhook delivery"
    )
    import pathlib

    text = (pathlib.Path(varsel.__file__).parent / "webhook_delivery.py").read_text()
    assert "pushed_keys" not in text and "import varsel" not in text


def test_the_decision_log_and_the_state_blob_are_written_before_the_outcome_is_built(monkeypatch):
    """U6 scenario 8: a failure in the client work cannot cost the browser cycle's durable writes.

    KTD6 orders every client step that writes or sends after `_record_decisions` and `_save_state`.
    Building the outcome LAST and handing it back is strictly stronger on KTD6's own stated reason:
    the emit and delivery steps run after this function has returned, so a raise in them cannot
    unwind either write at all. This asserts the weaker half that is still checkable here — a raise
    while BUILDING the subjects leaves both writes intact and the cycle reports no subjects.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    saves: list[int] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_save_state", lambda: saves.append(1) or True)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)

    import pathlib

    def raising(*_a, **_k):
        raise RuntimeError("a duck-typed payload bit back")

    monkeypatch.setattr(varsel, "_webhook_payload", raising)
    with _capture_varsel_logs() as records:
        outcome = varsel.check_and_notify(SNAPSHOT)

    assert _subjects(outcome) == [], "no client work this cycle"
    assert log.rows, "and the decision log was still written"
    assert saves, "and the state blob was still saved"
    # Caught PER DEFINITION, not by the outer backstop: one journey's awkward payload must cost
    # that journey's subjects rather than every other client's events in the same cycle.
    results = [e["result"] for e in _events(records, "notification_emit")]
    assert results == ["subject_error", "subjects_skipped"], results
    assert _events(records, "notification_emit")[1]["n"] == 1
    # And the outer guard is still there as the backstop for a raise the loop itself cannot reach.
    assert '"result": "build_error"' in pathlib.Path(varsel.__file__).read_text()


def test_a_subscription_with_no_destination_is_matched_but_never_emitted_for(monkeypatch):
    """R20's per-document rule applied to the four ROUTING fields, one layer past the loader.

    The loader reads them permissively on purpose: the fields it REFUSES on are the ones the pass
    matches with, and a document missing a destination can still be matched — it still collapses
    onto its journey key and still shares the one /impact call and the one wording AE1 asserts.
    Refusing it would take a browser registration's own wording away over a client field. So it is
    matched and simply not emitted for, and the COUNT is logged (never the document — R16).
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC])  # no client_id, no destination_id

    with _capture_varsel_logs() as records:
        outcome = varsel.check_and_notify(SNAPSHOT)

    assert [s for _k, s in written] == ["S1"], "matched and written for"
    assert _subjects(outcome) == [], "and not emitted for"
    assert _events(records, "notification_emit")[0]["result"] == "unroutable"


def test_a_webhook_only_definition_is_written_for_through_the_webhook_policy(monkeypatch):
    """The R16 exposure U2 left open, and the half of it U6 closes.

    A `journey_key` reaching `varsel._write_message` reaches `llm_message.write_message_detailed`,
    which emits `event="llm_message"` — and under `VARSEL_LLM_LOG_PROMPTS=true` the
    full prompt at DEBUG, carrying the traveller's origin, destination and departure time. R16
    forbids that for client data, so a definition NO browser registration holds is routed through
    `notification_wording.WEBHOOK`, which suppresses that record in code rather than by an
    environment variable.

    The discriminator is `by_journey_key`, which U2 kept browser-only precisely so this question has
    a cheap answer. The shared case is unavoidable and by design — AE1 pins one match and one
    wording between the channels, so there is one call and it is the browser's — and this asserts
    both halves, because asserting only the webhook-only one would pass just as happily if every
    subject went through WEBHOOK and AE1 were quietly false.
    """
    import notification_wording

    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    browser_calls: list[str] = []
    client_calls: list[str] = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, *, journey_key, message_input, **_: browser_calls.append(journey_key)
        or "Skrevet av modellen.",
    )

    def webhook_write(route, facts, *, subject_id="", message_input=None, **_):
        client_calls.append(subject_id)
        return notification_wording.Wording(
            title="t", body="b", source="llm", status="ok", message_input=message_input or {}
        )

    monkeypatch.setattr(notification_wording, "write_wording", webhook_write)

    # 1. webhook-only: the WEBHOOK policy, and the browser writer is never reached.
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    varsel.check_and_notify(SNAPSHOT)
    assert client_calls and not browser_calls, (client_calls, browser_calls)

    # 2. SHARED: the browser writer, once, and the client writer not at all.
    _reset_state()
    client_calls.clear()
    browser_calls.clear()
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)
    varsel.check_and_notify(SNAPSHOT)
    assert len(browser_calls) == 1 and not client_calls, (browser_calls, client_calls)


def test_the_figures_warmer_sees_every_match_target_on_the_passs_one_instant(monkeypatch):
    """U15's seam, from the pass's side. Three properties, and each is a different failure.

    EVERY match target, webhook-only ones included: the read serves anybody, and a favourite that
    matches a client's registered corridor is as much a hit as one that matches a browser's. The
    obvious wrong version wires this to `by_journey_key`, which is browser-only by construction
    (KTD3) and would silently warm a subset.

    ONE INSTANT, `cycle_now`, shared with the match itself (U2): the figures are keyed on the Oslo
    date of the instant they were built at, and a warm stamped with each worker's own wall clock
    would file a definition matched either side of midnight under a key no read then asks for.

    And the alerts handed over are the journey's own, not a rebuild -- pinned by identity against
    what the pass returns, because a second `match_journey` call here would double the pass's cost
    for an answer it already holds.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    # TWO DISTINCT definitions on the corridor, and that is what makes the assertions below able to
    # fail: the webhook subscription's window differs from the browser registration's, so they are
    # separate `journey_key`s and separate match targets. Given one shared definition every claim
    # here passes vacuously -- "browser-only" and "all targets" are the same set, and "one instant"
    # is one call.
    _use_notification_store(monkeypatch, [{**WEBHOOK_DOC_ROUTED, "begin": "06:00", "end": "10:00"}])
    _register(DEVICE, from_stop="A", to_stop="B", begin="00:00", end="23:59", days=[0, 1, 2, 3, 4, 5, 6])

    seen: list[tuple] = []
    matched: dict[str, list] = {}
    real_match = varsel.match_journey

    def _remember(journey, now, **kw):
        alerts = real_match(journey, now, **kw)
        matched[varsel.journey_key(journey)] = alerts
        return alerts

    monkeypatch.setattr(varsel, "match_journey", _remember)
    monkeypatch.setattr(varsel, "_figures_warmer", lambda key, journey, alerts, now: seen.append((key, alerts, now)))
    varsel.check_and_notify(SNAPSHOT)

    assert len(matched) == 2, f"control: two distinct definitions were matched, not {len(matched)}"
    assert seen, "the seam was wired and pass 1a warmed nothing"
    assert {key for key, _, _ in seen} == set(matched), (
        "every definition the pass MATCHED was warmed -- webhook-only ones included, which is what "
        "wiring this to the browser-only `by_journey_key` would silently break"
    )
    assert len({now for _, _, now in seen}) == 1, "one instant across the pass, never a worker's own clock"
    for key, alerts, _ in seen:
        assert alerts is matched[key], "the pass's own alerts, not a second match"


def test_the_webhook_wording_gate_is_the_webhook_switch_not_varsel_llm_enabled(monkeypatch):
    """The two delivery switches stay separate, which is the rollout order's whole point.

    "Enable the client flag in dev first, with deterministic wording, then model wording once
    matching and delivery qualify." Sharing `VARSEL_LLM_ENABLED` would flip client prose on the
    moment it goes on for the PWA, in the same deploy — precisely the coupling the 2026-08-07
    generation/delivery split removed one layer down.

    Read ONCE per cycle, like `_record_decisions`' own two gate reads: a flag re-read per subject
    could write for one train and not the next inside one pass.
    """
    import notification_wording

    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)

    # Client prose OFF (the default everywhere today): the event carries the template.
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: False)
    outcome = varsel.check_and_notify(SNAPSHOT)
    template_body = _subjects(outcome)[0].body
    assert "Toget er innstilt. Ta neste tog." not in template_body

    # Client prose ON: the same cached wording the browser card would show.
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: True)
    outcome = varsel.check_and_notify(SNAPSHOT)
    assert "Toget er innstilt. Ta neste tog." in _subjects(outcome)[0].body

    # And a switch that raises reads as OFF -- the failure direction of a delivery gate is closed.
    def boom() -> bool:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", boom)
    outcome = varsel.check_and_notify(SNAPSHOT)
    assert "Toget er innstilt. Ta neste tog." not in _subjects(outcome)[0].body


def test_a_confirmed_cancellation_never_carries_the_wording_written_before_it(monkeypatch):
    """The cancellation title over the pre-cancellation body, and why the cache cannot notice.

`_message_key` carried no `cancelled` flag until KTD9 (2026-09-12), so
    a wording written while the train was merely at risk shared one cache entry with the reading
    taken after ET declared it gone. Both halves of that are closed now — the flag is in the key,
    AND `_observations_for_key` still refuses the cache outright — and this is what says so. The TITLE
    is rebuilt from this cycle's `message_input`
    (`innstilt: True`), the BODY is the cached string — so the notification event read «Tog L1 07:18 er
    innstilt» over «91 % sjanse for innstilling, typisk 15-27 min forsinket», beside
    `delay: null`, `effect: "cancelled"` and `probabilities.cancellation: 1.0` in the same payload.

    Reachable under ONE situation number, which is what makes it the common case rather than a
    corner: measured in dev on 2026-08-19, 70 of 90 declared-cancelled rail calls were named by an
    SX situation that already existed — so the flip happens with the message key unchanged, and
    `notification_store._transition('predicted', 'confirmed')` mints a real revision and a real delivery
    for it. It is also the highest-value notification the channel sends: a `confirmed` revision is
    cap-exempt and replaces a delivered one.

    Nothing forgets the entry in between. `_reconcile_caches`' only unconditional `_forget_message`
    is the below-threshold one, and a declared cancellation scores (1.0, 1.0) and stays alert-worthy
    — and the write pass short-circuits on `message_key in _messages`, so it is never refreshed
    either. The narrow fix is to refuse the cache for a declared cancellation: the template renders
    «Innstilt» and carries no delay figures, which is the documented correct wording for a confirmed
    call (`impact._cancelled_prediction`'s own rule). The browser card reads the same stale entry
    through `_deliverable_message` and still does; that half is pre-existing and needs its own pass
    over `_messages`/`_message_meta`/`_alternatives`/`_message_attempts`.
    """
    import notification_wording

    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: True)
    _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)

    # Cycle 1: at risk, not yet cancelled. The model's prose is written and cached.
    outcome = varsel.check_and_notify(SNAPSHOT)
    assert "Toget er innstilt. Ta neste tog." in _subjects(outcome)[0].body
    assert varsel._messages, "the wording is cached, which is what the next cycle reuses"

    # Cycle 2: the SAME situation now declares the train cancelled.
    _use_snapshot({"S1": _cancelled_notice("S1")})
    outcome = varsel.check_and_notify(_active_snapshot["value"])
    [subject] = _subjects(outcome)
    assert subject.cancelled is True, "the reading this cycle is a declared cancellation"
    assert "innstilt" in subject.title.lower(), subject.title
    assert "Toget er innstilt. Ta neste tog." not in subject.body, (
        "the body is this cycle's template, not the wording written before the cancellation"
    )
    assert "Innstilt" in subject.body, subject.body
    # And the payload it rides in says the same thing, so the two cannot be read as disagreeing.
    assert subject.payload["effect"] == "cancelled"
    assert subject.payload["probabilities"]["delay_ge10"] is None
    assert subject.payload["notification"]["body"] == subject.body


def test_the_write_budgets_clock_is_shared_and_its_call_allowance_is_not(monkeypatch):
    """`notification_wording.PassBudget`'s stated split, at the one call site that has to honour it.

    The CLOCK is a property of the pass — two surfaces writing inside one pass cannot each have
    their own, and the reservation is what makes the deadline a ceiling on when the pass ENDS. The
    COUNT is a property of the surface: merged, a client with a few hundred subscriptions would
    spend `_MAX_LLM_CALLS_PER_CYCLE` on client wordings and silently retire the browser ones, which
    is that constant's own lesson read the other way round.
    """
    budget = varsel._WriteBudget(1, varsel.monotonic() + 3600)
    assert budget.claim_clock() is True and budget.claimed == 0, "the clock only"
    assert budget.claim() is True and budget.claimed == 1
    assert budget.claim() is False, "the count binds for the browser surface"
    assert budget.claim_clock() is True, "and not for the client one"

    spent = varsel._WriteBudget(9, varsel.monotonic() - 1)
    assert spent.claim_clock() is False, "an expired clock binds for BOTH"
    assert spent.claim() is False


def test_the_locked_pass_budget_is_safe_across_the_write_pool(monkeypatch):
    """`PassBudget` documents itself as not thread-shared, and pass 1c is `_LLM_WORKERS`-wide.

    `self.left -= 1` is a read-modify-write and the GIL does not make it atomic, so unlocked the
    ceiling could be overspent by up to one call per worker. Driven from more threads than the limit
    allows, the number of successful takes must be exactly the limit.
    """
    import threading

    budget = varsel._LockedPassBudget(5)
    taken: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        got = budget.take()
        with lock:
            taken.append(got)

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(taken) == 5, f"exactly the limit, got {sum(taken)}"


def test_a_webhook_subscription_is_invisible_on_every_varsel_surface(monkeypatch):
    """U2 scenario 6 for the /varsel side, and R16: nothing about a client reaches the PWA.

    A webhook subscription is a view merged inside `check_and_notify` and thrown away with the
    cycle (KTD3), so the journey list, the state file and the device registry must all read exactly
    as they would with no webhook channel at all. Asserted after a cycle in which the subscription
    genuinely matched and earned a wording, since that is the only interesting moment: a view that
    contributed nothing could not leak anything either.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC])

    varsel.check_and_notify(SNAPSHOT)

    assert written, "the subscription really was matched and written for"
    assert varsel._journeys == {} and varsel._devices == {}
    assert varsel._notified == set()
    listing = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    assert listing.status_code == 200 and listing.json()["journeys"] == []
    # /config is the PWA's only other read of module state, and it says nothing about channels.
    # What this is about, and not the exact key set: an unrelated future field would otherwise
    # fail this test with a message about clients, which is the worst kind of failing assertion.
    assert not any(
        "webhook" in key for key in client.get("/varsel-api/config").json()
    ), "the PWA's config gains no client field: the channel is not its business"


def test_a_webhook_document_naming_a_collapsed_stop_ref_groups_with_the_browser_journey(
    monkeypatch,
):
    """The 2026-08-03 picker bug, one layer out — and it would have been silent.

    `_canonicalize_journeys` only ever walks `_journeys`, so nothing would have rewritten a client
    document naming a ref the stop registry has since collapsed onto a primary. Left alone it
    produces a DIFFERENT `journey_key` for the identical physical trip: two groups, two /impact
    calls, two wordings, and AE1's claim quietly false with every assertion about a single channel
    still passing.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _capture_writes(monkeypatch)
    varsel.set_stop_aliases({"A2": "A"})  # A2 is the same physical place as A, collapsed onto A
    try:
        _use_notification_store(monkeypatch, [{**WEBHOOK_DOC, "from_stop": "A2"}])
        _register(DEVICE)
        varsel.check_and_notify(SNAPSHOT)
    finally:
        varsel.set_stop_aliases({})

    assert written == [("A|B|00:00|23:59|0,1,2,3,4,5,6", "S1")], (
        f"one group, one wording, keyed on the canonical refs; got {written}"
    )


def test_the_webhook_loader_refuses_exactly_what_the_registration_api_refuses():
    """R2: a webhook subscription is `/varsel`'s registration shape, including the refusals.

    The loader restates `JourneyIn`'s three window rules rather than importing the model — a
    webhook subscription has no `device_id`, and a load step on the ingestion thread must be
    indifferent to fields a NEWER binary added, which a model with a growing required set is not.
    That restatement is exactly the kind of duplicate that drifts into being looser, so the two are
    pinned against each other here: the same shapes, the same verdicts.
    """
    import pydantic

    cases = [
        ({}, True),                                   # the valid baseline
        ({"begin": "24:00"}, False),
        ({"end": "7:5"}, False),
        ({"begin": "10:00", "end": "09:00"}, True),   # a window over midnight, accepted by both
        ({"begin": "10:00", "end": "10:00"}, False),
        ({"days": []}, False),
        ({"days": [7]}, False),
        ({"days": [-1]}, False),
        ({"to_stop": "A"}, False),                    # from == to
    ]
    for overrides, want_ok in cases:
        doc = {**WEBHOOK_DOC, **overrides}
        loader_ok = True
        try:
            varsel._parse_webhook_recipient(doc)
        except (KeyError, TypeError, ValueError) as exc:
            # The three classes a malformed document can reach here; anything else is a defect in
            # the loader rather than a bad document, and this test must not paper over it.
            loader_ok = False
            assert str(exc), overrides
        api_ok = True
        try:
            varsel.JourneyIn(device_id="dev-abc12345", **{k: v for k, v in doc.items()
                                                          if k != "recipient_id"})
        except pydantic.ValidationError:
            api_ok = False
        assert loader_ok is want_ok, f"loader disagreed on {overrides}"
        assert api_ok is want_ok, f"JourneyIn disagreed on {overrides}"

    # A field the running binary does not know is IGNORED, not refused: the store will grow columns
    # (a destination, a quota, a test marker) and a load step that rejected unknown keys would stop
    # matching the whole collection on the deploy that adds one.
    kept = varsel._parse_webhook_recipient({**WEBHOOK_DOC, "some_future_field": {"a": 1}})
    assert set(kept.journey) == {"from_stop", "to_stop", "begin", "end", "days"}
    assert kept.recipient_id == "sub-0001" and kept.delivered == frozenset()


def test_the_client_read_is_no_longer_bounded_by_a_document_ceiling():
    """U6 removed the ceiling, and the whole point is that a big collection arrives WHOLE.

    It used to stop at `_MAX_WEBHOOK_RECIPIENTS` (2 000) and report `truncated`, on the reasoning
    that a pilot is one client and a few hundred subscriptions so anything approaching the cap is a
    store bug. At 100 000 it is growth, and a cap would have matched the first 2 000 and silently
    retired the rest -- which is the failure this replaces: nothing is clipped, and what says
    whether the population is complete is the mirror's readiness instead.
    """
    n = 5000
    provider_calls = []

    def big():
        provider_calls.append(1)
        return [{**WEBHOOK_DOC, "recipient_id": f"sub-{i}"} for i in range(n)]

    before = (varsel._webhook_enabled, varsel._webhook_provider)
    varsel._webhook_enabled, varsel._webhook_provider = (lambda: True), big
    try:
        loaded = varsel._load_webhook_recipients()
    finally:
        varsel._webhook_enabled, varsel._webhook_provider = before
    assert len(loaded) == n, "the pass clipped a population it is supposed to carry whole"
    assert provider_calls == [1], "one call: the mirror hands over the whole list"


def test_the_suites_provider_forwards_the_fetch_path(monkeypatch):
    """This suite's provider stands in for `main._varsel_impact` in every e2e check here, so it must
    forward `path` to the real engine exactly as the real provider does (2026-09-10) — a double that
    swallowed it would keep every check green while the pull read spent the poller's budget.

    Pinned at `fetch_candidates`, the seam this suite stubs structurally (see the module-level stub:
    the ledger below it is unreachable from here by design). The pin that asks the ledger itself,
    through the real provider, is `test_varsel.test_the_real_provider_charges_the_pull_ledger`.
    """
    paths = []
    monkeypatch.setattr(
        alternatives, "fetch_candidates", lambda *a, **k: paths.append(k.get("path")) or []
    )
    alerts = varsel.match_journey(_JOURNEY, with_alternative=True, path="pull")
    assert alerts and alerts[0].alertworthy, "control: the train must be worth a lookup"
    assert paths and set(paths) == {"pull"}, paths
    paths.clear()
    varsel.match_journey(_JOURNEY, with_alternative=True)
    assert paths and set(paths) == {alternatives._POLLER_PATH}, paths


# ---- U2 of the pull read: the poller's caches are READ for a registered definition, never written
def test_the_cached_wording_and_alternative_are_read_for_a_registered_definition_and_never_written(
    monkeypatch,
):
    """KTD6 / R10. The read hands a registered definition the wording and the alternative the
    poller already cached, under one lock read and `_webhook_wording`'s rules: raw entries (not
    through the browser delivery gate), no wording for a declared cancellation, None where absent.
    And it must never WRITE either cache: pass 1c records `ok_cached` for a key already in
    `_messages`, so an entry the read had written would land on `/historikk` under the browser's
    attribution. Asserted by comparing dict copies around every call."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda *a, **k: "Toget er innstilt.")
    _register(DEVICE)
    journey = next(iter(varsel._journeys.values()))
    pair = varsel._pair(journey)
    alert = varsel.match_journey(journey)[0]
    # Seeded BEFORE the pass, because since KTD9 the alternative is part of the wording key: the
    # pass then writes its wording under the key naming this advice, which is the key the read
    # derives. Injected afterwards it would be a different key and the read would correctly find
    # no wording -- a true answer to a question this test is not asking.
    alternative = alternatives.AlternativeJourney(
        departure_time=DEP + timedelta(minutes=20),
        arrival_time=DEP + timedelta(minutes=50),
        duration_min=30, minutes_saved=10, legs=[],
    )
    varsel._alternatives[varsel._subject_key(pair, alert)] = alternative
    varsel.check_and_notify(SNAPSHOT)
    message_key = varsel._message_key(pair, alert)
    assert varsel._messages.get(message_key) == "Toget er innstilt.", "control: the pass cached it"

    def unchanged(call):
        messages, alts = dict(varsel._messages), dict(varsel._alternatives)
        result = call()
        assert varsel._messages == messages and varsel._alternatives == alts, "the read wrote"
        return result

    got = unchanged(lambda: varsel.cached_wording_and_alternative(pair, alert, enabled=True))
    assert got == ("Toget er innstilt.", alternative)

    cancelled = alert.model_copy(update={"cancelled": True})
    got = unchanged(lambda: varsel.cached_wording_and_alternative(pair, cancelled, enabled=True))
    assert got == (None, alternative), "no wording for a declared cancellation, still the alternative"

    got = unchanged(lambda: varsel.cached_wording_and_alternative(pair, alert, enabled=False))
    assert got == (None, alternative), "the delivery gate withholds the wording only"

    got = unchanged(lambda: varsel.cached_wording_and_alternative(("X", "Y"), alert, enabled=True))
    assert got == (None, None)


def test_a_failed_push_keeps_its_severity_and_an_unexpected_raise_keeps_its_traceback():
    """One record per attempt (R11) must not mean one LEVEL per attempt.

    Consolidating the old prose lines into the `event="push"` audit record moved every failure to
    INFO, and the runbook's "any ERROR is worth a look" rule watches ERROR only. A defect that
    makes EVERY push raise — a pywebpush upgrade, a malformed VAPID key — would then leave no
    ERROR and no WARNING anywhere, visible only through the push failure-RATIO rule, which needs
    >5 attempts in 30 min and so cannot see a quiet night. `gone` stays INFO: a device that
    unsubscribed is routine, and the system working.
    """
    from types import SimpleNamespace

    import pywebpush

    def _attempt(webpush_stub):
        before = pywebpush.webpush
        pywebpush.webpush = webpush_stub
        try:
            with _capture_varsel_logs() as records:
                result, detail = varsel._send_push(
                    {"endpoint": "https://fcm.googleapis.com/sub/1"}, {"title": "t", "body": "b"}
                )
                pushes = [r for r in records if getattr(r, "fields", {}).get("event") == "push"]
                varsel._log_push("alert", result, "dev-1", {"title": "t"}, error_detail=detail)
                pushes = [r for r in records if getattr(r, "fields", {}).get("event") == "push"]
            return result, detail, pushes[-1]
        finally:
            pywebpush.webpush = before

    def _raiser(exc):
        def _raise(**_kwargs):
            raise exc

        return _raise

    result, _detail, record = _attempt(lambda **kwargs: None)
    assert result == "sent" and record.levelno == logging.INFO

    gone = pywebpush.WebPushException("gone", response=SimpleNamespace(status_code=410, text="G"))
    result, _detail, record = _attempt(_raiser(gone))
    assert result == "gone" and record.levelno == logging.INFO, "an unsubscribed device is routine"

    five = pywebpush.WebPushException("err", response=SimpleNamespace(status_code=500, text="boom"))
    result, _detail, record = _attempt(_raiser(five))
    assert result == "error"
    assert record.levelno == logging.WARNING, "a failed delivery is at least a warning"
    assert record.fields["push_error_status"] == 500

    # A WebPushException carrying NO response — pywebpush's "Missing keys", encryption errors —
    # where the exception's own message is the entire diagnosis.
    bare = pywebpush.WebPushException("Missing keys")
    result, detail, record = _attempt(_raiser(bare))
    assert result == "error"
    assert "Missing keys" in (detail or {}).get("body", ""), (
        "a failure with no response body must still say what went wrong"
    )

    # An unexpected raise is a defect: ERROR, and the raising frame must be recoverable.
    result, detail, record = _attempt(_raiser(RuntimeError("socket melted")))
    assert result == "error"
    assert record.levelno == logging.ERROR, "an unexpected raise is a defect, not a bad delivery"
    assert "socket melted" in record.fields["push_error_traceback"]
    assert "Traceback" in record.fields["push_error_traceback"], (
        "the exception NAME is not the frame; a traceback is what makes the defect findable"
    )


# ---- One clock for the pass, and a heartbeat inside it (U2) -------------------------------------


def test_every_definition_in_a_pass_is_matched_at_the_cycles_own_instant(monkeypatch):
    """Pass 1a hands `match_journey` the cycle's `now`, not each worker's wall clock.

    Three things ride on that instant and all three are decisions about the traveller: which
    windows are open (`journey_windows`), which trains can still be caught (`catchable_after`) and
    what `decided_at` the decision log records. Sampled per journey they disagree by however long
    the pass takes -- which at ten times the pilot's registrations is seconds, not microseconds --
    so two definitions on one stop pair could be told different things about one train, and the
    decision log would carry a scatter of instants where the cycle has exactly one.

    It is also what makes the per-generation index useful: a memo keyed on a window the caller
    derived from its own clock is shared by nobody.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    seen: list = []
    real = varsel.match_journey

    def recording(journey, now=None, **kw):
        seen.append(now)
        return real(journey, now, **kw)

    for i in range(4):
        _register(f"{DEVICE}-clock-{i}", begin=f"0{i}:00", end="23:59")
    # AFTER the registrations: `POST /journeys` renders the card, which matches on the REQUEST path
    # and legitimately uses its own clock. What this is about is the poller's pass.
    monkeypatch.setattr(varsel, "match_journey", recording)
    varsel.check_and_notify(SNAPSHOT)
    assert len(seen) == 4, f"four definitions, {len(seen)} matches"
    assert all(n is not None for n in seen), "the pass left `now` to the worker's wall clock"
    assert len(set(seen)) == 1, f"the pass matched at {len(set(seen))} different instants"


class _InlineExecutor:
    """`ThreadPoolExecutor` without threads, for the one shape `varsel` uses (`with ... as pool:
    pool.map(...)`). The builtin `map` is lazy, so each call runs as its result is consumed."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def map(self, fn, *iterables):
        return map(fn, *iterables)


def test_the_match_pass_beats_the_heartbeat_before_it_finishes(monkeypatch):
    """A pass long enough to look wedged must not BE wedged as far as /health is concerned.

    `/health`'s staleness rule is "no STEP has finished in `HEALTH_STALE_AFTER_S` (600 s)", and
    `varsel_notify` is one `_phase`, so until now the whole pass beat exactly once -- at its end.
    That was fine at 226 definitions and is the wrong shape at 100 000: a pass that slows for any
    reason (a Journey Planner outage holding 16 workers at their timeout, a bad morning) reads as a
    wedged poller, /health answers 503, the liveness probe restarts the pod, and the restart comes
    up with both planned-call tables cold -- which is the self-sustaining crash loop `_beat`'s own
    docstring describes.

    So the beat is per CHUNK of definitions, and this pins it where it matters: beats land while
    definitions are still being matched, not only after the last one.

    The pass runs on `_InlineExecutor` here, not on sixteen threads. `_drain` beats per chunk of
    results CONSUMED, while `matched` counts matches the workers FINISHED, and with real threads the
    workers can run every match before the consumer drains its first chunk, so every beat read 129
    (CI, 2026-09-13 and 2026-09-25: `[129, 129, 129, 129]`). Inline, a match runs as its result is
    consumed, so the two counts are one and the chunk boundaries are exact.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "ThreadPoolExecutor", _InlineExecutor)
    matched: list[str] = []
    beats: list[int] = []
    real = varsel.match_journey

    def recording(journey, now=None, **kw):
        matched.append(journey["from_stop"])
        return real(journey, now, **kw)

    definitions = varsel._HEARTBEAT_EVERY * 2 + 1
    _seed_definitions(definitions)
    monkeypatch.setattr(varsel, "match_journey", recording)
    varsel.configure(
        impact_provider=varsel._impact_provider,
        stops_provider=varsel._stops_provider,
        beat=lambda: beats.append(len(matched)),
    )
    try:
        varsel.check_and_notify(SNAPSHOT)
    finally:
        varsel.configure(
            impact_provider=varsel._impact_provider, stops_provider=varsel._stops_provider
        )
    assert len(matched) == definitions, f"{len(matched)} of {definitions} definitions matched"
    assert beats, "the pass never beat the heartbeat"
    mid_pass = [n for n in beats if 0 < n < definitions]
    assert mid_pass == [varsel._HEARTBEAT_EVERY, 2 * varsel._HEARTBEAT_EVERY], (
        f"the match pass should beat once per {varsel._HEARTBEAT_EVERY} definitions: {beats}"
    )


def test_a_broken_heartbeat_seam_never_takes_the_cycle(monkeypatch):
    """Instrumentation must not be able to stop alerting -- `_span`'s rule, applied to the beat.

    This runs on the ingestion thread, where an exception escaping pass 1a costs a whole cycle's
    pushes. A heartbeat is a liveness signal about the pass; it is not allowed to end it.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")

    def boom():
        raise RuntimeError("heartbeat exploded")

    _seed_definitions(varsel._HEARTBEAT_EVERY + 1)
    varsel.configure(
        impact_provider=varsel._impact_provider,
        stops_provider=varsel._stops_provider,
        beat=boom,
    )
    try:
        outcome = varsel.check_and_notify(SNAPSHOT)
    finally:
        varsel.configure(
            impact_provider=varsel._impact_provider, stops_provider=varsel._stops_provider
        )
    assert outcome is not None, "the pass died on its own heartbeat"


# ---- U3: one wording and one alternative lookup per (place pair, train) -------------------------
#
# KTD9. Until 2026-09-12 every cache here was keyed on the journey DEFINITION
# (`from|to|begin|end|days`), so two commuters on one corridor with different windows paid two
# backend calls for one train and could be shown two different sentences about it. The key is now
# the PAIR plus what the wording actually states, which is `notification_pull`'s own shape — moved
# into `notification_wording` so both modules import it from a leaf and `varsel` never depends on
# the read.

# Train `t1` also calls C, so one departure serves two pairs (A→B and A→C). That is the other
# direction of the same risk: a key shared too widely shows one trip another trip's text.
SNAPSHOT_TWO_PAIRS = {
    "S1": [
        *SNAPSHOT["S1"],
        FakeCall("t1", "C", 7, None, aimed_arr=DEP + timedelta(minutes=70)),
    ]
}


# `alternatives.fetch_candidates` refuses a ref that is not NSR-shaped before it reaches the cache
# (the refs are spliced into a GraphQL document), so the Journey Planner pin below cannot use the
# suite's "A"/"B" placeholders.
NSR_FROM = "NSR:StopPlace:337"
NSR_TO = "NSR:StopPlace:418"
SNAPSHOT_NSR = {
    "S1": [
        FakeCall("t9", NSR_FROM, 1, DEP, p_cancel=0.82, p_impact_dep=0.9),
        FakeCall("t9", NSR_TO, 5, None, aimed_arr=DEP + timedelta(minutes=40)),
    ]
}


def _pair_definitions(
    n: int, *, from_stop: str = "A", to_stop: str = "B", prefix: str = "pair"
) -> list[str]:
    """`n` distinct definitions on ONE pair, straight into the store.

    `_seed_definitions`' shape, but returning the keys and taking the destination, because every
    scenario below is about what two definitions on one pair share and what two pairs do not.

    **Distinct by WEEKDAY SET, not by window, and that is a bug fix rather than a preference.**
    `journey_key` is (from, to, begin, end, days) and every one of those five also decides whether a
    definition MATCHES -- so making the definitions distinct by giving them windows of `00:00`,
    `01:00`, `02:00`... made the fixture depend on the wall clock. The snapshot's departure is about
    two hours ahead of now, so from roughly 22:00 Oslo it lands before 02:00 and the third
    definition stops matching: the tests over this fixture failed for four hours a night and passed
    the rest of the time, which is worse than failing outright. Each definition now covers the whole
    day and drops one weekday that is neither today nor tomorrow, so the keys differ and every one
    of them matches whatever the hour is.
    """
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo as _Zone

    today = _dt.now(_Zone("Europe/Oslo")).weekday()
    assert n <= 5, "past five, the excluded days would reach tomorrow and the fixture would bite"
    keys = []
    for i in range(n):
        device = f"{DEVICE}-{prefix}-{i:03d}"
        varsel._devices[device] = {
            "subscription": SUBSCRIPTION, "created_ts": "2026-01-01T00:00:00+00:00"
        }
        dropped = (today + 2 + i) % 7
        record = {
            "device_id": device, "from_stop": from_stop, "to_stop": to_stop,
            "begin": "00:00", "end": "23:59",
            "days": [d for d in range(7) if d != dropped],
            "created_ts": "2026-01-01T00:00:00+00:00",
        }
        varsel._journeys[f"{prefix}-{i:03d}"] = record
        keys.append(varsel.journey_key(record))
    return keys


def test_two_definitions_on_one_pair_share_one_wording(monkeypatch):
    """KTD9's headline: one backend call per (pair, train), and both cards read the same sentence.

    Two registrations of the SAME corridor with different windows — the ordinary shape of a
    commuter corridor, and the one that multiplies at 100 000 subscriptions. Before this the two
    were separate `_messages` keys, so the pair cost two Vertex calls per disrupted train and the
    two travellers could be shown two different sentences about one departure.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, **kw: written.append(1) or f"Melding {len(written)}.",
    )
    _pair_definitions(2)

    varsel.check_and_notify(SNAPSHOT)

    assert len(written) == 1, f"one train on one pair must cost one call, not {len(written)}"
    texts = set()
    for jid in varsel._journeys:
        model = varsel._journey_model(jid, varsel._journeys[jid])
        texts.update(a.message for a in model.alerts)
    assert texts == {"Melding 1."}, f"both cards must read the shared wording, got {texts}"


def test_the_same_train_on_two_pairs_is_worded_twice(monkeypatch):
    """The other direction: the key must not be so wide that two trips share one sentence.

    One departure legitimately serves several corridors — the advice names the traveller's own
    origin and destination, so A→B and A→C are two wordings about one train and always were.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = []
    monkeypatch.setattr(
        varsel, "_write_message", lambda alert, **kw: written.append(1) or "Skrevet."
    )
    _use_snapshot(SNAPSHOT_TWO_PAIRS)
    _pair_definitions(1, to_stop="B", prefix="to-b")
    _pair_definitions(1, to_stop="C", prefix="to-c")

    varsel.check_and_notify(SNAPSHOT_TWO_PAIRS)

    assert len(written) == 2, f"two pairs is two wordings, got {len(written)}"


def test_a_rejected_reply_retires_the_pair_and_not_each_definition(monkeypatch):
    """`_message_attempts` is the pair's budget now, so a second definition does not re-ask.

    The give-up rule exists because a payload the writer cannot handle fails again on every tick
    for the situation's 12 h life. Keyed per definition, a corridor with 500 registrations would
    spend 500 × `_MAX_MESSAGE_ATTEMPTS` calls learning one thing.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    attempts = []

    def rejected(alert, *, outcome=None, **kw):
        attempts.append(1)
        if outcome is not None:
            outcome["status"] = "rejected"

    monkeypatch.setattr(varsel, "_write_message", rejected)
    _pair_definitions(3)

    for _ in range(8):
        varsel.check_and_notify(SNAPSHOT)

    assert len(attempts) == varsel._MAX_MESSAGE_ATTEMPTS, (
        f"the pair's budget is {varsel._MAX_MESSAGE_ATTEMPTS} attempts, "
        f"{len(attempts)} were spent"
    )


def test_a_cycle_that_establishes_no_alternative_does_not_rewrite_the_wording(monkeypatch):
    """REGRESSION GUARD, and the one the new key most easily breaks.

    The alternative is part of the key (a wording quotes a specific replacement train), and the
    alternative that belongs in it is the EFFECTIVE one — the cached answer — not the fresh alert's
    field. A lookup is skipped on most cycles (the impact gate, the 6 h horizon,
    `impact._MAX_ALTERNATIVE_LOOKUPS`, a Journey Planner outage), and `_reconcile_caches` keeps the
    cached answer through that silence precisely so the card does not flap. Keying on the raw field
    would make every silent cycle a cache miss: one backend call per alerting train per cycle, for
    text that is already written.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = []
    monkeypatch.setattr(
        varsel, "_write_message", lambda alert, **kw: written.append(1) or "Ta R10 kl 08:14."
    )
    offered = alternatives.AlternativeJourney(
        departure_time=DEP.astimezone(UTC) + timedelta(minutes=10),
        arrival_time=DEP.astimezone(UTC) + timedelta(minutes=45),
        duration_min=35, minutes_saved=5, legs=[],
    )
    real = varsel.match_journey

    def with_alternative(journey, now=None, **kw):
        alerts = real(journey, now, **kw) if now is not None else real(journey, **kw)
        for alert in alerts:
            alert.alternative_journey = offered
        return alerts

    monkeypatch.setattr(varsel, "match_journey", with_alternative)
    _pair_definitions(1)
    varsel.check_and_notify(SNAPSHOT)
    assert len(written) == 1, "the first cycle writes once"

    # The lookup is skipped this cycle: the alert carries no alternative, and the cache keeps the
    # one it found. Nothing about the advice has changed, so nothing may be re-written.
    monkeypatch.setattr(varsel, "match_journey", real)
    varsel.check_and_notify(SNAPSHOT)
    assert len(written) == 1, (
        f"a cycle that established no alternative re-wrote the wording ({len(written)} calls)"
    )


def test_varsel_does_not_import_the_pull_read(monkeypatch):
    """The plan's stop condition, checked over the module's identifiers.

    The key shape is shared, and the obvious way to share it is for whichever module got it second
    to import the first. `notification_pull` imports `varsel` (it reads the poller's caches), so
    the reverse would be a cycle, and `varsel` would gain the read's limiter, its executor and its
    caches on the ingestion thread. The shape both use lives in `notification_wording`, a leaf.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(varsel))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "notification_pull" not in imported, "varsel must not depend on the pull read"
    assert "notification_wording" in imported, "the shared key shape comes from the leaf module"
    assert varsel._message_key.__module__ == "varsel"

    import notification_wording

    assert callable(notification_wording.wording_key), "the shape is the leaf module's to own"


def test_a_webhook_only_pair_is_worded_once_under_the_webhook_policy(monkeypatch):
    """Two client subscriptions on one pair cost one wording, and it is NOT the browser's.

    R16. The new key names no definition, so a shared call could put a client route's origin and
    destination into the browser policy's prompt/reply DEBUG record, written
    under `VARSEL_LLM_LOG_PROMPTS=true`. `notification_wording.WEBHOOK` suppresses that record in code,
    and the discriminator is now the PAIR: the webhook policy unless a browser registration on the
    pair contributed this train.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _capture_writes(monkeypatch)
    _use_notification_store(
        monkeypatch,
        [
            {**WEBHOOK_DOC_ROUTED, "recipient_id": "sub-0001", "begin": "00:00"},
            {**WEBHOOK_DOC_ROUTED, "recipient_id": "sub-0002", "subscription_id": "sub-0002",
             "begin": "01:00"},
        ],
    )

    varsel.check_and_notify(SNAPSHOT)

    assert len(written) == 1, f"one pair, one train, one wording — got {len(written)}"
    # `_capture_writes` records the browser writer's `journey_key` and the webhook writer's
    # `subject_id`; only the webhook one ran, so nothing here came off `varsel._write_message`.
    assert varsel._messages, "the shared wording must be cached under the pair's key"


def test_a_browser_registration_on_the_pair_keeps_the_shared_call_on_the_browser_policy(monkeypatch):
    """The other half of the same rule, and the half that must NOT change.

    A definition a browser registration holds is written for by `varsel._write_message` today, and
    a webhook subscription on the same PAIR (a different window, so a different definition) must
    not move it to the client policy — the card reads that wording, and the prompt record for a
    route a browser registration holds would exist with no webhook channel at all.
    """
    import notification_wording

    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    browser_calls = []
    client_calls = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, **kw: browser_calls.append(1) or "Skrevet av modellen.",
    )

    def webhook_write(route, facts, *, subject_id="", message_input=None, **_):
        client_calls.append(subject_id)
        return notification_wording.Wording(
            title="t", body="b", source="llm", status="ok", message_input=message_input or {}
        )

    monkeypatch.setattr(notification_wording, "write_wording", webhook_write)
    _pair_definitions(1, prefix="browser")  # begin 00:00
    _use_notification_store(
        monkeypatch, [{**WEBHOOK_DOC_ROUTED, "begin": "05:00"}]  # same pair, its own window
    )

    varsel.check_and_notify(SNAPSHOT)

    assert len(browser_calls) == 1, f"the browser writer ran {len(browser_calls)} times"
    assert client_calls == [], "a browser registration on the pair owns the wording"


def test_five_definitions_on_one_pair_issue_one_journey_planner_lookup(monkeypatch):
    """PINS TODAY'S SHARING rather than adding a memo (KTD9).

    `alternatives._cache` keys on (from, to, arrive-by, anchor) with a 10-minute TTL and
    cross-thread single-flight, and the anchor for the in-time tier is the disrupted train's own
    AIMED arrival — stable across definitions and across cycles. So five definitions on one pair
    asking about one train already spend one outbound call, and this is what says so if a future
    change to the key or the anchor quietly makes it five.

    Driven through the REAL `fetch_candidates`: the suite stubs that function wholesale (it would
    otherwise open a socket), and a stub there sits ABOVE the cache, so the pin would count five
    and prove nothing. The HTTP call underneath it is what is counted instead.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_write_message", lambda alert, **kw: None)
    fetches = []
    monkeypatch.setattr(
        alternatives, "_fetch_trip_patterns",
        lambda *a, **k: fetches.append(1) or [],
    )
    monkeypatch.setattr(impact.alternatives, "fetch_candidates", _REAL_FETCH_CANDIDATES)
    alternatives._cache._entries.clear()
    alternatives._cache._failed_at.clear()
    alternatives._fetch_calls[alternatives._POLLER_PATH] = []
    _use_snapshot(SNAPSHOT_NSR)
    _pair_definitions(5, from_stop=NSR_FROM, to_stop=NSR_TO)

    varsel.check_and_notify(SNAPSHOT_NSR)

    assert fetches, "the lookup never ran; the pin proves nothing"
    assert len(fetches) <= 2, (
        f"five definitions on one pair issued {len(fetches)} Journey Planner lookups; the "
        "in-time query and its fallback are the two a single train may cost"
    )


def test_the_written_wordings_are_capped_per_pair_and_not_per_definition(monkeypatch):
    """`_MAX_MESSAGES_PER_JOURNEY` is a PAIR's cap now.

    Per definition it multiplied by the number of registrations on a corridor, which is exactly
    the number this plan is scaling. Two disrupted trains, two definitions, a cap of one: one
    wording, for the soonest departure.
    """
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(varsel, "_MAX_MESSAGES_PER_JOURNEY", 1)
    _use_snapshot(SNAPSHOT_TWO_DISRUPTED)
    written = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, **kw: written.append(alert.situation_number) or "Skrevet.",
    )
    _pair_definitions(2)

    varsel.check_and_notify(SNAPSHOT_TWO_DISRUPTED)

    assert written == ["S1"], (
        f"the pair's single write slot went to {written} rather than to the soonest departure"
    )


def _llm_log_fields(call):
    """The `extra={"fields": ...}` bodies a call emitted from `llm_message`, DEBUG included.

    `test_notification_wording._llm_log_fields`' shape, restated here for its own reason: importing
    that suite would run its import-time environment pinning inside this process, and the two files
    pin different things.
    """
    import llm_message

    class _Collect(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(record)

    handler = _Collect()
    logger = llm_message.logger
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        call()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
    return [r.fields for r in handler.records if isinstance(getattr(r, "fields", None), dict)]


def _real_wording_backend(monkeypatch, prose="Toget er innstilt."):
    """Drive the REAL `notification_wording.write_wording` with only the model call stubbed.

    Every other webhook assertion in this suite stubs `write_wording` wholesale (`_capture_writes`),
    which is right for counting calls and useless for the question below: a stub cannot emit the
    record the policy exists to suppress. Here the policy runs for real and only
    `llm_message._BACKENDS` is replaced, which is where the network would be.
    """
    import llm_message

    monkeypatch.setattr(llm_message, "_PROVIDER", "claude")
    monkeypatch.setattr(llm_message, "_ENABLED", True)
    monkeypatch.setattr(llm_message, "_LOG_PROMPTS", True)  # the debugging switch on
    monkeypatch.setattr(llm_message, "_STATE", llm_message._LatchState())
    # The whole dict, not one entry: this suite's `_MonkeyPatch` is a `setattr`/`undo` shim with no
    # `setitem`, and reaching for pytest's would make the file unrunnable as
    # `python test_varsel_api.py`, which is how CI runs it. `_call_backend` reads the module global
    # on every call, so rebinding it is the same thing and it is restored by `undo`.
    monkeypatch.setattr(
        llm_message,
        "_BACKENDS",
        {**llm_message._BACKENDS, "claude": lambda body: json.dumps({"melding": prose})},
    )


def test_a_pair_no_browser_registration_holds_writes_no_prompt_record(monkeypatch):
    """R16, and the one thing the pair-shaped key could have broken silently.

    The wording key names no definition, so "which policy writes for this train?" had to be re-asked
    of the PAIR. Answered wrongly — browser whenever any definition on the corridor wants the train
    — a client-only route's origin, destination and departure time would reach the prompt/reply DEBUG
    record, written under `VARSEL_LLM_LOG_PROMPTS=true`. `notification_wording.WEBHOOK`
    suppresses that record in code and drops `message` from the INFO record.

    Driven through the REAL `write_wording` with only the model call stubbed, because a stubbed
    writer cannot emit the record this is about: the wholesale stub every other webhook test here
    uses would pass with the policy wired to anything at all.
    """
    import notification_wording

    _reset_state()
    _real_wording_backend(monkeypatch)
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    # BOTH, and they are not the same switch. The module function is what the cycle reads to decide
    # whether an event carries model prose; `WEBHOOK.deliver` was bound to the ORIGINAL function at
    # construction, so the policy's own first bound still reads the env-backed flag — and with it
    # off `write_wording` answers with the template and asks no backend at all, which would make the
    # assertions below vacuously true.
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: True)
    monkeypatch.setattr(notification_wording, "_WEBHOOK_DELIVERY_ENABLED", True)
    _use_notification_store(
        monkeypatch,
        [
            {**WEBHOOK_DOC_ROUTED, "begin": "00:00"},
            {**WEBHOOK_DOC_ROUTED, "recipient_id": "sub-0002", "subscription_id": "sub-0002",
             "begin": "01:00"},
        ],
    )

    fields = _llm_log_fields(lambda: varsel.check_and_notify(SNAPSHOT))

    # The leak first, so a wrong discriminator fails on the thing R16 is about rather than on a
    # missing marker three lines later.
    assert not [f for f in fields if f.get("event") == "llm_message_prompt"], (
        "a client-only route's prompt reached the audit record"
    )
    assert not any("message_input" in f for f in fields)
    assert not any("message" in f for f in fields), "the prose must not reach the log either"
    written = [f for f in fields if f.get("event") == "llm_message"]
    assert len(written) == 1, f"two client subscriptions on one pair, one call — got {len(written)}"
    assert written[0].get("caller") == "webhook", written[0]


def test_a_browser_registration_on_the_pair_keeps_the_pollers_own_prompt_record(monkeypatch):
    """The discriminator proven from the other side, which is what stops the fix above being a
    blanket suppression.

    A route a browser registration holds is the poller's own traffic: the prompt record exists with
    no webhook channel at all, `VARSEL_LLM_LOG_PROMPTS` is the flag it exists for, and R16 never
    claimed otherwise. Losing it would take `/varsel` message debugging with it, silently.
    """
    import notification_wording

    _reset_state()
    _real_wording_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    monkeypatch.setattr(notification_wording, "webhook_delivery_enabled", lambda: True)
    _pair_definitions(1, prefix="browser")  # begin 00:00, same pair as the subscription below
    _use_notification_store(monkeypatch, [{**WEBHOOK_DOC_ROUTED, "begin": "05:00"}])

    fields = _llm_log_fields(lambda: varsel.check_and_notify(SNAPSHOT))

    written = [f for f in fields if f.get("event") == "llm_message"]
    assert len(written) == 1, f"one call between the two channels — got {len(written)}"
    assert "caller" not in written[0], "the browser policy marks no caller"
    assert [f for f in fields if f.get("event") == "llm_message_prompt"], (
        "the poller's own debugging record went missing with the client suppression"
    )


def test_every_definition_on_the_pair_records_the_shared_wording(monkeypatch):
    """The integration end of KTD9: one call, and every registration's ROW carries its text.

    `message_llm` is what `/historikk` and `/meldinger` read as "what the model wrote for this
    decision", and the decision is still per definition — so the shared wording has to reach every
    row on the pair, not only the representative's. Keyed per definition it did so by writing the
    text N times; keyed per pair it is written once and read N times, and this is what says the
    read follows the write.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = []
    monkeypatch.setattr(
        varsel,
        "_write_message",
        lambda alert, **kw: written.append(1) or "Ta neste tog fra Oslo S.",
    )
    keys = _pair_definitions(3)

    varsel.check_and_notify(SNAPSHOT)

    assert len(written) == 1, "control: one call for the corridor"
    rows = [r for r in log.rows if r["situation_number"] == "S1"]
    assert len(rows) == len(keys), f"one row per definition, got {len(rows)}"
    assert {r["message_llm"] for r in rows} == {"Ta neste tog fra Oslo S."}, (
        "a definition that did not pay for the wording still records it"
    )
    assert {r["message_source"] for r in rows} == {"llm"}


class _CountingLock:
    """A `_state_lock` stand-in that counts how many times it is TAKEN.

    An RLock's `acquire` cannot be patched (it is a C type), so the counting has to happen in a
    wrapper the module holds in place of the lock. Re-entrant like the real one, because
    `_record_decisions` calls helpers that take it while it holds it.
    """

    def __init__(self, inner):
        self.inner, self.takes = inner, 0

    def __enter__(self):
        self.takes += 1
        return self.inner.__enter__()

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)

    def acquire(self, *a, **kw):
        self.takes += 1
        return self.inner.acquire(*a, **kw)

    def release(self):
        return self.inner.release()


def test_recording_a_cycles_decisions_takes_the_state_lock_a_constant_number_of_times(monkeypatch):
    """U4's own rule, which KTD9's pair-keyed lookup is the obvious way to break.

    `_record_decisions` snapshots `_messages` and `_message_meta` under ONE take deliberately —
    "tens of thousands of lock acquisitions on the poller thread, each of which the request path can
    be waiting behind". The wording key is derived from `_alternatives`, so deriving it inside the
    alert loop puts the lock back one take per subject, at the grain that scales with the pilot. The
    snapshot travels into `_message_key` instead.
    """
    _reset_state()
    log = _use_decision_log(monkeypatch)
    _log_every_cycle(monkeypatch)
    _register(DEVICE)
    jid, journey = next(iter(varsel._journeys.items()))
    key = varsel.journey_key(journey)
    alerts = [
        _alert(f"S{i}", DEP + timedelta(minutes=i), jkey=f"t{i}", p_impact=0.90)
        for i in range(50)
    ]

    counting = _CountingLock(varsel._state_lock)
    monkeypatch.setattr(varsel, "_state_lock", counting)
    varsel._record_decisions(
        varsel._recipient_view({key: journey}, [(jid, journey)]),
        {key: alerts},
        set(),
        {},
        push_on=True,
    )

    assert len(log.rows) == 50, "control: every subject was recorded"
    assert counting.takes <= 5, (
        f"the lock was taken {counting.takes} times for 50 subjects; it is O(1) by design and "
        "this is O(subjects)"
    )


# ---- `Journey.today`, the «I dag» strip (plan 2026-09-22-001, U3) --------------------------------


def _spine_at_noon(jkey="strip1"):
    """A spine with one Vy train A -> B at 12:00 Oslo TODAY. Noon rather than "now + 1 h": the
    whole-day window keeps its past half, so noon is inside it at any wall-clock instant, where a
    now-relative fixture crosses midnight at 23:00 and the test flakes (the 2026-09-13 `DEP` lesson)."""
    import journey_status

    noon = datetime.combine(datetime.now(_OSLO).date(), time(12, 0), tzinfo=_OSLO).astimezone(UTC)
    common = {"operator": "VYG", "jkey": jkey, "line": "VYG:Line:L1", "dep_delay_min": None,
              "arr_delay_min": None, "call_cancelled": False, "call_source": "estimated"}
    rows = [
        journey_status.PlannedCall(stop_place="A", stop_order=1, aimed_dep=noon, aimed_arr=None, **common),
        journey_status.PlannedCall(stop_place="B", stop_order=5, aimed_dep=None,
                                   aimed_arr=noon + timedelta(minutes=40), **common),
    ]
    return journey_status.CallTable(rows, datetime.now(UTC))


def test_the_journey_list_carries_today_when_the_timetable_is_loaded():
    import journey_status

    _reset_state()
    journey_status.reset_state()
    _register(DEVICE)
    try:
        journey_status.set_spine(_spine_at_noon())
        (journey,) = client.get("/varsel-api/journeys", params={"device_id": DEVICE}).json()["journeys"]
    finally:
        journey_status.reset_state()
    today = journey["today"]
    assert [t["jkey"] for t in today["trains"]] == ["strip1"]
    assert today["operators"] == ["VYG", "SJN"] and today["now"]


def test_without_a_timetable_today_is_null_and_the_card_is_otherwise_unchanged():
    import journey_status

    _reset_state()
    journey_status.reset_state()
    _register(DEVICE)
    without = client.get("/varsel-api/journeys", params={"device_id": DEVICE}).json()
    try:
        journey_status.set_spine(_spine_at_noon())
        with_strip = client.get("/varsel-api/journeys", params={"device_id": DEVICE}).json()
    finally:
        journey_status.reset_state()
    assert without["journeys"][0]["today"] is None
    strip = with_strip["journeys"][0].pop("today")
    assert strip is not None
    without["journeys"][0].pop("today")
    for listing in (with_strip, without):  # the matcher's own wall clock, not the strip's doing
        for alert in listing["journeys"][0]["alerts"]:
            alert.pop("decided_at")
    assert with_strip == without, "the strip adds one field and changes nothing else"


def test_a_raise_while_grading_nulls_that_journeys_today_only(monkeypatch):
    import journey_status

    _reset_state()
    journey_status.reset_state()
    _register(DEVICE)
    _register(DEVICE, begin="06:00", end="09:00")
    real = journey_status.status_for

    def flaky(definition, now):
        if definition["begin"] == "06:00":
            raise KeyError("boom")
        return real(definition, now)

    monkeypatch.setattr(journey_status, "status_for", flaky)
    logging.getLogger("varsel").disabled = True
    try:
        journey_status.set_spine(_spine_at_noon())
        r = client.get("/varsel-api/journeys", params={"device_id": DEVICE})
    finally:
        logging.getLogger("varsel").disabled = False
        journey_status.reset_state()
    assert r.status_code == 200
    by_begin = {j["begin"]: j for j in r.json()["journeys"]}
    assert by_begin["06:00"]["today"] is None
    assert by_begin["00:00"]["today"] is not None and by_begin["06:00"]["alerts"] is not None


# ---- Trains taken out of the plan (plan 2026-09-23-001, U2) -------------------------------------
# The relay's shape (predict_calls.sql's et_only rows under KIX:PlanRemoved:): a certainty on the
# side that exists, no model figures, no situation behind it.
REMOVED = "KIX:PlanRemoved:RemovedJourney:2105_2026-09-23"


def _removed_train(dep=DEP - timedelta(minutes=20), jkey="RemovedJourney:2105_2026-09-23"):
    situation = f"KIX:PlanRemoved:{jkey}"
    return [
        FakeCall(jkey, "A", 1, dep, situation_number=situation, summary="Tatt ut av dagens rutetabell",
                 et_declared_cancelled=True, p_cancel=1.0, p_impact_dep=1.0, p_dep_ge10=None,
                 dep_delay_typ_min=None, dep_delay_p90_min=None, dep_delay_p50_stack_min=None,
                 dep_delay_p90_stack_min=None, call_source="removed", has_situation=False),
        FakeCall(jkey, "B", 5, None, situation_number=situation, summary="Tatt ut av dagens rutetabell",
                 aimed_arr=dep + timedelta(minutes=40), et_declared_cancelled=True, p_cancel=1.0,
                 p_impact_dep=None, p_impact=1.0, call_source="removed", has_situation=False),
    ]


def test_a_train_taken_out_of_the_plan_is_logged_but_never_pushed_worded_or_on_the_card(monkeypatch):
    """R4/R6/KTD6: the decision log sees a removed train like any declared cancellation, while no
    per-train push, no wording and no card box is spent on it -- the morning digest (U4) is the push
    and the «I dag» strip is the display.
    Departing FIRST, so a soonest-first cap or queue that forgot the exclusion would pick it."""
    _reset_state()
    snapshot = {REMOVED: _removed_train(), "S1": _cancelled_notice("S1")}
    _use_snapshot(snapshot)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    written = _capture_writes(monkeypatch)
    log = _use_decision_log(monkeypatch)
    jid = _register(DEVICE)

    varsel.check_and_notify(snapshot)
    varsel.check_and_notify(snapshot)

    assert [p["title"] for p in sent] == [_expected_title("er innstilt")], "the ET cancellation only"
    assert all(situation != REMOVED for _key, situation in written), written
    rows = [r for r in log.rows if r["situation_number"] == REMOVED]
    assert rows and not any(r["pushed"] for r in rows), "recorded, never pushed"
    with varsel._state_lock:
        assert f"{jid}|{REMOVED}" not in varsel._notified
    listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    shown = {a["situation_number"] for a in listed[0]["alerts"]}
    assert shown == {"S1"}, "the strip shows a removed train, the card does not"
    _use_snapshot(SNAPSHOT)


def test_a_journey_whose_only_alert_is_a_removed_train_writes_nothing(monkeypatch):
    """KTD6: the write queue's card fallback (the worst train when no push is pending) must skip a
    removed train like `_pending_pushes` does -- alone on a journey, it IS the worst train."""
    _reset_state()
    snapshot = {REMOVED: _removed_train()}
    _use_snapshot(snapshot)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    written = _capture_writes(monkeypatch)
    _register(DEVICE)
    varsel.check_and_notify(snapshot)
    assert sent == [] and written == [], (sent, written)
    listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
    assert listed[0]["alerts"] == [] and listed[0]["warning"] is None, listed[0]
    _use_snapshot(SNAPSHOT)


def test_a_train_taken_out_of_the_plan_leaves_the_daily_cap_to_the_real_alerts(monkeypatch):
    """Six removed trains ahead of one real forecast: the forecast is still pushed, because the
    removed ones never reach the cap's soonest-first queue."""
    _reset_state()
    snapshot = {"S1": SNAPSHOT["S1"]}
    for i in range(6):
        jkey = f"RemovedJourney:{2100 + i}_2026-09-23"
        snapshot[f"KIX:PlanRemoved:{jkey}"] = _removed_train(DEP - timedelta(minutes=60 - i), jkey)
    _use_snapshot(snapshot)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE)
    varsel.check_and_notify(snapshot)
    assert [p["title"] for p in sent] == [_expected_title()]
    _use_snapshot(SNAPSHOT)


def test_a_train_taken_out_of_the_plan_is_never_a_webhook_subject(monkeypatch):
    """R5: no event about a removed train in v1, while the ET cancellation beside it is one."""
    _reset_state()
    monkeypatch.setattr(varsel, "push_enabled", lambda: False)
    written = _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    snapshot = {REMOVED: _removed_train(), "S1": _cancelled_notice("S1")}
    _use_snapshot(snapshot)
    outcome = varsel.check_and_notify(snapshot)
    assert [s.situations for s in _subjects(outcome)] == [("S1",)]
    assert all(situation != REMOVED for _key, situation in written), "nor worded for the client"

    _use_snapshot(SNAPSHOT)


# ---- The morning digest (plan 2026-09-23-001, U4) ----------------------------------------------
# Every cycle here runs at a FIXED instant today (`now=`), so no fixture crosses midnight.
_WEEKDAYS = ("mandager", "tirsdager", "onsdager", "torsdager", "fredager", "lørdager", "søndager")


def _at(h: int, m: int = 0) -> datetime:
    return datetime.combine(datetime.now(_OSLO).date(), time(h, m), tzinfo=_OSLO).astimezone(UTC)


def _removed_jkey(i: int) -> str:
    return f"RemovedJourney:{2100 + i}_{datetime.now(_OSLO).date().isoformat()}"


def _removed_spine(*deps: tuple[int, int], bus: tuple[int, ...] = ()):
    """The strip's spine with one removed Vy train A -> B per `(h, m)`, the i-th under
    `_removed_jkey(i)`, and a replacement bus behind the ones listed in `bus`."""
    import journey_status

    rows = []
    for i, (h, m) in enumerate(deps):
        common = {"operator": "VYG", "jkey": _removed_jkey(i), "line": "VYG:Line:L1",
                  "dep_delay_min": None, "arr_delay_min": None, "call_cancelled": True,
                  "call_source": "removed", "bus_for_train": i in bus}
        rows += [
            journey_status.PlannedCall(stop_place="A", stop_order=1, aimed_dep=_at(h, m),
                                       aimed_arr=None, **common),
            journey_status.PlannedCall(stop_place="B", stop_order=5, aimed_dep=None,
                                       aimed_arr=_at(h, m) + timedelta(minutes=40), **common),
        ]
    return journey_status.CallTable(rows, _at(3, 10))


@contextmanager
def _spine(table, snapshot=None):
    """The spine for the body, and the matcher's snapshot (empty unless given: the suite's default
    one carries a real forecast, which would be pushed beside the digest)."""
    import journey_status

    journey_status.reset_state()
    journey_status.set_spine(table)
    _use_snapshot(snapshot or {})
    try:
        yield
    finally:
        journey_status.reset_state()
        _use_snapshot(SNAPSHOT)


def _real_train(i: int, dep: datetime) -> list:
    """An ordinary alert-worthy forecast about train t<i> under situation S<i>."""
    return [
        FakeCall(f"t{i}", "A", 1, dep, situation_number=f"S{i}", p_cancel=0.82, p_impact_dep=0.9),
        FakeCall(f"t{i}", "B", 5, None, situation_number=f"S{i}", aimed_arr=dep + timedelta(minutes=40)),
    ]


def _digests(sent):
    return [p for p in sent if "plan-removed" in (p.get("tag") or "")]


def test_the_digest_gate_opens_at_five_oslo_time():
    assert not varsel._digest_due(_at(4, 59))
    assert varsel._digest_due(_at(5, 0)) and varsel._digest_due(_at(23, 30))


def test_three_removed_trains_are_one_push_at_five_that_spends_one_slot(monkeypatch):
    """R7/R8: nothing at 04:59, one push at 05:00 naming all three, nothing on the next cycle. The
    snapshot is EMPTY, so no removed train is inside the prediction cache: the second cycle is also
    the blob prune's test (its `live` set is the cache's)."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    jid = _register(DEVICE)
    with _spine(_removed_spine((7, 10), (7, 40), (8, 11))):
        varsel.check_and_notify({}, now=_at(4, 59))
        assert sent == [], "not before 05:00"
        varsel.check_and_notify({}, now=_at(5, 0))
        varsel.check_and_notify({}, now=_at(5, 5))
    (push,) = sent
    assert push["title"] == "3 tog er tatt ut av rutetabellen i dag"
    route, _, text = push["body"].partition("\n")
    assert route == "Oslo S → Lillehammer"
    weekday = _WEEKDAYS[_at(5, 0).astimezone(_OSLO).weekday()]
    assert text == (
        f"L1 07:10, L1 07:40 og L1 08:11 går ikke i dag. De går vanligvis på {weekday}, men finnes "
        "ikke i dagens rutetabell."
    )
    today = datetime.now(_OSLO).date().isoformat()
    assert push["tag"] == f"{jid}|plan-removed|{today}"
    assert push["url"] == f"/varsel/?journey={jid}"
    ledger = varsel._registrations.push_ledger(jid)
    assert ledger.sent_today == 1, "one slot of the cap"
    assert {f"KIX:PlanRemoved:{_removed_jkey(i)}" for i in range(3)} <= ledger.notified


def test_the_digest_carries_the_environment_and_names_the_bus(monkeypatch):
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE)
    with _spine(_removed_spine((7, 10), (7, 40), bus=(1,))), _deployed_as("ent-smartavvik-dev"):
        varsel.check_and_notify({}, now=_at(6, 0))
    (push,) = sent
    assert push["title"] == "[dev] 2 tog er tatt ut av rutetabellen i dag"
    assert "[dev]" not in push["body"]
    assert push["body"].endswith("Vy har satt opp buss for L1 07:40."), push["body"]


def test_a_departed_removed_train_is_not_named(monkeypatch):
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE)
    with _spine(_removed_spine((5, 30), (7, 10))):
        varsel.check_and_notify({}, now=_at(6, 0))
    (push,) = sent
    assert push["title"] == "1 tog er tatt ut av rutetabellen i dag"
    assert "05:30" not in push["body"] and "L1 07:10 går ikke i dag. Toget går" in push["body"]


def test_a_failed_digest_is_reoffered_whole_and_a_grown_set_replaces_it_for_free(monkeypatch):
    """R8: a failed send marks nothing, so the next cycle offers the same set. A train Vy removes
    later sends a NEW digest naming every train still to come, under the same tag and outside the
    cap: it replaces the first on the lock screen."""
    _reset_state()
    results = iter(["error", "sent", "sent"])
    sent = []
    monkeypatch.setattr(
        varsel, "_send_push", lambda sub, payload: sent.append(payload) or next(results)
    )
    jid = _register(DEVICE)
    with _spine(_removed_spine((7, 10), (7, 40))):
        varsel.check_and_notify({}, now=_at(5, 0))
        varsel.check_and_notify({}, now=_at(5, 5))
    with _spine(_removed_spine((7, 10), (7, 40), (8, 11))):
        varsel.check_and_notify({}, now=_at(6, 0))
        varsel.check_and_notify({}, now=_at(6, 5))
    assert [p["title"].split(" ")[0] for p in sent] == ["2", "2", "3"], [p["title"] for p in sent]
    assert len({p["tag"] for p in sent}) == 1, "one notification on the lock screen"
    assert varsel._registrations.push_ledger(jid).sent_today == 1, "the replacement is free"


def test_each_registration_gets_its_own_digest(monkeypatch):
    """A registration created after the first digest went out is told too, and the first is not
    told again."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    first = _register(DEVICE)
    with _spine(_removed_spine((7, 10))):
        varsel.check_and_notify({}, now=_at(5, 0))
        second = _register("dev-later-0001")
        varsel.check_and_notify({}, now=_at(5, 5))
    assert [p["url"].rsplit("=", 1)[-1] for p in sent] == [first, second]


def test_the_digest_takes_its_slot_first_and_the_fourth_real_alert_is_capped(monkeypatch):
    """The acceptance example's second half: the digest leaves three of the day's four for the
    real forecasts, soonest first."""
    _reset_state()
    snapshot = {}
    for i in range(4):
        snapshot.update({f"S{i}": _real_train(i, _at(7, 10 * i))})
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _capture_writes(monkeypatch)
    _register(DEVICE)
    with _spine(_removed_spine((8, 30)), snapshot):
        varsel.check_and_notify(snapshot, now=_at(6, 0))
    assert len(_digests(sent)) == 1 and sent[0] is _digests(sent)[0], "the digest goes first"
    assert [p["title"] for p in sent[1:]] == [
        f"Tog R10 07:{m:02d} kan bli innstilt" for m in (0, 10, 20)
    ], "the 07:30 forecast is capped"


def test_the_digest_against_the_store_marks_every_train_and_replaces_itself_for_free(monkeypatch):
    """dev's and prd's backend: the marks land on the journey DOCUMENT in one write, the next cycle
    sees them through the mirror, and a grown set finds the tag there and is not charged."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list[dict] = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    jid = _register_journey(DEVICE)
    _seed_cycle_mirror(fake)
    with _spine(_removed_spine((7, 10), (7, 40))):
        varsel.check_and_notify({}, now=_at(5, 0))
        varsel.check_and_notify({}, now=_at(5, 5))
    stored = fake.doc(varsel_state.notification_store.SUBSCRIPTIONS, jid)
    assert {f"KIX:PlanRemoved:{_removed_jkey(i)}" for i in range(2)} <= set(stored["notified"])
    with _spine(_removed_spine((7, 10), (7, 40), (8, 11))):
        varsel.check_and_notify({}, now=_at(6, 0))
    assert [p["title"].split(" ")[0] for p in sent] == ["2", "3"]
    stored = fake.doc(varsel_state.notification_store.SUBSCRIPTIONS, jid)
    assert sum(stored["daily_pushes"].values()) == 1, stored["daily_pushes"]


def test_the_digest_marks_its_trains_pushed_in_the_decision_log_with_its_own_text(monkeypatch):
    """R8: a covered train already in the prediction cache records `pushed` with the digest's text
    -- the /historikk card quotes the first pushed row, and the per-train template is text nobody
    received. The one beyond the cache has no row this cycle (KTD5)."""
    _reset_state()
    in_cache = f"KIX:PlanRemoved:{_removed_jkey(0)}"
    snapshot = {in_cache: _removed_train(dep=_at(7, 10), jkey=_removed_jkey(0))}
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    log = _use_decision_log(monkeypatch)
    _register(DEVICE)
    with _spine(_removed_spine((7, 10), (19, 40)), snapshot):
        varsel.check_and_notify(snapshot, now=_at(6, 0))
    (push,) = sent
    (row,) = [r for r in log.rows if r["situation_number"] == in_cache]
    assert row["pushed"] is True
    assert row["message"] == _wording(push)
    assert row["message_source"] == "deterministic"


def test_a_short_morning_digest_is_still_replaced_for_free_once_its_trains_have_left(monkeypatch):
    """The blob prunes a push tag 90 min after the departure it was recorded under. A 05:00 digest
    about the 05:30 and 05:40 is recorded under the day's end, not the 05:40, so at 08:00 a grown
    set still finds the tag and replaces it rather than spending a second slot of the four."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    jid = _register(DEVICE)
    with _spine(_removed_spine((5, 30), (5, 40))):
        varsel.check_and_notify({}, now=_at(5, 0))
    with _spine(_removed_spine((5, 30), (5, 40), (9, 0))):
        varsel.check_and_notify({}, now=_at(8, 0))
    digests = _digests(sent)
    assert [p["title"].split(" ")[0] for p in digests] == ["2", "1"], [p["title"] for p in digests]
    assert len({p["tag"] for p in digests}) == 1, "one notification on the lock screen"
    assert varsel._registrations.push_ledger(jid).sent_today == 1, "the replacement is free"


def test_a_spine_that_is_briefly_unloaded_or_empty_does_not_resend_the_digest(monkeypatch):
    """The blob's prune keeps today's digest marks without asking the spine: an unloaded spine, or
    a refused build that rebuilds the removed-trains table empty for an hour, lists no removed
    train, and a prune that trusted it would sweep the marks and re-send the same digest the moment
    the trains came back."""
    import journey_status

    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE)
    table = _removed_spine((7, 10))
    with _spine(table):
        varsel.check_and_notify({}, now=_at(5, 0))
        journey_status.reset_state()
        varsel.check_and_notify({}, now=_at(5, 5))
        journey_status.set_spine(journey_status.CallTable([], _at(5, 6)))
        varsel.check_and_notify({}, now=_at(5, 7))
        journey_status.set_spine(table)
        varsel.check_and_notify({}, now=_at(5, 10))
    assert len(_digests(sent)) == 1, [p["title"] for p in sent]


def test_one_definitions_failed_removed_trains_read_costs_only_its_own_digest(monkeypatch):
    """The digest scan's guard: a definition whose removed-trains read raises loses its own digest,
    and the other definition's digest and the cycle both go ahead."""
    _reset_state()
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _register(DEVICE, begin="05:00", end="09:00")
    evening = _register("dev-evening-0001", begin="09:00", end="23:59")
    real = varsel._removed_trains

    def flaky(journey, now):
        if journey["begin"] == "05:00":
            raise KeyError("boom")
        return real(journey, now)

    monkeypatch.setattr(varsel, "_removed_trains", flaky)
    logging.getLogger("varsel").disabled = True
    try:
        with _spine(_removed_spine((7, 10), (19, 40))):
            varsel.check_and_notify({}, now=_at(6, 0))
    finally:
        logging.getLogger("varsel").disabled = False
    (push,) = _digests(sent)
    assert push["url"].endswith(f"journey={evening}"), push["url"]
    assert "L1 19:40 går ikke i dag" in push["body"] and "07:10" not in push["body"]


# ---- The card caches on every pod (translation store U7) ---------------------------------------


class _CardStore:
    """`notification_store`'s card half in memory: one document per (kind, key), each write
    stamped by a server clock, the seed returning every document and the sync those past `since`."""

    CardEntry = varsel_state.notification_store.CardEntry

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], tuple[object, datetime]] = {}
        self.clock = datetime(2026, 10, 24, 8, 0, tzinfo=UTC)
        self.writes: list[list] = []
        self.fail = False

    def write_card_entries(self, entries):
        if self.fail:
            raise RuntimeError("firestore down")
        self.writes.append(list(entries))
        for entry in entries:
            self.clock += timedelta(seconds=1)
            self.docs[(entry.kind, entry.key)] = (entry, self.clock)

    def _read(self, since):
        rows = [(e, t) for e, t in self.docs.values() if since is None or t > since]
        return [e for e, _ in rows], max((t for _, t in rows), default=since)

    def seed_card_entries(self, *, beat=None):
        return self._read(None)

    def sync_card_entries(self, *, since, beat=None):
        return self._read(since)

    def live(self):
        return {key: entry.value for key, (entry, _) in self.docs.items() if entry.value is not None}


_CARD_STATE = ("_messages", "_message_meta", "_alternatives", "_card_baseline")


@contextmanager
def _pod(state: dict):
    """Run as another pod: its own card caches, baseline and watermark, the same registrations and
    store. Swaps the module globals the card code reads by name, and restores them after."""
    saved = {name: getattr(varsel, name) for name in _CARD_STATE}
    saved_watermark = varsel._card_watermark
    for name in _CARD_STATE:
        setattr(varsel, name, state.setdefault(name, {}))
    varsel._card_watermark = state.get("watermark")
    try:
        yield
    finally:
        state["watermark"] = varsel._card_watermark
        for name, value in saved.items():
            setattr(varsel, name, value)
        varsel._card_watermark = saved_watermark


def _card() -> dict:
    """The listed alert less `decided_at`, which is the request's own clock."""
    return {k: v for k, v in _listed_alert().items() if k != "decided_at"}


def _card_caches() -> tuple[dict, dict, dict]:
    with varsel._state_lock:
        return dict(varsel._messages), copy.deepcopy(varsel._message_meta), dict(varsel._alternatives)


def test_a_card_cache_key_round_trips_to_the_same_tuple():
    """A follower looks entries up with keys it derives itself, so the stored key must come back as
    the identical, equally hashed tuple -- the wording key's nested alternative identity included,
    with its two minute-rounded aware datetimes."""
    from types import SimpleNamespace

    alert = SimpleNamespace(
        situation_number="S1", departure_time=DEP, cancelled=False, destination_cancelled=True,
        impact=SimpleNamespace(refreshed_at=DEP - timedelta(hours=1)),
    )
    pair = ("NSR:StopPlace:1", "NSR:StopPlace:2")
    wording = varsel.notification_wording.wording_key(pair, alert, _some_alternative(), tomorrow=True)
    subject = varsel._subject_key(pair, alert)
    for kind, key in ((varsel._CARD_MESSAGE, wording), (varsel._CARD_ALTERNATIVE, subject)):
        rebuilt = varsel._card_key(kind, varsel._card_key_json(key))
        assert rebuilt == key and hash(rebuilt) == hash(key), (rebuilt, key)
    assert wording[6] is not None and isinstance(wording[6][0], datetime)
    # A departure with a change carries its reason in the key (multi-leg U7): ten elements, which a
    # follower must read back too, or every trip wording is skipped on every pod but the leader's.
    alert.trip = SimpleNamespace(problem=SimpleNamespace(kind="missed_connection", index=0))
    trip_key = varsel.notification_wording.wording_key(pair, alert, _some_alternative(), tomorrow=True)
    assert len(trip_key) == len(wording) + 1
    rebuilt = varsel._card_key(varsel._CARD_MESSAGE, varsel._card_key_json(trip_key))
    assert rebuilt == trip_key and hash(rebuilt) == hash(trip_key), (rebuilt, trip_key)


def test_an_alternative_round_trips_through_its_stored_json():
    """Nothing persisted an `AlternativeJourney` before U7; a field that does not survive JSON would
    reach the follower's card changed, or fail to parse and never reach it."""
    alt = alternatives.AlternativeJourney(
        departure_time=DEP, arrival_time=DEP + timedelta(minutes=30), duration_min=30,
        minutes_saved=-4, arrives_before_original=False, at_risk=True, minutes_after_original=4,
        legs=[alternatives.AlternativeLeg(mode="rail", line="VYG:Line:R11", public_code="R11",
                                          from_name="Oslo S", to_name="Asker", destination="Skien",
                                          start_time=DEP, end_time=DEP + timedelta(minutes=30))],
    )
    stored = varsel._card_alternative_value(alt)
    assert alternatives.AlternativeJourney.model_validate(json.loads(stored)) == alt
    assert varsel._card_alternative_value(
        alternatives.AlternativeJourney.model_validate(json.loads(stored))
    ) == stored, "a re-serialized copy must equal the stored one, or a new leader rewrites it"


def test_a_follower_fed_from_the_store_holds_and_renders_the_leaders_card_caches(monkeypatch):
    """R8, and the differential half of the diff-based write: whatever the pass did to the three
    caches, a pod that only follows the store ends up holding exactly the leader's entries -- and
    its card shows the leader's wording and alternative. A follower that has applied them, or a new
    leader that has, writes nothing back."""
    _reset_state()
    store = _CardStore()
    varsel.configure_card_store(store)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _numbered_messages(monkeypatch)
    outcome = _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)

    leader, follower = {}, {}
    with _pod(leader):
        varsel.check_and_notify(SNAPSHOT)
        varsel.flush_card_writes()
        # A second pass reuses the wording, which records its meta (`ok_cached`) in place.
        varsel.check_and_notify(SNAPSHOT)
        varsel.flush_card_writes()
        leader_card = _card()
        leader_caches = _card_caches()
    assert leader_card["message"] == "Melding 1." and leader_card["alternative_journey"] is not None
    assert all(leader_caches), "the passes should have filled all three caches"
    assert len(store.writes) == 2, "the in-place meta change is a change"

    with _pod(follower):
        assert _listed_alert()["message"] is None, "before following, the follower has nothing"
        varsel.follow_card_caches()
        assert _card_caches() == leader_caches
        assert _card() == leader_card
        writes = len(store.writes)
        varsel.flush_card_writes()
        assert len(store.writes) == writes, "applied entries are the baseline, not changes"

    # The alternative moves: the pass forgets the old wording and writes a new one.
    outcome["value"] = (_some_alternative(minutes_out=9), False, _ALT_SUBJECT)
    with _pod(leader):
        varsel.check_and_notify(SNAPSHOT)
        varsel.flush_card_writes()
        leader_card = _card()
        leader_caches = _card_caches()
    assert leader_card["message"] == "Melding 2."
    with _pod(follower):
        varsel.follow_card_caches()
        assert _card_caches() == leader_caches, "the superseded wording went as a tombstone"
        assert _card() == leader_card


def test_what_the_leader_drops_reaches_the_follower_as_a_tombstone(monkeypatch):
    """R9: a wording or alternative the leader drops -- here the situation easing below the gate, so
    `_reconcile_caches` pops both -- is written as a tombstone and popped on the follower. A deleted
    document would match no sync query, and the follower would keep advising it."""
    _reset_state()
    store = _CardStore()
    varsel.configure_card_store(store)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _numbered_messages(monkeypatch)
    _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)
    leader, follower = {}, {}
    with _pod(leader):
        varsel.check_and_notify(SNAPSHOT)
        varsel.flush_card_writes()
    with _pod(follower):
        varsel.follow_card_caches()
        assert varsel._messages and varsel._alternatives

    _use_snapshot(SNAPSHOT_EASED)
    with _pod(leader):
        varsel.check_and_notify(SNAPSHOT_EASED)
        varsel.flush_card_writes()
        assert not varsel._messages and not varsel._alternatives
    assert any(entry.value is None for entry in store.writes[-1]), "the drop is written as tombstones"
    assert not any(kind == varsel._CARD_ALTERNATIVE for kind, _ in store.live())
    with _pod(follower):
        varsel.follow_card_caches()
        assert not varsel._messages and not varsel._alternatives


def test_a_new_leader_starts_from_the_stored_caches_and_its_first_pass_drops_what_is_stale(monkeypatch):
    """R10: a pod taking the lease seeds the last leader's wording and alternative, so its card
    shows them before its first cycle; that cycle's reconcile then drops the alternative the
    selection has since decided against, as it would its own, and writes the tombstone."""
    _reset_state()
    store = _CardStore()
    varsel.configure_card_store(store)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _numbered_messages(monkeypatch)
    outcome = _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)
    with _pod({}):
        varsel.check_and_notify(SNAPSHOT)
        varsel.flush_card_writes()
        old_card = _card()

    successor = {}
    with _pod(successor):
        varsel.follow_card_caches()
        assert _card() == old_card, "the new leader serves the stored card before its first cycle"
        outcome["value"] = (None, True, None)  # "stay on your own train": a verdict, not silence
        varsel.check_and_notify(SNAPSHOT)
        assert not varsel._alternatives
        varsel.flush_card_writes()
    assert not any(kind == varsel._CARD_ALTERNATIVE for kind, _ in store.live())


def test_a_store_that_fails_costs_nothing_and_the_next_flush_writes_what_it_missed(monkeypatch):
    """KTD11 and R5: a failed write never reaches the pass, its pushes or its decision rows, and it
    is not dropped: the entries are marked unknown, so the next flush writes them -- including a
    tombstone for one the pass dropped in between, which a baseline left as it was would forget."""
    _reset_state()
    store = _CardStore()
    varsel.configure_card_store(store)
    sent = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _numbered_messages(monkeypatch)
    _selection_outcome(monkeypatch, (_some_alternative(), False, _ALT_SUBJECT))
    _register(DEVICE)
    logging.getLogger("varsel").disabled = True
    try:
        store.fail = True
        varsel.check_and_notify(SNAPSHOT)
        varsel.flush_card_writes()
        assert sent and store.docs == {}
        assert set(varsel._card_baseline.values()) == {varsel._CARD_UNKNOWN}

        store.fail = False
        with varsel._state_lock:
            varsel._alternatives.clear()
        varsel.flush_card_writes()
    finally:
        logging.getLogger("varsel").disabled = False
    assert any(kind == varsel._CARD_MESSAGE for kind, _ in store.live())
    tombstoned = [entry for entry in store.writes[-1] if entry.value is None]
    assert [entry.kind for entry in tombstoned] == [varsel._CARD_ALTERNATIVE], tombstoned


def test_a_flush_that_cannot_serialize_returns_rather_than_raising():
    """The card cache phase has no try of its own in `main._rebuild_all`, so anything that raises
    while building the writes -- not only the store call -- must stay inside the flush, or the
    webhook, servability and export phases after it would be skipped for the cycle."""
    _reset_state()
    store = _CardStore()
    varsel.configure_card_store(store)
    with varsel._state_lock:
        varsel._alternatives[(("A", "B"), "S1", "")] = object()  # will not dump
    logging.getLogger("varsel").disabled = True
    try:
        varsel.flush_card_writes()
    finally:
        logging.getLogger("varsel").disabled = False
    assert store.writes == [] and varsel._card_baseline == {}


def test_following_a_store_that_raises_leaves_the_caches_as_they_were():
    """R5: a follower tick, the lifespan and an acquisition call this, and none of them may fail on
    a store that cannot be read -- the pod serves what it already holds."""
    _reset_state()

    class _Raising:
        def seed_card_entries(self, *, beat=None):
            raise RuntimeError("firestore down")

    varsel.configure_card_store(_Raising())
    with varsel._state_lock:
        varsel._messages[("k",)] = "kept"
    logging.getLogger("varsel").disabled = True
    try:
        varsel.follow_card_caches()
    finally:
        logging.getLogger("varsel").disabled = False
    assert varsel._messages == {("k",): "kept"} and varsel._card_watermark is None


def test_a_stored_entry_that_does_not_parse_is_skipped_not_applied():
    """A key whose shape no longer matches `wording_key` (an older or newer leader) would be stored
    under a tuple nothing derives; it is skipped and the rest of the page applies."""
    _reset_state()
    CardEntry = _CardStore.CardEntry
    good = varsel._card_key_json((("A", "B"), "S1", ""))
    logging.getLogger("varsel").disabled = True
    try:
        applied = varsel.apply_card_entries([
            CardEntry(varsel._CARD_MESSAGE, '["too", "short"]', '{"text": "x", "meta": null}'),
            CardEntry(varsel._CARD_ALTERNATIVE, good, varsel._card_alternative_value(_some_alternative())),
        ])
    finally:
        logging.getLogger("varsel").disabled = False
    assert applied == 1 and not varsel._messages
    assert varsel._alternatives == {(("A", "B"), "S1", ""): _some_alternative()}


# ---- Multi-leg U5: a departure with a change through the pass ----------------------------------
# test_varsel pins the merge; these pin what the PASS does with a trip subject: one match and one
# wording for both channels, the daily cap, the standing alert across a leader change, the
# lifecycle (catchable until the first leg departs, the phase), the removed-train guards, the
# decision row, isolation, and the servability texts. The real judge, over this suite's snapshot.

import threading

import notification_events
import notification_store
import notification_wording
import trips
from test_varsel import _change, _change_calls, _plan_leg, _trips_on

TRIP_DEP = DEP + timedelta(minutes=17)
TRIP_KEY = "A|B|00:00|23:59|0,1,2,3,4,5,6"


def _trip_plans(plan):
    return {("A", "B", TRIP_DEP.date()): plan}


def _trip_mark(recipient_id="sub-0001", dep=TRIP_DEP):
    """The webhook `alert_id` of the trip's first-leg boarding call, as the plan pins it (KTD5)."""
    return notification_events.alert_id_for(
        recipient_id, operator="VYG", line="VYG:Line:R12", journey_ref="t17", stop_place="A",
        stop_order=1, departure_time=dep,
    )


def _direct_after(minutes_after=3, arrives_after=43):
    """A direct departure the plan holds, leaving after the trip and arriving before it: KTD20 then
    admits the trip only while this one is cancelled or out of the plan."""
    return trips.DirectDeparture(
        operator="VYG", refs=(("VYG", "d1"),), board_stop_place="A",
        aimed_departure=TRIP_DEP + timedelta(minutes=minutes_after),
        aimed_arrival=TRIP_DEP + timedelta(minutes=arrives_after),
    )


def _d1(cancelled):
    dep = TRIP_DEP + timedelta(minutes=3)
    return [
        FakeCall("d1", "A", 1, dep, situation_number="S5", et_declared_cancelled=cancelled,
                 p_cancel=1.0 if cancelled else 0.05, p_impact_dep=1.0 if cancelled else 0.05),
        FakeCall("d1", "B", 5, None, situation_number="S5", aimed_arr=dep + timedelta(minutes=40)),
    ]


def _spy_matches(monkeypatch):
    seen: list[list] = []
    real = varsel.match_journey

    def spying(journey, *a, **kw):
        alerts = real(journey, *a, **kw)
        seen.append(alerts)
        return alerts

    monkeypatch.setattr(varsel, "match_journey", spying)
    return seen


def _trip_of(alerts):
    return next((a for a in alerts if a.trip is not None), None)


def test_a_trip_subject_costs_one_match_and_one_wording_between_both_channels(monkeypatch):
    """AE1 for a departure with a change: a browser and a webhook recipient on one definition get
    one match and one wording between them, by call count, and the provider is still called once
    per window -- the plan rides on one of those calls, it buys none of its own."""
    _reset_state()
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    written = _capture_writes(monkeypatch)
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    snapshot = {"S9": _change_calls(TRIP_DEP)}
    _use_snapshot(snapshot)
    _register(DEVICE)
    matches: list = []
    real_match = varsel.match_journey
    monkeypatch.setattr(
        varsel, "match_journey",
        lambda journey, *a, **kw: matches.append(varsel.journey_key(journey)) or real_match(journey, *a, **kw),
    )
    provider_calls = _count_provider_calls(monkeypatch)
    with _trips_on(_trip_plans(trips.DayPlan(trips=(_change(TRIP_DEP),)))):
        outcome = varsel.check_and_notify(snapshot)
    _use_snapshot(SNAPSHOT)
    assert matches == [TRIP_KEY], matches
    assert written == [(TRIP_KEY, "S9")], written
    windows = varsel.journey_windows(next(iter(varsel._journeys.values())), datetime.now(UTC))
    assert len(provider_calls) == len(windows), provider_calls
    assert sum("plans" in kw for kw in provider_calls) == 1, "one call carries the plan"
    [subject] = _subjects(outcome)
    assert (subject.journey_ref, subject.stop_order, subject.alertworthy) == ("t17", 1, True)


def test_a_trip_subject_spends_one_of_the_four_daily_slots_soonest_first(monkeypatch):
    """R11: the trip shares the registration's cap of four with the direct alerts, spent soonest
    departure first, so here it takes the first slot and the latest direct train waits."""
    _reset_state()
    trains = {"S9": _change_calls(TRIP_DEP)}
    for i in range(4):
        dep = TRIP_DEP + timedelta(minutes=10 * (i + 1))
        trains[f"S{i + 1}"] = [
            FakeCall(f"t{i + 1}", "A", 1, dep, situation_number=f"S{i + 1}", p_cancel=0.82,
                     p_impact_dep=0.9),
            FakeCall(f"t{i + 1}", "B", 5, None, situation_number=f"S{i + 1}",
                     aimed_arr=dep + timedelta(minutes=40)),
        ]
    _use_snapshot(trains)
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    jid = _register(DEVICE)
    with _trips_on(_trip_plans(trips.DayPlan(trips=(_change(TRIP_DEP),)))):
        varsel.check_and_notify(trains)
    _use_snapshot(SNAPSHOT)
    assert [p["tag"].split("|")[2] for p in sent] == ["t17", "t1", "t2", "t3"], [p["tag"] for p in sent]
    assert varsel._daily_pushes[jid][1] == varsel._MAX_ALERT_PUSHES_PER_JOURNEY_PER_DAY


def test_a_trip_a_cancellation_made_a_subject_stays_one_after_it_lifts_across_a_leader_change(
    monkeypatch,
):
    """KTD20: the trip became a subject when the direct train after it was cancelled, and alerted.
    The cancellation lifting must not leave that alert without a subject: the push ledger says the
    registration holds one, on the store document a new leader's mirror is seeded from -- and the
    subject then withdraws by today's rules (it eases under the bar and stays listed)."""
    _reset_state()
    backend, fake = _store_backend(monkeypatch)
    monkeypatch.setattr(varsel, "_registrations", backend)
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    client.post("/varsel-api/devices", json={"device_id": DEVICE, "subscription": SUBSCRIPTION})
    _register_journey(DEVICE)
    _seed_cycle_mirror(fake)
    seen = _spy_matches(monkeypatch)
    plan = trips.DayPlan(trips=(_change(TRIP_DEP),), directs=(_direct_after(),))
    cancelled = {"S9": _change_calls(TRIP_DEP), "S5": _d1(cancelled=True)}
    running = {"S9": _change_calls(TRIP_DEP), "S5": _d1(cancelled=False)}
    eased = {"S9": _change_calls(TRIP_DEP, board={"p_impact_dep": 0.2}), "S5": _d1(cancelled=False)}
    with _trips_on(_trip_plans(plan)):
        _use_snapshot(cancelled)
        varsel.check_and_notify(cancelled)
        assert "t17" in [p["tag"].split("|")[2] for p in sent], "the trip alerted while admitted"

        _use_snapshot(running)
        # A leader change: the cycle's mirror reset and seeded again from the documents.
        varsel_state.notification_store.subscription_mirror().reset()
        _seed_cycle_mirror(fake)
        varsel.check_and_notify(running)
        kept = _trip_of(seen[-1])
        assert kept is not None and kept.alertworthy, "KTD20 no longer admits it, and it stands"

        _use_snapshot(eased)
        varsel.check_and_notify(eased)
        eased_trip = _trip_of(seen[-1])
        assert eased_trip is not None and not eased_trip.alertworthy, "withdraws by today's rules"

        # The control: a registration never pushed about it holds nothing, so it is dropped.
        _use_snapshot(running)
        assert _trip_of(varsel.match_journey(
            dict(JOURNEY_BODY), datetime.now(UTC), standing=lambda alert: False,
        )) is None
    _use_snapshot(SNAPSHOT)


def test_a_webhook_subject_keeps_its_trip_while_it_stands_and_lets_it_go_once_withdrawn(monkeypatch):
    """The webhook half of KTD20's standing read. While the subject mirror is not seeded the
    subscription's delivered marks answer; once it is, a withdrawn subject no longer stands. The
    kept trip's below-threshold reading is an ordinary withdrawal observation."""
    _reset_state()
    _use_notification_store(monkeypatch, [{**WEBHOOK_DOC_ROUTED, "delivered": [_trip_mark()]}])
    plan = trips.DayPlan(trips=(_change(TRIP_DEP),), directs=(_direct_after(),))
    snapshot = {"S9": _change_calls(TRIP_DEP), "S5": _d1(cancelled=False)}
    eased = {"S9": _change_calls(TRIP_DEP, board={"p_impact_dep": 0.2}), "S5": _d1(cancelled=False)}
    def trip(outcome):
        # The direct train beside it is observed too, under the bar: below-threshold trains always
        # are, which is what a withdrawal is counted from.
        return [s.alertworthy for s in _subjects(outcome) if s.journey_ref == "t17"]

    with _trips_on(_trip_plans(plan)):
        _use_snapshot(snapshot)
        assert trip(varsel.check_and_notify(snapshot)) == [True], "standing, so kept"
        _use_snapshot(eased)
        assert trip(varsel.check_and_notify(eased)) == [False], "a withdrawal observation"

        withdrawn = notification_events._Standing(
            phases={_trip_mark(): notification_store.PHASE_WITHDRAWN}, complete=True
        )
        monkeypatch.setattr(notification_events, "_standing", lambda ids, now: dict.fromkeys(ids, withdrawn))
        _use_snapshot(snapshot)
        assert trip(varsel.check_and_notify(snapshot)) == [], "a withdrawn subject holds nothing"
    _use_snapshot(SNAPSHOT)


def test_ae8_a_trip_whose_first_leg_has_departed_is_no_longer_catchable(monkeypatch):
    """R10: alerts go out only before the first leg departs, as for a direct train -- whatever its
    connection does afterwards. No push and no event."""
    _reset_state()
    gone = datetime.now(tz=_OSLO) - timedelta(minutes=10)
    snapshot = {"S9": _change_calls(gone, connecting={"et_declared_cancelled": True})}
    _use_snapshot(snapshot)
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)
    with _trips_on({("A", "B", gone.date()): trips.DayPlan(trips=(_change(gone),))}):
        outcome = varsel.check_and_notify(snapshot)
    _use_snapshot(SNAPSHOT)
    assert sent == [] and _subjects(outcome) == []


def test_the_phase_follows_a_confirmed_reason_and_a_changed_reason_mints_nothing(monkeypatch):
    """A confirmed reason makes the observation a confirmed cancellation; a predicted one keeps
    `predicted`, and a reason that changes on a standing subject while its phase holds is the same
    train in the same phase -- which the store's transition rule answers with no mint (Q2)."""
    _reset_state()
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    plan = trips.DayPlan(trips=(_change(TRIP_DEP),))
    readings = {
        "departure": {"S9": _change_calls(TRIP_DEP)},
        "missed": {"S9": [
            *_change_calls(TRIP_DEP, board={"p_impact_dep": 0.3})[:1],
            FakeCall("t17", "C", 3, None, aimed_arr=TRIP_DEP + timedelta(minutes=7),
                     situation_number="S9", p_arr_ge5=0.9, p_arr_ge10=0.8),
            *_change_calls(TRIP_DEP)[2:],
        ]},
        "confirmed": {"S9": _change_calls(TRIP_DEP, board={"p_impact_dep": 0.1},
                                          connecting={"et_declared_cancelled": True})},
    }
    subjects = {}
    with _trips_on(_trip_plans(plan)):
        for name, snapshot in readings.items():
            _use_snapshot(snapshot)
            [subjects[name]] = _subjects(varsel.check_and_notify(snapshot))
    _use_snapshot(SNAPSHOT)
    phase = notification_events.requested_phase
    assert phase(subjects["departure"]) == phase(subjects["missed"]) == notification_store.PHASE_PREDICTED
    assert phase(subjects["confirmed"]) == notification_store.PHASE_CONFIRMED
    assert len({notification_events.train_ref(s) for s in subjects.values()}) == 1, "one train"
    assert notification_events.skip_reason(notification_store.PHASE_PREDICTED, subjects["missed"]) == (
        "unchanged"
    ), "a changed reason mints nothing"


def test_ae13_a_trip_reason_on_a_train_out_of_the_plan_is_never_pushed_or_emitted(monkeypatch):
    """KTD6: a ridden leg on a train Vy took out of today's plan attaches to that train's
    `KIX:PlanRemoved:` situation, which the existing guards keep out of every push and event."""
    _reset_state()
    day = TRIP_DEP.astimezone(_OSLO).date().isoformat()
    removed_jkey = f"RemovedJourney:1230_{day}"
    situation = notification_wording.plan_removed_situation(removed_jkey)
    snapshot = {
        "S9": _change_calls(TRIP_DEP, second="DatedServiceJourney:1230_X",
                            board={"p_impact_dep": 0.1}, scored_second=False),
        situation: [FakeCall(removed_jkey, "C", 1, TRIP_DEP + timedelta(minutes=13),
                             situation_number=situation, et_declared_cancelled=True,
                             p_cancel=1.0, p_impact_dep=1.0)],
    }
    _use_snapshot(snapshot)
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    _register(DEVICE)
    seen = _spy_matches(monkeypatch)
    plan = trips.DayPlan(trips=(_change(TRIP_DEP, second="DatedServiceJourney:1230_X"),))
    with _trips_on(_trip_plans(plan)):
        outcome = varsel.check_and_notify(snapshot)
    _use_snapshot(SNAPSHOT)
    trip = _trip_of(seen[-1])
    assert trip is not None and trip.alertworthy and trip.situation_number == situation, seen[-1]
    assert sent == [] and _subjects(outcome) == []


def _removed_connecting(dep, second="DatedServiceJourney:1230_X"):
    """`_change(dep, second=...)` with its connecting train out of today's plan: the relay's key and
    situation for it, the relay's row at the change, and the spine's rows for it, C -> B."""
    import journey_status

    removed_jkey = f"RemovedJourney:1230_{dep.astimezone(_OSLO).date().isoformat()}"
    situation = notification_wording.plan_removed_situation(removed_jkey)
    relay = [FakeCall(removed_jkey, "C", 1, dep + timedelta(minutes=13), situation_number=situation,
                      et_declared_cancelled=True, p_cancel=1.0, p_impact_dep=1.0,
                      call_source="removed", has_situation=False)]
    common = {"operator": "VYG", "jkey": removed_jkey, "line": "VYG:Line:R12", "dep_delay_min": None,
              "arr_delay_min": None, "call_cancelled": True, "call_source": "removed"}
    spine = journey_status.CallTable([
        journey_status.PlannedCall(stop_place="C", stop_order=1, aimed_dep=dep + timedelta(minutes=13),
                                   aimed_arr=None, **common),
        journey_status.PlannedCall(stop_place="B", stop_order=5, aimed_dep=None,
                                   aimed_arr=dep + timedelta(minutes=48), **common),
    ], _at(3, 10))
    return situation, relay, spine


def _strip_reads_the_trips(plan):
    """`journey_status` wired as `main` wires it, through `varsel`'s plan reader (`_trips_on`)."""
    import journey_status

    journey_status.configure(
        predictions_refreshed_at=lambda: None, place_refs=varsel.place_refs,
        trip_plans=lambda *key: varsel._trip_plans(*key), held_plans=lambda: [plan],
    )


def test_ae13_the_digest_names_a_trips_connecting_train_and_its_dated_mark_is_not_resent(monkeypatch):
    """AE13 and KTD6: a departure with a change whose CONNECTING train Vy took out of today's plan.
    No per-train push and no webhook event -- the trip attaches to the relay's `KIX:PlanRemoved:`
    situation, which the guards keep out of both -- and the morning digest names it instead: as the
    connecting train, «R12 07:30» from the change, never the 07:17 first leg, which runs. Its mark is
    that situation, dated by the Oslo day. So on the next cycle, with the relay gone from the cache
    (the blob prune's live set) and the trip still red off the spine, the mark survives the prune
    and nothing is sent again."""
    _reset_state()
    dep = _at(7, 17)
    day = dep.astimezone(_OSLO).date()
    second = "DatedServiceJourney:1230_X"
    situation, relay, spine = _removed_connecting(dep, second)
    first_leg = _change_calls(dep, second=second, board={"p_impact_dep": 0.1}, scored_second=False)
    plan = trips.DayPlan(trips=(_change(dep, second=second),))
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    jid = _register(DEVICE)
    outcomes = []
    with _spine(spine), _trips_on({("A", "B", day): plan}):
        _strip_reads_the_trips(plan)
        for now, snapshot in ((_at(6, 0), {"S9": first_leg, situation: relay}), (_at(6, 5), {"S9": first_leg})):
            _use_snapshot(snapshot)
            outcomes.append(varsel.check_and_notify(snapshot, now=now))
    (push,) = sent
    assert push["title"] == "1 tog er tatt ut av rutetabellen i dag"
    assert _wording(push).startswith("R12 07:30 går ikke i dag."), push["body"]
    assert "07:17" not in push["body"], "never the first leg, which runs"
    assert push["tag"] == f"{jid}|plan-removed|{day.isoformat()}"
    notified = varsel._registrations.push_ledger(jid).notified
    assert situation in notified and situation.endswith(f"_{day.isoformat()}"), notified
    assert all(_subjects(outcome) == [] for outcome in outcomes), "no webhook event"


def test_ae13_a_removed_connecting_train_under_a_predicted_cushion_is_named_by_the_digest(monkeypatch):
    """KTD19 beside AE13: the same first train also stays on to D, where train `u` reaches B 4 min
    after the planned arrival -- a cushion, but one only predicted to fail (0.9 at its boarding). So
    the trip alerts without being confirmed, still on the removed train's `KIX:PlanRemoved:`
    situation: no per-train push and no event, and the digest names the removed train exactly as
    when nothing cushions it, and does not send it again."""
    _reset_state()
    dep = _at(7, 17)
    day = dep.astimezone(_OSLO).date()
    second = "DatedServiceJourney:1230_X"
    situation, relay, spine = _removed_connecting(dep, second)
    first_leg = _change_calls(dep, second=second, board={"p_impact_dep": 0.1}, scored_second=False) + [
        FakeCall("t17", "D", 4, None, aimed_arr=dep + timedelta(minutes=12), situation_number="S9",
                 p_arr_ge5=0.1, p_arr_ge10=0.05),
        FakeCall("u", "D", 1, dep + timedelta(minutes=18), situation_number="S9", p_impact_dep=0.9),
        FakeCall("u", "B", 4, None, aimed_arr=dep + timedelta(minutes=52), situation_number="S9"),
    ]
    sibling = trips.PlanTrip(legs=(
        _plan_leg("t17", "A", "D", dep, dep + timedelta(minutes=12)),
        _plan_leg("u", "D", "B", dep + timedelta(minutes=18), dep + timedelta(minutes=52)),
    ))
    plan = trips.DayPlan(trips=(_change(dep, second=second), sibling))
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    jid = _register(DEVICE)
    seen = _spy_matches(monkeypatch)
    outcomes, verdicts, pushed = [], [], []
    with _spine(spine), _trips_on({("A", "B", day): plan}):
        _strip_reads_the_trips(plan)
        for now, snapshot in ((_at(6, 0), {"S9": first_leg, situation: relay}), (_at(6, 5), {"S9": first_leg})):
            _use_snapshot(snapshot)
            outcomes.append(varsel.check_and_notify(snapshot, now=now))
            verdicts += trips.judge(plan, to_stop="B", window_start=dep, window_end=dep)
            pushed.append(len(sent))
    trip = _trip_of(seen[0])
    assert trip is not None and trip.alertworthy and trip.situation_number == situation, seen[0]
    assert (verdicts[0].alertworthy, verdicts[0].confirmed) == (True, False), "a predicted cushion"
    assert pushed == [1, 1], "named on the cycle the relay is in the cache, and not again"
    (push,) = sent
    assert push["title"] == "1 tog er tatt ut av rutetabellen i dag"
    assert _wording(push).startswith("R12 07:30 går ikke i dag."), push["body"]
    assert "07:17" not in push["body"], "never the first leg, which runs"
    assert push["tag"] == f"{jid}|plan-removed|{day.isoformat()}"
    notified = varsel._registrations.push_ledger(jid).notified
    assert situation in notified and situation.endswith(f"_{day.isoformat()}"), notified
    assert all(_subjects(outcome) == [] for outcome in outcomes), "no webhook event"


def test_with_trips_on_a_direct_removed_trains_digest_is_byte_identical(monkeypatch):
    """AE13's change reaches a trip's row only: a direct train out of the plan is named, tagged and
    worded exactly as before, with TRIP_PLANS_ENABLED off or on and a held plan beside it."""
    pushes = []
    for on in (False, True):
        _reset_state()
        sent: list = []
        monkeypatch.setattr(varsel, "_send_push", lambda sub, payload, sent=sent: sent.append(payload) or "sent")
        jid = _register(DEVICE)
        dep = _at(7, 17)
        plan = trips.DayPlan(trips=(_change(dep),))
        with _spine(_removed_spine((7, 10), (7, 40), bus=(1,))), _trips_on(
            {("A", "B", dep.astimezone(_OSLO).date()): plan}, enabled=on
        ):
            _strip_reads_the_trips(plan)
            varsel.check_and_notify({}, now=_at(6, 0))
        (push,) = sent
        pushes.append({key: value.replace(jid, "<jid>") for key, value in push.items()})
    assert pushes[0] == pushes[1]
    assert _wording(pushes[1]).startswith("L1 07:10 og L1 07:40 går ikke i dag."), pushes[1]


def test_a_trip_decision_row_records_the_deciding_pair_beside_its_boarding_figure(monkeypatch):
    """KTD6: the row's `impact_probability` and `alert_threshold` are what the gate applied -- here
    a missed change at C at 0.7943 (0.88 read off a 6-minute change, corrected) -- while the Alert
    keeps the calm boarding call's own 0.3."""
    _reset_state()
    log = _use_decision_log(monkeypatch)
    snapshot = {"S9": [
        *_change_calls(TRIP_DEP, board={"p_impact_dep": 0.3})[:1],
        FakeCall("t17", "C", 3, None, aimed_arr=TRIP_DEP + timedelta(minutes=7),
                 situation_number="S9", p_arr_ge5=0.9, p_arr_ge10=0.8),
        *_change_calls(TRIP_DEP)[2:],
    ]}
    _use_snapshot(snapshot)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    seen = _spy_matches(monkeypatch)
    with _trips_on(_trip_plans(trips.DayPlan(trips=(_change(TRIP_DEP),)))):
        varsel.check_and_notify(snapshot)
    _use_snapshot(SNAPSHOT)
    trip = _trip_of(seen[-1])
    assert trip.impact_probability == 0.3 and round(trip.deciding_probability, 4) == 0.7943
    [row] = [r for r in log.rows if r["situation_number"] == "S9"]
    assert (round(row["impact_probability"], 4), row["alert_threshold"], row["alertworthy"]) == (
        0.7943, 0.65, True
    )


def test_a_raise_in_one_definitions_trips_leaves_its_direct_alerts_and_the_other_definitions(
    monkeypatch,
):
    """Decision 7: the definition whose trip evaluation raised still gets its direct alerts on the
    same cycle, the raise is logged by class, and the definition beside it keeps its trip."""
    _reset_state()
    snapshot = {"S1": SNAPSHOT["S1"], "S9": _change_calls(TRIP_DEP)}
    _use_snapshot(snapshot)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    _register("dev-other-0001", begin="00:01")
    seen = _spy_matches(monkeypatch)
    real = varsel._trip_alert
    calls: list = []
    lock = threading.Lock()

    def flaky(*a, **kw):
        with lock:
            calls.append(1)
            first = len(calls) == 1
        if first:
            raise RuntimeError("nothing to see")
        return real(*a, **kw)

    monkeypatch.setattr(varsel, "_trip_alert", flaky)
    with _trips_on(_trip_plans(trips.DayPlan(trips=(_change(TRIP_DEP),)))):
        varsel.check_and_notify(snapshot)
    _use_snapshot(SNAPSHOT)
    assert sorted(_trip_of(alerts) is not None for alerts in seen) == [False, True], seen
    assert all("S1" in {a.situation_number for a in alerts} for alerts in seen), "direct kept"


def test_a_trip_reason_with_no_row_of_ours_is_pushed_once_while_a_held_plan_names_it(monkeypatch):
    """A Journey Planner cancellation of the connecting train attaches to that leg's `KIX:Trip:`
    situation, which no prediction row carries. The pass sweeps every push mark whose situation is
    not live, so main names the held plans' (`main._varsel_live`). The control is why: swept, the
    blob's mark goes, and the per-train tag makes the re-push a cap-exempt replacement, every cycle."""
    from test_varsel import _snapshot_calls

    _reset_state()
    connecting = _change(TRIP_DEP).legs[1]
    trips.configure(
        call_lookup=_snapshot_calls, places=varsel.place_refs,
        realtime=lambda leg: trips.LegRealtime(board_cancelled=True) if leg == connecting else None,
    )
    snapshot = {"S9": _change_calls(TRIP_DEP, board={"p_impact_dep": 0.1}, scored_second=False)}
    live = {**snapshot, trips.trip_situation(connecting): []}
    _use_snapshot(snapshot)
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _capture_writes(monkeypatch)
    _register(DEVICE)
    try:
        with _trips_on(_trip_plans(trips.DayPlan(trips=(_change(TRIP_DEP),)))):
            varsel.check_and_notify(live)
            varsel.check_and_notify(live)
            assert len(sent) == 1 and sent[0]["tag"].split("|")[2] == "t17", sent
            varsel.check_and_notify(snapshot)
            assert len(sent) == 2, "control: the mark swept, the same train is pushed again"
    finally:
        trips.configure(call_lookup=_snapshot_calls, places=varsel.place_refs)
        _use_snapshot(SNAPSHOT)


def test_the_same_bus_on_the_next_day_is_another_trip_situation_and_is_pushed_again(monkeypatch):
    """`KIX:Trip:` numbers carry the leg's service date. A bus `ServiceJourney` jkey repeats every
    operating day, and the browser's push marks are per SITUATION -- live while a held plan names
    it, seven days in the store -- so an undated number would let the first day's mark swallow the
    next day's push about the same bus. Day two runs on its own clock, after day one's train left."""
    from test_varsel import _snapshot_calls

    _reset_state()

    def bus_then_train(dep):
        return trips.PlanTrip(legs=(
            _plan_leg("ServiceJourney:b1", "A", "C", dep, dep + timedelta(minutes=7),
                      operator="RUT", mode="bus"),
            _plan_leg("t30", "C", "B", dep + timedelta(minutes=13), dep + timedelta(minutes=48)),
        ))

    first, second = bus_then_train(TRIP_DEP), bus_then_train(TRIP_DEP + timedelta(days=1))
    assert first.legs[0].refs == second.legs[0].refs, "control: one bus jkey, two operating days"
    assert trips.trip_situation(first.legs[0]) != trips.trip_situation(second.legs[0])
    buses = {first.legs[0], second.legs[0]}
    # JP's expected arrival 10 minutes late against 6 of slack: a JP-expected miss (KTD8).
    trips.configure(
        call_lookup=_snapshot_calls, places=varsel.place_refs,
        realtime=lambda leg: (
            trips.LegRealtime(expected_arrival=leg.aimed_arrival + timedelta(minutes=10))
            if leg in buses else None
        ),
    )
    plans = {
        ("A", "B", trip.legs[0].service_date): trips.DayPlan(trips=(trip,)) for trip in (first, second)
    }
    # What `main._varsel_live` names: both plans are held, so both days' situations stay live.
    live = {situation: [] for situation in trips.situation_texts(plans.values())}
    _use_snapshot({})
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _capture_writes(monkeypatch)
    _register(DEVICE)
    try:
        day_one = dict(list(plans.items())[:1])
        with _trips_on(day_one):
            varsel.check_and_notify(live)
        assert len(sent) == 1, sent
        with _trips_on(dict(list(plans.items())[1:])):
            varsel.check_and_notify(live, now=TRIP_DEP.astimezone(UTC) + timedelta(hours=2))
        assert len(sent) == 2, "the next day's reason about the same bus reached the phone"
    finally:
        trips.configure(call_lookup=_snapshot_calls, places=varsel.place_refs)
        _use_snapshot(SNAPSHOT)


def test_an_unscored_first_leg_goes_through_the_whole_pass_with_its_figures_null(monkeypatch):
    """KTD6 through every reader the pass has: a first leg we do not score has no figure of ours,
    and the push, the webhook payload (whose `probabilities` stay the boarding call's) and the
    decision row (which records the deciding pair) all take the nulls without a raise."""
    _reset_state()
    snapshot = {"S9": _change_calls(TRIP_DEP, scored_first=False, connecting={"p_impact_dep": 0.95})}
    _use_snapshot(snapshot)
    sent: list = []
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: sent.append(payload) or "sent")
    _use_notification_store(monkeypatch, [WEBHOOK_DOC_ROUTED])
    log = _use_decision_log(monkeypatch)
    _register(DEVICE)
    with _trips_on(_trip_plans(trips.DayPlan(trips=(_change(TRIP_DEP),)))):
        outcome = varsel.check_and_notify(snapshot)
    _use_snapshot(SNAPSHOT)
    assert [p["tag"].split("|")[2] for p in sent] == ["t17"], sent
    [observation] = outcome.webhook_observations
    assert observation.alertworthy and not observation.cancelled
    probabilities = observation.payload["probabilities"]
    assert (probabilities["impact"], probabilities["cancellation"]) == (None, None), probabilities
    [row] = [r for r in log.rows if r["situation_number"] == "S9"]
    assert (row["impact_probability"], row["cancel_probability"], row["pushed"]) == (0.95, None, True)


def test_with_no_plan_the_alerts_are_todays(monkeypatch):
    """AE5: the flag on and no plan for the pair (Journey Planner down all morning) is the direct
    answer, exactly as it is with the flag off."""
    _reset_state()
    _use_snapshot(SNAPSHOT)
    monkeypatch.setattr(varsel, "_send_push", lambda sub, payload: "sent")
    _register(DEVICE)
    seen = _spy_matches(monkeypatch)
    now = datetime.now(UTC)
    varsel.check_and_notify(SNAPSHOT, now=now)
    with _trips_on({}):
        varsel.check_and_notify(SNAPSHOT, now=now)
    assert [a.model_dump_json() for a in seen[0]] == [a.model_dump_json() for a in seen[1]]
    assert seen[0], "control: the direct train matched"


def _plan_with(first, second):
    """A plan fetched just now whose one trip with a change rides `first` A -> C, then `second`
    C -> B: watched when either is Vy (R3)."""
    def mode(operator):
        return "rail" if operator == "VYG" else "bus"

    legs = (
        _plan_leg("x0", "A", "C", TRIP_DEP, TRIP_DEP + timedelta(minutes=10), operator=first,
                  mode=mode(first)),
        _plan_leg("x1", "C", "B", TRIP_DEP + timedelta(minutes=20),
                  TRIP_DEP + timedelta(minutes=40), operator=second, mode=mode(second)),
    )
    covered = (trips.CoveredRange(start=TRIP_DEP - timedelta(hours=1),
                                  end=TRIP_DEP + timedelta(hours=1), fetched_at=datetime.now(UTC)),)
    return trips.DayPlan(trips=(trips.PlanTrip(legs=legs),), covered=covered)


def test_a_pair_served_only_with_a_change_loses_its_warning_the_cycle_after_its_plan_lands():
    """KTD15: registered before the pair has a plan, the definition says the trips with a change
    are not evaluated yet (U10's copy, word for word) -- never that a direct departure is required.
    The plan lands with a watched trip: the warning goes, and the sweep, due at once rather than in
    six hours, clears the stored flag the reach count reads."""
    _reset_state()
    _use_snapshot({})
    _use_connectivity((False, False))
    plans: dict = {}
    try:
        with _trips_on(plans):
            r = client.post("/varsel-api/journeys", json=_JOURNEY)
            assert r.json()["warning"] == varsel._NO_DIRECT_TRANSFERS_NOT_EVALUATED
            assert "direkteavgang." not in r.json()["warning"], "R14"
            jid = r.json()["journey_id"]
            plans[("A", "B", datetime.now(UTC).astimezone(_OSLO).date())] = _plan_with("VYG", "RUT")
            listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
            assert listed[0]["warning"] is None
            varsel.recheck_service()
            with varsel._state_lock:
                assert "no_direct_service" not in varsel._journeys[jid]
    finally:
        _no_connectivity()
        _use_snapshot(SNAPSHOT)


def test_a_plan_with_nothing_watched_says_nothing_can_alert_and_the_flag_off_says_todays():
    """KTD15's other row: a plan is held but no trip with a change has a leg we score, so there is
    nothing to alert on, and the text says so. With the flag off the warning is today's, byte for
    byte (AE6)."""
    _reset_state()
    _use_snapshot({})
    _use_connectivity((False, False))
    today = datetime.now(UTC).astimezone(_OSLO).date()
    plans = {("A", "B", today): _plan_with("RUT", "RUT")}
    try:
        with _trips_on(plans):
            r = client.post("/varsel-api/journeys", json=_JOURNEY)
            assert r.json()["warning"] == varsel._NOTHING_TO_ALERT_ON
        listed = client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"]
        assert listed[0]["warning"] == (
            "Vi fant ingen direkteavganger mellom disse stoppene i dag. Sjekk at du valgte riktige "
            "stoppesteder — varsler krever en direkteavgang."
        )
    finally:
        _no_connectivity()
        _use_snapshot(SNAPSHOT)


# ---- Multi-leg U10: what the PWA reads -----------------------------------------------------------


def test_the_service_warnings_are_the_copy_tables_words():
    """U10's copy table, word for word: neither text says a direct departure is required (R14)."""
    assert varsel._NO_DIRECT_TRANSFERS_NOT_EVALUATED == (
        "Vi fant ingen direkteavganger mellom disse stoppene i dag, og reiser med bytte er ikke vurdert ennå."
    )
    assert varsel._NOTHING_TO_ALERT_ON == (
        "Vi fant ingen avganger mellom disse stoppene i dag som vi kan varsle om. Sjekk at du valgte riktige "
        "stoppesteder."
    )


def test_a_journey_says_whether_its_trips_with_a_change_were_judged():
    """`Journey.transfers` is `trips.transfer_coverage` over the strip's window and the plan the
    matcher reads, which the PWA words as «Reiser med bytte er ikke vurdert ennå.» under the strip.
    Null with TRIP_PLANS_ENABLED off, so the card says nothing it did not say before (AE6)."""
    _reset_state()
    _use_snapshot({})
    today = datetime.now(UTC).astimezone(_OSLO).date()
    midnight = datetime.combine(today, time(0, 0), tzinfo=_OSLO)
    noon = midnight + timedelta(hours=12)
    covered = (trips.CoveredRange(start=midnight, end=midnight + timedelta(days=1), fetched_at=datetime.now(UTC)),)
    watched = trips.DayPlan(trips=(trips.PlanTrip(legs=(
        _plan_leg("x0", "A", "C", noon, noon + timedelta(minutes=10)),
        _plan_leg("x1", "C", "B", noon + timedelta(minutes=20), noon + timedelta(minutes=40)),
    )),), covered=covered)
    plans: dict = {}

    def transfers():
        return client.get(f"/varsel-api/journeys?device_id={DEVICE}").json()["journeys"][0]["transfers"]

    try:
        assert client.post("/varsel-api/journeys", json=_JOURNEY).json()["transfers"] is None
        assert transfers() is None, "the flag off: nothing for the PWA to word"
        with _trips_on(plans):
            assert transfers() == "not_evaluated", "no plan yet"
            plans[("A", "B", today)] = watched
            assert transfers() == "evaluated"
            plans[("A", "B", today)] = trips.DayPlan(trips=(), covered=covered)
            assert transfers() == "none"
            plans[("A", "B", today)] = trips.DayPlan(trips=watched.trips, covered=())
            assert transfers() == "not_evaluated", "the window outside the plan's covered ranges"
    finally:
        _use_snapshot(SNAPSHOT)


def test_the_feedback_snapshot_reads_a_trip_card_as_the_card_and_the_template_do():
    """`_feedback_detail` is the card's detail line, and a trip card's names the leg or change at
    fault (`tripModel.alertDriver`). Over the generated fixture the PWA's own test reads, it is the
    template body's first line, «<train>: <driver>», in the card's «<train> · <driver>»."""
    import pathlib

    fixture = pathlib.Path(__file__).resolve().parents[2] / "demo/avviksvarsel/test/fixtures/trip-wording.json"
    for case in json.loads(fixture.read_text())["cases"]:
        alert = varsel.Alert.model_validate(
            {**case["alert"], "situation_number": "S1", "summary": None, "alert_threshold": 0.65, "alertworthy": True}
        )
        train, _, driver = case["body"].split("\n")[0].partition(": ")
        assert varsel._feedback_detail(alert) == (f"{train} · {driver}" if driver else train), case["name"]


if __name__ == "__main__":
    import inspect

    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        if "monkeypatch" in inspect.signature(t).parameters:
            mp = _MonkeyPatch()
            try:
                t(mp)
            finally:
                mp.undo()
        else:
            t()
        print(f"  ok  {t.__name__}")
    os.unlink(_STATE_PATH)
    print(f"\n{len(tests)} /varsel-api e2e checks passed.")
