"""Public replies: a mention is answered in public, in the thread that asked.

The bug this closes is a silence with two causes. A public note naming the identity reached
the agent as a turn, and the answer then fell into the DM branch — `nip01.handle` stored the
literal conversation `mention`, `hex_of` handed it back unchanged and the wrap build failed —
so the daemon saw the question and nothing was ever published. A NIP-22 comment naming the
identity was not read at all: kind 1111 was not in `MENTION_KINDS`, so `.filter()` never
asked for it.

Everything below is a rule the card states and this file keeps: the answer is public and in
the right thread, the two shapes carry the tags their NIP names, only a trusted npub is
answered, a bot peer never is, a root the ngit bridge owns is left to the bridge, and the
daemon's own reply is not a mention of itself.
"""

import json
import time
from pathlib import Path

import pytest
import yaml
from nostr_sdk import Keys

from hermes_nostr_gateway import public_reply
from hermes_nostr_gateway.crypto import verify_event
from hermes_nostr_gateway.gateway import Gateway
from hermes_nostr_gateway.planes.nip01 import MENTION_KINDS, Nip01Plane
from hermes_nostr_gateway.policy import Policy
from hermes_nostr_gateway.store import Inbound, Store

ME = "aa" * 32
FRIEND = "bb" * 32
STRANGER = "cc" * 32
BOT = "dd" * 32
ROOT_AUTHOR = "ee" * 32

RELAY = "wss://relay.example"

#: One rule set for the plane tests: a mention from anyone in `friends` is immediate, a
#: stranger's mention digests, and nothing else matches. The publish gate is control's, not
#: this — so a stranger can be *heard* here and still never *answered*.
CFG = {
    "groups": {"friends": [FRIEND]},
    "policies": [
        {"name": "friend-mentions", "match": {"group": "friends", "kinds": [1, 1111],
                                              "mention": True},
         "reach": "immediate", "authority": "instructions"},
        {"name": "any-mentions", "match": {"group": "any", "kinds": [1, 1111], "mention": True},
         "reach": "digest(15m)", "authority": "none"},
    ],
    "defaults": {"reach": "drop", "authority": "none"},
}


class FakePublisher:
    """The publish transport, recording what would have gone on the wire."""

    def __init__(self, *, ok: bool = True, error: str = "blocked: no"):
        self.events: list[dict] = []
        self.ok = ok
        self.error = error
        self.warmed: list[list[str]] = []

    async def publish(self, event: dict, relays):
        self.events.append(event)
        return {relay: (self.ok, None if self.ok else self.error) for relay in relays}

    async def warm(self, relays):
        self.warmed.append(list(relays))

    async def aclose(self):
        return None

    def stats(self):
        return {"mode": "fake", "published": len(self.events)}


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "t.db")


def plane(store) -> Nip01Plane:
    return Nip01Plane(store, Policy(CFG), ME)


def note(pubkey=FRIEND, *, ident="note-1", p=ME, content="hey @holly, what's the plan?"):
    return {"id": ident, "pubkey": pubkey, "kind": 1, "created_at": int(time.time()),
            "content": content, "tags": [["p", p]] if p else []}


def comment(pubkey=FRIEND, *, ident="comment-1", root="friend-note", root_kind=1,
            root_author=ROOT_AUTHOR, parent=None, p=ME, content="a question for you"):
    """A NIP-22 comment: uppercase root, lowercase parent (NIP-22's own split)."""
    parent = parent or root
    tags = [["K", str(root_kind)], ["E", root, "", root_author], ["P", root_author],
            ["k", str(root_kind)], ["e", parent, "", root_author]]
    if p:
        tags.append(["p", p])
    return {"id": ident, "pubkey": pubkey, "kind": 1111, "created_at": int(time.time()),
            "content": content, "tags": tags}


def gateway_for(tmp_path, *, trusted=(FRIEND,), policies=None, groups=None):
    secret = tmp_path / "identity.json"
    secret.write_text(json.dumps({"secret_key_hex": Keys.generate().secret_key().to_hex()}))
    cfg = {
        "identity": {"secret_file": str(secret)},
        "relays": {"read": [], "publish": [RELAY]},
        "store": str(tmp_path / "gateway.db"),
        "socket": str(tmp_path / "gateway.sock"),
        "groups": groups if groups is not None else CFG["groups"],
        "policies": policies if policies is not None else CFG["policies"],
        "defaults": CFG["defaults"],
        "control": {"trusted_npubs": list(trusted)},
        "marmot": {"enabled": False, "hermes_platform": False},
    }
    gw = Gateway(cfg, socket_path=tmp_path / "gateway.sock")
    gw.publisher = FakePublisher()
    return gw


# ── the read side: both kinds arrive, and a thread has an address ────────────


def test_the_mention_subscription_asks_for_notes_and_comments():
    assert MENTION_KINDS == {1, 1111}


def test_a_note_mention_is_stored_under_its_own_thread(store):
    msg = plane(store).handle(RELAY, note(FRIEND, ident="note-7"))
    assert msg is not None
    assert msg.conversation == "nip01:note-7"
    assert msg.why.endswith("mention")


def test_a_comment_records_its_root_as_well_as_its_parent(store):
    """The answer needs both: `E`/`K`/`P` for the thread, `e`/`k`/`p` for the message."""
    msg = plane(store).handle(RELAY, comment(FRIEND, ident="c1", root="root-1", root_kind=1,
                                             root_author=ROOT_AUTHOR))
    assert msg is not None
    assert (msg.conversation, msg.reply_to) == ("nip01:root-1", "root-1")
    assert (msg.root_kind, msg.root_author) == (1, ROOT_AUTHOR)


def test_a_comment_that_does_not_mention_us_is_ignored(store):
    """A comment is addressed, not published: there is no `feed:` reason for one."""
    assert plane(store).handle(RELAY, comment(FRIEND, p=None)) is None


def test_a_comment_on_a_root_the_bridge_owns_creates_no_turn(store):
    """The review bot's verdicts p-tag maintainers: the bridge answers those, not a turn."""
    store.ngit_link_save("ngit:repo", 1618, "pr-root", state="signalled")
    msg = plane(store).handle(RELAY, comment(FRIEND, root="pr-root", root_kind=1618,
                                             root_author=ROOT_AUTHOR))
    assert msg is None
    assert store.rumor("comment-1") is None, "a skipped comment leaves no row"


def test_a_comment_on_an_unlinked_root_is_still_read(store):
    msg = plane(store).handle(RELAY, comment(FRIEND, root="not-a-repo", root_kind=30023))
    assert msg is not None


def test_our_own_note_is_not_a_mention(store):
    assert plane(store).handle(RELAY, note(ME, ident="mine", p=ME)) is None


# ── the write side: a public answer in the thread that asked ────────────────


async def test_the_frame_the_adapter_gets_names_the_thread(tmp_path):
    """The seam that matters: what Hermes echoes back as `to` is the thread, not a person."""
    gw = gateway_for(tmp_path)
    try:
        msg = gw.nip01.handle(RELAY, comment(FRIEND, ident="c1", root="note-4", p=gw.me))
        frame = gw.frame_for(msg)

        assert frame["type"] == "message"
        assert frame["conversation"] == "nip01:note-4"
        assert (frame["plane"], frame["reply_to"]) == ("nip01", "note-4")
        assert frame["reach"] == "immediate"
    finally:
        gw.store.close()


async def test_a_trusted_mention_is_answered_in_the_note(tmp_path):
    gw = gateway_for(tmp_path)
    try:
        msg = gw.nip01.handle(RELAY, note(FRIEND, ident="note-1", p=gw.me))
        frame = await gw.send(to=msg.conversation, text="here is the plan", reply_to=msg.id)

        assert frame["ok"] is True, frame.get("error")
        assert len(gw.publisher.events) == 1, "exactly one public reply"
        event = gw.publisher.events[0]
        assert event["kind"] == 1
        assert event["pubkey"] == gw.me
        assert verify_event(event), "the published bytes are a signed, verifiable event"
        assert event["id"] == frame["message_id"]
        tags = [list(tag) for tag in event["tags"]]
        assert ["e", "note-1", "", "", "root"] in tags
        assert ["e", "note-1", "", "", "reply"] in tags
        assert ["p", FRIEND] in tags
        assert not any(tag[0] in ("q", "E", "K") for tag in tags)

        row = gw.store.rumor(frame["message_id"])
        assert row["conversation"] == "nip01:note-1"
        assert row["plane"] == "nip01"
        assert row["reach"] == "sent"
        assert row["delivered_at"] is not None
    finally:
        gw.store.close()


async def test_a_trusted_comment_is_answered_with_a_comment_in_its_thread(tmp_path):
    gw = gateway_for(tmp_path)
    try:
        msg = gw.nip01.handle(RELAY, comment(FRIEND, ident="c1", root="note-9", p=gw.me,
                                             root_kind=1, root_author=ROOT_AUTHOR,
                                             parent="note-9"))
        frame = await gw.send(to=msg.conversation, text="answering the comment",
                             reply_to=msg.id)

        assert frame["ok"] is True, frame.get("error")
        event = gw.publisher.events[0]
        assert event["kind"] == 1111
        tags = [list(tag) for tag in event["tags"]]
        assert ["K", "1"] in tags
        assert ["E", "note-9", "", ROOT_AUTHOR] in tags
        assert ["P", ROOT_AUTHOR] in tags
        assert ["k", "1111"] in tags
        assert ["e", "c1", "", FRIEND] in tags
        assert ["p", FRIEND] in tags

        row = gw.store.rumor(frame["message_id"])
        assert (row["conversation"], row["kind"]) == ("nip01:note-9", 1111)
        assert (row["root_kind"], row["root_author"]) == (1, ROOT_AUTHOR)
        assert row["delivered_at"] is not None
    finally:
        gw.store.close()


async def test_an_untrusted_mention_publishes_nothing(tmp_path):
    """Reach and trust are two decisions: a rule may let a stranger be heard, never answered."""
    gw = gateway_for(tmp_path, trusted=())
    try:
        msg = gw.nip01.handle(RELAY, note(STRANGER, ident="n-stranger", p=gw.me))
        assert msg is not None and msg.reach == "digest"
        frame = await gw.send(to=msg.conversation, text="hello?", reply_to=msg.id)

        assert frame["ok"] is False
        assert "not a trusted npub" in frame["error"]
        assert gw.publisher.events == []
    finally:
        gw.store.close()


async def test_a_bot_peers_comment_is_never_answered(tmp_path):
    """Even trusted, a bot is not answered: the loop rule is not something trust overrides."""
    gw = gateway_for(tmp_path, trusted=(BOT,))
    try:
        gw.store.record_profile(pubkey=BOT, is_bot=True)
        msg = gw.nip01.handle(RELAY, comment(BOT, ident="bot-c", root="note-3", p=gw.me))
        frame = await gw.send(to=msg.conversation, text="loop", reply_to=msg.id)

        assert frame["ok"] is False
        assert "bot peer" in frame["error"]
        assert gw.publisher.events == []
    finally:
        gw.store.close()


async def test_a_comment_with_no_recorded_root_is_not_answered(tmp_path):
    """A comment whose root was never recorded has no thread to answer in."""
    gw = gateway_for(tmp_path)
    try:
        gw.store.add(_note_row("orphan", kind=1111, reply_to=None))
        frame = await gw.send(to="nip01:whatever", text="hello", reply_to="orphan")

        assert frame["ok"] is False
        assert gw.publisher.events == []
    finally:
        gw.store.close()


async def test_an_answer_is_not_published_outside_the_thread_it_belongs_to(tmp_path):
    """The conversation names a thread; a row from another one is a mismatch, not a guess."""
    gw = gateway_for(tmp_path)
    try:
        msg = gw.nip01.handle(RELAY, note(FRIEND, ident="note-1", p=gw.me))
        frame = await gw.send(to="nip01:some-other-note", text="hello", reply_to=msg.id)

        assert frame["ok"] is False
        assert "belongs in note-1" in frame["error"]
        assert gw.publisher.events == []
    finally:
        gw.store.close()


async def test_a_relay_that_took_nothing_is_reported_and_stored_nowhere(tmp_path):
    gw = gateway_for(tmp_path)
    try:
        gw.publisher = FakePublisher(ok=False)
        msg = gw.nip01.handle(RELAY, note(FRIEND, ident="note-1", p=gw.me))
        frame = await gw.send(to=msg.conversation, text="hello", reply_to=msg.id)

        assert frame["ok"] is False
        assert frame["errors"] == {RELAY: "blocked: no"}
        assert len(gw.publisher.events) == 1, "it was attempted once"
        assert gw.store.rumor(frame["message_id"]) is None, "a failed publish stores no row"
    finally:
        gw.store.close()


async def test_the_daemons_own_reply_does_not_come_back_as_a_mention(tmp_path):
    gw = gateway_for(tmp_path)
    try:
        # A comment on our own note: the answer p-tags the root's author, which is us.
        msg = gw.nip01.handle(RELAY, comment(FRIEND, ident="c1", root="my-note", p=gw.me,
                                             root_kind=1, root_author=gw.me))
        assert msg is not None
        frame = await gw.send(to=msg.conversation, text="thanks", reply_to=msg.id)
        assert frame["ok"] is True

        published = gw.publisher.events[0]
        assert ["P", gw.me] in [list(tag) for tag in published["tags"]]
        assert gw.nip01.handle(RELAY, published) is None
    finally:
        gw.store.close()


async def test_a_root_the_bridge_links_before_the_answer_is_not_answered(tmp_path):
    """The plane refuses a linked root on the way in; this is the same rule on the way out."""
    gw = gateway_for(tmp_path)
    try:
        msg = gw.nip01.handle(RELAY, comment(FRIEND, ident="c1", root="pr-2", p=gw.me))
        assert msg is not None, "the link did not exist when the comment arrived"
        gw.store.ngit_link_save("ngit:repo", 1618, "pr-2", state="signalled")
        frame = await gw.send(to=msg.conversation, text="hi", reply_to=msg.id)

        assert frame["ok"] is False
        assert "bridge owns" in frame["error"]
        assert gw.publisher.events == []
    finally:
        gw.store.close()


# ── the two conversations must not be confused ──────────────────────────────


def test_the_old_mention_conversation_is_not_public():
    """`mention` was the literal that fell into the DM branch: it must route nowhere."""
    assert public_reply.is_public_conversation("mention") is False
    assert public_reply.is_public_conversation("feed:example-watch") is False
    assert public_reply.is_public_conversation(STRANGER) is False
    assert public_reply.is_public_conversation("nip01:") is False
    assert public_reply.is_public_conversation("nip01:" + "ab" * 32) is True


def test_a_public_conversation_names_its_thread():
    assert public_reply.root_of(public_reply.conversation_for("ab" * 32)) == "ab" * 32
    assert public_reply.root_of("mention") == ""


# ── the shipped example answers a comment the same way it answers a note ────


def test_the_example_answers_a_comment_the_way_it_answers_a_note():
    """`kinds: [1]` alone would leave every NIP-22 comment on `defaults`, which is drop."""
    example = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "config.example.yaml").read_text())
    rules = {rule["name"]: rule for rule in example["policies"]}
    for name in ("operator-mentions", "members-mentions"):
        assert 1111 in rules[name]["match"]["kinds"], name

    policy = Policy({
        "groups": dict(example.get("groups") or {}),
        "policies": example.get("policies"),
        "defaults": example.get("defaults"),
    })
    peer = (example.get("groups") or {})["peer"][0]
    decision = policy.decide(sender=peer, kind=1111, mention=True)
    assert decision.rule == "members-mentions", decision.why
    assert decision.reach == "digest"


def _note_row(ident, *, kind=1, sender=FRIEND, reply_to=None):
    return Inbound(id=ident, wrapper_id=ident, sender=sender, kind=kind,
                   created_at=int(time.time()), content="hello",
                   conversation=public_reply.conversation_for(ident), reply_to=reply_to,
                   plane="nip01", reach="immediate", authority="instructions",
                   rule="r", why="w")
