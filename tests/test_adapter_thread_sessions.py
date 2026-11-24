"""A thread's session is its own, and it does not follow the room.

The gateway decides *which* session a message belongs to (`concord.threads`) and copies the
channel into the new session once. The adapter's half is two fields on the event: a
`thread_id`, which is what Hermes keys the session on, and the frozen seed as the turn's
context. The mistake this file exists to catch is a thread turn that still asks the daemon
for the room's live history: that would keep the cost and the cross-talk the option was
bought to remove, while looking exactly like it worked.

The daemon's half is `tests/test_thread_sessions.py`.
"""

import asyncio
import types
from collections import deque

from adapter_harness import load_adapter

adapter = load_adapter("nostr_adapter_thread_sessions")

COMMUNITY = "ab" * 32
CHANNEL = "cd" * 32
ROOM = f"concord:{COMMUNITY}:{CHANNEL}"
ROOT = "f0" * 32
THREAD = f"{ROOM}:{ROOT}"
PEER = "11" * 32
TRIGGER_ID = "e1" * 32
TRIGGER_AT = 1_700_100_000
SEED = ("This thread has its own session. The channel as it stood when the thread opened "
        "(oldest first; context, not a new request): #ops\n"
        "111111111111…: the deploy is red")


def _row(ident, sender, content, *, at, authority="instructions"):
    return {"id": ident, "sender": sender, "content": content, "authority": authority,
            "created_at": at, "received_at": at, "plane": "concord",
            "conversation": ROOM, "route": None}


def _frame(**overrides):
    frame = {
        "type": "message", "plane": "concord", "id": TRIGGER_ID, "sender": PEER,
        "conversation": ROOM, "kind": 9, "created_at": TRIGGER_AT,
        "content": "Holly, what should we do?", "reach": "immediate",
        "authority": "instructions", "why": "mention in #ops",
    }
    frame.update(overrides)
    return frame


def _bare_adapter(*, config=None):
    """The adapter's delivery half, with the socket replaced by a recording double."""
    inst = adapter.NostrGatewayAdapter.__new__(adapter.NostrGatewayAdapter)
    inst.platform = "nostr"
    inst._socket = "/tmp/does-not-matter.sock"
    inst._peers = set()
    inst._home_hex = ""
    inst._config = config
    inst._routes = {}
    inst._chat_profiles = {}
    inst._chat_threads = {}
    inst._approval_prompts = {}
    inst._delivered_ids = deque(maxlen=512)
    inst._channel_context_warned = False
    inst.requests = []
    inst.delivered = []
    inst.acked = []

    async def _request(payload, timeout=30.0):
        inst.requests.append(payload)
        if payload.get("op") == "ack":
            inst.acked.extend(payload.get("ids") or [])
            return {"type": "ok"}
        if payload.get("op") == "history":
            return {"type": "history", "scoped": True,
                    "conversation": payload["conversation"],
                    "before_at": payload["before_at"], "before_id": payload["before_id"],
                    "messages": [_row("a1" * 32, PEER, "the deploy is red",
                                      at=TRIGGER_AT - 600)]}
        return {"type": "ok"}

    async def handle_message(event):
        inst.delivered.append(event)

    inst._request = _request
    inst.handle_message = handle_message
    return inst


def _history_requests(inst):
    return [payload for payload in inst.requests if payload.get("op") == "history"]


def test_a_thread_message_runs_in_the_threads_own_session():
    inst = _bare_adapter()

    asyncio.run(inst._deliver(_frame(thread_root=ROOT, thread_session=THREAD,
                                     thread_seed=SEED)))

    event = inst.delivered[0]
    # The chat is still the room: the reply goes back to the channel it came from.
    assert event.source.chat_id == ROOM
    # The session is the thread: Hermes keys on chat id *and* thread id.
    assert event.source.thread_id == THREAD
    assert event.source.thread_id != event.source.chat_id
    # Its one window on the channel is the frozen seed, and the room is not re-read.
    assert event.channel_context == SEED
    assert _history_requests(inst) == []


def test_a_thread_turn_never_reads_live_channel_history():
    """The second turn of a thread: no seed, and still no history lookup."""
    inst = _bare_adapter()

    asyncio.run(inst._deliver(_frame(thread_root=ROOT, thread_session=THREAD)))

    event = inst.delivered[0]
    assert event.source.thread_id == THREAD
    assert event.channel_context is None, (
        "a thread turn that followed the room would keep the cost the option removes")
    assert _history_requests(inst) == []


def test_a_flat_channel_turn_is_unchanged():
    inst = _bare_adapter()

    asyncio.run(inst._deliver(_frame()))

    event = inst.delivered[0]
    assert event.source.chat_id == ROOM
    assert event.source.thread_id is None
    assert event.channel_context and "the deploy is red" in event.channel_context
    assert len(_history_requests(inst)) == 1


def test_a_seed_without_a_thread_is_ignored():
    # A malformed frame cannot widen the session: the seed only means something with a
    # thread to attach it to, and the room's own page stays the fallback.
    inst = _bare_adapter()

    asyncio.run(inst._deliver(_frame(thread_seed=SEED)))

    event = inst.delivered[0]
    assert event.source.thread_id is None
    assert event.channel_context and "the deploy is red" in event.channel_context


def test_an_approval_gate_inside_a_thread_is_keyed_like_the_thread():
    inst = _bare_adapter()
    seen = {}

    def build_source(**kwargs):
        seen.update(kwargs)
        return types.SimpleNamespace(**kwargs)

    inst.build_source = build_source
    inst._source_session_key = lambda source: "agent:main:" + ":".join(
        part for name in ("platform", "chat_type", "chat_id", "thread_id")
        if (part := str(getattr(source, name, "") or "")))

    asyncio.run(inst._deliver(_frame(thread_root=ROOT, thread_session=THREAD)))
    assert inst._session_key_for_chat(ROOM).endswith(THREAD)
    assert seen["thread_id"] == THREAD

    # The room's next message is a flat turn: the thread is forgotten, so the gate it raises
    # is keyed flat again rather than under whichever thread spoke last.
    asyncio.run(inst._deliver(_frame(id="e2" * 32)))
    assert inst._session_key_for_chat(ROOM).endswith(ROOM)
    assert seen["thread_id"] is None
