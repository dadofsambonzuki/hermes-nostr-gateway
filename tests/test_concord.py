"""Concord: key derivation against the NIP-44 vectors, envelopes in both directions,
and the rule that an invite is routed to the plane but never becomes a message."""

from __future__ import annotations

import hashlib
import json
import os

import nostr_sdk as sdk
import pytest

from hermes_nostr_gateway import crypto
from hermes_nostr_gateway.crypto import SdkCrypto
from hermes_nostr_gateway.planes.concord import read as c
from hermes_nostr_gateway.planes.concord import write
from hermes_nostr_gateway.planes.concord.derive import group_key
from hermes_nostr_gateway.planes.concord.plane import ConcordPlane
from hermes_nostr_gateway.planes.nip17 import Nip17Plane
from hermes_nostr_gateway.policy import Policy
from hermes_nostr_gateway.store import Store

# NIP-44 official test vector (v2.get_conversation_key[0]).
NIP44_VECTOR = {
    "sec1": "315e59ff51cb9209768cf7da80791ddcaae56ac9775eb25b6dee1234bc5d2268",
    "pub2": "c2f9d9948dc8c7c38321e4b85c8558872eafa0641cd269db76848a6073e69133",
    "conversation_key": "3dfef0ce2a4d80a25e7a328accf73448ef67096f65f79588e358d9a0eb9013f1",
}

DROP_ALL = {"groups": {}, "policies": [], "defaults": {"reach": "drop", "authority": "none"}}


def make_invite(owner: sdk.Keys, *, channel_id: str | None = None,
                channel_key: str | None = None) -> c.Invite:
    owner_hex = owner.public_key().to_hex()
    salt = os.urandom(32)
    root = os.urandom(32)
    community_id = hashlib.sha256(b"concord/community" + bytes.fromhex(owner_hex) + salt).digest()
    channel_id = channel_id or os.urandom(32).hex()
    bundle = {
        "owner": owner_hex,
        "owner_salt": salt.hex(),
        "community_id": community_id.hex(),
        "community_root": root.hex(),
        "root_epoch": 0,
        "control_pk": os.urandom(32).hex(),
        "name": "Test Community",
        "relays": ["wss://relay.example"],
        "channels": [{"id": channel_id, "key": channel_key or os.urandom(32).hex(),
                      "epoch": 0, "name": "general"}],
    }
    return c.Invite(bundle=bundle, inviter=owner_hex, relay="", wrap_id="w")


def test_conversation_key_matches_the_nip44_vector():
    derived = crypto.nip44_v2_conversation_key(NIP44_VECTOR["sec1"], NIP44_VECTOR["pub2"])
    assert derived.hex() == NIP44_VECTOR["conversation_key"]
    assert len(derived) == 32


def test_conversation_key_is_symmetric():
    one, two = sdk.Keys.generate(), sdk.Keys.generate()
    a = crypto.nip44_v2_conversation_key(one.secret_key().to_hex(), two.public_key().to_hex())
    b = crypto.nip44_v2_conversation_key(two.secret_key().to_hex(), one.public_key().to_hex())
    assert a == b


def test_nip44_round_trip_on_an_arbitrary_pair():
    one, two = sdk.Keys.generate(), sdk.Keys.generate()
    payload = crypto.nip44_encrypt(one.secret_key().to_hex(), two.public_key().to_hex(), "hello")
    assert crypto.nip44_decrypt(two.secret_key().to_hex(), one.public_key().to_hex(),
                                payload) == "hello"


def test_event_id_is_the_bindings():
    author = "aa" * 32
    rumor = crypto.build_rumor(author, "bb" * 32, "same id twice")
    assert rumor["id"] == crypto.event_id(rumor)


def test_verify_bundle_self_certification():
    owner = sdk.Keys.generate()
    invite = make_invite(owner)
    c.verify_bundle(invite.bundle)
    invite.bundle["community_id"] = "00" * 32
    with pytest.raises(c.ConcordError):
        c.verify_bundle(invite.bundle)


def test_group_key_is_deterministic():
    secret = b"root" * 8
    ident = b"id" * 16
    one = group_key("concord/channel", secret, ident, 3)
    two = group_key("concord/channel", secret, ident, 3)
    assert one.pk == two.pk
    assert one.conv_key == two.conv_key
    assert one.encrypt("x") != one.encrypt("x")  # random nonce, same key
    assert one.decrypt(one.encrypt("x")) == "x"


def test_channel_message_round_trips_through_envelope():
    owner = sdk.Keys.generate()
    invite = make_invite(owner)
    channel = invite.bundle["channels"][0]
    built = write.build_channel_message(owner, invite, channel["id"], "hello channel",
                                       channel_key=channel["key"])
    gk = c.channel_keys(invite, channel["id"], channel["key"], 0)
    write.verify_envelope(built, gk)
    opened = c.open_wrap(gk, built["wrap"])
    assert opened["content"] == "hello channel"
    assert opened["pubkey"] == owner.public_key().to_hex()


def test_channel_message_is_readable_as_a_message():
    owner = sdk.Keys.generate()
    invite = make_invite(owner)
    channel = invite.bundle["channels"][0]
    quoted = ("ab" * 32, "cd" * 32)
    built = write.build_channel_message(owner, invite, channel["id"], "read me",
                                       channel_key=channel["key"], quote=quoted)
    gk = c.channel_keys(invite, channel["id"], channel["key"], 0)
    message = c.parse_channel_wrap(gk, built["wrap"], channel["id"])
    assert message is not None
    assert message.text == "read me"
    assert message.author == owner.public_key().to_hex()
    assert message.id == built["rumor"]["id"]
    assert message.quote == quoted


def test_guestbook_join_round_trips():
    owner = sdk.Keys.generate()
    invite = make_invite(owner)
    built = write.build_guestbook_join(owner, invite)
    gk = c.guestbook_key(invite)
    write.verify_envelope(built, gk)
    opened = c.open_wrap(gk, built["wrap"])
    assert opened["kind"] == 3306
    assert opened["content"] == "join"


def test_tampered_seal_fails_verification():
    owner = sdk.Keys.generate()
    invite = make_invite(owner)
    built = write.build_guestbook_join(owner, invite)
    gk = c.guestbook_key(invite)
    built["wrap"]["content"] = gk.encrypt("{}")
    with pytest.raises(c.ConcordError):
        write.verify_envelope(built, gk)


def test_invite_wrapper_is_routed_to_concord_and_stored(tmp_path):
    alice, bob = SdkCrypto(sdk.Keys.generate().secret_key().to_hex()), \
        SdkCrypto(sdk.Keys.generate().secret_key().to_hex())
    invite = make_invite(sdk.Keys.parse(alice.keys.secret_key().to_hex()))
    rumor = crypto.build_rumor(alice.our_pubkey(), bob.our_pubkey(),
                               json.dumps(invite.bundle), kind=3313)
    wrap = alice.wrap(rumor, bob.our_pubkey())

    with Store(tmp_path / "invites.db") as store:
        plane = Nip17Plane(bob, store, Policy(DROP_ALL),
                           on_invite=ConcordPlane(store).handle_invite)
        assert plane.handle("wss://relay.example", wrap) is None
        rows = store.concord_invites()
        assert len(rows) == 1
        assert rows[0]["bundle"]["name"] == "Test Community"
        assert rows[0]["inviter"] == alice.our_pubkey()
        # never a message, never delivered
        assert store.recent(10) == []


def test_a_second_invite_from_the_same_community_is_stored(tmp_path):
    """A re-invite is how a channel grant arrives, so it must not be swallowed.

    The inner rumor is unsigned and carries no id, so keying the row on it gave every
    invite the same empty key and `INSERT OR IGNORE` discarded all but the first.
    """
    alice, bob = SdkCrypto(sdk.Keys.generate().secret_key().to_hex()), \
        SdkCrypto(sdk.Keys.generate().secret_key().to_hex())
    owner = sdk.Keys.parse(alice.keys.secret_key().to_hex())
    first = make_invite(owner)
    second = make_invite(owner)
    # Same community, a second channel granted — the shape of "I added you to Ops".
    # community_id self-certifies owner+owner_salt, so the salt has to match as well.
    second.bundle["owner_salt"] = first.bundle["owner_salt"]
    second.bundle["community_id"] = first.bundle["community_id"]
    second.bundle["channels"] = [*first.bundle["channels"], *second.bundle["channels"]]

    wraps = [alice.wrap(crypto.build_rumor(alice.our_pubkey(), bob.our_pubkey(),
                                           json.dumps(inv.bundle), kind=3313),
                        bob.our_pubkey())
             for inv in (first, second)]

    with Store(tmp_path / "reinvites.db") as store:
        plane = Nip17Plane(bob, store, Policy(DROP_ALL),
                           on_invite=ConcordPlane(store).handle_invite)
        for wrap in wraps:
            assert plane.handle("wss://relay.example", wrap) is None
        # Re-delivery of a wrap already seen is not a second invite.
        assert plane.handle("wss://relay.example", wraps[1]) is None

        rows = store.concord_invites()
        assert len(rows) == 2
        assert {row["id"] for row in rows} == {wrap["id"] for wrap in wraps}
        granted = {ch["id"] for row in rows for ch in row["bundle"]["channels"]}
        assert len(granted) == 2  # the union keeps the first invite's grant


def test_bad_invite_is_not_stored(tmp_path):
    alice, bob = SdkCrypto(sdk.Keys.generate().secret_key().to_hex()), \
        SdkCrypto(sdk.Keys.generate().secret_key().to_hex())
    rumor = crypto.build_rumor(alice.our_pubkey(), bob.our_pubkey(), "{}", kind=3313)
    wrap = alice.wrap(rumor, bob.our_pubkey())

    with Store(tmp_path / "bad.db") as store:
        plane = Nip17Plane(bob, store, Policy(DROP_ALL),
                           on_invite=ConcordPlane(store).handle_invite)
        assert plane.handle("wss://relay.example", wrap) is None
        assert store.concord_invites() == []


async def test_discover_invite_merges_grants_across_a_relay_change(monkeypatch):
    """An owner's relay-set change is the same community: an older invite's channel grant
    still counts when the newest bundle names a different relay list (CORD-02 §6)."""
    keys = sdk.Keys.generate()
    owner = sdk.Keys.generate()
    first = make_invite(owner)
    extra_id = os.urandom(32).hex()
    later = c.Invite(
        bundle=dict(first.bundle,
                    relays=["wss://new.example", "wss://concord.day.ag"],
                    channels=[{"id": extra_id, "key": os.urandom(32).hex(),
                               "epoch": 0, "name": "later"}]),
        inviter=first.inviter, relay="", wrap_id="")
    by_id = {"a" * 64: later.bundle, "b" * 64: first.bundle}

    async def fetch_events(relays, filters, **kwargs):
        return [{"id": "a" * 64, "created_at": 200},
                {"id": "b" * 64, "created_at": 100}]

    def unwrap_gift(_keys, event):
        return {"kind": 3313, "pubkey": first.inviter,
                "content": json.dumps(by_id[event["id"]])}

    monkeypatch.setattr(c, "fetch_events", fetch_events)
    monkeypatch.setattr(c.crypto, "unwrap_gift", unwrap_gift)

    got = await c.discover_invite(keys, ["wss://relay.example"], include_inbox=False)

    assert got is not None
    assert got.relays == ["wss://new.example", "wss://concord.day.ag"]
    assert {ch["id"] for ch in got.bundle["channels"]} == {
        first.bundle["channels"][0]["id"], extra_id}


async def test_load_community_lists_granted_channels_without_the_network(monkeypatch):
    owner = sdk.Keys.generate()
    invite = make_invite(owner)

    async def no_events(relays, filters, **kwargs):
        return []

    monkeypatch.setattr(c, "fetch_events", no_events)
    community = await c.load_community(invite)
    assert community.name == "Test Community"
    assert [ch.id for ch in community.channels] == [invite.bundle["channels"][0]["id"]]
