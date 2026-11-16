"""A permitted destination must survive the restart that used to forget it.

`_may_address()` allows the home chat, a nominated control chat, and a peer that has
written here — and the third set lived only in memory. So a scheduled report addressed to
a Concord room (`concord:<community>:<channel>`, which can never be a DM-shaped home chat)
was refused from every cron tick until a human posted in that room *after* the boot: the
job reported `ok`, the ledger row said `delivered=False`, and nothing arrived.

This file pins the durable half: the same rule ("this wrote to us"), carried across a
restart, expiring, bounded, and never widened by a bad state file.
"""

from __future__ import annotations

import json
import logging
import os

import pytest

from adapter_harness import load_adapter

adapter = load_adapter("nostr_adapter_peer_memory")

ROOM = "concord:" + "ab" * 32 + ":" + "cd" * 32
PEER = "ef" * 32
DAY = 24 * 60 * 60


@pytest.fixture
def path(tmp_path):
    return tmp_path / "peers.json"


def memory(path, **kwargs):
    return adapter.PeerMemory(path, **kwargs)


# -- the restart case (the whole point) --------------------------------------


def test_a_peer_survives_a_restart(path):
    first = memory(path)
    assert first.add(ROOM) is True

    second = memory(path)  # what the next process boot does
    assert ROOM in second
    assert second.values() == {ROOM}


def test_an_adapter_addresses_a_room_restored_from_disk(path):
    memory(path).add(ROOM)

    inst = object.__new__(adapter.NostrGatewayAdapter)
    inst._peer_memory = memory(path)
    inst._peers = inst._peer_memory.values()

    assert inst._may_address(ROOM) is True


class _Config:
    """The platform config the adapter reads. Only ``extra`` matters to these paths."""

    extra: dict = {}


def test_a_booted_adapter_reads_the_peer_file(path, monkeypatch):
    """The wiring itself: ``__init__`` seeds ``_peers`` from the file on disk.

    The tests above hand-wire ``_peer_memory``/``_peers`` onto ``object.__new__`` instances,
    so none of them executes the seeding line and a booted adapter that never read the file
    would still pass them. This one builds the real adapter, which is the half of the fix a
    restart actually exercises.
    """
    memory(path).add(ROOM)  # what the previous process left behind
    monkeypatch.setenv("NOSTR_PEERS_FILE", str(path))

    inst = adapter.NostrGatewayAdapter(_Config())

    assert inst._peers == {ROOM}
    assert inst._may_address(ROOM) is True
    assert inst._may_address(PEER) is False


def test_a_destination_that_never_wrote_is_still_refused(path):
    memory(path).add(PEER)

    inst = object.__new__(adapter.NostrGatewayAdapter)
    inst._peer_memory = memory(path)
    inst._peers = inst._peer_memory.values()

    assert inst._may_address(ROOM) is False
    assert inst._may_address("") is False


def test_remembering_a_peer_writes_it_for_the_next_process(path):
    inst = object.__new__(adapter.NostrGatewayAdapter)
    inst._peer_memory = memory(path)
    inst._peers = set()

    inst._remember_peer(ROOM.upper())  # case is normalised, not preserved
    inst._remember_peer(ROOM)          # second write is a no-op

    payload = json.loads(path.read_text())
    assert list(payload["peers"]) == [ROOM]
    assert ROOM in adapter.PeerMemory(path)


# -- ageing and size --------------------------------------------------------


def test_an_expired_peer_is_pruned_on_load(path):
    now = 1_000_000.0
    path.write_text(json.dumps({"version": 1, "peers": {
        ROOM: now - 31 * DAY,
        PEER: now - 1 * DAY,
    }}))

    restored = memory(path, clock=lambda: now)
    assert ROOM not in restored
    assert PEER in restored


def test_a_ttl_of_zero_disables_expiry(path):
    now = 1_000_000.0
    path.write_text(json.dumps({"version": 1, "peers": {ROOM: now - 400 * DAY}}))

    assert ROOM in memory(path, ttl_s=0, clock=lambda: now)


def test_the_cap_keeps_the_newest(path):
    now = 1_000_000.0
    peers = {f"peer-{i}": now - i for i in range(6)}
    path.write_text(json.dumps({"version": 1, "peers": peers}))

    restored = memory(path, limit=3, clock=lambda: now)
    assert restored.values() == {"peer-0", "peer-1", "peer-2"}


# -- a bad state file is never permission -----------------------------------


@pytest.mark.parametrize("content", [
    "",
    "not json",
    "[]",
    '{"version": 1}',
    '{"version": 1, "peers": []}',
    '{"peers": {"' + ROOM + '": "yesterday"}}',
])
def test_a_bad_state_file_reads_as_empty(path, content):
    path.write_text(content)
    restored = memory(path)
    assert len(restored) == 0


def test_an_unreadable_state_file_reads_as_empty(path, caplog):
    path.write_text(json.dumps({"version": 1, "peers": {ROOM: 1.0}}))
    os.chmod(path, 0o000)
    try:
        if os.access(path, os.R_OK):  # root opens a 000 file regardless; nothing to prove here
            pytest.skip("this process can read a 000 file, so the read cannot fail")
        with caplog.at_level(logging.WARNING):
            restored = memory(path)
    finally:
        os.chmod(path, 0o600)
    assert len(restored) == 0
    assert any("unreadable" in rec.message for rec in caplog.records)


# -- the file itself --------------------------------------------------------


def test_the_file_is_private_and_leaves_no_temp_behind(path):
    memory(path).add(PEER)

    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert list(path.parent.glob("*.tmp")) == []
    payload = json.loads(path.read_text())
    assert payload["version"] == 1
    assert list(payload["peers"]) == [PEER]


def test_a_read_only_state_directory_does_not_break_sending(path, caplog):
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o500)
    try:
        if os.access(path.parent, os.W_OK):  # root writes into a 0o500 directory regardless
            pytest.skip("this process can write into a read-only directory, so the write cannot fail")
        restored = memory(path)
        with caplog.at_level(logging.WARNING):
            assert restored.add(PEER) is True
    finally:
        os.chmod(path.parent, 0o700)

    # The rule still holds for this process; only durability is lost.
    assert PEER in restored
    assert not path.exists()
    assert any("could not persist" in rec.message for rec in caplog.records)


# -- where the file is ------------------------------------------------------


def test_the_state_path_defaults_under_hermes_home(tmp_path, monkeypatch):
    monkeypatch.delenv("NOSTR_PEERS_FILE", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))

    resolved = adapter.peers_state_path(object())
    assert resolved == tmp_path / "hermes" / "state" / "nostr-adapter-peers.json"


def test_the_platform_config_can_name_the_file(tmp_path, monkeypatch):
    # The environment wins over `extra` (an operator override), so clear the isolation
    # variable the suite sets before proving the config route.
    monkeypatch.delenv("NOSTR_PEERS_FILE", raising=False)

    class Config:
        extra = {"peers_file": str(tmp_path / "named.json")}

    assert adapter.peers_state_path(Config()) == tmp_path / "named.json"
