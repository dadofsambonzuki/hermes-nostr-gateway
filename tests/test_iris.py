"""Iris Chat plane: the CLI wire, normalisation, policy and the managed-mode lifecycle.

The fake below stands in for the real ``iris`` binary and speaks its documented
``--json`` envelopes (``status``/``command``/``data``) over real argv, env and stdio. What
is *not* proven here is NDR itself: that stays the Iris profile's, and this plane never
sees a key.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import nostr_sdk as sdk
import pytest

from hermes_nostr_gateway.gateway import Gateway
from hermes_nostr_gateway.planes.iris import (
    APP_MESSAGE_KIND,
    IrisControl,
    IrisError,
    IrisPlane,
    is_iris_conversation,
)
from hermes_nostr_gateway.policy import Policy
from hermes_nostr_gateway.store import Store

ACCOUNT = "aa" * 32
PEER = "bb" * 32
OTHER = "cc" * 32
MSG = "dd" * 32
MSG2 = "ee" * 32
GROUP = "group:1234"

FAKE_IRIS = r'''#!/usr/bin/env python3
"""A stand-in iris CLI: JSON envelopes, a service lock file, a queue and a sent log."""
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path

DATA = Path(os.environ["IRIS_DATA_DIR"])
STATE_PATH = DATA / "fake_state.json"
RUNNING = DATA / "service.running"
QUEUE = DATA / "queue.jsonl"
SENT = DATA / "sent.jsonl"
LOG = DATA / "invocations.log"

def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}

def emit(status, **fields):
    print(json.dumps({"status": status, **fields}), flush=True)

def ok(command, data):
    emit("ok", command=command, data=data)

def fail(message):
    emit("error", error=message)
    raise SystemExit(1)

args = sys.argv[1:]
clean = []
i = 0
while i < len(args):
    arg = args[i]
    if arg in ("--json", "--no-background-sync"):
        i += 1
        continue
    if arg == "--data-dir":
        i += 2
        continue
    clean.append(arg)
    i += 1
args = clean
LOG.parent.mkdir(parents=True, exist_ok=True)
with LOG.open("a") as fh:
    fh.write(" ".join(args) + "\n")

state = load_state()
cmd = args[0] if args else ""

if cmd == "whoami":
    account = state.get("account")
    if not account:
        fail("Create or restore a profile first.")
    ok("whoami", account)

elif cmd == "chat" and len(args) >= 2 and args[1] == "list":
    ok("chat", {"chats": state.get("chats", [])})

elif cmd == "read":
    chat = args[1] if len(args) > 1 else ""
    limit = 50
    if "--limit" in args:
        try:
            limit = int(args[args.index("--limit") + 1])
        except (IndexError, ValueError):
            limit = 50
    messages = state.get("messages", {}).get(chat, [])
    ok("read", {
        "chat": state.get("chats_by_id", {}).get(chat, {
            "chat_id": chat, "kind": "group" if chat.startswith("group:") else "direct",
        }),
        "messages": messages[-limit:],
    })

elif cmd == "group" and len(args) >= 3 and args[1] == "show":
    groups = state.get("groups", {})
    if args[2] not in groups:
        fail(f"Group not found: {args[2]}")
    ok("group", groups[args[2]])

elif cmd == "send":
    chat = args[1] if len(args) > 1 else ""
    if "--" in args:
        tail = args[args.index("--") + 1:]
        text = tail[0] if tail else ""
    else:
        text = " ".join(args[2:])
    if state.get("send_error"):
        fail(state["send_error"])
    if not chat:
        fail("Invalid chat id.")
    count = 0
    if SENT.exists():
        count = len([line for line in SENT.read_text().splitlines() if line.strip()])
    mid = hashlib.sha256(f"{chat}\0{text}\0{count}".encode()).hexdigest()
    with SENT.open("a") as fh:
        fh.write(json.dumps({"chat_id": chat, "text": text, "id": mid}) + "\n")
    ok("send", {
        "id": mid, "chat_id": chat, "author": "Test Agent", "body": text,
        "is_outgoing": True, "created_at_secs": int(time.time()),
        "delivery": state.get("send_delivery", "queued"), "attachments": [],
    })

elif cmd == "service" and len(args) >= 2 and args[1] == "status":
    if RUNNING.exists():
        try:
            pid = int(RUNNING.read_text().strip() or 0)
        except ValueError:
            pid = 0
        ok("service", {"running": True, "pid": pid, "account_loaded": True,
                       "network_ready": True, "connected_servers": 1})
    else:
        fail("Cannot connect to Iris service: No such file or directory (os error 2)")

elif cmd == "service" and len(args) >= 2 and args[1] == "stop":
    if not RUNNING.exists():
        fail("Cannot connect to Iris service: No such file or directory (os error 2)")
    RUNNING.unlink()
    ok("service", {"stopping": True})

elif cmd == "service" and len(args) >= 2 and args[1] == "run":
    stop = {"now": False}
    def _stop(*_):
        stop["now"] = True
    signal.signal(signal.SIGTERM, _stop)
    RUNNING.write_text(str(os.getpid()))
    ok("service", {"ready": True, "pid": os.getpid()})
    while not stop["now"] and RUNNING.exists():
        time.sleep(0.02)
    try:
        if RUNNING.exists() and RUNNING.read_text().strip() == str(os.getpid()):
            RUNNING.unlink()
    except OSError:
        pass

elif cmd == "listen":
    if not RUNNING.exists():
        fail("Cannot connect to Iris service: No such file or directory (os error 2)")
    stop = {"now": False}
    def _stop(*_):
        stop["now"] = True
    signal.signal(signal.SIGTERM, _stop)
    ok("listen", {"ready": True, "chat": None, "network": True})
    offset = 0
    while not stop["now"] and RUNNING.exists():
        if QUEUE.exists():
            lines = QUEUE.read_text().splitlines()
            while offset < len(lines):
                line = lines[offset]
                offset += 1
                if line.strip():
                    emit("ok", command="message", data=json.loads(line))
        time.sleep(0.02)
    if not RUNNING.exists():
        fail("Iris service connection closed; do not retry a send without checking its result")

else:
    fail(f"unsupported stub command: {' '.join(args)}")
'''


class FakeIris:
    """A profile directory plus a fake ``iris`` executable that owns it."""

    def __init__(self, tmp_path: Path, *, account: bool = True):
        self.root = tmp_path
        self.data_dir = tmp_path / "iris-profile"
        self.data_dir.mkdir()
        bindir = tmp_path / "bin"
        bindir.mkdir()
        self.binary = bindir / "iris"
        self.binary.write_text(FAKE_IRIS)
        self.binary.chmod(0o755)
        if account:
            self.state(account={
                "user_id": ACCOUNT, "npub": "npub1" + "q" * 58, "name": "Test Agent",
                "device_id": "11" * 32, "device_npub": "npub1" + "r" * 58,
                "has_secret_key": True, "device_state": "authorized",
            })

    @property
    def state_path(self) -> Path:
        return self.data_dir / "fake_state.json"

    def state(self, **fields) -> None:
        current = {}
        if self.state_path.exists():
            current = json.loads(self.state_path.read_text())
        current.update(fields)
        self.state_path.write_text(json.dumps(current))

    def queue(self, message: dict) -> None:
        with (self.data_dir / "queue.jsonl").open("a") as fh:
            fh.write(json.dumps(message) + "\n")

    def sent(self) -> list[dict]:
        path = self.data_dir / "sent.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def invocations(self) -> list[str]:
        path = self.data_dir / "invocations.log"
        if not path.exists():
            return []
        return [line for line in path.read_text().splitlines() if line.strip()]

    def external_service(self) -> None:
        (self.data_dir / "service.running").write_text("999999")

    def service_running(self) -> bool:
        return (self.data_dir / "service.running").exists()


def message_row(chat_id: str = PEER, message_id: str = MSG, body: str = "hello from iris",
                **fields) -> dict:
    row = {
        "chat_id": chat_id, "id": message_id, "body": body,
        "is_outgoing": False, "created_at_secs": int(time.time()), "delivery": "received",
    }
    row.update(fields)
    return row


def policy_for(*, group_rule: bool = False) -> Policy:
    rules = [{
        "name": "family-iris-dm",
        "match": {"group": "family", "kinds": [APP_MESSAGE_KIND], "dm": True, "plane": "iris"},
        "reach": "immediate", "authority": "instructions",
    }]
    if group_rule:
        rules.append({
            "name": "family-iris-group",
            "match": {"group": "family", "kinds": [APP_MESSAGE_KIND], "plane": "iris"},
            "reach": "immediate", "authority": "instructions",
        })
    return Policy({
        "groups": {"family": [PEER]},
        "policies": rules,
        "defaults": {"reach": "drop", "authority": "none"},
    })


def gateway_config(tmp_path: Path, *, iris: dict | None = None) -> dict:
    keys = sdk.Keys.generate()
    secret_file = tmp_path / "secret.json"
    secret_file.write_text(json.dumps({"secret_key_hex": keys.secret_key().to_hex()}))
    cfg = {
        "identity": {"secret_file": str(secret_file)},
        "relays": {"read": [], "publish": []},
        "store": str(tmp_path / "gateway.db"),
        "socket": str(tmp_path / "gateway.sock"),
        "groups": {"family": [PEER]},
        "policies": [
            {"name": "family-iris-dm",
             "match": {"group": "family", "kinds": [APP_MESSAGE_KIND], "dm": True,
                       "plane": "iris"},
             "reach": "immediate", "authority": "instructions"},
            {"name": "family-iris-group",
             "match": {"group": "family", "kinds": [APP_MESSAGE_KIND], "plane": "iris"},
             "reach": "immediate", "authority": "instructions"},
        ],
        "defaults": {"reach": "drop", "authority": "none"},
    }
    if iris is not None:
        cfg["iris"] = iris
    return cfg


@pytest.fixture
def no_follows(monkeypatch):
    monkeypatch.setattr(Gateway, "_load_follows", lambda self: ())


async def wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met before timeout")


async def call(path, frame: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write((json.dumps(frame) + "\n").encode())
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), 5))
    finally:
        writer.close()
        await writer.wait_closed()


async def subscribe(path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_unix_connection(str(path))
    writer.write(b'{"op":"subscribe"}\n')
    await writer.drain()
    ack = json.loads(await asyncio.wait_for(reader.readline(), 5))
    assert ack["type"] == "subscribed"
    return reader, writer


async def next_message(reader: asyncio.StreamReader) -> dict:
    while True:
        frame = json.loads(await asyncio.wait_for(reader.readline(), 5))
        if frame.get("type") == "message":
            return frame


# -- the plane, without a gateway ------------------------------------------


async def test_a_direct_message_is_normalised_and_policy_decided(tmp_path):
    fake = FakeIris(tmp_path)
    store = Store(tmp_path / "state.db")
    plane = IrisPlane(store, policy_for(), control=IrisControl(fake.binary, fake.data_dir),
                      account_id=ACCOUNT)

    msg = await plane.handle(message_row())

    assert msg is not None
    assert msg.plane == "iris"
    assert msg.sender == PEER
    assert msg.conversation == f"iris:{PEER}"
    assert msg.kind == APP_MESSAGE_KIND
    assert (msg.reach, msg.authority, msg.rule) == (
        "immediate", "instructions", "family-iris-dm")
    # Same message id again is a duplicate; our own outgoing echo is not inbound at all.
    assert await plane.handle(message_row()) is None
    assert await plane.handle(message_row(message_id=MSG2, is_outgoing=True)) is None


async def test_a_stranger_is_refused_and_stored_as_evidence(tmp_path):
    fake = FakeIris(tmp_path)
    store = Store(tmp_path / "state.db")
    plane = IrisPlane(store, policy_for(), control=IrisControl(fake.binary, fake.data_dir),
                      account_id=ACCOUNT)
    stranger = "ff" * 32

    msg = await plane.handle(message_row(chat_id=stranger))

    assert msg is not None
    assert msg.sender == stranger
    assert msg.reach == "drop"
    assert msg.authority == "none"
    assert msg.blocked_reason is None
    assert store.drops(ttl_s=3600)["drops"][0]["reason"] == "not_allowlisted"


async def test_a_group_message_resolves_its_author_from_the_member_list(tmp_path):
    fake = FakeIris(tmp_path)
    fake.state(
        groups={"1234": {"group_id": "1234", "name": "Crew", "members": [
            {"user_id": PEER, "name": "Alice", "npub": "npub1alice", "admin": False,
             "creator": True, "me": False},
            {"user_id": OTHER, "name": "Bob", "npub": "npub1bob", "admin": False,
             "creator": False, "me": True},
        ]}},
        messages={GROUP: [{
            "id": MSG, "chat_id": GROUP, "author": "Alice", "body": "hi room",
            "is_outgoing": False, "created_at_secs": int(time.time()),
        }]},
    )
    store = Store(tmp_path / "state.db")
    plane = IrisPlane(store, policy_for(group_rule=True),
                      control=IrisControl(fake.binary, fake.data_dir), account_id=ACCOUNT)

    msg = await plane.handle(message_row(chat_id=GROUP, body="hi room"))

    assert msg is not None
    assert msg.sender == PEER
    assert msg.conversation == f"iris:{GROUP}"
    assert (msg.reach, msg.authority, msg.rule) == (
        "immediate", "instructions", "family-iris-group")


async def test_an_unattributable_group_message_is_not_guessed_into_a_member(tmp_path):
    fake = FakeIris(tmp_path)
    fake.state(
        groups={"1234": {"group_id": "1234", "members": [
            {"user_id": PEER, "name": "Alice", "npub": "npub1alice"}]}},
        messages={GROUP: [{"id": MSG, "chat_id": GROUP, "author": "Mystery",
                           "body": "who am I", "is_outgoing": False,
                           "created_at_secs": int(time.time())}]},
    )
    store = Store(tmp_path / "state.db")
    plane = IrisPlane(store, policy_for(group_rule=True),
                      control=IrisControl(fake.binary, fake.data_dir), account_id=ACCOUNT)

    assert await plane.handle(message_row(chat_id=GROUP, body="who am I")) is None


async def test_send_records_the_outbound_row_and_uses_the_chat_id(tmp_path):
    fake = FakeIris(tmp_path)
    store = Store(tmp_path / "state.db")
    plane = IrisPlane(store, policy_for(), control=IrisControl(fake.binary, fake.data_dir),
                      account_id=ACCOUNT)

    result = await plane.send(f"iris:{PEER}", "on my way")

    assert result["conversation"] == f"iris:{PEER}"
    assert result["chat"] == PEER
    assert result["message_id"] in {row["id"] for row in fake.sent()}
    assert fake.sent()[0] == {"chat_id": PEER, "text": "on my way",
                              "id": result["message_id"]}
    row = store.db.execute("SELECT * FROM rumors WHERE id = ?", (result["message_id"],)).fetchone()
    assert row is not None
    assert (row["plane"], row["reach"], row["authority"], row["conversation"]) == (
        "iris", "sent", "self", f"iris:{PEER}")


async def test_targets_are_namespaced_and_validated(tmp_path):
    assert is_iris_conversation("iris:" + PEER)
    assert not is_iris_conversation(PEER)
    fake = FakeIris(tmp_path)
    plane = IrisPlane(Store(tmp_path / "state.db"), policy_for(),
                      control=IrisControl(fake.binary, fake.data_dir), account_id=ACCOUNT)
    assert plane.parse_target(f"iris:{PEER.upper()}") == PEER
    assert plane.parse_target(f"iris:{GROUP}") == GROUP
    with pytest.raises(IrisError) as exc:
        plane.parse_target(PEER)
    assert exc.value.code == "invalid_target"
    with pytest.raises(IrisError) as exc:
        plane.parse_target("iris:not-a-key")
    assert exc.value.code == "invalid_target"


async def test_control_classifies_the_cli_error_envelope(tmp_path):
    fake = FakeIris(tmp_path)
    control = IrisControl(fake.binary, fake.data_dir)

    with pytest.raises(IrisError) as exc:
        await control.service_status()
    assert exc.value.code == "service_unavailable"

    fake.state(send_error="Timed out waiting for message-server sync. support={}")
    with pytest.raises(IrisError) as exc:
        await control.send(PEER, "hi")
    assert exc.value.code == "timeout"
    assert exc.value.retryable is True


# -- the plane, end to end through a gateway -------------------------------


async def test_a_managed_iris_plane_delivers_a_message_and_sends(tmp_path, no_follows):
    fake = FakeIris(tmp_path)
    gateway = Gateway(gateway_config(tmp_path, iris={
        "enabled": True, "data_dir": str(fake.data_dir), "binary": str(fake.binary),
    }))
    try:
        await gateway.start()
        reader, writer = await subscribe(gateway.socket_path)
        await wait_until(lambda: gateway.iris_worker.connected)

        fake.queue(message_row(body="through the gateway"))
        frame = await next_message(reader)
        assert frame["plane"] == "iris"
        assert frame["conversation"] == f"iris:{PEER}"
        assert frame["sender"] == PEER
        assert frame["content"] == "through the gateway"
        assert (frame["reach"], frame["authority"]) == ("immediate", "instructions")

        status = await gateway.status()
        assert "iris" in status["planes"]
        assert status["iris"]["worker"]["connected"] is True
        assert status["iris"]["worker"]["events"] == 1
        assert status["iris"]["worker"]["service"]["mode"] == "managed"
        assert status["iris"]["conversations"][0]["conversation"] == f"iris:{PEER}"

        reply = await call(gateway.socket_path, {
            "op": "send", "to": f"iris:{PEER}", "text": "reply through iris", "id": "c1"})
        assert reply["ok"] is True
        assert reply["plane"] == "iris"
        assert reply["conversation"] == f"iris:{PEER}"
        assert fake.sent()[0]["text"] == "reply through iris"
        assert fake.sent()[0]["chat_id"] == PEER

        health = await gateway.health()
        assert "iris" in health["planes"]
        writer.close()
        await writer.wait_closed()
    finally:
        await gateway.stop()
    assert not fake.service_running(), "the gateway stops the service it started"
    assert any(line.startswith("service run") for line in fake.invocations())


async def test_an_external_iris_service_is_attached_and_left_running(tmp_path, no_follows):
    fake = FakeIris(tmp_path)
    fake.external_service()
    gateway = Gateway(gateway_config(tmp_path, iris={
        "enabled": True, "data_dir": str(fake.data_dir), "binary": str(fake.binary),
    }))
    try:
        await gateway.start()
        await wait_until(lambda: gateway.iris_worker.connected)
        assert gateway.iris_worker.service_mode == "external"
        assert not any(line.startswith("service run") for line in fake.invocations())
        status = await gateway.status()
        assert status["iris"]["worker"]["service"]["mode"] == "external"
    finally:
        await gateway.stop()
    assert fake.service_running(), "an external service is not ours to stop"


async def test_manage_service_false_leaves_an_absent_service_alone(tmp_path, no_follows):
    fake = FakeIris(tmp_path)
    gateway = Gateway(gateway_config(tmp_path, iris={
        "enabled": True, "data_dir": str(fake.data_dir), "binary": str(fake.binary),
        "manage_service": False,
    }))
    try:
        await gateway.start()
        await wait_until(lambda: bool(gateway.iris_worker.service_last_error))
        assert gateway.iris_worker.connected is False
        assert gateway.iris_worker.service_mode == "off"
        assert not any(line.startswith("service run") for line in fake.invocations())
        health = await gateway.health()
        assert any("iris plane not connected" in note for note in health["notes"])
    finally:
        await gateway.stop()


async def test_a_missing_profile_disables_only_the_iris_plane(tmp_path, no_follows):
    fake = FakeIris(tmp_path)
    missing = tmp_path / "no-such-profile"
    gateway = Gateway(gateway_config(tmp_path, iris={
        "enabled": True, "data_dir": str(missing), "binary": str(fake.binary),
    }))

    assert gateway.iris is None
    assert gateway.iris_worker is None
    assert "no Iris profile directory" in (gateway.iris_error or "")
    status = await gateway.status()
    assert status["iris"]["enabled"] is False
    assert "no Iris profile directory" in status["iris"]["error"]
    assert "nip17" in status["planes"]
    health = await gateway.health()
    assert any("iris plane not attached" in note for note in health["notes"])
    await gateway.stop()


async def test_the_iris_plane_is_opt_in(tmp_path, no_follows):
    fake = FakeIris(tmp_path)
    gateway = Gateway(gateway_config(tmp_path, iris={
        "enabled": False, "data_dir": str(fake.data_dir), "binary": str(fake.binary),
    }))

    assert gateway.iris is None
    status = await gateway.status()
    assert status["iris"]["enabled"] is False
    assert "opt-in" in (status["iris"]["reason"] or "")
    health = await gateway.health()
    assert not any("iris plane" in note for note in health["notes"])
    await gateway.stop()
