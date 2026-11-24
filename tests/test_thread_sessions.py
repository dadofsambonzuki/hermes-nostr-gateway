"""A thread is its own session when the channel says so.

Today every thread in a Concord room shares one session, because the chat id is the room
and the session key is derived from it: a build thread and a question about the family
calendar spend each other's context, tokens and attention. These tests pin the three parts
of the fix — the per-channel posture, the session a thread gets (with the channel copied in
once), and the age-out that keeps a busy room from accumulating sessions forever — and, just
as importantly, that a room that has not opted in behaves exactly as it did.

The protocol detail underneath: a Concord reply marks its thread with the `q` tag naming the
*wrap* of the message it answers (`write.build_channel_message`'s `quote`). That is what a
thread root is here, which is why the lookup in these tests goes through the wrapper id.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import nostr_sdk as sdk
import pytest
import yaml

from hermes_nostr_gateway import cli
from hermes_nostr_gateway.planes.concord import channels as ch
from hermes_nostr_gateway.planes.concord import read as c
from hermes_nostr_gateway.planes.concord import write
from hermes_nostr_gateway.planes.concord.plane import ConcordPlane, quote_target
from hermes_nostr_gateway.planes.concord.threads import (
    DEFAULT_IDLE_HOURS,
    DEFAULT_SEED,
    MODE_CHANNEL,
    MODE_THREAD,
    ThreadConfigError,
    ThreadSessions,
    ThreadSettings,
    live_sessions,
    render_seed,
)
from hermes_nostr_gateway.store import Inbound, Store

GENERAL = "11" * 32
OPS = "22" * 32
ME = "33" * 32


# ── fixtures ────────────────────────────────────────────────────────────────

def make_invite(owner_pubkey: str, *channels: tuple[str, str]) -> c.Invite:
    salt, root = os.urandom(32), os.urandom(32)
    community_id = hashlib.sha256(
        b"concord/community" + bytes.fromhex(owner_pubkey) + salt).digest()
    return c.Invite(bundle={
        "owner": owner_pubkey, "owner_salt": salt.hex(),
        "community_id": community_id.hex(), "community_root": root.hex(),
        "root_epoch": 0, "control_pk": os.urandom(32).hex(),
        "name": "Test Community", "relays": ["wss://relay.example"],
        "channels": [{"id": cid, "key": os.urandom(32).hex(), "epoch": 0, "name": name}
                     for cid, name in channels],
    }, inviter=owner_pubkey, relay="", wrap_id="w")


def policy_for(nathan_hex: str):
    from hermes_nostr_gateway.policy import Policy
    return Policy({
        "groups": {"family": [nathan_hex]},
        "policies": [{"name": "family-mentions",
                      "match": {"group": "family", "kinds": [9], "mention": True},
                      "reach": "immediate", "authority": "instructions"}],
        "defaults": {"reach": "drop", "authority": "none"},
    })


def say(author: sdk.Keys, invite: c.Invite, channel: c.Channel, text: str, *,
        quote: str | None = None, at: int | None = None) -> dict:
    """Publish-shaped message: the wrap the room reads, and the rumor inside it.

    `at` is explicit wherever ordering matters: the store's total order is
    `(created_at, id)`, and two messages stamped in the same second sort by their ids.
    """
    built = write.build_channel_message(
        author, invite, channel.id, text, channel_key=channel.key, epoch=channel.epoch,
        quote=(quote, author.public_key().to_hex()) if quote else None, created_at=at)
    return built


def two_person_plane(tmp_path, threads: ThreadSettings | None = None):
    """A room of us and one other, so every message is addressed without a mention."""
    nathan, me = sdk.Keys.generate(), sdk.Keys.generate()
    invite = make_invite(nathan.public_key().to_hex(), (GENERAL, "general"))
    channel = c.Channel(id=GENERAL, name="general", private=True,
                        key=invite.bundle["channels"][0]["key"], epoch=0)
    store = Store(tmp_path / "threads.db")
    plane = ConcordPlane(store, threads=threads or ThreadSettings.from_config(
        {"channels": {"general": MODE_THREAD}}))
    plane.set_streams(invite, [channel], {nathan.public_key().to_hex(),
                                         me.public_key().to_hex()})
    return plane, store, invite, channel, nathan, me


def deliver(plane: ConcordPlane, wrap: dict, nathan: sdk.Keys, me: sdk.Keys):
    return plane.handle_channel(
        "wss://relay.example", wrap, policy_for(nathan.public_key().to_hex()),
        me_hex=me.public_key().to_hex(), me_npub=me.public_key().to_bech32())


def room_of(invite: c.Invite, channel_id: str = GENERAL) -> str:
    return ch.chat_id(invite.community_id.hex(), channel_id)


# ── the configuration ───────────────────────────────────────────────────────

def test_the_default_is_the_flat_channel_everybody_has():
    settings = ThreadSettings.from_config(None)
    assert settings.session == MODE_CHANNEL
    assert settings.seed == DEFAULT_SEED
    assert settings.idle_hours == DEFAULT_IDLE_HOURS
    assert settings.mode_for(channel_id=GENERAL, channel_name="general") == MODE_CHANNEL


def test_a_channel_opts_in_by_id_or_by_name():
    settings = ThreadSettings.from_config({
        "channels": {GENERAL: MODE_THREAD, "ops": MODE_THREAD},
        "seed": 5, "idle_hours": 24,
    })
    assert settings.mode_for(channel_id=GENERAL) == MODE_THREAD
    assert settings.mode_for(channel_id="ab" * 32, channel_name="Ops") == MODE_THREAD
    # The default still applies everywhere else — one room opting in is not a global rule.
    assert settings.mode_for(channel_id="cd" * 32, channel_name="random") == MODE_CHANNEL
    assert settings.seed == 5 and settings.idle_hours == 24
    assert "seed=5" in settings.describe() and "ops=thread" in settings.describe()


def test_a_whole_plane_can_opt_in_and_then_one_room_opt_out():
    settings = ThreadSettings.from_config(
        {"session": "thread", "channels": {"family-chat": "channel"}})
    assert settings.mode_for(channel_name="ops") == MODE_THREAD
    assert settings.mode_for(channel_name="family-chat") == MODE_CHANNEL


def test_the_documented_block_carries_both_features_keys():
    """`concord.threads` is one block shared with the threaded-answer setting.

    The example an operator copies carries `reply` (how an answer is published) beside the
    session keys (which session answers). Both features must read it: a block that was
    valid on master may not stop `hng serve`, and a bad `reply` stays a warning rather
    than becoming the load error the session keys raise on purpose.
    """
    from hermes_nostr_gateway.gateway import concord_thread_replies

    documented = {"reply": True, "session": MODE_THREAD, "seed": 20,
                  "idle_hours": 72, "channels": {"general": MODE_THREAD}}
    settings = ThreadSettings.from_config(documented)
    assert settings.session == MODE_THREAD
    assert settings.mode_for(channel_name="general") == MODE_THREAD
    assert settings.seed == 20 and settings.idle_hours == 72
    assert concord_thread_replies(documented) is True

    # `reply` is master's chat preference: lenient by design, so a bad value is a warning
    # and the default, never a load error.
    assert ThreadSettings.from_config({"reply": "sometimes"}).session == MODE_CHANNEL
    assert concord_thread_replies({"reply": "sometimes"}) is True


def test_the_documented_threads_block_parses():
    """The example in `config.example.yaml` must be a block the parser accepts.

    The file is commented out, so this lifts the `threads:` stanza out of its comments and
    parses it the way an operator's config would be read. A key renamed in the docs, or a
    strict parser on either feature, fails here instead of at `hng serve` on someone's box.
    """
    from hermes_nostr_gateway.gateway import concord_thread_replies

    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    lines = example.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "#   threads:")
    stanza: list[str] = []
    for line in lines[start:]:
        if not line.startswith("#"):
            break
        text = line[1:]
        if not text.startswith("   "):
            break
        stanza.append(text[3:])
    documented = yaml.safe_load("\n".join(stanza))
    block = documented["threads"]
    settings = ThreadSettings.from_config(block)
    assert settings.session == MODE_CHANNEL
    assert settings.mode_for(channel_name="example-channel") == MODE_THREAD
    assert concord_thread_replies(block) is True


@pytest.mark.parametrize(
    "raw, needle",
    [
        ({"session": "threads"}, "session"),
        ({"seeds": 3}, "unread key"),
        ({"seed": -1}, "seed"),
        ({"seed": 10_000}, "seed"),
        ({"idle_hours": 0}, "idle_hours"),
        ({"idle_hours": "soon"}, "idle_hours"),
        ({"channels": {"general": "flat"}}, "channels"),
        ({"channels": ["general"]}, "channels"),
        ("thread", "mapping"),
    ],
)
def test_a_bad_block_is_a_load_error_rather_than_a_silently_flat_room(raw, needle):
    # A typo here has one quiet failure mode — the room stays flat — so it is refused at
    # load, where `hng serve` and every CLI command see it.
    with pytest.raises(ThreadConfigError) as exc:
        ThreadSettings.from_config(raw)
    assert needle in str(exc.value)


# ── the plane: what a message gets ──────────────────────────────────────────

def test_a_thread_message_gets_a_session_of_its_own(tmp_path):
    plane, store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    assert deliver(plane, opening["wrap"], nathan, me) is not None

    reply = say(nathan, invite, channel, "it is the migration step",
                quote=opening["wrap"]["id"])
    msg = deliver(plane, reply["wrap"], nathan, me)

    assert msg is not None
    # The conversation is still the room: the reply lands in the channel it came from.
    assert msg.conversation == room_of(invite)
    # The session is the room plus the root, so two threads cannot share context.
    assert msg.thread_root == opening["wrap"]["id"]
    assert msg.thread_session == f"{room_of(invite)}:{opening['wrap']['id']}"
    assert msg.thread_session != msg.conversation
    # And the row carries it, so a replay names the same session.
    row = store.rumor(msg.id)
    assert row["thread_root"] == msg.thread_root
    assert row["thread_session"] == msg.thread_session
    frame = msg.to_frame()
    assert frame["thread_session"] == msg.thread_session
    assert frame["thread_root"] == msg.thread_root


def test_the_seed_is_the_channel_then_the_opening_message(tmp_path):
    plane, _store, invite, channel, nathan, me = two_person_plane(tmp_path)
    first = say(nathan, invite, channel, "morning: the gateway is deployed", at=1_700_000_000)
    opening = say(nathan, invite, channel, "the deploy is red", at=1_700_000_060)
    for built in (first, opening):
        assert deliver(plane, built["wrap"], nathan, me) is not None

    reply = say(nathan, invite, channel, "it is the migration step", at=1_700_000_120,
                quote=opening["wrap"]["id"])
    msg = deliver(plane, reply["wrap"], nathan, me)

    seed = msg.thread_seed
    assert seed, "a new thread session has to be given something to stand on"
    assert "morning: the gateway is deployed" in seed
    assert "the deploy is red" in seed
    # Oldest first, and the opening message last: it is what the thread is about.
    assert seed.index("morning: the gateway is deployed") < seed.index("the deploy is red")
    assert seed.rstrip().endswith("the deploy is red")
    assert "#general" in seed


def test_a_flat_room_is_untouched(tmp_path):
    plane, store, invite, channel, nathan, me = two_person_plane(
        tmp_path, threads=ThreadSettings.from_config(None))
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    reply = say(nathan, invite, channel, "it is the migration step",
                quote=opening["wrap"]["id"])
    msg = deliver(plane, reply["wrap"], nathan, me)

    assert msg is not None
    assert (msg.thread_root, msg.thread_session, msg.thread_seed) == ("", "", "")
    assert "thread_session" not in msg.to_frame()
    # No session was recorded and nothing was copied: the room is exactly as it was.
    assert store.thread_sessions() == []


def test_channel_level_messages_keep_the_channel_session(tmp_path):
    plane, _store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    reply = say(nathan, invite, channel, "it is the migration step",
                quote=opening["wrap"]["id"])
    deliver(plane, reply["wrap"], nathan, me)

    # Nothing quoted: this is the room talking, not the thread. A thread never forks the room.
    flat = say(nathan, invite, channel, "unrelated question about the calendar")
    msg = deliver(plane, flat["wrap"], nathan, me)
    assert msg is not None
    assert msg.conversation == room_of(invite)
    assert (msg.thread_root, msg.thread_session, msg.thread_seed) == ("", "", "")


def test_the_seed_is_copied_once_and_does_not_follow_the_room(tmp_path):
    plane, store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    reply = say(nathan, invite, channel, "it is the migration step",
                quote=opening["wrap"]["id"])
    first = deliver(plane, reply["wrap"], nathan, me)
    assert first.thread_seed

    # The room keeps talking after the thread opened.
    later = say(nathan, invite, channel, "the calendar moved to Thursday")
    deliver(plane, later["wrap"], nathan, me)

    session = store.thread_session_for(first.conversation, first.thread_root)
    assert session["seed"] == first.thread_seed, "the snapshot was rewritten"
    assert "calendar" not in session["seed"], "the snapshot followed live channel traffic"
    assert session["seeded_at"] is not None

    # The session's second turn carries no seed again: the session's own history is the
    # thread now, and the channel is not re-read for it.
    second_reply = say(nathan, invite, channel, "which migration?",
                       quote=reply["wrap"]["id"])
    second = deliver(plane, second_reply["wrap"], nathan, me)
    assert second is not None
    assert second.thread_session == first.thread_session
    assert second.thread_seed == "", "the seed was handed out twice"
    assert "calendar" not in (second.thread_seed or "")


def test_a_reply_to_a_reply_joins_the_same_thread(tmp_path):
    plane, _store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    first = deliver(plane, say(nathan, invite, channel, "it is the migration step",
                               quote=opening["wrap"]["id"])["wrap"], nathan, me)
    # Answering the answer: the thread is inherited, not re-rooted at the second message.
    second = deliver(plane, say(nathan, invite, channel, "looking now",
                                quote=first.wrapper_id)["wrap"], nathan, me)
    assert second.thread_root == opening["wrap"]["id"]
    assert second.thread_session == first.thread_session


def test_our_own_reply_carries_the_thread_it_joins(tmp_path):
    plane, _store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    reply = deliver(plane, say(nathan, invite, channel, "looking now",
                               quote=opening["wrap"]["id"])["wrap"], nathan, me)

    # What `_send_concord` stamps on the row it stores for our own message.
    root, session = plane.thread_for_outbound(room_of(invite), reply.wrapper_id)
    assert root == opening["wrap"]["id"]
    assert session == reply.thread_session

    # An id the store never saw is still a root — it is the label the thread will have — but
    # no session exists for it, so nothing beyond the root is stamped.
    assert plane.thread_for_outbound(room_of(invite), "ff" * 32) == ("ff" * 32, "")

    # A room that never opted in answers nothing at all: its sends are unchanged.
    flat = ConcordPlane(plane.store)
    flat.set_streams(invite, [channel], {nathan.public_key().to_hex(), me.public_key().to_hex()})
    assert flat.thread_for_outbound(room_of(invite), reply.wrapper_id) == ("", "")


def test_our_own_words_never_open_a_session(tmp_path):
    plane, store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    # No thread has been spoken in yet: an outbound reply resolves the root but creates
    # nothing, because a session for a thread nobody has answered is bookkeeping only.
    assert plane.thread_for_outbound(room_of(invite), opening["wrap"]["id"]) == (
        opening["wrap"]["id"], "")
    assert store.thread_sessions() == []


def test_a_message_that_cannot_become_a_turn_opens_no_session(tmp_path):
    plane, store, invite, channel, nathan, me = two_person_plane(tmp_path)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)
    reply = say(nathan, invite, channel, "it is the migration step",
                quote=opening["wrap"]["id"])

    # Backfill of a channel we just joined: stored, thread known, no session opened for a
    # message the policy will not run.
    class DigestPolicy:
        def decide(self, **kwargs):
            from hermes_nostr_gateway.policy import Decision
            return Decision(reach="digest", interval_s=900, authority="none",
                            rule="digest", why="quiet")

        def authority_for(self, **kwargs):
            return "none"

    msg = plane.handle_channel("wss://relay.example", reply["wrap"],
                              DigestPolicy(), me_hex=me.public_key().to_hex(),
                              me_npub=me.public_key().to_bech32())
    assert msg is not None and msg.thread_root == opening["wrap"]["id"]
    assert msg.thread_session == "" and msg.thread_seed == ""
    assert store.thread_sessions() == []


def test_the_thread_marker_is_whichever_one_the_room_used():
    # The room's own shape: `q` names the wrap of the message being answered.
    tags = [["channel", GENERAL], ["epoch", "0"], ["q", "ab" * 32, "", "cd" * 32]]
    assert quote_target(tags, 9) == "ab" * 32
    # A NIP-22 comment scopes itself with `E` (root) and `e` (parent): the root is the thread.
    assert quote_target([["E", "aa" * 32], ["e", "bb" * 32]], 1111) == "aa" * 32
    # A comment that wrote no `E` falls back to its parent, exactly as `reply_target` does.
    assert quote_target([["e", "bb" * 32]], 1111) == "bb" * 32
    # A comment's `E` root wins over an inline `q`: the root is the thread's own pointer.
    assert quote_target([["q", "ab" * 32], ["E", "aa" * 32]], 1111) == "aa" * 32
    # A Concord reply's `q` wins over the generic answer marker on a kind-9 message.
    assert quote_target([["e", "bb" * 32]], 9) == "bb" * 32
    assert quote_target([["e", "bb" * 32], ["q", "ab" * 32]], 9) == "ab" * 32
    assert quote_target([["channel", GENERAL]], 9) is None
    assert quote_target([["q"]], 9) is None
    assert quote_target([], 9) is None
    assert quote_target(None, 9) is None


# ── aging out ───────────────────────────────────────────────────────────────

def _inbound(ident: str, content: str, *, at: int, conversation: str = "concord:c:g"):
    return Inbound(id=ident, wrapper_id=f"w{ident}", sender=ME, kind=9, created_at=at,
                   content=content, conversation=conversation, reply_to=None,
                   plane="concord", reach="immediate", authority="instructions")


def test_silence_ages_a_thread_session_out(tmp_path):
    with Store(tmp_path / "age.db") as store:
        sessions = ThreadSessions(store, ThreadSettings.from_config(
            {"session": "thread", "idle_hours": 1, "seed": 2}))
        conversation = "concord:" + "aa" * 32 + ":" + GENERAL
        root = "ee" * 32
        first = _inbound("m1", "hello", at=1_000, conversation=conversation)
        sessions.attach(first, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root, now=1_000)
        store.add(first)
        assert first.thread_session == f"{conversation}:{root}"

        # Two hours of silence: the session is not live any more, and `hng status` says so.
        assert live_sessions(store.thread_sessions(), now=1_000 + 7_200,
                             settings=sessions.settings) == []

        # The next message opens the *next* generation — a genuinely new Hermes session.
        second = _inbound("m2", "back again", at=9_000, conversation=conversation)
        sessions.attach(second, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root, now=9_000)
        assert second.thread_session == f"{conversation}:{root}#2"
        assert second.thread_seed, "a revived thread is re-seeded from the room as it stands"
        # And the stale row is gone, not merely hidden.
        assert [row["id"] for row in store.thread_sessions()] == [second.thread_session]


def test_the_generation_survives_another_threads_prune(tmp_path):
    """A thread revived after its row was pruned never gets its old key back.

    The stale row is normally deleted by the *next thread turn anywhere* — not by the
    thread itself speaking — so a count read from the live rows is the wrong clock: the row
    that held generation 1 is exactly the row that is gone when the thread comes back.
    Hermes keeps the session it keyed and would resume its history, so reuse is a silent
    resurrection of the context the age-out exists to drop.
    """
    with Store(tmp_path / "revive.db") as store:
        sessions = ThreadSessions(store, ThreadSettings.from_config(
            {"session": "thread", "idle_hours": 1, "seed": 2}))
        conversation = "concord:" + "aa" * 32 + ":" + GENERAL
        root_a, root_b, root_c = "aa" * 32, "bb" * 32, "cc" * 32

        first = _inbound("m1", "hello", at=1_000, conversation=conversation)
        sessions.attach(first, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root_a, now=1_000)
        store.add(first)
        assert first.thread_session == f"{conversation}:{root_a}"

        # Another thread speaks two hours later; its turn prunes A's stale row.
        other = _inbound("m2", "another thread", at=10_000, conversation=conversation)
        sessions.attach(other, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root_b, now=10_000)
        store.add(other)
        assert [row["id"] for row in store.thread_sessions()] == [other.thread_session]

        # A comes back: a new generation, a new seed, and the old key is never used again.
        revived = _inbound("m3", "back again", at=10_001, conversation=conversation)
        sessions.attach(revived, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root_a, now=10_001)
        store.add(revived)
        assert revived.thread_session == f"{conversation}:{root_a}#2"
        assert revived.thread_session != first.thread_session
        assert revived.thread_seed, "the revived session is re-seeded from the room"
        ids = [row["id"] for row in store.thread_sessions()]
        assert first.thread_session not in ids
        assert revived.thread_session in ids

        # And it keeps counting: a second silence ages `#2` out and the next turn is `#3`.
        third_room = _inbound("m4", "yet another", at=20_000, conversation=conversation)
        sessions.attach(third_room, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root_c, now=20_000)
        store.add(third_room)
        again = _inbound("m5", "still here", at=20_001, conversation=conversation)
        sessions.attach(again, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root_a, now=20_001)
        assert again.thread_session == f"{conversation}:{root_a}#3"


def test_an_upgraded_store_keeps_the_generation_it_already_spent(tmp_path):
    """A store from before the counter table existed does not restart at generation 1.

    The live rows are the only evidence the upgrade has of which keys are spent, so they
    seed the counters once. Otherwise the first age-out after the upgrade would hand the
    revived thread the key the old code had already used.
    """
    path = tmp_path / "upgrade.db"
    with Store(path) as store:
        store.add_thread_session(id="concord:c:g:r#2", conversation="concord:c:g",
                                 root="r", generation=2, now=1_000)
    with Store(path) as store:
        assert store.next_thread_generation("concord:c:g", "r", now=2_000) == 3


def test_one_thread_keys_one_session_whichever_id_the_client_quoted(tmp_path):
    """`q` names the root's wrap, a NIP-22 `E` names its rumor id: one thread, one session.

    Once threaded replies publish `E` = the root's rumor id (the id a reader sees), the two
    shapes arrive for the same message. Keying them separately would give one thread two
    contexts and two costs — the split the feature exists to prevent.
    """
    with Store(tmp_path / "quotes.db") as store:
        sessions = ThreadSessions(store, ThreadSettings.from_config(
            {"session": "thread", "seed": 0}))
        conversation = "concord:c:g"
        opening = _inbound("opening", "the deploy is red", at=1_000,
                           conversation=conversation)
        assert store.add(opening)

        # A kind-1111 comment quotes the rumor id a reader sees; a Concord reply quotes the
        # wrap. Same opening message, so same root and same session.
        by_rumor = _inbound("by-rumor", "it is the migration", at=1_100,
                            conversation=conversation)
        sessions.attach(by_rumor, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=opening.id, now=1_100)
        by_wrap = _inbound("by-wrap", "looking now", at=1_200,
                           conversation=conversation)
        sessions.attach(by_wrap, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=opening.wrapper_id, now=1_200)
        assert by_rumor.thread_root == opening.wrapper_id
        assert by_wrap.thread_root == opening.wrapper_id
        assert by_rumor.thread_session == by_wrap.thread_session

        # A reply to a reply, quoted by its rumor id, inherits the recorded root.
        store.add(by_rumor)
        deeper = _inbound("deeper", "and then?", at=1_300, conversation=conversation)
        sessions.attach(deeper, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=by_rumor.id, now=1_300)
        assert deeper.thread_root == opening.wrapper_id
        assert deeper.thread_session == by_rumor.thread_session
        assert len(store.thread_sessions()) == 1


def test_a_refused_message_does_not_swallow_the_seed(tmp_path):
    """A seed composed for a turn the age window refuses is handed back, not lost.

    `attach` marks the session seeded as soon as the snapshot is composed. The gateway's
    age check runs after that and may refuse the message, and a refused row never replays
    — so without withdrawing the marker the thread would stay amnesiac for its whole life.
    """
    import time

    from hermes_nostr_gateway.gateway import Gateway

    with Store(tmp_path / "refused.db") as store:
        sessions = ThreadSessions(store, ThreadSettings.from_config(
            {"session": "thread", "idle_hours": 24}))
        conversation = "concord:c:g"
        root = "aa" * 32
        session_id = f"{conversation}:{root}"
        store.add_thread_session(id=session_id, conversation=conversation, root=root,
                                 generation=1, now=1_000, seed="room context", seed_lines=1)
        store.mark_thread_seeded(session_id, 1_000)
        seeded = store.thread_session_for(conversation, root)
        assert seeded is not None and seeded["seeded_at"] is not None

        refused = _inbound("m1", "old", at=1_000, conversation=conversation)
        refused.created_at = int(time.time()) - 4 * 86400
        refused.thread_session = session_id
        refused.thread_seed = "room context"

        gateway = Gateway.__new__(Gateway)
        gateway.store = store
        gateway._emit = lambda msg: None
        gateway._deliver_inbound(refused)

        assert refused.blocked_reason == "stale_or_future"
        unseeded = store.thread_session_for(conversation, root)
        assert unseeded is not None and unseeded["seeded_at"] is None

        # The next live turn carries the snapshot that would otherwise have been lost.
        live = _inbound("m2", "hello", at=2_000, conversation=conversation)
        sessions.attach(live, conversation=conversation, channel_id=GENERAL,
                        channel_name="general", quote=root, now=2_000)
        assert live.thread_session == session_id
        assert live.thread_seed == "room context"


def test_a_digested_reply_cannot_swallow_the_seed(tmp_path):
    """Only the turn that carries a message frame may spend the snapshot.

    The refused-opener path withdraws the marker when the age window refuses the message that
    would have carried the seed. The next message in the thread is often one the policy will
    not turn into a turn: it is digested, and a digest frame carries no
    `thread_session`/`thread_seed` at all. If a digested message can take the snapshot, the
    seed is spent on a frame that cannot deliver it and the session stays amnesiac for life.
    """
    import time

    from hermes_nostr_gateway.gateway import Gateway

    plane, store, invite, channel, nathan, me = two_person_plane(tmp_path)
    conversation = room_of(invite)
    opening = say(nathan, invite, channel, "the deploy is red")
    deliver(plane, opening["wrap"], nathan, me)

    # The thread's first turn opens the session and carries the seed...
    first = deliver(plane, say(nathan, invite, channel, "it is the migration step",
                               quote=opening["wrap"]["id"])["wrap"], nathan, me)
    assert first.thread_seed

    # ...and the age window refuses it: the round-1 withdrawal hands the seed back.
    gateway = Gateway.__new__(Gateway)
    gateway.store = store
    gateway._emit = lambda msg: None
    first.created_at = int(time.time()) - 4 * 86400
    gateway._deliver_inbound(first)
    session = store.thread_session_for(conversation, first.thread_root)
    assert session is not None and session["seeded_at"] is None

    # A reply the policy digests still joins the thread, but it cannot become a turn.
    class DigestPolicy:
        def decide(self, **kwargs):
            from hermes_nostr_gateway.policy import Decision
            return Decision(reach="digest", interval_s=900, authority="none",
                            rule="digest", why="quiet")

        def authority_for(self, **kwargs):
            return "none"

    digested = plane.handle_channel(
        "wss://relay.example",
        say(nathan, invite, channel, "which migration?",
            quote=first.wrapper_id)["wrap"],
        DigestPolicy(), me_hex=me.public_key().to_hex(),
        me_npub=me.public_key().to_bech32())
    assert digested is not None
    assert digested.thread_session == first.thread_session, "it no longer joins its thread"
    assert digested.thread_seed == "", "a digested message took the seed"
    session = store.thread_session_for(conversation, first.thread_root)
    assert session is not None and session["seeded_at"] is None

    # The next message that does become a turn carries the snapshot after all.
    live = deliver(plane, say(nathan, invite, channel, "the migration, on staging",
                              quote=first.wrapper_id)["wrap"], nathan, me)
    assert live.thread_session == first.thread_session
    assert live.thread_seed == first.thread_seed, "the snapshot was discarded"
    assert store.thread_session_for(conversation, first.thread_root)["seeded_at"] is not None


def test_a_quiet_room_cannot_accumulate_sessions(tmp_path):
    with Store(tmp_path / "bounded.db") as store:
        sessions = ThreadSessions(store, ThreadSettings.from_config(
            {"session": "thread", "idle_hours": 1}))
        conversation = "concord:" + "aa" * 32 + ":" + GENERAL
        for index in range(20):
            msg = _inbound(f"m{index}", f"thread {index}", at=1_000 + index,
                           conversation=conversation)
            sessions.attach(msg, conversation=conversation, channel_id=GENERAL,
                            quote=f"{index:064x}", now=1_000 + index)
        assert len(store.thread_sessions()) == 20

        # An hour later, one message in any thread deletes every session that went quiet.
        fresh = _inbound("late", "one more", at=10_000, conversation=conversation)
        sessions.attach(fresh, conversation=conversation, channel_id=GENERAL,
                        quote="f" * 64, now=10_000)
        assert [row["id"] for row in store.thread_sessions()] == [fresh.thread_session]


def test_a_reading_command_never_prunes(tmp_path):
    # `hng status` is a read: it reports a stale session as not live, and deletes nothing.
    with Store(tmp_path / "read.db") as store:
        settings = ThreadSettings.from_config({"idle_hours": 1})
        store.add_thread_session(id="concord:c:g:root", conversation="concord:c:g",
                                 root="root", generation=1, now=1_000, seed="x")
        assert live_sessions(store.thread_sessions(), now=100_000, settings=settings) == []
        assert len(store.thread_sessions()) == 1


def test_the_seed_is_rendered_once_with_the_newest_lines_kept():
    rows = [{"sender": "a" * 64, "content": f"line {index}", "authority": "instructions"}
            for index in range(5)]
    text, lines = render_seed(rows, cap=200)
    assert lines >= 1
    assert text.endswith("line 4"), "the opening message is the line that must survive"
    assert render_seed([]) == ("", 0)


# ── the reply that lands in the thread ──────────────────────────────────────

async def test_our_reply_is_published_into_the_thread_and_recorded_there(tmp_path, monkeypatch):
    """The whole loop: a thread message, the agent's answer, and a reply to *that*.

    The reply has to quote the message it answers (or it is a new top-level message to the
    room) and its row has to carry the thread, or the next person answering the agent looks
    like the founder of a second thread.
    """
    import json

    from hermes_nostr_gateway.gateway import Gateway

    monkeypatch.setattr(Gateway, "_load_follows", lambda self: ())
    sent: list = []

    async def fake_publish(event, relays):
        sent.append(event)
        return {relay: "ok" for relay in relays}

    monkeypatch.setattr(write, "publish", fake_publish)

    owner, me = sdk.Keys.generate(), sdk.Keys.generate()
    invite = make_invite(owner.public_key().to_hex(), (GENERAL, "general"))
    channel = c.Channel(id=GENERAL, name="general", private=True,
                        key=invite.bundle["channels"][0]["key"], epoch=0)
    secret_file = tmp_path / "identity.json"
    secret_file.write_text(json.dumps({"secret_key_hex": me.secret_key().to_hex()}))
    gateway = Gateway({
        "identity": {"secret_file": str(secret_file)},
        "relays": {"read": [], "publish": []},
        "store": str(tmp_path / "gateway.db"),
        "socket": str(tmp_path / "gateway.sock"),
        "groups": {}, "policies": [], "defaults": {},
        "marmot": {"enabled": False, "hermes_platform": False},
        "concord": {"threads": {"session": "thread"}},
    }, socket_path=tmp_path / "gateway.sock")
    try:
        gateway.concord.set_streams(invite, [channel], {owner.public_key().to_hex()})
        opening = say(owner, invite, channel, "the deploy is red", at=1_700_000_000)
        asked = say(owner, invite, channel, "Holly, can you look?", at=1_700_000_060,
                    quote=opening["wrap"]["id"])
        question = gateway.concord.handle_channel(
            "wss://relay.example", asked["wrap"],
            policy_for(owner.public_key().to_hex()), me_hex=me.public_key().to_hex(),
            me_npub=me.public_key().to_bech32())
        assert question is not None and question.thread_session

        frame = await gateway.send(to=room_of(invite), text="on it",
                                   reply_to=question.id)
        assert frame["ok"] is True, frame

        # Published into the thread: the wrap quotes the message it answers.
        _, live = gateway.concord.channel_for_conversation(room_of(invite))
        opened = c.open_wrap(ch.stream_key(invite, live, live.key), sent[-1])
        assert ["q", asked["wrap"]["id"], "", owner.public_key().to_hex()] in opened["tags"]

        # And recorded in the thread, so a reply to our answer inherits the root.
        ours = gateway.store.row_by_wrapper(sent[-1]["id"])
        assert ours["thread_root"] == opening["wrap"]["id"]
        assert ours["thread_session"] == question.thread_session

        answered = say(owner, invite, channel, "thanks", at=1_700_000_120,
                       quote=sent[-1]["id"])
        follow_up = gateway.concord.handle_channel(
            "wss://relay.example", answered["wrap"],
            policy_for(owner.public_key().to_hex()), me_hex=me.public_key().to_hex(),
            me_npub=me.public_key().to_bech32())
        assert follow_up.thread_session == question.thread_session
        assert follow_up.thread_seed == "", "the room was copied in twice"
    finally:
        gateway.store.close()


# ── legibility ──────────────────────────────────────────────────────────────

def test_hng_status_names_a_thread_session_as_the_room_plus_its_root(tmp_path):
    from test_cli import make_config

    path, _secret = make_config(tmp_path)
    conversation = "concord:" + "aa" * 32 + ":" + GENERAL
    root = "bb" * 32
    session_id = f"{conversation}:{root}"
    store = Store(tmp_path / "cli.db")
    store.add_thread_session(id=session_id, conversation=conversation, root=root,
                             generation=1, now=int(__import__("time").time()),
                             seed="x", seed_lines=7)
    store.close()

    import io
    from contextlib import redirect_stdout
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        assert cli.main(["--config", path, "status", "--json"]) == 0
    report = json.loads(buffer.getvalue())
    assert report["threads"]["session"] == MODE_CHANNEL
    assert [s["id"] for s in report["threads"]["sessions"]] == [session_id]

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        cli.main(["--config", path, "status"])
    text = buffer.getvalue()
    assert f"threads:  session={MODE_CHANNEL}" in text
    assert session_id in text
    assert "7 seed line(s)" in text


def test_hng_status_says_so_when_no_thread_session_is_live(tmp_path):
    settings = ThreadSettings.from_config(None)
    lines = cli.thread_lines(settings, [], now=1_000)
    assert lines == ["threads:  session=channel, seed=20, idle=72h; no thread session live"]
