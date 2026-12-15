"""A refused delivery must say why, not log `{}`.

The daemon can answer `ok: false` without an `errors` map — during a restart, or when no
publish relay was tried. The adapter used to pass `json.dumps(errors or {})` straight through,
so Hermes logged `[Nostr] Send failed (attempt 1/2, retrying in 2.3s): {}` twice and then gave
up, with the one line that would have explained it thrown away. These cases pin the composed
message: whatever the frame carries is used, and an empty frame still says something true.
"""

from __future__ import annotations

from adapter_harness import load_adapter

adapter = load_adapter("nostr_adapter_send_failure")


def test_a_refused_relay_is_named():
    text = adapter._delivery_failure(
        {"type": "delivery", "ok": False, "errors": {"wss://relay.day.ag/chat": "timeout"}})
    assert "relay.day.ag" in text and "timeout" in text
    assert text != "{}"


def test_an_empty_frame_still_says_something_true():
    text = adapter._delivery_failure({"type": "delivery", "ok": False})
    assert text and text != "{}"
    assert "without naming a reason" in text


def test_the_error_string_wins_over_a_missing_map():
    text = adapter._delivery_failure({"ok": False, "error": "marmot plane is not enabled"})
    assert text == "marmot plane is not enabled"


def test_the_relays_that_were_tried_are_named_when_nothing_else_is():
    text = adapter._delivery_failure(
        {"ok": False, "relays": {"nip17": {"wss://relay.one": False}}})
    assert "relay.one" in text and "no relay accepted" in text


def test_a_list_of_errors_is_joined():
    text = adapter._delivery_failure({"ok": False, "errors": ["refused", "unreachable"]})
    assert text == "refused, unreachable"


def test_the_message_is_bounded():
    text = adapter._delivery_failure({"ok": False, "error": "x" * 1000})
    assert len(text) == 300
