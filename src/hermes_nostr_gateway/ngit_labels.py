"""A pull request's review state, published as a NIP-34 label on the PR itself.

One namespace, two writers on a PR -- and a third column the bridge keeps on an issue:

    review-required    no verdict yet; the queue is waiting for a review   (the bridge)
    stale              a verdict exists, but it does not cover the tip     (the bridge)

    reviewing          a review of this revision is running                (the reviewer)
    changes-requested  the newest verdict asks for changes                 (the reviewer)
    approved           the newest verdict approves the tip                 (the reviewer)

    in-progress        the issue's card is claimed and running             (the bridge)
    blocked            the issue's card is waiting on a person             (the bridge)

The split is by *who is speaking*. `approved`, `changes-requested` and `reviewing` are the
reviewer's column, and the reviewer signs them -- the same key that signs the verdict
comment, in the same act, so a reader of `ngit pr list` knows who approved, and while a
review is running knows which key is reading which tip. `review-required` and `stale` are
statements about the queue, and the bridge signs them with the gateway's own key. Neither
writer signs the other's words: the bridge may read a verdict label, report that it
disagrees with the newest verdict, and retract only labels its own key published.

The issue words are not review state and never gate anything. They are the public face of
the card the issue became: signed by the bridge, derived from the card row on every pass
(`in-progress` while a claimed card is running and its lease is live, `blocked` while the
card waits on a person, nothing while it is queued, finished or gone), and corrected
whenever the row disagrees with the label. A crashed worker's claim expires on the board,
and the next pass retracts the word with it.

`stale` is not `review-required`: the first says an approval was given and no longer covers
the head, the second says nobody has approved anything yet. They used to be one word; the
split arrived with the second writer, because the reviewer's old `approved` label cannot be
retracted by a different key, and `approved` beside `stale` is a legible history while
`approved` beside `review-required` is an argument.

The verdict is read from the **PR root**, not from the board. A reviewer publishes its
verdict as a NIP-22 kind-1111 comment on the PR (root `E` = the PR id), and the newest one
wins. A comment states that verdict either with a `Verdict:` line or with nothing but a
bare approval or refusal phrase (`Rebase and merge`, `LGTM`, `don't merge`); a permitted
reviewer's plain word is an approval or a refusal on its own. The board card is the queue;
the PR is the record. A reader who never sees the board still sees the verdict the label
is derived from, and a verdict the reviewer recorded on the card but never published
leaves the label where it is rather than inventing a state the PR's own readers cannot
check.

Three things about the format were measured against ngit 3.0.5 rather than assumed, because
each one decides how the bridge must publish:

* **The namespace is `#t`, or nobody sees the label.** `ngit pr list` merges kind-1985
  hashtag labels with the inline `t` tags a proposal may carry. A label event published with
  `L=#t` appears in `ngit pr list --json`; the same event in a namespace of our own
  (`L=ngit.review`) does not appear at all.
* **A later label does not supersede an earlier one.** Two events with two values in the
  same namespace both show (`["probe-d", "probe-c"]`). So "publish on change" alone would
  accumulate a history in the column, and a PR whose review was superseded would still read
  `approved`. What removes a label is NIP-09: retracting the event it is replacing with a
  kind-5. Verified across the whole read set: with the deletion on every relay, a reader
  with no cached copy sees only the current label.
* **ngit's own view is cached per checkout** (`.git/nostr-cache.lmdb`), and it does not
  re-read a retracted label until that cache is refreshed, so an operator who has been
  running `ngit pr list` all along may see the previous label until it is. That is the
  reader's cache, not a second source of truth here: the label events on the relays are the
  state, and each writer publishes exactly one live label per PR.

A label is retracted only by the key that published it: NIP-09 deletion is effective for its
own events, and a reader that honoured a deletion by another key could erase a signature it
never had. So each writer reconciles its own live events and leaves the other's alone. A
duplicate publish (two passes racing, or a pass that did not read the first event) leaves a
pair that says one thing twice; selecting the leftovers by value alone cannot see it. So the
survivor is chosen first, and everything else the same key published is retracted. A label
another key published is neither the survivor nor a leftover -- it is a second signature, and
it stays.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import nostr_sdk as sdk

from .crypto import parse_secret, sign_event
from .publisher import publish as publish_events

#: What a label is published as. NIP-32's kind.
KIND_LABEL = 1985
KIND_DELETION = 5

#: A verdict is a NIP-22 comment. ngit 3.0.5 publishes `ngit pr comment` as this kind
#: (`src/lib/git_events.rs`, `KIND_COMMENT`), and no ngit release ever wrote 1622.
KIND_COMMENT = 1111

#: The one namespace. `#t` is what ngit displays and filters on; see the module docstring.
NAMESPACE = "#t"

REVIEW_REQUIRED = "review-required"
STALE = "stale"
APPROVED = "approved"
CHANGES_REQUESTED = "changes-requested"
REVIEWING = "reviewing"
IN_PROGRESS = "in-progress"
BLOCKED = "blocked"

#: The vocabulary, and the whole of it. One label per writer per item, never two.
LABELS = (REVIEW_REQUIRED, STALE, REVIEWING, CHANGES_REQUESTED, APPROVED, IN_PROGRESS,
          BLOCKED)

#: The labels a reviewer owns: a verdict, or the claim on the review that ends in one,
#: signed by the same key as the verdict comment. One column, one live word: publishing a
#: verdict replaces the claim, and a claim that ends without a verdict is retracted.
VERDICT_LABELS = (APPROVED, CHANGES_REQUESTED)

#: The whole reviewer column: the claim plus the two verdicts it can end in.
REVIEWER_LABELS = (REVIEWING, APPROVED, CHANGES_REQUESTED)

#: The labels the bridge owns: the queue's state, signed by the gateway's key.
QUEUE_LABELS = (REVIEW_REQUIRED, STALE)

#: The bridge's words on an issue, derived from the card the issue became. Not review
#: state: an issue has no verdict, and these are the card's own row made public.
ISSUE_LABELS = (IN_PROGRESS, BLOCKED)

#: One line of content per label: NIP-32 allows the label event to say why, and a reader who
#: sees the event without the CLI (a relay dump, another client) should not have to guess.
CONTENT = {
    REVIEW_REQUIRED: "This pull request needs a review of its current tip before it can be merged.",
    STALE: ("An approval was given for an earlier revision. The tip has moved since, so the "
            "approval no longer covers what is on the branch; it needs a review again."),
    REVIEWING: "A review of this revision is in progress.",
    CHANGES_REQUESTED: "A review asked for changes; see the review comments on this proposal.",
    APPROVED: "A review approved this revision; merging is the maintainer's decision.",
    IN_PROGRESS: "Work on this issue is in progress on the repository's card board.",
    BLOCKED: "Work on this issue is blocked, waiting on a question or a decision.",
}

#: The line a reviewer's label uses to name the revision it covers, written into the label's
#: content. A label is attached to the PR as it stands, but an approval -- or a `reviewing`
#: claim -- is a statement about a commit: recording it on the label makes the public artefact
#: checkable on its own.
TIP_LINE = "Tip:"

#: A verdict line: `Verdict: approved`, `## Verdict: changes needed`, `**VERDICT:** ...`.
_VERDICT_LINE = re.compile(
    r"^\s*(?:#+\s*)?\**\s*verdict\s*\**\s*:?\s*\**\s*(?P<rest>.*)$", re.IGNORECASE)

#: A `Tip:` line names the revision a verdict covers; a bare phrase ignores it when reading
#: the words of the comment.
_TIP_LINE = re.compile(r"^\s*tip\s*:", re.IGNORECASE)

#: Bare phrases a permitted reviewer may comment instead of writing a `Verdict:` line. The
#: whole body (minus an optional `Tip:` line) has to be one of these after normalisation:
#: a paragraph that merely contains "merge" is prose, not a verdict. Refusals are listed
#: explicitly so a comment saying "don't merge" or "not yet" blocks rather than falls back
#: to an earlier approval.
APPROVAL_PHRASES = frozenset({
    "approved", "approve", "lgtm", "merge", "rebase and merge", "merge it", "ship it",
})
REFUSAL_PHRASES = frozenset({
    "changes-requested", "changes requested", "changes-needed", "changes needed",
    "request changes", "requested changes",
    "don't merge", "do not merge", "dont merge",
    "don't merge yet", "do not merge yet", "dont merge yet",
    "not yet", "hold", "hold off", "reject", "rejected", "needs work",
})


@dataclass(frozen=True)
class Verdict:
    """The newest verdict a PR root carries, and the event that states it.

    `readable` is separate from `label` on purpose: a comment that states a verdict in
    words this module does not recognise is newer than the last one it *could* read, and
    falling back to an older approval over it is the one direction that could publish a
    green light nobody gave. The caller leaves the label untouched and says why.

    `body` is the comment's own words -- the findings, when the verdict asks for changes.
    The card that answers the verdict carries them so the work is queued with the reasons,
    not only with a pointer to a relay a worker may not read.

    `author` is the comment's signing key. `newest_verdict` filters on it, and the caller
    checks it again: a verdict is a review role's statement, not anyone's comment. A
    re-review's brief also names who decided, because two verdicts from the same reviewer
    and two from different ones mean different things.
    """

    label: str = ""
    event_id: str = ""
    created_at: int = 0
    relay: str = ""
    readable: bool = True
    body: str = ""
    #: Who signed the comment. The merge guard reads it: a verdict written by the PR's own
    #: author is not a second opinion, and publishing it as one would be a lie.
    author: str = ""
    #: True when the comment said the word in a bare phrase ("Rebase and merge", "LGTM")
    #: rather than in a `Verdict:` line. A plain phrase says yes or no without naming a
    #: revision, so the guard applies the same revision rule it applies to a label.
    plain: bool = False


@dataclass(frozen=True)
class Label:
    """One live kind-1985 label event, as a relay served it."""

    value: str
    event_id: str
    created_at: int = 0
    relay: str = ""
    #: Who published it. The bridge's issue gate needs this: a label is only an authorisation
    #: when a trusted npub wrote it, and the value alone cannot say that. The label pass and
    #: the merge guard need it for the same reason: a verdict is its signer's, and a writer
    #: may only retract its own events.
    author: str = ""
    #: The event's own words. A reviewer's label names the tip it covers here, so the public
    #: artefact is checkable without the comment that accompanied it.
    content: str = ""


@dataclass(frozen=True)
class VerdictAnchor:
    """A verdict and the tip it was given for: the state `review_labels` reads.

    `tip` empty means "the tip this verdict covers is not known", and a verdict with no
    known tip is never treated as superseded -- the conservative direction is to keep an
    approval that cannot be shown to be stale rather than to withdraw one that can't be
    shown to be current. Every verdict that arrives with a tip or a time anchors to one.
    """

    label: str
    event_id: str = ""
    created_at: int = 0
    relay: str = ""
    tip: str = ""


@dataclass(frozen=True)
class LabelResult:
    """What one publish attempt did, in the terms the caller has to report.

    `ok` is about the label a reader should now see; `retracted` is about the one it
    replaces. They are separate on purpose: a new label that landed while the old one was
    not retracted is a visible pair, not a failure, and saying so is more useful than
    reporting the whole publish as failed and trying it again.
    """

    ok: bool = False
    events: tuple[str, ...] = ()
    retracted: bool = True
    relays: int = 0
    error: str = ""


#: `labels(pr_id, address, add, retract) -> LabelResult`.
Labeler = Callable[[str, str, Sequence[str], Sequence[str]], LabelResult]


# -- the events ---------------------------------------------------------------

def label_event(*, pr_id: str, address: str, label: str,
                created_at: Optional[int] = None, tip: str = "") -> dict[str, Any]:
    """One unsigned kind-1985 naming the PR and its repository.

    The `a` tag is what a repository reader filters on; the `e` tag is the PR itself. Both
    are written because NIP-32's target tags are optional individually and a client may
    follow either one.

    `tip` is written into the content for a reviewer's verdict label: an approval is about
    a revision, and the label is the artefact most readers see. The bridge's queue labels
    say nothing about a commit and leave it empty.
    """
    content = CONTENT.get(label, "")
    tip = str(tip or "").strip().lower()
    if tip:
        content = f"{content}\n\n{TIP_LINE} {tip}"
    return {
        "kind": KIND_LABEL,
        "content": content,
        "created_at": int(created_at if created_at is not None else time.time()),
        "tags": [
            ["L", NAMESPACE],
            ["l", label, NAMESPACE],
            ["a", str(address)],
            ["e", str(pr_id)],
            ["alt", f"review label: {label}"],
        ],
    }


def retraction_event(event_id: str, *, created_at: Optional[int] = None) -> dict[str, Any]:
    """An unsigned kind-5 naming the label event it removes.

    NIP-09 deletion is the only thing that takes a label off a PR: a later label adds to the
    column instead of replacing what is there (see the module docstring).
    """
    return {
        "kind": KIND_DELETION,
        "content": "",
        "created_at": int(created_at if created_at is not None else time.time()),
        "tags": [["e", str(event_id)], ["k", str(KIND_LABEL)]],
    }


def live_label(event: Mapping[str, Any]) -> Optional[Label]:
    """One relay event as the label it carries, or None when it is not one of ours.

    Only the `#t` namespace counts: a kind-1985 in a namespace of another tool is not this
    PR's review state, and retracting it would be the bridge deleting someone else's work.
    """
    if int(event.get("kind") or 0) != KIND_LABEL:
        return None
    tags = event.get("tags") or ()
    namespaces = {tag[1] for tag in tags
                  if isinstance(tag, (list, tuple)) and len(tag) >= 2 and tag[0] == "L"}
    if NAMESPACE not in namespaces:
        return None
    value = next((str(tag[1]) for tag in tags
                  if isinstance(tag, (list, tuple)) and len(tag) >= 3
                  and tag[0] == "l" and str(tag[2]) == NAMESPACE), "")
    if not value:
        return None
    return Label(value=value, event_id=str(event.get("id") or ""),
                 created_at=int(event.get("created_at") or 0),
                 relay=str(event.get("relay") or ""),
                 author=str(event.get("pubkey") or ""),
                 content=str(event.get("content") or ""))


# -- the state ----------------------------------------------------------------

def review_labels(*, verdict: Optional[VerdictAnchor] = None, review_card: bool = False,
                  tip: str = "", tip_at: int = 0, labelled: bool = False,
                  merged: bool = False) -> Optional[tuple[str, ...]]:
    """The label the PR should carry now, or None when it is not ours to change.

    `None` is "leave it alone": a merged PR keeps the label it was decided on, and a PR
    that already carries a label but whose verdict could not be read keeps that label
    rather than being rewritten from a read that did not happen.

    The revision rule comes before the verdict rule on purpose: a verdict covers the tip it
    was given for, so a tip that is no longer that one leaves the PR needing review again.
    The tip a verdict covered is known from the anchor, and when this pass is the first to
    see an old verdict next to a newer tip event, the times say the same thing.

    A superseded **approval** reads `stale`: the PR was approved, and that approval no
    longer covers what the branch carries. A superseded changes request, or a PR nobody has
    reviewed, reads `review-required`: there was never an approval to be stale.

    `()` is a *decided* state, not an absence: there is no verdict and no review card, so
    the PR carries no label at all and any label left on it is retracted.
    """
    if merged:
        return None
    if verdict is not None:
        reviewed = verdict.tip
        if reviewed and tip and reviewed == tip:
            # The tip is the one that was reviewed, whatever else has been published since.
            return (verdict.label,)
        if reviewed and tip and reviewed != tip:
            return (STALE,) if verdict.label == APPROVED else (REVIEW_REQUIRED,)
        if tip_at and verdict.created_at and verdict.created_at < tip_at:
            # This pass saw the verdict and the newer tip for the first time: the reviewer
            # read an earlier commit, so the verdict does not cover the one on the PR now.
            return (STALE,) if verdict.label == APPROVED else (REVIEW_REQUIRED,)
        return (verdict.label,)
    if review_card:
        # A first label for a card nobody has reviewed yet. Once a label is there and the
        # verdict cannot be read, "review-required" would be a guess about a read that did
        # not happen -- so the label stays where it is until a verdict actually lands.
        return None if labelled else (REVIEW_REQUIRED,)
    return ()


def reviewer_word(*, verdict: Optional[VerdictAnchor] = None, tip: str = "",
                  tip_at: int = 0, claiming: bool = False,
                  merged: bool = False) -> Optional[str]:
    """The word the reviewer's key should carry on the PR now, or None to leave its labels.

    A verdict in force -- the same rule `review_labels` applies, a verdict covering the tip
    the PR carries -- is the reviewer's newest word and wins: it may already have been
    published with the comment, and this says which word the pass expects to see. A review
    card claimed and running is the claim (`reviewing`): the reviewer is reading this tip.

    None means the reviewer's labels are left alone. A merged PR keeps the verdict it was
    decided on, and a superseded verdict label is a fact about the revision it reviewed,
    not a claim about the current tip; only a claim that ended without a verdict is turned
    into None on purpose, and the caller retracts that one.
    """
    if merged:
        return None
    if verdict is not None:
        reviewed = verdict.tip
        if reviewed and tip and reviewed == tip:
            return verdict.label
        if reviewed and tip and reviewed != tip:
            return REVIEWING if claiming else None
        if tip_at and verdict.created_at and verdict.created_at < tip_at:
            return REVIEWING if claiming else None
        return verdict.label
    return REVIEWING if claiming else None


def issue_word(status: str, *, claim_live: bool = True) -> tuple[str, ...]:
    """The bridge's label for an issue whose card is in this board status, or ().

    The card row is the state: `in-progress` while it is claimed and running (a lease that
    has run out claims nothing), `blocked` while it waits on a person, and nothing while it
    is queued, finished, gone or statusless. An unknown status is no label, never a guess.
    """
    if status == "running":
        return (IN_PROGRESS,) if claim_live else ()
    if status == "blocked":
        return (BLOCKED,)
    return ()


def anchor_verdict(stored: Mapping[str, Any], verdict: Optional[Verdict],
                   *, tip: str = "", tip_at: int = 0) -> Optional[VerdictAnchor]:
    """The verdict in force and the tip it covers, re-anchored to its own event.

    The event id is the anchor: two verdicts can say the same word, and a re-review of a
    revised tip approves again in exactly the words the first one used, so moving the
    anchor on the words alone would pin a fresh approval to the old tip and read `stale`
    for ever. A new event id re-anchors; the same one keeps the tip it was first anchored
    to.

    A verdict newer than the tip event we know about covers that tip. A verdict older than
    the tip event does not cover it -- an earlier tip is what the reviewer read, and this
    pass did not see it, so the anchor's tip stays unknown rather than claiming the current
    one.
    """
    if verdict is None or not verdict.readable:
        return None
    if (stored.get("verdict_event") == verdict.event_id
            and str(stored.get("verdict") or "") == verdict.label):
        return VerdictAnchor(
            label=verdict.label, event_id=verdict.event_id,
            created_at=int(stored.get("verdict_at") or verdict.created_at),
            relay=str(stored.get("verdict_relay") or verdict.relay),
            tip=str(stored.get("verdict_tip") or ""))
    covered = ""
    if not tip_at or not verdict.created_at or tip_at <= verdict.created_at:
        covered = tip
    return VerdictAnchor(label=verdict.label, event_id=verdict.event_id,
                         created_at=verdict.created_at, relay=verdict.relay, tip=covered)


#: The link-detail keys a verdict anchor is written to. One list so a caller clearing the
#: anchor for a new review round cannot miss one and leave half a verdict behind.
ANCHOR_KEYS = ("verdict", "verdict_event", "verdict_at", "verdict_relay", "verdict_tip")


def anchor_detail(anchor: VerdictAnchor) -> dict[str, Any]:
    """The link-detail fields for an anchor: what the next pass re-reads to stay quiet."""
    return {"verdict": anchor.label, "verdict_event": anchor.event_id,
            "verdict_at": anchor.created_at, "verdict_relay": anchor.relay,
            "verdict_tip": anchor.tip}


def _classify(text: str) -> str:
    """Read one verdict line's words. Empty when it is not a verdict we recognise."""
    head = (text or "").strip().lower()
    if not head:
        return ""
    if head.startswith(("change", "request change", "needs work", "rework", "reject")):
        return CHANGES_REQUESTED
    if head.startswith(("approve", "lgtm", "merge", "ship")):
        return APPROVED
    # A verdict that leads with something else still names one of the two outcomes.
    if any(word in head for word in ("changes needed", "changes requested", "request changes",
                                     "needs changes", "not approved", "cannot approve")):
        return CHANGES_REQUESTED
    if "approved" in head or "approve" in head:
        return APPROVED
    return ""


def _normalise_phrase(text: str) -> str:
    """One line of prose as the phrase it says: case, whitespace and punctuation folded."""
    folded = re.sub(r"\s+", " ", str(text or "").strip().lower()).replace("’", "'")
    folded = folded.strip("\"'`*_ ")
    folded = folded.rstrip(".,!?;:)}]\"'`*_ ")
    return folded.strip()


def _phrase_in(body: str) -> Optional[str]:
    """The verdict a comment states as a bare phrase, or None for prose.

    The whole body -- minus a `Tip:` line, which names a revision rather than saying the
    word -- has to be the phrase. A review's reasoning, a preview link, or a reply starting
    "Rebase is needed" is prose and stays ignored; only a comment that says yes or no and
    nothing else becomes a verdict.
    """
    said = " ".join(line for line in str(body or "").splitlines()
                    if line.strip() and not _TIP_LINE.match(line))
    phrase = _normalise_phrase(said)
    if not phrase:
        return None
    if phrase in APPROVAL_PHRASES:
        return APPROVED
    if phrase in REFUSAL_PHRASES:
        return CHANGES_REQUESTED
    return None


def _stated(body: str) -> Optional[tuple[str, bool]]:
    """A comment's verdict and whether it was a bare phrase, or None for prose.

    The three answers matter. None is "this comment is not a verdict" and the search moves
    on; "" is "this comment states a verdict and we cannot read it", which must stop the
    search -- otherwise an older verdict would be published over a newer one nobody parsed.
    The boolean is True for a bare phrase ("Rebase and merge", "LGTM") and False for a
    `Verdict:` line: only a phrase lacks a syntax that says a revision must be named.

    Only the first few lines are searched for a `Verdict:` line: a review's prose contains
    both words sooner or later ("not approved until ..."), so a whole-body search turns
    reasoning into a verdict. A bare phrase is matched against the whole body instead, which
    is what keeps a paragraph that mentions merging from becoming an approval.
    """
    lines = [line for line in (body or "").splitlines() if line.strip()][:6]
    for line in lines:
        found = _VERDICT_LINE.match(line)
        if not found:
            continue
        verdict = _classify(found.group("rest"))
        if verdict:
            return verdict, False
        return "", False
    phrase = _phrase_in(body)
    if phrase:
        return phrase, True
    return None


def _verdict_in(body: str) -> Optional[str]:
    """The verdict stated in one comment: a label, "" for a verdict we cannot read, or None.

    A comment is a verdict either because it carries a `Verdict:` line or because its whole
    body (minus a `Tip:` line) is a bare approval or refusal phrase. Prose that is neither
    stays None, so a preview link or a review's reasoning is never read as permission.
    """
    stated = _stated(body)
    return None if stated is None else stated[0]


def _author_hex(value: Any) -> str:
    """A pubkey as lowercase hex, whether the event or the config spelled it as npub."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return sdk.PublicKey.parse(text).to_hex()
    except Exception:  # noqa: BLE001 - an unparseable key matches nothing
        return text.lower()


#: The shared parser, by a name another module may use: the bridge reads the same lines off
#: the review card, where the verdict is a task comment rather than a relay event, so one
#: parser serves both and a card's verdict cannot be read as a different thing from a PR's.
verdict_in = _verdict_in


def newest_verdict(events: Iterable[Mapping[str, Any]],
                   authors: Optional[Sequence[str]] = None) -> Optional[Verdict]:
    """The newest verdict among a PR root's kind-1111 comments, or None for no verdict.

    Newest is by `created_at`, then by event id: a relay replaying an older comment must
    not outrank a newer one, and two comments stamped the same second need an order that
    does not depend on which relay answered first. Prose comments are skipped -- that is
    what lets a review's reasoning, and the bridge's own merge line, sit above a verdict
    without erasing it. A comment whose whole body is a bare approval or refusal phrase
    ("Rebase and merge", "LGTM", "don't merge") states a verdict too, marked `plain`. A
    verdict-looking line nobody can parse stops the search and comes back marked unreadable.

    `authors` is the reviewer allowlist. `None` means "this is a pure parse" and filters
    nothing -- the module's own tests use that shape. A sequence is the caller's configured
    reviewer set, applied here as well as in the relay filter because the relay is not a
    trust boundary: an event can arrive through a reader that never applied the filter.
    An empty sequence means no verdict is accepted -- never "anyone who tags the PR".
    """
    allowed = (None if authors is None
               else {_author_hex(value) for value in authors if str(value or "").strip()})
    comments = []
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        kind = event.get("kind")
        if kind is not None and int(kind or 0) != KIND_COMMENT:
            continue
        if allowed is not None and (not allowed
                                    or _author_hex(event.get("pubkey")) not in allowed):
            continue
        comments.append(event)
    comments.sort(key=lambda event: (int(event.get("created_at") or 0),
                                     str(event.get("id") or "")), reverse=True)
    for event in comments:
        stated = _stated(str(event.get("content") or ""))
        if stated is None:
            continue
        label, plain = stated
        return Verdict(label=label, event_id=str(event.get("id") or ""),
                       created_at=int(event.get("created_at") or 0),
                       relay=str(event.get("relay") or ""), readable=bool(label),
                       body=str(event.get("content") or "") if label else "",
                       author=_author_hex(event.get("pubkey") or event.get("author")),
                       plain=plain and bool(label))
    return None


def verdict_history(events: Iterable[Mapping[str, Any]],
                    authors: Optional[Sequence[str]] = None) -> tuple[Verdict, ...]:
    """Every verdict a PR root carries, newest first: the record behind the newest one.

    The label pass needs the newest verdict and nothing else; a re-review needs the ones
    before it, because what a second pass is asked depends on what the first one found.
    Every comment that states a verdict is returned, unreadable ones included -- "a
    verdict was given and this bridge could not read it" is part of the history, and
    dropping it would make the last verdict look like an earlier one.

    One event served by two relays is one verdict, and prose comments are not verdicts:
    the same rule `newest_verdict` applies, so the two cannot disagree about what counts,
    and `authors` is the same reviewer allowlist -- a history that quoted a stranger's
    `Verdict:` line would be the forged verdict the filter exists to stop.
    """
    allowed = (None if authors is None
               else {_author_hex(value) for value in authors if str(value or "").strip()})
    found: dict[str, Verdict] = {}
    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        kind = event.get("kind")
        if kind is not None and int(kind or 0) != KIND_COMMENT:
            continue
        if allowed is not None and (not allowed
                                    or _author_hex(event.get("pubkey")) not in allowed):
            continue
        body = str(event.get("content") or "")
        stated = _stated(body)
        if stated is None:
            continue
        label, plain = stated
        event_id = str(event.get("id") or "")
        if not event_id or event_id in found:
            continue
        found[event_id] = Verdict(
            label=label, event_id=event_id,
            created_at=int(event.get("created_at") or 0),
            relay=str(event.get("relay") or ""), readable=bool(label),
            body=body if label else "", author=_author_hex(event.get("pubkey")),
            plain=plain and bool(label))
    return tuple(sorted(found.values(),
                        key=lambda verdict: (verdict.created_at, verdict.event_id),
                        reverse=True))


def newest_label(labels: Iterable[Label],
                 authors: Optional[Sequence[str]] = None) -> Optional[Verdict]:
    """The newest verdict a PR's labels state, or None when none of them is a verdict.

    Only `approved` and `changes-requested` are verdicts. `review-required` and `stale` are
    the queue's words, signed by the bridge, and a queue label is not a statement about the
    code -- it neither approves nor refuses. It is `newest_verdict`'s counterpart, and it
    returns the same `Verdict` shape so the merge guard can compare a label with a comment
    without learning a second vocabulary.

    `authors` is the reviewer allowlist. `None` means "this is a pure read" and filters
    nothing; the caller checks the signer. An empty sequence means no label counts -- never
    "anyone who labelled the PR".
    """
    allowed = (None if authors is None
               else {_author_hex(value) for value in authors if str(value or "").strip()})
    found: list[Verdict] = []
    for label in labels or ():
        if not isinstance(label, Label) or label.value not in VERDICT_LABELS:
            continue
        if not label.event_id:
            continue
        if allowed is not None and (not allowed or _author_hex(label.author) not in allowed):
            continue
        found.append(Verdict(label=label.value, event_id=label.event_id,
                             created_at=label.created_at, relay=label.relay,
                             body=label.content, author=_author_hex(label.author)))
    if not found:
        return None
    return max(found, key=lambda verdict: (verdict.created_at, verdict.event_id))


def reconcile_labels(labels: Iterable[Label], desired: Sequence[str],
                     recorded: Sequence[str] = (), *, author: str = ""
                     ) -> tuple[Optional[Label], list[Label]]:
    """The live event that *is* the label, and the ones that have to go.

    `desired` is the one value the writer should have on the PR -- empty for "no label at
    all" -- and `recorded` the event ids the link row says it published last. Selecting the
    leftovers by value alone cannot see a second live event carrying the desired value (two
    passes racing, or one that did not read the other's publish), so the survivor is chosen
    first: the row's own event when the relays still serve it, otherwise the newest live
    event carrying the desired value. Every other live event **by the same key** is
    retracted, whatever it says.

    `author` is that key. NIP-09 deletion only removes events from its own key, and a
    maintainer's label is sticky (`t_b42dbf49`, rule 3): another writer's event is neither
    the survivor nor a leftover, so it is never returned for retraction. Empty means "do not
    filter", which is only for a caller that owns every event in the set.

    `keep` is None when no live event by this key carries the desired value. A row that says
    the label is there is not evidence the relays still hold it: the caller publishes one
    rather than leaving the PR with no label at all.
    """
    mine = _author_hex(author)
    live = [label for label in labels
            if label.event_id and (not mine or _author_hex(label.author) == mine)]
    wanted = set(desired)
    if not wanted:
        return None, live
    candidates = [label for label in live if label.value in wanted]
    if not candidates:
        return None, live
    published = {str(event) for event in recorded if event}
    ours = [label for label in candidates if label.event_id in published]
    keep = max(ours or candidates, key=lambda label: (label.created_at, label.event_id))
    return keep, [label for label in live if label.event_id != keep.event_id]


# -- publishing ---------------------------------------------------------------

def _signer(secret: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Sign with the gateway's own identity, the key every other write already uses."""
    keys = sdk.Keys.parse(parse_secret(secret or ""))

    def sign(event: dict[str, Any]) -> dict[str, Any]:
        return sign_event(event, keys)

    return sign


class LabelPublisher:
    """Publish one PR's label, retracting every label event it replaces.

    Each event is signed once and sent to every relay in the read set -- the same set the
    bridge reads the PR from, so a reader that can see the PR can see its label. The
    retraction has to reach every one of them: a relay that kept the old label keeps showing
    it, which is the whole reason the superseded event is deleted rather than left to be
    out-ranked.

    `add` empty with `retract` non-empty is a real state, not a no-op: the PR should carry
    no label at all, and the leftovers are removed. A publish with nothing to do succeeds
    without sending anything.
    """

    def __init__(self, relays: Sequence[str], *, secret: str = "",
                 publish: Callable[..., dict[str, tuple[bool, Optional[str]]]] = publish_events,
                 sign: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
                 now: Callable[[], float] = time.time):
        self.relays = tuple(str(relay) for relay in relays if str(relay or "").strip())
        self._secret = secret
        self._publish = publish
        self._sign = sign
        self._now = now

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        if self._sign is None:
            self._sign = _signer(self._secret)
        return self._sign(event)

    def _send(self, event: dict[str, Any]) -> dict[str, tuple[bool, Optional[str]]]:
        if not self.relays:
            return {}
        return self._publish(event, self.relays, secret=self._secret)

    def _send_signed(self, event: dict[str, Any]) -> tuple[dict[str, Any],
                                                           dict[str, tuple[bool, Optional[str]]]]:
        signed = self._signed(event)
        signed["id"] = signed.get("id") or ""
        return signed, self._send(signed)

    def __call__(self, pr_id: str, address: str,
                 add: Sequence[str], retract: Sequence[str] = ()) -> LabelResult:
        if not self.relays:
            return LabelResult(ok=False, retracted=False,
                               error="no relays to publish a label to")
        created = int(self._now())
        kept: list[str] = []
        accepted: Optional[set[str]] = None
        errors: list[str] = []
        for label in add:
            try:
                signed, results = self._send_signed(
                    label_event(pr_id=pr_id, address=address, label=label, created_at=created))
            except Exception as exc:  # noqa: BLE001 - a publish failure is a report line
                errors.append(f"{label}: {type(exc).__name__}: {exc}"[:200])
                continue
            ok = {relay for relay, (good, _) in results.items() if good}
            if not ok:
                reason = next((why for good, why in results.values() if not good),
                              "no relay accepted it")
                errors.append(f"{label}: {reason}"[:200])
                continue
            kept.append(str(signed.get("id") or ""))
            accepted = ok if accepted is None else (accepted & ok)
        if add and not kept:
            # Nothing a reader needs landed. The old label is still there, so the row must
            # keep saying what readers see and the next pass tries again.
            return LabelResult(ok=False, retracted=not retract, relays=0,
                               error="; ".join(errors) or "nothing to publish")

        retracted = True
        for event_id in retract:
            if not event_id:
                continue
            try:
                _, results = self._send_signed(retraction_event(event_id, created_at=created))
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                errors.append(f"retract {event_id[:8]}: {type(exc).__name__}: {exc}"[:200])
                retracted = False
                continue
            ok = {relay for relay, (good, _) in results.items() if good}
            if not ok:
                retracted = False
                reason = next((why for good, why in results.values() if not good),
                              "no relay accepted it")
                errors.append(f"retract {event_id[:8]}: {reason}"[:200])
                continue
            accepted = ok if accepted is None else (accepted & ok)
        return LabelResult(ok=True, events=tuple(kept), retracted=retracted,
                           relays=len(accepted or ()), error="; ".join(errors))
