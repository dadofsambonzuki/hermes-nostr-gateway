"""A yes/no reaction is a decision — in a channel as well as a DM.

`_deliver_reaction` used to have one job: answer an approval prompt. Anything else was
acked and dropped, which is right for ❤️ and wrong for the case this file is named for —
somebody answering the question just asked with 👍, especially in a Concord channel where
a reaction frame is the only shape the plane offers.

The two narrowings are the point: only the policy's `instructions` authority (a bystander's
👍 is an opinion) and only an unambiguous yes/no (🔥 stays a reaction to a message).

A decision is a turn, so it needs what every turn needs: a destination the reply can go
back to, and the conversation's route and profile — never the default model or the default
identity by accident. The route itself is resolved in the daemon; the tests for that are in
`test_gateway_profiles.py`.
"""

from __future__ import annotations

import logging
from collections import OrderedDict, deque
from typing import Any

import adapter_harness as harness

adapter = harness.load_adapter("nostr_adapter_reaction_decisions")

PEER = "ab" * 32
OTHER = "cd" * 32
ROOM = "concord:" + "12" * 32 + ":" + "34" * 32
REACTION_ID = "f" * 64
TARGET = "e" * 64
ROUTE_KEY = "REACTION_ROUTE_KEY"
ROUTE = {"provider": "p3", "model": "model-b", "key": ROUTE_KEY, "rule": "channel",
         "why": "channel rule"}


def _adapter(*, peers=(PEER,)):
    """A bare adapter with the hooks a reaction frame touches."""
    inst = adapter.NostrGatewayAdapter.__new__(adapter.NostrGatewayAdapter)
    inst.platform = "nostr"
    inst._peers = set(peers)
    inst._delivered_ids = deque(maxlen=512)
    inst._approval_prompts = OrderedDict()
    inst._home_hex = ""
    inst._config = None
    inst.acked = []
    inst.delivered = []
    inst.resolved = []
    inst.sent = []

    async def _request(payload, timeout=30.0):
        if payload.get("op") == "ack":
            inst.acked.extend(payload.get("ids") or [])
            return {"type": "ok", "ok": True}
        if payload.get("op") == "send":
            inst.sent.append(payload)
            return {"type": "ok", "ok": True, "message_id": "sent-1"}
        return {"type": "ok", "ok": True}

    async def handle_message(event):
        inst.delivered.append(event)

    inst._request = _request
    inst.handle_message = handle_message
    inst._approval_refusal = lambda *a, **k: (True, "")
    inst._resolve_approval = lambda *a, **k: inst.resolved.append((a, k))
    return inst


def _frame(*, content="👍", authority="instructions", sender=PEER, conversation=ROOM,
           reply_to=TARGET, message_id=REACTION_ID, route=None, profile="") -> dict[str, Any]:
    frame: dict[str, Any] = {
        "type": "reaction",
        "sender": sender,
        "conversation": conversation,
        "content": content,
        "reply_to": reply_to,
        "authority": authority,
        "message_id": message_id,
    }
    if route:
        frame["route"] = dict(route)
    if profile:
        frame["profile"] = profile
    return frame


async def _react(inst, frame):
    return await inst._deliver_reaction(frame, frame["message_id"])


# -- a decision reaches the agent ------------------------------------------

async def test_a_thumbs_up_in_a_room_is_a_yes():
    inst = _adapter()
    await _react(inst, _frame(content="👍"))

    assert len(inst.delivered) == 1
    event = inst.delivered[0]
    assert event.text.startswith("[reaction] 👍 — yes")
    assert TARGET[:8] in event.text
    # The reply must go back to the room, not to the person who reacted.
    assert event.source.chat_id == ROOM
    assert event.source.role_authorized is True
    assert inst.acked == [REACTION_ID]


async def test_a_thumbs_down_is_a_no():
    inst = _adapter()
    await _react(inst, _frame(content="👎"))

    assert len(inst.delivered) == 1
    assert "— no" in inst.delivered[0].text


async def test_a_dm_reaction_answers_in_the_dm():
    inst = _adapter()
    await _react(inst, _frame(content="✅", conversation=PEER))

    assert inst.delivered[0].source.chat_id == PEER


# -- the decision's own reply has a destination ----------------------------

async def test_a_room_the_adapter_never_heard_from_cannot_be_addressed():
    """The failure mode, pinned: a fresh boot remembers no conversation at all."""
    inst = _adapter(peers=())
    result = await inst.send(ROOM, "yes, go ahead")

    assert result.raw_response["skipped"] == "unknown_destination"
    assert inst.sent == []


async def test_a_decision_makes_its_conversation_addressable():
    """A question posted by the daemon (`hng send`) never registered its room here.

    So the reaction that answers it is the only thing that can: without registering the
    conversation the turn runs and its reply is refused as an unknown destination.
    """
    inst = _adapter(peers=())  # a fresh boot, nothing has written here yet
    await _react(inst, _frame(content="👍"))

    assert ROOM in inst._peers
    result = await inst.send(ROOM, "yes, go ahead")

    assert result.success is True
    assert result.raw_response.get("delivered") is not False
    assert "skipped" not in result.raw_response
    assert [payload["to"] for payload in inst.sent] == [ROOM]


# -- the decision runs where the conversation runs -------------------------

async def test_a_routed_reaction_runs_on_its_route(monkeypatch):
    monkeypatch.setattr(adapter, "_get_scoped_secret", lambda name, default=None: "value")
    inst = _adapter()
    await _react(inst, _frame(route=ROUTE))

    event = inst.delivered[0]
    assert event.metadata["nostr_route"]["model"] == "model-b"
    # The reply reports the same route, so the send row says what the turn used.
    assert inst._route_for_chat(ROOM)["provider"] == "p3"


async def test_a_route_that_cannot_be_honoured_holds_the_decision(monkeypatch, caplog):
    """`$KEY is not set` is a hold for a reaction exactly as it is for a message."""
    monkeypatch.setattr(adapter, "_get_scoped_secret", lambda name, default=None: default)
    inst = _adapter()
    with caplog.at_level(logging.ERROR):
        hold = await _react(inst, _frame(route=ROUTE))

    assert hold == adapter._HELD_ROUTE
    assert inst.delivered == []
    assert inst.acked == []  # unacked: the gateway offers the decision again
    assert any(ROUTE_KEY in record.message for record in caplog.records)


async def test_a_routed_reaction_runs_as_its_profile():
    harness.stub_profiles({"default", "ops"})
    inst = _adapter()
    await _react(inst, _frame(profile="ops"))

    assert inst.delivered[0].source.profile == "ops"
    # The room's prompt keys are built for the identity its turns run under.
    assert inst._chat_profiles[ROOM] == "ops"


async def test_a_reaction_naming_a_profile_hermes_lacks_is_refused(caplog):
    harness.stub_profiles({"default"})
    inst = _adapter()
    with caplog.at_level(logging.ERROR):
        await _react(inst, _frame(profile="ghost"))

    assert inst.delivered == []
    assert inst.acked == [REACTION_ID], "a refusal is final; do not replay it forever"
    assert any("ghost" in record.message and "does not have" in record.message
               for record in caplog.records)


# -- what stays an opinion ------------------------------------------------

async def test_a_heart_is_still_an_opinion():
    inst = _adapter()
    await _react(inst, _frame(content="❤️"))

    assert inst.delivered == []
    assert inst.acked == [REACTION_ID]


async def test_a_stranger_reaction_is_dropped():
    inst = _adapter()
    await _react(inst, _frame(content="👍", authority="none", sender=OTHER))

    assert inst.delivered == []
    assert inst.acked == [REACTION_ID]


async def test_a_replay_does_not_become_a_second_decision():
    inst = _adapter()
    frame = _frame(content="👍")
    await _react(inst, frame)
    await _react(inst, frame)

    assert len(inst.delivered) == 1
    assert inst.acked == [REACTION_ID, REACTION_ID]


# -- the approval path is untouched ---------------------------------------

async def test_a_reaction_on_a_live_prompt_still_resolves_the_gate():
    inst = _adapter()
    inst._approval_prompts[TARGET] = (ROOM, f"agent:main:nostr:dm:{ROOM}", "req-1")

    await _react(inst, _frame(content="👍"))

    assert inst.delivered == []          # a gate answer is not chat
    assert len(inst.resolved) == 1
    assert TARGET not in inst._approval_prompts  # consumed: one reaction, one gate


async def test_a_second_reaction_on_an_answered_prompt_is_not_a_turn():
    """The spent-prompt guard: the gate is gone, and the next 👍 is not a fresh yes."""
    inst = _adapter()
    inst._approval_prompts[TARGET] = (ROOM, f"agent:main:nostr:dm:{ROOM}", "req-1")

    await _react(inst, _frame(content="👍"))
    assert inst.delivered == [], "the first reaction answered the gate"

    await _react(inst, _frame(content="👍", message_id="a" * 64))

    assert inst.delivered == [], "a spent prompt is not a decision about what came next"
    assert inst.acked == [REACTION_ID, "a" * 64]
