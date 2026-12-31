"""The verdict on the PR: one NIP-22 kind-1111 comment, and the guard that reads it.

The event shape is the one ngit 3.0.5 actually publishes (`ngit pr comment`): root
`E`/`K`/`P`, parent `e`/`k`/`p`, and no `a` tag. The merge-route tests run the real
`scripts/merge_pr.sh` with a fake `ngit` on PATH, so what is under test is the file the
operator runs, not a re-implementation of it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import nostr_sdk as sdk
import pytest

from hermes_nostr_gateway import cli, ngit_config
from hermes_nostr_gateway import ngit_verdict as verdicts
from hermes_nostr_gateway.control import as_hex
from hermes_nostr_gateway.crypto import sign_event
from hermes_nostr_gateway.ngit_labels import Label, label_event

PR = "ab" * 32
RELAY = "wss://relay.example"
AUTHOR = sdk.Keys.generate()
REVIEWER = sdk.Keys.generate()

REPO = Path(__file__).resolve().parents[1]
MERGE = REPO / "scripts" / "merge_pr.sh"
GUARD = REPO / "scripts" / "worker_push_guard.sh"


def key(keys: sdk.Keys) -> str:
    return keys.public_key().to_hex()


# -- the event ----------------------------------------------------------------

def test_a_verdict_is_a_nip22_comment_on_the_pr_root():
    event = verdicts.comment_event(pr_id=PR, body="Verdict: approved",
                                   created_at=1700000000, author=key(AUTHOR))

    assert event["kind"] == 1111
    assert event["content"] == "Verdict: approved"
    assert event["created_at"] == 1700000000
    assert event["tags"] == [
        ["E", PR], ["K", "1618"], ["P", key(AUTHOR)],
        ["e", PR], ["k", "1618"], ["p", key(AUTHOR)],
    ]
    # A NIP-22 comment carries no `a`: a reader that filters by the repository address can
    # never see one, which is why matching is by the root `E` everywhere.
    assert not any(tag[0] == "a" for tag in event["tags"])


def test_a_comment_with_no_known_pr_author_omits_the_p_tags():
    event = verdicts.comment_event(pr_id=PR, body="Verdict: approved", created_at=1)
    assert event["tags"] == [["E", PR], ["K", "1618"], ["e", PR], ["k", "1618"]]


def test_the_published_event_is_what_the_label_pass_reads_back():
    """One event, two readers: the label pass parses the same comment the guard sees."""
    from hermes_nostr_gateway import ngit_labels

    event = verdicts.comment_event(pr_id=PR, body="Verdict: approved", created_at=1700000000,
                                   author=key(AUTHOR))
    signed = sign_event(event, REVIEWER)
    signed["relay"] = RELAY

    found = ngit_labels.newest_verdict([signed])

    assert found is not None
    assert (found.label, found.event_id, found.author) == (
        "approved", signed["id"], key(REVIEWER))
    sdk.Event.from_json(json.dumps(signed)).verify()


# -- the verdict, on the card --------------------------------------------------

def a_task_comment(comment_id: int, body: str, *, created_at: int = 1000) -> dict:
    return {"id": comment_id, "body": body, "created_at": created_at, "author": "review"}


def test_the_card_s_verdict_is_the_newest_comment_that_states_one():
    found = verdicts.card_verdict("t_1", [
        a_task_comment(1, "Reviewed the diff; gates are green."),
        a_task_comment(2, "Verdict: approved\n\nOne nit, not blocking.", created_at=1100),
        a_task_comment(3, "Follow-up: published the event as 1f5b76d9."),
    ])

    assert found is not None
    assert (found.task_id, found.comment_id, found.label, found.created_at) == (
        "t_1", 2, "approved", 1100)
    assert found.body == "Verdict: approved\n\nOne nit, not blocking."


def test_a_newer_unreadable_verdict_stops_the_search():
    """An older approval must not be published over a newer verdict nobody parsed."""
    assert verdicts.card_verdict("t_1", [
        a_task_comment(1, "Verdict: approved"),
        a_task_comment(2, "Verdict: ???", created_at=1100),
    ]) is None


def test_a_card_with_no_verdict_comment_states_nothing():
    assert verdicts.card_verdict("t_1", [a_task_comment(1, "Thinking about it.")]) is None


# -- publishing ----------------------------------------------------------------

class FakeRelays:
    """A relay set that records what it was asked to hold and serves it back."""

    def __init__(self, *, accept: bool = True, serve: bool = True):
        self.events: list[dict] = []
        self.accept = accept
        self.serve = serve
        self.publish_calls = 0

    @property
    def comments(self) -> list[dict]:
        return [event for event in self.events if event.get("kind") == 1111]

    @property
    def labels(self) -> list[dict]:
        return [event for event in self.events if event.get("kind") == 1985]

    @property
    def deletions(self) -> list[dict]:
        return [event for event in self.events if event.get("kind") == 5]

    def publish(self, event: dict, relays, secret: str | None = None):
        self.publish_calls += 1
        # A duplicate is not a new event: an ngit idempotent publish is the same id.
        if not any(held.get("id") == event.get("id") for held in self.events):
            self.events.append(event)
        return {relay: (self.accept, None if self.accept else "blocked: not allowed")
                for relay in relays}

    def read(self, pr_id: str):
        if not self.serve:
            return []
        return [(RELAY, dict(event, relay=RELAY)) for event in self.comments]

    def read_labels(self, pr_id: str):
        if not self.serve:
            return []
        return [(RELAY, dict(event, relay=RELAY)) for event in self.labels]


def a_publisher(relays: FakeRelays, keys: sdk.Keys = REVIEWER) -> verdicts.VerdictPublisher:
    return verdicts.VerdictPublisher([RELAY], secret=keys.secret_key().to_hex(),
                                     publish=relays.publish, read=relays.read,
                                     read_labels=relays.read_labels)


def test_publishing_signs_one_event_as_the_review_identity_and_reads_it_back():
    relays = FakeRelays()

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=1700000000,
                                 author=AUTHOR.public_key().to_bech32())

    assert result.ok and not result.existing
    assert result.relays == (RELAY,)
    assert result.event == relays.comments[0]["id"]
    event = relays.comments[0]
    assert event["pubkey"] == key(REVIEWER)
    assert event["kind"] == 1111
    assert event["content"] == "Verdict: approved"
    assert event["created_at"] == 1700000000
    assert ["E", PR] in event["tags"]
    sdk.Event.from_json(json.dumps(event)).verify()


def test_the_same_verdict_comment_signs_the_same_event():
    """Idempotency is the event: same words, same second, same id -- a retry is a duplicate."""
    first, second = FakeRelays(), FakeRelays()

    a_publisher(first)(PR, "Verdict: changes-requested", created_at=1700000000)
    a_publisher(second)(PR, "Verdict: changes-requested", created_at=1700000000)

    assert first.comments[0]["id"] == second.comments[0]["id"]


def test_a_verdict_already_on_the_pr_from_this_key_is_not_published_twice():
    """A reviewer who published by hand is not given a second copy by the bridge."""
    relays = FakeRelays()
    already = sign_event(verdicts.comment_event(
        pr_id=PR, body="Verdict: approved", created_at=1, author=key(AUTHOR)), REVIEWER)
    relays.events.append(already)

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=1700000000)

    assert result.ok and result.existing
    assert result.event == already["id"]
    # The comment is not republished; its label half is still finished.
    assert [event["id"] for event in relays.comments] == [already["id"]]
    assert len(relays.labels) == 1


def test_an_identical_verdict_older_than_the_tip_does_not_cover_it():
    """A re-review approves again in the same words: the old event approved an older tip."""
    relays = FakeRelays()
    older = sign_event(verdicts.comment_event(
        pr_id=PR, body="Verdict: approved", created_at=1000, author=key(AUTHOR)), REVIEWER)
    relays.events.append(older)

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=2000,
                                 covers_after=1500)

    assert result.ok and not result.existing
    assert len(relays.comments) == 2
    assert relays.comments[-1]["id"] != older["id"]
    assert len(relays.labels) == 1


def test_a_relay_that_serves_nothing_back_is_a_failure():
    """A signed event is not a published one: the thread has to show it."""
    relays = FakeRelays(serve=False)

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=1700000000)

    assert not result.ok
    assert "served it back" in result.error


def test_a_relay_that_refuses_the_key_is_reported():
    relays = FakeRelays(accept=False)

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=1700000000)

    assert not result.ok
    assert "blocked" in result.error


def test_publishing_with_no_relays_is_a_failure_not_a_silent_success():
    result = verdicts.VerdictPublisher([], secret=REVIEWER.secret_key().to_hex())(
        PR, "Verdict: approved", created_at=1700000000)
    assert not result.ok and "no relays" in result.error


def test_a_publisher_with_no_review_key_publishes_neither_half():
    """The key removed is the whole act refused, never a label signed by someone else."""
    relays = FakeRelays()

    result = verdicts.VerdictPublisher([RELAY], secret="", publish=relays.publish,
                                       read=relays.read,
                                       read_labels=relays.read_labels)(
        PR, "Verdict: approved", created_at=1700000000, tip=TIP)

    assert not result.ok and "no review identity" in result.error
    assert relays.comments == [] and relays.labels == []


def test_publishing_a_verdict_publishes_the_label_with_it():
    """One act, one signature: the comment and the word a client renders."""
    relays = FakeRelays()
    tip = "a" * 40

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=1700000000, tip=tip)

    assert result.ok and result.label == "approved" and result.label_event
    assert len(relays.comments) == 1 and len(relays.labels) == 1
    label = relays.labels[0]
    assert label["pubkey"] == key(REVIEWER)
    assert label["kind"] == 1985
    assert ["L", "#t"] in label["tags"] and ["l", "approved", "#t"] in label["tags"]
    assert ["e", PR] in label["tags"]
    # The public artefact names the revision on its own, without the comment beside it.
    assert f"Tip: {tip}" in label["content"]
    sdk.Event.from_json(json.dumps(label)).verify()


def test_the_label_half_is_idempotent_on_its_own_words():
    relays = FakeRelays()
    tip = "a" * 40
    first = a_publisher(relays)(PR, "Verdict: approved", created_at=1, tip=tip)
    published = len(relays.labels)

    again = a_publisher(relays)(PR, "Verdict: approved", created_at=1, tip=tip)

    assert again.ok and len(relays.labels) == published
    assert again.label_event == first.label_event
    assert relays.deletions == []


def test_a_re_review_retracts_the_reviewer_s_previous_label():
    relays = FakeRelays()
    first = a_publisher(relays)(PR, "Verdict: changes-requested", created_at=1, tip=EARLIER)
    assert first.label_event

    again = a_publisher(relays)(PR, "Verdict: approved", created_at=2, tip=TIP)

    assert again.ok and again.label_event != first.label_event
    assert any(event["kind"] == 5 and ["e", first.label_event] in event["tags"]
               for event in relays.deletions)


def test_the_reviewer_does_not_retract_another_key_s_label():
    """A maintainer's label is a second signature, and NIP-09 could not remove it anyway."""
    relays = FakeRelays()
    foreign = sign_event(label_event(pr_id=PR, address="", label="approved",
                                     created_at=1), STRANGER)
    relays.events.append(foreign)

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=2, tip=TIP)

    assert result.ok
    assert not any(event["kind"] == 5 and ["e", foreign["id"]] in event["tags"]
                   for event in relays.deletions)


def test_a_reviewing_claim_is_signed_by_the_reviewer_and_replaces_the_previous_word():
    """The claim is the reviewer's third word: the same key, the same one-wide column."""
    relays = FakeRelays()
    earlier = a_publisher(relays)(PR, "Verdict: changes-requested", created_at=1, tip=EARLIER)
    assert earlier.label_event

    event_id, error = a_publisher(relays).ensure_label(
        PR, label="reviewing", tip=TIP, address="")

    assert event_id and not error
    claim = next(event for event in relays.labels if event["id"] == event_id)
    assert claim["pubkey"] == key(REVIEWER)
    assert ["L", "#t"] in claim["tags"] and ["l", "reviewing", "#t"] in claim["tags"]
    assert ["e", PR] in claim["tags"]
    assert f"Tip: {TIP}" in claim["content"]
    # The verdict label the same key published before is retracted -- a re-review's claim
    # replaces the previous verdict's label, the same way a verdict replaces a claim.
    assert any(event["kind"] == 5 and ["e", earlier.label_event] in event["tags"]
               for event in relays.deletions)
    sdk.Event.from_json(json.dumps(claim)).verify()


def test_a_verdict_replaces_the_reviewing_claim():
    relays = FakeRelays()
    claim, error = a_publisher(relays).ensure_label(PR, label="reviewing", tip=TIP)
    assert claim and not error

    result = a_publisher(relays)(PR, "Verdict: approved", created_at=3, tip=TIP)

    assert result.ok and result.label_event and result.label_event != claim
    assert any(event["kind"] == 5 and ["e", claim] in event["tags"]
               for event in relays.deletions)
    newest = [event for event in relays.labels if event["id"] == result.label_event][0]
    assert ["l", "approved", "#t"] in newest["tags"]


def test_clearing_the_reviewing_claim_retracts_only_that_word():
    relays = FakeRelays()
    pub = a_publisher(relays)
    claim, _error = pub.ensure_label(PR, label="reviewing", tip=TIP)
    assert claim

    ok, error = pub.clear_label(PR, label="reviewing")

    assert ok and not error
    assert any(event["kind"] == 5 and ["e", claim] in event["tags"]
               for event in relays.deletions)


def test_clearing_a_claim_never_retracts_a_verdict_label():
    """An ended claim is not a verdict: `clear_label` leaves the record of a review alone."""
    relays = FakeRelays()
    result = a_publisher(relays)(PR, "Verdict: approved", created_at=1, tip=TIP)
    assert result.ok and result.label_event

    ok, error = a_publisher(relays).clear_label(PR, label="reviewing")

    assert ok and not error
    assert not any(event["kind"] == 5 and ["e", result.label_event] in event["tags"]
                   for event in relays.deletions)


# -- the merge guard's half ----------------------------------------------------

#: The tip the merge would apply, and an earlier one: two full ids, as `ls-remote` prints them.
TIP = "a" * 40
EARLIER = "b" * 40
#: A third key: a valid npub that is not the author and not a permitted reviewer.
STRANGER = sdk.Keys.generate()


def a_green_ci(tip: str = TIP) -> dict:
    """The run the guard's fifth question reads: a success for the tip."""
    return {"runs": [{"commit": tip, "conclusion": "success"}]}


def a_view(pr_author: sdk.Keys, *comments: dict, tip: str = TIP,
           ci: Optional[dict] = None) -> dict:
    """A `pr view --json` mapping: the thread, and a green run for the tip by default.

    The CI run is the fifth question the guard asks, so a fixture about the other four has to
    answer it -- otherwise every test of a permitted approval would refuse for the wrong
    reason. A test about the workflows passes its own `ci`.
    """
    view = {"author": pr_author.public_key().to_bech32(), "comments": list(comments)}
    view["ci"] = a_green_ci(tip) if ci is None else ci
    return view


def a_comment(keys: sdk.Keys, body: str, *, created_at: int = 1000,
              event_id: str = "") -> dict:
    return {"author": keys.public_key().to_bech32(), "body": body,
            "created_at": created_at, "id": event_id or f"{created_at:064d}"}


def an_approval(keys: sdk.Keys, tip: str = TIP, **kwargs) -> dict:
    """One `Verdict: approved` comment naming the tip it covers, as the pass publishes it."""
    return a_comment(keys, f"Verdict: approved\n\nReasoning.\n\nTip: {tip}", **kwargs)


def a_guard(view: dict, *, reviewers=(REVIEWER,), tip: str = TIP):
    """The guard, called the way `main` calls it: with the allowlist and the current tip."""
    return verdicts.check_authorship(view, reviewers=[key(who) for who in reviewers], tip=tip)


def test_a_permitted_reviewer_approving_the_current_tip_permits_the_merge():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER)))

    assert found.ok, found.why
    assert found.label == "approved"
    assert found.signer == REVIEWER.public_key().to_bech32()
    assert found.covers == TIP and found.tip == TIP
    assert found.verdict is not None and key(REVIEWER) == as_hex(found.verdict.author)


def test_a_verdict_from_outside_the_allowlist_is_refused_and_names_the_npub():
    """The label pass honours `ngit.reviewers`; so does the thing that gates the merge."""
    found = a_guard(a_view(AUTHOR, an_approval(STRANGER)))

    assert not found.ok
    assert STRANGER.public_key().to_bech32() in found.why
    assert "not a configured reviewer" in found.why and "ngit.reviewers" in found.why


def test_no_configured_reviewer_means_no_verdict_permits_a_merge():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER)), reviewers=())

    assert not found.ok
    assert "no reviewer is configured" in found.why


def test_an_approval_of_an_earlier_tip_is_refused():
    """The revision moved after the review; the word no longer covers the work."""
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER, tip=EARLIER)))

    assert not found.ok
    assert EARLIER[:8] in found.why and TIP[:8] in found.why
    assert "review the new tip" in found.why


def test_a_re_review_of_the_new_tip_permits_the_merge():
    """The refusal is not a dead end: a reviewer approving the tip there now is enough."""
    found = a_guard(a_view(
        AUTHOR,
        an_approval(REVIEWER, tip=EARLIER, created_at=1000),
        an_approval(REVIEWER, tip=TIP, created_at=2000,
                    event_id="c" * 64),
    ))

    assert found.ok, found.why
    assert found.covers == TIP


def test_an_approval_that_names_no_tip_is_refused():
    found = a_guard(a_view(AUTHOR, a_comment(REVIEWER, "Verdict: approved")))

    assert not found.ok
    assert "does not name the tip" in found.why


def test_the_guard_uses_the_tip_carried_on_the_view_when_none_is_given():
    """`read_view` puts the PR's head on the view, so the common call needs no `--tip`."""
    view = a_view(AUTHOR, an_approval(REVIEWER))
    view["tip"] = TIP

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)])

    assert found.ok, found.why
    assert found.tip == TIP and found.covers == TIP


def test_an_explicit_tip_still_overrides_the_one_the_view_carries():
    """The override is deliberate: an operator checking a revision means exactly that one."""
    view = a_view(AUTHOR, an_approval(REVIEWER))
    view["tip"] = TIP

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=EARLIER)

    assert not found.ok
    assert "the approval covers tip" in found.why


def test_a_changes_request_from_a_permitted_reviewer_is_refused():
    """A verdict is not an approval: the newest word decides, and this one says no."""
    found = a_guard(a_view(
        AUTHOR,
        an_approval(REVIEWER, created_at=1000),
        a_comment(REVIEWER, f"Verdict: changes-requested\n\nTwo fixes.\n\nTip: {TIP}",
                  created_at=2000, event_id="d" * 64),
    ))

    assert not found.ok
    assert "asks for changes" in found.why


def test_the_pr_authors_own_verdict_is_refused():
    found = a_guard(a_view(AUTHOR, an_approval(AUTHOR, tip=TIP)))

    assert not found.ok
    assert "own" in found.why and "different npub" in found.why


def test_the_same_key_is_recognised_whatever_the_spelling():
    """npub and hex are the same signature; the guard compares keys, not strings."""
    view = {"author": key(AUTHOR), "comments": [an_approval(AUTHOR, tip=TIP)]}
    assert not verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP).ok


def test_no_verdict_on_the_pr_is_refused():
    found = a_guard(a_view(AUTHOR, a_comment(REVIEWER, "Looks fine.")))

    assert not found.ok
    assert "no verdict" in found.why


def test_an_unreadable_verdict_is_refused():
    found = a_guard(a_view(AUTHOR, a_comment(REVIEWER, "Verdict: ???")))

    assert not found.ok
    assert "cannot be read" in found.why


def test_the_newest_verdict_decides_who_signed_it():
    """An old second opinion does not cover a PR the author then approved themselves."""
    found = a_guard(a_view(
        AUTHOR,
        an_approval(REVIEWER, created_at=1000),
        an_approval(AUTHOR, created_at=2000, event_id="e" * 64),
    ))

    assert not found.ok
    assert "own" in found.why


# -- the label as a verdict ---------------------------------------------------

def a_label(keys: sdk.Keys, value: str = "approved", *, created_at: int = 1000,
            tip: str = "", event_id: str = "") -> Label:
    """A live review label, signed by `keys`, as the relays serve it."""
    return Label(value=value, event_id=event_id or f"{created_at:064d}",
                 created_at=created_at, relay=RELAY, author=key(keys),
                 content=label_event(pr_id=PR, address="", label=value, tip=tip,
                                     created_at=created_at)["content"])


def test_a_permitted_reviewer_s_label_is_an_approval_on_its_own():
    """The person labelled the PR in a client; the guard does not make them say it twice."""
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, created_at=2000)])

    assert found.ok, found.why
    assert found.source == "label" and found.label == "approved"
    assert found.covers == TIP and found.signer == REVIEWER.public_key().to_bech32()


def test_a_maintainer_s_label_needs_no_tip():
    """A label is attached to the revision it is on; a person approves the change, not a hash."""
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, created_at=2000)])

    assert found.ok, found.why
    assert found.covers == TIP


def test_a_label_published_before_the_tip_does_not_cover_it():
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 2000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, created_at=1000)])

    assert not found.ok
    assert "published before" in found.why and "new tip" in found.why


def test_a_label_with_an_explicit_tip_is_checked_against_it():
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, created_at=2000, tip=EARLIER)])

    assert not found.ok
    assert EARLIER[:8] in found.why and TIP[:8] in found.why


def test_the_author_s_own_label_is_not_an_approval():
    """A self-signed label is the same self-review the comment route refuses."""
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(AUTHOR, created_at=2000)])

    assert not found.ok
    assert "own" in found.why and "different npub" in found.why
    assert found.source == "label"


def test_a_stranger_s_label_is_not_an_approval():
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(STRANGER, created_at=2000)])

    assert not found.ok
    assert "not a configured reviewer" in found.why


def test_a_changes_requested_label_is_a_refusal():
    found = verdicts.check_authorship(
        {"author": key(AUTHOR), "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()},
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, "changes-requested", created_at=2000)])

    assert not found.ok
    assert "asks for changes" in found.why


def test_a_newer_verdict_comment_supersedes_the_label():
    """The newest statement wins, whichever artefact carries it."""
    found = verdicts.check_authorship(
        a_view(AUTHOR, a_comment(REVIEWER, f"Verdict: changes-requested\n\nTip: {TIP}",
                                 created_at=3000, event_id="d" * 64)),
        reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, created_at=2000)])

    assert not found.ok
    assert "asks for changes" in found.why and found.source == "comment"


def test_a_newer_label_supersedes_an_older_verdict_comment():
    view = a_view(AUTHOR, a_comment(REVIEWER, f"Verdict: changes-requested\n\nTip: {TIP}",
                                    created_at=1000, event_id="d" * 64))
    view["tip_at"] = 1000
    found = verdicts.check_authorship(
        view, reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, created_at=3000)])

    assert found.ok, found.why
    assert found.source == "label"


# -- the maintainer's word as a verdict ---------------------------------------

@pytest.mark.parametrize("body", [
    "Rebase and merge",
    "  rebase and merge.  ",
    "LGTM",
    "Approved!",
    "approve",
    "merge it",
    "ship it",
    "Merge",
])
def test_a_permitted_reviewer_s_plain_approval_on_the_current_tip_permits_the_merge(body):
    """The operator's word on the PR is enough: no `Verdict:` syntax, no second signature."""
    view = {**a_view(AUTHOR, a_comment(REVIEWER, body, created_at=2000)),
            "tip": TIP, "tip_at": 1000}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert found.ok, found.why
    assert found.source == "comment" and found.label == "approved"
    assert found.signer == REVIEWER.public_key().to_bech32()
    assert found.covers == TIP and found.verdict is not None and found.verdict.plain


@pytest.mark.parametrize("body", [
    "changes-requested", "changes requested", "Don't merge", "not yet", "NOT YET!",
])
def test_a_permitted_reviewer_s_plain_refusal_blocks_the_merge(body):
    """A refusal is a verdict too: it overrules an earlier approval instead of being prose."""
    view = {**a_view(
        AUTHOR,
        a_comment(REVIEWER, "Rebase and merge", created_at=1000, event_id="a" * 64),
        a_comment(REVIEWER, body, created_at=2000, event_id="b" * 64),
    ), "tip": TIP, "tip_at": 100}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert "asks for changes" in found.why and found.source == "comment"


def test_a_stranger_s_plain_merge_comment_is_not_an_approval():
    view = {**a_view(AUTHOR, a_comment(STRANGER, "Rebase and merge", created_at=2000)),
            "tip": TIP, "tip_at": 1000}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert STRANGER.public_key().to_bech32() in found.why
    assert "not a configured reviewer" in found.why


def test_the_pr_authors_own_plain_merge_comment_is_refused():
    view = {**a_view(AUTHOR, a_comment(AUTHOR, "Rebase and merge", created_at=2000)),
            "tip": TIP, "tip_at": 1000}

    found = verdicts.check_authorship(view, reviewers=[key(AUTHOR), key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert "own" in found.why and "different npub" in found.why


def test_a_plain_approval_older_than_the_tip_does_not_cover_it():
    """A bare phrase says nothing about a commit; it covers the head it was written on."""
    view = {**a_view(AUTHOR, a_comment(REVIEWER, "Rebase and merge", created_at=1000)),
            "tip": TIP, "tip_at": 2000}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert "published before" in found.why and "new tip" in found.why


def test_a_plain_approval_that_names_a_tip_covers_that_tip_even_when_older():
    body = f"Rebase and merge\n\nTip: {TIP}"
    view = {**a_view(AUTHOR, a_comment(REVIEWER, body, created_at=1000)),
            "tip": TIP, "tip_at": 2000}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert found.ok, found.why
    assert found.covers == TIP


def test_a_plain_approval_that_names_an_earlier_tip_is_still_refused():
    body = f"Rebase and merge\n\nTip: {EARLIER}"
    view = {**a_view(AUTHOR, a_comment(REVIEWER, body, created_at=2000)),
            "tip": TIP, "tip_at": 1000}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert EARLIER[:8] in found.why and TIP[:8] in found.why


def test_a_later_plain_refusal_comment_overrules_an_earlier_plain_approval():
    view = {**a_view(
        AUTHOR,
        a_comment(REVIEWER, "Rebase and merge", created_at=1000, event_id="a" * 64),
        a_comment(REVIEWER, "Don't merge", created_at=2000, event_id="b" * 64),
    ), "tip": TIP, "tip_at": 100}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert "asks for changes" in found.why and found.source == "comment"


def test_a_later_changes_requested_label_overrules_a_plain_approval():
    view = {**a_view(AUTHOR, a_comment(REVIEWER, "Rebase and merge", created_at=1000)),
            "tip": TIP, "tip_at": 100}
    found = verdicts.check_authorship(
        view, reviewers=[key(REVIEWER)], tip=TIP,
        labels=[a_label(REVIEWER, "changes-requested", created_at=2000)])

    assert not found.ok
    assert "asks for changes" in found.why and found.source == "label"


@pytest.mark.parametrize("body", [
    "Preview ready: https://preview.example/mastery/p/ab/token",
    "Rebase is needed — it won't apply as it stands: docs/ngit-bridge.md conflicts.",
    "Looks fine to me.",
])
def test_prose_on_the_pr_root_is_not_a_verdict(body):
    view = {**a_view(AUTHOR, a_comment(REVIEWER, body, created_at=2000)),
            "tip": TIP, "tip_at": 1000}

    found = verdicts.check_authorship(view, reviewers=[key(REVIEWER)], tip=TIP)

    assert not found.ok
    assert "no verdict" in found.why


def test_the_check_exits_zero_for_a_maintainers_merge_comment(monkeypatch, capsys):
    guard_env(monkeypatch)
    view = {**a_view(AUTHOR, a_comment(REVIEWER, "Rebase and merge", created_at=2000)),
            "tip": TIP, "tip_at": 1000}
    monkeypatch.setattr(verdicts, "read_view", lambda pr: view)

    assert verdicts.main([PR, "--tip", TIP]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and REVIEWER.public_key().to_bech32() in out


def test_the_guard_s_label_read_keeps_the_signer():
    """`ngit pr view` renders a label as a string; the guard needs the key that signed it."""
    label = a_label(REVIEWER, created_at=2000)
    state = SimpleNamespace(prs={PR: SimpleNamespace(labels=(label,))})

    found = verdicts.read_labels(PR, relays=[RELAY], reader=lambda ids: state)

    assert found == (label,)
    assert found[0].author == key(REVIEWER)


def test_the_guard_s_label_read_that_fails_is_empty_not_a_crash(capsys):
    def boom(ids):
        raise RuntimeError("relay down")

    assert verdicts.read_labels(PR, relays=[RELAY], reader=boom) == ()
    assert "relay down" in capsys.readouterr().err


# -- the tip marker ------------------------------------------------------------

def test_an_abbreviated_tip_matches_the_full_id():
    """`Tip: 45f4e8b` is how a person writes a revision, and it is enough to identify one."""
    assert verdicts.same_commit("45f4e8b", "45f4e8b" + "c" * 33)
    assert verdicts.same_commit("45f4e8b" + "c" * 33, "45f4e8b")


def test_a_marker_too_short_to_identify_a_commit_matches_nothing():
    assert not verdicts.same_commit("45f4", "45f4" + "c" * 36)
    assert not verdicts.same_commit("", TIP)


def test_the_tip_is_read_from_the_verdict_s_own_line():
    assert verdicts.verdict_tip(f"Verdict: approved\n\nTip: {TIP.upper()}") == TIP
    assert verdicts.verdict_tip("Verdict: approved\n\ntip: 45f4e8b") == "45f4e8b"
    # Prose is not a marker: "reviewed the tip at ..." says nothing a merge can compare.
    assert verdicts.verdict_tip("Verdict: approved\n\nI read the tip at 45f4e8b.") == ""


def test_the_publisher_appends_the_tip_the_reviewer_did_not_write():
    published = verdicts.with_tip("Verdict: approved\n\nLooks right.", TIP)

    assert published == f"Verdict: approved\n\nLooks right.\n\nTip: {TIP}"
    assert verdicts.verdict_tip(published) == TIP
    # Idempotent: a second pass over an already-stamped body changes nothing.
    assert verdicts.with_tip(published, TIP) == published


def test_the_reviewer_s_own_tip_line_is_left_exactly_as_written():
    body = "Verdict: approved\n\nTip: 45f4e8b\n\nScope: this covers that revision."
    assert verdicts.with_tip(body, TIP) == body


# -- the tip, from the PR's own events -----------------------------------------

def an_event(kind: int, *, event_id: str, pubkey: str, created_at: int,
             tags: list[list[str]], content: str = "") -> dict:
    return {"id": event_id, "kind": kind, "pubkey": pubkey, "created_at": created_at,
            "tags": tags, "content": content}


def a_tip_read(roots: list[dict], revisions: list[tuple[str, dict]], *,
               maintainers: tuple[str, ...] = (), maintainer_revisions: bool = True):
    """The two reads `read_tip` makes, stood in for: one by ids, one by `#E`."""

    def fetch(**kwargs):
        assert kwargs["ids"] == [PR]
        assert kwargs["kinds"] == [1618]
        return roots

    def fetch_tagged(**kwargs):
        assert kwargs["tag"] == "E" and kwargs["values"] == [PR]
        assert kwargs["kinds"] == [1619]
        return revisions

    return verdicts.read_tip(PR, relays=[RELAY], fetch=fetch, fetch_tagged=fetch_tagged,
                             maintainers=maintainers,
                             maintainer_revisions=maintainer_revisions)


def test_the_newest_revision_names_the_pr_s_head():
    """A revision is how a PR moves; the newest `c` is the commit a merge would apply."""
    root, old, new = "1" * 40, "2" * 40, "3" * 40
    found = a_tip_read(
        [an_event(1618, event_id=PR, pubkey=key(AUTHOR), created_at=1000,
                  tags=[["c", root]])],
        [(RELAY, an_event(1619, event_id="a" * 64, pubkey=key(AUTHOR), created_at=1500,
                          tags=[["E", PR], ["c", old]])),
         (RELAY, an_event(1619, event_id="b" * 64, pubkey=key(AUTHOR), created_at=2000,
                          tags=[["E", PR], ["c", new]]))],
    )

    assert (found.commit, found.at, found.error) == (new, 2000, "")


def test_a_pr_with_no_revision_uses_the_tip_on_its_root():
    """`ngit pr send` writes the head of the branch it published as the root's `c`."""
    found = a_tip_read(
        [an_event(1618, event_id=PR, pubkey=key(AUTHOR), created_at=1000,
                  tags=[["c", TIP]])],
        [],
    )

    assert found.commit == TIP and found.error == ""


def test_a_stranger_s_revision_does_not_move_the_tip():
    """Only the PR's author or one of the repository's maintainers may move its head; anyone
    else could pin a merge to a commit nobody reviewed."""
    root = "1" * 40
    found = a_tip_read(
        [an_event(1618, event_id=PR, pubkey=key(AUTHOR), created_at=1000,
                  tags=[["c", root]])],
        [(RELAY, an_event(1619, event_id="a" * 64, pubkey=key(STRANGER), created_at=2000,
                          tags=[["E", PR], ["c", EARLIER]]))],
    )

    assert found.commit == root


def test_a_maintainers_revision_moves_the_tip():
    """The guard's rule is the pass's: with `maintainer_revisions` on, a maintainer's kind-1619
    moves the head the merge would land -- otherwise the loop the pass opens cannot close."""
    root = "1" * 40
    found = a_tip_read(
        [an_event(1618, event_id=PR, pubkey=key(AUTHOR), created_at=1000,
                  tags=[["c", root]])],
        [(RELAY, an_event(1619, event_id="a" * 64, pubkey=key(STRANGER), created_at=2000,
                          tags=[["E", PR], ["c", EARLIER]]))],
        maintainers=(key(STRANGER),),
    )

    assert found.commit == EARLIER


def test_the_strict_rule_leaves_a_maintainers_revision_out_of_the_tip():
    """`maintainer_revisions: false` is the root-author-only rule, on the guard as in the pass."""
    root = "1" * 40
    found = a_tip_read(
        [an_event(1618, event_id=PR, pubkey=key(AUTHOR), created_at=1000,
                  tags=[["c", root]])],
        [(RELAY, an_event(1619, event_id="a" * 64, pubkey=key(STRANGER), created_at=2000,
                          tags=[["E", PR], ["c", EARLIER]]))],
        maintainers=(key(STRANGER),), maintainer_revisions=False,
    )

    assert found.commit == root


def test_a_pr_whose_record_names_no_commit_names_no_tip():
    found = a_tip_read(
        [an_event(1618, event_id=PR, pubkey=key(AUTHOR), created_at=1000, tags=[])],
        [],
    )

    assert found.commit == "" and "names no tip" in found.error


def test_a_root_that_never_answered_says_which_reads_were_made():
    found = a_tip_read([], [])

    assert found.commit == ""
    assert "no kind-1618 event" in found.error and "1 relay(s)" in found.error


def test_the_tip_source_resolves_the_maintainers_the_pass_uses(monkeypatch):
    """The seam the widened pass leaves open: the guard's tip read is handed the pass's own
    list -- the announcement's maintainers unioned with `ngit.maintainers` -- and
    `ngit.maintainer_revisions`, so a co-maintainer's revision re-opens the review *and* the
    merge guard then reads the tip the reviewer approved."""
    from hermes_nostr_gateway.ngit import RepoRef

    announced = RepoRef(address="30617:" + "a" * 64 + ":test", relays=(RELAY,),
                        maintainers=(key(STRANGER),))
    seen: dict[str, object] = {}
    named: list[str] = []

    def read(root, *, relays, secret=None, maintainers=(), maintainer_revisions=True):
        named.extend(maintainers)
        seen.update(root=root, relays=tuple(relays),
                    maintainer_revisions=maintainer_revisions)
        return verdicts.Tip(commit=TIP)

    monkeypatch.setattr(verdicts, "read_tip", read)
    tip_of, why = verdicts.repository_tip_source(
        {"ngit": {"maintainers": [REVIEWER.public_key().to_bech32()],
                  "maintainer_revisions": False}},
        announced, ".")

    assert why == ""
    assert tip_of is not None and tip_of(PR).commit == TIP
    assert seen["root"] == PR and seen["relays"] == (RELAY,)
    assert {as_hex(who) for who in named} == {key(REVIEWER), key(STRANGER)}
    assert seen["maintainer_revisions"] is False


def a_view_process(view: dict) -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=json.dumps(view), stderr="")


def test_read_view_carries_the_tip_the_events_name():
    """`ngit pr view` has no tip; `read_view` asks the record and puts the answer on the view."""
    root = sdk.Nip19Event(sdk.EventId.parse(PR), kind=sdk.Kind(1618)).to_bech32()
    asked: list[str] = []

    view = verdicts.read_view(
        PR, runner=lambda *a, **k: a_view_process({"id": root, "comments": []}),
        tips=lambda pr: asked.append(pr) or verdicts.Tip(commit=TIP, at=2000))

    assert asked == [PR]
    assert view["tip"] == TIP and view["tip_at"] == 2000


def test_read_view_records_why_a_tip_could_not_be_read():
    root = sdk.Nip19Event(sdk.EventId.parse(PR), kind=sdk.Kind(1618)).to_bech32()

    view = verdicts.read_view(
        PR, runner=lambda *a, **k: a_view_process({"id": root, "comments": []}),
        tips=lambda pr: verdicts.Tip(error="no relays are configured"))

    assert view["tip_error"] == "no relays are configured" and "tip" not in view


def test_the_check_derives_the_tip_from_the_events_when_none_is_given(monkeypatch, capsys):
    """The done-when: `python -m ... <pr>` with no `--tip` names the revision itself."""
    from hermes_nostr_gateway.ngit import RepoRef

    guard_env(monkeypatch)
    announced = RepoRef(address="30617:" + "a" * 64 + ":test", relays=(RELAY,))
    monkeypatch.setattr(verdicts, "repository_announcement", lambda repo: announced)
    monkeypatch.setattr(verdicts, "read_tip",
                        lambda root, *, relays, secret=None, maintainers=(),
                        maintainer_revisions=True: verdicts.Tip(commit=TIP))
    seen: dict[str, object] = {}

    def view(pr, *, tips=None):
        seen["tips"] = tips
        found = a_view(AUTHOR, an_approval(REVIEWER))
        found["tip"] = tips(PR).commit if tips is not None else ""
        return found

    monkeypatch.setattr(verdicts, "read_view", view)

    assert verdicts.main([PR]) == 0
    assert seen["tips"] is not None
    assert "OK" in capsys.readouterr().out


def test_an_explicit_tip_is_the_override_and_needs_no_event_read(monkeypatch):
    """`--tip` is the operator naming the revision; the events are not consulted at all."""
    guard_env(monkeypatch)

    def boom(*args, **kwargs):
        raise AssertionError("the events were read despite an explicit --tip")

    monkeypatch.setattr(verdicts, "repository_tip_source", boom)
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr: a_view(AUTHOR, an_approval(REVIEWER)))

    assert verdicts.main([PR, "--tip", TIP]) == 0


# -- the merge route -----------------------------------------------------------

def git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                   capture_output=True, text=True, timeout=120)


def clean_env(**extra: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if name not in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "Guard Test", "GIT_AUTHOR_EMAIL": "guard@example.invalid",
                "GIT_COMMITTER_NAME": "Guard Test",
                "GIT_COMMITTER_EMAIL": "guard@example.invalid"})
    env.update(extra)
    return env


@pytest.fixture()
def merge_route(tmp_path: Path) -> SimpleNamespace:
    """A throwaway clone carrying the real scripts, a symlink to this tree's src, and a fake
    `ngit` that answers `pr view` from a JSON file the test writes.

    The clone also carries the `config.yaml` the guard reads its reviewer allowlist from, and a
    `pr/test` ref on the origin: the tip the merge would apply comes from `ls-remote`, so the
    fixture has to have one.
    """
    env = clean_env()
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    git(tmp_path, "init", "--bare", "-b", "master", str(origin), env=env)
    git(tmp_path, "init", "-b", "master", str(repo), env=env)
    git(repo, "remote", "add", "origin", str(origin), env=env)
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    git(repo, "add", "a.txt", env=env)
    git(repo, "commit", "-qm", "one", env=env)
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/master", env=env)
    # The PR's branch, and the tip the approval must name.
    git(repo, "checkout", "-q", "-b", "pr/test", env=env)
    (repo / "b.txt").write_text("two\n", encoding="utf-8")
    git(repo, "add", "b.txt", env=env)
    git(repo, "commit", "-qm", "two", env=env)
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/pr/test", env=env)
    tip = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, check=True,
                         capture_output=True, text=True, timeout=60).stdout.strip()
    (repo / "scripts").mkdir()
    shutil.copy2(MERGE, repo / "scripts" / "merge_pr.sh")
    shutil.copy2(GUARD, repo / "scripts" / "worker_push_guard.sh")
    (repo / "src").symlink_to(REPO / "src", target_is_directory=True)
    # The one allowlist: `ngit.reviewers`, read by the same resolver the label pass uses. The
    # `store:` names a file that does not exist, so the card check has no links to read and the
    # script does not fall back to whatever config this host holds.
    (repo / "config.yaml").write_text(
        f"store: {tmp_path / 'gateway.db'}\n"
        f"ngit:\n  reviewers: [{key(REVIEWER)}]\n", encoding="utf-8")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "ngit"
    fake.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  repo*) if [ -n \"$FAKE_REPO_JSON\" ]; then cat \"$FAKE_REPO_JSON\";"
        " else printf '{\"is_nostr_repo\": false}\\n'; fi ;;\n"
        "  *--json*) cat \"$FAKE_PR_JSON\" ;;\n"
        "  *apply*) exit 9 ;;\n"
        "  *) printf 'Status: open\\nBranch: %s\\n' \"${FAKE_PR_BRANCH:-pr/test}\" ;;\n"
        "esac\n",
        encoding="utf-8")
    fake.chmod(0o755)
    view = tmp_path / "pr.json"
    return SimpleNamespace(repo=repo, bindir=bindir, view=view, tip=tip,
                           venv=Path(sys.executable).parent.parent)


def run_merge(made: SimpleNamespace, view: dict, **extra: str) -> subprocess.CompletedProcess:
    made.view.write_text(json.dumps(view), encoding="utf-8")
    return subprocess.run(
        ["bash", str(made.repo / "scripts" / "merge_pr.sh"), PR, "--check",
         "--tip", made.tip],
        cwd=made.repo,
        env=clean_env(PATH=f"{made.bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                      VENV=str(made.venv), FAKE_PR_JSON=str(made.view), **extra),
        capture_output=True, text=True, timeout=180,
    )


def test_the_merge_route_refuses_a_self_authored_verdict(merge_route):
    refused = run_merge(merge_route, a_view(AUTHOR, an_approval(AUTHOR, tip=merge_route.tip)))

    assert refused.returncode == 9, refused.stdout + refused.stderr
    assert "REFUSED" in refused.stdout
    assert "different npub" in refused.stdout


def test_the_merge_route_refuses_a_verdict_from_outside_the_allowlist(merge_route):
    """The script's allowlist is the config's, and the refusal says whose key it refused."""
    refused = run_merge(merge_route, a_view(AUTHOR, an_approval(STRANGER,
                                                                 tip=merge_route.tip)))

    assert refused.returncode == 9, refused.stdout + refused.stderr
    assert "REFUSED" in refused.stdout
    assert STRANGER.public_key().to_bech32() in refused.stdout
    assert "not a configured reviewer" in refused.stdout


def test_the_merge_route_lets_a_maintainer_s_approval_through(merge_route, tmp_path):
    """Inheritance, on the route itself: the maintainers come from the checkout's announcement.

    The fake `ngit repo` answers with the repository's confirmed maintainers and the approval
    is signed by one of them -- a key `ngit.reviewers` does not name. The merge reaches the
    apply step (which the fake refuses, as the marker) instead of stopping at exit 9.
    """
    announced = tmp_path / "repo.json"
    announced.write_text(json.dumps({
        "is_nostr_repo": True,
        "confirmed_maintainers": [STRANGER.public_key().to_bech32()],
        "selected_maintainer": key(STRANGER),
        "identifier": "guard-test",
    }), encoding="utf-8")

    past = run_merge(merge_route, a_view(AUTHOR, an_approval(STRANGER, tip=merge_route.tip),
                            tip=merge_route.tip),
                     FAKE_REPO_JSON=str(announced))

    assert "REFUSED" not in past.stdout, past.stdout + past.stderr
    assert past.returncode == 1 and "CONFLICT" in past.stdout


def test_the_merge_route_refuses_an_approval_of_an_earlier_tip(merge_route):
    refused = run_merge(merge_route, a_view(AUTHOR, an_approval(REVIEWER, tip=EARLIER)))

    assert refused.returncode == 9, refused.stdout + refused.stderr
    assert "the approval covers tip" in refused.stdout
    assert merge_route.tip[:8] in refused.stdout


def test_the_merge_route_lets_a_permitted_approval_of_the_current_tip_through(merge_route):
    """Past the guard it reaches the apply step -- which the fake fails, as a marker."""
    past = run_merge(merge_route, a_view(AUTHOR, an_approval(REVIEWER, tip=merge_route.tip), tip=merge_route.tip))

    assert "REFUSED" not in past.stdout
    assert past.returncode == 1 and "CONFLICT" in past.stdout


def test_the_merge_route_lets_a_maintainer_s_merge_comment_through(merge_route):
    """The done-when: a maintainer's plain comment is the only approval, and no override."""
    view = a_view(AUTHOR, a_comment(REVIEWER, "Rebase and merge", created_at=2000),
                  tip=merge_route.tip)
    view["tip_at"] = 1000
    past = run_merge(merge_route, view)

    assert "REFUSED" not in past.stdout, past.stdout + past.stderr
    assert past.returncode == 1 and "CONFLICT" in past.stdout


def test_the_merge_route_refuses_to_run_when_no_tip_can_be_read(merge_route):
    """A guard that cannot name the revision refuses; it never merges on a warning.

    The fixture's checkout is not announced on Nostr, so the guard has no relay set to read
    the PR's newest revision from, and no `--tip` was given. That is "could not run" (3), not
    "ask a reviewer" (9) -- and the merge does not happen.
    """
    merge_route.view.write_text(json.dumps(a_view(AUTHOR, an_approval(REVIEWER))),
                                encoding="utf-8")
    refused = subprocess.run(
        ["bash", str(merge_route.repo / "scripts" / "merge_pr.sh"), PR, "--check"],
        cwd=merge_route.repo,
        env=clean_env(PATH=f"{merge_route.bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                      VENV=str(merge_route.venv), FAKE_PR_JSON=str(merge_route.view)),
        capture_output=True, text=True, timeout=180,
    )

    assert refused.returncode == 3, refused.stdout + refused.stderr
    assert "current tip could not be read" in refused.stdout + refused.stderr
    assert "CONFLICT" not in refused.stdout


def guard_env(monkeypatch, reviewers=(REVIEWER,)) -> None:
    """The check's external reads: the config, the checkout, and the allowlist resolved from it."""
    from hermes_nostr_gateway.ngit import RepoRef

    monkeypatch.setattr("hermes_nostr_gateway.cli.load_config", lambda path=None: {})
    monkeypatch.setattr(verdicts, "repository_announcement", lambda repo: RepoRef())
    monkeypatch.setattr(verdicts, "permitted_reviewers",
                        lambda config, maintainers=(): tuple(key(who) for who in reviewers))


def test_the_guard_uses_a_label_approval_end_to_end(monkeypatch, capsys):
    """The merge route's own entry point reads the label's signer and permits the merge."""
    guard_env(monkeypatch)
    root = sdk.Nip19Event(sdk.EventId.parse(PR), kind=sdk.Kind(1618)).to_bech32()
    monkeypatch.setattr(
        verdicts, "repository_relay_reads",
        lambda config, announcement: verdicts.RelayReads(
            relays=(RELAY,), address="30617:" + "a" * 64 + ":test"))
    monkeypatch.setattr(verdicts, "repository_tip_source", lambda *args: (None, ""))

    def view(pr, *, tips=None):
        return {"id": root, "author": key(AUTHOR), "comments": [], "tip": TIP,
                "tip_at": 1000, "ci": a_green_ci()}

    monkeypatch.setattr(verdicts, "read_view", view)
    monkeypatch.setattr(verdicts, "read_labels",
                        lambda pr, **kwargs: (a_label(REVIEWER, created_at=2000),))

    assert verdicts.main([PR]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "a label" in out


def test_the_guard_s_json_names_a_label_as_the_source(monkeypatch, capsys):
    guard_env(monkeypatch)
    root = sdk.Nip19Event(sdk.EventId.parse(PR), kind=sdk.Kind(1618)).to_bech32()
    monkeypatch.setattr(
        verdicts, "repository_relay_reads",
        lambda config, announcement: verdicts.RelayReads(
            relays=(RELAY,), address="30617:" + "a" * 64 + ":test"))
    monkeypatch.setattr(verdicts, "repository_tip_source", lambda *args: (None, ""))
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr, tips=None: {"id": root, "author": key(AUTHOR),
                                               "comments": [], "tip": TIP, "tip_at": 1000, "ci": a_green_ci()})
    monkeypatch.setattr(verdicts, "read_labels",
                        lambda pr, **kwargs: (a_label(REVIEWER, created_at=2000),))

    assert verdicts.main([PR, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["source"] == "label"


def test_the_check_exits_three_when_the_pr_cannot_be_read(monkeypatch, capsys):
    guard_env(monkeypatch)

    def unreadable(*args, **kwargs):
        raise verdicts.VerdictError("ngit pr view abababab failed: relay unreachable")

    monkeypatch.setattr(verdicts, "read_view", unreadable)
    assert verdicts.main([PR, "--tip", TIP]) == verdicts.EXIT_UNREADABLE
    assert "relay unreachable" in capsys.readouterr().err


def test_the_check_exits_three_when_the_config_cannot_be_read(monkeypatch, capsys):
    def missing(path=None):
        raise SystemExit("no config found: pass --config or create config.yaml")

    monkeypatch.setattr("hermes_nostr_gateway.cli.load_config", missing)
    assert verdicts.main([PR, "--tip", TIP]) == verdicts.EXIT_UNREADABLE
    assert "no config found" in capsys.readouterr().err


def test_the_check_exits_three_when_there_is_no_tip_to_compare_against(monkeypatch, capsys):
    """A guard that cannot name the revision is 3, not 9: nobody is being asked for a re-review."""
    guard_env(monkeypatch)
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr, tips=None: a_view(AUTHOR, an_approval(REVIEWER)))
    assert verdicts.main([PR]) == verdicts.EXIT_UNREADABLE
    assert "current tip could not be read" in capsys.readouterr().err


def test_the_check_exits_zero_for_a_permitted_approval_of_the_tip(monkeypatch, capsys):
    guard_env(monkeypatch)
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr: a_view(AUTHOR, an_approval(REVIEWER)))
    assert verdicts.main([PR, "--tip", TIP]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and REVIEWER.public_key().to_bech32() in out


def test_the_check_exits_nine_for_a_self_review(monkeypatch, capsys):
    guard_env(monkeypatch)
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr: a_view(AUTHOR, an_approval(AUTHOR, tip=TIP)))
    assert verdicts.main([PR, "--tip", TIP]) == verdicts.EXIT_REFUSED
    assert "REFUSED" in capsys.readouterr().err


def test_the_check_exits_nine_for_an_unpermitted_reviewer(monkeypatch, capsys):
    guard_env(monkeypatch)
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr: a_view(AUTHOR, an_approval(STRANGER, tip=TIP)))
    assert verdicts.main([PR, "--tip", TIP]) == verdicts.EXIT_REFUSED
    err = capsys.readouterr().err
    assert STRANGER.public_key().to_bech32() in err and "ngit.reviewers" in err


def test_the_merge_guard_reads_the_allowlist_the_label_pass_reads(monkeypatch, tmp_path):
    """One allowlist, one place: the guard resolves the reviewers through `cli.review_allowlist`.

    That function is what `_ngit_pass` puts into `BridgeConfig.reviewers` before `Sync` is
    built, so the list the label pass filters verdicts with and the list the merge route
    checks them against cannot be two different answers.
    """
    from hermes_nostr_gateway import cli

    identity = tmp_path / "identity.json"
    identity.write_text(json.dumps({"secret_key_hex": sdk.Keys.generate().secret_key().to_hex()}),
                        encoding="utf-8")
    keyfile = tmp_path / "review.hex"
    keyfile.write_text(REVIEWER.secret_key().to_hex() + "\n", encoding="utf-8")
    config = {"identity": {"secret_file": str(identity)},
              "ngit": {"review_secret_file": str(keyfile)}}

    guard = verdicts.permitted_reviewers(config)
    labels = cli.review_allowlist(ngit_config.BridgeConfig.from_config(config["ngit"]))

    assert guard == labels == (key(REVIEWER),)
    # And that resolved list is exactly what the label pass is constructed from.
    bridged = ngit_config.BridgeConfig(reviewers=labels)
    assert {as_hex(who) for who in bridged.reviewers} == {key(REVIEWER)}


def test_a_maintainer_may_approve_without_a_second_reviewers_list():
    """The allowlist is inherited: a repository's maintainer is a reviewer already.

    `ngit.reviewers` names the keys that are *not* maintainers; the maintainers come from the
    repository's own announcement (or `ngit.maintainers`), so a deployment whose owner reviews
    its PRs needs no reviewer entry to say so.
    """
    from hermes_nostr_gateway import cli

    config = {"ngit": {"maintainers": [STRANGER.public_key().to_bech32()]}}
    guard = verdicts.permitted_reviewers(config)
    labels = cli.review_allowlist(ngit_config.BridgeConfig.from_config(config["ngit"]))

    assert guard == labels == (STRANGER.public_key().to_bech32(),)
    found = verdicts.check_authorship(a_view(AUTHOR, an_approval(STRANGER)), reviewers=guard,
                                      tip=TIP)
    assert found.ok, found.why


def test_an_explicit_reviewers_list_adds_to_the_review_role_instead_of_replacing_it(tmp_path):
    """Naming a second reviewer must not cost the review role its own verdicts.

    The role signs the verdict it publishes; if the explicit list replaced its key, the pass
    would publish verdicts it could never read back and its review cards would never close.
    """
    from hermes_nostr_gateway import cli

    keyfile = tmp_path / "review.hex"
    keyfile.write_text(REVIEWER.secret_key().to_hex() + "\n", encoding="utf-8")
    cfg = ngit_config.BridgeConfig(reviewers=(STRANGER.public_key().to_bech32(),),
                            review_secret_file=str(keyfile))

    assert cli.reviewer_keys(cfg) == (STRANGER.public_key().to_bech32(), key(REVIEWER))


def test_verdicts_off_accepts_no_reviewer_even_a_maintainer():
    from hermes_nostr_gateway import cli

    cfg = ngit_config.BridgeConfig(maintainers=(key(STRANGER),), verdicts=False)

    assert cli.review_allowlist(cfg, maintainers=(key(AUTHOR),)) == ()


def test_the_check_reads_the_announced_maintainers_from_the_checkout_it_is_given(monkeypatch):
    """`--repo` is what makes inheritance work on the merge route: the announced checkout's
    maintainers, not whatever directory the guard happened to start in."""
    from hermes_nostr_gateway.ngit import RepoRef

    monkeypatch.setattr("hermes_nostr_gateway.cli.load_config", lambda path=None: {})
    asked: list[str] = []
    monkeypatch.setattr(
        verdicts, "repository_announcement",
        lambda repo: asked.append(str(repo)) or RepoRef(maintainers=(key(STRANGER),)))
    seen: dict[str, tuple] = {}

    def resolved(config, *, maintainers=()):
        seen["maintainers"] = tuple(maintainers)
        return tuple(maintainers)

    monkeypatch.setattr(verdicts, "permitted_reviewers", resolved)
    monkeypatch.setattr(verdicts, "read_view",
                        lambda pr: a_view(AUTHOR, an_approval(STRANGER)))

    assert verdicts.main([PR, "--tip", TIP, "--repo", "/srv/checkout"]) == 0
    assert asked == ["/srv/checkout"]
    assert seen["maintainers"] == (key(STRANGER),)


def test_a_review_key_that_cannot_be_read_is_an_empty_allowlist_and_a_named_reason(
        capsys, tmp_path):
    """An unreadable key file refuses every verdict, and says which file it could not read.

    Empty is the safe direction and it is deliberate: a guard that guessed the key would accept
    a signature it cannot identify. The warning is what keeps it diagnosable -- the merge route
    answers this state with exit 9 ("no reviewer is configured"), which reads as "ask a
    reviewer" about a box that in fact cannot read its own config, so the line naming the file
    is the only thing that tells the two apart.
    """
    from hermes_nostr_gateway import cli

    missing = tmp_path / "review-absent.hex"

    resolved = cli.reviewer_keys(ngit_config.BridgeConfig(review_secret_file=str(missing)))

    assert resolved == ()
    err = capsys.readouterr().err
    assert "reviewers unavailable" in err
    assert str(missing) in err


# -- the configured review identity --------------------------------------------

def a_review_config(tmp_path: Path, *, gateway: str, review: str) -> tuple[dict, object]:

    identity = tmp_path / "identity.json"
    identity.write_text(json.dumps({"secret_key_hex": gateway}), encoding="utf-8")
    keyfile = tmp_path / "review.hex"
    keyfile.write_text(review + "\n", encoding="utf-8")
    return ({"identity": {"secret_file": str(identity)}},
            ngit_config.BridgeConfig(review_secret_file=str(keyfile)))


def test_a_missing_review_key_publishes_nothing_and_says_why():

    secret, why = cli.review_secret_from({"identity": {"secret_file": "/nonexistent"}},
                                         ngit_config.BridgeConfig())

    assert secret == ""
    assert "review_secret_file" in why and "not set" in why


def test_a_distinct_review_key_is_the_identity_that_signs(tmp_path):
    gateway = sdk.Keys.generate().secret_key().to_hex()
    reviewer = sdk.Keys.generate().secret_key().to_hex()

    secret, why = cli.review_secret_from(*a_review_config(tmp_path, gateway=gateway,
                                                          review=reviewer))

    assert secret == reviewer and why == ""


def test_the_gateway_s_own_key_is_refused_as_a_review_identity(tmp_path):
    gateway = sdk.Keys.generate().secret_key().to_hex()

    secret, why = cli.review_secret_from(*a_review_config(tmp_path, gateway=gateway,
                                                          review=gateway))

    assert secret == ""
    assert "self-review" in why


def test_a_permitted_approval_of_a_green_tip_permits_the_merge():
    """The fifth question, answered: the run for the tip is a success."""
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER)))

    assert found.ok, found.why
    assert found.ci is not None and found.ci.green
    assert found.ci.commit == TIP

def test_an_approval_of_a_tip_whose_workflows_are_red_is_refused_naming_the_state():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER),
                           ci={"runs": [{"commit": TIP, "conclusion": "failure"}]}))

    assert not found.ok
    assert found.why == "approved, but the tip's workflows are red (conclusion: failure)"
    assert found.ci is not None and found.ci.state == "red"

def test_an_approval_of_a_tip_no_workflow_ever_saw_is_refused_as_no_result():
    """Absent is not green: nothing resolved means no, as with an unresolved allowlist."""
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER), ci={}))

    assert not found.ok
    assert "no workflow result for this tip" in found.why
    assert "red" not in found.why
    assert found.ci is not None and found.ci.state == "absent"

def test_a_green_run_for_an_earlier_commit_is_not_evidence_about_the_head():
    found = a_guard(a_view(
        AUTHOR, an_approval(REVIEWER),
        ci={"conclusion": "success",
            "runs": [{"commit": EARLIER, "conclusion": "success"}],
            "outdated": [{"commit": EARLIER, "conclusion": "success"}]}))

    assert not found.ok
    assert "no workflow result for this tip" in found.why

def test_a_run_ngit_lists_as_outdated_never_counts_even_for_this_commit():
    """The trap the `ci.outdated` list exists for: a green there is a superseded commit's."""
    found = a_guard(a_view(
        AUTHOR, an_approval(REVIEWER),
        ci={"conclusion": "success", "revision_matched": False, "runs": [],
            "outdated": [{"commit": TIP, "conclusion": "success"}]}))

    assert not found.ok
    assert "no workflow result for this tip" in found.why

def test_a_cancelled_run_is_refused_as_cancelled_not_as_red():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER),
                           ci={"runs": [{"commit": TIP, "conclusion": "cancelled"}]}))

    assert not found.ok
    assert "the tip's workflows were cancelled" in found.why

def test_a_run_still_in_progress_is_not_green():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER),
                           ci={"runs": [{"commit": TIP, "conclusion": None,
                                         "state": "running"}]}))

    assert not found.ok
    assert "still running" in found.why

def test_the_newest_attempt_for_the_commit_decides():
    """A retried run is the run: a later success clears an earlier failure and vice versa."""
    cleared = a_guard(a_view(
        AUTHOR, an_approval(REVIEWER),
        ci={"runs": [{"commit": TIP, "conclusion": "failure", "attempt_of": 1},
                     {"commit": TIP, "conclusion": "success", "attempt_of": 2}]}))
    assert cleared.ok, cleared.why

    broken = a_guard(a_view(
        AUTHOR, an_approval(REVIEWER),
        ci={"runs": [{"commit": TIP, "conclusion": "success", "attempt_of": 1},
                     {"commit": TIP, "conclusion": "failure", "attempt_of": 2}]}))
    assert not broken.ok
    assert "workflows are red" in broken.why

def test_an_unrecognised_conclusion_is_not_a_pass():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER),
                           ci={"runs": [{"commit": TIP, "conclusion": "skipped"}]}))

    assert not found.ok
    assert "red (conclusion: skipped)" in found.why

def test_the_ci_answer_is_read_for_a_commit_spelled_by_prefix():
    found = a_guard(a_view(AUTHOR, an_approval(REVIEWER, tip=TIP[:8]),
                           ci={"runs": [{"commit": TIP, "conclusion": "success"}]}))

    assert found.ok, found.why
    assert found.ci is not None and found.ci.commit == TIP

def test_a_changes_request_is_refused_before_the_workflows_are_asked():
    """The order is a reader's: a no is a no whatever CI says, and the message says which."""
    found = a_guard(a_view(
        AUTHOR,
        a_comment(REVIEWER, f"Verdict: changes-requested\n\nFix it.\n\nTip: {TIP}"),
        ci={"runs": [{"commit": TIP, "conclusion": "failure"}]}))

    assert not found.ok
    assert "asks for changes" in found.why
    assert "workflows" not in found.why
    assert found.ci is None


# -- the workflows, as a value -------------------------------------------------

def test_tip_ci_reads_only_the_run_for_that_commit():
    view = {"ci": {"conclusion": "success",
                   "runs": [{"commit": EARLIER, "conclusion": "success"},
                            {"commit": TIP, "conclusion": "failure"}],
                   "outdated": [{"commit": EARLIER, "conclusion": "success"}]}}

    found = verdicts.tip_ci(view, TIP)

    assert found.state == verdicts.CI_RED
    assert found.commit == TIP and found.runs == 1
    # The aggregate top-level conclusion says success (an older commit's run); it is not read.
    assert not found.green

def test_tip_ci_is_absent_with_no_ci_field_and_with_no_run_for_the_tip():
    assert verdicts.tip_ci({}, TIP).state == verdicts.CI_ABSENT
    assert verdicts.tip_ci({"ci": None}, TIP).state == verdicts.CI_ABSENT
    assert verdicts.tip_ci({"ci": {"runs": []}}, TIP).state == verdicts.CI_ABSENT
    assert verdicts.tip_ci({"ci": {"runs": [{"commit": EARLIER, "conclusion": "success"}]}},
                           TIP).state == verdicts.CI_ABSENT

def test_tip_ci_without_a_tip_is_not_green():
    """No revision to compare against is not a licence to read the newest run."""
    assert verdicts.tip_ci({"ci": {"runs": [{"commit": TIP, "conclusion": "success"}]}},
                           "").state == verdicts.CI_ABSENT

def test_tip_ci_names_a_revision_whose_workflows_are_in_flight():
    """No per-run entry yet, but this revision's workflows are running: waiting, not absent."""
    view = {"ci": {"state": "running", "revision_matched": True, "runs": []}}

    assert verdicts.tip_ci(view, TIP).state == verdicts.CI_RUNNING
    # The same state with no evidence it belongs to this revision is no result, not running.
    assert verdicts.tip_ci({**view, "ci": {**view["ci"], "revision_matched": False}},
                           TIP).state == verdicts.CI_ABSENT

def test_the_merge_route_refuses_a_tip_whose_workflows_are_red(merge_route):
    refused = run_merge(
        merge_route, a_view(AUTHOR, an_approval(REVIEWER, tip=merge_route.tip),
                            ci={"runs": [{"commit": merge_route.tip,
                                          "conclusion": "failure"}]}))

    assert refused.returncode == 9, refused.stdout + refused.stderr
    assert "approved, but the tip's workflows are red" in refused.stdout
    assert "The approval stands" in refused.stdout

def test_the_merge_route_refuses_a_tip_with_no_workflow_result(merge_route):
    refused = run_merge(
        merge_route, a_view(AUTHOR, an_approval(REVIEWER, tip=merge_route.tip), ci={}))

    assert refused.returncode == 9, refused.stdout + refused.stderr
    assert "no workflow result for this tip" in refused.stdout
    assert "red" not in refused.stdout

def test_the_merge_route_does_not_count_a_green_run_on_an_earlier_commit(merge_route):
    refused = run_merge(
        merge_route, a_view(AUTHOR, an_approval(REVIEWER, tip=merge_route.tip),
                            ci={"conclusion": "success",
                                "runs": [{"commit": EARLIER, "conclusion": "success"}],
                                "outdated": [{"commit": EARLIER,
                                              "conclusion": "success"}]}))

    assert refused.returncode == 9, refused.stdout + refused.stderr
    assert "no workflow result for this tip" in refused.stdout
