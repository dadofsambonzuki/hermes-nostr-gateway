"""The issue <-> PR join, said out loud on both threads as NIP-22 comments.

Why this module exists
----------------------
A card that began life as an issue holds the store's `ngit_links` row for it, and the merge
route already publishes the kind-1631 that *resolves* the issue when the card's proposal lands
(`pr_status.resolved_event`). What no route said was the join itself: a contributor watching the
issue saw no proposal, and a reviewer reading the proposal saw no issue. The relationship
existed only in this box's store, which is no help to either of them.

So the link is published where both can read it, as NIP-22 kind-1111 comments (the kind ngit
3.x publishes for `ngit issue comment` and `ngit pr comment`):

* on the **issue**, when the proposal opens -- `PR: <id>` and the proposal's own reference;
* on the **proposal**, when it opens -- `Issue: <id>` and the issue's own reference;
* on the **issue**, when the work lands -- `Resolved: <commit>`, naming the proposal and the
  commit `master` now points at. That comment is the sentence a person reads; the kind-1631 is
  the status a client folds, and a merge publishes both.

Idempotency is the thread, not the store. Each comment carries one machine-readable line naming
what it is about -- the same idea as a verdict's `Tip:` line -- and a writer reads the thread
first and publishes only what is missing. That is what lets two routes write the same comment:
`scripts/open_pr.sh push` and `hng ngit link` for the pair, `hng ngit resolved` and the pass's
off-box resolver for the merge note. Whichever runs second finds the first, and a retry after a
half-finished run fills in the half that did not land.

A short id is refused at the door. A marker naming eight characters names nothing a reader can
resolve, and the comment then cannot be matched to its own subject on the next run -- the same
rule `pr_status` applies to a status.

Why not 1622: NIP-34 says replies "should follow NIP-22 comment", and ngit 3.x publishes 1111
for both an issue and a PR thread. A 1622 is a kind no ngit release ever wrote, so a comment
published as one is invisible to the CLI everyone here reads with.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Optional, Sequence

from . import pr_status
from .control import as_hex
from .ngit import NgitError
from .ngit_fold import KIND_ISSUE, KIND_PR, event_hex, nevent_of
from .publisher import publish as publish_events

#: NIP-22. See the module docstring for why not 1622.
KIND_COMMENT = 1111

#: The marker lines: the machine-readable half of each comment, and what makes a second run
#: quiet. A reader looks for the exact line, so a comment about another proposal -- or about a
#: different commit -- is never mistaken for this one.
MARK_PR = "PR:"
MARK_ISSUE = "Issue:"
MARK_RESOLVED = "Resolved:"

#: Full ids only: a marker has to name something a reader can open, and be matchable next time.
_EVENT = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")

#: `reader(root_ids) -> {root id: [raw kind-1111 events]}`, the shape `RelayLabels.comments`
#: returns. Injected so a test needs no relay, and so the one read stays the pass's own.
Reader = Callable[[Sequence[str]], Mapping[str, Sequence[dict[str, Any]]]]


def _full_event(value: str, what: str) -> str:
    """A 64-character event id, or raise with the reason it is not one."""
    text = str(value or "").strip().lower()
    if not _EVENT.match(text):
        raise NgitError(f"{text[:16]!r} is not a full event id: a {what} link names its root"
                        " by the 64-character id")
    return text


def _full_commit(value: str) -> str:
    """A 40-character commit id, or raise: a short one names no commit a reader can resolve."""
    text = str(value or "").strip().lower()
    if not _COMMIT.match(text):
        raise NgitError(f"{text[:16]!r} is not a full 40-character commit id: the resolution"
                        " comment names the commit master points at")
    return text


def thread_reader(relays: Sequence[str], address: str, *,
                  secret: Optional[str] = None) -> Reader:
    """The repository's own threads, read from where the pass reads comments.

    A NIP-22 comment carries no `a` tag, so it cannot be found under the repository's
    coordinate: the read is by root (`#E`), which is exactly the ids a caller already has. One
    REQ per relay for the whole batch, so reading both threads of a pair costs one round trip.
    """
    from .ngit import RelayLabels

    labels = RelayLabels(list(relays), address, secret=secret)

    def read(root_ids: Sequence[str]) -> Mapping[str, Sequence[dict[str, Any]]]:
        grouped, _answered = labels.comments(list(root_ids))
        return grouped

    return read


def carrying(events: Sequence[Mapping[str, Any]], marker: str, value: str) -> str:
    """The id of the comment that already states `marker value`, or "".

    Read line by line rather than by substring: `Resolved: <commit>` is one line, and a comment
    that merely discusses the commit is not a statement about it.
    """
    wanted = f"{marker} {value}".lower()
    for event in events or ():
        body = str(event.get("content") or "")
        for line in body.splitlines():
            if line.strip().lower() == wanted:
                return str(event.get("id") or "")
    return ""


def stated(*, root_id: str, marker: str, value: str, relays: Sequence[str], address: str,
           secret: Optional[str] = None, reader: Optional[Reader] = None) -> str:
    """The id of the comment on this root that already says this, or "".

    A total answer or a refusal, never a guess: a thread that cannot be read raises, because
    publishing without knowing is how a retry adds a second copy of the same sentence.
    """
    read = reader or thread_reader(relays, address, secret=secret)
    try:
        grouped = read([root_id]) or {}
    except Exception as exc:  # noqa: BLE001 - a relay failure is a sentence, not a traceback
        raise NgitError(f"the thread on {root_id[:8]} could not be read ({exc}), so nothing"
                        " was published") from exc
    return carrying(grouped.get(root_id, ()), marker, value)


# -- the comments --------------------------------------------------------------

def comment_event(*, root_id: str, root_kind: int, body: str, root_author: str = "",
                  created_at: Optional[int] = None) -> dict[str, Any]:
    """An unsigned NIP-22 kind-1111 comment on an issue or a PR root.

    `E`/`K` are the thread's root and its kind, `P` its author; `e`/`k`/`p` are the parent,
    which for a top-level comment is the root itself. No `a` tag: a NIP-22 comment carries none,
    and a reader that filtered on the repository's address would never see it.

    `root_author` is what puts the person the comment is *about* on it -- the issue's author on
    the issue's thread, the proposal's on the proposal's -- so a client can notify them.
    """
    author = as_hex(root_author)
    tags: list[list[str]] = [["E", str(root_id)], ["K", str(int(root_kind))]]
    if author:
        tags.append(["P", author])
    tags.extend([["e", str(root_id)], ["k", str(int(root_kind))]])
    if author:
        tags.append(["p", author])
    return {
        "kind": KIND_COMMENT,
        "content": str(body),
        "created_at": int(created_at if created_at is not None else time.time()),
        "tags": tags,
    }


def issue_body(*, pr_id: str, pr_nevent: str = "", pr_subject: str = "") -> str:
    """What the issue's thread says when a proposal opens: which one, and what happens next."""
    subject = f" — {pr_subject}" if pr_subject else ""
    where = f"nostr:{pr_nevent}" if pr_nevent else pr_id
    return "\n".join([
        f"**PR {pr_id[:8]}**{subject}",
        where,
        "",
        "That pull request carries the work for this issue; it is resolved when the pull"
        " request is merged.",
        "",
        f"{MARK_PR} {pr_id}",
    ])


def pr_body(*, issue_id: str, issue_nevent: str = "", issue_subject: str = "") -> str:
    """What the proposal's thread says when it is known to answer an issue."""
    subject = f" — {issue_subject}" if issue_subject else ""
    where = f"nostr:{issue_nevent}" if issue_nevent else issue_id
    return "\n".join([
        f"**Issue {issue_id[:8]}**{subject}",
        where,
        "",
        "This proposal answers that issue. Merging it resolves the issue.",
        "",
        f"{MARK_ISSUE} {issue_id}",
    ])


def resolution_body(*, commit: str, pr_id: str = "", pr_nevent: str = "",
                    pr_subject: str = "") -> str:
    """What the issue's thread says when the work lands: the commit, and the proposal."""
    head = f"**Resolved** on master as `{commit[:12]}`"
    lines = [head]
    if pr_id:
        subject = f" — {pr_subject}" if pr_subject else ""
        lines.append(f"by **PR {pr_id[:8]}**{subject}")
        if pr_nevent:
            lines.append(f"nostr:{pr_nevent}")
    lines += [
        "",
        "The work is merged; this issue is resolved by it.",
        "",
        f"{MARK_RESOLVED} {commit}",
    ]
    return "\n".join(lines)


def issue_link_event(*, issue_id: str, pr_id: str, issue_author: str = "",
                     pr_nevent: str = "", pr_subject: str = "") -> dict[str, Any]:
    """The unsigned comment the *issue's* thread gets when a proposal opens."""
    return comment_event(root_id=issue_id, root_kind=KIND_ISSUE, root_author=issue_author,
                         body=issue_body(pr_id=pr_id, pr_nevent=pr_nevent,
                                         pr_subject=pr_subject))


def pr_link_event(*, pr_id: str, issue_id: str, pr_author: str = "", issue_nevent: str = "",
                  issue_subject: str = "") -> dict[str, Any]:
    """The unsigned comment the *proposal's* thread gets when its issue is known."""
    return comment_event(root_id=pr_id, root_kind=KIND_PR, root_author=pr_author,
                         body=pr_body(issue_id=issue_id, issue_nevent=issue_nevent,
                                      issue_subject=issue_subject))


def resolution_event(*, issue_id: str, commit: str, issue_author: str = "", pr_id: str = "",
                     pr_nevent: str = "", pr_subject: str = "",
                     created_at: Optional[int] = None) -> dict[str, Any]:
    """The unsigned comment that marks an issue resolved, by id and commit."""
    return comment_event(
        root_id=issue_id, root_kind=KIND_ISSUE, root_author=issue_author,
        body=resolution_body(commit=commit, pr_id=pr_id, pr_nevent=pr_nevent,
                             pr_subject=pr_subject),
        created_at=created_at)


# -- what a publish did -------------------------------------------------------

@dataclass(frozen=True)
class Stated:
    """What one comment's publish attempt did, in the words a caller reports.

    `existing` is the other half: the thread already carries the statement, so nothing was
    sent and `event_id` is the comment that says it. A caller treats that as success -- the
    sentence a contributor needs is on the thread either way.
    """

    event_id: str = ""
    relays: tuple[str, ...] = ()
    delivered: tuple[str, ...] = ()
    refused: tuple[tuple[str, str], ...] = ()
    error: str = ""
    existing: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.existing or self.delivered)

    def line(self) -> str:
        if self.error:
            return self.error
        if self.existing:
            return f"already stated by event {self.event_id}" if self.event_id else "already stated"
        if not self.delivered:
            why = "; ".join(f"{relay}: {reason or 'refused'}" for relay, reason in self.refused)
            return f"no relay took the comment ({why or 'no relays configured'})"
        return f"event {self.event_id} on {len(self.delivered)}/{len(self.relays)} relays"


@dataclass(frozen=True)
class Link:
    """The two comments that make an issue and its proposal reference each other."""

    issue_id: str = ""
    pr_id: str = ""
    issue: Stated = Stated()
    pr: Stated = Stated()

    @property
    def ok(self) -> bool:
        return self.issue.ok and self.pr.ok

    def lines(self) -> list[str]:
        """One line per thread, both naming the pair they join."""
        head = f"link-record {self.pr_id[:8]} <-> {self.issue_id[:8]}"
        return [f"{head} | issue thread: {self.issue.line()}",
                f"{head} | PR thread: {self.pr.line()}"]


def _publish(event: Mapping[str, Any], relays: Sequence[str], secret: str,
             publish: Optional[Callable[..., Mapping[str, tuple[bool, Optional[str]]]]] = None
             ) -> Stated:
    """Sign one comment and send it to every relay in the repository's read set."""
    sender = publish or publish_events
    targets = tuple(dict.fromkeys(str(relay).strip() for relay in relays
                                   if str(relay or "").strip()))
    if not targets:
        return Stated(error="no relays to publish a comment to: the repository announcement"
                            " named none and ngit.relays is empty")
    try:
        signed = pr_status.signed(event, secret)
    except Exception as exc:  # noqa: BLE001 - this runs from a shell script
        raise NgitError(f"could not sign the comment: {type(exc).__name__}: {exc}") from exc
    try:
        answers = sender(signed, list(targets), secret=secret) or {}
    except Exception as exc:  # noqa: BLE001 - a transport failure is a report line
        return Stated(event_id=str(signed.get("id") or ""), relays=targets,
                      error=f"publish failed: {type(exc).__name__}: {exc}"[:200])
    delivered = tuple(relay for relay, (ok, _why) in answers.items() if ok)
    refused = tuple((relay, str(why or "")) for relay, (ok, why) in answers.items() if not ok)
    return Stated(event_id=str(signed.get("id") or ""), relays=targets,
                  delivered=delivered, refused=refused)


# -- the two writers -----------------------------------------------------------

def publish_link(*, pr_id: str, issue_id: str, address: str, relays: Sequence[str], secret: str,
                 pr_nevent: str = "", pr_subject: str = "", issue_nevent: str = "",
                 issue_subject: str = "", pr_author: str = "", issue_author: str = "",
                 reader: Optional[Reader] = None,
                 publish: Optional[Callable[..., Mapping[str, tuple[bool, Optional[str]]]]] = None
                 ) -> Link:
    """Publish the issue<->proposal pair, skipping whichever half already exists.

    Two reads and at most two events: the issue's thread is asked for `PR: <id>` and the
    proposal's for `Issue: <id>`. A pair is one round trip per root per relay, and the command
    runs once per proposal, so the cost is the proposal's, not the pass's.

    Both comments are signed by the caller's key -- normally the gateway identity, a maintainer,
    which is what lets the bridge and every other ngit reader see them on the repository's
    threads at all.
    """
    pid = _full_event(pr_id, "proposal")
    iid = _full_event(issue_id, "issue")
    seen_issue = stated(root_id=iid, marker=MARK_PR, value=pid, relays=relays, address=address,
                       secret=secret, reader=reader)
    seen_pr = stated(root_id=pid, marker=MARK_ISSUE, value=iid, relays=relays, address=address,
                     secret=secret, reader=reader)
    out = Link(issue_id=iid, pr_id=pid)
    if seen_issue:
        out = replace(out, issue=Stated(event_id=seen_issue, relays=tuple(relays), existing=True))
    else:
        out = replace(out, issue=_publish(
            issue_link_event(issue_id=iid, pr_id=pid, issue_author=issue_author,
                             pr_nevent=pr_nevent, pr_subject=pr_subject),
            relays, secret, publish))
    if seen_pr:
        out = replace(out, pr=Stated(event_id=seen_pr, relays=tuple(relays), existing=True))
    else:
        out = replace(out, pr=_publish(
            pr_link_event(pr_id=pid, issue_id=iid, pr_author=pr_author,
                          issue_nevent=issue_nevent, issue_subject=issue_subject),
            relays, secret, publish))
    return out


def publish_resolution(*, issue_id: str, commit: str, address: str, relays: Sequence[str],
                       secret: str, pr_id: str = "", pr_nevent: str = "", pr_subject: str = "",
                       issue_author: str = "", reader: Optional[Reader] = None,
                       publish: Optional[Callable[..., Mapping[str, tuple[bool, Optional[str]]]]]
                       = None) -> Stated:
    """Publish the comment that marks an issue resolved, unless it is already there.

    The half a contributor reads: the kind-1631 `pr_status.resolved_event` publishes is the
    status a client folds, and this is the sentence that says which proposal landed and as what.
    Both are written by the same two routes, so a merge through `scripts/merge_pr.sh` and one
    the pass resolves after the fact converge on one comment the same way they converge on one
    status.
    """
    iid = _full_event(issue_id, "issue")
    digest = _full_commit(commit)
    seen = stated(root_id=iid, marker=MARK_RESOLVED, value=digest, relays=relays,
                  address=address, secret=secret, reader=reader)
    if seen:
        return Stated(event_id=seen, relays=tuple(relays), existing=True)
    return _publish(
        resolution_event(issue_id=iid, commit=digest, issue_author=issue_author,
                         pr_id=str(pr_id or "").strip().lower(), pr_nevent=pr_nevent,
                         pr_subject=pr_subject),
        relays, secret, publish)


def pr_reference(repo: Any, pr_id: str, *,
                 detail: Optional[Callable[..., dict[str, Any]]] = None
                 ) -> tuple[str, str]:
    """A proposal's nevent and subject, best effort, from `ngit pr view`.

    The reference is worth one call -- a comment that names a proposal by an id a person can
    open is the whole point -- and it is not worth failing a merge over, so a checkout that
    cannot answer leaves the comment naming the hex id alone.
    """
    ident = event_hex(str(pr_id or ""))
    if not ident:
        return "", ""
    read = detail or pr_status.pr_detail
    try:
        data = read(repo, ident)
    except Exception:  # noqa: BLE001 - enrichment, never the record
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    author = as_hex(str(data.get("author") or ""))
    nevent = nevent_of({"id": ident, "pubkey": author, "kind": KIND_PR}) if author else ""
    return nevent, str(data.get("subject") or "").strip()


__all__ = [
    "KIND_COMMENT",
    "Link",
    "MARK_ISSUE",
    "MARK_PR",
    "MARK_RESOLVED",
    "Reader",
    "Stated",
    "carrying",
    "comment_event",
    "issue_body",
    "issue_link_event",
    "pr_body",
    "pr_link_event",
    "pr_reference",
    "publish_link",
    "publish_resolution",
    "resolution_body",
    "resolution_event",
    "stated",
    "thread_reader",
]
