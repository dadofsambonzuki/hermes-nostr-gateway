"""`hng send` / `hng listen` must behave like the daemon on the wire.

Both commands are what replaced the phase-0 wrapper, so they inherit its rules: a
subscription is `#p`-scoped and authenticated as the identity (never as nak's machine
key), and a send is durable before it is attempted.
"""

from __future__ import annotations

import json
import time

import nostr_sdk as sdk
import yaml

from hermes_nostr_gateway import cli
from hermes_nostr_gateway.store import Inbound, Store


def make_config(tmp_path) -> tuple[str, str]:
    secret = sdk.Keys.generate().secret_key().to_hex()
    (tmp_path / "secret.json").write_text(json.dumps({"secret_key_hex": secret}))
    cfg = {
        "identity": {"secret_file": str(tmp_path / "secret.json")},
        "relays": {"read": ["wss://relay.example"], "publish": ["wss://relay.example"]},
        "store": str(tmp_path / "cli.db"),
        "groups": {}, "policies": [], "defaults": {},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return str(path), secret


def test_listen_is_scoped_to_our_inbox_and_signed_as_us(tmp_path, monkeypatch):
    path, secret = make_config(tmp_path)
    me = sdk.Keys.parse(secret).public_key().to_hex()
    captured = []

    async def fake_stream(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(cli, "stream_events", fake_stream)
    assert cli.main(["--config", path, "listen"]) == 0

    assert captured, "listen started no streams"
    for call in captured:
        assert call["p_tag"] == me, "subscription is not `#p`-scoped to us"
        assert call["secret"] == secret, "the stream would read as an anonymous client"


def test_listen_groups_relays_by_their_pinned_kind_set(tmp_path, monkeypatch):
    """A REQ is all-or-nothing at the relay, so a pinned kind set gets its own stream."""
    path, _ = make_config(tmp_path)
    cfg = yaml.safe_load(open(path))
    cfg["relays"]["read"] = ["wss://relay.example", "wss://relay.two.example",
                             {"url": "wss://relay.pinned.example", "kinds": [1059, 4]}]
    open(path, "w").write(yaml.safe_dump(cfg))

    captured = []

    async def fake_stream(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(cli, "stream_events", fake_stream)
    assert cli.main(["--config", path, "listen"]) == 0

    assert {tuple(call["kinds"]): call["relays"] for call in captured} == {
        (1059,): ["wss://relay.example", "wss://relay.two.example"],
        (1059, 4): ["wss://relay.pinned.example"],
    }


def test_listen_once_reads_each_relay_with_a_p_scoped_filter(tmp_path, monkeypatch):
    path, secret = make_config(tmp_path)
    me = sdk.Keys.parse(secret).public_key().to_hex()
    calls = []

    def fake_fetch(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(cli, "fetch_many_blocking", fake_fetch)
    assert cli.main(["--config", path, "listen", "--once", "--limit", "5"]) == 0

    assert [call["relays"] for call in calls] == [["wss://relay.example"]]
    assert calls[0]["kinds"] == (1059,)
    assert calls[0]["p_tag"] == me and calls[0]["secret"] == secret
    assert calls[0]["limit"] == 5


def test_drops_command_shows_why_and_when_and_filters(tmp_path, capsys):
    """`hng drops` is how an operator sees a refusal without opening sqlite."""
    path, _ = make_config(tmp_path)
    now = int(time.time())
    peer = "aa" * 32
    store = Store(tmp_path / "cli.db")
    for ident, plane, reason, why in (
        ("r1", "nip17", "rate_limited", "per-sender rate limit exceeded"),
        ("r2", "nip01", None, "no rule matched"),
    ):
        assert store.add(Inbound(
            id=ident, wrapper_id="w" + ident, sender=peer, kind=14, created_at=now,
            content=f"refused {ident}", conversation=peer, reply_to=None, plane=plane,
            reach="drop", authority="none", rule="defaults", why=why,
            blocked_reason=reason,
        ), now=now)
    store.close()

    assert cli.main(["--config", path, "drops"]) == 0
    out = capsys.readouterr().out
    assert "2 drop(s)" in out
    assert "rate_limited" in out and "per-sender rate limit exceeded" in out
    assert "not_allowlisted" in out and "no rule matched" in out

    assert cli.main(["--config", path, "drops", "--plane", "nip01"]) == 0
    filtered = capsys.readouterr().out
    assert "1 drop(s)" in filtered and "not_allowlisted" in filtered
    assert "rate_limited" not in filtered


def test_drops_json_carries_the_remedy_for_each_live_refusal(tmp_path, capsys):
    """`--json` is what a cron reads, so the reason has to arrive with what to do about it."""
    import json

    path, _ = make_config(tmp_path)
    now = int(time.time())
    peer = "aa" * 32
    store = Store(tmp_path / "cli.db")
    for ident, reason, why in (
        ("r1", "route_key_missing", "the route's key variable is not set"),
        ("r2", None, "no rule matched"),
    ):
        assert store.add(Inbound(
            id=ident, wrapper_id="w" + ident, sender=peer, kind=14, created_at=now,
            content=f"refused {ident}", conversation=peer, reply_to=None, plane="nip17",
            reach="drop", authority="none", rule="defaults", why=why,
            blocked_reason=reason,
        ), now=now)
    store.close()

    assert cli.main(["--config", path, "drops", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["next"].startswith("2 live refusal(s): ")
    assert "not final" in payload["next"], "a route gap is re-offered, not final"
    by_reason = {row["reason"]: row for row in payload["drops"]}
    assert "not final" in by_reason["route_key_missing"]["fix"]
    assert "add a rule" in by_reason["not_allowlisted"]["fix"]


def test_send_publishes_with_the_identity_secret(tmp_path, monkeypatch):
    path, secret = make_config(tmp_path)
    peer = sdk.Keys.generate().public_key().to_hex()
    calls = []

    def fake_publish(event, relays, secret=None):
        calls.append({"event": event, "relays": list(relays), "secret": secret})
        return {relay: (True, None) for relay in relays}

    monkeypatch.setattr(cli, "publish", fake_publish)
    monkeypatch.setattr(cli, "recipient_relays", lambda cfg, peer: ["wss://relay.example"])

    assert cli.main(["--config", path, "send", "--to", peer, "--text", "hello"]) == 0
    assert len(calls) == 2, "expected the peer copy and the self-copy"
    assert all(call["secret"] == secret for call in calls), "NIP-42 would sign as the wrong key"
    for call in calls:
        assert call["event"]["kind"] == 1059

    store = Store(tmp_path / "cli.db")
    rows = store.recent(5)
    assert rows and rows[0]["authority"] == "self" and rows[0]["content"] == "hello"
    assert store.pending_wraps() == [], "successful sends left retryable wraps behind"
    store.close()


def test_send_keeps_a_failed_wrap_for_the_retry_loop(tmp_path, monkeypatch):
    path, _ = make_config(tmp_path)
    peer = sdk.Keys.generate().public_key().to_hex()

    def half_failing(event, relays, secret=None):
        return {"wss://relay.example": (True, None), "wss://down.example": (False, "503")}

    monkeypatch.setattr(cli, "publish", half_failing)
    monkeypatch.setattr(
        cli, "recipient_relays", lambda cfg, peer: ["wss://relay.example", "wss://down.example"])

    assert cli.main(["--config", path, "send", "--to", peer, "--text", "retry me"]) == 0

    store = Store(tmp_path / "cli.db")
    pending = store.pending_wraps()
    assert {row["relay"] for row in pending} == {"wss://down.example"}
    # The stored event is the signed wrap, so a retry republishes the same id (spec §7).
    assert json.loads(pending[0]["event"])["kind"] == 1059
    store.close()


def test_ngit_reconcile_parses_and_refuses_an_unmapped_channel(tmp_path, capsys):
    """The subcommand exists and its wiring refuses before touching a relay or a board.

    A full reconcile needs a checkout, an `ngit` binary and relays; what this pins is that
    `hng ngit reconcile --channel ...` reaches the same preflight `ngit sync` does, with the
    same exit code -- the one thing a cron line or an operator's habit can get wrong.
    """
    path, _ = make_config(tmp_path)
    cfg = yaml.safe_load(open(path))
    cfg["ngit"] = {"assignee": "default"}
    open(path, "w").write(yaml.safe_dump(cfg))

    assert cli.main(["--config", path, "ngit", "reconcile",
                     "--channel", f"concord:{'0' * 64}:{'1' * 64}", "--dry-run"]) == 2
    assert "no concord.projects entry maps" in capsys.readouterr().err


def test_status_and_health_report_the_same_outbox_split(tmp_path, capsys):
    """The two commands must never disagree about whether a queue is draining.

    `health` and `status` both read `store.outbox_report()`, so this pins the wiring: an
    expired message is reported as expired (with its age), not as pending, in both — and
    in the same words, because the lines come from one renderer.
    """
    path, _ = make_config(tmp_path)
    cfg = yaml.safe_load(open(path))
    cfg["retry"] = {"ttl_hours": 24}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    peer, dead = "ab" * 32, "wss://relay.example"
    store = Store(tmp_path / "cli.db")
    now = int(time.time())
    store.record_wrap({"id": "e" * 64, "kind": 1059}, "rumor-1", peer, [dead],
                      now=now - 30 * 3600)
    for _ in range(6):
        store.mark_wrap("e" * 64, dead, ok=False, error="relay not connected")
    store.close()

    assert cli.main(["--config", path, "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert cli.main(["--config", path, "health", "--json"]) == 0
    health = json.loads(capsys.readouterr().out)

    assert status["outbox"] == health["outbox"]
    assert health["outbox"]["lost"] == 1, "the only configured relay never answered"
    assert health["outbox"]["retryable"] == 0, "six attempts spent: not retryable churn"
    assert health["outbox"]["oldest_lost_at"] == now - 30 * 3600

    line = ("outbox: 0 sent, 0 retryable, 0 at the attempt cap, 1 expired leg(s), "
            "1 message(s) lost")
    assert cli.main(["--config", path, "status"]) == 0
    assert line in capsys.readouterr().out
    assert cli.main(["--config", path, "health"]) == 0
    assert line in capsys.readouterr().out
