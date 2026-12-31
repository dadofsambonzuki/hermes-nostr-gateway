"""The verdict on the PR: the review card's comment, published as NIP-22 kind 1111.

Why this module exists
----------------------
The card is the queue; the PR is the record. A verdict used to live only in the review card's
comments, so a reader of `ngit pr view <pr> --comments` could not see that a review had
happened, and `scripts/merge_pr.sh` had no second signature to check before it merged. This
module is the one writer of that event: it reads the newest verdict comment off the review
card and publishes it **verbatim** as the review identity, and two readers then read the same
event back -- the label pass (`ngit_labels`) and the merge guard.

Two things were measured against ngit 3.0.5 rather than assumed:

* A PR comment is NIP-22 **kind 1111**, not 1622: root `E`/`K`/`P` naming the PR, its kind and
  its author, parent `e`/`k`/`p` naming what the comment replies to (the PR itself for a
  top-level comment), and **no `a` tag** -- so a `#a` filter can never find one. It is also
  why the comment is matched by its root `E`, never by the repository address.
* The body is the comment, exactly. `ngit pr comment --body` publishes the text it is given
  and nothing else: the review's own words are the record, and a summary of them would be a
  second document that can say something the reviewer did not.

Idempotency is the event, not a flag. `created_at` is the verdict comment's own timestamp, so
the same comment always signs to the same event id: a retry republishes the same bytes a relay
already holds (`duplicate:` is success), and a store that lost its row republishes nothing
new. The link row remembers only "this card's comment was published as this event", so a quiet
poll does no work; and before publishing, the PR's own thread is read once for the same text
from the same key -- a verdict the reviewer published by hand is left alone rather than
duplicated. "The same text" includes the `Tip:` marker: a hand comment that names none is
published once more with the marker added, because the words being on the thread does not make
an approval one the merge can match to a revision. If that hand comment is the newer of the
two, `newest_verdict` reads it, so the label can show `approved` while the merge keeps refusing
it -- the refusal is correct, and a re-review of the tip that is there is the answer.

The merge guard uses the other half of the same read: `check_authorship` takes
`ngit pr view <pr> --json --comments` and the PR's label events, and answers with the same
rules the label pass applies — the newest verdict, from a kind-1111 comment (a `Verdict:`
line, or a bare `Rebase and merge` / `LGTM` / `don't merge` phrase from a permitted
reviewer) or an `approved` / `changes-requested` label, must come from a key in
`ngit.reviewers` or the repository's own maintainers (or the review identity derived from
`review_secret_file`), it must approve rather than ask for changes, and it must cover the
tip the merge would land. A review the author wrote about their own work is not a second
signature, a stranger's approval is not a review role's, and an approval of an earlier
revision is not an approval of this one. A label is checked exactly like a comment: the word
without its signer is not a verdict, which is why the guard reads the event rather than the
string `ngit pr view` renders. A plain phrase says yes or no without naming a revision, so
it covers the tip it was written on when it is at least as new as the event that named that
tip — the same revision rule a label follows; prose that is not approval or refusal never
becomes a verdict.

The tip is carried in the verdict itself: the pass appends a `Tip: <sha>` line to every
verdict it publishes, so the merge route compares the revision the reviewer saw against the
branch the merge would apply. Nothing else knows what the reviewer looked at, and a verdict
that does not say is refused rather than assumed to cover what is there now.

The other half of that comparison is knowing the tip. This repository's remote is an ngit
remote, and it advertises no `pr/*` refs -- `git ls-remote` prints a banner and no sha -- while
`ngit pr view` prints no tip either. The PR's own events do: its head is the `c` tag of its
newest kind-1619 revision, or of the kind-1618 root when it has no revision, which is the same
rule `PrFeed.newest_tips` applies in the bridge's pass. `read_view` therefore carries the head
it read (as `tip`), `--tip` stays an override for checking a specific revision deliberately,
and a guard that can read neither refuses to run rather than judging an approval against
nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Optional, Sequence

import nostr_sdk as sdk

from .control import as_hex
from .crypto import parse_secret, pubkey_from_secret, sign_event
from .fetch import fetch_many_blocking, fetch_tagged_blocking
from .ngit_labels import (
    APPROVED,
    KIND_LABEL,
    REVIEWER_LABELS,
    Label,
    Verdict,
    label_event,
    live_label,
    newest_label,
    newest_verdict,
    retraction_event,
    verdict_in,
)
from .publisher import publish as publish_events

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from .ngit import RepoRef

#: A comment is NIP-22. See the module docstring for why 1111 and not 1622.
KIND_COMMENT = 1111

#: The root kind a verdict comment names (`K`/`k`): a pull request.
KIND_PR = 1618

#: A revision: `E` names the PR it updates, `c` the new tip. It is how a PR moves a review
#: from one revision to the next, and it is where the guard's tip comes from.
KIND_PR_REVISION = 1619

#: How many comments one read-back asks a relay for. The verdict is the newest one that
#: states a verdict; the same depth the label pass uses keeps the two reads comparable.
READ_LIMIT = 50

#: How long `ngit pr view` may take on the merge route. This runs before a merge, not on a
#: timer, so it is generous rather than tight.
NGIT_TIMEOUT_S = 120.0

#: The line a verdict uses to name the revision it covers. Written by the publisher when the
#: reviewer did not write one, and read back by the merge guard: a review is a statement about
#: a commit, and a merge needs to know which. `Tip:` and not `tip` alone so the marker cannot
#: be confused with the prose ("reviewed the tip at 45f4e8b") that a reviewer may also write.
TIP_LINE = "Tip:"
_TIP = re.compile(r"^\s*tip\s*:\s*(?P<sha>[0-9a-f]{7,64})\s*$", re.IGNORECASE)

#: How many hex characters an abbreviated commit needs before it can be matched at all. Git's
#: own default abbreviation is 7; anything shorter is a guess, not a revision.
TIP_MIN_CHARS = 7

#: Exit codes of `python -m hermes_nostr_gateway.ngit_verdict` (documented in merge_pr.sh).
#: 9 is "the verdict does not permit the merge"; 3 is "the guard could not run" (no config, no
#: tip, no `ngit`, a reply that is not a PR). 9 and not 5: `scripts/merge_pr.sh` answers 5 for
#: "the live checkout moved", 6 for a commit with no card trailer, 7 for a card that is not in
#: review or done, and 8 for a merge whose applied record did not publish. A shared code would
#: make "ask a reviewer" indistinguishable from any of them.
EXIT_UNREADABLE = 3
EXIT_REFUSED = 9


class VerdictError(RuntimeError):
    """The PR's thread could not be read; the message says what failed."""


# -- the event ----------------------------------------------------------------

def comment_event(*, pr_id: str, body: str, created_at: int = 0,
                  author: str = "") -> dict[str, Any]:
    """One unsigned NIP-22 kind-1111 comment on a PR root.

    `E`/`K` are the root scope and `P` its author; `e`/`k`/`p` are the parent, which for a
    top-level comment is the PR itself. No `a` tag: a NIP-22 comment carries none, and a
    reader that filters on the repository's address would never see it.
    """
    tags: list[list[str]] = [["E", str(pr_id)], ["K", str(KIND_PR)]]
    if author:
        tags.append(["P", str(author)])
    tags.extend([["e", str(pr_id)], ["k", str(KIND_PR)]])
    if author:
        tags.append(["p", str(author)])
    return {
        "kind": KIND_COMMENT,
        "content": str(body),
        "created_at": int(created_at or time.time()),
        "tags": tags,
    }


def _tag_value(event: Mapping[str, Any], letter: str) -> str:
    """The first value of one tag letter on an event, or ""."""
    for tag in event.get("tags") or ():
        if isinstance(tag, (list, tuple)) and len(tag) >= 2 and str(tag[0]) == letter:
            return str(tag[1])
    return ""


def verdict_tip(body: str) -> str:
    """The revision a verdict names it covers, or "" when it names none.

    The last `Tip:` line wins: a review that opens with the tip it read and closes with a
    "Scope: this covers tip X" line is saying the same thing twice, and the closing statement
    is the one about the whole comment. A reviewer who names no tip has not said what they
    looked at, and the merge route refuses that rather than guessing.
    """
    found = ""
    for line in str(body or "").splitlines():
        match = _TIP.match(line)
        if match:
            found = match.group("sha").lower()
    return found


def with_tip(body: str, tip: str) -> str:
    """The verdict as it is published: the reviewer's words, and the tip they cover.

    The reviewer's own `Tip:` line is left exactly as written -- their statement about which
    commit they read is theirs. When they wrote none the pass appends one, because the marker
    is what makes an approval checkable later, and a verdict that cannot be checked is not a
    signature a merge can stand on. Nothing else is added: the prose stays verbatim.
    """
    tip = str(tip or "").strip().lower()
    text = str(body or "").rstrip()
    if not tip or verdict_tip(text):
        return text
    return f"{text}\n\n{TIP_LINE} {tip}".lstrip("\n")


def same_commit(one: str, other: str) -> bool:
    """Whether two spellings name the same commit: equal, or one an abbreviation of the other.

    The marker may be abbreviated (`Tip: 45f4e8b`, which is how a person writes it) and the
    tip from the remote never is. A prefix shorter than git's own default abbreviation is not
    evidence of anything, so it matches nothing.
    """
    left, right = str(one or "").strip().lower(), str(other or "").strip().lower()
    if not left or not right:
        return False
    if left == right:
        return True
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    return len(short) >= TIP_MIN_CHARS and long.startswith(short)


# -- the workflows ------------------------------------------------------------

#: What the tip's CI says, as one of five words. Only `green` is a merge; the rest are refused
#: with the word naming which state it is, because "red" and "no result" want different fixes.
CI_GREEN = "green"
CI_RED = "red"
CI_CANCELLED = "cancelled"
CI_RUNNING = "running"
CI_ABSENT = "absent"

#: A run that was called off is its own word, not red: it says a person stopped it and the
#: answer is to run it again, while red says the work failed and the answer is to read the log.
_CI_CANCELLED = frozenset({"cancelled", "canceled"})

#: Conclusions (and, when a run has no conclusion yet, states) that mean "not settled". A
#: missing conclusion on a run whose state is also missing is *not* here: it is an unknown
#: settled word, and unknown must never read as a pass.
_CI_RUNNING = frozenset({"pending", "queued", "requested", "running", "in_progress",
                         "in-progress", "started", "waiting"})


@dataclass(frozen=True)
class CiState:
    """What the tip's workflows say: green, red, cancelled, still running, or nothing at all.

    `state` is the whole answer and `green` is the only state an approval may merge on.
    `commit` is the revision the run behind the answer was for -- always the tip when one
    matched, empty for `absent` -- so a reader can see the run is the head's and not an older
    commit's. `runs` is how many runs the view held for that commit.
    """

    state: str = CI_ABSENT
    conclusion: str = ""
    commit: str = ""
    runs: int = 0

    @property
    def green(self) -> bool:
        return self.state == CI_GREEN

    @property
    def reason(self) -> str:
        """The one clause a refusal adds after `approved, but`: the state, named."""
        if self.state == CI_GREEN:
            return "the tip's workflows are green"
        if self.state == CI_RED:
            tail = f" (conclusion: {self.conclusion})" if self.conclusion else ""
            return f"the tip's workflows are red{tail}"
        if self.state == CI_CANCELLED:
            return "the tip's workflows were cancelled"
        if self.state == CI_RUNNING:
            return "the tip's workflows are still running"
        return "no workflow result for this tip"

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state, "conclusion": self.conclusion,
                "commit": self.commit, "runs": self.runs}


def _run_order(run: Mapping[str, Any]) -> tuple[int, int]:
    """Which of two runs for one commit is the newer attempt: attempt first, then report."""
    return (int(run.get("attempt_of") or 1),
            int(run.get("reported_at") or run.get("timestamp") or 0))


def _state_of(run: Mapping[str, Any]) -> CiState:
    """One run as a `CiState`. Anything this build does not recognise is not green."""
    conclusion = str(run.get("conclusion") or "").strip().lower()
    state = str(run.get("state") or "").strip().lower()
    commit = str(run.get("commit") or "").strip().lower()
    word = conclusion or state
    if conclusion == "success":
        return CiState(state=CI_GREEN, conclusion=conclusion, commit=commit, runs=1)
    if conclusion in _CI_CANCELLED:
        return CiState(state=CI_CANCELLED, conclusion=conclusion, commit=commit, runs=1)
    if word in _CI_RUNNING:
        return CiState(state=CI_RUNNING, conclusion=conclusion, commit=commit, runs=1)
    # A settled run that is not a success, and a conclusion this build does not know, are
    # both "not green": an unrecognised word must never be read as a pass.
    return CiState(state=CI_RED, conclusion=conclusion or state, commit=commit, runs=1)


def tip_ci(view: Mapping[str, Any], tip: str) -> CiState:
    """What the workflows say about `tip`, from one `ngit pr view --json` mapping.

    The run must be *for that commit*. `ci.runs` are the current revision's; `ci.outdated`
    holds the runs of revisions the PR has moved past, and a green there is a statement about
    a commit the merge would not land -- so it is not read at all. A view whose `ci` is
    missing (an event shape older than the CI field, a branch no workflow watches) is
    `absent`: no result, which is not the same fact as a pass and is refused the same way.

    The newest attempt for the commit decides. A retry after a failure is a new run, and a
    run in progress on top of an older success is not a settled pass; ordering by attempt and
    then by report time is what makes "the run for this commit" one answer rather than a set.
    """
    want = str(tip or "").strip().lower()
    ci = view.get("ci") if isinstance(view, Mapping) else None
    if not want or not isinstance(ci, Mapping):
        return CiState()
    runs = [run for run in (ci.get("runs") or ()) if isinstance(run, Mapping)]
    matching = [run for run in runs if same_commit(str(run.get("commit") or ""), want)]
    if not matching:
        # A revision whose workflows are in flight may have no per-run entry yet. Saying
        # "running" rather than "absent" is the truthful difference between waiting and a
        # branch nothing watches; both refuse, and neither is green.
        if (str(ci.get("state") or "").strip().lower() in _CI_RUNNING
                and ci.get("revision_matched")):
            return CiState(state=CI_RUNNING)
        return CiState()
    found = _state_of(max(matching, key=_run_order))
    return replace(found, runs=len(matching))


# -- the verdict, on the card --------------------------------------------------

@dataclass(frozen=True)
class CardVerdict:
    """The verdict a review card states: the comment's words, and where they live.

    `body` is the comment exactly as the reviewer wrote it -- not a reconstructed line, and
    not the review's first paragraph. `created_at` becomes the published event's timestamp,
    which is what makes a retry the same event rather than a second one.
    """

    task_id: str = ""
    comment_id: int = 0
    label: str = ""
    body: str = ""
    created_at: int = 0


def card_verdict(task_id: str, comments: Iterable[Mapping[str, Any]]) -> Optional[CardVerdict]:
    """The newest verdict comment on a review card, or None when it states none.

    The card is read the way the label pass reads the PR: newest first, prose comments
    skipped, and a comment that states a verdict nobody can parse stops the search -- an
    older verdict must not be published over a newer one that could not be read.
    """
    rows = [row for row in comments or () if isinstance(row, Mapping)]
    rows.sort(key=lambda row: (int(row.get("created_at") or 0), int(row.get("id") or 0)))
    for row in reversed(rows):
        body = str(row.get("body") or "")
        stated = verdict_in(body)
        if stated is None:
            continue
        if not stated:
            return None
        return CardVerdict(task_id=str(task_id), comment_id=int(row.get("id") or 0),
                           label=stated, body=body,
                           created_at=int(row.get("created_at") or 0))
    return None


# -- publishing ---------------------------------------------------------------

@dataclass(frozen=True)
class VerdictResult:
    """What one publish attempt did, in the terms the caller reports.

    `existing` is the idempotent case: the PR already carried this text from this key, so
    nothing was sent. `ok` alone would not say whether anything changed.

    `event` is the verdict comment, `label_event` the kind-1985 label published beside it.
    `ok` covers both halves: a comment that landed while its label did not is a failed act,
    because the next pass must finish it -- the comment is found again and the label retried,
    and no reader is left with an approval whose public word is missing.
    """

    ok: bool = False
    event: str = ""
    relays: tuple[str, ...] = ()
    existing: bool = False
    error: str = ""
    label: str = ""
    label_event: str = ""


#: `read(pr_id) -> [(relay, event), ...]`: the PR root's comments, per relay.
Reader = Callable[[str], Sequence[tuple[str, Mapping[str, Any]]]]

#: `read(pr_id) -> [(relay, event), ...]`: the PR's live kind-1985 events, per relay.
LabelReader = Callable[[str], Sequence[tuple[str, Mapping[str, Any]]]]

#: `publish(pr_id, body, *, created_at, author, covers_after, tip, address) -> VerdictResult`:
#: what the pass calls. One act publishes the comment and the reviewer's label.
VerdictPublisherFn = Callable[..., "VerdictResult"]


def relay_reader(relays: Sequence[str], *, secret: str = "",
                 limit: int = READ_LIMIT) -> Reader:
    """The real reader: one `#E` REQ per relay, the relay that answered kept with the event."""
    urls = tuple(str(url) for url in relays if str(url or "").strip())

    def read(pr_id: str) -> Sequence[tuple[str, Mapping[str, Any]]]:
        return fetch_tagged_blocking(relays=urls, kinds=[KIND_COMMENT], tag="E",
                                     values=[str(pr_id)], limit=limit,
                                     secret=secret or None)

    return read


def label_event_reader(relays: Sequence[str], *, secret: str = "",
                       limit: int = READ_LIMIT) -> LabelReader:
    """The real label reader: one `#e` REQ per relay for the PR's kind-1985 events.

    Reads by `e` alone, for the same reason the pass does: a label event that names the PR
    and carries no repository `a` (the shape `ngit pr label` writes) is still this PR's
    state, and the publisher has to see its own earlier event to replace it rather than
    accumulate a second one.
    """
    urls = tuple(str(url) for url in relays if str(url or "").strip())

    def read(pr_id: str) -> Sequence[tuple[str, Mapping[str, Any]]]:
        return fetch_tagged_blocking(relays=urls, kinds=[KIND_LABEL], tag="e",
                                     values=[str(pr_id)], limit=limit,
                                     secret=secret or None)

    return read


class VerdictPublisher:
    """Publish one verdict as the review identity: the comment and the label, one act.

    Signing is the review role's key, never the gateway's: the guard reads the author of the
    event, and a comment signed by the identity that authored the PR is not a second
    signature. The relay set is the one the pass reads PRs from, so a reader that can see the
    PR can see its verdict.

    The label is part of the act, not a second pass's work. A reader of `ngit pr list` sees
    `approved` and knows who said it because the same key signed it; the comment carries the
    reasoning and the tip, the label carries the word where a client renders it. If the label
    cannot be published the act is reported failed, and the next pass finds the comment and
    retries only the missing half -- never the other way round, because a label without its
    comment would be an approval with no reasons and no tip.
    """

    def __init__(self, relays: Sequence[str], *, secret: str,
                 publish: Callable[..., dict[str, tuple[bool, Optional[str]]]] = publish_events,
                 sign: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
                 read: Optional[Reader] = None,
                 read_labels: Optional[LabelReader] = None,
                 publish_labels: bool = True):
        self.relays = tuple(str(relay) for relay in relays if str(relay or "").strip())
        self._secret = secret
        self._publish = publish
        self._sign = sign
        self._read = read or relay_reader(self.relays, secret=secret)
        self._read_labels = read_labels or label_event_reader(self.relays, secret=secret)
        self.publish_labels = bool(publish_labels)
        self.pubkey = pubkey_from_secret(parse_secret(secret or "")) if secret else ""

    # -- signing and sending -------------------------------------------

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        if self._sign is None:
            keys = sdk.Keys.parse(parse_secret(self._secret))

            def sign(unsigned: dict[str, Any]) -> dict[str, Any]:
                return sign_event(unsigned, keys)

            self._sign = sign
        return self._sign(event)

    def _send(self, event: dict[str, Any]) -> dict[str, tuple[bool, Optional[str]]]:
        if not self.relays:
            return {}
        return self._publish(event, self.relays, secret=self._secret)

    def _send_signed(self, event: dict[str, Any]
                     ) -> tuple[str, dict[str, tuple[bool, Optional[str]]]]:
        signed = self._signed(event)
        return str(signed.get("id") or ""), self._send(signed)

    # -- reading back ---------------------------------------------------

    def _published(self, pr_id: str, body: str, *, covers_after: int = 0) -> str:
        """The event id of an identical comment from this key already on the PR, or "".

        This is what keeps a reviewer who already published the verdict by hand from getting
        a second copy: the text and the key are the identity, and the created_at is not.

        `covers_after` is the tip the verdict has to cover. An identical comment older than
        the PR's current tip does not count -- it approved a tip that has since moved -- so a
        re-review that approves again in exactly the same words still publishes.
        """
        try:
            events = self._read(pr_id) or ()
        except Exception:  # noqa: BLE001 - a read that failed is "nothing found", not a crash
            return ""
        for _relay, event in events:
            if not isinstance(event, Mapping):
                continue
            if int(event.get("kind") or 0) != KIND_COMMENT:
                continue
            if str(event.get("pubkey") or "").lower() != self.pubkey:
                continue
            if str(event.get("content") or "") != body:
                continue
            root = _tag_value(event, "E")
            if root and root != str(pr_id):
                continue
            if covers_after and int(event.get("created_at") or 0) < int(covers_after):
                continue
            return str(event.get("id") or "")
        return ""

    def _seen(self, pr_id: str, event_id: str) -> bool:
        """Whether a relay now serves the event back: a signed event is not a published one."""
        try:
            events = self._read(pr_id) or ()
        except Exception:  # noqa: BLE001 - a read that failed is "not seen"
            return False
        return any(isinstance(event, Mapping) and str(event.get("id") or "") == event_id
                   for _relay, event in events)

    def _live_labels(self, pr_id: str) -> list[Label]:
        """This PR's live labels in the review namespace, or [] when the read failed.

        A read that failed is treated as "none found": the publisher then publishes rather
        than skipping, and a duplicate is retracted by the `reconcile_labels` pass from the
        relay's answer on a later loop. Refusing to publish because a read timed out would
        leave the verdict comment live and the public word missing for ever.
        """
        try:
            events = self._read_labels(pr_id) or ()
        except Exception:  # noqa: BLE001 - a read that failed is "nothing found"
            return []
        found: list[Label] = []
        for _relay, event in events:
            if not isinstance(event, Mapping):
                continue
            label = live_label(event)
            if label is not None and _tag_value(event, "e") in ("", str(pr_id)):
                found.append(label)
        return found

    # -- the label half -------------------------------------------------

    def _publish_label(self, pr_id: str, *, label: str, tip: str = "",
                       address: str = "") -> tuple[str, str]:
        """Publish the reviewer's label, and retire the reviewer's previous one.

        Returns `(event_id, error)`. The same signed event is what makes a retry idempotent:
        the content carries the word and the tip, so a live event that says exactly the same
        thing is the one to keep rather than a reason to sign a second.

        The reviewer's column is one word wide -- the claim (`reviewing`) and the two
        verdicts share it. Publishing any of them retracts every other word this key left
        live, so a verdict replaces the claim it ended and a re-review's claim replaces the
        previous verdict's label. Only this key's events are retracted: another signer's
        `approved` -- a maintainer's, a second reviewer's -- is a second signature, not a
        duplicate, and NIP-09 could not remove it from this key anyway.
        """
        if not self.publish_labels or label not in REVIEWER_LABELS:
            return "", ""
        unsigned = label_event(pr_id=pr_id, address=address, label=label, tip=tip)
        live = self._live_labels(pr_id)
        mine = [item for item in live
                if item.author.lower() == self.pubkey and item.value in REVIEWER_LABELS]
        same = next((item for item in mine if item.content == unsigned["content"]), None)
        if same is not None:
            keep = same.event_id
        else:
            try:
                keep, results = self._send_signed(unsigned)
            except Exception as exc:  # noqa: BLE001 - a signing/publish failure is a report line
                return "", f"label {label}: {type(exc).__name__}: {exc}"[:200]
            if not any(good for good, _why in results.values()):
                reason = next((why for good, why in results.values() if not good),
                              "no relay accepted it")
                return "", f"label {label}: {reason}"[:200]
        errors: list[str] = []
        for item in mine:
            if not item.event_id or item.event_id == keep:
                continue
            try:
                _, results = self._send_signed(
                    retraction_event(item.event_id, created_at=unsigned["created_at"]))
            except Exception as exc:  # noqa: BLE001 - reported, never fatal to the label
                errors.append(f"retract {item.event_id[:8]}: {type(exc).__name__}: {exc}"[:200])
                continue
            if not any(good for good, _why in results.values()):
                reason = next((why for good, why in results.values() if not good),
                              "no relay accepted it")
                errors.append(f"retract {item.event_id[:8]}: {reason}"[:200])
        return keep, "; ".join(errors)

    def ensure_label(self, pr_id: str, *, label: str, tip: str = "",
                     address: str = "") -> tuple[str, str]:
        """Finish a reviewer label half that did not land: the heal the pass calls.

        Used for a verdict whose comment landed without its label, and for a `reviewing`
        claim on a review card the board has claimed and is running.
        """
        return self._publish_label(pr_id, label=label, tip=tip, address=address)

    def clear_label(self, pr_id: str, *, label: str, address: str = "") -> tuple[bool, str]:
        """Retract this key's live events carrying `label`, publishing nothing.

        The end of a claim that produced no verdict: `reviewing` was written when the review
        card was claimed and nothing replaced it -- the card was abandoned or archived, or
        its claim expired. Only the named word goes, and only this key's own events: a
        verdict label is the record of a review that happened, and stays until a newer
        word replaces it.
        """
        if not self.publish_labels or label not in REVIEWER_LABELS:
            return True, ""
        mine = [item for item in self._live_labels(pr_id)
                if item.author.lower() == self.pubkey and item.value == label and item.event_id]
        if not mine:
            return True, ""
        errors: list[str] = []
        now = int(time.time())
        for item in mine:
            try:
                _, results = self._send_signed(retraction_event(item.event_id, created_at=now))
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                errors.append(f"retract {item.event_id[:8]}: {type(exc).__name__}: {exc}"[:200])
                continue
            if not any(good for good, _why in results.values()):
                reason = next((why for good, why in results.values() if not good),
                              "no relay accepted it")
                errors.append(f"retract {item.event_id[:8]}: {reason}"[:200])
        return not errors, "; ".join(errors)

    # -- the call -------------------------------------------------------

    def __call__(self, pr_id: str, body: str, *, created_at: int = 0,
                 author: str = "", covers_after: int = 0, tip: str = "",
                 address: str = "") -> VerdictResult:
        """Publish the verdict and its label, unless both are already on the PR.

        `author` is the PR author's key, written into `P`/`p` so the thread says whose work
        the verdict is about. It is advisory metadata; the authorship rule lives in
        `check_authorship`, which reads the event's own signature.

        `covers_after` is the current tip's time: an identical verdict from this key that
        predates it does not cover the tip, so it does not stand in for this one.

        `tip` is the revision this verdict is about, and it is published **in** the comment
        (`with_tip`) and in the label: the merge route reads it back and refuses an approval
        whose tip is not the branch's head, so the revision a reviewer saw is part of the
        record rather than something the merge has to infer from timestamps.

        `address` is the repository coordinate the label names; empty is a deployment whose
        repository has no NIP-34 address, and the label then cannot be published either.
        """
        if not self.relays:
            return VerdictResult(error="no relays to publish a verdict to")
        if not self._secret:
            return VerdictResult(error="no review identity to sign with")
        published = with_tip(body, tip)
        stated = verdict_in(published) or ""
        existing = self._published(pr_id, published, covers_after=covers_after)
        if existing:
            event_id = existing
            landed = self.relays
        else:
            try:
                signed = self._signed(comment_event(pr_id=pr_id, body=published,
                                                   created_at=created_at,
                                                   author=as_hex(author) or str(author or "")))
            except Exception as exc:  # noqa: BLE001 - a signing failure is a report line
                return VerdictResult(error=f"{type(exc).__name__}: {exc}"[:200])
            event_id = str(signed.get("id") or "")
            try:
                results = self._send(signed)
            except Exception as exc:  # noqa: BLE001 - a publisher may raise; the pass may not die
                return VerdictResult(error=f"{type(exc).__name__}: {exc}"[:200])
            landed = tuple(relay for relay, (good, _why) in results.items() if good)
            if not landed:
                reason = next((why for good, why in results.values() if not good),
                              "no relay accepted it")
                return VerdictResult(error=str(reason or "no relay accepted it")[:200])
            if not self._seen(pr_id, event_id):
                return VerdictResult(
                    error="the verdict was signed and accepted, but no relay served it back "
                          "on the PR; the next pass asks again", relays=landed)
        label_event_id, label_error = self._publish_label(
            pr_id, label=stated, tip=tip, address=address)
        if label_error and not label_event_id:
            # The comment is the record and the merge guard can read it; the public word is
            # missing, so the act is not finished. The next pass finds the comment and
            # retries only this half.
            return VerdictResult(ok=False, event=event_id, relays=tuple(landed),
                                 existing=bool(existing), label=stated,
                                 error=f"the verdict landed but its label did not ({label_error})"
                                 [:200])
        return VerdictResult(ok=True, event=event_id, relays=tuple(landed),
                             existing=bool(existing), label=stated,
                             label_event=label_event_id,
                             error=(f"label: {label_error}"[:200] if label_error else ""))


# -- the merge guard's half ----------------------------------------------------

@dataclass(frozen=True)
class Authorship:
    """Whether the PR's newest verdict permits a merge, and why not when it does not.

    `ok` is about the merge, and it is a conjunction of four answers, each of which the
    message names when it fails: somebody signed it, that somebody is a permitted reviewer,
    they approved rather than asked for changes, and the approval covers the tip the merge
    would land.

    `covers` is the revision the verdict names it saw (the `Tip:` line), and `tip` the one the
    merge would apply.
    """

    ok: bool = False
    why: str = ""
    author: str = ""
    verdict: Optional[Verdict] = None
    event: str = ""
    covers: str = ""
    tip: str = ""
    reviewers: int = 0
    #: Which artefact stated the verdict: `comment` or `label`. A reader that sees the
    #: word `approved` in a client should be able to find out what said it.
    source: str = ""
    #: What the tip's workflows said when the guard asked. Filled only once every earlier
    #: question passed, so a `ci` that is not green is always the refusal.
    ci: Optional[CiState] = None

    @property
    def label(self) -> str:
        return self.verdict.label if self.verdict is not None else ""

    @property
    def signer(self) -> str:
        return _npub(self.verdict.author) if self.verdict is not None else ""


def _as_verdict_events(comments: Iterable[Any]) -> list[dict[str, Any]]:
    """`ngit pr view --json` comments as the events `newest_verdict` reads.

    The CLI spells a comment's author `author` and its text `body`; the relay event spells
    them `pubkey` and `content`. One place converts, so the guard and the label pass cannot
    disagree about what the newest verdict is.
    """
    events: list[dict[str, Any]] = []
    for comment in comments or ():
        if not isinstance(comment, Mapping):
            continue
        events.append({
            "kind": KIND_COMMENT,
            "id": str(comment.get("id") or ""),
            "pubkey": str(comment.get("author") or ""),
            "content": str(comment.get("body") or ""),
            "created_at": int(comment.get("created_at") or 0),
        })
    return events


def check_authorship(view: Mapping[str, Any], *, reviewers: Sequence[str] = (),
                     tip: str = "", labels: Iterable[Label] = (),
                     tip_at: int = 0) -> Authorship:
    """Whether `ngit pr view --json --comments` carries a verdict that permits a merge.

    Three artefacts state a verdict, and the newest one wins: a kind-1111 `Verdict:` comment
    (`newest_verdict`), a kind-1985 `approved`/`changes-requested` label (`newest_label`),
    and a kind-1111 comment from a permitted reviewer whose whole body is a bare approval or
    refusal phrase ("Rebase and merge", "LGTM", "don't merge"). All three are read, because
    a maintainer who comments "Rebase and merge" on a PR has said the word where the record
    is, and making them repeat it in `Verdict:` syntax is how an approval gets lost. The
    plain comment's signer is checked exactly like the `Verdict:` comment's and the label's:
    it must be a permitted reviewer, not the PR's author, and it must say yes rather than no.
    A comment that is neither approval nor refusal (a preview link, a review's reasoning) is
    prose and stays ignored.

    A `Verdict:` comment's approval must name the tip it covers (`Tip:`); that is a statement
    about a commit, and the merge route compares it with the branch head. A label's approval
    either names a tip in its own content (the review bot writes one) or is as new as the
    current tip event: a label is attached to the PR as it stands, so a maintainer who labels
    the current revision has approved it without copying a hash. A bare phrase carries no
    syntax to make it name a tip, so it follows the label's rule -- it names its tip in a
    `Tip:` line or covers the head when it is at least as new as the event that named that
    head; one older than the tip event approved an earlier revision and is refused. That is
    the revision `stale` is about.

    `reviewers` is the resolved verdict allowlist -- the repository's maintainers, then
    `ngit.reviewers`, then the review role -- resolved by one function (`cli.review_allowlist`)
    that the label pass, `Sync.reviewers` and this guard all read, so there is one answer to
    "whose word counts". It defaults to empty on purpose: nothing resolved means **no verdict
    permits a merge**, never "anyone who tags the PR".

    Falling back to "the author looked at it", to a stranger's approval, or to an approval of
    whatever used to be on the branch is the direction that lands unreviewed work, so none of
    the three is a fallback: each is a refusal that names what it saw.

    `tip` is the revision the merge would land. When the caller does not name one, the view's
    own `tip` is used: `read_view` reads it from the PR's newest revision or root, so the
    common case needs no `--tip` at all. An explicit tip is an override and is still compared
    -- an operator checking a specific revision deliberately means exactly that one.
    """
    author = str(view.get("author") or "")
    comment = newest_verdict(_as_verdict_events(view.get("comments") or ()))
    labelled = newest_label(labels)
    source = "comment"
    newest = comment
    if labelled is not None and (
            comment is None
            or (labelled.created_at, labelled.event_id) > (comment.created_at,
                                                           comment.event_id)):
        newest = labelled
        source = "label"
    allowed = {as_hex(value) for value in reviewers if str(value or "").strip()}
    tip = str(tip or view.get("tip") or "").strip().lower()
    tip_at = int(tip_at or view.get("tip_at") or 0)
    if newest is None:
        return Authorship(why="no verdict on the PR: no comment and no label states one",
                          author=author, tip=tip, reviewers=len(allowed))
    if not newest.readable:
        return Authorship(why="the newest verdict states a verdict that cannot be read",
                          author=author, verdict=newest, tip=tip, reviewers=len(allowed))
    who = as_hex(newest.author)
    if not who:
        return Authorship(why=f"the verdict's author {newest.author!r} is not a key",
                          author=author, verdict=newest, event=newest.event_id, tip=tip,
                          reviewers=len(allowed), source=source)
    if who == as_hex(author):
        return Authorship(why=f"the newest verdict is the PR author's own ({_npub(author)});"
                              " a merge needs a verdict from a different npub",
                          author=author, verdict=newest, event=newest.event_id, tip=tip,
                          reviewers=len(allowed), source=source)
    if not allowed:
        return Authorship(why="no reviewer is configured (`ngit.reviewers`, or a maintainer of"
                              " the repository), so no verdict permits a merge",
                          author=author, verdict=newest, event=newest.event_id, tip=tip,
                          source=source)
    if who not in allowed:
        return Authorship(
            why=(f"the newest verdict was signed by {_npub(newest.author)}, which is not a"
                 " configured reviewer (`ngit.reviewers`) and not a maintainer of the"
                 " repository; a merge needs a verdict from a permitted reviewer"),
            author=author, verdict=newest, event=newest.event_id, tip=tip,
            reviewers=len(allowed), source=source)
    if newest.label != APPROVED:
        return Authorship(
            why=(f"the newest verdict from {_npub(newest.author)} asks for changes"
                 f" ({newest.label}); a merge does not overrule it -- review the fix and"
                 " approve the tip first"),
            author=author, verdict=newest, event=newest.event_id, tip=tip,
            reviewers=len(allowed), source=source)
    covers = verdict_tip(newest.body)
    if not covers and (source == "label" or newest.plain):
        # A label is attached to the PR as it stands, and a bare phrase says the word without
        # naming a revision. One published after the event that named the current tip covers
        # that tip; one published before it is an approval of an earlier revision, and the
        # bridge marks it `stale`.
        if tip_at and newest.created_at and newest.created_at >= tip_at:
            covers = tip
        elif (source == "label" and comment is not None
              and comment.label == newest.label and as_hex(comment.author) == who):
            # The same signer's comment supplies the tip the label's own content omits.
            covers = verdict_tip(comment.body)
    if not covers:
        if source == "label":
            why = (f"the approval label from {_npub(newest.author)} names no tip and was"
                   " published before the PR's current revision, so the merge cannot show it"
                   " covers what would land -- label the new tip, or approve it by comment"
                   " naming the tip")
        elif newest.plain:
            why = (f"the approval from {_npub(newest.author)} names no tip and was published"
                   " before the PR's current revision, so the merge cannot show it covers"
                   " what would land -- comment on the new tip, or name the tip in a `Tip:`"
                   " line")
        else:
            why = (f"the approval from {_npub(newest.author)} does not name the tip it covers;"
                   " the merge cannot show it covers the current revision -- ask for a"
                   " re-review")
        return Authorship(
            why=why, author=author, verdict=newest, event=newest.event_id, tip=tip,
            reviewers=len(allowed), source=source)
    if not tip:
        return Authorship(
            why=("the PR's current tip could not be read from its events (no revision or"
                 " root names one) and none was given, so the approval cannot be matched"
                 " to a revision"),
            author=author, verdict=newest, event=newest.event_id, covers=covers,
            reviewers=len(allowed), source=source)
    if not same_commit(covers, tip):
        return Authorship(
            why=(f"the approval covers tip {short(covers)}, but the PR is now at"
                 f" {short(tip)}: review the new tip before merging"),
            author=author, verdict=newest, event=newest.event_id, covers=covers, tip=tip,
            reviewers=len(allowed), source=source)
    # The last gate, read here and not at review time: CI can turn red after the verdict,
    # and an approval is a judgement about the code while the run is a fact about the commit.
    ci = tip_ci(view, tip)
    if not ci.green:
        return Authorship(
            why=f"approved, but {ci.reason}",
            author=author, verdict=newest, event=newest.event_id, covers=covers, tip=tip,
            reviewers=len(allowed), source=source, ci=ci)
    return Authorship(ok=True, author=author, verdict=newest, event=newest.event_id,
                      covers=covers, tip=tip, reviewers=len(allowed), source=source, ci=ci)


def _npub(key: str) -> str:
    """A key as npub, which is how a person recognises it; the input when it is not one."""
    try:
        return sdk.PublicKey.parse(str(key or "")).to_bech32()
    except Exception:  # noqa: BLE001 - an unparseable key is printed as it came
        return str(key or "")


def short(value: str) -> str:
    """An id a person can match without counting 56 characters."""
    text = str(value or "")
    return text[:8] if len(text) > 8 else text


# -- the merge guard's entry point --------------------------------------------

@dataclass(frozen=True)
class Tip:
    """The revision a PR's own record says is its head, and why when none could be read.

    `commit` is a full commit id: the `c` tag of the PR's newest kind-1619 revision, or of
    the kind-1618 root when it has no revision. `at` is the event time that named it, which
    is what tells a verdict written before the tip from one written for it.
    """

    commit: str = ""
    at: int = 0
    error: str = ""


#: `tip_of(root_hex) -> Tip`: the reader `read_view` asks for the head a PR is at.
TipSource = Callable[[str], "Tip"]

#: How many revisions one tip read asks each relay for. A revision is a force-push, not a
#: commit; this is a ceiling, not a page.
TIP_READ_LIMIT = 100


@dataclass(frozen=True)
class RelayReads:
    """Where a PR's own events are read from: the pass's relay set and the repo's address."""

    relays: tuple[str, ...] = ()
    secret: Optional[str] = None
    address: str = ""
    error: str = ""


def read_tip(pr_id: str, *, relays: Sequence[str], secret: Optional[str] = None,
             maintainers: Sequence[str] = (), maintainer_revisions: bool = True,
             fetch: Optional[Callable[..., list[dict[str, Any]]]] = None,
             fetch_tagged: Optional[Callable[..., list[Any]]] = None) -> Tip:
    """The head the PR's own events name, read from the relays the PR lives on.

    Two exact reads, because one PR is one event and its revisions name it: the kind-1618
    root by id, and the kind-1619 revisions by `#E`. A repository-wide read would have to
    page history to find a PR that has been quiet, and its answer would then depend on how
    busy the repository has been since -- not a property a merge gate may have.

    A revision moves the tip when the pass would fold it: when its author is the PR's own,
    or -- with `maintainer_revisions` on, the default -- one of `maintainers`, the keys the
    pass resolves for the repository (the announcement's maintainers unioned with
    `ngit.maintainers`). Anyone else's kind-1619 could otherwise pin a merge to a commit
    nobody reviewed. The fold itself is `PrFeed.newest_tips`, the pass's own rule, so the
    guard and the pass cannot disagree about which commit a PR is at; `maintainers` is the
    pass's list for the same reason. An unreadable checkout contributes no maintainers,
    which narrows the rule to the root author rather than widening it.
    """
    from .ngit import KIND_PR as ROOT_KIND  # noqa: PLC0415 - ngit imports this module; one level down
    from .ngit import KIND_PR_REVISION as MOVE_KIND
    from .ngit_fold import (  # noqa: PLC0415 - the fold half; one level down
        PrFeed,
        event_hex,
        looks_commit,
        pull_request_from_event,
        revision_from_event,
    )

    read, read_tagged = fetch or fetch_many_blocking, fetch_tagged or fetch_tagged_blocking
    root = event_hex(str(pr_id))
    urls = tuple(str(url) for url in relays if str(url or "").strip())
    if not root:
        return Tip(error=f"{short(pr_id)!r} is not a PR event id")
    if not urls:
        return Tip(error="no relays are configured to read the PR's events from")
    try:
        roots = read(relays=urls, kinds=[ROOT_KIND], ids=[root], limit=1,
                     secret=secret) or []
        found = [event for event in roots if isinstance(event, Mapping)
                 and str(event.get("id") or "") == root]
        revisions = read_tagged(relays=urls, kinds=[MOVE_KIND], tag="E",
                                values=[root], limit=TIP_READ_LIMIT, secret=secret) or []
    except Exception as exc:  # noqa: BLE001 - a read that failed is an answer, not a crash
        return Tip(error=f"the PR's events could not be read: {type(exc).__name__}: {exc}"[:200])
    if not found:
        return Tip(error=f"no kind-{ROOT_KIND} event {short(root)} answered from"
                         f" {len(urls)} relay(s)")
    owner = as_hex(str(found[0].get("pubkey") or ""))
    trusted: set[str] = set()
    if maintainer_revisions:
        trusted = {who for who in (as_hex(key) for key in maintainers) if who}
    moves = []
    for _relay, event in revisions:
        if not isinstance(event, Mapping):
            continue
        move = revision_from_event(dict(event))
        if move is None or move.pr_id != root:
            continue
        author = as_hex(move.author)
        if owner and author != owner and author not in trusted:
            continue
        moves.append(move)
    proposal = pull_request_from_event(dict(found[0]))
    feed = PrFeed(prs=[proposal] if looks_commit(proposal.commit) else [], revisions=moves)
    tip, at = feed.newest_tips().get(root, ("", 0))
    if not tip:
        return Tip(error=f"the PR's record names no tip: kind-{ROOT_KIND} {short(root)} has"
                         " no commit, and no revision from its author or a maintainer"
                         " names one")
    return Tip(commit=tip, at=at)


def read_view(pr: str, *, runner: Callable[..., Any] = subprocess.run,
              tips: Optional[TipSource] = None) -> Mapping[str, Any]:
    """One `ngit pr view --json --comments` as a mapping, or `VerdictError` saying why.

    `tips`, when given, is asked for the head the PR's events name, and the answer rides on
    the mapping: `tip` and `tip_at` when it has one, `tip_error` when it could not read one.
    The view's own `id` is the root (an nevent), so a short id from `ngit pr list` is
    resolved before the record is asked about.
    """
    try:
        result = runner(["ngit", "pr", "view", str(pr), "--json", "--comments"],
                        capture_output=True, text=True, timeout=NGIT_TIMEOUT_S)
    except FileNotFoundError:
        raise VerdictError("ngit is not on PATH: the PR's thread cannot be read") from None
    except subprocess.TimeoutExpired:
        raise VerdictError(f"ngit pr view {short(pr)} did not answer within "
                           f"{NGIT_TIMEOUT_S:g}s") from None
    if int(getattr(result, "returncode", 1)) != 0:
        detail = (getattr(result, "stderr", "") or "").strip().splitlines()
        raise VerdictError(f"ngit pr view {short(pr)} failed"
                           + (f": {detail[-1]}" if detail else ""))
    try:
        data = json.loads(getattr(result, "stdout", "") or "")
    except json.JSONDecodeError:
        raise VerdictError(f"ngit pr view {short(pr)} returned no JSON") from None
    if not isinstance(data, Mapping):
        raise VerdictError(f"ngit pr view {short(pr)} returned {type(data).__name__}, "
                           "not a PR")
    view = dict(data)
    if tips is not None:
        from .ngit import event_hex  # noqa: PLC0415 - one level down
        root = event_hex(str(view.get("id") or "")) or event_hex(str(pr))
        if not root:
            view["tip_error"] = f"{short(pr)!r} is not a PR event id"
        else:
            try:
                found = tips(root)
            except Exception as exc:  # noqa: BLE001 - a reader that raised is an unread tip
                found = Tip(error=f"{type(exc).__name__}: {exc}"[:200])
            if found.commit:
                view["tip"] = found.commit
                view["tip_at"] = int(found.at or 0)
            elif found.error:
                view["tip_error"] = found.error
    return view


def permitted_reviewers(config: Mapping[str, Any], *,
                        maintainers: Sequence[str] = ()) -> tuple[str, ...]:
    """The keys whose verdict permits a merge, from the one resolver the pass uses.

    `cli.review_allowlist`: the repository's maintainers (the announcement's own list, read
    from the checkout by the caller, unioned with `ngit.maintainers`), then `ngit.reviewers`
    as the additional keys that are not maintainers, then the review identity's public half
    when `review_secret_file` names it. That rule lives in `cli.review_allowlist`, and this
    function exists so the merge guard cannot answer the same question a second way: the label
    pass resolves the list there before it builds `Sync`, and the guard resolves it there
    before it reads a verdict.
    """
    from .cli import review_allowlist  # noqa: PLC0415 - cli imports this module's publisher
    from .ngit_config import BridgeConfig  # noqa: PLC0415 - same reason, one level down

    return review_allowlist(BridgeConfig.from_config((config or {}).get("ngit")), maintainers)


def repository_announcement(repo: str | Path) -> "RepoRef":
    """The checkout's own NIP-34 announcement, best effort; an empty one when unreadable.

    The guard runs on the operator's clone, which is the announced checkout: its maintainers
    are the base of the verdict allowlist, and its address and relay hints are where the
    PR's events are read from. A checkout that cannot answer -- no `ngit`, an unannounced
    repository, a read that failed -- contributes nothing. That narrows the allowlist and
    refuses more rather than less, which is the safe direction for a merge guard; the line
    names the checkout so an operator whose own approval was refused is not left guessing
    why.
    """
    from .ngit import Ngit, RepoRef  # noqa: PLC0415 - same reason, one level down

    path = str(repo or ".")
    try:
        return Ngit(Path(path)).repository()
    except Exception as exc:  # noqa: BLE001 - narrower is safe; a crash here is not
        print(f"note: the repository announcement could not be read from {path}"
              f" ({type(exc).__name__}: {exc}); only configured reviewers count",
              file=sys.stderr)
        return RepoRef()


def repository_relay_reads(config: Mapping[str, Any], announcement: "RepoRef") -> "RelayReads":
    """Where the PR's own events live, and the key to read an auth-gated relay with.

    The relay set is the pass's: an explicit `ngit.relays`, else the checkout's own
    announcement hints, then the gateway's read set (`relays.read`). The address is the
    announcement's coordinate, so a label read can scope itself the way the pass does. A
    checkout that is not announced has nowhere to ask, and the caller says so rather than
    judging an approval against a tip it could not read.
    """
    from .cli import read_relays, secret_from  # noqa: PLC0415 - cli imports this module
    from .ngit_config import BridgeConfig  # noqa: PLC0415 - same reason, one level down

    if not announcement.address:
        return RelayReads(error=("the checkout is not an announced NIP-34 repository, so the"
                                 " relays its PRs live on are unknown"))
    ngit_cfg = BridgeConfig.from_config((config or {}).get("ngit"))
    relays = (ngit_cfg.relays or tuple(dict.fromkeys(
        (*announcement.relays, *read_relays(dict(config or {})))))[:8])
    if not relays:
        return RelayReads(address=announcement.address,
                          error=("no relays to read the PR's events from (ngit.relays, the"
                                 " repository announcement's hints, or relays.read)"))
    try:
        secret = secret_from(dict(config or {})) or None
    except (SystemExit, OSError):
        # Reading a repository's public events needs no identity; the key is only what a
        # NIP-42-gated relay asks for, and a box without one still gets the read.
        secret = None
    return RelayReads(relays=tuple(relays), secret=secret, address=announcement.address)


def repository_tip_source(config: Mapping[str, Any], announcement: "RepoRef",
                          repo: str | Path) -> tuple[Optional[TipSource], str]:
    """The reader that answers what revision a PR is at, and why when there is none.

    Thin over `repository_relay_reads`, so the tip and the labels are read from one relay
    set: an approval's `Tip:` and the label that carries it cannot come from different views
    of the repository.

    The rule that decides which revision moves the tip is the pass's, and so is the list it
    decides against: the announcement's maintainers unioned with `ngit.maintainers`, exactly
    as `cli._ngit_pass` resolves them for `Sync`, and `ngit.maintainer_revisions` for
    whether a maintainer's revision counts at all. A checkout that could not be read
    contributes no maintainers, which leaves the root author's word alone -- narrower, never
    wider.
    """
    from .ngit_config import BridgeConfig  # noqa: PLC0415 - same reason, one level down

    path = str(repo or ".")
    reads = repository_relay_reads(config, announcement)
    if reads.error:
        return None, f"{path}: {reads.error}"
    ngit_cfg = BridgeConfig.from_config((config or {}).get("ngit"))
    maintainers = tuple(dict.fromkeys((*ngit_cfg.maintainers, *announcement.maintainers)))

    def tip_of(root: str) -> Tip:
        return read_tip(root, relays=reads.relays, secret=reads.secret,
                        maintainers=maintainers,
                        maintainer_revisions=ngit_cfg.maintainer_revisions)

    return tip_of, ""


def read_labels(pr_id: str, *, relays: Sequence[str], address: str = "",
                secret: Optional[str] = None,
                reader: Optional[Callable[[Sequence[str]], Any]] = None
                ) -> tuple[Label, ...]:
    """The PR's live kind-1985 labels, with their signers, from the relays.

    `ngit pr view --json` renders a label as a string, which cannot say who signed it, and
    the guard's whole question about a label is its signer. So the labels are read the way
    the bridge reads them -- by `e` alone, then scoped to this repository's `a` -- and the
    guard gets the same `Label` objects the label pass uses.

    A read that fails is an empty answer, not a crash: the comment half of the verdict is
    still evaluated, and a PR whose only approval is a label is then refused rather than
    merged on a read that did not happen.
    """
    from .ngit import RelayLabels  # noqa: PLC0415 - ngit imports this module; one level down

    root = str(pr_id or "").strip()
    urls = tuple(str(url) for url in relays if str(url or "").strip())
    if not root or not urls:
        return ()
    try:
        if reader is not None:
            state = reader([root])
        else:
            state = RelayLabels(urls, address, secret=secret).read([root])
    except Exception as exc:  # noqa: BLE001 - a failed read refuses more, never less
        print(f"note: the PR's labels could not be read ({type(exc).__name__}: {exc});"
              " only its comments count", file=sys.stderr)
        return ()
    found = getattr(state, "prs", {}) or {}
    read = found.get(root)
    return tuple(getattr(read, "labels", ()) or ())


def main(argv: Optional[Sequence[str]] = None) -> int:
    """The merge route's check: 0 when a verdict permits the merge, 9 when it does not.

    `scripts/merge_pr.sh` calls this before it applies anything. 3 is "could not run" -- no
    config, no `ngit`, no tip anywhere to compare against, a reply that is not a PR -- and 9
    is the verdict refusal, so a caller can tell "ask a reviewer" from "the box is wrong". 9
    and not 5 because the merge route already spends 5 on the live checkout, 6 and 7 on the
    card checks and 8 on a missing applied record: one code, one meaning, or the caller
    cannot tell which refusal it got.

    With no `--tip`, the tip comes from the PR's own events (`read_view` -> `read_tip`), so
    the common case needs nothing from the caller. `--tip` remains an override: an operator
    checking a specific revision deliberately gets exactly that comparison.
    """
    parser = argparse.ArgumentParser(
        prog="python -m hermes_nostr_gateway.ngit_verdict",
        description="Check that a PR carries a verdict from a permitted reviewer that covers"
                    " the tip the merge would land.")
    parser.add_argument("pr", help="the PR's event id or nevent")
    parser.add_argument("--tip", default="",
                        help="check this revision deliberately (default: the tip the PR's own"
                             " newest revision, or its root, names)")
    parser.add_argument("--repo", default="",
                        help="checkout whose repository announcement lists the maintainers"
                             " and the relays the PR's events are read from"
                             " (default: the current directory)")
    parser.add_argument("--json", action="store_true", help="machine-readable answer")
    args = parser.parse_args(list(argv) if argv is not None else None)

    from .cli import load_config  # noqa: PLC0415 - lazy, like every other CLI one-shot

    try:
        config = load_config(None)
    except SystemExit as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    except OSError as exc:
        print(f"FAIL the config cannot be read: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    # The allowlist is inherited from whoever owns the repository, read from the checkout the
    # merge is running in, plus the keys configuration adds: a maintainer's approval and the
    # review role's are both a verdict, and the guard must read them the way the pass does.
    repo = args.repo or os.getcwd()
    announcement = repository_announcement(repo)
    reviewers = permitted_reviewers(config, maintainers=announcement.maintainers)
    # The tip, from the record rather than from a ref: `ngit pr apply` lands the commit the
    # PR event carries, and this repository's remote does not advertise `pr/*` at all.
    reads = repository_relay_reads(config, announcement)
    tips: Optional[TipSource] = None
    tip_why = ""
    if not args.tip:
        tips, tip_why = repository_tip_source(config, announcement, repo)
    try:
        view = read_view(args.pr, tips=tips) if tips is not None else read_view(args.pr)
    except VerdictError as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    tip = str(args.tip or view.get("tip") or "").strip().lower()
    if not tip:
        # Not a verdict refusal: with no revision there is nothing to compare an approval
        # against, and calling that "ask a reviewer" would send the operator to the wrong
        # person. A guard that cannot run does not merge.
        why = str(view.get("tip_error") or "") or tip_why or "the PR's events name none"
        print(f"FAIL the PR's current tip could not be read: {why}", file=sys.stderr)
        return EXIT_UNREADABLE
    # A label is a verdict too, and the guard has to know who signed it: `ngit pr view`
    # renders only the words. Read the events the way the label pass does, from the same
    # relays the tip came from; a read that fails leaves only the comment half.
    labels: tuple[Label, ...] = ()
    if reads.relays:
        from .ngit import event_hex  # noqa: PLC0415 - one level down
        root = event_hex(str(view.get("id") or args.pr))
        if root:
            labels = read_labels(root, relays=reads.relays, address=reads.address,
                                 secret=reads.secret)
    found = check_authorship(view, reviewers=reviewers, tip=tip, labels=labels)
    if args.json:
        print(json.dumps({"ok": found.ok, "why": found.why, "pr_author": found.author,
                          "verdict": found.label, "event": found.event,
                          "source": found.source, "signer": found.signer,
                          "covers": found.covers, "tip": found.tip,
                          "ci": (found.ci.as_dict() if found.ci is not None else None),
                          "reviewers": found.reviewers}, indent=2))
    elif found.ok:
        said = "label" if found.source == "label" else "comment"
        print(f"OK   {short(args.pr)} carries an approval from {found.signer}"
              f" (a {said}) covering tip {short(found.covers)}, and its workflows are green")
    else:
        print(f"REFUSED: {found.why}", file=sys.stderr)
        if found.ci is not None and not found.ci.green:
            # The verdict is fine; the work is not. Sending the operator to a reviewer here
            # would be asking for a second review of code nobody has changed.
            print("  The approval stands; the merge waits for the workflows on the tip to"
                  " pass. Re-run them, or review a revision that fixes what failed.",
                  file=sys.stderr)
        else:
            print("  A merge needs an approving verdict from a permitted reviewer"
                  " (`ngit.reviewers`, or a maintainer of the repository) -- a comment naming"
                  " the tip it covers, a comment saying to merge on the current tip, or an"
                  " `approved` label on the revision being merged.", file=sys.stderr)
    return 0 if found.ok else EXIT_REFUSED


if __name__ == "__main__":  # pragma: no cover - the shell route's entry point
    raise SystemExit(main())
