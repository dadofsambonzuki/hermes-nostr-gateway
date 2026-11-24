"""A reply that arrives inside a Concord thread is answered inside that thread.

The read path has always seen the pointer — a NIP-22 kind-1111 comment carries its
thread's root in uppercase `E` — but the send path dropped it: every channel answer was a
flat kind 9. These tests hold both halves. The plane stores the *root* (not the parent, so
an answer to a reply answers the one thread), and the gateway publishes the answer as a
kind-1111 comment naming the same root, which is the shape a Concord client buckets.

A message that was not a reply stays flat: a thread is never invented under the nearest
looking event, and `concord.threads.reply: false` makes every answer flat on purpose.

Comment tags are built here the way Armada builds them (`buildConcordCommentTags`):
uppercase `K`/`E`/`P` inherited from the thread's root, lowercase `k`/`e`/`p` naming the
message answered. All ids are rumor ids, never wrap ids.
"""

from __future__ import annotations

import json
import time

import nostr_sdk as sdk
import pytest

from hermes_nostr_gateway import crypto
from hermes_nostr_gateway.gateway import Gateway, concord_thread_replies
from hermes_nostr_gateway.planes.concord import channels as ch
from hermes_nostr_gateway.planes.concord import read as c
from hermes_nostr_gateway.planes.concord import write
from hermes_nostr_gateway.planes.concord.plane import ChannelReaction, ConcordPlane
from hermes_nostr_gateway.policy import Policy
from hermes_nostr_gateway.store import Inbound, Store
from test_concord_channels import CHANNEL_ID, make_invite, policy_for, room_channel
from test_concord_reply import captured_publish

RELAY = "wss://relay.example"


def _gateway(tmp_path, identity: sdk.Keys, *, concord: dict | None = None) -> Gateway:
    secret_file = tmp_path / "identity.json"
    secret_file.write_text(json.dumps({"secret_key_hex": identity.secret_key().to_hex()}))
    return Gateway({
        "identity": {"secret_file": str(secret_file)},
        "relays": {"read": [], "publish": []},
        "store": str(tmp_path / "gateway.db"),
        "socket": str(tmp_path / "gateway.sock"),
        "groups": {}, "policies": [], "defaults": {},
        "concord": concord or {},
        "marmot": {"enabled": False, "hermes_platform": False},
    }, socket_path=tmp_path / "gateway.sock")


@pytest.fixture
def no_follows(monkeypatch):
    # Contact-list discovery shells out; these tests are the send path, not the bootstrap.
    monkeypatch.setattr(Gateway, "_load_follows", lambda self: ())


def _wrap(author: sdk.Keys, invite: c.Invite, channel: c.Channel, *,
          kind: int = 9, content: str = "", tags: list[list[str]] | None = None) -> dict:
    """Seal one channel rumor as a member's client would."""
    gk = c.channel_keys(invite, channel.id, channel.key, channel.epoch)
    rumor = {
        "kind": kind,
        "pubkey": author.public_key().to_hex(),
        "content": content,
        "tags": list(tags or []),
        "created_at": int(time.time()),
    }
    rumor["id"] = crypto.event_id(rumor)
    return write._seal_and_wrap(rumor, gk, author)


def _comment_tags(*, root: str, root_author: str, parent: str, parent_author: str,
                  parent_kind: int = 9) -> list[list[str]]:
    """NIP-22 tags a thread reply carries, in the order Armada writes them."""
    return [["K", "9"], ["E", root, "", root_author], ["P", root_author],
            ["k", str(parent_kind)], ["e", parent, "", parent_author],
            ["p", parent_author]]


def _read(plane: ConcordPlane, wrap: dict, policy: Policy,
          me: sdk.Keys) -> Inbound | ChannelReaction | None:
    return plane.handle_channel(RELAY, wrap, policy, me_hex=me.public_key().to_hex(),
                                me_npub=me.public_key().to_bech32())


def _thread(gateway: Gateway, invite: c.Invite, channel: c.Channel, author: sdk.Keys,
            me: sdk.Keys) -> tuple[Policy, Inbound, Inbound]:
    """Read a root message and one thread reply into the store, as a member wrote them.

    Returns `(policy, root frame, reply frame)`. The reply is a direct answer to the root,
    which is the common shape: its `E` and `e` both name the root.
    """
    author_hex = author.public_key().to_hex()
    policy = policy_for(author_hex)
    root_wrap = write.build_channel_message(
        author, invite, channel.id, "root question",
        channel_key=channel.key, epoch=channel.epoch)["wrap"]
    root = _read(gateway.concord, root_wrap, policy, me)
    assert root is not None and root.reply_to is None

    reply_wrap = _wrap(author, invite, channel, kind=1111, content="replying in the thread",
                       tags=_comment_tags(root=root.id, root_author=author_hex,
                                          parent=root.id, parent_author=author_hex,
                                          parent_kind=9))
    reply = _read(gateway.concord, reply_wrap, policy, me)
    assert reply is not None
    return policy, root, reply


def _opened(gateway: Gateway, invite: c.Invite, channel: c.Channel, chat: str, sent: dict,
            index: int = -1) -> dict:
    """The rumor inside the last wrap the send path published."""
    _, stream = gateway.concord.channel_for_conversation(chat)
    return c.open_wrap(ch.stream_key(invite, stream, channel.key), sent["events"][index])


THREAD_TAGS = ("K", "E", "P", "k", "e", "p")


def _thread_tags(tags: list[list[str]]) -> list[list[str]]:
    return [tag for tag in tags if tag and tag[0] in THREAD_TAGS]


# ── the setting ─────────────────────────────────────────────────────────────

def test_the_thread_setting_defaults_on_and_reads_the_words():
    assert concord_thread_replies(None) is True
    assert concord_thread_replies({}) is True
    assert concord_thread_replies({"reply": True}) is True
    assert concord_thread_replies({"reply": False}) is False
    # A quoted YAML value must not read as on: `"false"` is a truthy string.
    assert concord_thread_replies({"reply": "false"}) is False
    assert concord_thread_replies({"reply": "no"}) is False
    assert concord_thread_replies({"reply": "true"}) is True
    # Anything else keeps the default rather than refusing to boot over a chat preference.
    assert concord_thread_replies({"reply": "sometimes"}) is True
    assert concord_thread_replies("nonsense") is True


def test_one_block_carries_both_features(tmp_path, no_follows):
    """The documented `concord.threads` block starts a gateway with both features read.

    `reply` decides how an answer is published and the session keys decide which session
    answers. A strict parser on either side would reject the other feature's key, so the
    block is only valid if the combined example boots.
    """
    me = sdk.Keys.generate()
    gateway = _gateway(tmp_path, me, concord={"threads": {
        "reply": True, "session": "thread", "seed": 20, "idle_hours": 72,
        "channels": {CHANNEL_ID: "thread"}}})
    try:
        assert gateway.concord.reply_in_thread is True
        assert gateway.concord.threads.enabled(channel_id=CHANNEL_ID)
        assert gateway.thread_settings.seed == 20
        assert gateway.thread_settings.channels == {CHANNEL_ID: "thread"}
    finally:
        gateway.store.close()


# ── the send path ───────────────────────────────────────────────────────────

async def test_a_threaded_message_is_answered_in_its_thread(tmp_path, monkeypatch,
                                                            no_follows):
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me)
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        gateway.concord.set_streams(invite, [channel],
                                    {nathan_hex, me.public_key().to_hex()})
        _, root, reply = _thread(gateway, invite, channel, nathan, me)
        # The plane hands the frame the thread's root, which is what an answer must name.
        assert reply.kind == 1111
        assert reply.reply_to == root.id

        frame = await gateway.send(to=chat, text="answering in the thread",
                                   reply_to=reply.id)
        assert frame["ok"] is True, frame

        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 1111
        assert ["K", "9"] in opened["tags"]
        assert ["E", root.id, "", nathan_hex] in opened["tags"]
        assert ["P", nathan_hex] in opened["tags"]
        assert ["k", "1111"] in opened["tags"]
        assert ["e", reply.id, "", nathan_hex] in opened["tags"]
        assert ["p", nathan_hex] in opened["tags"]
        # A thread reply is not an inline quote; a client drops a `q` from a comment.
        assert [tag for tag in opened["tags"] if tag[0] == "q"] == []

        # The row keeps the thread's root, so answering *this* message resolves the same
        # thread instead of nesting another one under it.
        row = gateway.store.rumor(frame["message_id"])
        assert row["kind"] == 1111 and row["reply_to"] == root.id
    finally:
        gateway.store.close()


async def test_a_flat_message_is_answered_flat(tmp_path, monkeypatch, no_follows):
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me)
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        gateway.concord.set_streams(invite, [channel],
                                    {nathan_hex, me.public_key().to_hex()})
        root_wrap = write.build_channel_message(
            nathan, invite, channel.id, "flat question",
            channel_key=channel.key, epoch=channel.epoch)["wrap"]
        root = _read(gateway.concord, root_wrap, policy_for(nathan_hex), me)
        assert root is not None and root.reply_to is None

        frame = await gateway.send(to=chat, text="flat answer", reply_to=root.id)
        assert frame["ok"] is True, frame

        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 9
        assert _thread_tags(opened["tags"]) == [], "a flat message must not be threaded"
        # It is still an inline answer, which is what a `q` says — not a thread.
        assert [tag for tag in opened["tags"] if tag[0] == "q"] == [
            ["q", root.wrapper_id, "", nathan_hex]]
        assert gateway.store.rumor(frame["message_id"])["reply_to"] == root.id
    finally:
        gateway.store.close()


async def test_a_reply_to_a_reply_still_names_the_thread_root(tmp_path, monkeypatch,
                                                              no_follows):
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me)
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        gateway.concord.set_streams(invite, [channel],
                                    {nathan_hex, me.public_key().to_hex()})
        policy, root, first = _thread(gateway, invite, channel, nathan, me)

        # A second reply, answering the first one: NIP-22 keeps the root in `E` and puts
        # the parent in `e`. A reader that only took `e` would mirror under `first`.
        second_wrap = _wrap(nathan, invite, channel, kind=1111, content="answering the answer",
                            tags=_comment_tags(root=root.id, root_author=nathan_hex,
                                               parent=first.id, parent_author=nathan_hex,
                                               parent_kind=1111))
        second = _read(gateway.concord, second_wrap, policy, me)
        assert second is not None
        assert second.reply_to == root.id, "the frame must name the root, not the parent"

        frame = await gateway.send(to=chat, text="answering the second one",
                                   reply_to=second.id)
        assert frame["ok"] is True, frame

        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 1111
        assert ["E", root.id, "", nathan_hex] in opened["tags"]
        assert ["E", first.id, "", nathan_hex] not in opened["tags"]
        assert ["e", second.id, "", nathan_hex] in opened["tags"]
        assert ["k", "1111"] in opened["tags"]
    finally:
        gateway.store.close()


async def test_a_comment_stored_with_its_parent_still_finds_the_root(tmp_path, monkeypatch,
                                                                    no_follows):
    """A comment read before frames carried the root recorded its parent.

    The send path follows that pointer to the real root instead of nesting a second thread
    under the parent — and refuses to answer in a thread whose root it cannot find.
    """
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me)
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    now = int(time.time())
    try:
        gateway.concord.set_streams(invite, [channel],
                                    {nathan_hex, me.public_key().to_hex()})
        gateway.store.add(Inbound(
            id="aa" * 32, wrapper_id="ba" * 32, sender=nathan_hex, kind=9, created_at=now - 30,
            content="root", conversation=chat, reply_to=None, plane="concord",
            reach="immediate", authority="instructions", rule="family", why="mention"))
        gateway.store.add(Inbound(
            id="bb" * 32, wrapper_id="bc" * 32, sender=nathan_hex, kind=1111,
            created_at=now - 20, content="first", conversation=chat, reply_to="aa" * 32,
            plane="concord", reach="immediate", authority="instructions", rule="family",
            why="mention"))
        # The pre-fix shape: the second comment stored the message it answered, not the root.
        gateway.store.add(Inbound(
            id="cc" * 32, wrapper_id="be" * 32, sender=nathan_hex, kind=1111,
            created_at=now - 10, content="second", conversation=chat, reply_to="bb" * 32,
            plane="concord", reach="immediate", authority="instructions", rule="family",
            why="mention"))
        await gateway.store.flush()

        frame = await gateway.send(to=chat, text="still one thread", reply_to="cc" * 32)
        assert frame["ok"] is True, frame
        opened = _opened(gateway, invite, channel, chat, sent)
        assert ["E", "aa" * 32, "", nathan_hex] in opened["tags"]
        assert ["e", "cc" * 32, "", nathan_hex] in opened["tags"]

        # A comment whose recorded parent is itself is no thread at all: no invented root.
        gateway.store.add(Inbound(
            id="dd" * 32, wrapper_id="ca" * 32, sender=nathan_hex, kind=1111,
            created_at=now - 5, content="orphan", conversation=chat, reply_to="dd" * 32,
            plane="concord", reach="immediate", authority="instructions", rule="family",
            why="mention"))
        await gateway.store.flush()
        flat = await gateway.send(to=chat, text="flat then", reply_to="dd" * 32)
        assert flat["ok"] is True, flat
        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 9
        assert _thread_tags(opened["tags"]) == []
    finally:
        gateway.store.close()


async def test_the_thread_setting_off_answers_flat(tmp_path, monkeypatch, no_follows):
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me, concord={"threads": {"reply": False}})
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        assert gateway.concord.reply_in_thread is False
        gateway.concord.set_streams(invite, [channel],
                                    {nathan_hex, me.public_key().to_hex()})
        _, root, reply = _thread(gateway, invite, channel, nathan, me)
        assert reply.reply_to == root.id

        frame = await gateway.send(to=chat, text="flat by configuration",
                                   reply_to=reply.id)
        assert frame["ok"] is True, frame

        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 9
        assert _thread_tags(opened["tags"]) == [], "the setting off must not thread answers"
        assert gateway.store.rumor(frame["message_id"])["kind"] == 9
    finally:
        gateway.store.close()


async def test_the_threaded_answer_reads_back_as_part_of_the_same_thread(
        tmp_path, monkeypatch, no_follows):
    """The published comment survives the read path a fresh daemon would use.

    `verify_envelope` only proves the wrap is self-consistent. This reads it back with a
    new store and a new plane, so the check is that the answer decrypts and carries the
    root — not that the builder agrees with itself.
    """
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    me_hex = me.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me)
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        gateway.concord.set_streams(invite, [channel], {nathan_hex, me_hex})
        _, root, reply = _thread(gateway, invite, channel, nathan, me)
        frame = await gateway.send(to=chat, text="round trip", reply_to=reply.id)
        assert frame["ok"] is True, frame

        wrap = sent["events"][-1]
        with Store(tmp_path / "reader.db") as reader_store:
            reader = ConcordPlane(reader_store)
            reader.set_streams(invite, [channel], {nathan_hex, me_hex})
            read_back = reader.handle_channel(
                RELAY, wrap, policy_for(me_hex), me_hex=nathan_hex,
                me_npub=nathan.public_key().to_bech32())
            assert read_back is not None, "the answer did not decrypt with the read key"
            assert read_back.kind == 1111
            assert read_back.content == "round trip"
            assert read_back.reply_to == root.id
            assert read_back.conversation == chat
    finally:
        gateway.store.close()


# ── the two features compose ────────────────────────────────────────────────

async def test_a_reply_to_the_agents_answer_stays_in_the_one_thread_session(
        tmp_path, monkeypatch, no_follows):
    """A threaded answer is a comment *and* the session the thread already had.

    Master's send path publishes a kind-1111 comment naming the thread root; this branch
    stamps the outbound row so the next reply resolves the same thread. Keying on the
    parent's wrap instead of `thread.root` would open a second session for one thread —
    the defect class the session feature exists to prevent, one layer up.
    """
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    me_hex = me.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me, concord={
        "threads": {"channels": {CHANNEL_ID: "thread"}}})
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        gateway.concord.set_streams(invite, [channel], {nathan_hex, me_hex})
        policy, root, reply = _thread(gateway, invite, channel, nathan, me)
        # The inbound reply opened a thread session of its own in a thread-mode room.
        assert reply.thread_session
        assert reply.thread_root == root.wrapper_id

        frame = await gateway.send(to=chat, text="answering in the thread",
                                   reply_to=reply.id)
        assert frame["ok"] is True, frame

        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 1111
        assert ["E", root.id, "", nathan_hex] in opened["tags"]
        answer = gateway.store.rumor(frame["message_id"])
        assert answer["thread_session"] == reply.thread_session
        assert answer["thread_root"] == reply.thread_root
        assert answer["reply_to"] == root.id

        # A comment stored before this room opted in: `reply_to` names the root, but the
        # row carries no `thread_root` stamp. The answer must key on the comment's root
        # (`thread.root`), not on the parent wrap it was stored under — that wrap resolves
        # to no session, and the first reply to the answer would open a second one.
        gateway.store.add(Inbound(
            id="cc" * 32, wrapper_id="dd" * 32, sender=nathan_hex, kind=1111,
            created_at=int(time.time()) - 5, content="before the opt-in",
            conversation=chat, reply_to=root.id, plane="concord",
            reach="immediate", authority="instructions", rule="family", why="mention"))
        await gateway.store.flush()
        legacy = await gateway.send(to=chat, text="still the same thread",
                                    reply_to="cc" * 32)
        assert legacy["ok"] is True, legacy
        legacy_row = gateway.store.rumor(legacy["message_id"])
        assert legacy_row is not None
        assert legacy_row["thread_session"] == reply.thread_session
        assert legacy_row["thread_root"] == reply.thread_root

        # A further reply to the agent's answer, shaped the way Armada writes it: `E` names
        # the thread root, `e` the message answered (our answer's rumor id).
        further_wrap = _wrap(
            nathan, invite, channel, kind=1111, content="one more",
            tags=_comment_tags(root=root.id, root_author=nathan_hex,
                               parent=frame["message_id"], parent_author=me_hex,
                               parent_kind=1111))
        further = _read(gateway.concord, further_wrap, policy, me)
        assert further is not None
        assert further.thread_root == reply.thread_root
        assert further.thread_session == reply.thread_session, (
            "a reply to the agent's answer opened a second session for one thread")
    finally:
        gateway.store.close()


async def test_reply_off_keeps_the_threads_session(tmp_path, monkeypatch, no_follows):
    """`reply: false` changes how the answer is published, not which session answered."""
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    nathan_hex = nathan.public_key().to_hex()
    invite = make_invite(nathan_hex)
    channel = room_channel(invite)
    sent = captured_publish(monkeypatch)
    gateway = _gateway(tmp_path, me, concord={
        "threads": {"reply": False, "channels": {CHANNEL_ID: "thread"}}})
    chat = ch.chat_id(invite.community_id.hex(), CHANNEL_ID)
    try:
        gateway.concord.set_streams(invite, [channel],
                                    {nathan_hex, me.public_key().to_hex()})
        _, root, reply = _thread(gateway, invite, channel, nathan, me)
        assert reply.thread_session, "the session posture is independent of the reply shape"

        frame = await gateway.send(to=chat, text="flat by configuration",
                                   reply_to=reply.id)
        assert frame["ok"] is True, frame
        opened = _opened(gateway, invite, channel, chat, sent)
        assert opened["kind"] == 9, "reply: false must not publish a threaded answer"

        answer = gateway.store.rumor(frame["message_id"])
        assert answer["thread_session"] == reply.thread_session
        assert answer["thread_root"] == reply.thread_root
    finally:
        gateway.store.close()
