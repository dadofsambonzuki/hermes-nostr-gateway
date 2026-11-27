"""`health` is the overnight cron's one call.

`status` answers "is each relay working", which is not the question at 04:00: the cron
wants to say what arrived on which plane, what is stuck, what was blocked, and whether
anything is wrong. Assembling that from `status` text or the journal is how a quiet
plane and a broken one come to read the same, so `health` is a frame of its own — per
plane last event, pending, blocked, degraded — and these tests pin the frame, the store
queries behind it, and the socket op that serves it.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time

import pytest_asyncio
import yaml

from hermes_nostr_gateway import cli
from hermes_nostr_gateway.crypto import npub_encode
from hermes_nostr_gateway.health import (
    BAD,
    OK,
    WARN,
    Verdict,
    counts_text,
    health_report,
    plane_health,
    relay_counts,
    render_health,
)
from hermes_nostr_gateway.server import SocketServer
from hermes_nostr_gateway.store import Inbound, Store

NOW = 1_800_000_000
RELAY = "wss://relay.example.com/chat"
OTHER = "wss://nos.lol"
SENDER = "ab" * 32


def row(plane: str, **overrides) -> dict:
    """One `store.plane_report()` row."""
    entry = {"plane": plane, "events": 0, "pending": 0, "blocked": 0, "sent": 0,
             "last_event_at": None, "last_received_at": None, "oldest_pending_at": None}
    entry.update(overrides)
    return entry


def verdict(relay: str = RELAY, severity: str = OK, label: str = "connected", **overrides):
    entry = {"relay": relay, "state": label, "label": label, "severity": severity}
    entry.update(overrides)
    return Verdict(**entry)


# -- per plane ---------------------------------------------------------------


def test_a_plane_reports_its_last_event_pending_and_blocks():
    [health] = plane_health(
        [row("nip17", events=9, pending=2, blocked=3, sent=1,
             last_event_at=NOW - 120, oldest_pending_at=NOW - 30)],
        planes=["nip17"], now=NOW,
    )
    assert (health.events, health.pending, health.blocked, health.sent) == (9, 2, 3, 1)
    assert health.last_event_at == NOW - 120
    assert health.age_s == 120, "the age is the last event's, not the row's"
    assert health.degraded is False


def test_a_plane_with_no_traffic_is_reported_with_zeros_not_left_out():
    planes = plane_health([row("nip17", events=1)], planes=["nip17", "nip04"], now=NOW)
    assert [health.plane for health in planes] == ["nip17", "nip04"]
    idle = planes[1]
    assert (idle.events, idle.pending, idle.blocked) == (0, 0, 0)
    assert idle.last_event_at is None and idle.age_s is None
    assert idle.degraded is False, "a plane nobody has written to is not broken"


def test_blocked_messages_are_reported_but_never_degrade_the_plane():
    [health] = plane_health([row("nip17", events=40, blocked=3370)], planes=["nip17"], now=NOW)
    assert health.blocked == 3370, "a policy block count must still be visible"
    assert health.degraded is False, "blocking strangers is the policy working"
    assert health.reasons == ()


def test_a_stuck_backlog_degrades_the_plane_and_a_fresh_one_does_not():
    fresh = plane_health([row("nip17", pending=3, oldest_pending_at=NOW - 30)],
                         planes=["nip17"], now=NOW)[0]
    assert fresh.degraded is False, "the adapter acks in milliseconds; 30s is in flight"

    stuck = plane_health([row("nip17", pending=3, oldest_pending_at=NOW - 3 * 3600)],
                         planes=["nip17"], now=NOW)[0]
    assert stuck.degraded is True
    assert stuck.reasons == ("3 message(s) pending for 3h",)
    assert stuck.oldest_pending_s == 3 * 3600


def test_a_dead_relay_leg_is_not_a_lost_message_and_lost_ones_have_their_own_word():
    retrying = plane_health([row("nip17")], planes=["nip17"], now=NOW,
                            wraps={"nip17": {"sent": 4, "failed": 2}})[0]
    assert retrying.degraded is False, "a failed leg is retried, not lost"

    # Expired legs alone do not degrade a plane: the wrap table is keyed (id, relay), so
    # six expired legs at `nos.lol` for messages two other relays took are six dead legs,
    # not six lost DMs. The outbox says so once, in messages (see `outbox_reasons`).
    siblings = plane_health([row("nip17")], planes=["nip17"], now=NOW,
                            wraps={"nip17": {"sent": 4, "expired": 6}})[0]
    assert siblings.degraded is False
    assert siblings.wraps == {"sent": 4, "expired": 6}


def test_the_outbox_reports_expired_messages_in_their_own_words_with_their_age():
    outbox = {
        "counts": {"sent": 4, "expired": 1},
        "retryable": 0, "exhausted": 0, "expired_legs": 1,
        "lost": 1, "oldest_lost_at": NOW - 19 * 86400,
        "failures": [{"plane": "nip17", "recipient": SENDER, "relay": OTHER,
                      "legs": 1, "messages": 1, "lost": 1, "expired": 1,
                      "exhausted": 0, "oldest_at": NOW - 19 * 86400,
                      "last_error": "relay not connected"}],
    }
    report = health_report(planes=["nip17"], plane_rows=[row("nip17")],
                           outbox=outbox, now=NOW)
    assert report["verdict"] == "degraded"
    assert report["outbox"]["lost"] == 1
    assert report["reasons"] == [
        f"nip17: 1 message(s) to {npub_encode(SENDER)} never reached {OTHER}, "
        f"oldest 19d ago"]
    # The complaint this fixes: the queue said "pending" about something that was gone.
    assert "0 pending, 0 blocked, 1 message(s) LOST" in report["summary"]
    assert "pending" not in report["reasons"][0]


def test_no_delivering_relay_is_one_reason_on_every_plane():
    report = health_report(
        planes=["nip17", "nip04"],
        plane_rows=[row("nip17", events=3, last_event_at=NOW - 60)],
        verdicts=[verdict(RELAY, BAD, "down"), verdict(OTHER, BAD, "down")],
        now=NOW,
    )
    assert report["verdict"] == "degraded"
    assert report["degraded"] is True
    for name in ("nip17", "nip04"):
        assert "no read relay is delivering" in report["planes"][name]["reasons"]
    assert f"{RELAY}: down" in report["reasons"]
    assert report["relays"]["unhealthy"] == [RELAY, OTHER]


# -- the frame ---------------------------------------------------------------


def test_health_without_a_daemon_is_down_and_says_why():
    report = health_report(
        planes=["nip17"],
        plane_rows=[row("nip17", events=5, last_event_at=NOW - 600)],
        daemon=False, daemon_error="[Errno 2] no such file or directory", now=NOW,
    )
    assert report["verdict"] == "down"
    assert report["daemon"] is False and report["degraded"] is True
    assert report["reasons"] == ["daemon not running: [Errno 2] no such file or directory"]
    # The counters are still there, from the store, and the age is the store's.
    assert report["planes"]["nip17"]["events"] == 5
    assert report["planes"]["nip17"]["age_s"] == 600


def test_a_clean_gateway_is_ok_and_its_summary_is_built_from_the_frame():
    report = health_report(
        planes=["nip17", "nip04"],
        plane_rows=[row("nip17", events=4, pending=1, blocked=2, last_event_at=NOW - 180),
                    row("nip04", events=1, last_event_at=NOW - 86400)],
        verdicts=[verdict()],
        uptime_s=3600, now=NOW,
    )
    assert report["verdict"] == "ok" and report["degraded"] is False
    assert report["reasons"] == []
    assert report["summary"] == (
        "gateway ok, up 60m, 2 plane(s), nip17 last event 3m ago, "
        "1 pending, 2 blocked, 1/1 relay(s) ok"
    )
    assert report["counts"] == {"events": 5, "pending": 1, "blocked": 2, "sent": 0,
                                "wraps": {}}
    assert report["uptime_s"] == 3600


def test_a_warning_relay_is_counted_without_degrading_the_gateway():
    report = health_report(planes=["nip17"], verdicts=[verdict(), verdict(OTHER, WARN, "quiet")],
                           now=NOW)
    assert report["verdict"] == "ok"
    assert report["relays"]["warn"] == 1 and report["relays"]["bad"] == 0
    assert report["relays"]["warnings"] == [f"{OTHER}: quiet"]


def test_a_refused_relay_is_counted_apart_and_does_not_degrade_the_gateway():
    """A relay's policy is not the gateway's fault: `refused` is its own state.

    Before this, one relay that would not serve our filter made `health` read degraded
    on every call — the same output as a broken read path, so nobody could tell them
    apart. The read set is what is wrong, and `refused` says so once.
    """
    refused = verdict(OTHER, WARN, "refused",
                      detail="auth-required after NIP-42 (7x), last 34m ago")
    report = health_report(
        planes=["nip17"],
        plane_rows=[row("nip17", events=2, last_event_at=NOW - 60)],
        verdicts=[verdict(), refused],
        now=NOW,
    )

    assert report["verdict"] == "ok" and report["degraded"] is False
    assert report["relays"]["refused"] == 1
    assert report["relays"]["bad"] == 0
    assert report["relays"]["unhealthy"] == []
    assert report["relays"]["counts"]["states"] == {"connected": 1, "refused": 1}
    assert "1 refused" in report["summary"], "the refusal is still visible in the summary"
    assert report["relays"]["refused_relays"][0]["relay"] == OTHER


def test_a_refusal_is_reported_once_with_its_reason():
    refused = verdict(OTHER, WARN, "refused",
                      detail="auth-required after NIP-42 (7x), last 34m ago")
    report = health_report(planes=["nip17"], verdicts=[verdict(), refused], now=NOW)

    lines = render_health(report)

    assert any("1 refused" in line for line in lines), "the count must be visible"
    named = [line for line in lines if "! refused" in line]
    assert len(named) == 1, f"a refusal must be said once, not per plane: {lines}"
    assert OTHER in named[0] and "auth-required after NIP-42" in named[0]


def test_counts_text_names_each_state_in_reading_order():
    counts = relay_counts([verdict(),
                           verdict(OTHER, WARN, "quiet"),
                           verdict("wss://r3.example", WARN, "refused"),
                           verdict("wss://r4.example", BAD, "down")])
    assert counts_text(counts) == (
        "4 read relay(s): 1 connected, 1 quiet, 1 refused, 1 down")


def test_every_relay_refused_still_reads_as_no_transport():
    """Refused is not a fault per relay, but an all-refused read set delivers nothing."""
    report = health_report(
        planes=["nip17"],
        plane_rows=[row("nip17", events=3, last_event_at=NOW - 60)],
        verdicts=[verdict(RELAY, WARN, "refused"), verdict(OTHER, WARN, "refused")],
        now=NOW,
    )
    assert report["verdict"] == "degraded"
    assert "no read relay is delivering" in report["planes"]["nip17"]["reasons"]


def test_render_health_shows_each_plane_and_the_reasons():
    report = health_report(
        planes=["nip17", "nip01"],
        plane_rows=[row("nip17", events=2, pending=4, oldest_pending_at=NOW - 7200,
                        last_event_at=NOW - 120)],
        outbox={
            "counts": {"sent": 10, "expired": 1},
            "retryable": 0,
            "exhausted": 0,
            "expired_legs": 1,
            "lost": 1,
            "oldest_lost_at": NOW - 19 * 86400,
            "failures": [{"plane": "nip17", "recipient": SENDER, "relay": OTHER,
                          "legs": 1, "messages": 1, "lost": 1, "expired": 1,
                          "exhausted": 0, "oldest_at": NOW - 19 * 86400,
                          "last_error": "relay not connected"}],
        },
        now=NOW,
    )
    lines = render_health(report)
    assert lines[0].startswith("gateway degraded")
    assert "nip17: 4 message(s) pending for 2h (+1 more)" in lines[1]
    assert "nip17" in lines[2] and "degraded" in lines[2]
    assert "nip01" in lines[3] and "no events" in lines[3]
    # The queue gets its own line, and one line per (peer, relay) — not one per wrap.
    assert any("outbox: 10 sent, 0 retryable, 0 at the attempt cap, 1 expired leg(s), "
               "1 message(s) lost" in line for line in lines)
    assert sum("never reached a relay" in line for line in lines) == 1
    assert any(OTHER in line and npub_encode(SENDER) in line for line in lines)
    assert report["verdict"] == "degraded"



# -- the store behind it -----------------------------------------------------


def add(store: Store, mid: str, *, plane: str = "nip17", at: int = NOW,
        blocked: str | None = None, authority: str = "none", reach: str = "immediate") -> None:
    store.add(Inbound(
        id=mid, wrapper_id=f"w-{mid}", sender=SENDER, kind=14, created_at=at,
        content=f"text {mid}", conversation=SENDER, reply_to=None, plane=plane,
        reach=reach, authority=authority, rule="r", why="w", blocked_reason=blocked,
    ), now=at)


def test_the_store_counts_pending_blocked_and_last_event_per_plane(tmp_path):
    with Store(tmp_path / "planes.db", identity="me") as store:
        add(store, "pending", at=NOW - 50)
        add(store, "later", at=NOW - 10)
        add(store, "spam", at=NOW - 20, blocked="not_allowlisted")
        add(store, "group", at=NOW - 30, plane="marmot")
        store.mark_delivered(["later", "group"])

        rows = {entry["plane"]: entry for entry in store.plane_report()}
    assert rows["nip17"]["events"] == 3
    assert rows["nip17"]["pending"] == 1, "only the undelivered, unblocked row waits"
    assert rows["nip17"]["blocked"] == 1
    assert rows["nip17"]["last_event_at"] == NOW - 10
    assert rows["nip17"]["oldest_pending_at"] == NOW - 50
    assert rows["marmot"]["pending"] == 0 and rows["marmot"]["events"] == 1


def test_a_refused_row_is_blocked_not_pending_and_health_reports_no_backlog(tmp_path):
    """A `reach: drop` row carries no `blocked_reason`, but it is still a refusal.

    `stats` always read it that way and `plane_report` did not, so `hng status` said
    "0 pending" while `hng health` said "2 message(s) pending for 10d" about rows no
    code path would ever deliver or replay.
    """
    with Store(tmp_path / "refused.db", identity="me") as store:
        add(store, "refused", at=NOW - 10 * 86400, reach="drop")
        rows = store.plane_report()
        stats = store.stats()
        report = health_report(planes=["nip17"], plane_rows=rows, daemon=True, now=NOW)

    assert rows[0]["pending"] == 0 and rows[0]["blocked"] == 1
    assert stats["pending"] == 0 and stats["blocked"] == 1, "status and health must agree"
    plane = report["planes"]["nip17"]
    assert plane["pending"] == 0 and plane["blocked"] == 1
    assert plane["reasons"] == [], "a refusal is the policy working, not a stuck backlog"
    assert report["verdict"] == "ok"


def test_a_message_settled_stale_is_reported_as_abandoned_not_queued(tmp_path):
    """Settling it out of `pending` must not hide a message nobody delivered."""
    with Store(tmp_path / "abandoned.db", identity="me") as store:
        add(store, "aged", at=NOW - 3 * 3600)
        assert store.settle_stale_pending(120, now=NOW) == 1
        report = health_report(planes=["nip17"], plane_rows=store.plane_report(),
                               daemon=True, now=NOW)

    plane = report["planes"]["nip17"]
    assert plane["pending"] == 0, "nothing will drain it, so it is not queued"
    assert plane["stale"] == 1
    assert plane["reasons"] == [
        "1 message(s) abandoned undelivered: past the replay window"]
    assert report["verdict"] == "degraded", "a message lost after acceptance is a fault"


def test_wraps_are_counted_by_plane_through_their_rumor(tmp_path):
    with Store(tmp_path / "wraps.db", identity="me") as store:
        add(store, "lost", at=NOW - 100)
        add(store, "kept", at=NOW - 100)
        add(store, "sent", at=NOW - 100, plane="marmot")
        store.record_wrap({"id": "lost"}, "lost", SENDER, ["wss://r"], now=NOW - 100)
        store.mark_wrap("lost", "wss://r", ok=False, error="relay said no")
        store.record_wrap({"id": "kept"}, "kept", SENDER, ["wss://r"], now=NOW - 5)
        store.record_wrap({"id": "sent"}, "sent", SENDER, ["wss://r"], now=NOW - 100)
        store.mark_wrap("sent", "wss://r", ok=True)

        assert store.expire_wraps(60, now=NOW) == 1, "only the old failed wrap expires"
        report = store.wrap_report_by_plane()

    assert report["nip17"] == {"expired": 1, "pending": 1}, \
        "an expired wrap is no longer a failed one: the TTL overrides the last status"
    assert report["marmot"] == {"sent": 1}


def test_the_outbox_counts_lost_messages_not_dead_relay_legs(tmp_path):
    """Eighteen dead legs at nos.lol for messages other relays took is not 18 lost DMs."""
    from hermes_nostr_gateway.store import Store

    with Store(tmp_path / "outbox.db", identity="me") as store:
        # One message: taken by `wss://ok`, dead at `nos.lol`.
        add(store, "arrived", at=NOW - 100)
        store.record_wrap({"id": "arrived"}, "arrived", SENDER, ["wss://ok", OTHER],
                          now=NOW - 100)
        store.mark_wrap("arrived", "wss://ok", ok=True)
        store.mark_wrap("arrived", OTHER, ok=False, error="relay not connected")
        # One message: nowhere but `nos.lol`, and that relay never answered.
        add(store, "gone", at=NOW - 100)
        store.record_wrap({"id": "gone"}, "gone", SENDER, [OTHER], now=NOW - 100)
        for _ in range(6):
            store.mark_wrap("gone", OTHER, ok=False, error="relay not connected")

        assert store.expire_wraps(60, now=NOW) == 2, "100s old against a 60s TTL"
        outbox = store.outbox_report(60, now=NOW)

    assert outbox["counts"] == {"sent": 1, "expired": 2}
    assert outbox["expired_legs"] == 2, "legs: one dead leg, one message with no relay"
    assert outbox["lost"] == 1, "only the message no relay took is lost"
    assert outbox["oldest_lost_at"] == NOW - 100
    assert outbox["retryable"] == 0 and outbox["exhausted"] == 0, \
        "an expired leg will not be retried and must not be reported as churn"
    [failure] = outbox["failures"]
    assert (failure["plane"], failure["recipient"], failure["relay"]) == (
        "nip17", SENDER, OTHER)
    assert (failure["legs"], failure["messages"], failure["lost"]) == (2, 2, 1)
    assert failure["expired"] == 2
    assert failure["last_error"] == "relay not connected"
    assert failure["sent_elsewhere"] == 1, \
        "one of the pair's two messages was taken by wss://ok: that is the count a " \
        "renderer needs before it says anything about delivery"


def test_a_never_sent_pair_is_not_reported_as_sent_on_another_relay(tmp_path):
    """`lost == 0` means nothing is lost, never that everything arrived.

    One wrap, one leg, six failed attempts at a dead relay inside the TTL, and a second
    relay configured but never tried: the retry pass will move the message there, so it
    is not lost — but nothing was sent anywhere, and the pair line must not say it was.
    This is the state a daemon-less `hng status` sits in for the whole TTL.
    """
    from hermes_nostr_gateway.health import outbox_lines

    dead, fallback = "wss://dead.example", "wss://ok.example"
    wrap = "w" + "d" * 63
    with Store(tmp_path / "unsent.db", identity="me") as store:
        add(store, "stranded", at=NOW - 600)
        store.record_wrap({"id": wrap, "kind": 1059}, "stranded", SENDER, [dead],
                          now=NOW - 600)
        for _ in range(6):
            store.mark_wrap(wrap, dead, ok=False, error="relay not connected")
        store.db.execute("UPDATE outbound_wraps SET last_attempt = ? WHERE id = ?",
                         (NOW - 600, wrap))
        outbox = store.outbox_report(86400, fallback_relays=[dead, fallback], now=NOW)

    assert outbox["counts"] == {"failed": 1}
    assert outbox["lost"] == 0, "a configured relay still has a turn at it"
    [failure] = outbox["failures"]
    assert (failure["exhausted"], failure["expired"]) == (1, 0)
    assert (failure["messages"], failure["lost"], failure["sent_elsewhere"]) == (1, 0, 0)

    summary, line = outbox_lines(outbox, now=NOW)
    assert "outbox: 0 sent" in summary, "nothing has been sent anywhere yet"
    assert "sent on another relay" not in line, \
        "nothing was sent anywhere: the clause stated a delivery that never happened"
    assert "no message was sent anywhere" in line
    assert "gave up (oldest 10m ago)" in line


def test_a_pair_line_says_what_it_knows_about_delivery_not_what_it_assumes():
    """Three pairs, three facts: all arrived elsewhere, none sent, and a mixture.

    The middle one is the state the old wording lied about. `sent_elsewhere` is the only
    thing that earns the delivery clause; the rest say what is true of a message with no
    `sent` leg anywhere.
    """
    from hermes_nostr_gateway.health import outbox_lines

    def pair(**overrides):
        entry = {"plane": "nip17", "recipient": SENDER, "relay": OTHER, "legs": 2,
                 "messages": 1, "lost": 0, "sent_elsewhere": 1, "expired": 1,
                 "exhausted": 0, "oldest_at": NOW - 600, "last_error": "timeout"}
        entry.update(overrides)
        return entry

    outbox = {
        "counts": {"sent": 3, "expired": 4},
        "retryable": 0, "exhausted": 1, "expired_legs": 4, "lost": 0,
        "oldest_lost_at": None,
        "failures": [
            pair(relay="wss://delivered.example", messages=2, sent_elsewhere=2),
            pair(relay="wss://never-sent.example", messages=1, sent_elsewhere=0,
                 expired=0, exhausted=1),
            pair(relay="wss://mixed.example", messages=2, sent_elsewhere=1),
        ],
    }
    lines = outbox_lines(outbox, now=NOW)
    [delivered] = [line for line in lines if "delivered.example" in line]
    assert delivered.endswith("every message was sent on another relay")
    [never] = [line for line in lines if "never-sent.example" in line]
    assert "sent on another relay" not in never
    assert "no message was sent anywhere" in never
    [mixed] = [line for line in lines if "mixed.example" in line]
    assert "1 of 2 message(s) reached another relay" in mixed
    assert "every message" not in mixed
    assert "the rest were not sent anywhere" in mixed


def test_a_pair_reports_the_error_of_its_latest_attempt_not_its_latest_row(tmp_path):
    """The leg walked last is not the leg answered last: `created_at` is not `last_attempt`.

    Two messages for one peer on one relay, iterated in `created_at` order. The row
    created *first* was attempted most recently, so assigning `last_error` in row order
    keeps the stale one — the fact an operator uses to tell a refusal from a timeout.
    """
    dead = "wss://down.example"
    with Store(tmp_path / "latest.db", identity="me") as store:
        for n, (made, attempted, error) in enumerate([
            (NOW - 300, NOW - 10, "fresh: connection closed"),
            (NOW - 200, NOW - 100, "stale: not attempted since"),
        ]):
            add(store, f"m{n}", at=made)
            store.record_wrap({"id": f"{n:064x}", "kind": 1059}, f"m{n}", SENDER,
                              [dead], now=made)
            store.mark_wrap(f"{n:064x}", dead, ok=False, error=error)
            store.db.execute(
                "UPDATE outbound_wraps SET last_attempt = ? WHERE id = ?",
                (attempted, f"{n:064x}"))
        outbox = store.outbox_report(86400, now=NOW)

    [failure] = outbox["failures"]
    assert failure["messages"] == 2
    assert failure["last_error"] == "fresh: connection closed", \
        "the newest attempt's error, not the error of the row walked last"


def test_a_message_whose_relay_never_connects_moves_to_a_configured_fallback(tmp_path):
    """A relay that never connects must not swallow a message: it is re-offered."""
    import json as _json

    from hermes_nostr_gateway.store import Store

    dead, fallback = "wss://down.example", "wss://ok.example"
    with Store(tmp_path / "fallback.db", identity="me") as store:
        add(store, "stranded", at=NOW - 2 * 86400)
        store.record_wrap({"id": "w" + "a" * 63, "kind": 1059}, "stranded", SENDER,
                          [dead], now=NOW - 2 * 86400)
        store.mark_wrap("w" + "a" * 63, dead, ok=False, error="relay not connected")

        moved = store.retarget_wraps([dead, fallback], ttl_seconds=86400, now=NOW)
        assert moved == {"moved": 1, "expired": 1}, \
            "the dead leg is finished; the message moved to a relay still configured"
        rows = {(row["id"], row["relay"]): dict(row) for row in
                store.db.execute("SELECT * FROM outbound_wraps")}
        assert rows[("w" + "a" * 63, fallback)]["status"] == "pending"
        assert _json.loads(rows[("w" + "a" * 63, fallback)]["event"])["kind"] == 1059, \
            "the same signed wrap is re-offered, never re-wrapped"
        assert rows[("w" + "a" * 63, dead)]["status"] == "expired"

        # The message is not lost: a relay still has a turn at it.
        assert store.outbox_report(86400, fallback_relays=[dead, fallback],
                                   now=NOW)["lost"] == 0
        # One promotion per (message, relay): a second pass adds nothing.
        assert store.retarget_wraps([dead, fallback], ttl_seconds=86400,
                                    now=NOW)["moved"] == 0


def test_a_message_with_no_fallback_left_expires_and_is_reported_with_its_peer(tmp_path):
    from hermes_nostr_gateway.store import Store

    dead = "wss://down.example"
    with Store(tmp_path / "nosave.db", identity="me") as store:
        add(store, "gone", at=NOW - 2 * 86400)
        store.record_wrap({"id": "w" + "b" * 63, "kind": 1059}, "gone", SENDER,
                          [dead], now=NOW - 2 * 86400)
        store.mark_wrap("w" + "b" * 63, dead, ok=False, error="relay not connected")

        assert store.retarget_wraps([dead], ttl_seconds=86400, now=NOW) == {
            "moved": 0, "expired": 1}, "nowhere left to go: the leg expires"
        outbox = store.outbox_report(86400, fallback_relays=[dead], now=NOW)

    assert outbox["lost"] == 1
    assert outbox["oldest_lost_at"] == NOW - 2 * 86400
    [failure] = outbox["failures"]
    assert (failure["relay"], failure["recipient"]) == (dead, SENDER)
    assert failure["lost"] == 1
    assert failure["last_error"] == "relay not connected"


def test_a_wrap_past_its_ttl_is_lost_before_a_sweep_has_renamed_it(tmp_path):
    """With no daemon nothing sweeps: the report must not shrug at a dead queue."""
    from hermes_nostr_gateway.store import Store

    with Store(tmp_path / "stale.db", identity="me") as store:
        add(store, "gone", at=NOW - 2 * 86400)
        store.record_wrap({"id": "w" + "c" * 63, "kind": 1059}, "gone", SENDER,
                          [OTHER], now=NOW - 2 * 86400)
        store.mark_wrap("w" + "c" * 63, OTHER, ok=False, error="timeout")
        outbox = store.outbox_report(86400, now=NOW)
        assert {row["id"]: row["status"] for row in
                store.db.execute("SELECT id, status FROM outbound_wraps")}
    assert outbox["lost"] == 1, "the TTL has passed; the sweep has not run yet"
    assert outbox["oldest_lost_at"] == NOW - 2 * 86400
    assert outbox["expired_legs"] == 1



# -- the socket op -----------------------------------------------------------


async def call(path, *frames):
    reader, writer = await asyncio.open_unix_connection(str(path))
    out = []
    for frame in frames:
        writer.write((json.dumps(frame) + "\n").encode())
        await writer.drain()
        out.append(json.loads(await asyncio.wait_for(reader.readline(), 2)))
    writer.close()
    await writer.wait_closed()
    return out


class HealthHandler:
    def __init__(self, reply: dict):
        self.reply = reply
        self.calls: list[dict] = []

    async def health(self, *, quiet_minutes=None, pending_stale_minutes=None):
        self.calls.append({"quiet_minutes": quiet_minutes,
                           "pending_stale_minutes": pending_stale_minutes})
        return dict(self.reply)


class OldDaemon:
    """A daemon from before this op existed: it has no `health` attribute."""

    async def status(self):
        return {"identity": "me"}


@pytest_asyncio.fixture
async def health_server(tmp_path):
    handler = HealthHandler({"type": "health", "verdict": "ok", "planes": {}})
    srv = SocketServer(tmp_path / "h.sock", handler)
    await srv.start()
    yield srv, handler
    await srv.stop()


async def test_the_health_op_answers_in_one_request(health_server):
    srv, handler = health_server
    replies = await call(srv.path, {"op": "health", "quiet_minutes": 5,
                                    "pending_stale_minutes": 2})
    assert replies[0]["type"] == "health" and replies[0]["verdict"] == "ok"
    assert handler.calls == [{"quiet_minutes": 5, "pending_stale_minutes": 2}]


async def test_a_daemon_without_the_health_op_says_so_by_code(tmp_path):
    srv = SocketServer(tmp_path / "old.sock", OldDaemon())
    await srv.start()
    try:
        replies = await call(srv.path, {"op": "health"})
    finally:
        await srv.stop()
    assert replies[0]["type"] == "error"
    assert replies[0]["code"] == "unsupported", "the cron must not read this as an empty frame"


# -- the assembled gateway ---------------------------------------------------


def gateway_config(tmp_path, *, marmot: bool = False) -> dict:
    import nostr_sdk as sdk

    (tmp_path / "secret.json").write_text(
        json.dumps({"secret_key_hex": sdk.Keys.generate().secret_key().to_hex()}))
    return {
        "identity": {"secret_file": str(tmp_path / "secret.json")},
        "relays": {"read": [], "publish": []},
        "store": str(tmp_path / "gateway.db"),
        "socket": str(tmp_path / "gateway.sock"),
        "groups": {}, "policies": [], "defaults": {},
        "marmot": {"enabled": marmot},
    }


async def test_the_gateways_health_reports_every_attached_plane(tmp_path):
    from hermes_nostr_gateway.gateway import Gateway

    gateway = Gateway(gateway_config(tmp_path), socket_path=tmp_path / "gateway.sock")
    add(gateway.store, "hello", at=int(time.time()) - 60)

    frame = await gateway.health()

    assert frame["type"] == "health"
    assert frame["daemon"] is True
    assert list(frame["planes"]) == ["nip17", "nip04", "nip01", "concord"]
    assert frame["planes"]["nip17"]["pending"] == 1
    assert frame["planes"]["nip01"]["events"] == 0
    assert any("marmot plane not attached" in note for note in frame["notes"])
    assert frame["verdict"] in ("ok", "degraded")
    assert frame["uptime_s"] is None, "a Gateway that never started has no uptime to claim"


# -- the command -------------------------------------------------------------


class StubDaemon(threading.Thread):
    """A one-shot socket server in its own thread, so `hng health` can be run as-is."""

    def __init__(self, path, reply: dict):
        super().__init__(daemon=True)
        self.path = str(path)
        self.reply = reply
        self.requests: list[dict] = []
        if os.path.exists(self.path):
            os.unlink(self.path)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(1)

    def run(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            self.requests.append(json.loads(conn.recv(65536).decode().splitlines()[0]))
            conn.sendall((json.dumps(self.reply) + "\n").encode())
        self._sock.close()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.join(timeout=5)


def config_file(tmp_path, socket_path, *, relays: list[str] | None = None) -> str:
    (tmp_path / "secret.json").write_text(json.dumps({"secret_key_hex": "11" * 32}))
    cfg = {
        "identity": {"secret_file": str(tmp_path / "secret.json")},
        "relays": {"read": relays if relays is not None else [RELAY], "publish": [RELAY]},
        "store": str(tmp_path / "cli.db"),
        "socket": str(socket_path),
        "groups": {}, "policies": [], "defaults": {},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return str(path)


def test_health_asks_the_daemon_once_and_prints_its_frame(tmp_path, capsys):
    path = config_file(tmp_path, tmp_path / "gw.sock")
    reply = health_report(planes=["nip17"], plane_rows=[row("nip17", events=2)],
                          uptime_s=120, now=NOW)
    with StubDaemon(tmp_path / "gw.sock", reply) as daemon:
        assert cli.main(["--config", path, "health", "--json"]) == 0

    out = capsys.readouterr().out
    assert daemon.requests == [{"op": "health", "quiet_minutes": 30,
                               "pending_stale_minutes": 10}], "health was not one call"
    frame = json.loads(out)
    assert frame["type"] == "health" and frame["daemon"] is True
    assert frame["planes"]["nip17"]["events"] == 2


def test_health_check_exits_non_zero_when_degraded(tmp_path):
    path = config_file(tmp_path, tmp_path / "gw.sock")
    reply = health_report(planes=["nip17"],
                          plane_rows=[row("nip17", pending=2,
                                          oldest_pending_at=int(time.time()) - 4 * 3600)])
    with StubDaemon(tmp_path / "gw.sock", reply):
        assert cli.main(["--config", path, "health", "--check"]) == 1

    healthy = health_report(planes=["nip17"])
    with StubDaemon(tmp_path / "gw.sock", healthy):
        assert cli.main(["--config", path, "health", "--check"]) == 0


def test_health_without_a_daemon_answers_from_the_store_and_says_so(tmp_path, capsys):
    path = config_file(tmp_path, tmp_path / "gone.sock")

    assert cli.main(["--config", path, "health"]) == 0
    out = capsys.readouterr().out
    assert "down" in out
    assert "daemon not running" in out
    assert "history, not live state" in out
    assert "nip17" in out

    assert cli.main(["--config", path, "health", "--check"]) == 1
