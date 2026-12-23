"""The report: what a pass says -- to a cron, to a channel, to a card.

Why this module exists
----------------------
A sync pass decides; this module is the half that speaks. Two audiences, one surface:

* the **operator's** report (`Report`, `ReconcileReport`) -- counts and rows a cron reads as
  `--json` and a person scans as lines, including the notes that say what was refused and
  why. A dry run says "would" everywhere and writes nothing;
* the **reader's** text -- the one line an issue gets, the question an unrecognised author
  answers, the review brief, the fix brief, the verdict, the merge and close notices. These
  are the words a person acts on, so they are built here rather than inline in the pass:
  a message that names the wrong board, tip or command is a bug with its own test, and a
  pass that grows a new transition should not also be the place its wording is invented.

The briefs are tests' subject too: `test_ngit` asserts the exact `Tip:` line the review brief
carries, because the merge route reads it back. Keeping the wording here is what makes that
a single place to change rather than a string buried in a 2500-line state machine.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .ngit_config import Target
from .ngit_fold import (
    KIND_ISSUE,
    KIND_PR,
    Closed,
    Issue,
    Merge,
    PullRequest,
    Revision,
    nevent_for,
    npub_of,
)
from .ngit_labels import CHANGES_REQUESTED
from .roles import GATEWAY, Role


@dataclass
class Report:
    """What one sync did, in a shape a cron can read (`--json`) and a human can scan."""

    channel: str
    repo: str
    board: str
    assignee: str
    address: str = ""
    dry_run: bool = False
    #: The trailing window the status sweep re-read this pass, or 0 when there is no sweep. It
    #: is here, not only in the counts, so an operator can see the sweep *ran* even when it
    #: found nothing -- the whole point is that a quiet pass is not the same as a blind one.
    sweep_hours: int = 0
    issues: dict[str, int] = field(default_factory=lambda: {
        "seen": 0, "created": 0, "ready": 0, "held": 0, "existing": 0,
        "comments": 0, "comments_skipped": 0, "deleted": 0, "deferred": 0,
        "would_create": 0, "waiting": 0, "would_wait": 0, "would_post": 0,
        #: Issues a maintainer's kind-1631 resolved: the link moved and the card (if one
        #: was still open) was finished by it.
        "resolved": 0, "would_resolve": 0,
        #: The bridge's word on an issue's card: `in-progress` while claimed and running,
        #: `blocked` while it waits on a person. Counted when published, not when retracted.
        "labels": 0, "label_errors": 0,
        #: Issue records this pass published itself, because the merge that answered them
        #: was made off-box and published only the proposal's applied status.
        "published": 0, "would_publish": 0})
    mentions: dict[str, int] = field(default_factory=lambda: {
        "seen": 0, "created": 0, "existing": 0, "ignored": 0, "deferred": 0,
        "would_create": 0, "requested": 0, "would_request": 0})
    prs: dict[str, int] = field(default_factory=lambda: {
        "seen": 0, "signalled": 0, "merged": 0, "existing": 0, "deferred": 0,
        "pending": 0, "would_post": 0, "tasks": 0, "review_errors": 0, "held": 0,
        "labels": 0, "label_errors": 0, "review_labels": 0,
        "revisions": 0, "reopened": 0, "would_reopen": 0,
        "approved": 0, "changes": 0, "applied": 0, "ignored": 0,
        "completed": 0, "unblocked": 0, "blocked": 0, "would_close": 0, "closed": 0,
        "verdicts": 0, "verdict_errors": 0, "would_verdict": 0,
        #: A held review card freed because a trusted key vouched for the PR with a
        #: `review-required` label -- the label-route twin of an `hng ngit answer --yes`.
        "label_released": 0,
        #: Cards re-queued because the branch moved after the card was finished, under a
        #: version that recorded the tip without re-queuing it: the heal for that state.
        "healed": 0, "would_heal": 0,
        #: Proposals read and folded onto an earlier root -- a re-push published as a second
        #: 1618. Each one leaves a `skipped: folded onto <root>` row and no card of its own.
        "folded": 0,
        #: Links that were already `pending` when the pass began and still are at its end.
        #: `stale_orphaned` of them have no notice queued at all; `stale_oldest_s` is the age
        #: of the oldest. Counting only what this tick queued is what hid a stuck queue.
        "stale_pending": 0, "stale_orphaned": 0, "stale_oldest_s": 0,
        #: Status events the trailing sweep re-read: applied/closed only, never a proposal.
        "swept": 0})
    previews: dict[str, int] = field(default_factory=lambda: {
        "built": 0, "failed": 0, "deferred": 0, "removed": 0, "expired": 0,
        "would_build": 0, "would_remove": 0, "would_expire": 0})
    posted: int = 0
    #: Channel messages that did not reach the daemon. Counted, not repeated: a relay-free
    #: poll can fail twenty times for the same reason, and a cron log needs one line.
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def delivery_failed(self, reason: str) -> None:
        self.failed += 1
        note = f"message not delivered: {reason}"
        if note not in self.errors:
            self.errors.append(note)

    def delivery_pending(self, reason: str) -> None:
        """A notice the daemon has not taken yet: queued, not lost, and not an error."""
        note = f"queued for the next pass ({reason})"
        if note not in self.notes:
            self.notes.append(note)

    def as_dict(self) -> dict[str, Any]:
        return {"channel": self.channel, "repo": self.repo, "board": self.board,
                "assignee": self.assignee, "repo_address": self.address,
                "dry_run": self.dry_run, "issues": dict(self.issues), "prs": dict(self.prs),
                "mentions": dict(self.mentions), "sweep_hours": self.sweep_hours,
                "previews": dict(self.previews),
                "posted": self.posted, "failed": self.failed,
                "errors": list(self.errors), "notes": list(self.notes)}

    def lines(self) -> list[str]:
        out = [f"channel: {self.channel}", f"repo:    {self.repo}"
               + (f" ({self.address})" if self.address else " (not a nostr repo)"),
               f"board:   {self.board}  (assignee {self.assignee})"]
        i, p = self.issues, self.prs
        out.append(f"issues:  {i['seen']} seen, {i['created']} created ({i['ready']} ready,"
                   f" {i['held']} held), {i['existing']} known, {i['comments']} comment(s)"
                   + (f", {i['resolved']} resolved" if i["resolved"] else "")
                   + (f", {i['waiting']} waiting for a ready label" if i["waiting"] else "")
                   + (f", {i['deleted']} deleted by hand" if i["deleted"] else "")
                   + (f", {i['deferred']} waiting for the next poll" if i["deferred"] else "")
                   + (f", {i['would_wait']} would wait for a ready label"
                      if self.dry_run and i["would_wait"] else "")
                   + (f", {i['would_resolve']} would resolve"
                      if self.dry_run and i["would_resolve"] else "")
                   + (f", {i['would_create']} would be created" if self.dry_run else ""))
        m = self.mentions
        if any(m.values()):
            out.append(f"mentions: {m['seen']} seen, {m['created']} reply task(s)"
                       + (f", {m['requested']} review(s) re-queued" if m["requested"] else "")
                       + (f", {m['existing']} known" if m["existing"] else "")
                       + (f", {m['ignored']} from an untrusted author" if m["ignored"] else "")
                       + (f", {m['deferred']} waiting for the next poll" if m["deferred"] else "")
                       + (f", {m['would_create']} would create a task"
                          if self.dry_run and m["would_create"] else "")
                       + (f", {m['would_request']} would re-queue a review"
                          if self.dry_run and m["would_request"] else ""))
        out.append(f"prs:     {p['seen']} seen, {p['signalled']} signalled,"
                   f" {p['merged']} merged, {p['existing']} known"
                   + (f", {p['held']} held for an answer" if p["held"] else "")
                   + (f", {p['label_released']} released by a review-required label"
                      if p["label_released"] else "")
                   + (f", {p['ignored']} ignored from an unauthorised author"
                      if p["ignored"] else "")
                   + (f", {p['closed']} closed" if p["closed"] else "")
                   + (f", {p['pending']} pending (queued for the next pass)"
                      if p["pending"] else "")
                   + (f", {p['tasks']} review task(s)" if p["tasks"] else "")
                   + (f", {p['folded']} folded onto an earlier root" if p["folded"] else "")
                   + (f", {p['revisions']} revision(s)" if p["revisions"] else "")
                   + (f", {p['reopened']} card(s) reopened" if p["reopened"] else "")
                   + (f", {p['healed']} card(s) re-queued for a newer tip"
                      if p["healed"] else "")
                   + (f", {p['would_heal']} would be re-queued"
                      if self.dry_run and p["would_heal"] else "")
                   + (f", {p['approved']} card(s) finished by an approval"
                      if p["approved"] else "")
                   + (f", {p['changes']} fix card(s) queued" if p["changes"] else "")
                   + (f", {p['applied']} PR(s) applied without a status event"
                      if p["applied"] else "")
                   + (f", {p['completed']} card(s) completed by a merge" if p["completed"] else "")
                   + (f", {p['unblocked']} card(s) released by a merge" if p["unblocked"] else "")
                   + (f", {p['blocked']} card(s) blocked by a close" if p["blocked"] else "")
                   + (f", {p['would_close']} would close" if self.dry_run else "")
                   + (f", {p['would_reopen']} would reopen" if self.dry_run else "")
                   + (f", {p['review_errors']} review failure(s)" if p["review_errors"] else "")
                   + (f", {p['labels']} label(s) published" if p["labels"] else "")
                   + (f", {p['review_labels']} reviewer label(s) published"
                      if p.get("review_labels") else "")
                   + (f", {p['label_errors']} label failure(s)" if p["label_errors"] else "")
                   + (f", {p['verdicts']} verdict(s) published" if p["verdicts"] else "")
                   + (f", {p['verdict_errors']} verdict failure(s)" if p["verdict_errors"] else "")
                   + (f", {p['would_verdict']} verdict(s) would be published"
                      if self.dry_run and p["would_verdict"] else "")
                   + (f", {p['deferred']} waiting for the next poll" if p["deferred"] else "")
                   + (f", {p['would_post']} would be posted" if self.dry_run else ""))
        if self.sweep_hours:
            out.append(f"sweep:   {p['swept']} applied/closed event(s) re-read over"
                       f" {self.sweep_hours}h (status kinds only)")
        pv = self.previews
        if any(pv.values()):
            out.append(
                f"previews: {pv['built']} built, {pv['failed']} failed"
                + (f", {pv['deferred']} deferred" if pv["deferred"] else "")
                + (f", {pv['removed']} removed" if pv["removed"] else "")
                + (f", {pv['expired']} expired" if pv["expired"] else "")
                + (f", {pv['would_build']} would be built"
                   if self.dry_run and pv["would_build"] else "")
                + (f", {pv['would_remove']} would be removed"
                   if self.dry_run and pv["would_remove"] else "")
                + (f", {pv['would_expire']} would expire"
                   if self.dry_run and pv["would_expire"] else ""))
        if p.get("stale_pending"):
            out.append(
                f"stale:   {p['stale_pending']} link row(s) were already pending when this"
                f" pass began and still are (oldest {_age(int(p.get('stale_oldest_s') or 0))}"
                + (f", {p['stale_orphaned']} with no notice queued"
                   if p.get("stale_orphaned") else "")
                + ")")
        out.append(f"posted:  {self.posted} channel message(s)"
                   + (f", {self.failed} not delivered" if self.failed else "")
                   + (" (dry run: nothing written)" if self.dry_run else ""))
        for error in self.errors:
            out.append(f"error:   {error}")
        for note in self.notes:
            out.append(f"note:    {note}")
        return out


@dataclass
class ReconcileRow:
    """One verdict-parked card, and the transition its verdict earns (or would).

    `status` is the card's status when the pass found it, `to` the one it lands in, `who`
    the profile it lands on -- the implementer for a changes request, the reviewer for a
    verdict that a newer tip has superseded. `why` is the sentence an operator reads.
    """

    task_id: str
    pr_id: str
    status: str
    verdict: str = ""
    verdict_event: str = ""
    to: str = ""
    who: str = ""
    why: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"card": self.task_id, "pr": self.pr_id, "from": self.status,
                "to": self.to, "assignee": self.who, "verdict": self.verdict,
                "verdict_event": self.verdict_event, "why": self.why}

    def line(self) -> str:
        return (f"{self.task_id}  PR {self.pr_id[:8]}  {self.status} -> {self.to or '?'}"
                + (f" ({self.who})" if self.who else "") + f": {self.why}")


@dataclass
class ReconcileReport:
    """What one reconcile did: the cards it moved (or would), the reasons, the failures.

    One row per card rather than counters, because the question this pass answers is
    "which cards, and where to" -- an operator runs it once, reads four lines and knows
    the blast radius before agreeing to it. `--json` is the same rows.
    """

    channel: str
    repo: str
    board: str
    address: str = ""
    dry_run: bool = False
    cards: list[ReconcileRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"channel": self.channel, "repo": self.repo, "board": self.board,
                "repo_address": self.address, "dry_run": self.dry_run,
                "cards": [card.as_dict() for card in self.cards],
                "errors": list(self.errors), "notes": list(self.notes)}

    def lines(self) -> list[str]:
        out = [f"channel: {self.channel}",
               f"repo:    {self.repo}"
               + (f" ({self.address})" if self.address else " (not a nostr repo)"),
               f"board:   {self.board}"]
        verb = "would move" if self.dry_run else "moved"
        for card in self.cards:
            out.append(f"{verb}: {card.line()}")
        out.append(f"{len(self.cards)} card(s) {'would move' if self.dry_run else 'moved'}"
                   + (" (dry run: nothing written)" if self.dry_run else ""))
        for error in self.errors:
            out.append(f"error:   {error}")
        for note in self.notes:
            out.append(f"note:    {note}")
        return out


def notice_state(kind: int, notice: str) -> str:
    """The link state a notice earns once the daemon has taken it.

    A verdict notice earns none: the verdict event is already on the PR, and the link row's
    state is the PR's lifecycle (`pending`, `signalled`, `merged`), not a message's. "" is
    "the receipt is the whole change".
    """
    if int(kind) == KIND_PR:
        if notice == "merged":
            return "merged"
        if notice == "closed":
            return "closed"
        if notice == "question":
            return "asked"
        if notice.startswith("review:"):
            return ""
        return "signalled"
    if notice == "question":
        return "asked"
    if notice == "waiting":
        # The issue is still not authorised: the channel has been told, and the link must
        # keep saying `waiting` so the next pass re-reads the label instead of assuming a
        # question was asked (or that a hand-deleted task was decided).
        return "waiting"
    if notice == "resolved":
        # A resolution is final for the issue: the record that said so is the state, and
        # the delivery must not fall through to `ready` and reopen what it just closed.
        return "resolved"
    return "ready"


# -- the messages -------------------------------------------------------------
#
# A notice lands in a Nostr plane, where a client renders an event reference as the event
# itself. Every message here therefore names its issue or PR by an `nevent`, never by a
# bare hex id: the stored reference when the link row has one, otherwise encoded from the
# id, author and kind the row does hold.


def _issue_ref(issue: Issue) -> str:
    """The issue as a renderable reference: its stored nevent, else one built from its parts."""
    if str(issue.id or "").startswith("nevent1"):
        return issue.id
    return nevent_for(issue.hex or issue.id, author=issue.author, kind=KIND_ISSUE)


def _pr_ref(pr: PullRequest) -> str:
    """The PR as a renderable reference: its stored nevent, else one built from its parts."""
    if pr.nevent:
        return pr.nevent
    return nevent_for(pr.id, author=pr.author, kind=KIND_PR)


def notice_message(issue: Issue, task_id: str) -> str:
    """The one line a trusted author's issue gets. A notice, not a question."""
    return f"issue {_issue_ref(issue)} -> {task_id}"


def question_message(issue: Issue, task_id: str, target: Target, assignee: str) -> str:
    """The one question an unrecognised author's issue gets, and what `yes` would do."""
    return "\n".join([
        f'Unrecognised author for "{issue.subject}"',
        f"author: {issue.author}",
        f"issue: {_issue_ref(issue)}",
        f"task: {task_id} (held, not queued)",
        "",
        f"Reply yes to queue it on board {target.board} for {assignee}, or no to leave it out.",
    ])


def waiting_message(issue: Issue, label: str) -> str:
    """The one line an issue gets while it waits for a trusted `ready` label.

    It names no task on purpose: there is none, and saying so is what stops a reader
    wondering whether the bridge lost it. The label is the authorisation, and the repo is
    where it is written, so the message points at the issue rather than at a reply here.
    """
    return "\n".join([
        f'issue "{issue.subject}" by {issue.author}',
        _issue_ref(issue),
        f"no task yet: a trusted author adds the `{label}` label to queue it",
    ])


def mention_title(kind: str, root_subject: str, author: str,
                  role: Optional[Role] = None) -> str:
    """A reply task's title: short, and unambiguous about which thread it answers."""
    subject = (root_subject or "(no subject)").strip()
    if len(subject) > 80:
        subject = subject[:77].rstrip() + "..."
    who = "" if role is None or role.name == GATEWAY else f" the {role.name} role"
    return f"Reply to {author[:14]}'s mention{who} on {kind} \"{subject}\""


def mention_body(*, kind: str, root: str, root_nevent: str, comment: dict[str, Any],
                 target: Target, secret_file: str, role: Optional[Role] = None) -> str:
    """What a reply needs: the words, the thread, and the exact command that publishes it.

    The wording is the worker's to write -- this is a person asking the bot a question in
    public, and a canned paragraph is worse than no reply. The command is not: `--reply-to`
    keeps the answer in the thread, and the key file is the only identity whose reply reads
    as the bot's own. Writing it here means the worker does not have to rediscover ngit's
    spelling of either.

    When the comment names a role rather than the gateway, the body says which one, and a
    role with no profile of its own (the Deps Bot) carries the command its answer actually
    is: a run, not a message.
    """
    body = str(comment.get("content") or "").strip() or "(the comment has no words)"
    author = npub_of(str(comment.get("pubkey") or ""))
    comment_id = str(comment.get("id") or "")
    command = "pr" if kind == "PR" else "issue"
    named = ("this gateway" if role is None or role.name == GATEWAY
             else f"the {role.name} role ({role.npub or role.key})")
    if secret_file:
        publish = (f"ngit {command} comment {root_nevent} --body-file <path to your reply> "
                   f"--reply-to {comment_id} --nsec-file {secret_file}")
    else:
        publish = ("no reply key is configured (`ngit.reply_secret_file`): answer in the "
                   "channel instead and say why")
    lines = [
        f"{author} mentioned {named} on a {kind} in {target.address or target.repo}.",
        "",
        "Their comment:",
        "",
        *[f"> {line}" for line in body.splitlines()],
        "",
        "---",
        f"Root: {root}",
        f"Root nevent: {root_nevent}",
        f"Comment: {comment_id}",
        f"Author: {author}",
        "",
    ]
    if role is not None and role.how:
        lines += [
            f"The {role.name} role has no profile of its own. Its answer here is not a",
            "paragraph: carry out the request with the command below and report what it did.",
            "",
            f"  {role.how}",
            "",
        ]
    lines += [
        "Write one reply as this gateway (its own voice, not a summary of the repo) and publish",
        "it in the thread:",
        "",
        f"  {publish}",
        "",
        "Then add a one-line comment on this task naming what you posted, and complete it.",
        "Do not change code, labels, or the issue/PR state, and do not reply with anything the",
        "comment did not ask for.",
    ]
    return "\n".join(lines)


def pr_question_message(pr: PullRequest, task_id: str, target: Target,
                        assignee: str) -> str:
    """The one question an unrecognised PR author gets: no review runs until a human says yes.

    A review task checks a proposal out and executes its tests, so an unauthorised PR is not
    a message to announce -- it is a person's decision, asked once, with the command that
    records the answer.
    """
    where = f" on {pr.branch}" if pr.branch else ""
    return "\n".join([
        f'Unrecognised author for PR "{pr.subject}"',
        f"author: {pr.author}{where}",
        f"PR: {pr.id}",
        f"nevent: {_pr_ref(pr)}",
        f"task: {task_id or '(none)'} (held, not queued)",
        "",
        "Nothing reviews or runs this proposal until someone trusts its author.",
        f"Reply yes to queue it on board {target.board} for {assignee}, or no to leave it out.",
        f"`hng ngit answer {task_id or '<task>'} --yes --by <npub>` records either answer.",
    ])


def ready_message(pr: PullRequest, *, review_task: str = "", problem: str = "") -> str:
    """The one message a new PR gets: what it is, where to read it, who reviews it.

    The review task is named here rather than in a second message: a PR is one event in the
    channel, and a reader who wants to know who is looking at it should not have to find a
    second post. When no task could be made the message says so, and why.
    """
    where = f" on {pr.branch}" if pr.branch else ""
    lines = [f'PR "{pr.subject}" by {pr.author}{where} - ready for review', _pr_ref(pr)]
    if review_task:
        lines.append(f"review task {review_task}")
    elif problem:
        lines.append(f"no review task: {problem}")
    return "\n".join(lines)


def review_title(pr: PullRequest) -> str:
    """The title: short enough to scan in a column, exact enough to know which PR it is."""
    return f"Review PR {pr.id[:8]}: {pr.subject}"

#: How many earlier verdicts the link row keeps, and how many of them a brief prints. The
#: row keeps more than the brief shows so a truncated brief can say how many it left out,
#: and the print cap is what stops a long argument from growing the card body forever.
VERDICT_LOG = 10
HISTORY_VERDICTS = 5


#: How many moves of the branch's tip the row keeps, for placing a verdict that is older
#: than the tip the PR carries now.
TIP_LOG = 10


#: How many of the card's own comments a re-review quotes, and how much of one comment.
HISTORY_CARD_NOTES = 3
HISTORY_EXCERPT = 900


def _when(at: int) -> str:
    """A timestamp as a reader's UTC clock, or a plain admission that there is none."""
    if not at:
        return "at an unrecorded time"
    return dt.datetime.fromtimestamp(int(at), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _age(seconds: int) -> str:
    """A duration as an operator reads it: `14m`, `2h 03m`, `3d 04h`."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _quote(text: str, limit: int = HISTORY_EXCERPT) -> list[str]:
    """One comment as a markdown quote, cut at `limit` characters with the cut shown."""
    body = (text or "").strip()
    if not body:
        return []
    if len(body) > limit:
        body = body[:limit].rstrip() + "\n[...]"
    return [f"> {line}" if line.strip() else ">" for line in body.splitlines()]


@dataclass(frozen=True)
class EarlierVerdict:
    """One verdict from a PR's past, as the bridge recorded it when it read it.

    The comment stays on the PR; what the row adds is the **tip** it was given for, which
    no comment is trusted to state and which the bridge is the only witness to. `findings`
    is the comment's own words, trimmed -- a brief that summarised them would be the
    paraphrase this feature exists to avoid.
    """

    label: str = ""
    event_id: str = ""
    created_at: int = 0
    tip: str = ""
    author: str = ""
    findings: str = ""

    @classmethod
    def from_detail(cls, row: Mapping[str, Any]) -> "EarlierVerdict":
        return cls(label=str(row.get("label") or ""),
                   event_id=str(row.get("event") or ""),
                   created_at=int(row.get("at") or 0),
                   tip=str(row.get("tip") or ""),
                   author=str(row.get("author") or ""),
                   findings=str(row.get("findings") or ""))

    def as_detail(self) -> dict[str, Any]:
        return {"label": self.label, "event": self.event_id, "at": self.created_at,
                "tip": self.tip, "author": self.author, "findings": self.findings}

    def headline(self) -> tuple[str, str]:
        """The two lines a reviewer scans: what was decided, then over which commit."""
        label = self.label or "a verdict this bridge could not read"
        where = f"comment {self.event_id}" if self.event_id else "an unnamed comment"
        tip = (f"covering tip {self.tip}" if self.tip
               else "covering a tip this bridge did not record")
        who = f"; by {npub_of(self.author)}" if self.author else ""
        return f"{label} -- {where}", f"{_when(self.created_at)}, {tip}{who}"


@dataclass(frozen=True)
class ReviewHistory:
    """What a re-review has to know before it judges a new tip.

    Built from the link row's verdict log and the card's own comments -- the facts the
    bridge recorded as it read them, quoted, plus pointers at the PR's thread, where the
    whole conversation lives. Empty for a first review, whose brief is unchanged.
    """

    verdicts: tuple[EarlierVerdict, ...] = ()      # newest first, already capped
    revision: Mapping[str, Any] = field(default_factory=dict)   # the newest tip move
    notes: tuple[Mapping[str, Any], ...] = ()      # the card's comments, oldest first
    omitted: int = 0                               # earlier verdicts the caps left out

    def empty(self) -> bool:
        return not (self.verdicts or self.revision or self.notes)


def tip_covered(detail: Mapping[str, Any], created_at: int, *, tip: str = "",
                tip_at: int = 0) -> str:
    """The tip a verdict was given for, from what the row remembers of the branch's moves.

    A verdict covers the tip that was current when it was published -- the rule the label
    pass already applies. The current tip answers that directly when the verdict is newer
    than the last move; otherwise the newest recorded move older than the verdict does, and
    the proposal's own commit is the last resort. Empty when the row cannot say, which the
    brief prints as "a tip this bridge did not record" rather than guessing at one.
    """
    current = str(tip or detail.get("tip") or "")
    current_at = int(tip_at or detail.get("tip_at") or 0)
    if not created_at or (current and (not current_at or created_at >= current_at)):
        return current
    best, best_at = "", 0
    for move in detail.get("tips") or ():
        if not isinstance(move, Mapping):
            continue
        at = int(move.get("at") or 0)
        if at and at <= created_at and at >= best_at:
            best, best_at = str(move.get("tip") or ""), at
    return best or str(detail.get("commit") or "")


def review_history_lines(pr: PullRequest, history: ReviewHistory, *,
                         task_id: str = "") -> list[str]:
    """The preamble a re-review opens with: what was decided before, and where to read it.

    The card body is regenerated when a revision reopens the card, so this is the one place
    a second reviewer is told a first one has been here. Both records are named because a
    brief can quote a comment and cannot carry a conversation; the quotes are excerpts of
    the real comments, and the worker is told to read the threads rather than trust them.
    """
    lines = [
        "# This is a re-review: the PR has a history",
        "",
        "Read both records before you judge anything. The quotes below are excerpts, and a",
        "verdict written without them repeats work that was already done, or contradicts it",
        "without noticing:",
        "",
        f"* the PR's own thread: `ngit pr view {pr.nevent or pr.id} --comments` -- every",
        "  verdict published on the PR, and the author's replies to them;",
    ]
    if task_id:
        lines.append(f"* this card's thread: `kanban_show {task_id}` -- the revision note(s)")
        lines.append("  and the author's reply saying where the fix left the branch.")
    else:
        lines.append("* this card's thread -- the revision note(s) and the author's reply")
        lines.append("  saying where the fix left the branch.")
    if history.verdicts:
        lines.append("")
        if history.omitted:
            lines.append(f"The newest {len(history.verdicts)} of"
                         f" {len(history.verdicts) + history.omitted} earlier verdicts --"
                         f" {_plural(history.omitted, 'older one')} not shown here, read"
                         " them on the PR:")
        else:
            lines.append(f"The {_plural(len(history.verdicts), 'earlier verdict')},"
                         " newest first:")
        lines.append("")
        for number, verdict in enumerate(history.verdicts, start=1):
            first, second = verdict.headline()
            lines.append(f"{number}. {first}")
            lines.append(f"   {second}")
            lines.extend(_quote(verdict.findings) or
                         ["   (this bridge did not record the comment's words; read it on the PR)"])
            lines.append("")
    if history.revision:
        revision = history.revision
        tip = str(revision.get("tip") or "")
        event = str(revision.get("event") or "")
        moved = f" (event {event})" if event else ""
        lines.append("## The revision this pass reviews")
        lines.append("")
        lines.append(f"The tip moved to {tip or '(unnamed)'}{moved} at"
                     f" {_when(int(revision.get('at') or 0))}. A verdict recorded before that"
                     " time covers the tip before it, not this one.")
        lines.append("")
    if history.notes:
        lines.append(f"## This card's own thread (the newest"
                     f" {_plural(len(history.notes), 'comment')})")
        lines.append("")
        for note in history.notes:
            lines.append(f"* {str(note.get('author') or 'someone')} at"
                         f" {_when(int(note.get('created_at') or 0))}:")
            lines.extend(_quote(str(note.get("body") or ""), limit=400))
        lines.append("")
    lines.append("## What this pass is asked")
    lines.append("")
    last = history.verdicts[0] if history.verdicts else None
    if last is not None and last.label == CHANGES_REQUESTED:
        lines.extend([
            "The last verdict asked for changes, so this pass answers it finding by finding.",
            "For each finding in that verdict -- the ones quoted above, or read them from the",
            "verdict on the PR -- state **fixed**, **still open** or **not addressed**, with",
            "the evidence on the same line:",
            "",
            "  - <the finding, in a few words>: fixed -- <the file and line, the test, the output>",
            "  - <the finding, in a few words>: still open -- <what is still wrong>",
            "",
        ])
    elif last is not None:
        lines.extend([
            "The last verdict approved an earlier tip. This pass reviews the revision that",
            "followed it: judge what changed, and say plainly whether it disturbs anything",
            "the earlier verdict covered.",
            "",
        ])
    lines.extend([
        "If this pass concludes something the earlier verdict did not, say so explicitly and",
        "give the reason. A contradiction between two verdicts is information: no finding is",
        "re-litigated, and none is dropped, without saying what changed your mind.",
        "",
        "---",
        "",
    ])
    return lines


def review_body(pr: PullRequest, target: Target, *,
                history: Optional[ReviewHistory] = None, task_id: str = "") -> str:
    """What a reviewer needs to judge this PR, and the one thing they must not do.

    The brief is the point of the task: "should this merge" answered with reasons, on the
    record, instead of in the channel's scrollback. Merging is left out on purpose -- it is
    the operator's decision, and a reviewed PR is evidence for it, not the decision itself.

    A re-review opens with `history`, not with the procedure: a second pass that cannot see
    what the first one decided is a first review with a PR attached, and the history is the
    one context the card already holds and the brief never said. A first review passes no
    history and gets the brief it always got.
    """
    source = pr.branch or "(the PR names no branch)"
    into = target.default_branch
    against = into or "(the repository's default branch)"
    steps = [
        f"1. Check the proposal out: `ngit pr checkout {pr.nevent or pr.id}`",
        f"   then read it against {against}:"
        f" `git diff {into or '<target>'}...HEAD` (or `git log -p {into or '<target>'}..HEAD`).",
        "2. Run the repository's own gates from that tree: `ruff check` and `pytest`. Say",
        "   what ran and what it printed, including anything that was already failing.",
        "   Run them in this card's worktree only -- never in the deploy checkout -- and do",
        "   not give the PR's code the daemon's keys or its live config.",
        "3. Report the verdict on this task with the reasons -- merge, or changes needed --",
        "   and say what the gates could not catch: behaviour, tests that do not exercise the",
        "   change, and anything the PR leaves out.",
        "4. Start that comment with exactly one of these lines, and name the commit you",
        "   reviewed on a `Tip:` line right under it:",
        "",
        "       Verdict: approved",
        "       Tip: <the sha on this brief's `Tip:` line>",
        "",
        "       Verdict: changes-requested",
        "       Tip: <the same sha>",
        "",
        "   Do not publish it yourself with `ngit pr comment`: the bridge publishes this",
        "   comment verbatim, signed by the review identity, and a hand-published copy is a",
        "   second verdict on the PR. One review is one comment. Write it as the text a reader",
        "   of the PR should see -- it is published as written, not summarised. The PR's label",
        "   is derived from the newest kind-1111 verdict on the PR root, and the merge guard",
        "   reads the same event; a verdict recorded only here is neither, and cannot count as",
        "   a second signature. The `Tip:` line is what lets a merge tell an approval of this",
        "   revision from an approval of an earlier one, so an approval without it is refused",
        "   (the pass appends the tip it knows when you leave it out, but yours is the one that",
        "   says what you actually read). Name the commit the **branch** is at -- this brief's",
        "   line, not the sha your local `ngit pr checkout` replay of the patches creates: the",
        "   merge compares it with the branch, which never carries that one.",
    ]
    opening: list[str] = []
    if history is not None and not history.empty():
        opening = review_history_lines(pr, history, task_id=task_id)
    return "\n".join([
        *opening,
        f'PR "{pr.subject}" by {pr.author}',
        "",
        f"PR:         {pr.id}",
        f"nevent:     {pr.nevent}",
        f"Repository: {target.address or target.repo}",
        f"Author:     {pr.author}",
        f"Source:     {source}",
        f"Target:     {against}",
        *([f"Tip:        {pr.commit}"] if pr.commit else []),
        "",
        "---",
        "",
        "Review this PR and report a verdict. Do not merge it: merging is the operator's,",
        "or a follow-up task. This task ends with a verdict, not a merge.",
        "",
        "If the PR touches the fold, the pass and the report together -- `ngit_fold.py`,",
        "`ngit_pass.py` and `ngit_report.py` -- say why in the verdict when its description",
        "does not: each is a surface with one reason to change, and a change that needs all",
        "of them is usually more than one change. Most need one.",
        "",
        "The verdict ends this review, and the bridge applies it: `approved` completes the",
        "card -- the merge is still a person's -- and `changes-requested` queues a fix card",
        "for the implementer, carrying your findings verbatim, and leaves this card parked on",
        "the verdict until the fix arrives as a revision. So write the verdict on this card as",
        "a comment, naming the tip it covers, then park the card with `kanban_block`, putting",
        "`Verdict: approved` or `Verdict: changes-requested` first in the reason and the tip",
        "after it. That park is a hand-off, not a question: the bridge publishes the comment",
        "on the PR and reads the verdict back from the PR root, and it acts on the card on",
        "its next pass. **Do not call kanban_complete** -- the board",
        "refuses it while the PR is open, and a verdict recorded only on this card leaves",
        "the PR's label where it was.",
        "",
        *steps,
    ])


def fix_title(pr_id: str, subject: str) -> str:
    """The fix card's title: which PR it fixes, in the shape the review card uses."""
    short = str(pr_id or "")[:8]
    return f"Fix PR {short}: {subject}" if subject else f"Fix PR {short}"


def fix_body(pr: PullRequest, target: Target, *, tip: str, findings: str,
             event_id: str, review_task: str = "") -> str:
    """What a worker needs to make a changes-requested verdict go away.

    A fix is its own unit of work, so this is its own card: the verdict's own words, quoted
    rather than summarised (a worker that has to open a relay to learn what is wrong is a
    worker that fixes what it guessed), the branch and the tip the verdict covered, and the
    one thing that ends it -- a revision on that same branch, which is what reopens the PR's
    review card.
    """
    branch = pr.branch or "(the PR names no branch)"
    into = target.default_branch or "<the repository's default branch>"
    base = f"origin/{into}" if target.default_branch else "<the target branch>"
    return "\n".join([
        f'Changes requested on PR "{pr.subject}" -- fix them on its own branch and push a',
        "revision. This card is the fix; the PR's review card stays parked until the revision",
        "moves the tip.",
        "",
        f"PR:         {pr.id}",
        f"nevent:     {pr.nevent}",
        f"Repository: {target.address or target.repo}",
        f"Branch:     {branch}",
        *([f"Tip:        {tip}"] if tip else []),
        f"Verdict:    comment {event_id or '(unknown)'}",
        *([f"Review:     {review_task}"] if review_task else []),
        "",
        "---",
        "",
        "The findings, as the reviewer published them:",
        "",
        findings.strip() or "(the verdict comment names them; read it on the PR)",
        "",
        "---",
        "",
        "Do not merge, and do not review this tip: the work is the fix.",
        "",
        f"1. Check the PR out: `ngit pr checkout {pr.nevent or pr.id}` -- this card's worktree,",
        "   never the deploy checkout.",
        f"2. Fix the findings on its own branch (`{branch}`), on top of the tip"
        + (f" the verdict covers ({tip[:12]})" if tip else " the verdict covers") + ".",
        "3. Run the repository's own gates from that tree: `ruff check src tests scripts",
        "   benchmarks` and `pytest -q`. Say what ran and what it printed, including anything",
        "   that was already failing.",
        "4. Publish the fix as a revision of this PR rather than a second one -- the full patch",
        f"   set, never a delta: `ngit pr send {base}..HEAD --base $(git rev-parse {base})"
        f" --in-reply-to {pr.id}`.",
        "   The revision reopens the PR's review card for the new tip, and the merge route",
        "   then needs a fresh verdict on the fixed tip.",
        "5. Complete this card with the new tip as the result. If you cannot complete it, park",
        "   it with `Revision: <tip>` as the first word of the reason and the bridge finishes it.",
    ])


def revision_note(note: dict[str, Any], revision: Revision) -> str:
    """The one comment a revision puts on the PR's existing card.

    It names the tip and the event that moved it, and says what that does to a review that
    was already recorded: a reviewer opening the card after a reopen has to be able to see
    which commit is current without reading the channel.
    """
    subject = str(note.get("subject") or "")
    where = f'"{subject}"' if subject else f"PR {revision.pr_id[:8]}"
    lines = [f"Revision: {where} tip is now {revision.commit}"]
    if revision.event_id:
        lines[0] += f" (event {revision.event_id})"
    nevent = str(note.get("nevent") or "")
    if nevent:
        lines.append(nevent)
    lines.append("Review this tip: a verdict recorded before it covers the earlier revision.")
    return "\n".join(lines)


def applied_how(merge: Merge) -> str:
    """How the PR landed, in the words the channel and the card both use.

    A status event says `merged as <commit>`. A merge the pass established from the checkout
    says `applied as <commit>` and gives the evidence, because no record claims a merge: the
    patch itself is what landed, and a reader who checks the commit can see it.
    """
    if merge.commit:
        how = f"merged as {merge.commit}"
    else:
        how = "merged"
    if merge.evidence:
        how = f"applied as {merge.commit}" if merge.commit else "applied"
        how += f" ({merge.evidence})"
    return how


def merged_message(pr: PullRequest | None, merge: Merge, nevent: str = "") -> str:
    how = applied_how(merge)
    if pr is None:
        return f"PR {nevent or nevent_for(merge.pr_id, kind=KIND_PR)} {how}"
    return f'PR "{pr.subject}" by {pr.author} {how}\n{_pr_ref(pr) or nevent}'


def resolved_message(issue: Issue | None, merge: Merge) -> str:
    """One line for an issue a maintainer's status record resolved: the merge, in words.

    It says *what* landed, not just that something did: the commit is the fact a reader can
    check, and the issue's own nevent is what the line is about.
    """
    how = f"resolved as {merge.commit}" if merge.commit else "resolved"
    if issue is None or not issue.subject:
        where = (_issue_ref(issue) if issue is not None and issue.id
                 else nevent_for(merge.pr_id, kind=KIND_ISSUE))
        return f"issue {where} {how}"
    return f'issue "{issue.subject}" by {issue.author} {how}\n{_issue_ref(issue)}'


def review_verdict_message(pr_id: str, verdict: str, task_id: str, *,
                           nevent: str = "", author: str = "") -> str:
    """The one line a published verdict puts in the channel.

    The PR as an nevent, not its bare hex id, so a client on the Nostr plane renders the
    proposal itself and decides how to show it -- the same form the issue notice uses. The
    id, its author and its kind are enough to build the reference when the link row did not
    store one. The card is named because that is where the reasoning lives, and the verdict
    word is the label's word.
    """
    reference = nevent or nevent_for(pr_id, author=author, kind=KIND_PR)
    return f"review {reference} -> {verdict} (task {task_id})"


def closed_message(pr: PullRequest, stopped: Closed) -> str:
    """One line for a PR that stopped without landing: not a merge, and not silence.

    The channel was told the PR was ready for review; leaving that as the last word would
    make a withdrawn proposal read as one still waiting. The closing event is named so a
    reader can see who closed it and why.
    """
    by = f" (event {stopped.event_id})" if stopped.event_id else ""
    return (f'PR "{pr.subject}" by {pr.author} was closed without a merge{by}\n'
            f"{_pr_ref(pr)}")


def task_body(issue: Issue, target: Target) -> str:
    """The task body: the issue's own text, then who and where it came from."""
    body = (issue.body or "").strip() or "(the issue has no body)"
    return "\n".join([
        body,
        "",
        "---",
        f"Issue: {issue.id}",
        f"Author: {issue.author}",
        f"Repo: {target.address or target.repo}",
    ])
