"""A relay that closes an auth-required subscription for ever must stop being asked.

The refusal counter resets on every successful subscribe, and a close that arrives after
a subscription held starts a new streak — so a relay that *accepts* the REQ and then
closes it with `auth-required` looked like a fresh handshake every time. `relay.day.ag`
did exactly that to the kind-1111 subscription every ~17 seconds for three days: 5,005
connections and 5,476 rate-limit answers, none of them a delivery.

So the decision is made on the close *history* over a window, not on the streak: three
auth-required closes inside ten minutes, with nothing delivered in between, is a relay
that will not serve this subscription and re-REQing it is churn.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import nostr_sdk as sdk
import pytest

from hermes_nostr_gateway import pool as pool_mod
from hermes_nostr_gateway.gateway import DM_KINDS
from hermes_nostr_gateway.pool import AUTH_CLOSE_LIMIT, AUTH_CLOSE_WINDOW_S, PoolWorker, RelayPool
from test_pool import RELAY, SECRET, FakeClient, make_worker, wait_for

AUTH_CLOSE = "auth-required: all requests must be authenticated"


# -- the window ------------------------------------------------------------

def test_three_auth_closes_in_the_window_stop_the_retries():
    pool = RelayPool(SECRET, client=FakeClient())
    worker = make_worker(pool)

    assert worker.note_auth_close(AUTH_CLOSE) is False
    assert worker.note_auth_close(AUTH_CLOSE) is False
    assert worker.note_auth_close(AUTH_CLOSE) is True
    assert "auth-required loop" in (worker.last_error or "")
    assert "3 closes" in (worker.last_error or "")


def test_two_auth_closes_keep_the_normal_retry():
    pool = RelayPool(SECRET, client=FakeClient())
    worker = make_worker(pool)

    for _ in range(AUTH_CLOSE_LIMIT - 1):
        assert worker.note_auth_close(AUTH_CLOSE) is False


def test_a_delivered_event_resets_the_window():
    pool = RelayPool(SECRET, client=FakeClient())
    worker = make_worker(pool)

    for _ in range(AUTH_CLOSE_LIMIT - 1):
        worker.note_auth_close(AUTH_CLOSE)
    worker.note_event()  # the subscription worked: the loop is broken
    assert worker.auth_closes == []

    assert worker.note_auth_close(AUTH_CLOSE) is False


def test_a_close_outside_the_window_does_not_count(monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(pool_mod, "time", SimpleNamespace(time=lambda: clock[0]))
    pool = RelayPool(SECRET, client=FakeClient())
    worker = make_worker(pool)

    assert worker.note_auth_close(AUTH_CLOSE) is False
    assert worker.note_auth_close(AUTH_CLOSE) is False
    clock[0] += AUTH_CLOSE_WINDOW_S + 1  # an hour later: a new cycle, not the same one
    assert worker.note_auth_close(AUTH_CLOSE) is False  # window pruned the first two
    assert worker.note_auth_close(AUTH_CLOSE) is False
    assert worker.note_auth_close(AUTH_CLOSE) is True   # three in *this* window


def test_a_new_worker_starts_with_an_empty_window():
    pool = RelayPool(SECRET, client=FakeClient())
    first = make_worker(pool)
    for _ in range(AUTH_CLOSE_LIMIT):
        first.note_auth_close(AUTH_CLOSE)

    assert make_worker(pool).auth_closes == []


# -- the pool honours it ---------------------------------------------------

async def test_dispatch_stops_scheduling_when_the_window_fills(monkeypatch):
    pool = RelayPool(SECRET, client=FakeClient())
    worker = make_worker(pool)
    pool.subscriptions[worker.subscription_id] = worker
    scheduled: list[str] = []
    monkeypatch.setattr(pool, "_schedule_resubscribe",
                        lambda target, text: scheduled.append(text))

    for _ in range(AUTH_CLOSE_LIMIT):
        await pool._dispatch(sdk.ClientNotification.MESSAGE(
            relay_url=sdk.RelayUrl.parse(RELAY + "/"),
            message=sdk.RelayMessage.closed(worker.subscription_id, AUTH_CLOSE)))

    # The closes before the window filled were re-asked; the last one was not.
    assert len(scheduled) == AUTH_CLOSE_LIMIT - 1
    assert "auth-required loop" in (worker.last_error or "")
    assert worker.kinds == DM_KINDS  # nothing was dropped: it is a decision about auth
    await pool.stop()
