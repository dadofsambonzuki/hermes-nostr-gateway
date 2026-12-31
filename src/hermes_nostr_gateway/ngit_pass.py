"""The pass: one walk over a channel's repo, and the state machine it drives.

Why this module exists
----------------------
This is the bridge's one writer. It reads issues, PR proposals, statuses, revisions, labels
and verdicts (through `ngit` and `ngit_fold`), decides what each means for the board and the
channel, and writes: a task, a link row, a queued notice, a guard, a label, a verdict. Every
collaborator is injected, so the tests drive the whole machine without a relay, a daemon or
an `ngit` child process.

Why it is not in `ngit.py` any more: `ngit.py` was 5000 lines because this class lived in it,
and every card that added a transition edited the file every card that added a reader edited.
The split is by reason to change -- a new read shape is `ngit_fold`, a new sentence is
`ngit_report`, a new transition is here -- so a card touches the surface it is actually
changing. Nothing about the state machine moved: the methods, their order and their comments
are the ones that were in `ngit.py`, and `test_ngit` is unchanged except for where it imports
`Sync` and the record types from.

The monotonicity rules the pass obeys are documented where they are enforced: the guard is
`ngit_guard` (the board refuses `done` while a PR is open), the verdict is `ngit_verdict`
(one comment, published verbatim), the label is `ngit_labels` (one live word per PR), and the
fold that turns several reads into one feed is `ngit_fold`.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import replace
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from . import ngit_guard, ngit_resolve
from .applied import Checkout as AppliedCheckout
from .applied import Evidence
from .control import ControlConfig, as_hex
from .kanban import (
    BLOCKED,
    DONE,
    FIXED_MARK,
    READY,
    REVIEW,
    VERDICT_MARK,
    Anchor,
    Board,
    BoardError,
    fix_key,
)
from .ngit import (
    APPLIED_APPROVED,
    APPLIED_CHANGES,
    CURSOR_OVERLAP_S,
    KIND_ISSUE,
    KIND_PR,
    MAX_STATUS_PRS,
    SWEEP_CURSOR,
    TERMINAL_GUARD_STATES,
    TRUSTED_PLANE,
    AuditReport,
    NgitError,
    NotifyBusy,
    NotifyError,
    PrRead,
    ReadState,
    StateSource,
    audit,
)
from .ngit_config import BridgeConfig, Target, owns_from
from .ngit_fold import (
    SKIPPED_PREFIX,
    Closed,
    Issue,
    Merge,
    PrFeed,
    PullRequest,
    ResolveFn,
    Revision,
    _detail,
    event_hex,
    fold_repeats,
    folded_into,
    is_skipped,
    merge_feeds,
    newest_revisions,
    npub_of,
    pr_detail,
    pr_from_note,
    with_statuses,
)
from .ngit_labels import (
    ANCHOR_KEYS,
    APPROVED,
    CHANGES_REQUESTED,
    QUEUE_LABELS,
    REVIEW_REQUIRED,
    REVIEWING,
    VERDICT_LABELS,
    Label,
    Labeler,
    Verdict,
    VerdictAnchor,
    anchor_detail,
    anchor_verdict,
    issue_word,
    label_event,
    newest_label,
    reconcile_labels,
    review_labels,
    reviewer_word,
)
from .ngit_report import (
    HISTORY_CARD_NOTES,
    HISTORY_EXCERPT,
    HISTORY_VERDICTS,
    TIP_LOG,
    VERDICT_LOG,
    EarlierVerdict,
    ReconcileReport,
    ReconcileRow,
    Report,
    ReviewHistory,
    _when,
    applied_how,
    closed_message,
    fix_body,
    fix_title,
    mention_body,
    mention_title,
    merged_message,
    notice_message,
    notice_state,
    pr_question_message,
    question_message,
    ready_message,
    resolved_message,
    review_body,
    review_history_lines,
    review_title,
    review_verdict_message,
    revision_note,
    task_body,
    tip_covered,
    waiting_message,
)
from .ngit_verdict import VerdictPublisherFn, card_verdict
from .roles import GATEWAY, REVIEW_ACTION, Role, addressed
from .store import Store

log = logging.getLogger("hng.ngit")


# -- the sync -----------------------------------------------------------------

IssueSource = Callable[[], list[Issue]]
DetailSource = Callable[[Issue], Issue]
PrSource = Callable[[int], PrFeed]


#: `statuses(pr_ids) -> PrFeed`: the applied/closed statuses that name a known PR by `e`,
#: whether or not the event carries the repository's `a` (see `RelayPrs.statuses`).
StatusSource = Callable[[Sequence[str]], PrFeed]


#: `notify(conversation, text, key)`: post one channel message, and let the daemon answer a
#: repeated `key` with the message it already published instead of posting it twice.
Notifier = Callable[[str, str, str], None]

#: The link states the author gate itself puts a PR's card in: `asked` once the question has
#: been delivered, `held` while it is still queued. A blocked card in one of these is the
#: gate's question by construction, which is what makes a label release safe.
#:
#: `signalled` is deliberately not one of them. It is where a release leaves the row, and it
#: is also the state of a review card a worker blocked with a question of its own: nothing
#: on the row says which, and a card blocked on a person's question is never answered by a
#: label -- the rule the verdict path follows too.
GATE_HOLD_STATES = ("asked", "held")


class AppliedSource(Protocol):
    """What the sync asks the checkout: is this proposal's content already on the base?

    `applied.Checkout` is the real one -- git, and `git patch-id` -- and the tests use a
    stand-in. Two methods rather than one function because `head()` is what lets a pass
    stamp an answer: an unmoved tip on an unmoved base is not probed again. See
    `applied.py` for why the status record alone is not enough on this repository.
    """

    def head(self) -> str:
        """The base branch's tip, or "" when the checkout cannot say."""
        ...

    def probe(self, tip: str) -> Evidence:
        """Whether the proposal at `tip` is already on the base branch, and why."""
        ...


class Sync:
    """One pass over a channel's repo: issues in, PR news out.

    Every collaborator is injected, so the tests drive the whole state machine without a
    relay, a daemon or an `ngit` child process, and the real ones are thin. The one thing
    that is not injected is the queue: a notice is written down before it is sent, and the
    record only moves when the daemon says it took it.
    """

    def __init__(self, *, store: Store, board: Board, control: ControlConfig,
                 config: BridgeConfig, target: Target, issues: IssueSource,
                 detail: DetailSource, prs: PrSource | None = None,
                 statuses: StatusSource | None = None, sweep: PrSource | None = None,
                 notify: Notifier | None = None, anchor: Optional[Anchor] = None,
                 labels: Optional[Labeler] = None, state: Optional[StateSource] = None,
                 applied: Optional[AppliedSource] = None, self_npub: str = "",
                 verdicts: Optional[VerdictPublisherFn] = None,
                 resolver: Optional[ResolveFn] = None,
                 roles: Sequence[Role] = (),
                 previews: Any | None = None,
                 now: Callable[[], float] = time.time):
        self.store = store
        self.board = board
        self.control = control
        # A target may narrow the global switches (`ngit.repositories` entries): a deps repo
        # needs the bridge's linking, verdicts and mentions but not a second review card, so
        # `reviews: false` on the entry reaches the pass here rather than in one caller.
        narrowed = {name: getattr(target, name) for name in ("issues", "prs", "reviews")
                    if getattr(target, name) is not None}
        self.config = replace(config, **narrowed) if narrowed else config
        self.target = target
        #: Status events and verdicts are allowlisted by key. The config carries both; the
        #: checkout's announcement contributes its maintainers before this point.
        self.maintainers = {as_hex(who) for who in config.maintainers if str(who or "").strip()}
        self.reviewers = ({as_hex(who) for who in config.reviewers if str(who or "").strip()}
                          if config.verdicts else set())
        self.issues = issues
        self.detail = detail
        self.prs = prs
        #: The second read: statuses for the PR ids the store already links, by `#e`.
        self.statuses = statuses
        #: The trailing status sweep's source (`RelayPrs.sweep`): the same relays, two
        #: kinds. Injected and optional so a pass with no PR source, or a test, has no sweep.
        self.sweep_source = sweep
        self.notify = notify
        self.anchor = anchor or Anchor()
        self.labels = labels
        self.state = state
        #: This pass's answer to "who vouched for this PR with a `review-required` label?".
        #: A label read costs a comment REQ and a label REQ per relay, and the gate asks
        #: about the same PR from three places in one pass, so the answer is kept for the
        #: pass that asked: a label published mid-pass is the next pass's to see.
        self._vouched: dict[str, str] = {}
        # The checkout is asked only when the record is silent about a PR, and only about a
        # PR the bridge links: `applied.py` has the reason the record can be silent (an
        # `ngit pr apply` merge publishes no status of its own) and what it compares instead.
        self.applied: Optional[AppliedSource] = applied or AppliedCheckout(
            target.repo, target.default_branch or "master")
        #: This gateway's own key, hex: a mention is a `p` tag naming it, and a comment that
        #: carries it is the one thing in a repo addressed to the bot rather than the repo.
        self.self_npub = str(self_npub or "").lower()
        #: Every identity a comment can be addressed to, gateway first. Callers pass the ones
        #: config defines (`roles.roles_from_config`); a bare pass still answers for itself,
        #: which is the single-identity deployment this bridge grew up as.
        self.roles = tuple(roles) or (
            Role(name=GATEWAY, key=self.self_npub, npub=npub_of(self.self_npub),
                 profile=self.config.mention_assignee or self.config.assignee,
                 secret_file=self.config.reply_secret_file),
        ) if self.self_npub else ()
        #: The keys this instance answers for, hex. A changes-requested verdict queues work,
        #: and the queue that can push to a PR's branch is the one that opened it: an
        #: external author's PR is left to them (and to whoever else watches the repo).
        #: Empty is no filter -- a deployment with no identity to compare against acts on
        #: what it reads.
        speaks_for = owns_from(config, self.self_npub)
        self.owns = frozenset(key for key in (as_hex(candidate) for candidate in speaks_for)
                              if key)
        for candidate in speaks_for:
            if not as_hex(candidate):
                log.warning("ngit: owns: %r is not a pubkey; this instance does not speak for"
                            " it", str(candidate)[:24])
        self.verdicts = verdicts
        #: The one thing this pass may *write* about a merge it did not make: the record that
        #: resolves the issue a card came from. `None` means this deployment has no
        #: maintainer key to publish it with, and an off-box merge then leaves the issue to
        #: `hng ngit resolved` -- the record it would have written is never guessed at.
        self.resolver = resolver
        #: The PR preview lifecycle (`previews.PreviewManager`), or None when this repository
        #: declares no `ngit.previews` entry. It is optional so every pass test that has no
        #: previews keeps its existing wiring.
        self.previews = previews
        self._now = now

    # -- entry point -----------------------------------------------------

    def run(self, *, since: int | None = None, recreate: bool = False,
            dry_run: bool = False) -> Report:
        report = Report(channel=self.target.conversation, repo=str(self.target.repo),
                        board=self.target.board, assignee=self.config.assignee,
                        address=self.target.address, dry_run=dry_run)
        #: The PR roots whose notice was already waiting when this pass began. A row in
        #: this set that is still `pending` at the end has survived a whole pass: either
        #: the card it promised was never made or its notice can never be delivered. The
        #: pass is the only place that can see it; a quiet report otherwise reads as a
        #: quiet repository.
        already_pending = self._pending_roots()
        if self.config.issues:
            try:
                self._issues(report, recreate=recreate, dry_run=dry_run)
            except NgitError as exc:
                report.errors.append(f"issues: {exc}")
        feed = None
        if self.config.prs and self.prs is not None:
            if not self.maintainers:
                report.notes.append(
                    "no maintainers known: merge/close statuses and maintainer revisions"
                    " are ignored (add ngit.maintainers or announce the repository with"
                    " maintainers)")
            if not self.reviewers:
                report.notes.append(
                    "no reviewers known: verdicts are read from nobody and no card is "
                    "finished by one (add ngit.reviewers, or announce the repository with "
                    "maintainers)")
            try:
                feed = self._read_prs(report, since=since, dry_run=dry_run)
            except NgitError as exc:
                report.errors.append(f"prs: {exc}")
        # Mentions last: the roots it reads are the links the two passes above have just
        # written, so a comment on an issue first seen this pass is already attributable.
        if self.config.mentions:
            try:
                self._mentions(report, dry_run=dry_run)
            except NgitError as exc:
                report.errors.append(f"mentions: {exc}")
        # Delivery is its own step, after both directions have decided what to say: what is
        # in the queue is what gets sent, whether it was decided this pass or three passes
        # ago, and the relay being down cannot hold a queued notice back.
        self._deliver(report, dry_run=dry_run)
        # Previews last, after delivery has settled the link states a merge or close
        # earned: a new or revised trusted PR is built, a merged/closed one is torn down,
        # and an older preview is retired or expired. A build failure is recorded on the
        # card and never holds the cursor -- a revision or an operator retries it.
        self._previews_pass(report, dry_run=dry_run, feed=feed)
        if not dry_run:
            self._note_stale_pending(report, before=already_pending)
        return report

    def _pending_roots(self) -> set[str]:
        """The PR roots whose link says `pending`: a notice is queued and not yet confirmed."""
        return {str(row.get("source_id") or "")
                for row in self.store.ngit_links(self.target.key, KIND_PR)
                if str(row.get("state") or "") == "pending"}

    def _note_stale_pending(self, report: Report, *, before: set[str]) -> None:
        """Say, once and with a count, how many links were already waiting and still are.

        `pending` means a notice is queued for a root. A row that was pending when this pass
        began and is pending when it ends was not delivered by this pass either: either the
        card it promised was never made, or the notice can never be delivered. Both are a
        link nothing advances, and counting only what this tick queued hides them -- which
        is how twenty rows from a backfill looked like a healthy pass.
        """
        if not before:
            return
        rows = [row for row in self.store.ngit_links(self.target.key, KIND_PR)
                if str(row.get("state") or "") == "pending"
                and str(row.get("source_id") or "") in before]
        if not rows:
            return
        report.prs["stale_pending"] = len(rows)
        report.prs["stale_orphaned"] = sum(
            1 for row in rows
            if not self.store.ngit_notice_queued(self.target.key, str(row.get("source_id") or "")))
        oldest = min(int(row.get("updated_at") or 0) for row in rows)
        report.prs["stale_oldest_s"] = max(0, int(self._now()) - oldest)
        log.warning("ngit: %d link(s) still pending after a pass (oldest %ss)",
                    len(rows), report.prs["stale_oldest_s"])

    def audit(self, *, since: int = 0) -> AuditReport:
        """Ask the relays for every open PR root and check each against the link table.

        Read-only: no card, notice, cursor or row is written. The pass's own PR source is
        used, so the audit sees what a pass sees -- a second reader could disagree about
        which statuses count and make the audit an opinion rather than a check.
        """
        if self.prs is None:
            raise NgitError("no PR source configured: this deployment announces no PRs")
        return audit(self.store, self.prs, self.target.key, since=since,
                     channel=self.target.conversation, repo=str(self.target.repo),
                     address=self.target.address)

    def reconcile(self, *, dry_run: bool = False) -> ReconcileReport:
        """Apply the verdicts a pass can no longer see, to the cards that are parked on them.

        A verdict is read from the PR root by the label pass, which walks what the poll
        carried -- so a verdict already behind the cursor is never read again. A card parked
        before the bridge applied verdicts is therefore stranded for ever, and every later
        fix to that path is unhealable in production: the cards it was written for are
        exactly the ones the pass will never see.

        This pass asks the PR root again, for every card that is `blocked` with the bridge's
        own `Verdict:` hand-off. Nothing else is a candidate: a card blocked on a person's
        question matches no marker, so it is not listed and not moved.

        What the verdict earns is the rule the label pass already uses (`review_labels`):

        * in force and `approved` -- the card is finished, the verdict as its result; the
          merge stays the operator's;
        * in force and `changes-requested` -- the fix card its verdict asks for is queued
          (or found), and the review card stays parked on the verdict it answered;
        * readable but not in force, because the PR carries a newer tip than the one
          reviewed -- the card goes back to the review queue for the tip the PR carries,
          which is what a revision reopens it for. Finishing it on a superseded verdict, or
          re-requesting a fix the implementer already pushed, would both be wrong.

        Idempotent by construction: every outcome is a card that is `done` or `ready`, and
        neither is a candidate on the next run. A dry run decides every row and writes
        nothing -- no status, no comment, no link note.
        """
        report = ReconcileReport(channel=self.target.conversation, repo=str(self.target.repo),
                                 board=self.target.board, address=self.target.address,
                                 dry_run=dry_run)
        if self.state is None:
            report.errors.append(
                "no relay reader is configured, so a verdict cannot be read"
                " (the bridge reads verdicts only when it publishes PR labels)")
            return report
        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            pr_id = str(link.get("source_id") or "")
            if str(link.get("state") or "") in ("merged", "closed") or _detail(link).get("merge"):
                continue  # applied or closed is final: nothing to reconcile
            if is_skipped(link):
                continue  # an alias: its card is the root's, and this walk owns roots
            task_id = self._review_anchor(link)
            card = self.board.task(task_id) if task_id else None
            if card is None or str(card.get("status") or "") != BLOCKED:
                continue
            if self.board.park_marker(task_id) != VERDICT_MARK:
                continue  # a person's question, or a fix's own park: not this pass's
            candidates.append((link, card))
        if not candidates:
            report.notes.append("no card is parked on a verdict")
            return report
        pr_ids = [str(link.get("source_id") or "") for link, _ in candidates]
        try:
            reads = self.state(pr_ids)
        except Exception as exc:  # noqa: BLE001 - a reader may raise; the pass may not die
            report.errors.append(f"verdict read: {type(exc).__name__}: {exc}"[:200])
            return report
        for problem in reads.errors:
            report.errors.append(f"verdict read: {problem}"[:200])
        for link, card in candidates:
            pr_id = str(link.get("source_id") or "")
            try:
                self._reconcile_card(link, card, reads.prs.get(pr_id), report, dry_run=dry_run)
            except (BoardError, sqlite3.Error) as exc:
                report.errors.append(
                    f"card {card.get('id')} for PR {pr_id[:8]}: {exc}")
        return report

    def _reconcile_card(self, link: dict[str, Any], card: dict[str, Any],
                        read: Optional[PrRead], report: ReconcileReport, *,
                        dry_run: bool) -> None:
        """One parked card: read the verdict again, decide, and (unless a dry run) apply.

        The same anchor the label pass builds, from the same stored tip, so the two cannot
        disagree about whether a verdict covers the tip the PR carries. The card's own
        status is the state: a `Verdict:` park is the only thing this touches, and every
        transition leaves a status nothing here reads again.
        """
        pr_id = str(link.get("source_id") or "")
        task_id = str(card.get("id") or "")
        detail = _detail(link)
        verdict = read.verdict if read is not None else None
        if verdict is None:
            report.notes.append(
                f"card {task_id} (PR {pr_id[:8]}): the PR root carries no verdict; left parked")
            return
        if not verdict.readable:
            report.notes.append(
                f"card {task_id} (PR {pr_id[:8]}): the newest verdict"
                f" ({verdict.event_id or '?'}) states a verdict that cannot be read;"
                " left parked")
            return
        tip = str(detail.get("tip") or detail.get("commit") or "")
        tip_at = int(detail.get("tip_at") or 0)
        if read is not None and read.verdict is not None:
            # The manual repair reads the same root as the pass, so it keeps the same log:
            # a card healed by `reconcile` and then revised has the same history as one
            # that never needed healing.
            self._remember_verdicts(detail, read.history or (read.verdict,),
                                    tip=tip, tip_at=tip_at)
        anchor = anchor_verdict(detail, verdict, tip=tip, tip_at=tip_at)
        if anchor is None:
            report.notes.append(
                f"card {task_id} (PR {pr_id[:8]}): no verdict could be anchored; left parked")
            return
        desired = review_labels(verdict=anchor, review_card=True, tip=tip, tip_at=tip_at,
                                labelled=bool(detail.get("label") or ()))
        in_force = tuple(desired or ()) == (anchor.label,)
        short = anchor.event_id[:8] if anchor.event_id else "an unnamed event"
        where = f" at {tip[:12]}" if tip else ""
        if in_force and anchor.label == APPROVED:
            row = ReconcileRow(
                task_id=task_id, pr_id=pr_id, status=BLOCKED, verdict=anchor.label,
                verdict_event=anchor.event_id, to=DONE,
                why=f"approved by comment {short}{where}; the merge stays the operator's")
        elif in_force:
            queued = self._fix_queued(pr_id, anchor.event_id)
            if queued is not None:
                # The verdict has already been carried out: the review card stays parked on
                # it (a revision reopens it) and parking it again is not news.
                report.notes.append(
                    f"card {task_id} (PR {pr_id[:8]}): changes requested by comment {short}"
                    f" are already queued as {queued}; nothing to move")
                return
            row = ReconcileRow(
                task_id=task_id, pr_id=pr_id, status=BLOCKED, verdict=anchor.label,
                verdict_event=anchor.event_id, to="fix card",
                who=(self.config.review_fix_assignee or self.config.assignee or ""),
                why=f"changes requested by comment {short}{where};"
                    " the fix is queued as its own card and the review card waits for the"
                    " revision")
        else:
            row = ReconcileRow(
                task_id=task_id, pr_id=pr_id, status=BLOCKED, verdict=anchor.label,
                verdict_event=anchor.event_id, to=READY,
                who=str(card.get("assignee") or self.config.review_assignee or ""),
                why=f"the verdict ({anchor.label}, comment {short}) was given for an earlier"
                    f" tip and the PR now carries {tip[:12] or 'a newer tip'};"
                    " back to the review queue for the tip it carries")
        if dry_run:
            report.cards.append(row)
            return
        if in_force:
            outcome, _wrote = self._apply_verdict(pr_id, card, verdict, anchor, detail,
                                                  link=link, report=report)
            if outcome != (APPLIED_APPROVED if anchor.label == APPROVED else APPLIED_CHANGES):
                report.notes.append(
                    f"card {task_id} (PR {pr_id[:8]}): the board did not take the"
                    " transition; the next run decides from what it finds")
                return
        else:
            brief = self._review_brief(card, detail, pr_id=pr_id, tip=tip)
            if not self.board.reopen(
                    task_id, author="ngit", statuses=(BLOCKED,), body=brief,
                    comment=f"Verdict: {anchor.label} (comment {short}) was given for an"
                            f" earlier tip. The PR now carries {tip[:12] or 'a newer tip'},"
                            " so this card is back in the review queue for the tip it carries."):
                report.notes.append(
                    f"card {task_id} (PR {pr_id[:8]}): the card did not move;"
                    " the next run decides from what it finds")
                return
        # The anchor is what says which verdict the card answered -- the same record the
        # label pass keeps, written here so a later pass cannot re-read this one as pending.
        detail["tip"], detail["tip_at"] = tip, tip_at
        detail.update(anchor_detail(anchor))
        self._save_detail(link, detail, task_id=task_id)
        report.cards.append(row)
        log.info("ngit: reconciled %s for PR %s: %s -> %s", task_id, pr_id[:8],
                 row.status, row.to)

    # -- issues ----------------------------------------------------------

    def _issues(self, report: Report, *, recreate: bool, dry_run: bool) -> None:
        budget = max(1, int(self.config.max_new or 1))
        refs = self.issues()
        # One label read for every issue that has a card, before the loop: the word the
        # bridge carries on an issue is derived from the card row, and a card changes on the
        # board while the issue itself carries no news. None means the read failed or labels
        # are off, and the labels are left as they are for this pass.
        card_labels = self._issue_labels_for(refs, report)
        for ref in refs:
            report.issues["seen"] += 1
            if not ref.hex:
                report.errors.append(f"issue {ref.id}: not an event id, skipped")
                continue
            try:
                outcome = self._one_issue(
                    ref, report, recreate=recreate, dry_run=dry_run,
                    allow_create=budget > 0,
                    labels=None if card_labels is None else card_labels.get(ref.hex, ()))
            except (NgitError, BoardError) as exc:
                # One issue the bridge cannot read or write must not cost the rest of the
                # poll: the error is reported and the next issue is attempted.
                report.errors.append(f"issue {ref.id}: {exc}")
                continue
            if outcome in ("created", "would_create"):
                budget -= 1

    def _issue_labels_for(self, refs: Sequence[Issue], report: Report
                          ) -> Optional[dict[str, tuple[Label, ...]]]:
        """One relay read of the labels the issues with cards carry, for the whole pass.

        Only links with a task id are read: an issue no card exists for has nothing the
        bridge could have labelled, and the ready gate does its own read when it asks about
        `ready`. None is a failed read -- the caller leaves every issue label as it is.
        """
        if not self.config.labels or self.state is None:
            return None
        ids: list[str] = []
        for ref in refs:
            if not ref.hex:
                continue
            link = self.store.ngit_link(self.target.key, KIND_ISSUE, ref.hex)
            if link is not None and link.get("task_id"):
                ids.append(ref.hex)
        if not ids:
            return {}
        try:
            reader = getattr(self.state, "issue_labels", None)
            if callable(reader):
                return {hex_: tuple(found) for hex_, found in dict(reader(ids)).items()}
            read = self.state(ids)  # a reader that only answers verdicts: its `#t` labels
            for problem in read.errors:
                report.errors.append(f"issue labels: {problem}"[:200])
            return {hex_: read.prs.get(hex_, PrRead()).labels for hex_ in ids}
        except Exception as exc:  # noqa: BLE001 - a read failure is a report line
            report.issues["label_errors"] += 1
            report.errors.append(f"issue labels: {type(exc).__name__}: {exc}"[:200])
            return None

    def _one_issue(self, ref: Issue, report: Report, *, recreate: bool,
                   dry_run: bool, allow_create: bool = True,
                   labels: Optional[Sequence[Label]] = None) -> str:
        key = self.target.key
        link = self.store.ngit_link(key, KIND_ISSUE, ref.hex)
        task = self.board.task(link["task_id"]) if link and link.get("task_id") else None
        recreated = False
        # A waiting link is a decision, not a lost task: the issue was seen and no trusted
        # `ready` label was on it. It must fall through to the label check, not to the
        # deleted-by-hand branch.
        waiting = bool(link is not None and task is None and link.get("state") == "waiting")
        # A resolution with no card is final: there is no work to queue and the channel was
        # told when it landed. It must not read as a task a person deleted, and must not
        # fall through and be re-created as new work.
        resolved = bool(link is not None and task is None and link.get("state") == "resolved")

        if resolved:
            report.issues["existing"] += 1
            self._issue_state_label(ref.hex, link, None, labels, report, dry_run=dry_run)
            return "resolved"

        if link is not None and task is None and not waiting:
            if not recreate:
                if link["state"] != "deleted":
                    self.store.ngit_link_state(key, KIND_ISSUE, ref.hex, "deleted")
                report.issues["deleted"] += 1
                self._issue_state_label(ref.hex, link, None, labels, report, dry_run=dry_run)
                return "deleted"
            # --recreate: the operator asked for the task back, so fall through as new
            link, task = None, None
            recreated = True

        if link is not None and task is not None:
            report.issues["existing"] += 1
            if link["state"] == "held" and not dry_run:
                # The question never reached the channel (no daemon, a refused send).
                # Ask now, before comments, so the channel order reads sensibly.
                self._ask(ref, task["id"], report, dry_run=dry_run)
            self._comments(ref, task["id"], report, dry_run=dry_run)
            self._issue_state_label(ref.hex, link, task, labels, report, dry_run=dry_run)
            return "existing"

        issue = self.detail(ref)
        trusted = self.control.is_trusted(issue.author, TRUSTED_PLANE)
        # -- the ready gate -------------------------------------------------
        # A card is created when a trusted npub has labelled the issue `ready`, not when the
        # issue's own author is trusted. The label is the authorisation even for a trusted
        # author's issue: filing is not asking for work, and "add it to the board" is a thing
        # a person says once, in the repo, where the contributor can see it.
        if self.config.ready_label:
            if not self._ready(issue, report, dry_run=dry_run):
                if waiting:
                    report.issues["existing"] += 1
                    return "waiting"
                if not allow_create:
                    report.issues["deferred"] += 1
                    return "deferred"
                if dry_run:
                    report.issues["would_wait"] += 1
                    return "would_wait"
                # The link, not a task: this row is how the next pass remembers the issue has
                # been seen and is waiting, so the channel is told once and not every ten
                # minutes. Its comments are copied when (if) the card is created.
                self.store.ngit_link_save(
                    key, KIND_ISSUE, issue.hex, board=self.target.board, state="waiting",
                    detail={"nevent": issue.id, "subject": issue.subject,
                            "author": issue.author})
                self._enqueue(KIND_ISSUE, issue.hex, "waiting",
                              waiting_message(issue, self.config.ready_label))
                report.issues["waiting"] += 1
                return "waiting"
            trusted = True
        status = "ready" if trusted else "blocked"
        if not allow_create:
            # A backlog is spread over polls rather than filling the board and the channel
            # in one pass. Nothing is forgotten: the next sync sees it again.
            report.issues["deferred"] += 1
            return "deferred"
        if dry_run:
            report.issues["would_create"] += 1
            return "would_create"
        if recreated:
            # The task is new, so the comments have to be copied again: the old rows point
            # at a task that no longer exists. Its notice too -- the new message names the
            # new task id, and the old one must not be taken for a duplicate of it.
            self.store.ngit_forget_comments(key, issue.hex)
            self.store.ngit_notice_forget(key, issue.hex)
        task_id = self.board.create(
            title=issue.subject, body=task_body(issue, self.target),
            assignee=self.config.assignee, status=status,
            idempotency_key=f"ngit:issue:{issue.hex}", anchor=self.anchor,
            priority=self.config.priority)
        self.store.ngit_link_save(
            key, KIND_ISSUE, issue.hex, task_id=task_id,
            board=self.target.board, state="ready" if trusted else "held",
            detail={"nevent": issue.id, "subject": issue.subject,
                    "author": issue.author})
        self._issue_state_label(
            issue.hex, self.store.ngit_link(key, KIND_ISSUE, issue.hex),
            {"id": task_id, "status": status}, labels, report, dry_run=dry_run)
        report.issues["created"] += 1
        report.issues["ready" if trusted else "held"] += 1
        self._comments(issue, task_id, report, dry_run=dry_run)
        if trusted:
            if dry_run:
                report.issues["would_post"] += 1
            else:
                self._enqueue(KIND_ISSUE, issue.hex, "issue",
                              notice_message(issue, task_id))
        else:
            self._ask(issue, task_id, report, dry_run=dry_run)
        return "created"

    def _ready(self, issue: Issue, report: Report, *, dry_run: bool) -> bool:
        """Whether a trusted npub has labelled this issue with `ngit.ready_label`.

        The label is read from the repo's relays, not from `ngit issue view`: the CLI shows a
        label's value and not who wrote it, and "who" is the whole question. A relay that
        could not be read is a `no` with an error line -- queueing on a read that did not
        happen would be the one failure this gate cannot recover from.
        """
        if self.state is None:
            report.errors.append(
                "ready label: no relays to read labels from (ngit.relays or relays.read)")
            return False
        try:
            reader = getattr(self.state, "issue_labels", None)
            if callable(reader):
                labels = reader([issue.hex]).get(issue.hex, ())
            else:  # a reader that only answers verdicts: use the `#t` labels it does carry
                read = self.state([issue.hex])
                for error in read.errors:
                    report.errors.append(f"issue {issue.id[:12]}: {error}")
                labels = read.prs.get(issue.hex, PrRead()).labels
        except Exception as exc:  # noqa: BLE001 - a read failure is a report line
            report.errors.append(f"issue {issue.id[:12]}: labels unreadable ({exc})"[:200])
            return False
        wanted = self.config.ready_label
        for carried in labels:
            if carried.value != wanted:
                continue
            if self.control.is_trusted(carried.author, TRUSTED_PLANE):
                return True
        # NIP-34's own label shape: `t` tags on the issue event, written by whoever filed
        # the issue. A client that creates the issue with its label (`ngit issue create
        # --label ready`) publishes no kind-1985 event at all; the label's author is the
        # issue's pubkey, so the gate trusts it exactly as it trusts a 1985 label.
        own = getattr(self.state, "issue_own_labels", None)
        if callable(own):
            try:
                tag_labels = own([issue.hex]).get(issue.hex, ())
            except Exception as exc:  # noqa: BLE001 - a read failure is a report line
                report.errors.append(f"issue {issue.id[:12]}: labels unreadable ({exc})"[:200])
                return False
            for carried in tag_labels:
                if carried.value != wanted:
                    continue
                if self.control.is_trusted(carried.author, TRUSTED_PLANE):
                    return True
        return False

    def _ask(self, issue: Issue, task_id: str, report: Report, *, dry_run: bool) -> bool:
        """Queue the question and leave the link `held` until the daemon takes it.

        `held` is the honest state while the question is unsent: the task is blocked either
        way, and the next pass asks again. The link only becomes `asked` in `_deliver`, so a
        question the channel never saw is never recorded as asked. The notice carries an
        idempotency key, so asking twice cannot put two questions in the channel.
        """
        if dry_run:
            report.issues["would_post"] += 1
            return False
        self._enqueue(KIND_ISSUE, issue.hex, "question",
                      question_message(issue, task_id, self.target, self.config.assignee))
        self.store.ngit_link_state(self.target.key, KIND_ISSUE, issue.hex, "held")
        return True

    def _comments(self, ref: Issue, task_id: str, report: Report, *, dry_run: bool) -> None:
        key = self.target.key
        if not ref.comments and ref.comment_count <= self.store.ngit_comment_count(
                key, ref.hex):
            return
        issue = ref if (ref.comments or ref.body) else self.detail(ref)
        issue_author = as_hex(issue.author)
        for comment in sorted(issue.comments, key=lambda c: (c.created_at, c.hex or c.id)):
            if not comment.hex or self.store.ngit_comment_seen(key, ref.hex, comment.hex):
                continue
            author = as_hex(comment.author)
            # A comment is copied onto the card as instruction-bearing text, so it comes
            # from a trusted npub or from the issue's own author -- the two people the
            # issue's authorisation actually covers. Anyone else's words stay on the relay.
            if not author or (author != issue_author
                              and not self.control.is_trusted(comment.author, TRUSTED_PLANE)):
                report.issues["comments_skipped"] += 1
                if not dry_run:
                    self.store.ngit_note_comment(key, ref.hex, comment.hex, task_id)
                continue
            if dry_run:
                report.issues["comments"] += 1
                continue
            try:
                self.board.comment(task_id, comment.author, comment.body)
            except BoardError as exc:
                report.errors.append(f"comment {comment.id} on {task_id}: {exc}")
                continue
            self.store.ngit_note_comment(key, ref.hex, comment.hex, task_id)
            report.issues["comments"] += 1

    def _claim_live(self, card: Mapping[str, Any]) -> bool:
        """Whether a card's claim lease is still live.

        A row that records no expiry (older boards, fixtures) is taken at its word; a lease
        in the past claims nothing, which is what lets a crashed worker's `in-progress` or
        `reviewing` label be dropped on the next pass instead of waiting for a reclaim.
        """
        expires = card.get("claim_expires")
        if expires in (None, ""):
            return True
        try:
            return float(expires) > float(self._now())
        except (TypeError, ValueError):
            return True

    def _issue_state_label(self, issue_id: str, link: Optional[dict[str, Any]],
                           task: Optional[Mapping[str, Any]],
                           labels: Optional[Sequence[Label]], report: Report,
                           *, dry_run: bool) -> None:
        """Publish the bridge's word for an issue's card, or retire the one it replaced.

        Derived from the card row on every pass: `in-progress` while a claimed card is
        running and its lease is live, `blocked` while it waits on a person, nothing while
        it is queued, finished, gone or has no live claim. Never a gate -- the card is the
        state and the label is its public face, so a reader who never opens the board can
        see what is happening. `labels` is this pass's batched read for the issue; None
        means the read failed or the deployment publishes nothing, and the label is left
        as it is.
        """
        if labels is None or link is None or self.state is None:
            return
        if not self.config.labels or not self.self_npub:
            return
        desired: tuple[str, ...] = ()
        if task is not None:
            desired = issue_word(str(task.get("status") or ""),
                                 claim_live=self._claim_live(task))
        detail = _detail(link)
        row_events = [str(event) for event in (detail.get("label_events") or ()) if event]
        keep, superseded = reconcile_labels(labels, desired, row_events,
                                            author=self.self_npub)
        add = desired if desired and keep is None else ()
        retract = [label.event_id for label in superseded]
        if not add and not retract:
            return
        if dry_run:
            report.notes.append(
                f"issue {issue_id[:8]}: would label {', '.join(desired) or 'none'}"
                f" ({len(retract)} to retract)")
            return
        labeler = self._labeler()
        if labeler is None:
            return
        try:
            result = labeler(issue_id, self.target.address, add, retract)
        except Exception as exc:  # noqa: BLE001 - a publisher may raise; the pass may not die
            report.issues["label_errors"] += 1
            report.errors.append(f"issue label {issue_id[:8]}: {type(exc).__name__}: {exc}"[:200])
            return
        if not result.ok:
            report.issues["label_errors"] += 1
            report.errors.append(
                f"issue label {issue_id[:8]} ({', '.join(desired) or 'none'}):"
                f" {result.error}"[:200])
            detail["label_pending"] = list(desired)
            self._save_issue_detail(link, detail)
            return
        detail["label"] = list(desired)
        detail["label_events"] = list(result.events) if add else (
            [keep.event_id] if keep is not None else [])
        detail.pop("label_pending", None)
        self._save_issue_detail(link, detail)
        if add:
            report.issues["labels"] += 1
            log.info("ngit: issue %s labelled %s", issue_id[:8], ", ".join(desired))
            report.notes.append(f"issue label {issue_id[:8]}: {', '.join(desired)}")
        elif desired:
            report.notes.append(
                f"issue label {issue_id[:8]}: {', '.join(desired)};"
                f" retracted {len(retract)} other live label event(s)")
        else:
            report.notes.append(
                f"issue label {issue_id[:8]}: removed {len(retract)} of the bridge's own"
                " label(s)")
        if not result.retracted:
            report.notes.append(
                f"issue label {issue_id[:8]}: the superseded label could not be retracted"
                f" ({result.error}); a reader may see both")

    def _save_issue_detail(self, link: dict[str, Any], detail: dict[str, Any]) -> None:
        """Write an issue link's note, keeping its state and task as they are."""
        self.store.ngit_link_save(
            self.target.key, KIND_ISSUE, str(link.get("source_id") or ""),
            state=str(link.get("state") or "ready"),
            task_id=str(link.get("task_id") or "") or None,
            board=self.target.board, detail=detail)

    def _resolve_off_box_merges(self, merges: Sequence[Merge], report: Report, *,
                                dry_run: bool) -> list[Merge]:
        """Publish the issue record for a merge nobody on this box made, and hand it on.

        A maintainer can merge from anywhere -- GitWorkshop's merge button is the case this
        exists for -- and that tool publishes the proposal's applied status and nothing about
        the issue the work answered: the issue->card link is this store's, and it had no board
        to consult. The status still names the commit, and every mergeable commit carries
        `Card: t_xxxxxxxx`, so the record `scripts/merge_pr.sh` would have written is
        recoverable rather than guessed at.

        What this will not do is the point of it:

        * it runs only on a status `_authorised_feed` kept, so a stranger's is still ignored;
        * only for a PR root this board links (the pass narrates what it watched);
        * never without a commit the status names, and never when the checkout cannot read
          that commit -- the error says what was tried, and the next pass can heal it;
        * never twice: a record already on the issue (this pass's feed, the link's own state,
          or the relay read the publisher makes) is adopted instead of published again, so
          `merge_pr.sh`'s record and this one converge on one event.

        The rows it returns are the resolutions it published, as `Merge` objects rooted at the
        issue, so `_resolve_issues` moves the links, posts the one channel line and finishes a
        card that is still open in this same pass instead of the next one.
        """
        if self.resolver is None:
            for merge in merges:
                if merge.commit and self.store.ngit_link(self.target.key, KIND_PR, merge.pr_id):
                    report.notes.append(
                        "a merge status names a commit this board could resolve an issue from,"
                        " but no maintainer key is configured to publish the record with:"
                        " run `hng ngit resolved --card <card> --commit <sha>`")
                    break
            return []
        out: list[Merge] = []
        seen: set[str] = set()
        already = {merge.pr_id for merge in merges}
        for merge in sorted(merges, key=lambda item: (item.created_at, item.pr_id)):
            pr_id = str(merge.pr_id or "")
            if not pr_id or self.store.ngit_link(self.target.key, KIND_PR, pr_id) is None:
                continue
            if not merge.commit:
                # A status that names no commit is not evidence (the pass's own rule for the
                # PR's card), so there is nothing to read a card from. Silence here matches
                # the rest of the pass: the card's refusal is where an operator learns why.
                continue
            landed = ngit_resolve.read(self.target.repo, commit=merge.commit,
                                       listed=merge.commits)
            for note in landed.notes:
                report.notes.append(f"PR {pr_id[:8]}: {note}")
            if not landed.ok:
                report.errors.append(f"resolved record for PR {pr_id[:8]}: {landed.error}")
                continue
            for card in landed.cards:
                link = self.store.ngit_link_for_task(card, kind=KIND_ISSUE)
                if link is None or str(link.get("repo") or "") != self.target.key:
                    continue        # a card with no issue link here: the ordinary no-op
                issue_id = event_hex(str(link.get("source_id") or ""))
                if not issue_id or issue_id in seen:
                    continue
                if str(link.get("state") or "") == "resolved":
                    continue        # the link is final; nothing to publish
                if issue_id in already:
                    continue        # this pass already has a record for it; the walk applies it
                seen.add(issue_id)
                detail = _detail(link)
                authors = [key for key in (as_hex(str(detail.get("author") or "")),
                                           as_hex(self.self_npub)) if key]
                if dry_run:
                    report.issues["would_publish"] += 1
                    out.append(Merge(pr_id=issue_id, commit=merge.commit,
                                     created_at=merge.created_at))
                    continue
                answer = self.resolver(issue_id, commit=merge.commit, pr_id=pr_id,
                                       authors=authors,
                                       issue_author=as_hex(str(detail.get("author") or "")))
                if answer.error or not answer.ok:
                    report.errors.append(
                        f"resolved record for issue {issue_id[:8]} (card {card}):"
                        f" {answer.line()}")
                    continue
                if answer.existing:
                    report.notes.append(f"issue {issue_id[:8]}: {answer.line()}")
                else:
                    report.issues["published"] += 1
                if answer.note:
                    # The record landed and the sentence beside it did not: one line, and the
                    # next pass (or a retry of the merge route) publishes the comment alone.
                    report.notes.append(f"issue {issue_id[:8]}: {answer.note}")
                out.append(Merge(pr_id=issue_id, commit=merge.commit,
                                 created_at=merge.created_at, event_id=answer.event_id,
                                 author=as_hex(self.self_npub)))
        return out

    def _resolve_issues(self, merges: Sequence[Merge], report: Report, *,
                        dry_run: bool) -> None:
        """Finish the work of an issue a maintainer resolved with a kind-1631.

        The record that resolves an issue is the same status a merge publishes, naming the
        issue root instead of a PR. `_authorised_feed` has already checked its author; this
        asks whether the root is an issue this board links, and if so the link moves to
        `resolved`, the channel is told once, and a card that is still open is completed by
        the merge. A root the board does not link is ignored, exactly as for a PR: the pass
        narrates what it watched, not the repository's whole history.
        """
        for merge in sorted(merges, key=lambda item: (item.created_at, item.pr_id)):
            link = self.store.ngit_link(self.target.key, KIND_ISSUE, merge.pr_id)
            if link is None or str(link.get("state") or "") == "resolved":
                continue
            if dry_run:
                report.issues["would_resolve"] += 1
                continue
            note = _detail(link)
            issue = Issue(id=str(note.get("nevent") or merge.pr_id), hex=merge.pr_id,
                          author=str(note.get("author") or ""),
                          subject=str(note.get("subject") or ""))
            # The notice first and the state second: a pass cut off between them leaves
            # the link unresolved, and the next pass queues the same notice row again --
            # `ngit_notice_put` refuses a second copy, so there is still exactly one.
            self._enqueue(KIND_ISSUE, merge.pr_id, "resolved", resolved_message(issue, merge))
            note["resolved"] = merge.commit
            if merge.event_id:
                note["resolved_event"] = merge.event_id
            self.store.ngit_link_save(self.target.key, KIND_ISSUE, merge.pr_id,
                                      state="resolved", detail=note)
            report.issues["resolved"] += 1
            task_id = str(link.get("task_id") or "")
            task = self.board.task(task_id) if task_id else None
            if task is None or str(task.get("status") or "") in (DONE, "archived"):
                continue
            how = applied_how(merge)
            what = f'issue "{issue.subject}"' if issue.subject else f"issue {merge.pr_id}"
            try:
                # A work card is not normally guarded; the release covers the card that is
                # also a PR's, where a merge record is the proof the guard waits for.
                self.board.release_guard(task_id, merge_commit=merge.commit)
                if self.board.complete(
                    task_id, author="ngit",
                    comment=f"{what} is resolved by the merge ({how})."
                            + (f" {issue.id}" if issue.id else ""),
                    result=f"Issue {merge.pr_id} is resolved: the work is on master ({how}).",
                ):
                    log.info("ngit: completed %s for resolved issue %s", task_id,
                             merge.pr_id[:8])
            except (BoardError, sqlite3.Error) as exc:
                report.errors.append(
                    f"issue card {task_id} for resolved issue {merge.pr_id[:8]}: {exc}")

    # -- mentions --------------------------------------------------------

    def _mentions(self, report: Report, *, dry_run: bool) -> None:
        """Route a comment that names one of this installation's roles.

        A request is a NIP-27 `p` tag naming a role's key on a kind-1111 comment whose root
        is an issue or PR the bridge has linked. The read is by the role keys
        (`RelayLabels.comments_to`), not by the linked roots: the addressing is the
        instruction, so no root falls outside it however many links the repository holds —
        and a comment that names no role in a `p` tag is not addressed to one, whatever it
        says in the words, because no filter can find it without walking every thread. The
        gate is the control pane's trusted npubs, on every plane: a stranger can already
        file an issue, and naming a bot must not be a second way to spend a worker turn. The
        answer is the role's -- the gateway replies, the review role re-queues the PR's
        review, a role with no profile says what to run -- and it is remembered either way,
        refusals included, so the decision is made once and a re-poll cannot re-litigate it.
        """
        key = self.target.key
        info: dict[str, tuple[str, dict[str, Any]]] = {}
        for row in self.store.ngit_links(key, KIND_ISSUE):
            info[str(row["source_id"])] = ("issue", _detail(row))
        for row in self.store.ngit_links(key, KIND_PR):
            info[str(row["source_id"])] = ("PR", _detail(row))
        keys = [role.key for role in self.roles if role.key]
        if not info or not keys:
            return
        if self.state is None:
            report.notes.append("mentions: no relays to read comments from")
            return
        read_comments = getattr(self.state, "comments_to", None)
        if not callable(read_comments):
            report.notes.append("mentions: this reader cannot supply raw comments")
            return
        try:
            grouped, _relays = read_comments(keys)
        except Exception as exc:  # noqa: BLE001 - a read failure is a report line
            report.errors.append(f"mentions: {type(exc).__name__}: {exc}"[:200])
            return
        budget = max(1, int(self.config.max_new or 1))
        for root, events in grouped.items():
            if root not in info:
                continue                # a comment on a thread this repository does not link
            kind, note = info[root]
            for event in sorted(events, key=lambda e: (int(e.get("created_at") or 0),
                                                       str(e.get("id") or ""))):
                comment_id = str(event.get("id") or "")
                role = addressed(event, self.roles) if comment_id else None
                if role is None:
                    continue
                report.mentions["seen"] += 1
                author = npub_of(str(event.get("pubkey") or ""))
                if not author or author == role.npub:
                    continue                    # a role's own comment is not a request
                if self.store.ngit_mention(key, comment_id) is not None:
                    report.mentions["existing"] += 1
                    continue
                if not self.control.is_trusted(author, TRUSTED_PLANE):
                    if not dry_run:
                        self.store.ngit_mention_save(key, comment_id,
                                                     detail={"author": author, "root": root,
                                                             "role": role.name,
                                                             "why": "untrusted author"})
                    report.mentions["ignored"] += 1
                    continue
                if budget <= 0:
                    report.mentions["deferred"] += 1
                    continue
                action = REVIEW_ACTION if (role.action == REVIEW_ACTION
                                           and kind == "PR") else ""
                if dry_run:
                    if action:
                        report.mentions["would_request"] += 1
                    else:
                        report.mentions["would_create"] += 1
                    continue
                if action:
                    why = self._review_requested(role=role, root=root, note=note,
                                                 comment=event, author=author,
                                                 report=report)
                    self.store.ngit_mention_save(key, comment_id,
                                                 detail={"author": author, "root": root,
                                                         "role": role.name,
                                                         "action": action, "why": why})
                    budget -= 1
                    continue
                task_id = self.board.create(
                    title=mention_title(kind, str(note.get("subject") or ""), author,
                                        role=role),
                    body=mention_body(kind=kind, root=root,
                                      root_nevent=str(note.get("nevent") or root),
                                      comment=event, target=self.target,
                                      secret_file=role.secret_file
                                      or self.config.reply_secret_file,
                                      role=role),
                    assignee=(role.profile or self.config.mention_assignee
                              or self.config.assignee),
                    status="ready", idempotency_key=f"ngit:mention:{comment_id}",
                    anchor=self.anchor, priority=self.config.priority)
                self.store.ngit_mention_save(key, comment_id, task_id=task_id,
                                             detail={"author": author, "root": root,
                                                     "role": role.name, "kind": kind})
                budget -= 1
                report.mentions["created"] += 1

    def _review_requested(self, *, role: Role, root: str, note: Mapping[str, Any],
                          comment: Mapping[str, Any], author: str,
                          report: Report) -> str:
        """Put a PR's review back in the queue for a person's request; "" when it is queued.

        The review role's answer is not a message, it is the review: a request that names it
        on a PR makes the same transition a revision makes, to the tip the PR carries now. A
        request that is older than the card's own completion is already answered -- the
        review it asked for happened -- and re-queuing it would review a tip nobody asked
        about, in a thread that has moved on. The return value is the reason it did nothing,
        written to the store so the decision is made once.
        """
        link = self.store.ngit_link(self.target.key, KIND_PR, root)
        if link is None:
            return "no review card is linked to this PR"
        detail = _detail(link)
        if str(link.get("state") or "") in ("merged", "closed") or detail.get("merge"):
            return "the PR is applied or closed"
        task_id = self._review_anchor(link)
        task = self.board.task(task_id) if task_id else None
        if task is None:
            return "the PR has no review card"
        status = str(task.get("status") or "")
        if status in (READY, "running"):
            return "the review is already queued"
        if (status == DONE
                and int(task.get("completed_at") or 0) >= int(comment.get("created_at") or 0)):
            return "the card was finished after this request"
        if status == BLOCKED and not self.board.parked_by_bridge(task_id):
            return "the card waits on a person's question"
        tip = str(detail.get("tip") or detail.get("commit") or "")
        brief = self._review_brief(task, detail, pr_id=root, tip=tip)
        comment_id = str(comment.get("id") or "")
        text = (f"Re-review requested by {author} in comment {comment_id[:12]}"
                + (f", for the tip the PR carries ({tip[:12]})." if tip
                   else ", for the tip the PR carries.")
                + "\n\nThe request names the review role, so the review is back in the queue"
                  " for that tip.")
        if not self.board.reopen(task_id, author="ngit", comment=text,
                                 statuses=(REVIEW, DONE, BLOCKED), body=brief):
            return "the card moved while the request was read"
        report.mentions["requested"] += 1
        log.info("ngit: re-review of %s queued by %s in %s", task_id, author, comment_id[:12])
        return ""

    # -- pull requests ---------------------------------------------------

    def _pr_author_trusted(self, author: str) -> bool:
        """Whether this PR's author may have a review card without a human's yes.

        Two keys qualify: one the control pane trusts, and one the repository itself lists
        as a maintainer. The second is not a widening for its own sake -- a maintainer can
        merge the repository, and the ordinary worker PR is authored by the bot that holds
        that membership -- while a stranger who merely tags the repository is neither.
        """
        who = as_hex(author)
        if not who:
            return False
        return who in self.maintainers or self.control.is_trusted(author, TRUSTED_PLANE)

    def _review_authorised(self, pr_id: str, report: Report) -> str:
        """The trusted key whose `review-required` label vouches for this PR, or "".

        The PR-side twin of the issue gate's `ready` label: a maintainer who cannot answer
        a held card at a terminal vouches on the relay instead, with a key the author gate
        itself already admits -- the repository's maintainers, and the control pane's
        trusted set. `ngit pr label <id> review-required` is the write side, and it lands
        in the `#t` namespace the PR read folds, so no second reader exists.

        Presence is the authorisation. A label is append-only and a vouch is not a verdict:
        withdrawing one is `hng ngit answer --no` or closing the PR, never a newer label.
        """
        return self._vouches([pr_id], report).get(pr_id, "")

    def _vouches(self, pr_ids: Sequence[str], report: Report) -> dict[str, str]:
        """Who vouched for each PR, in one relay read for the whole pass.

        A vouch is a label the PR carries, so reading it is the same read the label walk
        makes: one comment REQ and one label REQ per relay. Asking per PR -- as the first
        cut of this gate did -- spent that read again for every untrusted PR the pass
        looked at, three times over (`_regate_ready_prs`, `_release_labelled_holds`, the
        poll's own loop). The pass's cache is what makes it one read, and a call with no
        ids costs nothing.

        The read follows the `_ready` rule: a relay that could not be read is a refusal
        with an error line, because queueing a review on a read that did not happen is the
        one failure this gate cannot recover from.
        """
        todo = [pr_id for pr_id in dict.fromkeys(str(pr_id or "") for pr_id in pr_ids)
                if pr_id and pr_id not in self._vouched]
        if todo:
            if self.state is None:
                report.errors.append(
                    "review-required label: no relays to read labels from (ngit.relays or"
                    " relays.read)")
                self._vouched.update({pr_id: "" for pr_id in todo})
            else:
                reads = self._read_labels(todo, report)
                for pr_id in todo:
                    self._vouched[pr_id] = self._vouch_in(reads.prs.get(pr_id))
        return {str(pr_id): self._vouched.get(str(pr_id), "") for pr_id in pr_ids}

    def _vouch_in(self, read: Optional[PrRead]) -> str:
        """The trusted key that vouched among one PR's labels, or "".

        The label's own author is judged, never the PR's: a stranger vouching for a
        stranger's proposal vouches nothing. The bridge's own key is not a person either --
        it publishes `review-required` on every PR it has a card for, and this deployment's
        maintainer list names the gateway's npub, so counting its word would let the gate
        authorise itself on every PR it has ever labelled.
        """
        mine = as_hex(self.self_npub)
        for label in (read or PrRead()).labels:
            if label.value != REVIEW_REQUIRED:
                continue
            author = as_hex(label.author)
            if mine and author == mine:
                continue
            if self._pr_author_trusted(label.author):
                return author or ""
        return ""

    def _read_prs(self, report: Report, *, since: int | None, dry_run: bool) -> PrFeed:
        """Decide what the channel should hear about, and queue it.

        Deciding and sending are separate on purpose: a poll's job is to get the news into
        the queue, and the queue survives the poll. That is what lets the cursor move past
        events whose notice has not gone out yet -- the notice is not lost, it is waiting.
        """
        if self.prs is None:
            raise NgitError("no PR source configured")
        start = self._since(since)
        feed = self.prs(start)
        # A status that names the PR by `e` and carries no repository `a` -- what
        # `ngit pr close` publishes -- cannot pass the `#a` filter above. Read the open
        # PRs' statuses by id and fold them in: attribution is by id already, so a status
        # for a PR this board does not link changes nothing.
        feed = self._with_statuses(feed, report)
        # What the incremental poll itself carried. Only these events may move the `prs`
        # cursor: the sweep's are older by construction, and stepping the cursor over an
        # event the poll never read is the very defect the sweep exists to heal.
        polled_merges = {merge.pr_id for merge in feed.merges}
        polled_closed = {stopped.pr_id for stopped in feed.closed}
        swept = self._sweep(report, dry_run=dry_run)
        if swept is not None:
            feed = with_statuses(feed, swept)
        # Then the trust rule, on everything the pass is about to act on: an applied status
        # is a maintainer's, a close a maintainer's or the PR author's, a revision the
        # author's or -- with `maintainer_revisions` on, the default -- any maintainer's.
        # A relay is not a trust boundary, so this is checked here as well as in the filter.
        # Refused events are returned as timestamps: they are dealt with, as refusals, so
        # the cursor may move past them.
        feed, refused = self._authorised_feed(feed, report)
        # An issue's resolution is the same read as a PR's applied record: a maintainer's
        # kind-1631 naming the issue root. It finishes the work card and tells the channel
        # once; a root this board does not link is ignored, exactly as for a PR. A merge made
        # off-box published only the PR's half, so the issue's record is written here first
        # and the same walk applies it.
        published = self._resolve_off_box_merges(feed.merges, report, dry_run=dry_run)
        self._resolve_issues([*feed.merges, *published], report, dry_run=dry_run)
        merges = feed.merges
        applied = {merge.pr_id: merge for merge in merges}
        closed = {stopped.pr_id: stopped for stopped in feed.closed}
        # The record first: a PR a kind-1631 names is applied and nothing else is asked. For
        # the rest the checkout is asked whether the proposal's content is already on the
        # base branch, because `ngit pr apply` replays its patches as new commits: the tip a
        # status would have named is never an ancestor, and on this repository the status is
        # often never published at all. A PR found this way joins `merges`, so the notice,
        # the card completion and the guard release take the same path a recorded merge does.
        found, open_why = self._applied_by_content(applied, feed.prs, report, dry_run=dry_run)
        if found:
            merges = [*merges, *found]
            applied.update({merge.pr_id: merge for merge in found})
        # A re-push that a client published as a second proposal is the same work, not a
        # second PR: fold it onto the root the bridge already has, as a revision. The feed
        # the rest of the pass sees then has one entry per PR root, which is what makes
        # "one card per PR" enforceable at all. `carried` is what the poll itself read: the
        # fold needs the folded proposals' own subject and branch when it records why they
        # have no card.
        carried = feed.prs
        prs, repeats = fold_repeats(self.store.ngit_links(self.target.key, KIND_PR),
                                    carried, applied,
                                    {stopped.pr_id for stopped in feed.closed})
        feed = PrFeed(prs=prs, merges=merges,
                      revisions=newest_revisions([*feed.revisions, *repeats]),
                      closed=feed.closed)
        budget = max(1, int(self.config.max_prs or 1))
        if not dry_run:
            self._regate_ready_prs(report)
            self._release_labelled_holds(report)
            self._requeue_stranded(report)
            self._release_folds_off_closed_roots(report, applied=applied, closed=closed)
        # The gate's vouches, in one read: a PR whose author is not trusted is authorised
        # by a trusted key's `review-required` label, and the poll asks about every such
        # PR in it. Nothing is read while reviews are off -- a vouch authorises a review
        # this deployment does not make, so the read could only cost relay budget.
        vouches = self._vouches(
            [pr.id for pr in feed.prs
             if not self._pr_author_trusted(pr.author)
             and pr.id not in applied and pr.id not in closed], report,
        ) if self.config.reviews else {}
        report.prs["seen"] += len(feed.prs) + len(repeats)
        #: Events this poll dealt with (reported, queued, or deliberately passed over), and
        #: ones it only saw. The cursor may move past the first set and never the second.
        settled: list[int] = list(refused)
        deferred: list[int] = []

        for pr in sorted(feed.prs, key=lambda p: (p.created_at, p.id)):
            link = self.store.ngit_link(self.target.key, KIND_PR, pr.id)
            if link is not None and link["state"] != "pending":
                report.prs["existing"] += 1
                # A link from before review tasks existed still gets one, without a
                # second notice: the message it already has is the record.
                self._late_review_task(pr, link, report, dry_run=dry_run)
                settled.append(pr.created_at)
                continue
            if self.store.ngit_notice_queued(self.target.key, pr.id):
                # Decided on an earlier pass and still waiting for the daemon. The queue is
                # the record now, so deciding again would only risk a second notice.
                settled.append(pr.created_at)
                continue
            if budget <= 0:
                # Nothing is forgotten: it is reported as deferred and picked up next poll.
                report.prs["deferred"] += 1
                deferred.append(pr.created_at)
                continue
            merge = applied.get(pr.id)
            stopped = closed.get(pr.id)
            budget -= 1
            settled.append(pr.created_at)
            if dry_run:
                report.prs["would_post"] += 1
                continue
            trusted = self._pr_author_trusted(pr.author)
            # A vouch by label is the authorisation an answer at a terminal would give,
            # read off the relay: the label's own author is judged, never the PR's.
            vouched = "" if merge is not None or stopped is not None else vouches.get(pr.id, "")
            authorised = trusted or bool(vouched)
            # The task first, the message second: the message names it. A board that cannot
            # be written must not cost the channel its notice, so the failure comes back as
            # a line in the notice and is retried -- without a second message -- later.
            task_id, problem = ("", "")
            if merge is None and stopped is None and self.config.reviews:
                task_id, problem = self._review_task(pr, report, dry_run=dry_run,
                                                     trusted=authorised)
            if merge is not None:
                text = merged_message(pr, merge)
            elif stopped is not None:
                text = closed_message(pr, stopped)
            elif authorised:
                text = ready_message(pr, review_task=task_id, problem=problem)
                if vouched:
                    text += (f"\nreview authorised by the review-required label from"
                             f" {npub_of(vouched)}")
            else:
                report.prs["held"] += 1
                text = pr_question_message(pr, task_id, self.target, self.config.assignee)
            # `pending` is the lifecycle of a notice that has not been confirmed yet; the row
            # is its claim, and only a daemon receipt moves the link past it. The review
            # outcome is written here, with the claim: saving the link again afterwards would
            # drop `task_error` and lose the retry that makes the task.
            self.store.ngit_link_save(
                self.target.key, KIND_PR, pr.id, board=self.target.board,
                state=("pending" if str(self.target.conversation or "").strip()
                       else "signalled"),
                task_id=task_id or None,
                detail={**pr_detail(pr, task_error=problem),
                        "authorised": bool(authorised)})
            notice = ("merged" if merge is not None else
                      "closed" if stopped is not None else
                      # `ready` is what the message says -- a vouch is an authorisation, not
                      # a question. `question` would deliver the link as `asked`, and the
                      # review walk skips an `asked` PR: an approval could never finish the
                      # card and no label would ever move off `review-required`.
                      "ready" if authorised else "question")
            self._enqueue(KIND_PR, pr.id, notice, text)

        # Every root the fold turned into a revision is still a proposal on the relay, and
        # `ngit merge <its id>` is a legal merge, so it gets a row saying what it is. The
        # row is written after the roots' own rows so it can carry the root's card. Without
        # one the PR is visible in every client and invisible here (t_b9179313).
        self._note_folds(repeats, carried, report, dry_run=dry_run)

        for merge in sorted(merges, key=lambda m: (m.created_at, m.pr_id)):
            link = self.store.ngit_link(self.target.key, KIND_PR, merge.pr_id)
            if link is None:
                # A merge for a PR this bridge never announced is not replayed into the
                # channel: it narrates what it watched, not the repository's history. The
                # sweep re-reads the same status every pass, so it never moves the cursor.
                if merge.pr_id in polled_merges:
                    settled.append(merge.created_at)
                continue
            note = _detail(link)
            # A merge the row already records is not news: its notice is in the channel and
            # its cards were closed when it first ran. Re-running it is idempotent and stays
            # -- a card that could not be closed on a locked board closes later -- but it
            # must not spend the budget a status the row has not seen yet needs. On a repo
            # whose feed carries its whole merged history the recorded merges outnumber the
            # budget many times over, and charging for them puts everything newer behind the
            # oldest twenty-five for ever.
            recorded = bool(merge.commit) and str(note.get("merge") or "") == str(merge.commit)
            if not recorded:
                if budget <= 0:
                    report.prs["deferred"] += 1
                    if merge.pr_id in polled_merges:
                        deferred.append(merge.created_at)
                    continue
                budget -= 1
            known = next((pr for pr in feed.prs if pr.id == merge.pr_id), None)
            nevent = str(note.get("nevent") or "")
            if known is None and note.get("subject"):
                known = PullRequest(id=merge.pr_id, author=str(note.get("author") or ""),
                                    subject=str(note.get("subject") or ""),
                                    branch=str(note.get("branch") or ""), nevent=nevent,
                                    commit=str(note.get("commit") or ""))
            text = merged_message(known, merge, nevent)
            if merge.pr_id in polled_merges:
                settled.append(merge.created_at)
            if dry_run:
                if not recorded:
                    report.prs["would_post"] += 1
                continue
            # The merge is written on the row before the notice is queued: `applied` is
            # final, and a revision that arrives while the notice is still undelivered
            # must not reopen the card the merge has just closed.
            if merge.commit and str(note.get("merge") or "") != merge.commit:
                note["merge"] = merge.commit
                self._save_detail(link, note, task_id=str(link.get("task_id") or ""))
            self._enqueue(KIND_PR, merge.pr_id, "merged", text)
            # The merge closes the loop: every card about this PR is done, with the merge
            # named on it. A task already completed is a no-op, and this runs even for a
            # link already `merged`, so one that could not be closed on a locked board
            # closes later.
            self._close_pr_cards(known, merge, link, report, dry_run=dry_run)

        # A close is not a merge: the card cannot be finished by it. It is blocked for a
        # person with the closing event named, and its guard refuses a completion that
        # would otherwise read as work delivered.
        for stopped in sorted(feed.closed, key=lambda c: (c.created_at, c.pr_id)):
            link = self.store.ngit_link(self.target.key, KIND_PR, stopped.pr_id)
            if link is None:
                if stopped.pr_id in polled_closed:
                    settled.append(stopped.created_at)
                continue
            note = _detail(link)
            if str(link.get("state") or "") == "merged" or note.get("merge"):
                # Applied is final: a late or stale close cannot undo a merge that landed.
                if stopped.pr_id in polled_closed:
                    settled.append(stopped.created_at)
                continue
            # A row that already says `closed` is not news either, and by the same rule as
            # the merge above it costs no budget: the walk still runs so a card that could
            # not be blocked on a locked board is blocked later, but a repo with a long
            # closed history must not spend the budget for a close the row has not seen.
            already = str(link.get("state") or "") == "closed"
            if not already:
                if budget <= 0:
                    report.prs["deferred"] += 1
                    if stopped.pr_id in polled_closed:
                        deferred.append(stopped.created_at)
                    continue
                budget -= 1
            if stopped.pr_id in polled_closed:
                settled.append(stopped.created_at)
            if dry_run:
                if not already:
                    report.prs["would_close"] += 1
                continue
            # A queued "ready for review" line for a PR that has since been closed is
            # noise: nothing is being hidden, the line never landed.
            self.store.ngit_notice_drop(self.target.key, stopped.pr_id)
            self.store.ngit_link_state(self.target.key, KIND_PR, stopped.pr_id, "closed")
            self._close_pr_cards_closed(stopped, link, report, dry_run=dry_run)

        # A revision reopens the PR's card, one comment naming the new tip. It runs after
        # the merge loop so an applied PR is never reopened, and before the labels so the
        # label walk reads the card in the state this pass leaves it.
        self._revisions(feed, report, dry_run=dry_run)
        settled.extend(revision.created_at for revision in feed.revisions)

        # A card finished before the tip its PR carries is the state a revision makes and a
        # missed one leaves behind: the same transition, asked of the board instead of the
        # poll, so a move recorded under an older version is not stuck behind a verdict.
        self._stale_reviews(report, dry_run=dry_run)

        # The other end of the fix hand-off: a worker that pushed and parked says where it
        # left the branch, and the card goes back to the review queue. Before the guards so
        # the reopened card is the one they see.
        self._released_fixes(report, dry_run=dry_run)

        # The guard follows the link: open PRs refuse completion, applied ones allow it,
        # closed ones refuse it and name the closing event. Last, so it sees the state this
        # pass actually left the cards in -- and `open_why` so its refusal names the evidence.
        self._guards(feed, report, dry_run=dry_run, why=open_why)

        # The verdict goes on the PR before the label is read: the label is derived from the
        # PR root's newest verdict, so publishing first is what lets one pass carry a card's
        # verdict all the way to the label where the relays let it; the next pass does when
        # they do not, because the card is still there to read.
        self._verdicts(feed, report, dry_run=dry_run)

        # Labels last: every task the poll just made or closed is state the label walk has
        # to see, and a label that cannot be published must not hold the cursor -- the next
        # poll retries it from the link, which still records the label it last published.
        if not dry_run:
            self._review_states(feed, report)

        # The cursor promises that everything before it has been dealt with. A queued notice
        # counts: it is durable, and the next poll delivers it. A deferred event does not --
        # it was seen and not decided on -- so the cursor stops short of the earliest one and
        # the next poll reads it again. A review task that could not be made holds the cursor
        # for the same reason: the retry is what makes the task, not a later event.
        if not dry_run and settled and not report.prs["review_errors"] and not report.failed:
            edge = min(max(settled), *deferred) if deferred else max(settled)
            if edge - CURSOR_OVERLAP_S > start:
                self.store.ngit_set_cursor(self.target.key, "prs", edge - CURSOR_OVERLAP_S)
        return feed

    def _previews_pass(self, report: Report, *, dry_run: bool,
                       feed: PrFeed | None = None) -> None:
        """Build eligible PR previews, tear down finished ones, expire old output.

        The preview is a property of an open, authorised PR's current tip. This walk asks
        the link table and the preview rows -- not the poll's feed -- because a revision, a
        close, an upgrade or an interrupted build can all leave the two out of step, and the
        row is the durable record. A failed build for a tip is not retried automatically:
        the next revision changes the tip, and `hng preview build` retries by hand.
        """
        manager = self.previews
        if manager is None:
            return
        p = report.previews
        try:
            links = self.store.ngit_links(self.target.key, KIND_PR)
            by_id = {str(link.get("source_id") or ""): link for link in links}
            rows = {str(row.get("pr_id") or ""): row
                    for row in self.store.previews_list(self.target.key)}
            expired = manager.expire(now=int(self._now()), dry_run=dry_run)
            expired_ids = {str(row.get("pr_id") or "") for row in expired}
            if dry_run:
                p["would_expire"] += len(expired)
            else:
                p["expired"] += len(expired)
            feed_merged = ({str(m.pr_id) for m in feed.merges} if feed is not None else set())
            feed_closed = ({str(c.pr_id) for c in feed.closed} if feed is not None else set())
            for pr_id, row in rows.items():
                if pr_id in expired_ids:
                    continue
                if str(row.get("status") or "") in ("removed", "expired"):
                    continue
                link = by_id.get(pr_id)
                reason = ""
                if pr_id in feed_merged:
                    reason = "merged"
                elif pr_id in feed_closed:
                    reason = "closed"
                elif link is None:
                    reason = "link gone"
                else:
                    state = str(link.get("state") or "")
                    if state in ("merged", "closed"):
                        reason = state
                    elif state == "declined":
                        reason = "declined"
                    elif is_skipped(link):
                        reason = "skipped"
                if not reason:
                    continue
                if dry_run:
                    p["would_remove"] += 1
                    continue
                if manager.retire(pr_id, reason) is not None:
                    p["removed"] += 1
            candidates: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            untrusted: list[str] = []
            for link in links:
                state = str(link.get("state") or "")
                if state not in ("pending", "signalled") or is_skipped(link):
                    continue
                pr_id = str(link.get("source_id") or "")
                note = _detail(link)
                tip = str(note.get("tip") or note.get("commit") or "").strip().lower()
                author = str(note.get("author") or "")
                if not pr_id or not author or not re.fullmatch(r"[0-9a-f]{40}", tip):
                    continue
                if not self._pr_author_trusted(author) and pr_id not in untrusted:
                    untrusted.append(pr_id)
                candidates.append((link, note, tip))
            if dry_run and feed is not None:
                # A dry run wrote no link for the PRs it would have announced and moved no
                # revision's tip; the feed is the only place those would-be changes exist.
                revision_tips = {str(rev.pr_id or ""): str(rev.commit or "").strip().lower()
                                 for rev in feed.revisions if rev.commit}
                finished = feed_merged | feed_closed
                candidates = [
                    (link, note, revision_tips.get(str(link.get("source_id") or ""), tip))
                    for link, note, tip in candidates
                    if str(link.get("source_id") or "") not in finished
                ]
                known = set(by_id)
                extras: list[str] = []
                for pr in feed.prs:
                    if pr.id in known or pr.id in finished:
                        continue
                    tip = revision_tips.get(pr.id, str(pr.commit or "").strip().lower())
                    if (not pr.id or not pr.author
                            or not re.fullmatch(r"[0-9a-f]{40}", tip)):
                        continue
                    note = {"author": pr.author, "branch": pr.branch,
                            "nevent": pr.nevent, "subject": pr.subject, "commit": pr.commit}
                    link = {"source_id": pr.id, "state": "pending", "task_id": "",
                            "board": self.target.board, "updated_at": pr.created_at}
                    if not self._pr_author_trusted(pr.author) and pr.id not in extras:
                        extras.append(pr.id)
                    candidates.append((link, note, tip))
                for pr_id in extras:
                    if pr_id not in untrusted:
                        untrusted.append(pr_id)
            vouches: dict[str, str] = {}
            if untrusted and self.state is not None:
                vouches = self._vouches(untrusted, report)
            due: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            for link, note, tip in candidates:
                pr_id = str(link.get("source_id") or "")
                author = str(note.get("author") or "")
                allowed = (bool(note.get("authorised")) or self._pr_author_trusted(author)
                           or bool(vouches.get(pr_id)))
                if not allowed:
                    continue
                row = rows.get(pr_id)
                if row is not None:
                    status = str(row.get("status") or "")
                    same_tip = str(row.get("tip") or "") == tip
                    if same_tip and status in ("ready", "failed", "expired", "removed"):
                        continue
                due.append((link, note, tip))
            due.sort(key=lambda item: int(item[0].get("updated_at") or 0), reverse=True)
            budget = max(1, int(getattr(manager.config, "builds_per_pass", 2) or 2))
            if len(due) > budget:
                p["deferred"] += len(due) - budget
            for link, note, tip in due[:budget]:
                pr_id = str(link.get("source_id") or "")
                if dry_run:
                    p["would_build"] += 1
                    continue
                try:
                    result = manager.build(
                        pr_id, tip=tip, branch=str(note.get("branch") or ""),
                        nevent=str(note.get("nevent") or ""),
                        subject=str(note.get("subject") or ""),
                        task_id=str(link.get("task_id") or ""),
                        board=str(link.get("board") or ""),
                        author=as_hex(str(note.get("author") or "")), announce=True)
                except Exception as exc:  # noqa: BLE001 - a build must not kill the pass
                    p["failed"] += 1
                    report.notes.append(
                        f"preview build failed for PR {pr_id[:8]}: "
                        f"{type(exc).__name__}: {exc}"[:200])
                    continue
                if result.deferred:
                    p["deferred"] += 1
                    report.notes.append(
                        f"preview deferred for PR {pr_id[:8]}: {result.error}"[:200])
                elif result.ok:
                    p["built"] += 1
                    report.notes.append(f"preview ready for PR {pr_id[:8]}")
                else:
                    p["failed"] += 1
                    report.notes.append(
                        f"preview build failed for PR {pr_id[:8]}: {result.error}"[:200])
        except Exception as exc:  # noqa: BLE001 - previews are a side life of the pass
            report.errors.append(f"previews: {type(exc).__name__}: {exc}"[:200])
            log.warning("ngit: previews pass failed: %s", exc)

    def _with_statuses(self, feed: PrFeed, report: Report) -> PrFeed:
        """Fold in the applied/closed statuses that name a linked root by `e` alone.

        A failure here must not cost the pass its ordinary read: the `#a` feed still
        carries every status that has a repository tag, and the retry needs no cursor,
        because this read is not bounded by one.
        """
        if self.statuses is None:
            return feed
        known = self._status_roots()
        if not known:
            return feed
        try:
            extra = self.statuses(known)
        except Exception as exc:  # noqa: BLE001 - a read that failed is a report line
            report.errors.append(
                f"pr statuses: {type(exc).__name__}: {exc}"[:200])
            return feed
        return merge_feeds(feed, extra)

    def _status_roots(self) -> list[str]:
        """The root ids whose status is still open to change: linked PRs and linked issues.

        Both statuses name their root by `e`, and both are read the same way: an issue's
        kind-1631 resolution is the applied record of the work a card did. Applied, resolved
        and closed links are final for the board, so they are not asked about. Issues keep
        their own slice of the cap, so a long PR history cannot push a resolution out of the
        window this read exists for.
        """
        pr_ids: list[str] = []
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            if str(link.get("state") or "") in ("merged", "closed"):
                continue
            if _detail(link).get("merge"):
                continue
            if is_skipped(link) and not folded_into(link):
                # A root the pass deliberately never announced has no card and no status
                # this bridge acts on. A fold is different: the alias is the same work as
                # its root, and a status naming the alias is how that work lands.
                continue
            source = str(link.get("source_id") or "")
            if event_hex(source):
                pr_ids.append(event_hex(source))
        issue_ids: list[str] = []
        for link in self.store.ngit_links(self.target.key, KIND_ISSUE):
            if str(link.get("state") or "") in ("resolved", "deleted"):
                continue
            source = str(link.get("source_id") or "")
            if event_hex(source):
                issue_ids.append(event_hex(source))
        return list(dict.fromkeys([*issue_ids[-MAX_STATUS_PRS:], *pr_ids[-MAX_STATUS_PRS:]]))

    def _sweep(self, report: Report, *, dry_run: bool) -> PrFeed | None:
        """Re-read the two PR status kinds over a trailing window. Best effort, every pass.

        The cursor is a watermark on what a poll *reached*, not proof that every event before
        it was delivered. A kind-1631/1632 that reaches a relay after the poll whose window
        covered its timestamp sits behind the cursor for good: no later pass reads it, the link
        stays `signalled`, and the card waits for a merge or a close the bridge can never again
        observe. Reading the status kinds again over a trailing window is cheap -- a repository
        publishes a handful a week -- and every transition they drive is idempotent: a close on
        a `merged` link is skipped, a second close writes the same state, and a card already
        blocked is not blocked again.

        Status kinds only, and `prs`/`revisions` are never taken from here: the sweep must not
        become a second chance to announce a PR, because an old proposal would then produce a
        second card and a second channel message.

        A slow or refusing relay costs the pass a report line, not its news, so this never
        raises. Its own cursor (`SWEEP_CURSOR`) records when it last read through -- that is
        what covers a pass that was down for longer than the window -- and it is deliberately
        not the `prs` cursor: an event the sweep reported is not an event the poll delivered.
        """
        if self.sweep_source is None:
            return None
        hours = max(0, int(self.config.sweep_hours or 0))
        if hours <= 0:
            return None
        now = int(self._now())
        report.sweep_hours = hours
        floor = now - hours * 3600
        stored = self.store.ngit_cursor(self.target.key, SWEEP_CURSOR)
        if stored and str(stored).isdigit():
            floor = min(floor, int(stored))
        try:
            feed = self.sweep_source(max(0, floor))
        except Exception as exc:  # noqa: BLE001 - best effort: a report line, not an exception
            message = str(exc) if isinstance(exc, NgitError) else f"{type(exc).__name__}: {exc}"
            report.notes.append(f"sweep: {message}"[:200])
            log.warning("ngit: status sweep failed: %s", message)
            return None
        report.prs["swept"] += len(feed.merges) + len(feed.closed)
        if not dry_run:
            self.store.ngit_set_cursor(self.target.key, SWEEP_CURSOR, now)
        return PrFeed(merges=feed.merges, closed=feed.closed)

    def _authorised_feed(self, feed: PrFeed, report: Report) -> tuple[PrFeed, list[int]]:
        """Drop status and revision events whose author is not allowed to publish them.

        The relay read is already narrowed where it can be, but a relay is not a trust
        boundary and a test or another reader may hand the pass an unfiltered feed. This is
        the second check, at the point the event's own `pubkey` is attached to the object
        the rest of the pass acts on:

        * an applied status (1631) is a maintainer's;
        * a closed status (1632) is a maintainer's or the PR author's;
        * a revision (1619) is the PR author's, or any maintainer's when
          `ngit.maintainer_revisions` is on (the default): the root names who
          opened the proposal, not who may keep it honest.

        Refused events are returned as timestamps so the cursor may move past them: they
        are dealt with (as refusals), not unseen. A note names each refusal once.
        """
        refused: list[int] = []

        def author_of(pr_id: str) -> str:
            for pr in feed.prs:
                if pr.id == pr_id:
                    return as_hex(pr.author)
            # An issue's own author is the second key allowed to speak about its root (the
            # close rule); the issue link is where it is recorded.
            for kind in (KIND_PR, KIND_ISSUE):
                link = self.store.ngit_link(self.target.key, kind, pr_id)
                if link is not None:
                    return as_hex(str(_detail(link).get("author") or ""))
            return ""

        def noun(pr_id: str) -> str:
            return ("issue" if self.store.ngit_link(self.target.key, KIND_ISSUE, pr_id)
                    is not None else "PR")

        def refuse(kind: str, pr_id: str, author: str, created_at: int) -> None:
            report.prs["ignored"] += 1
            report.notes.append(
                f"ignored a {kind} for {noun(pr_id)} {pr_id[:8]} from"
                f" {npub_of(as_hex(author)) or author}"
                ": the author is not allowed to publish it")
            refused.append(int(created_at or 0))

        merges: list[Merge] = []
        for merge in feed.merges:
            author = as_hex(merge.author)
            if author and author in self.maintainers:
                merges.append(merge)
            else:
                refuse("merge status", merge.pr_id, merge.author, merge.created_at)
        closed: list[Closed] = []
        for stopped in feed.closed:
            author = as_hex(stopped.author)
            owner = author_of(stopped.pr_id)
            if author and (author in self.maintainers or (owner and author == owner)):
                closed.append(stopped)
            else:
                refuse("close status", stopped.pr_id, stopped.author, stopped.created_at)
        revisions: list[Revision] = []
        for revision in feed.revisions:
            author = as_hex(revision.author)
            owner = author_of(revision.pr_id)
            allowed = (author and owner and author == owner) or (
                bool(self.config.maintainer_revisions) and author in self.maintainers)
            if allowed:
                revisions.append(revision)
            else:
                refuse("revision", revision.pr_id, revision.author, revision.created_at)
        return replace(feed, merges=merges, closed=closed, revisions=revisions), refused

    def _regate_ready_prs(self, report: Report) -> None:
        """Hold a PR card that was queued before its author was checked.

        A deployment that upgrades into the author gate can still hold cards made by the
        old one. This is the conservative migration: only a card nobody has started
        (`ready`) is moved to `blocked` and asked about, and only when its author is not
        trusted. A running card is a worker mid-review -- interrupting it would be a
        different decision -- and a card already in review/done is left to its verdict and
        the merge route.
        """
        if not self.config.reviews:
            return
        candidates: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            if str(link.get("state") or "") != "signalled":
                continue
            note = _detail(link)
            pr_id = str(link.get("source_id") or "")
            author = str(note.get("author") or "")
            if not pr_id or not author or self._pr_author_trusted(author):
                continue
            candidates.append((link, note, pr_id, author))
        if not candidates:
            return
        # One read for the whole migration, not one per link: the vouch is a label, and
        # every candidate asks the same question of the same relays.
        vouches = self._vouches([pr_id for _link, _note, pr_id, _author in candidates], report)
        for link, note, pr_id, author in candidates:
            # A label that vouched for the PR is as good as the author's own key: the
            # migration below exists for cards queued without any gate at all, not for
            # ones a trusted key has since vouched for on the relay.
            if vouches.get(pr_id):
                continue
            task_id = self._review_anchor(link)
            task = self.board.task(task_id) if task_id else None
            if task is None or str(task.get("status") or "") != "ready":
                continue
            if self.store.ngit_notice_queued(self.target.key, pr_id):
                continue
            try:
                self.board.block(
                    task_id, kind="dependency", author="ngit",
                    comment=f"Held: {author} is not a trusted author. Nothing reviews or"
                            " runs this proposal until a trusted npub authorises it"
                            f" (`hng ngit answer {task_id} --yes --by <npub>`).")
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"author gate on {task_id}: {exc}")
                continue
            self.store.ngit_link_state(self.target.key, KIND_PR, pr_id, "held")
            pr = pr_from_note(pr_id, note)
            if not self._enqueue(KIND_PR, pr_id, "question",
                                 pr_question_message(pr, task_id, self.target,
                                                     self.config.assignee)):
                # The queue could not take it; leave the link where a later pass will try
                # the same gate again rather than a held row nobody will ask about.
                self.store.ngit_link_state(self.target.key, KIND_PR, pr_id, "signalled")
                report.errors.append(f"author gate on {task_id}: the question could not be queued")
                continue
            report.prs["held"] += 1
            log.info("ngit: held existing review task %s for PR %s (author not trusted)",
                     task_id, pr_id[:8])

    def _release_labelled_holds(self, report: Report) -> None:
        """Free a card the author gate held, once a trusted key vouches by label.

        The mirror of `_regate_ready_prs`: that pass re-holds cards a deployment queued
        without a gate, this one frees cards the gate held once the authorisation arrives
        as a `review-required` label instead of an `hng ngit answer`. The states scanned
        are the two the gate itself holds a card in -- `asked` for a question the channel has
        delivered and `held` for one still queued -- because a blocked card in either is the
        gate's question by construction. `signalled` is not one of them: it is where a
        release leaves the row, and also where a review worker's own blocked question leaves
        it, and nothing on the row tells the two apart.

        The release is the answer command's own write: `board.release` with the vouching key
        named, and the link moved to `signalled` exactly as `hng ngit answer --yes` moves
        it. A row left in a hold state would keep the PR out of the review walk for the rest
        of its life -- its verdict would never reach the card, and its label would stay
        `review-required` long after the review was given -- which is the freeze this pass
        exists to end, not to reproduce. The bridge's own label walk then publishes
        `review-required` as the queue's statement, the public artefact a relay reader sees.
        """
        if not self.config.reviews:
            return
        candidates: list[tuple[str, str, str]] = []
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            if str(link.get("state") or "") not in GATE_HOLD_STATES:
                continue
            note = _detail(link)
            author = str(note.get("author") or "")
            pr_id = str(link.get("source_id") or "")
            if not pr_id or not author or self._pr_author_trusted(author):
                continue
            task_id = self._review_anchor(link)
            task = self.board.task(task_id) if task_id else None
            # A card that is done or archived is a person's history, not a question: the
            # row is left where they put it.
            if task is None or str(task.get("status") or "") in (DONE, "archived"):
                continue
            candidates.append((pr_id, task_id, str(task.get("status") or "")))
        if not candidates:
            return
        # One read for every held card the pass could free, not one per card.
        vouches = self._vouches([pr_id for pr_id, _task, _status in candidates], report)
        for pr_id, task_id, status in candidates:
            who = vouches.get(pr_id, "")
            if not who:
                continue
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            try:
                if status == BLOCKED:
                    if not self.board.release(
                            task_id, author="ngit",
                            comment=f"Authorised by {npub_of(who)} at {stamp}: review-required"
                                    f" label on the PR -> ready"):
                        report.prs["review_errors"] += 1
                        report.errors.append(
                            f"release of {task_id}: the card changed state; not released"[:200])
                        continue
                    report.prs["label_released"] += 1
                    log.info("ngit: review task %s released by the review-required label of"
                             " %s", task_id, npub_of(who))
                # The question is answered either way. A card already free is the same
                # transition a pass was cut off before recording, so the row is moved too:
                # nothing else can take a held link back into the review walk.
                link = self.store.ngit_link(self.target.key, KIND_PR, pr_id) or {}
                self.store.ngit_link_save(
                    self.target.key, KIND_PR, pr_id, state="signalled",
                    detail={**_detail(link), "authorised": True})
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"release of {task_id}: {exc}"[:200])


    def _note_folds(self, repeats: Sequence[Revision], carried: Sequence[PullRequest],
                    report: Report, *, dry_run: bool = False) -> None:
        """Record every proposal folded onto an earlier root, with the reason it has no card.

        A re-push that a client published as a second kind-1618 is the same work as the root
        it repeats, so it must not get a second card -- but it is still a proposal on the
        relay. `ngit pr list` shows it open, `ngit merge <its id>` is a legal merge, and a
        reader who only looks at the board's cards cannot tell it was ever seen. The row is
        that answer: the state says `skipped: folded onto <root>`, the detail names the root
        in full, and the task id is the root's card so the merge and close routes answer for
        it. Idempotent: a later pass over the same fold updates the row it already wrote.
        """
        by_id = {pr.id: pr for pr in carried}
        for revision in repeats:
            report.prs["folded"] += 1
            if dry_run:
                continue
            root = self.store.ngit_link(self.target.key, KIND_PR, revision.pr_id)
            pr = by_id.get(revision.event_id)
            detail = {
                "folded_into": revision.pr_id,
                "folded_at": int(revision.created_at),
                "commit": revision.commit,
                "author": npub_of(revision.author) if revision.author else "",
                "branch": pr.branch if pr is not None else "",
                "subject": pr.subject if pr is not None else "",
                "nevent": pr.nevent if pr is not None else "",
            }
            self.store.ngit_link_save(
                self.target.key, KIND_PR, revision.event_id,
                state=f"{SKIPPED_PREFIX}folded onto {revision.pr_id[:8]}",
                task_id=str((root or {}).get("task_id") or "") or None,
                board=self.target.board, detail=detail)
            log.info("ngit: PR %s folds onto %s; recorded with no card of its own",
                     revision.event_id[:8], revision.pr_id[:8])

    def _revisions(self, feed: PrFeed, report: Report, *, dry_run: bool) -> None:
        """Reopen the PR's card for a new tip; a revision never creates a card.

        The card is the queue and the PR is the record: one PR root has one card for the
        life of the PR, so a revision re-queues that card (`review`/`done` -> `ready`) with
        one comment naming the new tip and leaves the link row -- and its task id -- where
        they are. A card that is already queued or running is left in place: it is about
        to read, or is reading, the tip the comment names. `applied` is final, and a
        revision older than the tip the row already knows is a replay, not news.
        """
        if not feed.revisions:
            return
        applied = {merge.pr_id for merge in feed.merges}
        closed = {stopped.pr_id for stopped in feed.closed}
        for revision in sorted(feed.revisions, key=lambda r: (r.created_at, r.pr_id)):
            link = self.store.ngit_link(self.target.key, KIND_PR, revision.pr_id)
            if link is None:
                continue  # never announced: the channel was not told, so nothing reopens
            note = _detail(link)
            if (str(link.get("state") or "") in ("merged", "closed")
                    or revision.pr_id in applied or revision.pr_id in closed
                    or note.get("merge")):
                continue  # applied or closed: a late update cannot reopen a finished PR
            if is_skipped(link):
                continue  # an alias: the root's row carries the tip this walks
            tip = str(revision.commit or "")
            if not tip or tip == str(note.get("tip") or ""):
                continue
            if revision.created_at < int(note.get("tip_at") or 0):
                continue  # a replayed older revision must not move the tip back
            report.prs["revisions"] += 1
            previous = str(note.get("tip") or "")
            if tip != previous:
                # The move is recorded before the brief is built, so a verdict given for
                # the old tip can still be placed on it afterwards.
                self._remember_tip(note, previous=previous, tip=tip,
                                   at=int(revision.created_at), event=revision.event_id)
            note["tip"], note["tip_at"] = tip, int(revision.created_at)
            task_id = self._review_anchor(link)
            task = self.board.task(task_id) if task_id else None
            status = str(task.get("status") or "") if task else ""
            # A card this bridge parked is waiting for the next event, not for a person:
            # `verdict:` is a review the bridge had not finished when the tip moved, and
            # `revision:` is a fix whose worker said where it left it. Any other block is a
            # question, and a revision is not an answer to one.
            reopen = status in (REVIEW, DONE) or (
                status == BLOCKED and self.board.parked_by_bridge(task_id))
            if dry_run:
                if reopen:
                    report.prs["would_reopen"] += 1
                continue
            if task_id and (reopen or status in ("ready", "running")):
                text = revision_note(note, revision)
                brief = self._review_brief(task, note, pr_id=revision.pr_id, tip=tip)
                if not brief and task is not None:
                    # A card a person filed under the brief's own title: its body is theirs,
                    # so the history goes in the comment. The reopen is the only moment it
                    # can be handed over, and a reviewer who is not told is a first reviewer.
                    history = self._review_history(task, note, tip=tip)
                    if not history.empty():
                        text += "\n\n" + "\n".join(review_history_lines(
                            pr_from_note(revision.pr_id, note, tip=tip), history,
                            task_id=str(task.get("id") or "")))
                try:
                    if reopen:
                        if self.board.reopen(task_id, author="ngit", comment=text,
                                             statuses=(REVIEW, DONE, BLOCKED), body=brief):
                            report.prs["reopened"] += 1
                            log.info("ngit: reopened %s for PR %s at %s",
                                     task_id, revision.pr_id[:8], tip[:12])
                        else:
                            # The card moved under us (a worker finished it, a person
                            # archived it, a block turned out to be a question). The tip
                            # stays unrecorded so the next pass decides from the state it
                            # actually finds.
                            continue
                    else:
                        # Queued or running: the card keeps its claim, and the brief moves
                        # back to review because the tip it was told to fix is gone -- the
                        # revision is the fix. A card the bridge did not write keeps its
                        # body: it is not the bridge's instruction to rewrite.
                        if brief:
                            self.board.set_body(task_id, brief)
                        self.board.comment(task_id, "ngit", text)
                except (BoardError, sqlite3.Error) as exc:
                    # The tip is not recorded, so the next pass tries the card again
                    # instead of believing a comment that never landed.
                    report.prs["review_errors"] += 1
                    report.errors.append(f"revision of PR {revision.pr_id[:8]}: {exc}")
                    continue
            # No card to reopen (a PR announced with reviews off, or a task deleted by
            # hand), or one waiting on a human: the tip is still recorded, so the label
            # and any later pass read it.
            self._save_detail(link, note, task_id=task_id)

    def _stale_reviews(self, report: Report, *, dry_run: bool) -> None:
        """Re-queue a card that was finished before the tip its PR now carries.

        The state this heals is a card and a link that disagree: the row records a tip the
        PR moved to *after* the card was completed, and nothing re-opened the card for it.
        A revision that arrives while the bridge is running makes that transition itself;
        one recorded by an earlier version (which wrote the tip and had no re-open), or by a
        pass that found the card in a state it would not touch, leaves the PR with a verdict
        for an older tip and no reviewer looking at the new one. The link is the evidence and
        the board is the state, so the heal is the same comparison a revision makes, asked
        again on every pass -- and it is a no-op once the card is back in the queue.
        """
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            if str(link.get("state") or "") in ("merged", "closed"):
                continue
            note = _detail(link)
            if note.get("merge"):
                continue                       # applied is final
            tip = str(note.get("tip") or note.get("commit") or "")
            tip_at = int(note.get("tip_at") or 0)
            if not tip or not tip_at:
                continue
            task_id = self._review_anchor(link)
            task = self.board.task(task_id) if task_id else None
            if task is None or str(task.get("status") or "") != DONE:
                continue
            if tip_at <= int(task.get("completed_at") or 0):
                continue                       # the card was finished after the move
            if dry_run:
                report.prs["would_heal"] += 1
                continue
            pr_id = str(link.get("source_id") or "")
            brief = self._review_brief(task, note, pr_id=pr_id, tip=tip)
            try:
                if self.board.reopen(
                        task_id, author="ngit", statuses=(DONE,), body=brief,
                        comment=(f"The branch moved to {tip[:12]} at "
                                 f"{_when(tip_at)}, after this card was finished. The card"
                                 " is back in the queue for the tip the PR carries -- its"
                                 " verdict covered the commit before it.")):
                    report.prs["healed"] += 1
                    log.info("ngit: re-queued %s for PR %s at %s (finished before the move)",
                             task_id, pr_id[:8], tip[:12])
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"stale review of PR {pr_id[:8]}: {exc}")

    def _released_fixes(self, report: Report, *, dry_run: bool) -> None:
        """Put a fixed card back in the review queue: the worker's park is the news.

        A fix round ends with the worker pushing (which publishes the revision) and then
        saying where it left the branch. The push usually lands before the park, so by the
        time the park arrives the revision is already recorded and `_revisions` has nothing
        new to act on. This is the other end of the same hand-off: the PR's review card goes
        back for review, with the review brief, and the next claim reviews the tip the PR
        carries.

        Either card can be the one parked. A fix card parked with `Revision:` is the fix
        itself, done -- it is completed here, because the bridge is the one writer that
        knows a revision answered it -- and the review card is reopened from the same news.
        A review card parked with `Revision:` is the older shape, where the fix and the
        re-review shared one card. Only `FIXED_MARK` qualifies: a `Verdict:` park is healed
        by the verdict pass and by a revision, and anything else is a person's question.
        """
        if dry_run:
            return
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            if str(link.get("state") or "") in ("merged", "closed"):
                continue
            if is_skipped(link):
                continue  # an alias: a fix is parked against the root's card
            pr_id = str(link.get("source_id") or "")
            note = _detail(link)
            if note.get("merge"):
                continue  # applied is final: a park after the merge is a person's
            tip = str(note.get("tip") or note.get("commit") or "")
            # A fix card the worker parked instead of completing: the revision is the news,
            # and the review card goes back for it even when the park was the only event
            # this pass saw.
            pushed = self._finish_fix_parks(pr_id, tip, report)
            task_id = self._review_anchor(link)
            task = self.board.task(task_id) if task_id else None
            if task is None or str(task.get("status") or "") != BLOCKED:
                continue
            marker = self.board.park_marker(task_id)
            if marker != FIXED_MARK and not (pushed and marker == VERDICT_MARK):
                continue
            brief = self._review_brief(task, note, pr_id=pr_id, tip=tip)
            try:
                if self.board.reopen(
                        task_id, author="ngit", statuses=(BLOCKED,), body=brief,
                        comment="Fix pushed"
                                + (f" at {tip}" if tip else "")
                                + ": this card is back in the review queue for the tip"
                                " the PR carries."):
                    report.prs["reopened"] += 1
                    log.info("ngit: reopened %s after its fix was pushed", task_id)
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"fixed card {task_id} for PR {pr_id[:8]}: {exc}")

    def _finish_fix_parks(self, pr_id: str, tip: str, report: Report) -> bool:
        """Complete every fix card whose worker parked it with `Revision: <tip>`.

        The fix brief asks for `kanban_complete` with the new tip; a worker that could not
        complete parks instead, and the park is the same news. This is the bridge's half of
        that hand-off -- the card's work (a pushed revision) is done, so nothing may claim
        it again. Returns whether any fix was pushed, which is what reopens the review card.
        """
        pushed = False
        for card in self.board.fix_cards(pr_id):
            task_id = str(card.get("id") or "")
            if not task_id or str(card.get("status") or "") != BLOCKED:
                continue
            if self.board.park_marker(task_id) != FIXED_MARK:
                continue
            try:
                if self.board.complete(
                        task_id, author="ngit",
                        result=f"The fix is pushed at {tip or 'a new tip'}; the revision"
                               " reopened the PR's review card.",
                        comment="Fix pushed"
                                + (f" at {tip}" if tip else "")
                                + ": this card's work is the revision, so it is finished."):
                    report.prs["completed"] += 1
                    pushed = True
                    log.info("ngit: completed fix card %s after its fix was pushed", task_id)
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"fix card {task_id} for PR {pr_id[:8]}: {exc}")
        return pushed

    def _review_task(self, pr: PullRequest, report: Report, *, dry_run: bool,
                     trusted: bool = True) -> tuple[str, str]:
        """One review task for this PR, or the reason there is none.

        Keyed `ngit:pr:<event id>`, so a re-poll, a retry after a failed send and a retry
        after a failed create all land on the same task. Never raises: the caller still has
        a channel message to post, and "no task because ..." is a better message than none.

        `trusted` is the author gate. A trusted author's card is `ready`; anyone else's is
        created `blocked`, so the dispatcher cannot start a worker on a proposal whose code
        nobody has authorised. The card still carries the review brief: `hng ngit answer
        --yes` releases it into the same review lane.
        """
        if dry_run:
            return "", ""
        key = f"ngit:pr:{pr.id}"
        try:
            existing = self.board.by_idempotency(key)
            if existing is not None:
                return str(existing["id"]), ""
            task_id = self.board.create(
                title=review_title(pr), body=review_body(pr, self.target),
                assignee=self.config.review_assignee or "default",
                status="ready" if trusted else "blocked",
                idempotency_key=key, anchor=self.anchor, priority=self.config.priority)
        except (BoardError, sqlite3.Error) as exc:
            report.prs["review_errors"] += 1
            report.errors.append(f"review task for PR {pr.id[:8]}: {exc}")
            log.warning("ngit: no review task for %s: %s", pr.id[:8], exc)
            return "", str(exc)[:200]
        if not trusted:
            try:
                self.board.comment(
                    task_id, "ngit",
                    f"Held: {pr.author} is not a trusted author. Nothing reviews or runs"
                    " this proposal until a trusted npub authorises it"
                    f" (`hng ngit answer {task_id} --yes --by <npub>`).")
            except BoardError as exc:
                report.errors.append(f"hold note on {task_id}: {exc}")
            report.prs["tasks"] += 1
            log.info("ngit: review task %s for PR %s is held for an author answer",
                     task_id, pr.id[:8])
            return task_id, ""
        # The card is the PR's, and its PR is open: from this moment completion refuses
        # until a merge is applied. Guarding at creation (rather than only on the next
        # pass) closes the window in which a worker could finish the card first. A guard
        # that cannot be written is reported, not fatal: the card still exists, and the
        # next pass installs the guard from the link.
        try:
            self.board.guard_pr(task_id, pr_id=pr.id, state="open", tip=pr.commit)
        except BoardError as exc:
            report.errors.append(f"guard for review task {task_id}: {exc}")
        report.prs["tasks"] += 1
        log.info("ngit: review task %s for PR %s", task_id, pr.id[:8])
        return task_id, ""

    def _note_review(self, pr: PullRequest, link: Optional[dict[str, Any]], task_id: str,
                     problem: str) -> None:
        """Record the task (or why there is none) on the link, so a later poll can retry.

        Merged into what the row already says, not over it: the same blob carries the label
        state, and replacing it here would drop the event ids a retraction needs.
        """
        detail = {**_detail(link or {}), **pr_detail(pr, task_error=problem)}
        self.store.ngit_link_save(
            self.target.key, KIND_PR, pr.id, state=(link["state"] if link else "pending"),
            task_id=task_id or None, board=self.target.board, detail=detail)

    def _late_review_task(self, pr: PullRequest, link: dict[str, Any], report: Report,
                          *, dry_run: bool) -> None:
        """A PR already announced with no task: make the task, post nothing.

        The channel was told there was no review task and why, so the retry is silent --
        the message is not repeated. Only a link that says a creation failed qualifies: a
        PR announced before this bridge made tasks is not retrofitted.
        """
        if link["state"] != "signalled" or link.get("task_id"):
            return
        if not self.config.reviews or not _detail(link).get("task_error"):
            return
        trusted = (self._pr_author_trusted(pr.author)
                   or bool(self._review_authorised(pr.id, report)))
        task_id, problem = self._review_task(pr, report, dry_run=dry_run, trusted=trusted)
        if dry_run:
            return
        self._note_review(pr, link, task_id, problem)
        if task_id:
            log.info("ngit: late review task %s for PR %s", task_id, pr.id[:8])

    def _review_anchor(self, link: dict[str, Any]) -> str:
        """The review task that speaks for this PR: the newest one the board holds.

        The link names the first, and every later review is a card the bridge did not make
        -- hand-queued in this deployment, under the title and the brief the bridge writes.
        Reading the stored id alone would keep the first verdict in force for ever, so the
        board is asked which review task is the current one.
        """
        found = self.board.review_task(str(link.get("source_id") or ""))
        return str(found["id"]) if found is not None else str(link.get("task_id") or "")

    def _pr_cards(self, link: dict[str, Any], pr_id: str,
                  nevent: str = "") -> list[dict[str, Any]]:
        """The PR's cards: what the board's own identities find, plus the link's anchor.

        `pr_cards` matches by the bridge's key and the brief's title; the link is the
        authority on which card speaks for the PR even if a person renamed it, so its task
        id (and the newest review card) are unioned in. Archived cards are not returned.
        """
        cards = self.board.pr_cards(pr_id, nevent)
        seen = {str(card.get("id") or "") for card in cards}
        for extra in (self._review_anchor(link), str(link.get("task_id") or "")):
            if not extra or extra in seen:
                continue
            task = self.board.task(extra)
            if task is not None and str(task.get("status") or "") != "archived":
                cards.append(task)
                seen.add(extra)
        return cards

    def _close_pr_cards(self, pr: PullRequest | None, merge: Merge, link: dict[str, Any],
                        report: Report, *, dry_run: bool) -> None:
        """Finish every card this PR owns, naming the merge. Idempotent.

        `done` requires `applied`: the guard is released on each card (the merge commit is
        the proof), and only then is the card completed. A 1631 that names no commit is not
        enough -- a card that says "merged" without saying *what* landed cannot be audited
        -- so the card stays open and the pass says why.

        An applied-without-a-status merge (`Merge.evidence`) says so: the comment names the
        commit, the evidence, and the fact that no status event claims the merge, so a reader
        can check the commit rather than take the board's word for it.

        The set is `_pr_cards`, not the newest review task: one PR root can still have more
        than one card on a board with history (a re-review filed by hand under the brief's
        title, a duplicate from before one-card-per-root), and a merge finishes all of them.
        """
        if dry_run:
            return
        nevent = str(_detail(link).get("nevent") or "")
        if not merge.commit:
            report.notes.append(
                f"PR {merge.pr_id[:8]} is applied without a commit id: its card stays open")
            return
        how = applied_how(merge)
        proof = ("The merge was published as status " + merge.pr_id
                 if not merge.evidence else
                 "No applied status names it: " + merge.evidence)
        what = f'"{pr.subject}"' if pr is not None and pr.subject else f"PR {merge.pr_id}"
        cards = self._pr_cards(link, merge.pr_id, nevent)
        for card in cards:
            task_id = str(card.get("id") or "")
            status = str(card.get("status") or "")
            if not task_id or status in (DONE, "archived"):
                continue
            try:
                self.board.release_guard(task_id, merge_commit=merge.commit,
                                         evidence=merge.evidence)
                if self.board.complete(
                    task_id, author="ngit",
                    comment=f"{what} {how}" + (f" ({nevent})" if nevent else "")
                            + f"\n{proof}; this card is closed by it.",
                    result=f"PR {merge.pr_id} {how}: the card is closed by the merge.",
                ):
                    report.prs["completed"] += 1
                    log.info("ngit: completed %s for merged PR %s", task_id, merge.pr_id[:8])
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"PR card {task_id} for merged PR {merge.pr_id[:8]}: {exc}")
        # A fix card queued by a verdict is work for a PR that has just landed: nobody should
        # claim it, so the merge finishes it here. It is not a PR card -- `pr_cards` excludes
        # it, and it carries no guard -- so it is its own short loop.
        for card in self.board.fix_cards(merge.pr_id):
            task_id = str(card.get("id") or "")
            if not task_id or str(card.get("status") or "") in (DONE, "archived"):
                continue
            try:
                if self.board.complete(
                    task_id, author="ngit",
                    comment=f"{what} {how}; the fix this card queued is moot."
                            + (f" ({nevent})" if nevent else ""),
                    result=f"PR {merge.pr_id} {how}: the fix this card queued is moot.",
                ):
                    report.prs["completed"] += 1
                    log.info("ngit: completed fix card %s for merged PR %s", task_id,
                             merge.pr_id[:8])
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"fix card {task_id} for merged PR {merge.pr_id[:8]}: {exc}")
        self._unblock_premise_cards(merge, nevent, report)

    def _unblock_premise_cards(self, merge: Merge, nevent: str, report: Report) -> None:
        """Release cards whose own words say they were waiting for this PR's merge.

        A card filed "after PR X merges" is blocked on a fact, not on a person: once the
        merge exists the fact is true, and leaving it blocked hides work that is now ready.
        The match is the card's own premise text (`after PR <short> merges`, `blocked on …
        PR <short>`), never a bare mention of the PR: a card that merely talks about it is
        not waiting for it.
        """
        how = applied_how(merge)
        for card in self._premise_cards(merge.pr_id, nevent):
            task_id = str(card.get("id") or "")
            try:
                if self.board.release(
                    task_id, author="ngit",
                    comment=f"PR {merge.pr_id[:8]} {how}: the merge this card waited for is"
                            " applied. The card is released; any human condition in its body"
                            " still stands.",
                ):
                    report.prs["unblocked"] += 1
                    log.info("ngit: released %s after merge of PR %s", task_id,
                             merge.pr_id[:8])
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"premise card {task_id} for PR {merge.pr_id[:8]}: {exc}")

    def _premise_cards(self, pr_id: str, nevent: str = "") -> list[dict[str, Any]]:
        """Blocked cards whose body names this PR as the thing they wait for.

        Two spellings, both the card's own: `after PR <short> merges`, and a `blocked on …`
        line that names the PR *and* a merge. A bare mention of the PR is not a premise --
        a card can talk about a PR it is not waiting for -- so the line has to say both.
        """
        short = re.escape(str(pr_id or "")[:8])
        if not short:
            return []
        after = re.compile(rf"(?i)after\s+PR\s+{short}\b")
        waiting = re.compile(rf"(?i)blocked\s+on[^\n]*PR\s+{short}\b")
        found: list[dict[str, Any]] = []
        for card in self.board.blocked_cards():
            task_id = str(card.get("id") or "")
            # A card whose own work was never authorised is not waiting on a fact -- it is
            # waiting on a person, and its title and body are the stranger's text. Releasing
            # it here would turn an unanswered trust question into queued work (the issue
            # gate's own bypass). Only a link that reached an accepted state may premise.
            link = self.store.ngit_link_for_task(task_id) if task_id else None
            if link is not None and str(link.get("state") or "") in (
                    "pending", "held", "asked", "declined"):
                continue
            text = f"{card.get('title') or ''}\n{card.get('body') or ''}"
            for line in text.splitlines():
                lower = line.lower()
                if "merge" not in lower:
                    continue
                if after.search(line) or (nevent and "after" in lower and nevent in line):
                    found.append(card)
                    break
                if waiting.search(line) or (nevent and "blocked on" in lower
                                            and nevent in line):
                    found.append(card)
                    break
        return found

    def _close_pr_cards_closed(self, stopped: Closed, link: dict[str, Any],
                               report: Report, *, dry_run: bool) -> None:
        """A PR closed without a merge: block its cards for a human, naming the event.

        Decision: a close does **not** complete the card as `closed`. Completion means the
        work landed; a close means it did not, and a person has to decide what happens to
        the work (drop it, reopen the proposal, or file it differently). The guard keeps
        refusing completion with the closing event named.
        """
        if dry_run:
            return
        nevent = str(_detail(link).get("nevent") or "")
        cards = self._pr_cards(link, stopped.pr_id, nevent)
        for card in cards:
            task_id = str(card.get("id") or "")
            status = str(card.get("status") or "")
            if not task_id or status in (DONE, "archived"):
                continue
            try:
                self.board.close_guard(task_id, event_id=stopped.event_id)
                if status == BLOCKED:
                    continue  # already waiting for a person; the guard says why now
                self.board.block(
                    task_id, kind="dependency", author="ngit",
                    comment=f"PR {stopped.pr_id[:8]} was closed without a merge"
                            + (f" (event {stopped.event_id})" if stopped.event_id else "")
                            + ".\nNothing landed, so this card cannot be completed by it."
                            " A person decides: reopen the proposal, re-file the work, or"
                            " drop the card.",
                )
                report.prs["blocked"] += 1
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"PR card {task_id} for closed PR {stopped.pr_id[:8]}: {exc}")
        # A fix card whose PR was closed without a merge: the fix has nowhere to land, so it
        # is a person's decision like every other card on a closed PR -- not queue work.
        for card in self.board.fix_cards(stopped.pr_id):
            task_id = str(card.get("id") or "")
            if not task_id or str(card.get("status") or "") in (DONE, "archived", BLOCKED):
                continue
            try:
                self.board.block(
                    task_id, kind="dependency", author="ngit",
                    comment=f"PR {stopped.pr_id[:8]} was closed without a merge"
                            + (f" (event {stopped.event_id})" if stopped.event_id else "")
                            + ". The fix this card queued has nowhere to land; a person"
                            " decides whether the work is re-filed or dropped.",
                )
                report.prs["blocked"] += 1
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"fix card {task_id} for closed PR {stopped.pr_id[:8]}: {exc}")

    def _applied_by_content(self, record: Mapping[str, Merge],
                            prs: Sequence[PullRequest], report: Report,
                            *, dry_run: bool = False) -> tuple[list[Merge], dict[str, str]]:
        """PRs the record is silent about, whose content the checkout says is already in.

        `ngit pr apply` replays a proposal's patches as **new** commits, so the tip its
        status would name is never an ancestor of the branch it landed on -- and the status
        itself is only published when someone publishes it. Asking the status record alone
        therefore leaves a landed PR reading `open` for ever, and its card refusing for ever.
        So for every PR the record does not finish -- a linked one, or one this poll is
        seeing for the first time -- the checkout is asked (`applied.py`): an applied answer
        becomes a `Merge` with `evidence` set, and a no becomes the sentence the guard's
        refusal prints. The record still wins: nothing here second-guesses a kind-1631.

        The answer is stamped on the link (`applied_check`) with the tip and base it was read
        at, so a pass with no news costs one `rev-parse`, not a probe per PR. A close is not
        an applied record and does not stop the question: a proposal whose content is on the
        branch was applied, and a close that arrived afterwards does not undo it. What a close
        *does* finish is a PR with nothing on the branch -- that stays a person's decision.
        """
        source = self.applied
        if source is None:
            return [], {}
        try:
            head = str(source.head() or "")
        except Exception as exc:  # noqa: BLE001 - a probe may raise; the pass may not die
            report.errors.append(f"applied check: the checkout could not be read: {exc}")
            return [], {}
        found: list[Merge] = []
        why: dict[str, str] = {}
        links = {str(link.get("source_id") or ""): link
                 for link in self.store.ngit_links(self.target.key, KIND_PR)}
        # A PR this poll is seeing for the first time has no link yet; its tip is on the
        # event. Both are asked about, so a proposal that landed before the bridge ever
        # announced it gets the merged line on the first pass instead of a review card.
        candidates: list[tuple[str, str, dict[str, Any] | None]] = []
        for pr_id, link in links.items():
            note = _detail(link)
            if pr_id and pr_id not in record and not note.get("merge"):
                candidates.append((pr_id, str(note.get("tip") or note.get("commit") or ""), link))
        for pr in prs:
            if pr.id and pr.id not in record and pr.id not in links:
                candidates.append((pr.id, str(pr.commit or ""), None))
        for pr_id, tip, link in candidates:
            if not tip:
                why[pr_id] = "no applied status names it, and the PR names no tip to check"
                continue
            stamp = _detail(link).get("applied_check") if link is not None else None
            if (isinstance(stamp, dict) and head
                    and str(stamp.get("tip") or "") == tip
                    and str(stamp.get("base") or "") == head
                    and not stamp.get("applied")):
                why[pr_id] = str(stamp.get("why") or "")
                continue
            try:
                evidence = source.probe(tip)
            except Exception as exc:  # noqa: BLE001 - a probe may raise; the pass may not die
                why[pr_id] = (f"no applied status names it, and its patch could not be"
                              f" checked ({exc})")
                continue
            if evidence.applied and evidence.commit:
                found.append(Merge(pr_id=pr_id, commit=evidence.commit, created_at=0,
                                   evidence=evidence.why))
                report.prs["applied"] += 1
                report.notes.append(
                    f"PR {pr_id[:8]} is applied without a status event: {evidence.why}")
                continue
            why[pr_id] = ("no applied status names it, and " + evidence.why.rstrip(".")
                          if evidence.why else "no applied status names it")
            if link is None or dry_run:
                continue  # nothing to stamp, or a dry run: this pass writes nothing
            note = _detail(link)
            note["applied_check"] = {"tip": tip, "base": head, "applied": False,
                                     "why": why[pr_id]}
            try:
                self._save_detail(link, note, task_id=str(link.get("task_id") or ""))
            except (BoardError, sqlite3.Error) as exc:
                report.errors.append(f"applied check for PR {pr_id[:8]}: {exc}")
        return found, why

    def _guards(self, feed: PrFeed, report: Report, *, dry_run: bool,
                why: Optional[Mapping[str, str]] = None) -> None:
        """Keep the board's `done requires applied` guard in step with the link table.

        One row and one trigger per open PR card; released on a merge, closed on a 1632,
        pruned when the card is gone or finished. `why` is what `_applied_by_content` compared
        before leaving a PR open (or a close with nothing on the branch), and it goes into the
        refusal so the board says *what it checked*, not just that it is refusing. A dry run
        writes nothing.
        """
        if dry_run:
            return
        why = why or {}
        applied = {merge.pr_id: merge for merge in feed.merges}
        closed = {stopped.pr_id: stopped for stopped in feed.closed}
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            pr_id = str(link.get("source_id") or "")
            if is_skipped(link):
                continue  # an alias: the root's row installs the card's one guard
            note = _detail(link)
            nevent = str(note.get("nevent") or "")
            state = str(link.get("state") or "")
            merge = applied.get(pr_id)
            from_note = False
            if merge is None and note.get("merge"):
                # The merge is on the link's own note, not in this poll's feed: the pass that
                # saw it may have failed to release the guard or finish a card (a locked
                # board), and the event is now behind the cursor. The note is the same record,
                # so repair from it rather than leave a card refusing with no event in sight.
                merge = Merge(pr_id=pr_id, commit=str(note.get("merge") or ""))
                from_note = True
            stopped = closed.get(pr_id)
            evidence = str(why.get(pr_id) or "")
            try:
                cards = self._pr_cards(link, pr_id, nevent)
                if merge is not None and merge.commit:
                    if from_note:
                        self._close_pr_cards(None, merge, link, report, dry_run=False)
                    else:
                        for card in cards:
                            self.board.release_guard(str(card["id"]),
                                                     merge_commit=merge.commit,
                                                     evidence=merge.evidence)
                elif stopped is not None or state == "closed":
                    event_id = (stopped.event_id if stopped is not None
                                else str(note.get("closed") or ""))
                    for card in cards:
                        self.board.close_guard(str(card["id"]), event_id=event_id,
                                               evidence=evidence)
                elif state != "merged" and not note.get("merge"):
                    tip = str(note.get("tip") or note.get("commit") or "")
                    for card in cards:
                        if str(card.get("status") or "") in (DONE, "archived"):
                            continue  # finished by a merge or by an approval; prune drops it
                        if str(card.get("status") or "") == BLOCKED \
                                and not self.board.parked_by_bridge(str(card["id"])):
                            # A question, not a hand-off (the author gate): it is not work
                            # in progress, so an open-PR guard here would say the wrong
                            # thing about a card nobody has authorised.
                            continue
                        held = self.board.guard_state(str(card["id"])) or {}
                        if _guard_covers_tip(held, tip):
                            # No news in this window is not evidence the PR is open: the
                            # feed is incremental and a status event can sit behind the
                            # cursor for good. A terminal guard stays terminal -- except an
                            # approval, which is final only while it covers this tip.
                            continue
                        self.board.guard_pr(str(card["id"]), pr_id=pr_id, state="open", tip=tip,
                                            evidence=evidence)
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"guard for PR {pr_id[:8]}: {exc}")
        try:
            self.board.prune_guards()
        except (BoardError, sqlite3.Error) as exc:
            report.errors.append(f"guard prune: {exc}")

    # -- verdicts ---------------------------------------------------------

    def _verdicts(self, feed: PrFeed, report: Report, *, dry_run: bool) -> None:
        """Publish each review card's verdict on its PR, once per verdict comment.

        The card is the queue; the PR is the record. A reviewer writes the verdict on the
        card, and until it is also a kind-1111 comment on the PR, `ngit pr view --comments`
        says nothing about the review, the label pass has nothing to derive a label from, and
        the merge guard has no second signature to check. This is the one writer of that
        event, and it publishes the comment's words exactly as the reviewer wrote them --
        plus the one thing the words may not carry: the tip the verdict covers.

        **A verdict names its tip.** The merge route refuses an approval that cannot show it
        covers the branch it would land, so the pass publishes the tip it knows for the
        revision the reviewer read. It will not stamp a tip the verdict is older than: a
        comment written before the current tip event is about an earlier commit, and claiming
        otherwise is the exact lie the guard exists to catch. Such a verdict is published
        without a marker and refused at the merge, which sends the operator back for a review
        of the revision that is there now.

        Idempotent on the card and the comment. The link row remembers which comment of which
        card was published as which event, so a quiet poll does nothing; and the published
        event's timestamp is the comment's own, so a retry after a lost acknowledgement signs
        the same event id rather than a second comment. A newer verdict comment on the same
        card is a new statement and is published -- the words are the record.

        A review that was already published by hand is left alone: the publisher reads the
        PR's thread first and treats the same text from the same key as done.
        """
        if self.verdicts is None or not self.config.verdicts:
            return
        tips = feed.newest_tips()
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            pr_id = str(link.get("source_id") or "")
            detail = _detail(link)
            if is_skipped(link):
                # An alias has no review of its own: the verdict belongs to the root's
                # card, and publishing it again here would put the same words on a second
                # root every pass.
                continue
            if (not pr_id or str(link.get("state") or "") in ("merged", "closed")
                    or detail.get("merge")):
                # Applied is final: a verdict after the merge is somebody else's business,
                # and a closed PR has nothing left to approve. The merge may have been
                # recorded earlier in this same pass, before the link state moved.
                continue
            task_id = self._review_anchor(link)
            if not task_id:
                continue
            found = card_verdict(task_id, self.board.comments(task_id))
            if found is None:
                continue
            published = detail.get("verdict_published") or {}
            if (str(published.get("task") or "") == task_id
                    and int(published.get("comment") or 0) == found.comment_id):
                continue
            if dry_run:
                report.prs["would_verdict"] += 1
                continue
            # The tip this verdict is about: the revision the pass knows, from this poll when
            # it carried the PR and from the row otherwise -- and only when the comment is at
            # least as new as the event that moved the tip there.
            tip, tip_at = tips.get(pr_id, (str(detail.get("tip") or detail.get("commit") or ""),
                                          int(detail.get("tip_at") or 0)))
            if tip and tip_at and found.created_at and found.created_at < tip_at:
                tip = ""
            try:
                result = self.verdicts(pr_id, found.body, created_at=found.created_at,
                                       author=str(detail.get("author") or ""),
                                       covers_after=tip_at, tip=tip,
                                       address=self.target.address)
            except Exception as exc:  # noqa: BLE001 - a publisher may raise; the pass may not die
                report.prs["verdict_errors"] += 1
                report.errors.append(
                    f"verdict {pr_id[:8]} (task {task_id}): {type(exc).__name__}: {exc}"[:200])
                continue
            if not result.ok:
                report.prs["verdict_errors"] += 1
                report.errors.append(
                    f"verdict {pr_id[:8]} (task {task_id}): {result.error}"[:200])
                continue
            detail["verdict_published"] = {"task": task_id, "comment": found.comment_id,
                                           "event": result.event}
            self._save_detail(link, detail, task_id=task_id)
            report.prs["verdicts"] += 1
            self._enqueue(KIND_PR, pr_id, f"review:{task_id}",
                          review_verdict_message(
                              pr_id, found.label, task_id,
                              nevent=str(detail.get("nevent") or ""),
                              author=str(detail.get("author") or "")))
            log.info("ngit: PR %s verdict published from %s as %s",
                     pr_id[:8], task_id, (result.event or "")[:8])

    # -- the verdict's consequence, and the label ---------------------------------

    def _review_states(self, feed: PrFeed, report: Report) -> None:
        """Act on each PR's newest verdict, and publish the one label it carries.

        Two consequences of one read, in the order that keeps them consistent:

        * **the verdict's consequence is work or an end** -- `approved` completes the review
          card; `changes-requested` opens the one fix card its verdict event asks for, on the
          implementer's desk, and leaves the review card parked on the verdict it answered (a
          revision reopens it). The fix belongs to the queue that can push to the PR's branch,
          so a PR authored outside `ngit.owns` queues nothing and the pass says so;
        * the PR carries **one label**, derived from the same verdict: it is the public
          half, and a reader who never opens the board has to be able to check it.

        Both use one rule for "this verdict is in force" (`review_labels`): the anchor's
        tip is the PR's tip. They run together so the label and the card cannot disagree
        about which verdict they answered.

        This pass is the only writer of both. It reads the PR root's newest verdict and the
        labels the PR currently carries off the relays, publishes the label that belongs
        there and retracts every other one -- including a label an earlier writer left,
        which no link row here names. The link row only remembers what this pass published,
        so a poll with no news writes nothing, and a leftover is corrected in one pass
        rather than by hand.
        """
        if self.state is None:
            if self._labeler() is not None:
                report.notes.append(
                    "labels: no relay reader configured, so no label was changed")
            return
        tips = feed.newest_tips()
        # Every proposal the poll carried counts, including one with no `c` tag: the docs
        # promise a new PR gets its label, and a proposal whose branch has no tip named is
        # still a PR waiting for a review.
        active = {pr.id for pr in feed.prs} | {merge.pr_id for merge in feed.merges}
        finished = ({merge.pr_id for merge in feed.merges}
                    | {item.pr_id for item in feed.closed})
        wired = self._labeler() is not None
        pending: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            pr_id = str(link.get("source_id") or "")
            detail = _detail(link)
            if is_skipped(link):
                # A label is the root's review state; an alias has none of its own and the
                # root's label is already published where a client reads it.
                continue
            if str(link.get("state") or "") in ("merged", "closed", "held", "asked",
                                                "declined"):
                # A merge or a close leaves the label it was decided on; a PR held for an
                # author answer has no review state to publish and acting on a verdict
                # would finish work nobody authorised.
                continue
            if str(link.get("state") or "") == "pending":
                # The first pass decides and delivers in one tick, and the label walk runs
                # before delivery. A pending *trusted* PR still gets its label now; a
                # pending card waiting on an author question does not.
                task_id = self._review_anchor(link)
                task = self.board.task(task_id) if task_id else None
                if task is not None and str(task.get("status") or "") == BLOCKED \
                        and not self.board.parked_by_bridge(str(task.get("id") or "")):
                    continue
            published = detail.get("label") or ()
            if pr_id not in active and not published and not detail.get("label_pending"):
                # A PR announced before the bridge published labels. Retrofitting a label
                # onto every one of them is a burst of events nobody asked for; a revision
                # puts it back in the window. With labels off the verdict is still worth
                # reading, but only for a PR the bridge has a card for.
                if wired or not link.get("task_id"):
                    continue
            pending.append((link, detail))
        if not pending:
            return
        reads = self._read_labels([str(link.get("source_id") or "") for link, _ in pending],
                                  report)
        for link, detail in pending:
            pr_id = str(link.get("source_id") or "")
            try:
                self._one_review_state(pr_id, link, detail, tips, reads, report,
                                       merged=pr_id in finished)
            except (BoardError, sqlite3.Error) as exc:
                report.prs["review_errors"] += 1
                report.errors.append(f"review state {pr_id[:8]}: {exc}")

    def _labeler(self) -> Optional[Labeler]:
        """The publisher this deployment labels with, or None when it publishes none.

        The verdict's consequence runs either way: the card is local state, and a deployment
        that asked for no label events still wants its review cards finished.
        """
        if self.labels is None or not self.config.labels or not self.target.address:
            return None
        return self.labels

    def _apply_verdict(self, pr_id: str, card: dict[str, Any], verdict: Verdict,
                       anchor: VerdictAnchor, detail: dict[str, Any],
                       link: Optional[dict[str, Any]] = None,
                       report: "Report | ReconcileReport | None" = None) -> tuple[str, bool]:
        """Finish the review card on an approval, or open the fix it asks for.

        The verdict is the review's end. `approved` completes the card -- the merge is still
        a person's, and the merge route reads the tip the verdict names before it applies
        anything. `changes-requested` **queues the fix**:
        one card per verdict event, carrying the findings, on the implementer's desk. The
        review card itself is left where the reviewer parked it -- it is still the PR's
        review, and a revision reopens it for the tip the fix leaves -- because `done` on an
        open PR is the one thing the guard refuses and a second claim on the same findings
        is the duplication a separate card exists to stop.

        Only a card the bridge parked is touched: `blocked` with one of `PARK_MARKERS`, or
        `review`. A `running` card is a reviewer still working -- its verdict is read again
        on the next pass -- and a card blocked on a question is never answered by a verdict.

        Returns `(outcome, wrote)`: the outcome the caller counts, and whether this pass was
        the one that wrote it. A second pass over the same verdict finds the fix card by its
        key and reports `(APPLIED_CHANGES, False)`, so the count and the note are the pass
        that acted and not every pass that looked.
        """
        task_id = str(card.get("id") or "")
        status = str(card.get("status") or "")
        if not task_id or status not in (BLOCKED, REVIEW):
            return "", False
        if status == BLOCKED and not self.board.parked_by_bridge(task_id):
            return "", False
        if not self.reviewers or as_hex(verdict.author) not in self.reviewers:
            # Defence in depth: the reader already filters, but a verdict object from
            # another source must not finish a card either. No configured reviewer means
            # no verdict is in force at all.
            note = (f"verdict on PR {pr_id[:8]} ignored: its author is not a configured "
                    "reviewer")
            if report is not None:
                report.notes.append(note)
            log.warning("ngit: %s", note)
            return "", False
        tip = str(anchor.tip or detail.get("tip") or "")
        if anchor.label == APPROVED:
            result = (f"Verdict: approved -- comment {anchor.event_id or '(unknown)'}"
                      f" on PR {pr_id[:8]}"
                      + (f", covering tip {tip}" if tip else ""))
            body = str(verdict.body or "").strip()
            if body:
                result += f"\n\n{body}"
            self.board.approve_guard(task_id, verdict=anchor.event_id)
            if self.board.complete(
                    task_id, author="ngit", result=result,
                    comment=f"Approved by comment {anchor.event_id or '(unknown)'} on"
                            f" PR {pr_id[:8]}"
                            + (f" at {tip}" if tip else "")
                            + ". The merge is the operator's."):
                return APPLIED_APPROVED, True
            return "", False
        if anchor.label == CHANGES_REQUESTED:
            return self._fix_card(pr_id, card, verdict, anchor, detail, tip=tip, link=link,
                                  report=report)
        return "", False

    def _fix_card(self, pr_id: str, card: dict[str, Any], verdict: Verdict,
                  anchor: VerdictAnchor, detail: dict[str, Any], *, tip: str,
                  link: Optional[dict[str, Any]] = None,
                  report: "Report | ReconcileReport | None" = None) -> tuple[str, bool]:
        """Open the one card a changes-requested verdict asks for, or find the one it has.

        Keyed on the verdict event (`Board.fix_key`), so the idempotency is the statement
        that queued the work: a re-read of one verdict lands on its card, and a second review
        of the same PR -- the fix pushed, reviewed again, changes asked for again -- is a
        second statement and earns a second card.

        Ownership decides whether this instance queues anything at all: the fix belongs to
        the queue that can push to the PR's branch, so a PR authored outside `ngit.owns` is
        left to its author, and the pass says once that it skipped it. Nothing here merges
        or reviews: the strongest thing a verdict does is put work in the queue.
        """
        if not anchor.event_id:
            # No event id, no key: a card that cannot be idempotent is worse than none.
            if report is not None:
                report.notes.append(
                    f"fix for PR {pr_id[:8]}: the verdict names no event, so nothing was"
                    " queued")
            return "", False
        author = as_hex(str(detail.get("author") or ""))
        if self.owns and author not in self.owns:
            if report is not None:
                note = (f"fix for PR {pr_id[:8]}: changes requested, and the PR's author"
                        f" ({npub_of(author) if author else 'unknown'}) is not one this"
                        " instance speaks for, so no card was queued")
                if str(detail.get("fix_skipped") or "") != anchor.event_id:
                    # Once per verdict, not once per poll: the PR stays open, the verdict
                    # stays in force, and a note every ten minutes is noise in a cron log.
                    report.notes.append(note)
                    detail["fix_skipped"] = anchor.event_id
                    if link is not None:
                        self._save_detail(link, detail,
                                          task_id=str(card.get("id") or ""))
                log.info("ngit: %s", note)
            return "", False
        assignee = (self.config.review_fix_assignee or self.config.assignee or "").strip()
        if not assignee:
            if report is not None:
                report.notes.append(
                    f"fix for PR {pr_id[:8]}: no ngit.assignee (or review_fix_assignee) to"
                    " dispatch it to, so no card was queued")
            return "", False
        key = fix_key(pr_id, anchor.event_id)
        if self._fix_queued(pr_id, anchor.event_id) is not None:
            return APPLIED_CHANGES, False
        findings = str(verdict.body or "").strip() or (
            f"The verdict comment {anchor.event_id} on PR {pr_id[:8]} asks for changes;"
            " read it on the PR.")
        pr = pr_from_note(pr_id, detail, tip=tip)
        task_id = self.board.create(
            title=fix_title(pr_id, str(detail.get("subject") or "")),
            body=fix_body(pr, self.target, tip=tip, findings=findings,
                          event_id=anchor.event_id,
                          review_task=str(card.get("id") or "")),
            assignee=assignee, status="ready", idempotency_key=key,
            anchor=self.anchor, priority=self.config.priority)
        if report is not None:
            report.notes.append(
                f"fix card {task_id} for PR {pr_id[:8]}: changes requested by comment"
                f" {anchor.event_id[:8]}, queued for {assignee}")
        log.info("ngit: fix card %s for PR %s (verdict %s)", task_id, pr_id[:8],
                 anchor.event_id[:8])
        return APPLIED_CHANGES, True

    def _fix_queued(self, pr_id: str, event_id: str) -> Optional[str]:
        """The card this verdict event already queued, or None.

        The consequence is the fix card and the fix card is keyed on the verdict event, so
        asking the board is asking whether anything was written. That is what makes a second
        pass over one verdict, and a reconcile of a card parked before the rule, quiet.
        """
        if not event_id:
            return None
        found = self.board.by_idempotency(fix_key(pr_id, event_id))
        return str(found["id"]) if found is not None else None

    def _review_brief(self, task: Optional[dict[str, Any]], note: Mapping[str, Any], *,
                      pr_id: str, tip: str = "") -> str:
        """The review brief for a card this bridge wrote, or "" for one it did not.

        The body is the instruction the next worker reads, so it follows the work: a fix
        round replaces the review brief, and a revision puts it back for the new tip. A
        re-review a person filed under the brief's own title has a body of theirs, and
        replacing it would be the bridge editing someone else's instruction.

        A revision or a pushed fix reopens a card that has already had a review, so the
        brief it gets carries that review: what was decided, over which tip, in whose
        words. The card is the PR's for its whole life, which is exactly why the second
        reviewer can be told what the first one found.
        """
        if task is None or not str(task.get("idempotency_key") or "").startswith("ngit:pr:"):
            return ""
        history = self._review_history(task, note, tip=tip)
        return review_body(pr_from_note(pr_id, note, tip=tip), self.target,
                           history=history, task_id=str(task.get("id") or ""))

    def _review_history(self, task: Mapping[str, Any], note: Mapping[str, Any], *,
                        tip: str = "") -> ReviewHistory:
        """What this PR decided before this pass, from the row's log and the card's thread.

        The link row is the bridge's own record of every verdict it has read, each with the
        tip that was current when it read it; the card's comments carry the revision note
        and the author's reply saying where the fix left the branch. Both are bounded -- the
        newest five verdicts and the newest three comments -- so a PR that has been round
        the loop ten times still gets a brief, and the brief says how much it left out.
        """
        logged: list[EarlierVerdict] = []
        for row in note.get("verdicts") or ():
            if isinstance(row, Mapping):
                verdict = EarlierVerdict.from_detail(row)
                if verdict.event_id:
                    logged.append(verdict)
        newest = list(reversed(logged))[:HISTORY_VERDICTS]
        omitted = int(note.get("verdicts_dropped") or 0) + max(0, len(logged) - len(newest))
        revision: Mapping[str, Any] = {}
        moves = [move for move in (note.get("tips") or ()) if isinstance(move, Mapping)]
        if moves:
            revision = dict(moves[-1])
        elif tip and tip != str(note.get("commit") or ""):
            # A tip this pass knows and the row never logged a move for (a row from before
            # the log existed): the tip itself is the news, the time is the row's.
            revision = {"tip": tip, "at": int(note.get("tip_at") or 0)}
        notes: tuple[Mapping[str, Any], ...] = ()
        try:
            comments = self.board.comments(str(task.get("id") or ""))
        except sqlite3.Error:
            # The brief is the point of the reopen; a thread that cannot be read costs it
            # the quotes, not the card.
            comments = []
        notes = tuple(comments[-HISTORY_CARD_NOTES:])
        return ReviewHistory(verdicts=tuple(newest), revision=revision, notes=notes,
                             omitted=omitted)

    def _remember_verdicts(self, detail: dict[str, Any], verdicts: Sequence[Verdict], *,
                           tip: str = "", tip_at: int = 0) -> None:
        """Append the verdicts this read carried to the row's log, oldest first.

        A verdict comment stays on the PR, but the **tip it was given for** is the bridge's
        own knowledge: the comment rarely names the commit, and the review that has to know
        is written after the tip has moved. Bounded, because a PR whose thread is a long
        argument must not grow the row without limit; a trimmed log counts what it dropped
        so the brief can say so rather than pretend it is the whole history.
        """
        rows = [EarlierVerdict.from_detail(row) for row in (detail.get("verdicts") or ())
                if isinstance(row, Mapping)]
        seen = {row.event_id for row in rows if row.event_id}
        stored = [row for row in rows if row.event_id]
        added = 0
        for verdict in reversed(list(verdicts)):   # the read is newest first; the log is not
            if not verdict.event_id or verdict.event_id in seen:
                continue
            stored.append(EarlierVerdict(
                label=verdict.label, event_id=verdict.event_id,
                created_at=verdict.created_at, author=verdict.author,
                tip=tip_covered(detail, verdict.created_at, tip=tip, tip_at=tip_at),
                findings=(verdict.body or "")[:HISTORY_EXCERPT]))
            seen.add(verdict.event_id)
            added += 1
        if not added:
            return
        if len(stored) > VERDICT_LOG:
            detail["verdicts_dropped"] = (int(detail.get("verdicts_dropped") or 0)
                                          + len(stored) - VERDICT_LOG)
        detail["verdicts"] = [row.as_detail() for row in stored[-VERDICT_LOG:]]

    @staticmethod
    def _remember_tip(detail: dict[str, Any], *, previous: str, tip: str, at: int,
                      event: str = "") -> None:
        """Record one move of the branch's tip, so an older verdict can be placed on it.

        The row's `tip` is only ever the newest; without the moves, a verdict given for a
        commit two revisions back can only be reported as "over some earlier tip", which is
        the one thing a re-review's brief exists to be exact about.
        """
        moves = [dict(move) for move in (detail.get("tips") or ()) if isinstance(move, Mapping)]
        if moves and str(moves[-1].get("tip") or "") == tip and int(moves[-1].get("at") or 0) == at:
            return
        moves.append({"was": previous, "tip": tip, "at": int(at or 0), "event": event})
        detail["tips"] = moves[-TIP_LOG:]

    def _read_labels(self, pr_ids: Sequence[str], report: Report) -> ReadState:
        """One relay read for the whole pass, or the reason there is none."""
        if self.state is None:
            return ReadState()
        try:
            state = self.state(list(pr_ids))
        except Exception as exc:  # noqa: BLE001 - a reader may raise; the pass may not die
            report.prs["label_errors"] += 1
            report.errors.append(f"label read: {type(exc).__name__}: {exc}"[:200])
            return ReadState()
        for problem in state.errors:
            report.prs["label_errors"] += 1
            report.errors.append(f"label read: {problem}"[:200])
        return state

    def _one_review_state(self, pr_id: str, link: dict[str, Any],
                          detail: dict[str, Any], tips: dict[str, tuple[str, int]],
                          reads: ReadState, report: Report, *, merged: bool) -> None:
        """One PR: what its verdict does to its card, then what it does to the PR's label.

        The verdict comes from the PR root, and so does the label set: `read.labels` is what
        the relays say the PR currently carries, including anything an earlier writer left.
        Everything not in the desired set is retracted by the same call that publishes the
        label that belongs there, which is what makes one pass enough to correct a PR.
        """
        tip, tip_at = tips.get(pr_id, (str(detail.get("tip") or ""),
                                      int(detail.get("tip_at") or 0)))
        detail["tip"], detail["tip_at"] = tip, tip_at
        task_id = self._review_anchor(link)
        card = self.board.task(task_id) if task_id else None
        if card is not None and str(card.get("status") or "") == "archived":
            card = None
        read = reads.prs.get(pr_id)
        if read is None:
            # No answer for this PR (a reader failure, or none configured). A label states
            # a verdict, and without the verdict the only safe thing to say is nothing: the
            # row keeps what readers already see and the next pass asks again.
            report.notes.append(
                f"review state {pr_id[:8]}: no verdict could be read;"
                " the label is left as it is and no card is touched")
            self._save_detail(link, detail, task_id=task_id)
            return
        verdict = read.verdict
        history = read.history or ((verdict,) if verdict is not None else ())
        if history:
            # Before the unreadable check: a verdict the parser cannot read is still part
            # of the history a re-review has to be told about.
            self._remember_verdicts(detail, history, tip=tip, tip_at=tip_at)
        if verdict is not None and not verdict.readable:
            report.notes.append(
                f"review state {pr_id[:8]}: the newest verdict (event {verdict.event_id or '?'}"
                f" on {verdict.relay or 'a relay'}) states a verdict that cannot be read;"
                " the label is left as it is and no card is touched")
            self._save_detail(link, detail, task_id=task_id)
            return
        if read.disagreement():
            report.notes.append(
                f"label {pr_id[:8]}: relays disagreed ({read.disagreement()});"
                " the newest verdict won")
        anchor = anchor_verdict(detail, verdict, tip=tip, tip_at=tip_at)
        if anchor is None:
            # No verdict on the PR (or none any more). An anchor no event backs must not
            # decide a label: the next pass reads the root again and starts from there.
            for key in ANCHOR_KEYS:
                detail.pop(key, None)
        else:
            detail.update(anchor_detail(anchor))
        # `labelled` means "a verdict label is on the PR that this read cannot explain": the
        # pass must not rewrite it from a verdict it did not see. A queue word is not that
        # -- the queue state is derivable -- and a legacy label this key signed is its own
        # to correct.
        foreign_verdict = any(
            label.value in VERDICT_LABELS
            and as_hex(label.author) != as_hex(self.self_npub)
            for label in read.labels)
        desired = review_labels(verdict=anchor, review_card=card is not None, tip=tip,
                                tip_at=tip_at, labelled=foreign_verdict,
                                merged=merged)
        if anchor is not None and verdict is not None and card is not None \
                and tuple(desired or ()) == (anchor.label,):
            # The verdict is in force: it decided the label, so it decides the card too.
            outcome, wrote = self._apply_verdict(pr_id, card, verdict, anchor, detail,
                                                 link=link, report=report)
            if outcome == APPLIED_APPROVED and wrote:
                report.prs["approved"] += 1
                report.notes.append(
                    f"card {card.get('id')} for PR {pr_id[:8]}: approved, and finished")
            elif outcome == APPLIED_CHANGES and wrote:
                # The note naming the new card is the fix writer's: it knows the id and the
                # profile, and it is the only pass that creates one.
                report.prs["changes"] += 1
                log.info("ngit: PR %s changes requested; the fix is its own card", pr_id[:8])
        # A None state is "leave the PR's label as it is": a merged PR keeps the word it was
        # decided on, and a PR the pass has labelled but cannot read a verdict for keeps it
        # rather than being rewritten from a read that did not happen. The bridge can still
        # tidy its own duplicates -- a second copy of its own word says nothing new -- but it
        # does not publish a queue state it does not know.
        unknown_state = desired is None
        if unknown_state and merged:
            self._save_detail(link, detail, task_id=task_id)
            return
        if not unknown_state:
            # Two writers, two halves. A verdict label belongs to the review key, and the
            # publisher wrote it with the comment; this only finishes one that did not land.
            # A queue label belongs to the bridge, and the bridge retracts only its own
            # events: a reviewer's `approved` and a maintainer's label are signatures it
            # cannot remove.
            if desired and desired[0] in VERDICT_LABELS:
                if not self._ensure_verdict_label(pr_id, verdict, desired[0], tip, read,
                                                  report):
                    # The verdict is in force but its public word is not: leave the labels
                    # exactly as they are. Retracting the bridge's `review-required` here
                    # would leave the PR with no label at all -- the half-act this split
                    # exists to prevent.
                    report.notes.append(
                        f"label {pr_id[:8]}: left as it is; the verdict is {desired[0]} but"
                        " no reviewer-signed label could be published")
                    self._save_detail(link, detail, task_id=task_id)
                    return
            elif reviewer_word(verdict=anchor, tip=tip, tip_at=tip_at,
                               claiming=self._review_claiming(card),
                               merged=merged) == REVIEWING:
                # The reviewer's claim on this review: a card claimed on the board and
                # running puts `reviewing` on the PR, naming the tip it is reading. The
                # verdict, when it lands, replaces it in the same column.
                if not self._ensure_reviewing_label(pr_id, tip, read, report):
                    report.notes.append(
                        f"label {pr_id[:8]}: left as it is; a review is running but no"
                        " reviewer-signed `reviewing` label could be published")
                    self._save_detail(link, detail, task_id=task_id)
                    return
            else:
                # No reviewer word is in force and no review is claimed: a `reviewing` a
                # crashed claim or an abandoned card left behind is retracted here.
                self._drop_reviewing_label(pr_id, read, report)

        def record_state() -> None:
            """Remember what readers now see; a failed publish leaves the old words."""
            if unknown_state or not self.config.labels:
                return
            detail["label"] = list(desired or ())
            if desired and read.relay:
                detail["label_relay"] = read.relay
            else:
                detail.pop("label_relay", None)

        labeler = self._labeler()
        if labeler is None:
            # Nothing to publish, but the read still happened: the anchor and the verdict
            # history are what the next pass, and a re-review's brief, decide from.
            record_state()
            self._save_detail(link, detail, task_id=task_id)
            return
        if not self.self_npub:
            report.notes.append(
                f"label {pr_id[:8]}: no gateway key to sign a queue label with;"
                " the verdict labels are unchanged")
            record_state()
            self._save_detail(link, detail, task_id=task_id)
            return
        bridge_desired = (tuple(desired) if desired and desired[0] in QUEUE_LABELS else ())
        if unknown_state:
            # Keep the newest queue word this key already has, and retire its duplicates.
            mine = [item for item in read.labels
                    if as_hex(item.author) == as_hex(self.self_npub)
                    and item.value in QUEUE_LABELS]
            if mine:
                newest = max(mine, key=lambda item: (item.created_at, item.event_id))
                bridge_desired = (newest.value,)
        # One label per writer, and the relays decide which event carries it. The row says
        # what this writer published last: a second event carrying the same word is invisible
        # to a value test, so the survivor is chosen first and every other event by this key
        # goes. `reconcile_labels` never returns another signer's event to retract.
        row_events = [str(event) for event in (detail.get("label_events") or ()) if event]
        keep, superseded = reconcile_labels(read.labels, bridge_desired, row_events,
                                            author=self.self_npub)
        add = bridge_desired if bridge_desired and keep is None else ()
        retract = [label.event_id for label in superseded]
        if not add and not retract:
            record_state()
            self._save_detail(link, detail, task_id=task_id)
            return
        try:
            result = labeler(pr_id, self.target.address, add, retract)
        except Exception as exc:  # noqa: BLE001 - a publisher may raise; the pass may not die
            report.prs["label_errors"] += 1
            report.errors.append(f"label {pr_id[:8]}: {type(exc).__name__}: {exc}"[:200])
            return
        if not result.ok:
            # Nothing was published, so the link still says what readers see: the next poll
            # tries again rather than believing a label that never landed. `label_pending`
            # is what keeps that promise when the PR's own events are no longer in the poll.
            report.prs["label_errors"] += 1
            report.errors.append(
                f"label {pr_id[:8]} ({', '.join(bridge_desired) or 'none'}):"
                f" {result.error}"[:200])
            detail["label_pending"] = list(bridge_desired)
            self._save_detail(link, detail, task_id=task_id)
            return
        detail["label_events"] = []
        if add:
            detail["label_events"] = list(result.events)
        elif keep is not None:
            # A correction pass: the event that stayed is the label, and the row names it so
            # the next pass keeps choosing the same one.
            detail["label_events"] = [keep.event_id]
        record_state()
        if add:
            report.prs["labels"] += 1
            log.info("ngit: PR %s labelled %s", pr_id[:8], ", ".join(bridge_desired))
            where = f" from {read.relay}" if read.relay else ""
            report.notes.append(f"label {pr_id[:8]}: {', '.join(bridge_desired)}{where}")
        elif bridge_desired:
            # The queue label was live and stayed; the pass only took a duplicate -- or a
            # leftover of its own -- off the PR.
            report.notes.append(
                f"label {pr_id[:8]}: {', '.join(bridge_desired)}; retracted {len(retract)}"
                " other live label event(s)")
        else:
            report.notes.append(
                f"label {pr_id[:8]}: removed {len(retract)} of the bridge's own label(s)")
        detail.pop("label_pending", None)
        if not result.retracted:
            report.notes.append(
                f"label {pr_id[:8]}: the superseded label could not be retracted"
                f" ({result.error}); a reader may see both")
        self._save_detail(link, detail, task_id=task_id)

    def _review_claiming(self, card: Optional[Mapping[str, Any]]) -> bool:
        """Whether a review card is claimed and running for the PR right now."""
        if not card:
            return False
        if str(card.get("status") or "") != "running":
            return False
        return self._claim_live(card)

    def _ensure_reviewing_label(self, pr_id: str, tip: str, read: "PrRead",
                                report: Report) -> bool:
        """Publish the reviewer's claim label: `reviewing`, naming the tip being read.

        Signed with the review role's key, never the bridge's -- the claim is a reviewer's
        statement and the same key signs the verdict that replaces it. The content carries
        the tip, so a retry is idempotent and a claim on a moved revision is a new event
        rather than a stale one re-used.
        """
        if self.verdicts is None or not self.config.labels:
            return False
        review_key = as_hex(getattr(self.verdicts, "pubkey", "") or "")
        if not review_key:
            return False
        expected = label_event(pr_id=pr_id, address=self.target.address, label=REVIEWING,
                               tip=tip)["content"]
        if any(as_hex(item.author) == review_key and item.value == REVIEWING
               and item.content == expected for item in read.labels):
            return True
        ensure = getattr(self.verdicts, "ensure_label", None)
        if ensure is None:
            return False
        try:
            event_id, error = ensure(pr_id, label=REVIEWING, tip=tip,
                                     address=self.target.address)
        except Exception as exc:  # noqa: BLE001 - a publisher may raise; the pass may not die
            report.prs["label_errors"] += 1
            report.errors.append(f"review label {pr_id[:8]}: {type(exc).__name__}: {exc}"[:200])
            return False
        if error and not event_id:
            report.prs["label_errors"] += 1
            report.errors.append(f"review label {pr_id[:8]} ({REVIEWING}): {error}"[:200])
            return False
        if event_id:
            report.prs["review_labels"] += 1
            report.notes.append(
                f"label {pr_id[:8]}: {REVIEWING}, signed by the reviewer"
                + (f" for tip {tip[:12]}" if tip else ""))
        if error:
            report.notes.append(f"label {pr_id[:8]}: {error}")
        return bool(event_id)

    def _drop_reviewing_label(self, pr_id: str, read: "PrRead", report: Report) -> None:
        """Retract the reviewer's `reviewing` when no review is claimed and no verdict won.

        Only the claim goes: a verdict label is the record of a review that happened, and is
        the reviewer's to replace with its next word rather than the bridge's to erase.
        """
        if self.verdicts is None or not self.config.labels:
            return
        review_key = as_hex(getattr(self.verdicts, "pubkey", "") or "")
        if not review_key:
            return
        if not any(as_hex(item.author) == review_key and item.value == REVIEWING
                   for item in read.labels):
            return
        clear = getattr(self.verdicts, "clear_label", None)
        if clear is None:
            return
        try:
            ok, error = clear(pr_id, label=REVIEWING, address=self.target.address)
        except Exception as exc:  # noqa: BLE001 - reported, never fatal
            report.prs["label_errors"] += 1
            report.errors.append(
                f"review label {pr_id[:8]} ({REVIEWING}): {type(exc).__name__}: {exc}"[:200])
            return
        if error or not ok:
            report.prs["label_errors"] += 1
            report.errors.append(
                f"review label {pr_id[:8]} ({REVIEWING}): "
                f"{error or 'could not retract the claim'}"[:200])
            return
        report.prs["review_labels"] += 1
        report.notes.append(
            f"label {pr_id[:8]}: retracted the reviewer's `{REVIEWING}` label"
            " (no review is running)")

    def _ensure_verdict_label(self, pr_id: str, verdict: Optional[Verdict], label: str,
                              tip: str, read: "PrRead", report: Report) -> bool:
        """Finish the reviewer's half of an approval whose label did not land.

        The publisher writes comment and label together; this runs when the comment is on
        the PR and the label is not -- a relay that took one and refused the other, or an
        approval published before this split existed. It only ever signs with the review
        role's key, and only for a verdict that key itself signed. A maintainer's approval
        is the maintainer's to label: the bridge reports a missing or disagreeing label
        rather than putting the reviewer's name on someone else's word.

        Returns whether the verdict's public word is on the PR (or is the signer's to place).
        False is what makes the caller leave every label alone rather than retire the queue
        word for an approval that would then have no label of its own.
        """
        if self.verdicts is None or not self.config.labels:
            return False
        review_key = as_hex(getattr(self.verdicts, "pubkey", "") or "")
        if not review_key:
            return False
        author = as_hex(verdict.author) if verdict is not None else ""
        if author != review_key:
            newest = newest_label(read.labels)
            if newest is None:
                report.notes.append(
                    f"label {pr_id[:8]}: the verdict is {label} from {npub_of(author)},"
                    " and no label states it; the bridge does not sign one for its signer")
            elif newest.label != label:
                report.notes.append(
                    f"label {pr_id[:8]}: the newest label says {newest.label}, the newest"
                    f" verdict says {label}; the label's signer decides its own word")
            # The verdict is the signer's, and so is its label: a maintainer's comment
            # permits the merge without one, and the bridge does not invent a label in
            # their name.
            return True
        expected = label_event(pr_id=pr_id, address=self.target.address, label=label,
                               tip=tip)["content"]
        if any(as_hex(item.author) == review_key and item.value == label
               and item.content == expected for item in read.labels):
            return True
        ensure = getattr(self.verdicts, "ensure_label", None)
        if ensure is None:
            return False
        try:
            event_id, error = ensure(pr_id, label=label, tip=tip,
                                     address=self.target.address)
        except Exception as exc:  # noqa: BLE001 - a publisher may raise; the pass may not die
            report.prs["label_errors"] += 1
            report.errors.append(
                f"review label {pr_id[:8]}: {type(exc).__name__}: {exc}"[:200])
            return False
        if error and not event_id:
            report.prs["label_errors"] += 1
            report.errors.append(f"review label {pr_id[:8]} ({label}): {error}"[:200])
            return False
        if event_id:
            report.prs["review_labels"] += 1
            report.notes.append(
                f"label {pr_id[:8]}: {label}, signed by the reviewer"
                + (f" for tip {tip[:12]}" if tip else ""))
        if error:
            report.notes.append(f"label {pr_id[:8]}: {error}")
        return bool(event_id)

    def _save_detail(self, link: dict[str, Any], detail: dict[str, Any], *,
                     task_id: str = "") -> None:
        """Write the link's note, and the task it anchors to, when either changed.

        A poll with no news writes nothing. The task id is written when the anchor moved: a
        review card the bridge did not make becomes the PR's review task as soon as a label
        pass has read it, so the row names the task whose verdict is in force -- and the one
        a merge completes.
        """
        repoint = bool(task_id) and task_id != str(link.get("task_id") or "")
        if not repoint and (json.dumps(detail, sort_keys=True)
                            == json.dumps(_detail(link), sort_keys=True)):
            return
        self.store.ngit_link_save(self.target.key, KIND_PR, str(link.get("source_id") or ""),
                                  state=str(link.get("state") or "pending"),
                                  task_id=task_id or None, detail=detail)

    def _since(self, override: int | None) -> int:
        """Where this poll starts reading.

        A cursor that was deleted is a reset, not a first run: starting from the lookback
        floor would announce a week of PRs the channel never heard about, one burst per
        poll. A reset starts from now -- the bridge narrates what it watches, and it starts
        watching now. A repo it has never read keeps the configured floor, which is what an
        operator asking for history gets.
        """
        if override is not None:
            return max(0, int(override))
        stored = self.store.ngit_cursor(self.target.key, "prs")
        if stored and str(stored).isdigit():
            return int(stored)
        now = int(self._now())
        if self.store.ngit_watched(self.target.key):
            return max(0, now - CURSOR_OVERLAP_S)
        hours = max(0, int(self.config.lookback_hours or 0))
        return max(0, now - hours * 3600) if hours else 0

    # -- the queue -------------------------------------------------------

    def _enqueue(self, kind: int, source_id: str, notice: str, text: str) -> bool:
        """Write a notice down before it is sent.

        A merge supersedes a review line that has not gone out yet: telling the channel a PR
        is ready for review after it has already merged is noise, and the review line never
        landed, so nothing is being hidden. A close supersedes it for the same reason, and an
        issue's resolution supersedes whatever was waiting to be said about that issue.

        A target with no conversation (`ngit.repositories`: a checkout watched without a
        channel) has nowhere to post. The card on its board is the whole record, so nothing
        is queued -- and the link is written `signalled`, never `pending`, because a pending
        row is a promise of a delivery that this target can never make.
        """
        if not str(self.target.conversation or "").strip():
            if not getattr(self, "_no_channel_noted", False):
                self._no_channel_noted = True
                log.info("ngit: %s has no channel: notices are not queued (the board is the"
                         " record)", self.target.key)
            return False
        if notice in ("merged", "closed", "resolved"):
            self.store.ngit_notice_drop(self.target.key, source_id)
        return self.store.ngit_notice_put(
            self.target.key, kind, source_id, notice,
            conversation=self.target.conversation, text=text)

    def _requeue_stranded(self, report: Report) -> None:
        """Make a notice again for a PR whose link says `pending` and whose queue row is gone.

        `pending` is a promise that the queue holds the notice. If a pass died between
        writing the link and queueing the notice, nothing does -- and because the cursor
        already moved past that PR, no later poll would see it. The link's own note has
        everything the message needs.
        """
        for link in self.store.ngit_stranded(self.target.key, KIND_PR):
            note = _detail(link)
            subject = str(note.get("subject") or "")
            if not subject:
                continue
            pr = PullRequest(id=str(link["source_id"]), author=str(note.get("author") or ""),
                             subject=subject, branch=str(note.get("branch") or ""),
                             nevent=str(note.get("nevent") or ""))
            if self._enqueue(KIND_PR, pr.id, "ready", ready_message(pr)):
                log.warning("ngit: requeued a notice for PR %s that had none", pr.id[:12])
                report.notes.append(f"requeued a notice for PR {pr.id[:12]}")

    def _release_folds_off_closed_roots(self, report: Report, *,
                                        applied: Mapping[str, Merge],
                                        closed: Mapping[str, Closed]) -> None:
        """Undo a fold whose root was closed: the alias is the live proposal now.

        A fold is a claim about live work and lasts only while the root can carry it. The
        supersede is the case it exists for: an author closes a root that named the wrong
        commit and republishes the branch, leaving the clean proposal folded onto a root
        that will never have a card. A `skipped:` row is terminal -- no walk owns it -- so
        without this the PR stays open on the relay, mergeable, and invisible: no card, no
        reader, no verdict. (The other half, a close and a republish reaching one poll, the
        fold refuses itself; this is the pass after.)

        Only a *close* releases: a merge is the work landing, and a duplicate that outlived
        it is history, not a proposal to queue. The row's own note carries what the card and
        the notice need -- subject, branch, author, tip -- so the heal does not depend on the
        poll still carrying the event. It runs before the poll's own walk, so the row it
        rewrites is the row that walk then sees: a link with a task, nothing to announce
        twice. A deployment with reviews off makes no card, so the release would only trade
        one silence for another: it does nothing.

        The alias has to be live too. A close this pass carries for the alias itself, or an
        applied answer (`applied`, which includes what the checkout found on the branch),
        means the proposal is finished in its own right: releasing it would announce a card
        for something the same pass is about to close, and leave a `ready` line in the
        channel for a proposal its author had just withdrawn.
        """
        if not self.config.reviews:
            return
        for link in self.store.ngit_links(self.target.key, KIND_PR):
            if not is_skipped(link):
                continue
            root_id = folded_into(link)
            if not root_id:
                continue
            source = str(link["source_id"])
            if source in closed or source in applied:
                continue
            note = _detail(link)
            if note.get("merge"):
                continue
            root = self.store.ngit_link(self.target.key, KIND_PR, root_id)
            if root is not None and str(root.get("state") or "") != "closed":
                continue
            pr = pr_from_note(source, note, tip=str(note.get("commit") or ""))
            if not pr.subject or not pr.author:
                continue
            trusted = self._pr_author_trusted(pr.author)
            task_id, problem = self._review_task(pr, report, dry_run=False, trusted=trusted)
            detail = {key: value for key, value in note.items()
                      if key not in ("folded_into", "folded_at")}
            detail.update(pr_detail(pr, task_error=problem))
            if trusted:
                text = ready_message(pr, review_task=task_id, problem=problem)
                notice = "ready"
            else:
                report.prs["held"] += 1
                text = pr_question_message(pr, task_id, self.target, self.config.assignee)
                notice = "question"
            # The queue decides the row's state, not the target's shape: `pending` promises a
            # delivery, and a deployment can have nowhere to post, or a line for this PR that
            # went out long ago under a version that treated the alias as a root. A row left
            # `pending` with nothing queued is stranded in the other direction -- the walk
            # that heals a lost queue entry retries it for ever, and every pass reports it.
            queued = self._enqueue(KIND_PR, pr.id, notice, text)
            self.store.ngit_link_save(
                self.target.key, KIND_PR, pr.id,
                state="pending" if queued else "signalled",
                task_id=task_id or None, board=self.target.board, detail=detail)
            log.warning("ngit: PR %s was folded onto %s, which is closed; read as its"
                        " own proposal and queued for review", pr.id[:8], root_id[:8])
            report.notes.append(
                f"PR {pr.id[:8]} was folded onto {root_id[:8]}, which is closed: read as"
                " its own proposal and queued for review")

    def _deliver(self, report: Report, *, dry_run: bool) -> None:
        """Hand the queue to the daemon and say how many notices are still waiting.

        The count is what "pending" means in the report: notices the channel has not been
        told about yet, which the next pass will try again.
        """
        repo = self.target.key
        if not dry_run:
            if self.notify is None:
                report.delivery_failed("no channel notifier configured")
            else:
                self._drain(report, self.notify)
        report.prs["pending"] = self.store.ngit_notice_count(repo, kind=KIND_PR)

    def _drain(self, report: Report, notify: Notifier) -> None:
        """One notice at a time, in the order they were decided.

        A daemon that does not answer stops the drain. It has already ignored one notice for
        the whole timeout, so the rest are safer queued than each costing another timeout;
        the pass reports how many are waiting, and the next one tries again. A refusal stops
        it too, because it will be refused the same way, and the operator needs one error
        rather than one per notice.

        Each attempt carries the notice row's own id as its idempotency key, so a retry is
        the same message to the daemon -- and a notice queued again after a task was
        recreated is a different one.
        """
        repo = self.target.key
        for row in self.store.ngit_notice_due(repo, max(1, int(self.config.max_prs or 1))):
            key = f"ngit:{row['id']}:{str(row['source_id'])[:12]}:{row['notice']}"
            try:
                notify(row["conversation"], row["text"], key)
            except NotifyBusy as exc:
                self.store.ngit_notice_failed(repo, row["source_id"], row["notice"], str(exc))
                report.delivery_pending(str(exc))
                break
            except NotifyError as exc:
                self.store.ngit_notice_failed(repo, row["source_id"], row["notice"], str(exc))
                report.delivery_failed(str(exc))
                break
            state = notice_state(row["kind"], row["notice"])
            self.store.ngit_notice_sent(repo, row["kind"], row["source_id"], row["notice"],
                                        state=state)
            report.posted += 1
            if int(row["kind"]) == KIND_PR and state:
                report.prs[state if state in ("merged", "closed") else "signalled"] += 1


def _guard_covers_tip(held: Mapping[str, Any], tip: str) -> bool:
    """Whether a terminal guard still means what it says for the PR's current tip.

    `applied` and `closed` are final however the feed moves: a PR does not un-merge, and a
    closed proposal is not revived by a late event. `approved` is final only for the tip the
    reviewer saw. That is the one terminal state that *released* the refusal trigger, and the
    one a revision exists to make stale -- `_revisions` reopens the card for a newer tip
    precisely because the old approval does not cover it. Keeping the row `approved` there
    would leave the reopened card with no trigger and no approval over the tip a worker's
    completion would claim. The caller re-arms the guard at the new tip instead.
    """
    state = str(held.get("state") or "")
    if state not in TERMINAL_GUARD_STATES:
        return False
    if state != ngit_guard.APPROVED:
        return True
    return str(held.get("tip") or "") == str(tip or "")
