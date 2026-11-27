"""A yes/no reaction is a decision — in a channel as well as a DM.

`_deliver_reaction` used to have one job: answer an approval prompt. Anything else was
acked and dropped, which is right for ❤️ and wrong for the case this file is named for —
somebody answering the question just asked with 👍, especially in a Concord channel where
a reaction frame is the only shape the plane offers.

The two narrowings are the point: only the policy's `instructions` authority (a bystander's
👍 is an opinion) and only an unambiguous yes/no (🔥 stays a reaction to a message).
"""

from __future__ import annotations

from collections import OrderedDict, deque

import adapter_harness as harness

adapter = harness.load_adapter("nostr_adapter_reaction_decisions")

PEER = "ab" * 32
OTHER = "cd" * 32
ROOM = "concord:" + "12" * 32 + ":" + "34" * 32
REACTION_ID = "f" * 64
TARGET = "e" * 64


def _adapter():
    """A bare adapter with the hooks a reaction frame touches."""
    inst = adapter.NostrGatewayAdapter.__new__(adapter.NostrGatewayAdapter)
    inst.platform = "nostr"
    inst._peers = {PEER}
    inst._delivered_ids = deque(maxlen=512)
    inst._approval_prompts = OrderedDict()
    inst._home_hex = ""
    inst._config = None
    inst.acked = []
    inst.delivered = []
    inst.resolved = []

    async def _request(payload, timeout=30.0):
        if payload.get("op") == "ack":
            inst.acked.extend(payload.get("ids") or [])
        return {"type": "ok", "ok": True}

    async def handle_message(event):
        inst.delivered.append(event)

    inst._request = _request
    inst.handle_message = handle_message
    inst._approval_refusal = lambda *a, **k: (True, "")
    inst._resolve_approval = lambda *a, **k: inst.resolved.append((a, k))
    return inst


def _frame(*, content="👍", authority="instructions", sender=PEER, conversation=ROOM,
           reply_to=TARGET, message_id=REACTION_ID):
    return {
        "type": "reaction",
        "sender": sender,
        "conversation": conversation,
        "content": content,
        "reply_to": reply_to,
        "authority": authority,
        "message_id": message_id,
    }


async def _react(inst, frame):
    await inst._deliver_reaction(frame, frame["message_id"])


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
