"""The fold: NIP-34 events and link notes into the one record a pass acts on.

Why this module exists
----------------------
A pass reads the same PR from three places -- the proposals the relay carries, the statuses
that name them by `#e`, and the link rows the store kept from earlier passes -- and acts on
none of them directly. It acts on `PrFeed`: one entry per PR root, its newest tip, the
statuses that finished it, the closes that stopped it. That folding is where the bridge's
identity rules live, and they are subtle enough to have produced two incidents:

* a re-push a client published as a *second* 1618 is the same work, not a second PR
  (`fold_repeats`), and the branch name ngit decorates on checkout must fold only when the
  hex is the root it names (`_fold_root`);
* an event's author decides whether it counts at all -- a maintainer's merge, the PR author's
  revision -- so the readers keep the author on the record and the pass refuses the rest.

Nothing here writes: no board row, no store row, no channel message. It is the shape layer
between `ngit`'s `--json` (and the relay's events) and the state machine in `ngit_pass`, so a
change to how a record is read has one file to change and one set of tests to read.

The kinds live here rather than in `ngit` because this is the module that parses them; the
retry limits and the trust policy stay in `ngit` and `ngit_pass`, where they are decided.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Optional, Sequence

import nostr_sdk as sdk

from .control import as_hex

#: NIP-34 kinds this bridge reads. 1630-1633 are the status kinds; only `applied` is news.
KIND_ISSUE = 1621
KIND_PR = 1618


#: A revision: `E` names the PR it updates, `c` the new tip. It is how a PR grows commits,
#: so it is the only event that can tell the bridge a review's verdict no longer covers the
#: tip (`ngit_labels`, `stale`).
KIND_PR_REVISION = 1619
KIND_APPLIED = 1631


#: A kind-1632 `closed` status: the proposal was withdrawn, or a rebase orphaned it and a
#: maintainer closed it. It is not a merge, so it cannot finish a card -- it hands the card
#: to a person with the closing event named.
KIND_CLOSED = 1632


#: A comment is NIP-22, not NIP-34: ngit 3.0.5 publishes `ngit issue comment` and
#: `ngit pr comment` as kind 1111 (`src/lib/git_events.rs`, `KIND_COMMENT`), and no ngit
#: release ever wrote 1622 -- the 1622s this bridge used to look for were hand-published.
#: Reading is kind-agnostic (`ngit issue view --comments` returns them either way); this
#: constant is for the watcher's subscription, which has to name a kind.
KIND_COMMENT = 1111


#: How a kind-1631 names the commit(s) it landed, most specific first. NIP-34 spells a merge
#: `merge-commit`; ngit 3.0.4 writes `merge-commit-id` instead -- one oid for a merge commit,
#: every commit the push added for a fast-forward -- so both are read. An applied patch (no
#: merge commit exists) carries `applied-as-commits` and is the fallback.
MERGE_COMMIT_TAGS = ("merge-commit", "merge-commit-id")
APPLIED_COMMIT_TAG = "applied-as-commits"

_HEX = set("0123456789abcdef")


# -- the records --------------------------------------------------------------


@dataclass(frozen=True)
class Comment:
    """One NIP-22 kind-1111 reply on an issue, as `ngit issue view --comments --json`
    reports it."""

    id: str            # nevent, or the hex id when it could not be encoded
    hex: str
    author: str        # npub
    body: str
    created_at: int = 0
    reply_to: str = ""


@dataclass(frozen=True)
class Issue:
    """A kind-1621 issue. The list form carries no body; `detail()` fills it in."""

    id: str            # nevent, as ngit prints it
    hex: str           # event id, the link key
    author: str        # npub
    subject: str
    body: str = ""
    comments: tuple[Comment, ...] = ()
    comment_count: int = 0
    status: str = "open"


@dataclass(frozen=True)
class PullRequest:
    """A kind-1618 event, reduced to what the channel message and the review task need."""

    id: str            # event id, hex
    author: str        # npub
    subject: str
    branch: str = ""
    created_at: int = 0
    nevent: str = ""
    #: The tip commit the `c` tag names, when the event carries one.
    commit: str = ""


@dataclass(frozen=True)
class Merge:
    """A kind-1631 applied/resolved status for a PR, with whatever commit it names.

    `evidence` is set only for a merge the pass established from the checkout rather than
    from a status event: the PR is applied, no record says so, and this is the sentence that
    says why (`its patch is already on master as decdff5`). An event-driven merge leaves it
    empty, because the event *is* the evidence.
    """

    pr_id: str         # hex of the root PR event
    commit: str = ""
    created_at: int = 0
    #: The status event itself, so two reads of one relay count it once.
    event_id: str = ""
    #: Why the pass believes it is applied, for a merge read from the checkout.
    evidence: str = ""
    #: The key that published the status. A merge is a maintainer's act, not anyone's.
    author: str = ""
    #: Every commit the status names, tip first: `merge-commit`/`merge-commit-id`, then the
    #: `applied-as-commits`/`c` list. A replay has no merge commit to walk, so this is where
    #: the commits it landed are found (`ngit_resolve`).
    commits: tuple[str, ...] = ()


@dataclass(frozen=True)
class Resolution:
    """What one attempt to publish an issue's resolved record did.

    `event_id` is the kind-1631 a reader will find on the issue root -- published now, or
    already there (`existing`), which is the same fact as far as the board is concerned.
    `error` is the sentence a pass prints when it could not publish one at all.
    """

    ok: bool = False
    event_id: str = ""
    existing: bool = False
    relays: int = 0
    error: str = ""
    #: What the issue's own thread said afterwards: "" when the comment published (or was
    #: already there), else the sentence to print. The status is the record a client folds and
    #: the comment is the sentence beside it -- a comment that did not publish must not make
    #: the pass forget a record that did.
    note: str = ""

    def line(self) -> str:
        if self.error:
            return self.error
        if not self.event_id:
            return "no relay took the resolved record"
        if self.existing:
            return f"already resolved by event {self.event_id}"
        return f"event {self.event_id} on {self.relays} relays"


#: `resolver(issue_id, commit=…, pr_id=…, authors=…, issue_author=…) -> Resolution`. Injected
#: because the one thing the bridge must not own is a key: the gateway identity signs it, in
#: `cli`. `issue_author` is who the comment beside the record is about, so a client can notify
#: them; it is the same person `authors` starts with on the pass's own path.
ResolveFn = Callable[..., Resolution]


@dataclass(frozen=True)
class Closed:
    """A kind-1632 closed status for a PR: no merge, so no card can be finished by it."""

    pr_id: str         # hex of the root PR event
    event_id: str = ""
    created_at: int = 0
    #: The key that published the close; the PR's own author may close it too.
    author: str = ""


@dataclass(frozen=True)
class Revision:
    """A PR update: the PR root it belongs to and the tip it moved the PR to.

    NIP-34's own spelling is kind 1619 (`E` names the PR, `c` the new tip). A client that
    republishes a proposal can also send the same tags on a second kind 1618, so the reader
    decides on the tags, not on the kind alone.
    """

    pr_id: str         # hex of the PR root event its `E` tag names
    commit: str = ""
    created_at: int = 0
    event_id: str = ""
    #: The key that published the revision. The PR's author may move its tip, and so may a
    #: maintainer when `ngit.maintainer_revisions` is on (the default); the pass decides.
    author: str = ""


@dataclass(frozen=True)
class PrFeed:
    """One poll's PR events: proposals, their revisions, and the merges that closed them.

    A revision is not a second proposal, so it is not folded into `prs`: the PR keeps its
    identity, its subject and its review task, and only its tip moves. That is also why
    the review task is keyed on the root: one card per PR, for the life of the PR.
    """

    prs: list[PullRequest] = field(default_factory=list)
    merges: list[Merge] = field(default_factory=list)
    revisions: list[Revision] = field(default_factory=list)
    #: Kind-1632 closes: a PR that stopped without landing. They cannot finish a card.
    closed: list[Closed] = field(default_factory=list)

    def newest_tips(self) -> dict[str, tuple[str, int]]:
        """Each PR's tip from this poll, with the time of the event that named it."""
        tips: dict[str, tuple[str, int]] = {}
        for pr in self.prs:
            if pr.commit:
                tips[pr.id] = (pr.commit, pr.created_at)
        for revision in self.revisions:
            if not revision.commit:
                continue
            seen = tips.get(revision.pr_id)
            if seen is None or revision.created_at >= seen[1]:
                tips[revision.pr_id] = (revision.commit, revision.created_at)
        return tips


# -- folding several reads into one feed --------------------------------------


def newest_revisions(revisions: Sequence[Revision]) -> list[Revision]:
    """One revision per PR: the newest tip the poll carried.

    An older one replayed by a relay, or re-read because of the cursor's overlap, must
    not move the tip back and invent a revision that never happened.
    """
    newest: dict[str, Revision] = {}
    for revision in revisions:
        if not revision.commit:
            continue
        seen = newest.get(revision.pr_id)
        if seen is None or revision.created_at >= seen.created_at:
            newest[revision.pr_id] = revision
    return list(newest.values())


def _newer_merge(candidate: Merge, current: Merge) -> bool:
    """Whether one status should stand over another for the same PR.

    A status that names a commit is the evidence a card can be finished on, so it outranks
    one that names none; between two of the same shape the newer event wins.
    """
    return (bool(candidate.commit), candidate.created_at) >= (
        bool(current.commit), current.created_at)


def merge_feeds(*feeds: PrFeed) -> PrFeed:
    """Fold several reads of the same relays into one feed, each event counted once.

    A status can arrive through both reads -- the repository's `#a` filter and the per-PR
    `#e` one -- and a relay can replay an event across passes. The fold is by event id, and
    for a PR that more than one status names, the newest record wins: a replayed older
    status must not turn the clock back on a merge or a close the board has moved past.
    """
    prs: dict[str, PullRequest] = {}
    revisions: dict[str, Revision] = {}
    merges: dict[str, Merge] = {}
    closed: dict[str, Closed] = {}
    seen: set[str] = set()
    for feed in feeds:
        for pr in feed.prs:
            if pr.id not in seen:
                seen.add(pr.id)
                prs[pr.id] = pr
        for revision in feed.revisions:
            key = revision.event_id or (f"{revision.pr_id}:{revision.commit}:"
                                        f"{revision.created_at}")
            if key not in seen:
                seen.add(key)
                revisions[key] = revision
        for merge in feed.merges:
            key = merge.event_id or f"{merge.pr_id}:{merge.commit}:{merge.created_at}"
            if key in seen:
                continue
            seen.add(key)
            current = merges.get(merge.pr_id)
            if current is None or _newer_merge(merge, current):
                merges[merge.pr_id] = merge
        for stopped in feed.closed:
            key = stopped.event_id or f"{stopped.pr_id}:{stopped.created_at}"
            if key in seen:
                continue
            seen.add(key)
            current_closed = closed.get(stopped.pr_id)
            if current_closed is None or stopped.created_at >= current_closed.created_at:
                closed[stopped.pr_id] = stopped
    return PrFeed(prs=list(prs.values()), merges=list(merges.values()),
                  revisions=list(revisions.values()), closed=list(closed.values()))


def with_statuses(feed: PrFeed, statuses: PrFeed) -> PrFeed:
    """The poll's feed with the trailing sweep's statuses folded in.

    One entry per PR and the newer event wins, so an event the incremental poll happened to
    carry is not replaced by an older copy of it. Only `merges` and `closed` come from the
    sweep: `prs` and `revisions` stay exactly what the poll delivered, which is what keeps the
    sweep out of the review-task and notice windows.
    """
    merges = {merge.pr_id: merge for merge in feed.merges}
    for merge in statuses.merges:
        seen = merges.get(merge.pr_id)
        if seen is None or merge.created_at > seen.created_at:
            merges[merge.pr_id] = merge
    closed = {stopped.pr_id: stopped for stopped in feed.closed}
    for stopped in statuses.closed:
        seen = closed.get(stopped.pr_id)
        if seen is None or stopped.created_at > seen.created_at:
            closed[stopped.pr_id] = stopped
    return PrFeed(prs=feed.prs, merges=list(merges.values()),
                  revisions=feed.revisions, closed=list(closed.values()))


# -- parsing events and `ngit --json` documents -------------------------------


def event_hex(value: str) -> str:
    """An event id as hex, from hex or an nevent/note. Empty when it is neither."""
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) == 64 and set(text.lower()) <= _HEX:
        return text.lower()
    try:
        return sdk.Nip19Event.from_bech32(text).event_id().to_hex()
    except Exception:  # noqa: BLE001 - not a NIP-19 event reference
        return ""


def npub_of(pubkey: str) -> str:
    """A key as npub, which is how a person recognizes it. Falls back to what it was given."""
    try:
        return sdk.PublicKey.parse(str(pubkey or "")).to_bech32()
    except Exception:  # noqa: BLE001
        return str(pubkey or "")


def nevent_of(event: dict[str, Any]) -> str:
    """An nevent for a raw event, so a reader can open it in a client."""
    try:
        return sdk.Nip19Event(
            sdk.EventId.parse(str(event["id"])),
            author=sdk.PublicKey.parse(str(event["pubkey"])),
            kind=sdk.Kind(int(event["kind"])),
        ).to_bech32()
    except Exception:  # noqa: BLE001 - a message with a hex id is still useful
        return str(event.get("id") or "")


def nevent_for(event_id: str, *, author: str = "", kind: int = 0) -> str:
    """An event reference from an id and whatever else is known about the event.

    A record built from a link row's parts holds the hex id, the author npub and the kind
    rather than the nevent `ngit` printed. Those are all a client needs to render the
    event as its own artifact, which is what a channel notice on a Nostr plane wants.
    Anything that is not a full event id is returned unchanged, so a caller can always
    print the result where it would have printed the id.
    """
    ident = str(event_id or "").strip().lower()
    if len(ident) != 64 or set(ident) - _HEX:
        return str(event_id or "")
    author_key = None
    if author:
        try:
            author_key = sdk.PublicKey.parse(str(author))
        except Exception:  # noqa: BLE001 - a bad author still leaves the id and kind
            author_key = None
    try:
        return sdk.Nip19Event(
            sdk.EventId.parse(ident),
            author=author_key,
            kind=sdk.Kind(int(kind)) if kind else None,
        ).to_bech32()
    except Exception:  # noqa: BLE001 - a message with a hex id is still useful
        return ident


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _tag(event: dict[str, Any], name: str) -> str:
    for tag in _as_list(event.get("tags")):
        if isinstance(tag, (list, tuple)) and len(tag) >= 2 and tag[0] == name:
            return str(tag[1])
    return ""


def _tags(event: dict[str, Any], name: str) -> list[str]:
    return [str(tag[1]) for tag in _as_list(event.get("tags"))
            if isinstance(tag, (list, tuple)) and len(tag) >= 2 and tag[0] == name]


def _root_id(event: dict[str, Any]) -> str:
    """The event a status or a revision refers to: the `root` marker wins, then the first `e`."""
    fallback = ""
    for tag in _as_list(event.get("tags")):
        if not isinstance(tag, (list, tuple)) or len(tag) < 2 or tag[0] != "e":
            continue
        marker = str(tag[3]) if len(tag) > 3 else ""
        if marker == "root":
            return str(tag[1])
        fallback = fallback or str(tag[1])
    return fallback


def issue_from_json(item: dict[str, Any]) -> Issue:
    """One row of `ngit issue list --json`."""
    identifier = str(item.get("id") or "").strip()
    return Issue(
        id=identifier,
        hex=event_hex(identifier),
        author=npub_of(str(item.get("author") or "")),
        subject=str(item.get("subject") or "").strip() or "(no subject)",
        comment_count=int(item.get("comment_count") or 0),
        status=str(item.get("status") or "open"),
    )


def issue_detail_from_json(data: dict[str, Any], ref: Issue) -> Issue:
    """`ngit issue view <id> --json --comments`, merged onto the list row we already have."""
    comments: list[Comment] = []
    for item in _as_list(data.get("comments")):
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("id") or "").strip()
        comments.append(Comment(
            id=identifier,
            hex=event_hex(identifier),
            author=npub_of(str(item.get("author") or "")),
            body=str(item.get("body") or ""),
            created_at=int(item.get("created_at") or 0),
            reply_to=str(item.get("reply_to") or ""),
        ))
    return replace(
        ref,
        subject=str(data.get("subject") or ref.subject).strip() or ref.subject,
        body=str(data.get("description") or ""),
        comments=tuple(comments),
        comment_count=int(data.get("comment_count") or len(comments)),
        status=str(data.get("status") or ref.status),
    )


def pull_request_from_event(event: dict[str, Any]) -> PullRequest:
    """A kind-1618 event. The subject tag is the title; the content is the description."""
    content = str(event.get("content") or "").strip()
    subject = _tag(event, "subject").strip()
    if not subject:
        subject = content.splitlines()[0].strip() if content else "(no subject)"
    return PullRequest(
        id=str(event.get("id") or ""),
        author=npub_of(str(event.get("pubkey") or "")),
        subject=subject[:200],
        branch=_tag(event, "branch-name"),
        created_at=int(event.get("created_at") or 0),
        nevent=nevent_of(event),
        commit=_tag(event, "c"),
    )


def looks_commit(value: str) -> bool:
    """A git object id: a full 40- or 64-character hex commit, nothing else.

    A `c` tag is written into review briefs, fix briefs and the merge record. It is also
    attacker-controlled on any event the bridge did not write, so a value that is not a
    commit is not a tip and is never stored or quoted as one.
    """
    text = str(value or "").strip().lower()
    return len(text) in (40, 64) and set(text) <= _HEX


def is_future(created_at: int, now: float, *, skew_s: int = 300) -> bool:
    """True for a timestamp beyond the clock skew the read set tolerates.

    A relay replaying an event cannot move a card if the event claims a time that has not
    happened yet; the newest-wins rules are all `created_at` comparisons.
    """
    return int(created_at or 0) > int(now) + int(skew_s)


def merge_from_event(event: dict[str, Any],
                     maintainers: Sequence[str] | None = None) -> Optional[Merge]:
    """A kind-1631 that refers to a root: a PR applied, or an issue resolved.

    NIP-34 spells both with one kind and the root id decides which the caller sees. The pass
    asks only about roots it links (see `Sync._status_roots`), and the link's kind is what
    decides whether a result means "the PR landed" or "the issue was answered".

    The commit comes from whichever spelling the publisher used: NIP-34's `merge-commit` or
    ngit's `merge-commit-id`. Only when neither names one is `applied-as-commits` read, which
    is what a proposal applied as patches carries -- there is no merge commit to name then.
    A commit that is not hex is dropped rather than quoted, and the card then stays open for
    want of evidence.

    `maintainers` is the status allowlist. `None` means the caller configured none at this
    layer -- a reader built only to parse, where the pass's own check is the gate -- while an
    empty sequence is an explicit "trust nobody": a merge is the maintainer's act, and the
    bridge must not finish cards on a stranger's word.
    """
    author = as_hex(str(event.get("pubkey") or ""))
    if maintainers is not None:
        allowed = {as_hex(who) for who in maintainers if str(who or "").strip()}
        if not allowed or author not in allowed:
            return None
    pr_id = _root_id(event)
    if not event_hex(pr_id):
        return None
    commit = ""
    for name in MERGE_COMMIT_TAGS:
        commit = _tag(event, name).strip()
        if commit:
            break
    listed = [*_tags(event, APPLIED_COMMIT_TAG), *_tags(event, "c")]
    if not commit:
        commit = listed[0].strip() if listed else ""
    if commit and not looks_commit(commit):
        commit = ""
    # Every commit the status names, so a replayed set can be read for its `Card:` trailers
    # even though there is no merge commit to walk. `commit` first: it is the one a record
    # names, and a reader that needs "the" commit takes the first.
    named = tuple(dict.fromkeys(item.strip().lower() for item in (commit, *listed)
                                if looks_commit(item)))
    return Merge(pr_id=event_hex(pr_id), commit=commit,
                 created_at=int(event.get("created_at") or 0),
                 event_id=str(event.get("id") or ""), author=author, commits=named)


def closed_from_event(event: dict[str, Any]) -> Optional[Closed]:
    """A kind-1632 closed status: the PR it names and the event that closed it.

    A close is not a merge and cannot finish a card, but it is not noise either: the card
    must stop waiting for a merge that will never come and hand itself to a person, with the
    closing event named so the reason can be read.

    The author travels with it. A maintainer may close any proposal; the PR's own author
    may withdraw theirs. Anyone else's close is checked and ignored by the caller, which is
    where the PR's author is known.
    """
    pr_id = event_hex(_root_id(event))
    if not pr_id:
        return None
    return Closed(pr_id=pr_id, event_id=str(event.get("id") or ""),
                  created_at=int(event.get("created_at") or 0),
                  author=as_hex(str(event.get("pubkey") or "")))


def revision_from_event(event: dict[str, Any]) -> Optional[Revision]:
    """A kind-1619 PR update: the PR its `E` tag names, and the tip its `c` tag moves to.

    NIP-34 spells the reference `E` (NIP-22); an event without one cannot be attached to a
    PR and is ignored rather than guessed at. The commit must be a hex object id: the tip is
    written into review briefs and compared with an approval, so a free-text `c` tag is not
    one. The author travels with it, and the caller accepts it only from the PR's author.
    """
    pr_id = event_hex(_tag(event, "E"))
    commit = _tag(event, "c").strip()
    if not pr_id or not looks_commit(commit):
        return None
    return Revision(pr_id=pr_id, commit=commit,
                    created_at=int(event.get("created_at") or 0),
                    event_id=str(event.get("id") or ""),
                    author=as_hex(str(event.get("pubkey") or "")))


# -- the link note, and folding a re-push onto the root it repeats ------------


def _detail(link: dict[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(link.get("detail") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


#: The prefix a link row carries when the pass read a PR root and deliberately made no card
#: of its own. What follows is the reason, in words a person reads (`skipped: folded onto
#: cb9e6d85`); `detail.folded_into` carries the root in full for code. A skipped row is a
#: record, not a lifecycle: it never advances, and every walk that owns a *root's* card
#: skips it. Silence was the bug: a PR the bridge passed over left no row at all, so
#: nothing -- not the board, not the store, not the operator -- could say it had been seen.
SKIPPED_PREFIX = "skipped: "


def is_skipped(link: Mapping[str, Any] | None) -> bool:
    """Whether this row says the pass read the root and deliberately made no card of its own."""
    return str((link or {}).get("state") or "").startswith(SKIPPED_PREFIX)


def folded_into(link: Mapping[str, Any] | None) -> str:
    """The root a short-lived proposal was folded onto, in full; "" when it is not a fold."""
    return str(_detail(dict(link or {})).get("folded_into") or "")


# `ngit pr checkout <root>` checks out `pr/<branch>-(<root event id, first 8 hex>)`; a push
# from that branch publishes the name with the `pr/` stripped, so the suffix reaches the
# 1618's `branch-name` whenever the whole string fits the writer's 60-character cut.
_PR_CHECKOUT_SUFFIX = re.compile(r"-\(([0-9a-f]{8})\)$")


def _fold_root(known: Mapping[tuple[str, str], str], author: str, branch: str, *,
               pr_id: str = "") -> str | None:
    """The root a proposal belongs to: the exact (author, branch), or its checkout name.

    A decorated name folds only when its hex is the event id of the root it names -- what
    `ngit pr checkout` appends -- so a branch genuinely called `topic-(deadbeef)` is a
    different branch unless `deadbeef` happens to open the root of `topic`. `pr_id` is the
    proposal itself, which the caller has already seeded into `known`: an exact match on it
    names no root, so the decorated lookup still has to run.

    `HEAD` is not a branch name, and never folds. A client that published it pushed whatever
    commit the worktree had checked out, so two cards can arrive on it without being the same
    work; folding the second onto the first leaves it with no link, no card and no reader for
    its comments. It is treated as its own branch, which is what it is.
    """
    if branch.split("(", 1)[0] == "HEAD":
        return None
    root = known.get((author, branch))
    if root is not None and root != pr_id:
        return root
    match = _PR_CHECKOUT_SUFFIX.search(branch)
    if match is None:
        return None
    candidate = known.get((author, branch[:match.start()]))
    if candidate is None or candidate == pr_id:
        return None
    return candidate if candidate.startswith(match.group(1)) else None


def fold_repeats(links: Sequence[Mapping[str, Any]],
                 prs: Sequence[PullRequest], applied: Mapping[str, Merge],
                 closed: set[str] | None = None) -> tuple[list[PullRequest], list[Revision]]:
    """Split proposals into new PRs and repeats of a PR the bridge already has.

    A proposal's identity is its event id, so a re-push that a client published as a
    *second* 1618 -- a rebased branch read as a fresh proposal -- would otherwise be a
    second PR, a second card and a second notice. The branch is the work's identity:
    one author cannot have two live proposals from the same source branch. A proposal
    whose (author, branch) an existing, unapplied link already names is folded onto
    that root as a revision; the oldest link wins, because the 1618 that opened the PR
    is the record. A proposal with no tip names no revision and is left as a PR.

    The key is the branch **as published**: the 1618's `branch-name`, cut by ngit to 60
    characters. A push made from the branch `ngit pr checkout` created publishes
    `<branch>-(<8 hex root id>)` when the source branch is 49 characters or fewer. That
    suffix is stripped, but only when the hex is the event id of the root the branch
    names -- the decoration ngit itself writes -- so a branch genuinely called
    `<branch>-(deadbeef)` stays distinct. The incident's branch was 74 characters, so the
    cut removed its suffix and its two roots carry one name; the short one is pinned by
    `test_a_repush_from_the_checked_out_branch_makes_one_card`.
    """
    closed = closed or set()
    known: dict[tuple[str, str], str] = {}
    for link in links:
        source = str(link.get("source_id") or "")
        if (not source or source in applied or source in closed
                or str(link.get("state") or "") in ("merged", "closed")
                or is_skipped(link)):
            # Applied and closed are final: the same author pushing the same branch
            # again afterwards is a new proposal, not a revision of a finished one. A
            # `skipped: folded onto <root>` row is the *alias*, not a root: seeding it
            # would let a later re-push fold onto the alias and name a card that never
            # existed for it.
            continue
        note = _detail(link)
        author, branch = str(note.get("author") or ""), str(note.get("branch") or "")
        if author and branch:
            known.setdefault((author, branch), source)
    # The poll's own proposals are folded among themselves too, oldest first: a first
    # poll that carries both a re-push and the proposal it repeats must still make one
    # card, not two that the next poll can no longer untangle.
    #
    # A proposal a status in this same feed already finished is not seeded: finished is
    # final, and a root that will never carry a card cannot be the root the next proposal
    # folds onto. The supersede is exactly this shape -- the author closes a bad root and
    # republishes the branch within seconds -- and both events reach one poll, so folding
    # there would hand the live proposal to a dead root and leave the PR open on the relay
    # with no card, no reader and no verdict for ever.
    for pr in sorted(prs, key=lambda p: (p.created_at, p.id)):
        if pr.id in applied or pr.id in closed:
            continue
        if pr.branch and pr.commit:
            known.setdefault((pr.author, pr.branch), pr.id)
    fresh: list[PullRequest] = []
    repeats: list[Revision] = []
    for pr in prs:
        # A proposal a status in this feed already finished is never a revision: it has
        # its own record to write (a merge, a close) and must not be folded onto the live
        # proposal that replaced it.
        root = (_fold_root(known, pr.author, pr.branch, pr_id=pr.id)
                if pr.branch and pr.commit and pr.id not in applied and pr.id not in closed
                else None)
        if root and root != pr.id:
            repeats.append(Revision(pr_id=root, commit=pr.commit,
                                    created_at=pr.created_at, event_id=pr.id,
                                    author=as_hex(pr.author)))
            continue
        fresh.append(pr)
    return fresh, repeats


def pr_detail(pr: PullRequest, *, task_error: str = "") -> dict[str, Any]:
    """What a later poll needs about a PR whose event it may no longer be carrying."""
    detail: dict[str, Any] = {"nevent": pr.nevent, "subject": pr.subject,
                              "author": pr.author, "branch": pr.branch}
    if pr.commit:
        detail["commit"] = pr.commit
    if task_error:
        # The one thing that makes a later poll try the review task again: the channel was
        # already told there is none, so the retry posts nothing and only makes the task.
        detail["task_error"] = task_error
    return detail


def pr_from_note(pr_id: str, note: Mapping[str, Any], *, tip: str = "") -> PullRequest:
    """A PR as the link row remembers it, for a brief a later pass rewrites.

    A revision and a verdict can both arrive on a poll that no longer carries the PR's own
    event, so the row's note is what the new brief is built from. `tip` is the commit the
    brief is written for -- the new one on a revision, the reviewed one on a fix.
    """
    return PullRequest(id=str(pr_id), author=str(note.get("author") or ""),
                       subject=str(note.get("subject") or ""),
                       branch=str(note.get("branch") or ""),
                       nevent=str(note.get("nevent") or ""), commit=str(tip or ""))
