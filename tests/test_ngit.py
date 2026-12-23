"""The ngit bridge: issues as work, PRs announced, and the things that must not happen.

Placeholders only: keys, channel ids, repo names and board slugs here are invented.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import nostr_sdk as sdk
import pytest

from git_sandbox import git as sandbox_git
from hermes_nostr_gateway import (
    cli,
    kanban,
    ngit,
    ngit_config,
    ngit_fold,
    ngit_labels,
    ngit_pass,
    ngit_report,
    ngit_verdict,
    pr_status,
)
from hermes_nostr_gateway import roles as roles_mod
from hermes_nostr_gateway.applied import Evidence
from hermes_nostr_gateway.control import ControlConfig, as_hex
from hermes_nostr_gateway.kanban import Anchor, Board
from hermes_nostr_gateway.roles import Role
from hermes_nostr_gateway.store import Store

COMMUNITY = "ab" * 32
CHANNEL = "cd" * 32
REPO_OWNER = "ee" * 32
ADDRESS = f"30617:{REPO_OWNER}:example-repo"
BOARD = "example-board"
PROJECT = "example-project"
TRUSTED_HEX = "11" * 32
STRANGER_HEX = "22" * 32
OTHER_HEX = "33" * 32
SELF_HEX = "44" * 32
REVIEW_HEX = "55" * 32
DEPS_HEX = "66" * 32
CHANNEL_ID = "cd" * 32


def npub(hex_key: str) -> str:
    return ngit_fold.npub_of(hex_key)


def event_id(seed: str) -> str:
    return (seed * 64)[:64]


def nevent(hex_id: str, kind: int = ngit_fold.KIND_ISSUE, author: str = REPO_OWNER) -> str:
    return ngit_fold.nevent_of({"id": hex_id, "pubkey": author, "kind": kind})


def make_issue(seed: str, *, author: str = TRUSTED_HEX, subject: str = "Fix the thing",
               body: str = "It is broken.", comments: tuple = (),
               status: str = "open") -> ngit_fold.Issue:
    identifier = event_id(seed)
    return ngit_fold.Issue(id=nevent(identifier), hex=identifier, author=npub(author),
                      subject=subject, body=body, comments=comments,
                      comment_count=len(comments), status=status)


def make_comment(seed: str, *, author: str = TRUSTED_HEX, body: str = "Same here.",
                 created_at: int = 1) -> ngit_fold.Comment:
    identifier = event_id(seed)
    return ngit_fold.Comment(id=nevent(identifier, kind=ngit_fold.KIND_COMMENT),
                        hex=identifier, author=npub(author), body=body,
                        created_at=created_at)


def make_pr(seed: str, *, author: str = TRUSTED_HEX, subject: str = "Add a widget",
            branch: str = "pr/widget", created_at: int = 1000,
            commit: str = "") -> ngit_fold.PullRequest:
    identifier = event_id(seed)
    return ngit_fold.PullRequest(id=identifier, author=npub(author), subject=subject,
                            branch=branch, created_at=created_at, commit=commit,
                            nevent=nevent(identifier, kind=ngit_fold.KIND_PR, author=author))


def bridge_config(**kwargs) -> ngit_config.BridgeConfig:
    """A BridgeConfig with the allowlists these fixtures assume, unless a test overrides."""
    kwargs.setdefault("maintainers", (TRUSTED_HEX,))
    kwargs.setdefault("reviewers", (TRUSTED_HEX, REVIEW_HEX))
    return ngit_config.BridgeConfig(**kwargs)


BOARD_SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT,
    status TEXT NOT NULL, priority INTEGER DEFAULT 0, created_by TEXT,
    created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch', workspace_path TEXT,
    branch_name TEXT, project_id TEXT, claim_lock TEXT, claim_expires INTEGER,
    tenant TEXT, result TEXT, idempotency_key TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0, worker_pid INTEGER,
    last_failure_error TEXT, current_run_id INTEGER,
    block_kind TEXT, block_recurrences INTEGER NOT NULL DEFAULT 0,
    model_override TEXT, provider_override TEXT
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
    author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
    kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL
);
"""


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    """A miniature Hermes home: a project registry and a board bound to that project."""
    base = tmp_path / "hermes-home"
    where = base / "kanban" / "boards" / BOARD
    where.mkdir(parents=True)
    (where / "board.json").write_text(json.dumps(
        {"slug": BOARD, "name": "Example Board", "project_id": "p_example"}))
    registry = sqlite3.connect(base / "projects.db")
    try:
        registry.execute(
            "create table projects (id text primary key, slug text not null unique,"
            " name text not null, board_slug text, primary_path text,"
            " created_at integer not null, archived integer not null default 0)")
        registry.execute("insert into projects values (?,?,?,?,?,?,0)",
                         ("p_example", PROJECT, "Example", BOARD,
                          str(tmp_path / "example-checkout"), 0))
        registry.commit()
    finally:
        registry.close()
    board_db = sqlite3.connect(where / "kanban.db")
    try:
        board_db.executescript(BOARD_SCHEMA)
        board_db.commit()
    finally:
        board_db.close()
    return base


@pytest.fixture()
def store(tmp_path: Path):
    handle = Store(tmp_path / "gateway.db", identity="test")
    yield handle
    handle.close()


class FakeApplied:
    """A checkout stand-in for `applied.Checkout`: an answer per tip, and what was asked.

    `head` is the base tip the pass stamps its answers with; a test that wants a second
    question answered moves it (which is what a merge does) rather than reaching into the
    link row.
    """

    def __init__(self, answers: dict | None = None, *, base: str = "base0001",
                 error: Exception | None = None):
        self.answers = dict(answers or {})
        self.base = base
        self.error = error
        self.probes: list[str] = []
        self.heads = 0

    def head(self) -> str:
        self.heads += 1
        if self.error is not None:
            raise self.error
        return self.base

    def probe(self, tip: str):
        self.probes.append(tip)
        if self.error is not None:
            raise self.error
        return self.answers.get(
            tip, Evidence(False, "no commit on master carries its patch"
                                 " (1 compared against 2 since 9b52622)"))

class _Reader:
    """The relay read the way production supplies it: callable, and able to serve comments.

    `RelayLabels` is both (`__call__` = `read`, plus `comments` for the raw events a mention
    needs). One object here keeps the harness honest about that shape.
    """

    def __init__(self, harness: "Harness"):
        self.harness = harness

    def __call__(self, ids):
        return self.harness._read(ids)

    def read(self, ids):
        return self.harness._read(ids)

    def issue_labels(self, ids):
        return self.harness._issue_labels(ids)

    def comments_to(self, keys):
        return self.harness._comments_to(keys)


class FakeVerdictPublisher:
    """The review publisher: the comment and, in the same act, the reviewer's label.

    The real one signs both with the review key; this records the calls and keeps the fake
    relay's label set in step, so `_review_states` sees the label the way it sees one a real
    relay accepted. `ensure_label` is the heal the pass calls when only the comment landed.
    """

    def __init__(self, harness: "Harness", pubkey: str = REVIEW_HEX):
        self.harness = harness
        self.pubkey = pubkey
        self.published = 0

    def _label(self, pr_id: str, *, label: str, tip: str = "", address: str = "") -> str:
        if label not in ngit_labels.REVIEWER_LABELS:
            return ""
        content = ngit_labels.label_event(pr_id=pr_id, address=address, label=label,
                                          tip=tip)["content"]
        held = list(self.harness.carried.get(pr_id, ()))
        same = next((item for item in held if item.author == self.pubkey
                     and item.value == label and item.content == content), None)
        if same is not None:
            return same.event_id
        # The reviewer replaces its own previous word in the column -- a verdict replaces
        # the claim it ended, a new claim replaces the previous verdict's label.
        held = [item for item in held
                if not (item.author == self.pubkey
                        and item.value in ngit_labels.REVIEWER_LABELS)]
        self.published += 1
        event = f"r{self.published:03d}".ljust(64, "0")
        held.append(ngit_labels.Label(value=label, event_id=event, created_at=2000,
                                      relay="wss://relay.example", author=self.pubkey,
                                      content=content))
        self.harness.carried[pr_id] = tuple(held)
        self.harness.review_label_calls.append((pr_id, label, tip))
        return event

    def __call__(self, pr_id: str, body: str, *, created_at: int = 0,
                 author: str = "", covers_after: int = 0, tip: str = "",
                 address: str = "") -> "ngit_verdict.VerdictResult":
        self.harness.verdict_calls.append((pr_id, body, created_at, author))
        self.harness.verdict_tips.append(tip)
        if not self.harness.verdict_ok:
            return ngit_verdict.VerdictResult(
                error="the relay did not serve it back on the PR")
        event = f"v{len(self.harness.verdict_calls):03d}".ljust(64, "0")
        label = ngit_labels.verdict_in(body) or ""
        label_event = self._label(pr_id, label=label, tip=tip, address=address)
        return ngit_verdict.VerdictResult(ok=True, event=event,
                                          relays=("wss://relay.example",),
                                          label=label, label_event=label_event)

    def ensure_label(self, pr_id: str, *, label: str, tip: str = "",
                     address: str = "") -> tuple[str, str]:
        event = self._label(pr_id, label=label, tip=tip, address=address)
        return event, ""

    def clear_label(self, pr_id: str, *, label: str, address: str = "") -> tuple[bool, str]:
        """Retract this key's live `label`: the fake removes it from the relay's set."""
        held = [item for item in self.harness.carried.get(pr_id, ())
                if not (item.author == self.pubkey and item.value == label)]
        self.harness.carried[pr_id] = tuple(held)
        return True, ""


class Harness:
    """A sync with every external collaborator replaced by something a test can see."""

    def __init__(self, home: Path, store: Store, *, issues=(), trusted=(TRUSTED_HEX,),
                 assignee: str = "default", anchor: Anchor | None = None,
                 notifier=None, prs=((), ()), statuses=None, labeler=None, state=None,
                 applied: FakeApplied | None = None, sweep=None, verdicts=None,
                 resolver=None,
                 owns: tuple[str, ...] = (TRUSTED_HEX,),
                 roles: tuple | None = None,
                 previews=None,
                 now: Callable[[], float] = time.time):
        self.home = home
        self.store = store
        self.board = Board(home / "kanban" / "boards" / BOARD / "kanban.db")
        self.messages: list[tuple[str, str]] = []
        self.issues = list(issues)
        self.details: dict[str, ngit_fold.Issue] = {}
        self.detail_calls: list[str] = []
        self.prs_data = prs
        #: The second read: statuses for the PR ids the store already links, by `#e`.
        self.statuses = statuses
        self.since_seen: list[int] = []
        #: The trailing status sweep's source. Empty unless a test says otherwise; an
        #: exception instance makes it raise, which is how the best-effort half is pinned.
        self.sweep_data = sweep if sweep is not None else ngit_fold.PrFeed()
        self.sweep_since: list[int] = []
        self.label_calls: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = []
        self.labeler = labeler or self._label
        #: The checkout's answer about a proposal whose status record says nothing.
        self.applied = applied or FakeApplied()
        #: What the relays say about a PR: the verdict comment and the labels it carries.
        self.verdicts: dict[str, ngit_labels.Verdict] = {}
        #: Every verdict on the PR root, newest first -- what a re-review's brief is built
        #: from. `review_verdict` appends to it the way the relay read does.
        self.histories: dict[str, tuple[ngit_labels.Verdict, ...]] = {}
        self.carried: dict[str, tuple[ngit_labels.Label, ...]] = {}
        self.readings: dict[str, tuple[tuple[str, str, int], ...]] = {}
        self.read_calls: list[tuple[str, ...]] = []
        #: Issues with no trusted `ready` label, and issues whose label set is spelled out.
        self.unready: set[str] = set()
        self.ready_labels: dict[str, tuple[ngit_labels.Label, ...]] = {}
        #: Raw comments per root: what a mention pass reads.
        self.comments_by_root: dict[str, list[dict]] = {}
        self.comment_reads: list[tuple[str, ...]] = []
        self.issue_label_reads: list[tuple[str, ...]] = []
        self.state = state or _Reader(self)
        #: What the sync asked to publish on a PR, and what the publisher says it did.
        self.verdict_calls: list[tuple[str, str, int, str]] = []
        #: The tip each published verdict was asked to cover, in the same order.
        self.verdict_tips: list[str] = []
        #: The reviewer's label publishes: (pr, label, tip). A verdict label signed by the
        #: gateway's key is a failure this list makes visible.
        self.review_label_calls: list[tuple[str, str, str]] = []
        self.verdict_ok = True
        self.verdict_publisher = verdicts or FakeVerdictPublisher(self)
        #: What the pass may publish for an off-box merge: the issue's resolved record. A
        #: test that wants one installs a `FakeResolver`; `None` is a deployment with no
        #: maintainer key, and the pass then says so instead of writing.
        self.resolver = resolver
        #: The PR preview manager (`previews.PreviewManager`), or None for tests that do not
        #: configure previews. New tests set this after constructing the harness.
        self.previews = previews
        self.control = ControlConfig.from_config(
            {"trusted_npubs": [npub(key) for key in trusted]})
        #: The pass's clock. Pinned by the tests whose fixtures sit inside a time window,
        #: so the assertion is about the window, not about the day the suite ran.
        self.now = now
        self.config = bridge_config(assignee=assignee, lookback_hours=0,
                                    reply_secret_file="/etc/example/reply.json",
                                    owns=owns)
        self.anchor = anchor
        self.self_npub = SELF_HEX
        #: Every identity a comment can name. The gateway's own key plus the review role,
        #: which is what production derives from `ngit.review_secret_file`. A test that
        #: wants the Deps Bot (or no roles at all) replaces the tuple.
        self.roles = roles if roles is not None else (
            Role(name=roles_mod.GATEWAY, key=SELF_HEX, npub=npub(SELF_HEX),
                 profile="default", secret_file="/etc/example/reply.json"),
            Role(name=roles_mod.REVIEW, key=REVIEW_HEX, npub=npub(REVIEW_HEX),
                 profile="review", action=roles_mod.REVIEW_ACTION,
                 secret_file="/etc/example/review.json"),
        )
        self.notifier = notifier or (lambda who, text, key="": self.messages.append((who, text)))
        self.repo = home.parent / "checkout"
        self.repo.mkdir(exist_ok=True)
        self.target = ngit_config.Target(conversation=f"concord:{COMMUNITY}:{CHANNEL}",
                                  repo=self.repo, board=BOARD, project=PROJECT,
                                  address=ADDRESS, default_branch="master")

    def detail(self, ref: ngit_fold.Issue) -> ngit_fold.Issue:
        self.detail_calls.append(ref.hex)
        return self.details.get(ref.hex, ref)

    @staticmethod
    def _signed(item, owner: str = ""):
        """Give a fixture status/revision the author the gate expects, when it names none.

        The fixtures are about the *consequence* of an event, not its signature; a test
        about a forged author sets one explicitly. Blank would otherwise mean "from
        nobody", which the production rule rightly refuses. A revision/close defaults to
        the PR's own author: the root's key is always allowed to move or withdraw it,
        and with `maintainer_revisions` on (the default) a maintainer's revision counts
        as well -- a test about that rule sets the author itself.
        """
        if isinstance(item, ngit_fold.Merge) and not item.author:
            return replace(item, author=TRUSTED_HEX)
        if isinstance(item, (ngit_fold.Closed, ngit_fold.Revision)) and not item.author:
            return replace(item, author=owner or TRUSTED_HEX)
        return item

    def prs(self, since: int):
        self.since_seen.append(since)
        # Tests set `prs_data` either as a PrFeed or as the older (prs, merges) pair; the
        # harness is the one place the shape is allowed to be loose.
        feed = self.prs_data if isinstance(self.prs_data, ngit_fold.PrFeed) \
            else ngit_fold.PrFeed(*self.prs_data)
        owners = {pr.id: pr.author for pr in feed.prs}
        return replace(feed, merges=[self._signed(m) for m in feed.merges],
                       closed=[self._signed(c, owners.get(c.pr_id, "")) for c in feed.closed],
                       revisions=[self._signed(r, owners.get(r.pr_id, ""))
                                  for r in feed.revisions])

    def sweep(self, since: int):
        """The trailing sweep's source: whatever `sweep_data` holds, or the exception to raise."""
        self.sweep_since.append(since)
        if isinstance(self.sweep_data, BaseException):
            raise self.sweep_data
        feed = self.sweep_data
        # The same author default as `prs()`: a status fixture names the consequence, not
        # its signature, and a swept feed carries no proposal to borrow an author from.
        return replace(feed, merges=[self._signed(m) for m in feed.merges],
                       closed=[self._signed(c) for c in feed.closed])

    def _issue_labels(self, ids):
        """What a label read returns for issues: the default trusted `ready`, or a test's set.

        Whatever the bridge itself published to the issue (through `_label`, which lands the
        event in `carried`) is part of the relay's answer too, so a second poll sees the
        word it wrote rather than republishing it for ever.
        """
        out = {}
        for issue_id in ids:
            labels = self.ready_labels.get(issue_id)
            if labels is None and issue_id not in self.unready:
                labels = (ngit_labels.Label(
                    value=self.config.ready_label or "ready", event_id="c" * 64,
                    author=TRUSTED_HEX),)
            out[issue_id] = (*tuple(labels or ()), *tuple(self.carried.get(issue_id, ())))
        self.issue_label_reads.append(tuple(ids))
        return out

    def _read(self, pr_ids):
        """The relay read: whatever the test put in `verdicts`, `carried` and `readings`.

        An issue reads as carrying a `ready` label from the trusted npub unless the test says
        otherwise (`unready`, or an explicit `ready_labels` entry): the gate is the default
        behaviour, and a harness that had to opt in to it would make every old test pass for
        the wrong reason.
        """
        self.read_calls.append(tuple(pr_ids))
        issue_ids = {issue.hex for issue in self.issues} | set(self.details)
        issues = self._issue_labels([pr for pr in pr_ids if pr in issue_ids])
        prs = {}
        for pr in pr_ids:
            labels = self.carried.get(pr)
            if labels is None and pr in issues:
                labels = issues[pr]
            verdict = self.verdicts.get(pr)
            if verdict is not None and not verdict.author:
                # A verdict's author decides whether it counts, so the fixture's default is
                # the trusted key rather than nobody.
                verdict = replace(verdict, author=TRUSTED_HEX)
            prs[pr] = ngit.PrRead(verdict=verdict,
                                  labels=labels or (),
                                  readings=self.readings.get(pr, ()),
                                  history=self.histories.get(pr, ()))
        return ngit.ReadState(prs=prs, relays=("wss://relay.example",))

    def _comments_to(self, keys):
        """Raw kind-1111 comments that p-tag one of `keys`, as `RelayLabels.comments_to` returns."""
        self.comment_reads.append(tuple(keys))
        wanted = {str(key).lower() for key in keys}
        grouped: dict[str, list[dict]] = {}
        for root, events in self.comments_by_root.items():
            for event in events:
                tags = event.get("tags") or ()
                if any(len(tag) >= 2 and str(tag[0]) == "p" and str(tag[1]).lower() in wanted
                       for tag in tags):
                    grouped.setdefault(root, []).append(event)
        return grouped, ("wss://relay.example",)

    def _label(self, pr_id: str, address: str, add, retract=()):
        """Record what the sync asked to publish, apply it to the fake relays, and land it.

        A published label has to become one the next read serves, and a retraction has to
        take its event away: the pass now decides from what the relays hold, so a fake that
        forgot its own writes would make every poll republish.
        """
        self.label_calls.append((pr_id, address, tuple(add), tuple(retract)))
        gone = set(retract)
        held = [label for label in self.carried.get(pr_id, ()) if label.event_id not in gone]
        events = []
        for value in add:
            event = f"l{len(self.label_calls):03d}{len(events)}".ljust(64, "0")
            events.append(event)
            held.append(ngit_labels.Label(value=value, event_id=event,
                                          created_at=2000 + len(self.label_calls),
                                          relay="wss://relay.example", author=SELF_HEX))
        self.carried[pr_id] = tuple(held)
        return ngit_labels.LabelResult(ok=True, events=tuple(events), retracted=True, relays=2)

    def no_gate(self) -> None:
        """Turn the ready-label gate off, for the `held`/`asked` lifecycle it replaced."""
        self.config = ngit_config.BridgeConfig(assignee=self.config.assignee,
                                        lookback_hours=self.config.lookback_hours,
                                        ready_label="", owns=self.config.owns)

    def _publish_verdict(self, pr_id: str, body: str, *, created_at: int = 0,
                         author: str = "", covers_after: int = 0, tip: str = "",
                         address: str = ""):
        """Record what the sync asked to publish on the PR, and say it landed."""
        self.verdict_calls.append((pr_id, body, created_at, author))
        self.verdict_tips.append(tip)
        if not self.verdict_ok:
            return ngit_verdict.VerdictResult(
                error="the relay did not serve it back on the PR")
        event = f"v{len(self.verdict_calls):03d}".ljust(64, "0")
        return ngit_verdict.VerdictResult(ok=True, event=event,
                                          relays=("wss://relay.example",))

    def sync(self, **kwargs):
        return self._sync().run(**kwargs)

    def reconcile(self, **kwargs):
        return self._sync().reconcile(**kwargs)

    def _sync(self):
        return ngit_pass.Sync(
            store=self.store, board=self.board, control=self.control,
            config=self.config, target=self.target,
            issues=lambda: list(self.issues), detail=self.detail,
            prs=self.prs, statuses=self.statuses, sweep=self.sweep,
            notify=self.notifier, anchor=self.anchor,
            labels=self.labeler, state=self.state, applied=self.applied,
            self_npub=self.self_npub, verdicts=self.verdict_publisher,
            resolver=self.resolver, roles=self.roles, previews=self.previews,
            now=self.now)

    def task(self, task_id: str):
        return self.board.task(task_id)

    def tasks(self) -> list[dict]:
        rows = self.board.db.execute("SELECT * FROM tasks ORDER BY created_at, id").fetchall()
        return [dict(row) for row in rows]

    def comments(self, task_id: str) -> list[dict]:
        return self.board.comments(task_id)

    def close(self) -> None:
        self.board.close()


@pytest.fixture()
def harness(home, store):
    made = Harness(home, store)
    yield made
    made.close()


# -- inbound: trusted and unrecognised authors --------------------------------

def test_trusted_author_creates_a_ready_task(harness):
    issue = make_issue("a1", subject="Fix the parser", body="The parser drops lines.")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}

    report = harness.sync()

    tasks = harness.tasks()
    assert len(tasks) == 1
    task = tasks[0]
    assert task["status"] == "ready"
    assert task["title"] == "Fix the parser"
    assert task["assignee"] == "default"
    assert task["idempotency_key"] == f"ngit:issue:{issue.hex}"
    # The body carries the text, the author and the issue reference.
    assert "The parser drops lines." in task["body"]
    assert npub(TRUSTED_HEX) in task["body"]
    assert issue.id in task["body"]
    # One notice, not a question.
    assert harness.messages == [(harness.target.conversation,
                                 ngit_report.notice_message(issue, task["id"]))]
    assert report.issues["created"] == 1 and report.issues["ready"] == 1
    assert report.errors == []


def test_unrecognised_author_is_held_and_asked_exactly_once(harness):
    harness.no_gate()
    issue = make_issue("b2", author=STRANGER_HEX, subject="Do my bidding",
                       body="Please build this.")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}

    report = harness.sync()

    task = harness.tasks()[0]
    assert task["status"] == "blocked"
    assert task["block_kind"] == "needs_input"
    assert report.issues["held"] == 1
    assert len(harness.messages) == 1
    text = harness.messages[0][1]
    assert "Unrecognised author" in text
    assert issue.id in text and task["id"] in text
    assert npub(STRANGER_HEX) in text
    # What a yes would do is stated, not implied.
    assert BOARD in text and "default" in text

    # A re-poll must not ask again, and must not create a second task.
    again = harness.sync()
    assert len(harness.messages) == 1
    assert len(harness.tasks()) == 1
    assert again.issues["created"] == 0
    assert again.issues["existing"] == 1


def test_question_is_retried_when_the_channel_was_unreachable(home, store):
    issue = make_issue("b3", author=STRANGER_HEX)
    failures = {"left": 1}

    def flaky(who, text, key=""):
        if failures["left"]:
            failures["left"] -= 1
            raise ngit.NotifyError("the daemon is not running")

    made = Harness(home, store, issues=[issue], notifier=flaky)
    made.no_gate()
    made.details = {issue.hex: issue}
    try:
        first = made.sync()
        assert first.errors and "not delivered" in first.errors[0]
        assert made.task(made.tasks()[0]["id"])["status"] == "blocked"
        # It never reached the channel, so the next sync may ask: once, not twice.
        second = made.sync()
        assert second.errors == []
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "asked"
    finally:
        made.close()


def test_a_held_question_survives_a_restart(home, tmp_path):
    """The question is task state, not a live turn's memory: a new process asks nothing new."""
    issue = make_issue("e9", author=STRANGER_HEX)
    store_path = tmp_path / "restart.db"

    first_store = Store(store_path, identity="test")
    first = Harness(home, first_store, issues=[issue])
    first.no_gate()
    first.details = {issue.hex: issue}
    try:
        first.sync()
        assert len(first.messages) == 1
    finally:
        first.close()
        first_store.close()

    second_store = Store(store_path, identity="test")
    second = Harness(home, second_store, issues=[issue])
    second.no_gate()
    second.details = {issue.hex: issue}
    try:
        report = second.sync()
        assert second.messages == []
        assert report.issues["existing"] == 1
        assert len(second.tasks()) == 1
        assert second_store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "asked"
    finally:
        second.close()
        second_store.close()


def test_yes_promotes_with_an_audit_comment(home, store):
    issue = make_issue("c4", author=STRANGER_HEX, subject="Worth doing")
    made = Harness(home, store, issues=[issue])
    made.no_gate()
    made.details = {issue.hex: issue}
    try:
        made.sync()
        task_id = made.tasks()[0]["id"]

        result = ngit.answer(store, made.control, ref=task_id, yes=True,
                             by=npub(TRUSTED_HEX), home=home)

        assert result["changed"] is True and result["status"] == "ready"
        assert made.task(task_id)["status"] == "ready"
        audit = [c["body"] for c in made.comments(task_id)]
        assert any("Authorised by" in body and npub(TRUSTED_HEX) in body for body in audit)
        assert store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "authorised"
        # Answering again changes nothing and writes no second audit line.
        again = ngit.answer(store, made.control, ref=issue.id, yes=True,
                            by=npub(TRUSTED_HEX), home=home)
        assert again["changed"] is False
        assert len(made.comments(task_id)) == len(audit)
    finally:
        made.close()


def test_no_leaves_it_blocked_with_the_reason(home, store):
    issue = make_issue("d5", author=STRANGER_HEX)
    made = Harness(home, store, issues=[issue])
    made.no_gate()
    made.details = {issue.hex: issue}
    try:
        made.sync()
        task_id = made.tasks()[0]["id"]

        result = ngit.answer(store, made.control, ref=issue.id, yes=False,
                             by=npub(TRUSTED_HEX), reason="not our roadmap", home=home)

        assert result["status"] == "blocked"
        assert made.task(task_id)["status"] == "blocked"
        assert any("not our roadmap" in c["body"] for c in made.comments(task_id))
        assert store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "declined"
        # A declined issue is never asked about again.
        made.sync()
        assert len(made.messages) == 1
    finally:
        made.close()


def test_an_untrusted_npub_cannot_answer(home, store):
    issue = make_issue("d6", author=STRANGER_HEX)
    made = Harness(home, store, issues=[issue])
    made.no_gate()
    made.details = {issue.hex: issue}
    try:
        made.sync()
        task_id = made.tasks()[0]["id"]
        with pytest.raises(ngit.NgitError, match="not a trusted npub"):
            ngit.answer(store, made.control, ref=task_id, yes=True, by=npub(STRANGER_HEX),
                        home=home)
        assert made.task(task_id)["status"] == "blocked"
    finally:
        made.close()


def test_a_plane_only_trust_is_not_a_concord_trust(home, store):
    """A `ready` label only authorises when its publisher is trusted in the concord plane."""
    issue = make_issue("d7", author=OTHER_HEX)
    control = ControlConfig.from_config(
        {"planes": {"nip17": {"trusted_npubs": [npub(OTHER_HEX)]}}})
    made = Harness(home, store, issues=[issue], trusted=())
    made.control = control
    made.details = {issue.hex: issue}
    made.ready_labels[issue.hex] = (ngit_labels.Label(
        value="ready", event_id="d" * 64, author=OTHER_HEX),)
    try:
        report = made.sync()
        assert made.tasks() == []
        assert report.issues["waiting"] == 1
    finally:
        made.close()


def test_concord_plane_trust_is_enough(home, store):
    issue = make_issue("d8", author=OTHER_HEX)
    made = Harness(home, store, issues=[issue], trusted=())
    made.control = ControlConfig.from_config(
        {"planes": {"concord": {"trusted_npubs": [npub(OTHER_HEX)]}}})
    made.details = {issue.hex: issue}
    made.ready_labels[issue.hex] = (ngit_labels.Label(
        value="ready", event_id="e" * 64, author=OTHER_HEX),)
    try:
        made.sync()
        assert made.tasks()[0]["status"] == "ready"
    finally:
        made.close()


# -- comments ----------------------------------------------------------------

def test_comments_append_in_order_and_only_once(harness):
    later = make_comment("e2", body="Second thought.", created_at=200)
    earlier = make_comment("e1", body="First thought.", created_at=100)
    issue = make_issue("e0", comments=(later, earlier))
    harness.issues = [issue]
    harness.details = {issue.hex: issue}

    harness.sync()
    task_id = harness.tasks()[0]["id"]
    bodies = [c["body"] for c in harness.comments(task_id)]
    assert bodies == ["First thought.", "Second thought."]
    assert harness.comments(task_id)[0]["author"] == npub(TRUSTED_HEX)

    # A new comment arrives; only it is appended, after the ones already there.
    fresh = make_comment("e3", body="Third thought.", created_at=300)
    updated = make_issue("e0", comments=(later, earlier, fresh))
    harness.issues = [updated]
    harness.details = {updated.hex: updated}
    report = harness.sync()
    assert report.issues["comments"] == 1
    assert [c["body"] for c in harness.comments(task_id)] == [
        "First thought.", "Second thought.", "Third thought."]

    # Nothing new: no detail call, no duplicate.
    report = harness.sync()
    assert report.issues["comments"] == 0
    assert [c["body"] for c in harness.comments(task_id)][-1] == "Third thought."


# -- re-running ---------------------------------------------------------------

def test_a_second_sync_changes_nothing(harness):
    issue = make_issue("f1")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    before = harness.tasks()
    messages = list(harness.messages)

    report = harness.sync()

    assert harness.tasks() == before
    assert harness.messages == messages
    assert report.issues["created"] == 0
    assert report.posted == 0


def test_one_issue_producing_a_second_task_is_not_prevented(harness):
    """Issue -> task is many-to-many by provenance; the issue id is a dedupe key, not an
    identity. A human filing a second task for the same issue is not the bridge's business.
    """
    issue = make_issue("f2")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task_id = harness.tasks()[0]["id"]
    harness.board.create(title="Follow-up on the same issue", body="manual",
                         assignee="default", status="ready",
                         idempotency_key=f"ngit:issue:{issue.hex}", anchor=harness.anchor)
    # The second create returns the first task: the idempotency key is what dedupes.
    assert [t["id"] for t in harness.tasks()] == [task_id]


def test_a_deleted_task_does_not_resurrect(harness):
    issue = make_issue("f3")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task_id = harness.tasks()[0]["id"]
    harness.board.db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    report = harness.sync()

    assert harness.tasks() == []
    assert report.issues["deleted"] == 1
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "deleted"
    # And it stays gone on every later poll.
    harness.sync()
    assert harness.tasks() == []


def test_recreate_brings_a_deleted_task_back(harness):
    comment = make_comment("f7")
    issue = make_issue("f4", comments=(comment,))
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task_id = harness.tasks()[0]["id"]
    harness.board.db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    harness.sync()

    report = harness.sync(recreate=True)

    assert report.issues["created"] == 1
    tasks = harness.tasks()
    assert len(tasks) == 1 and tasks[0]["id"] != task_id
    # The new task carries the issue's history again, not a record of a task that is gone.
    assert [c["body"] for c in harness.comments(tasks[0]["id"])] == ["Same here."]
    # And its own notice: the first one named a task that no longer exists.
    assert len(harness.messages) == 2
    assert tasks[0]["id"] in harness.messages[1][1]
    assert task_id not in harness.messages[1][1]


def test_only_max_new_issues_are_created_per_poll(home, store):
    first = make_issue("f5")
    second = make_issue("f6", subject="Second issue")
    made = Harness(home, store, issues=[first, second])
    made.config = bridge_config(assignee="default", lookback_hours=0, max_new=1)
    made.details = {first.hex: first, second.hex: second}
    try:
        first_run = made.sync()
        assert first_run.issues["created"] == 1
        assert first_run.issues["deferred"] == 1
        assert len(made.tasks()) == 1
        # Nothing was dropped: the next poll picks the backlog up.
        second_run = made.sync()
        assert second_run.issues["created"] == 1
        assert len(made.tasks()) == 2
    finally:
        made.close()


def test_only_max_prs_are_announced_per_poll(home, store):
    prs = tuple(make_pr(f"c{index}", created_at=1000 + index) for index in range(3))
    made = Harness(home, store, prs=(list(prs), ()))
    made.config = bridge_config(assignee="default", lookback_hours=0, max_prs=2)
    try:
        first = made.sync()
        assert first.prs["signalled"] == 2
        assert first.prs["deferred"] == 1
        # The cursor stops short of the deferred PR, so the next poll still reads it.
        assert made.store.ngit_cursor(ADDRESS, "prs") == str(1001 - ngit.CURSOR_OVERLAP_S)
        second = made.sync()
        assert second.prs["signalled"] == 1
        assert len(made.messages) == 3
        assert made.store.ngit_cursor(ADDRESS, "prs") == str(1002 - ngit.CURSOR_OVERLAP_S)
    finally:
        made.close()


def test_a_merge_the_row_records_does_not_spend_the_budget_a_newer_one_needs(harness):
    """A long merged history re-read every pass must not put a new merge behind it."""
    harness.config = bridge_config(assignee="default", lookback_hours=0, max_prs=10)
    old = [make_pr(f"m{i}", commit=f"{i:040x}", created_at=1000 + i) for i in range(10)]
    for pr in old:
        harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, state="merged",
                                     detail={"author": pr.author, "subject": pr.subject,
                                             "branch": pr.branch, "merge": pr.commit})
        # The notice went out when the merge first ran; the feed re-reads it all the same.
        harness.store.ngit_notice_put(ADDRESS, ngit_fold.KIND_PR, pr.id, "merged",
                                      conversation=harness.target.conversation, text="old")
        harness.store.ngit_notice_sent(ADDRESS, ngit_fold.KIND_PR, pr.id, "merged",
                                       state="merged")
    newest = make_pr("mnew", commit="f" * 40, created_at=9000)
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, newest.id, state="signalled",
                                 detail={"author": newest.author, "subject": newest.subject,
                                         "branch": newest.branch})
    harness.prs_data = ngit_fold.PrFeed(merges=[
        ngit_fold.Merge(pr_id=pr.id, commit=pr.commit, created_at=1000 + i)
        for i, pr in enumerate(old)] + [
        ngit_fold.Merge(pr_id=newest.id, commit="e" * 40, created_at=9000)])

    report = harness.sync()

    row = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, newest.id)
    assert json.loads(row["detail"])["merge"] == "e" * 40
    assert row["state"] == "merged"
    assert report.prs["deferred"] == 0


def test_a_close_the_row_records_does_not_spend_the_budget_a_newer_one_needs(harness):
    """The close walk's half of the same rule: recorded closes cost no budget."""
    harness.config = bridge_config(assignee="default", lookback_hours=0, max_prs=10)
    old = [make_pr(f"q{i}", commit=f"{i:040x}", created_at=1000 + i) for i in range(10)]
    for pr in old:
        harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, state="closed",
                                     detail={"author": pr.author, "subject": pr.subject,
                                             "branch": pr.branch})
    newest = make_pr("qnew", commit="f" * 40, created_at=9000)
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, newest.id, state="signalled",
                                 detail={"author": newest.author, "subject": newest.subject,
                                         "branch": newest.branch})
    harness.prs_data = ngit_fold.PrFeed(closed=[
        ngit_fold.Closed(pr_id=pr.id, created_at=1000 + i, event_id=f"{i:064x}")
        for i, pr in enumerate(old)] + [
        ngit_fold.Closed(pr_id=newest.id, created_at=9000, event_id="f" * 64)])

    report = harness.sync()

    row = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, newest.id)
    assert row["state"] == "closed"
    assert report.prs["deferred"] == 0


# -- outbound: PRs ------------------------------------------------------------

def test_pr_signal_is_posted_once_and_never_twice(harness):
    pr = make_pr("a7")
    harness.prs_data = ([pr], [])
    harness.sync()
    assert len(harness.messages) == 1
    text = harness.messages[0][1]
    assert pr.subject in text and pr.author in text and pr.branch in text
    assert pr.nevent in text
    assert "ready for review" in text

    # The same PR comes back with the cursor's overlap: no second message.
    harness.sync()
    assert len(harness.messages) == 1


def test_merged_pr_posts_one_follow_up(harness):
    pr = make_pr("a8", created_at=1000)
    harness.prs_data = ([pr], [])
    harness.sync()
    assert len(harness.messages) == 1

    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1100)
    harness.prs_data = ([pr], [merge])
    report = harness.sync()

    assert report.prs["merged"] == 1
    assert len(harness.messages) == 2
    follow_up = harness.messages[1][1]
    assert "merged as " + "d" * 40 in follow_up
    assert pr.subject in follow_up and pr.author in follow_up

    # Neither the merge nor the PR is reported again.
    harness.sync()
    assert len(harness.messages) == 2


def test_a_pr_first_seen_merged_gets_one_message(harness):
    pr = make_pr("a9", created_at=1000)
    merge = ngit_fold.Merge(pr_id=pr.id, commit="e" * 40, created_at=1050)
    harness.prs_data = ([pr], [merge])

    harness.sync()

    assert len(harness.messages) == 1
    text = harness.messages[0][1]
    assert "merged as " + "e" * 40 in text
    assert "ready for review" not in text


def test_a_merge_for_a_pr_this_bridge_never_announced_is_not_replayed(harness):
    merge = ngit_fold.Merge(pr_id=event_id("b0"), commit="f" * 40, created_at=1000)
    harness.prs_data = ([], [merge])

    report = harness.sync()

    assert harness.messages == []
    assert report.prs["merged"] == 0


def test_a_pr_signal_that_could_not_be_sent_is_retried_once(home, store):
    pr = make_pr("b2")
    failures = {"left": 1}

    def flaky(who, text, key=""):
        if failures["left"]:
            failures["left"] -= 1
            raise ngit.NotifyError("the daemon is not running")

    made = Harness(home, store, prs=([pr], []), notifier=flaky)
    try:
        first = made.sync()
        assert first.errors and "not delivered" in first.errors[0]
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "pending"
        second = made.sync()
        assert second.errors == []
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "signalled"
        # The failed attempt sent nothing, so the retry is the first message that landed.
        assert second.posted == 1
    finally:
        made.close()


# -- the outbox: a busy daemon is a delay, not a loss -------------------------

class Recorder:
    """A channel that can be busy or refuse, so a pass can be driven through both.

    `busy` is how many sends go unanswered (a turn holds the daemon); `fail` is an exception
    every send raises until it is cleared. What it *took* is `messages`, and `keys` is what
    the daemon would have deduplicated on.
    """

    def __init__(self, *, busy: int = 0, fail: Exception | None = None):
        self.messages: list[tuple[str, str]] = []
        self.keys: list[str] = []
        self.attempts = 0
        self.busy = busy
        self.fail = fail

    def __call__(self, who: str, text: str, key: str = "") -> None:
        self.attempts += 1
        self.keys.append(key)
        if self.busy:
            self.busy -= 1
            raise ngit.NotifyBusy("the daemon did not answer within 20s")
        if self.fail is not None:
            raise self.fail
        self.messages.append((who, text))


def test_a_busy_daemon_leaves_the_notice_queued_without_an_error(home, store):
    """The acceptance case: a turn holds the daemon, and the notice waits instead of dying."""
    pr = make_pr("d1", created_at=5000)
    channel = Recorder(busy=1)
    made = Harness(home, store, prs=([pr], ()), notifier=channel)
    try:
        busy = made.sync()
        assert busy.posted == 0
        assert busy.prs["pending"] == 1
        # A busy daemon is not an outage: the notice is queued, so nothing was lost.
        assert busy.errors == [] and busy.failed == 0
        assert any("queued for the next pass" in note for note in busy.notes)
        assert channel.messages == []
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "pending"

        quiet = made.sync()
        assert quiet.posted == 1
        assert quiet.prs["signalled"] == 1
        assert quiet.prs["pending"] == 0
        assert quiet.errors == []
        assert len(channel.messages) == 1 and pr.subject in channel.messages[0][1]

        again = made.sync()
        assert again.posted == 0
        assert again.prs["existing"] == 1
        assert len(channel.messages) == 1
    finally:
        made.close()


def test_a_retry_carries_the_same_key_so_a_landed_notice_is_not_reposted(home, store):
    """The daemon may have posted it and lost the acknowledgement: the key is what stops
    the retry becoming a second message."""
    pr = make_pr("d2", created_at=5000)
    channel = Recorder(busy=1)
    made = Harness(home, store, prs=([pr], ()), notifier=channel)
    try:
        made.sync()
        made.sync()
        assert len(channel.keys) == 2
        assert channel.keys[0] == channel.keys[1]
        # The key names the queued notice, so the daemon's receipt can be traced back to it.
        assert channel.keys[0].startswith("ngit:")
        assert pr.id[:12] in channel.keys[0]
    finally:
        made.close()


def test_a_queued_notice_is_delivered_when_the_relay_has_nothing_new(home, store):
    """The cursor moves past a PR whose notice is only queued: the queue, not the relay
    window, is what a later pass delivers from."""
    pr = make_pr("d5", created_at=5000)
    channel = Recorder(busy=1)
    made = Harness(home, store, prs=([pr], ()), notifier=channel)
    try:
        first = made.sync()
        assert first.prs["pending"] == 1
        assert made.store.ngit_cursor(ADDRESS, "prs") == str(5000 - ngit.CURSOR_OVERLAP_S)

        made.prs_data = ([], ())
        second = made.sync()
        assert made.since_seen[-1] == 5000 - ngit.CURSOR_OVERLAP_S
        assert second.posted == 1 and second.prs["pending"] == 0
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "signalled"
        assert len(channel.messages) == 1
    finally:
        made.close()


def test_a_busy_pass_waits_on_one_notice_and_leaves_the_rest(home, store):
    """Three notices, one timeout: the daemon has already ignored one for the whole
    timeout, so the others stay queued rather than each costing another."""
    prs = [make_pr(f"e{index}", created_at=1000 + index) for index in range(3)]
    channel = Recorder(busy=99)
    made = Harness(home, store, prs=(prs, ()), notifier=channel)
    try:
        report = made.sync()
        assert channel.attempts == 1
        assert report.prs["pending"] == 3
        assert report.errors == []
    finally:
        made.close()


def test_a_merge_supersedes_a_review_line_that_never_went_out(home, store):
    pr = make_pr("d4", created_at=1000)
    channel = Recorder(busy=1)
    made = Harness(home, store, prs=([pr], []), notifier=channel)
    try:
        made.sync()
        assert made.store.ngit_notice_count(ADDRESS, kind=ngit_fold.KIND_PR) == 1

        merge = ngit_fold.Merge(pr_id=pr.id, commit="a" * 40, created_at=1100)
        made.prs_data = ([pr], [merge])
        report = made.sync()

        assert report.prs["merged"] == 1
        assert len(channel.messages) == 1
        assert "merged as " + "a" * 40 in channel.messages[0][1]
        assert "ready for review" not in channel.messages[0][1]
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "merged"
    finally:
        made.close()


def test_a_refusal_is_an_error_and_the_notice_is_retried_after_the_fix(home, store):
    pr = make_pr("d6", created_at=5000)
    channel = Recorder(fail=ngit.NotifyError("no readable Concord channel for 'concord:x:y'"))
    made = Harness(home, store, prs=([pr], ()), notifier=channel)
    try:
        refused = made.sync()
        assert refused.failed == 1 and refused.errors
        assert "not delivered" in refused.errors[0]
        assert refused.prs["pending"] == 1
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "pending"

        channel.fail = None
        fixed = made.sync()
        assert fixed.posted == 1 and fixed.errors == []
        assert len(channel.messages) == 1
    finally:
        made.close()


def test_a_busy_daemon_does_not_lose_an_issue_notice(home, store):
    """The same rule on the inbound half: the task is created, and its notice waits."""
    issue = make_issue("d7")
    channel = Recorder(busy=1)
    made = Harness(home, store, issues=[issue], notifier=channel)
    made.details = {issue.hex: issue}
    try:
        first = made.sync()
        assert first.issues["created"] == 1
        assert first.errors == []
        assert channel.messages == []

        second = made.sync()
        assert second.posted == 1
        assert len(channel.messages) == 1
        assert "->" in channel.messages[0][1]
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "ready"
    finally:
        made.close()


def test_a_relay_failure_does_not_hold_back_a_queued_notice(home, store):
    """Delivery is its own step: a relay that will not answer cannot keep a notice back."""
    pr = make_pr("d9", created_at=5000)
    channel = Recorder(busy=1)
    made = Harness(home, store, prs=([pr], ()), notifier=channel)
    try:
        made.sync()

        def broken(since):
            raise ngit.NgitError("relay read failed")

        made.prs = broken
        report = made.sync()

        assert "prs: relay read failed" in report.errors
        assert report.posted == 1 and len(channel.messages) == 1
        assert report.prs["pending"] == 0
    finally:
        made.close()


def test_a_dry_run_reports_the_queue_and_posts_nothing(home, store):
    pr = make_pr("da", created_at=5000)
    channel = Recorder(busy=1)
    made = Harness(home, store, prs=([pr], ()), notifier=channel)
    try:
        made.sync()
        report = made.sync(dry_run=True)
        assert report.posted == 0
        assert report.prs["pending"] == 1
        assert channel.messages == []
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "pending"
        # A dry run leaves the queue as it found it.
        assert made.store.ngit_notice_count(ADDRESS, kind=ngit_fold.KIND_PR) == 1
    finally:
        made.close()


def test_a_pending_link_with_no_notice_is_requeued(home, store):
    """`pending` with nothing in the queue is a promise no pass could keep: make it again."""
    pr = make_pr("db", created_at=5000)
    channel = Recorder()
    made = Harness(home, store, prs=((), ()), notifier=channel)
    try:
        made.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, board=BOARD, state="pending",
                                  detail={"nevent": pr.nevent, "subject": pr.subject,
                                          "author": pr.author, "branch": pr.branch})
        report = made.sync()

        assert report.posted == 1
        assert len(channel.messages) == 1 and pr.subject in channel.messages[0][1]
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "signalled"
        assert any("requeued" in note for note in report.notes)
    finally:
        made.close()


def test_a_deleted_cursor_starts_from_now_not_from_the_lookback(home, store):
    """A reset must not replay a week of PRs into the channel."""
    now = 1_800_000_000
    made = Harness(home, store, prs=([make_pr("d8", created_at=5000)], ()),
                   now=lambda: now)
    made.config = bridge_config(assignee="default", lookback_hours=168)
    try:
        made.sync()
        assert made.since_seen[0] == now - 168 * 3600

        made.store.db.execute("DELETE FROM ngit_cursors WHERE repo = ? AND stream = 'prs'",
                              (ADDRESS,))
        made.prs_data = ([], ())
        made.sync()
        assert made.since_seen[-1] == now - ngit.CURSOR_OVERLAP_S
    finally:
        made.close()


def test_the_cursor_moves_so_the_next_poll_asks_only_for_new_events(harness):
    pr = make_pr("b1", created_at=5_000)
    harness.prs_data = ([pr], [])
    harness.sync()
    assert harness.since_seen == [0]

    harness.prs_data = ([], [])
    harness.sync()
    assert harness.since_seen[1] == 5_000 - ngit.CURSOR_OVERLAP_S
    assert harness.since_seen[1] > 0


def test_since_can_be_given_explicitly(harness):
    harness.prs_data = ([], [])
    harness.sync(since=1234)
    assert harness.since_seen == [1234]


def test_the_first_poll_has_a_lookback_floor(harness):
    now = 1_800_000_000
    harness.now = lambda: now
    harness.config = bridge_config(assignee="default", lookback_hours=24)
    harness.prs_data = ([], [])
    harness.sync()
    assert harness.since_seen[0] == now - 24 * 3600


# -- the notifier: what a busy daemon looks like from here --------------------

class FakeDaemon:
    """A socket that answers like a daemon: busy (holds), refusing, or working, in turn."""

    def __init__(self, path: Path, *, holds: list[float] | None = None,
                 replies: list[dict | None] | None = None):
        self.path = Path(path)
        self.holds = list(holds or [])
        self.replies = list(replies or [])
        self.requests: list[dict] = []
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._thread: threading.Thread | None = None

    def start(self) -> "FakeDaemon":
        self._listener.bind(str(self.path))
        self._listener.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        """One thread an accept: a held request must not block the next one."""
        for index in range(max(len(self.holds), len(self.replies)) or 1):
            conn, _ = self._listener.accept()
            threading.Thread(target=self._handle, args=(conn, index), daemon=True).start()

    def _handle(self, conn: socket.socket, index: int) -> None:
        try:
            self.requests.append(json.loads(conn.recv(1 << 16).decode().strip()))
            hold = self.holds[index] if index < len(self.holds) else 0.0
            if hold:
                time.sleep(hold)
            reply = self.replies[index] if index < len(self.replies) else None
            if reply is not None:
                conn.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass          # the caller gave up first, which is the point of a hold
        finally:
            conn.close()


def test_a_daemon_that_does_not_answer_is_busy_not_a_failure(tmp_path):
    """A turn holds the daemon; the timeout has to read as `busy` or every turn is an outage."""
    daemon = FakeDaemon(tmp_path / "busy.sock", holds=[1.0]).start()
    with pytest.raises(ngit.NotifyBusy) as caught:
        ngit.DaemonNotifier(daemon.path, timeout=0.2)("concord:ab:cd", "notice", "ngit:7")
    assert "did not answer" in str(caught.value)


def test_a_missing_daemon_is_a_failure_not_a_delay(tmp_path):
    with pytest.raises(ngit.NotifyError) as caught:
        ngit.DaemonNotifier(tmp_path / "absent.sock", timeout=0.2)("concord:ab:cd", "notice")
    assert not isinstance(caught.value, ngit.NotifyBusy)


def test_a_refusal_carries_what_the_daemon_said(tmp_path):
    daemon = FakeDaemon(tmp_path / "no.sock",
                        replies=[{"type": "error", "error": "no readable Concord channel"}]).start()
    with pytest.raises(ngit.NotifyError) as caught:
        ngit.DaemonNotifier(daemon.path, timeout=2.0)("concord:ab:cd", "notice")
    assert "no readable Concord channel" in str(caught.value)


def test_the_notice_key_travels_as_the_frame_id(tmp_path):
    """The daemon dedupes on the frame's `id`; the bridge has to put the key there."""
    daemon = FakeDaemon(tmp_path / "ok.sock",
                        replies=[{"type": "delivery", "ok": True, "message_id": "r1"}]).start()
    ngit.DaemonNotifier(daemon.path, timeout=2.0)("concord:ab:cd", "notice", "ngit:7:abcdef:ready")
    assert daemon.requests == [{"op": "send", "to": "concord:ab:cd", "text": "notice",
                                "id": "ngit:7:abcdef:ready"}]


def test_the_acceptance_run_against_a_real_socket(home, store, tmp_path):
    """Busy mid-turn, then quiet: one pending notice, one delivery, then nothing.

    The same three passes as the Recorder test, but through the real notifier and a real
    socket, because the classification of a timeout is the part that was wrong.
    """
    pr = make_pr("dc", created_at=5000)
    daemon = FakeDaemon(tmp_path / "live.sock", holds=[0.6, 0.0],
                        replies=[None, {"type": "delivery", "ok": True,
                                        "message_id": "r1"}]).start()
    made = Harness(home, store, prs=([pr], ()),
                   notifier=ngit.DaemonNotifier(daemon.path, timeout=0.2))
    try:
        busy = made.sync()
        assert busy.posted == 0 and busy.prs["pending"] == 1 and busy.errors == []

        quiet = made.sync()
        assert quiet.posted == 1 and quiet.prs["signalled"] == 1

        again = made.sync()
        assert again.posted == 0 and again.prs["existing"] == 1
        # Two sends in three passes, and the retry carried the first one's key.
        assert len(daemon.requests) == 2
        assert daemon.requests[0]["id"] == daemon.requests[1]["id"]
    finally:
        made.close()


# -- a PR lands with a review task --------------------------------------------

def review_tasks(harness) -> list[dict]:
    """The PRs' review cards: the bridge's `ngit:pr:<root>` keys, not the fixes they queue."""
    return [task for task in harness.tasks()
            if str(task["idempotency_key"] or "").startswith("ngit:pr:")
            and kanban.FIX_KEY_INFIX not in str(task["idempotency_key"] or "")]


def fix_tasks(harness, pr_id: str = "") -> list[dict]:
    """The cards a changes-requested verdict queued, one per verdict event."""
    prefix = f"ngit:pr:{pr_id}" if pr_id else "ngit:pr:"
    return [task for task in harness.tasks()
            if str(task["idempotency_key"] or "").startswith(prefix)
            and kanban.FIX_KEY_INFIX in str(task["idempotency_key"] or "")]


def test_a_new_pr_gets_one_review_task_and_one_message(harness):
    pr = make_pr("a7")
    harness.prs_data = ([pr], [])

    report = harness.sync()

    tasks = review_tasks(harness)
    assert len(tasks) == 1
    task = tasks[0]
    assert task["idempotency_key"] == f"ngit:pr:{pr.id}"
    assert task["title"] == f"Review PR {pr.id[:8]}: {pr.subject}"
    assert task["status"] == "ready"
    assert task["assignee"] == "default"
    # The body names the PR and where it comes from, so a worker needs nothing else.
    for expected in (pr.id, pr.nevent, ADDRESS, pr.author, pr.branch, "master"):
        assert expected in task["body"], expected
    # ... and carries the brief: read the diff, run the gates, report, never merge.
    assert "ngit pr checkout" in task["body"]
    assert "git diff master...HEAD" in task["body"]
    assert "ruff check" in task["body"] and "pytest" in task["body"]
    assert "Do not merge" in task["body"]
    # One message, and it names the task instead of describing it twice.
    assert len(harness.messages) == 1
    text = harness.messages[0][1]
    assert "ready for review" in text and pr.nevent in text
    assert f"review task {task['id']}" in text
    assert report.prs["signalled"] == 1 and report.prs["tasks"] == 1
    assert report.errors == []
    # The link points at the task, which is what a merge later closes.
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["task_id"] == task["id"]


def test_a_repository_with_no_channel_cards_a_pr_and_queues_no_notice(harness):
    """`ngit.repositories`: a checkout watched without a channel still links a PR, files its
    review task and answers its comments -- but there is nowhere to post, so no notice is
    queued and the link never claims a delivery that cannot happen."""
    harness.target = replace(harness.target, conversation="")
    pr = make_pr("c4")
    harness.prs_data = ([pr], [])

    report = harness.sync()

    assert len(review_tasks(harness)) == 1
    assert harness.messages == []
    assert harness.store.ngit_notice_count(ADDRESS, kind=ngit_fold.KIND_PR) == 0
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)
    assert link["state"] == "signalled", link["state"]
    assert report.errors == []


def test_a_repository_may_turn_reviews_off(harness):
    """A deps repo's review card is its pipeline's: the bridge links the PR and files no
    second card, which is what `reviews: false` on the entry asks for."""
    harness.target = replace(harness.target, conversation="", reviews=False)
    pr = make_pr("c5")
    harness.prs_data = ([pr], [])

    harness.sync()

    assert review_tasks(harness) == []
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id) is not None


def test_a_second_pass_makes_neither_a_task_nor_a_message(harness):
    pr = make_pr("a7")
    harness.prs_data = ([pr], [])
    harness.sync()
    tasks, messages = harness.tasks(), list(harness.messages)

    report = harness.sync()

    assert harness.tasks() == tasks
    assert harness.messages == messages
    assert report.prs["tasks"] == 0 and report.posted == 0


def test_the_review_task_goes_to_the_review_profile_and_priority(home, store):
    pr = make_pr("b3")
    made = Harness(home, store, prs=([pr], []))
    made.config = bridge_config(assignee="default", lookback_hours=0,
                                    review_assignee="reviewer", priority=7)
    try:
        made.sync()
        task = review_tasks(made)[0]
        assert task["assignee"] == "reviewer"
        assert task["priority"] == 7
    finally:
        made.close()


def test_a_review_task_carries_no_model_of_its_own(harness):
    """The bridge names the profile and stops: the board's default, then the profile, decides.

    A per-task override is the first thing the dispatcher honours, so writing one here would
    outrank both -- and a review pinned to a model that hits a quota wall becomes a requeue
    loop nobody is watching.
    """
    pr = make_pr("b4")
    harness.prs_data = ([pr], [])
    harness.sync()

    task = review_tasks(harness)[0]
    assert task["model_override"] is None
    assert task["provider_override"] is None
    # Still the review task, still on its profile: only the model knob is gone.
    assert task["assignee"] == "default"


def test_review_config_defaults():
    default = ngit_config.BridgeConfig.from_config({})
    assert default.review_assignee == "default"
    assert default.reviews is True

    chosen = ngit_config.BridgeConfig.from_config({"review_assignee": "reviewer"})
    assert chosen.review_assignee == "reviewer"


def test_a_merge_completes_the_review_task(harness):
    pr = make_pr("b6", created_at=1000)
    harness.prs_data = ([pr], [])
    harness.sync()
    task = review_tasks(harness)[0]

    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1100)
    harness.prs_data = ([pr], [merge])
    report = harness.sync()

    done = harness.task(task["id"])
    assert done["status"] == "done" and done["completed_at"]
    assert "merged as " + "d" * 40 in str(done["result"])
    comment = [c["body"] for c in harness.comments(task["id"])][-1]
    assert "merged as " + "d" * 40 in comment and pr.subject in comment
    # The merge line is still posted, and the task did not cost it.
    assert len(harness.messages) == 2
    assert "merged as " + "d" * 40 in harness.messages[1][1]
    assert report.prs["merged"] == 1

    # A merge that arrives for a task already completed is a no-op.
    before = [c["body"] for c in harness.comments(task["id"])]
    harness.sync()
    assert len(harness.messages) == 2
    assert [c["body"] for c in harness.comments(task["id"])] == before
    assert harness.task(task["id"])["status"] == "done"


def test_a_merge_that_could_not_close_the_task_closes_it_on_the_next_poll(harness):
    pr = make_pr("c4", created_at=1000)
    harness.prs_data = ([pr], [])
    harness.sync()
    task = review_tasks(harness)[0]

    real_complete = harness.board.complete
    failures = {"left": 1}

    def flaky_complete(task_id, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise ngit.BoardError("could not write to the board: database is locked")
        return real_complete(task_id, **kwargs)

    harness.board.complete = flaky_complete
    merge = ngit_fold.Merge(pr_id=pr.id, commit="f" * 40, created_at=1100)
    harness.prs_data = ([pr], [merge])

    first = harness.sync()
    # The channel still gets the merge line; the failure is reported, not swallowed.
    assert "merged as " + "f" * 40 in harness.messages[-1][1]
    assert first.prs["review_errors"] == 1
    assert any("database is locked" in error for error in first.errors)
    assert harness.task(task["id"])["status"] != "done"

    second = harness.sync()
    assert second.prs["review_errors"] == 0
    assert harness.task(task["id"])["status"] == "done"
    # ... and the merge line was not posted a second time.
    assert sum("merged as" in text for _, text in harness.messages) == 1


def test_a_pr_first_seen_merged_gets_one_message_and_no_review_task(harness):
    pr = make_pr("b7", created_at=1000)
    merge = ngit_fold.Merge(pr_id=pr.id, commit="e" * 40, created_at=1050)
    harness.prs_data = ([pr], [merge])

    harness.sync()

    # There is nothing to review: it is already merged, and nobody is asked to restate it.
    assert review_tasks(harness) == []
    assert len(harness.messages) == 1
    assert "merged as " + "e" * 40 in harness.messages[0][1]


# -- `done` requires `applied` ------------------------------------------------

def guard_triggers(harness) -> list[str]:
    """The per-card completion triggers the bridge installed on the board."""
    rows = harness.board.db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        " AND name LIKE 'ngit_pr_done_%' ORDER BY name").fetchall()
    return [str(row[0]) for row in rows]


def test_an_open_pr_card_refuses_completion_at_the_board(harness):
    """The board itself refuses: the CLI and the agent's tool both write this UPDATE."""
    pr, task_id = pr_with_review_task(harness)

    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))

    message = str(refused.value)
    assert pr.id[:8] in message and "open at c0ffee" in message
    # The refusal names both ways a PR card is finished, so a reviewer is not told to park
    # the card as if the block were its end.
    assert "approving verdict" in message and "merge completes" in message
    assert harness.task(task_id)["status"] == "ready"


def test_a_card_with_no_pr_link_is_completed_as_before(harness):
    """Decision: ops and docs cards carry no link row, so the guard does not touch them."""
    pr_with_review_task(harness)  # a guard is installed for that PR's card
    plain = harness.board.create(title="Write the note", body="No PR here.",
                                 assignee="default", status="ready")

    assert harness.board.complete(plain, author="worker", result="written") is True
    assert harness.task(plain)["status"] == "done"


# -- `applied` has two witnesses: the record, and the content ------------------

#: What a pass says when the status record is silent and the patch is on the branch: the
#: shape `applied.Checkout` returns for an `ngit pr apply` merge.
APPLIED_BY_PATCH = Evidence(
    True, "its patch is already on origin/master as decdff5 (patch-id 25b99bf6)", commit="d" * 40)


def test_a_pr_applied_as_patches_completes_its_card_without_a_status_event(harness):
    """`ngit pr apply` re-signs the commits: no status names them, and the content is in.

    The card is finished by the same path a recorded merge takes, with the evidence on it --
    this is the case that used to refuse for ever (`PR <short> is open at <tip>`).
    """
    pr, task_id = pr_with_review_task(harness)
    # The merge moved master; that is what makes the question worth asking again.
    harness.applied.base = "base-after-merge"
    harness.applied.answers["c0ffee"] = APPLIED_BY_PATCH
    harness.prs_data = ([], [])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "done"
    assert "applied as " + "d" * 40 in str(row["result"])
    assert guard_triggers(harness) == []
    assert report.prs["applied"] == 1
    assert any("applied without a status event" in note for note in report.notes)
    comment = next(c["body"] for c in harness.comments(task_id) if "applied as" in c["body"])
    assert "No applied status names it" in comment and "patch-id 25b99bf6" in comment
    # One line to the channel, naming what landed -- not a second "ready for review".
    assert len([text for _, text in harness.messages if "applied as" in text]) == 1

    # The evidence is recorded, so the next pass neither probes nor posts again.
    harness.prs_data = ([], [])
    before = len(harness.applied.probes)
    harness.sync()
    assert len(harness.applied.probes) == before
    assert len([text for _, text in harness.messages if "applied as" in text]) == 1


def test_an_open_pr_card_names_the_evidence_it_checked(harness):
    """The refusal says what was compared, so "open" is never a bare assertion."""
    pr, task_id = pr_with_review_task(harness)
    harness.applied.base = "base-after-nothing"
    harness.applied.answers["c0ffee"] = Evidence(
        False, "no commit on master carries its patch (1 compared against 4 since 9b52622)")
    harness.prs_data = ([], [])
    harness.sync()

    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))

    message = str(refused.value)
    assert pr.id[:8] in message and "open at c0ffee" in message
    assert "no applied status names it" in message
    assert "no commit on master carries its patch" in message
    guard = harness.board.guard_state(task_id)
    assert guard["state"] == "open"
    assert "no commit on master carries its patch" in str(guard["evidence"])


def test_an_applied_check_is_not_repeated_while_the_tip_and_base_stand_still(harness):
    """A pass with no news costs one `rev-parse`, not a probe per open PR."""
    pr, _task = pr_with_review_task(harness)
    # The first pass asks before it has a link to stamp the answer on.
    assert harness.applied.probes == ["c0ffee"]

    harness.prs_data = ([], [])
    harness.sync()  # this answer is stamped on the link
    assert harness.applied.probes == ["c0ffee", "c0ffee"]

    harness.sync()  # nothing moved: nothing to ask
    assert harness.applied.probes == ["c0ffee", "c0ffee"]

    # A new tip is a new question -- asked on the pass after the one that recorded it,
    # because the revision is written to the link after this check has run.
    harness.prs_data = ngit_fold.PrFeed(
        revisions=[ngit_fold.Revision(pr_id=pr.id, commit="c0ffe1", created_at=2000)])
    harness.sync()
    harness.sync()
    assert harness.applied.probes == ["c0ffee", "c0ffee", "c0ffe1"]


def test_a_dry_run_asks_the_checkout_and_writes_nothing(harness):
    """`--dry-run` may read the object graph; it may not stamp the answer on the link."""
    pr, _task = pr_with_review_task(harness)
    before = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["detail"]
    harness.prs_data = ([], [])

    harness.sync(dry_run=True)

    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["detail"] == before
    assert harness.applied.probes == ["c0ffee", "c0ffee"]  # asked, not remembered


def test_a_close_does_not_overrule_content_that_is_on_the_branch(harness):
    """A 1632 that arrives after the landing cannot un-apply it; the content is the proof."""
    pr, task_id = pr_with_review_task(harness)
    harness.applied.base = "base-after-merge"
    harness.applied.answers["c0ffee"] = APPLIED_BY_PATCH
    stopped = ngit_fold.Closed(pr_id=pr.id, event_id="9" * 64, created_at=1200)
    harness.prs_data = ngit_fold.PrFeed(closed=[stopped])

    harness.sync()

    assert harness.task(task_id)["status"] == "done"
    assert "closed without a merge" not in str(harness.task(task_id)["result"])


def test_a_closed_pr_with_nothing_on_master_still_needs_a_person(harness):
    """The close guard survives: a proposal that did not land is a decision, not a completion."""
    pr, task_id = pr_with_review_task(harness)
    harness.applied.base = "base-after-nothing"
    stopped = ngit_fold.Closed(pr_id=pr.id, event_id="9" * 64, created_at=1200)
    harness.prs_data = ngit_fold.PrFeed(closed=[stopped])

    harness.sync()

    assert harness.task(task_id)["status"] == "blocked"
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    message = str(refused.value)
    assert "closed without a merge" in message and "a human must decide" in message
    assert "9" * 16 in message  # the closing event, shortened as every id in a refusal is
    assert "no commit on master carries its patch" in message


def test_a_checkout_that_cannot_answer_does_not_stop_the_pass(harness):
    """An unreadable checkout is a sentence in the refusal, not a pass that dies."""
    pr, task_id = pr_with_review_task(harness)
    harness.applied = FakeApplied(error=OSError("the checkout is gone"))
    harness.prs_data = ([], [])

    report = harness.sync()

    assert harness.task(task_id)["status"] == "ready"
    assert guard_triggers(harness) == [f"ngit_pr_done_{task_id}"]
    assert any("the checkout could not be read" in error for error in report.errors)


def test_a_guard_table_from_before_the_evidence_column_is_migrated(tmp_path: Path):
    """The live board holds rows written by the previous shape: a guard call must still work."""
    path = tmp_path / "board.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(BOARD_SCHEMA)
        conn.execute(
            "CREATE TABLE ngit_pr_guards (task_id TEXT PRIMARY KEY, pr_id TEXT NOT NULL,"
            " state TEXT NOT NULL, tip TEXT, merge_commit TEXT, detail TEXT,"
            " updated_at INTEGER NOT NULL)")
        conn.execute("INSERT INTO ngit_pr_guards VALUES ('t_old', ?, 'open', 'c0ffee', '', '', 1)",
                     ("f" * 64,))
        conn.execute("INSERT INTO tasks (id, title, status, created_at)"
                     " VALUES ('t_old', 'an old card', 'ready', 1)")
        conn.commit()
    finally:
        conn.close()

    board = Board(path)
    try:
        board.guard_pr("t_old", pr_id="f" * 64, state="open", tip="c0ffee",
                       evidence="no applied status names it")
        row = board.guard_state("t_old")
        assert row is not None and row["evidence"] == "no applied status names it"
        with pytest.raises(sqlite3.IntegrityError) as refused:
            board.db.execute("UPDATE tasks SET status = 'done' WHERE id = 't_old'")
        assert "no applied status names it" in str(refused.value)
    finally:
        board.close()


def test_a_link_whose_note_records_the_merge_repairs_its_stuck_guard(harness):
    """A merge seen once, then behind the cursor: the link's own note is the record."""
    pr, task_id = pr_with_review_task(harness)
    # A pass that saw the merge wrote it on the row, then could not finish the card (a
    # locked board); the event is now behind the cursor, so only the row knows.
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)
    detail = json.loads(link["detail"])
    detail["merge"] = "a" * 40
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, board=BOARD,
                                 state="signalled", task_id=task_id, detail=detail)
    assert guard_triggers(harness) == [f"ngit_pr_done_{task_id}"]

    harness.prs_data = ([], [])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "done" and "a" * 40 in str(row["result"])
    assert guard_triggers(harness) == []
    assert report.prs["completed"] == 1


def test_a_merge_releases_the_guard_and_names_the_commit(harness):
    pr, task_id = pr_with_review_task(harness)
    assert guard_triggers(harness) == [f"ngit_pr_done_{task_id}"]

    merge = ngit_fold.Merge(pr_id=pr.id, commit="a" * 40, created_at=1100)
    harness.prs_data = ([], [merge])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "done"
    assert "a" * 40 in str(row["result"])
    # Nothing is left to refuse: the guard and its trigger are gone.
    assert guard_triggers(harness) == []
    assert report.prs["completed"] == 1


def test_the_applied_record_the_merge_script_publishes_releases_the_guard(harness):
    """The real event shape, not a hand-built Merge: `scripts/merge_pr.sh` publishes it.

    `ngit pr apply` replays a proposal as new commits, so nothing else can tell the bridge
    what landed. The feed is built the way the bridge reads it -- `RelayPrs.events`, whose
    filter is the repository's `a` coordinate -- and then handed to the pass, whose guard
    release is the thing that was missing in production.
    """
    pr, task_id = pr_with_review_task(harness)
    commit = "f" * 40
    # A merge status is a maintainer's: sign it as the key the allowlist names, not a
    # throwaway one, or the gate refuses the record this test is about.
    signer = sdk.Keys.generate()
    harness.config = replace(harness.config,
                             maintainers=(signer.public_key().to_hex(),))
    event = pr_status.signed(
        pr_status.applied_event(
            pr_id=pr.id, address=ADDRESS, merge_commit=commit, authors=(TRUSTED_HEX,),
            relay_hint="wss://relay.example", created_at=1100),
        signer.secret_key().to_hex())

    def fetch(**kwargs):
        assert kwargs["a_tag"] == ADDRESS
        return [event]

    feed = ngit.RelayPrs(("wss://relay.example",), ADDRESS, fetcher=fetch).events(0)
    assert [merge.commit for merge in feed.merges] == [commit]

    harness.prs_data = feed
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "done"
    assert commit in str(row["result"])
    assert guard_triggers(harness) == []
    assert report.prs["completed"] == 1


def test_a_close_the_tooling_publishes_is_seen_and_blocks_the_card(harness):
    """The same filter, for the other status: without the `a` tag the close never arrives."""
    pr, task_id = pr_with_review_task(harness)
    # A close is a maintainer's or the PR author's act; sign it as a maintainer.
    signer = sdk.Keys.generate()
    harness.config = replace(harness.config,
                             maintainers=(signer.public_key().to_hex(),))
    event = pr_status.signed(
        pr_status.closed_event(
            pr_id=pr.id, address=ADDRESS, reason="Superseded by PR 1234abcd.",
            authors=(TRUSTED_HEX,), relay_hint="wss://relay.example", created_at=1100),
        signer.secret_key().to_hex())

    def fetch(**kwargs):
        assert kwargs["a_tag"] == ADDRESS
        return [event]

    feed = ngit.RelayPrs(("wss://relay.example",), ADDRESS, fetcher=fetch).events(0)
    assert [stopped.pr_id for stopped in feed.closed] == [pr.id]

    harness.prs_data = feed
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "blocked" and row["block_kind"] == "dependency"
    assert any(str(event["id"]) in comment["body"] for comment in harness.comments(task_id))
    assert report.prs["blocked"] == 1


def test_a_merge_completes_every_card_for_the_pr_root(harness):
    """Including a card a person filed: the merge finishes the PR's cards, not one anchor."""
    pr, first = pr_with_review_task(harness)
    second = hand_queued_review_task(harness, pr)

    merge = ngit_fold.Merge(pr_id=pr.id, commit="b" * 40, created_at=1100)
    harness.prs_data = ([], [merge])
    report = harness.sync()

    assert harness.task(first)["status"] == "done"
    assert harness.task(second)["status"] == "done"
    assert "b" * 40 in str(harness.task(second)["result"])
    assert report.prs["completed"] == 2


def test_a_merge_completes_a_parked_review_card(harness):
    """A reviewer parks the card (the only terminal action the guard leaves it); the merge closes it."""
    pr, task_id = pr_with_review_task(harness)
    harness.board.comment(task_id, "review", "Verdict: approved")
    assert harness.board.block(task_id, kind="dependency", author="review",
                               comment="approved at c0ffee; waiting for the merge") is True

    merge = ngit_fold.Merge(pr_id=pr.id, commit="e" * 40, created_at=1100)
    harness.prs_data = ([], [merge])
    harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "done" and "e" * 40 in str(row["result"])


def test_a_merge_unblocks_a_card_that_waited_on_it(harness):
    """`after PR X merges` is a fact, not a person: the merge releases the card."""
    pr, _task = pr_with_review_task(harness)
    waiting = harness.board.create(
        title=f"After PR {pr.id[:8]} merges: mirror the guard",
        body="Stage the same shape the PR ships.", assignee="default", status="blocked")

    merge = ngit_fold.Merge(pr_id=pr.id, commit="c" * 40, created_at=1100)
    harness.prs_data = ([], [merge])
    report = harness.sync()

    assert harness.task(waiting)["status"] == "ready"
    assert any("merged as " + "c" * 40 in c["body"] for c in harness.comments(waiting))
    assert report.prs["unblocked"] == 1


def test_a_merge_leaves_a_blocked_card_that_only_mentions_the_pr_alone(harness):
    pr, _task = pr_with_review_task(harness)
    other = harness.board.create(
        title="Something else",
        body=f"Related to PR {pr.id[:8]}, but blocked on a person's decision.",
        assignee="default", status="blocked")

    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1100)
    harness.prs_data = ([], [merge])
    harness.sync()

    assert harness.task(other)["status"] == "blocked"


def test_a_merge_without_a_commit_leaves_the_card_open(harness):
    """`applied` without a merge commit is not evidence: the card cannot name what landed."""
    pr, task_id = pr_with_review_task(harness)
    merge = ngit_fold.Merge(pr_id=pr.id, commit="", created_at=1100)
    harness.prs_data = ([], [merge])
    report = harness.sync()

    assert harness.task(task_id)["status"] != "done"
    assert any("without a commit" in note for note in report.notes)


def test_a_closed_pr_blocks_the_card_with_the_closing_event(harness):
    """A close is not a merge: the card waits for a person, and says which event closed it."""
    pr, task_id = pr_with_review_task(harness)
    stopped = ngit_fold.Closed(pr_id=pr.id, event_id="9" * 64, created_at=1200)
    harness.prs_data = ngit_fold.PrFeed(closed=[stopped])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "blocked" and row["block_kind"] == "dependency"
    assert any("9" * 64 in c["body"] for c in harness.comments(task_id))
    assert report.prs["blocked"] == 1
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "closed without a merge" in str(refused.value)


def test_a_close_after_a_merge_does_not_undo_it(harness):
    """Applied is final: a stale 1632 cannot reopen or block a card a merge finished."""
    pr, task_id = pr_with_review_task(harness)
    merge = ngit_fold.Merge(pr_id=pr.id, commit="f" * 40, created_at=1100)
    harness.prs_data = ([], [merge])
    harness.sync()
    assert harness.task(task_id)["status"] == "done"

    stopped = ngit_fold.Closed(pr_id=pr.id, event_id="9" * 64, created_at=1200)
    harness.prs_data = ngit_fold.PrFeed(closed=[stopped])
    harness.sync()

    assert harness.task(task_id)["status"] == "done"
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "merged"


# -- statuses that name the PR by `e` and carry no repository `a` -------------
#
# `ngit pr close` publishes a kind-1631/1632 whose only reference to the PR is the `e`
# tag: no `a`, so a read filtered by the repository address never returns it, and two PRs
# wedged their cards until an operator hand-published a signed status. These read the
# widening through the real `RelayPrs`: one fetch by `#a` (unchanged), one by `#e` over
# the PR ids the store already links.

class _RecordingRelay:
    """A relay that answers a filter the way a relay does, and records what it was asked."""

    def __init__(self, events: list[dict]):
        self.events = [dict(event) for event in events]
        self.asks: list[dict] = []

    def many(self, *, relays, kinds, a_tag=None, since=0, limit=500, secret=None):
        """The `#a` read: the repository's proposals, revisions and statuses."""
        self.asks.append({"kinds": list(kinds), "a_tag": a_tag})
        return [event for event in self.events
                if int(event["kind"]) in kinds
                and (not a_tag or ["a", a_tag] in event["tags"])]

    def tagged(self, *, relays, kinds, tag, values, limit=50, a_tag=None, secret=None):
        """The `#e` read: one filter per PR id, answered by a relay's own tag index."""
        self.asks.append({"kinds": list(kinds), "tag": tag, "values": list(values)})
        wanted = set(values)
        return [("wss://relay.example", event) for event in self.events
                if int(event["kind"]) in kinds
                and any(t[0] == tag and t[1] in wanted for t in event["tags"])]


def _proposal_event(seed: str, *, tip: str = "a" * 40) -> dict:
    return {"id": event_id(seed), "kind": ngit_fold.KIND_PR, "pubkey": TRUSTED_HEX,
            "created_at": 1000,
            "tags": [["a", ADDRESS], ["subject", "Add a widget"],
                     ["branch-name", "pr/widget"], ["c", tip]]}


def _applied_event(seed: str, pr_id: str, commit: str, *, created_at: int = 2000,
                   a_tag: str = "") -> dict:
    """`ngit pr close`'s shape: `e` names the PR, and there is no repository `a`."""
    tags = [["e", pr_id], ["merge-commit-id", commit], ["alt", "PR applied"]]
    if a_tag:
        tags.append(["a", a_tag])
    return {"id": event_id(seed), "kind": ngit_fold.KIND_APPLIED, "pubkey": TRUSTED_HEX,
            "created_at": created_at, "tags": tags}


def _closed_event(seed: str, pr_id: str, *, created_at: int = 2000) -> dict:
    return {"id": event_id(seed), "kind": ngit_fold.KIND_CLOSED, "pubkey": TRUSTED_HEX,
            "created_at": created_at,
            "tags": [["e", pr_id], ["alt", "PR closed"]]}


def _relay_reader(relay: _RecordingRelay) -> ngit.RelayPrs:
    return ngit.RelayPrs(["wss://relay.example"], ADDRESS,
                         fetcher=relay.many, status_fetcher=relay.tagged)


def test_an_applied_status_with_no_repo_tag_completes_the_pr_card(home, store):
    """The wedge: `ngit pr close` published a 1631 with `e` and no `a`; nothing saw it."""
    pr = make_pr("c1", commit="a" * 40)
    relay = _RecordingRelay([_proposal_event("c1"),
                             _applied_event("c2", pr.id, "b" * 40)])
    reader = _relay_reader(relay)
    made = Harness(home, store, prs=reader.events(0), statuses=reader.statuses)
    try:
        made.sync()                                   # the PR is announced and linked
        task_id = review_tasks(made)[0]["id"]
        assert made.task(task_id)["status"] == "ready"

        report = made.sync()                          # the status read reaches it by `e`

        row = made.task(task_id)
        assert row["status"] == "done" and "b" * 40 in str(row["result"])
        assert report.prs["completed"] == 1
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "merged"
        # The second fetch asked the relay about this PR and no other; the `#a` read stands.
        assert relay.asks[0]["a_tag"] == ADDRESS
        assert relay.asks[1] == {"kinds": [ngit_fold.KIND_APPLIED, ngit_fold.KIND_CLOSED],
                                 "tag": "e", "values": [pr.id]}
    finally:
        made.close()


def test_a_closed_status_with_no_repo_tag_blocks_the_pr_card(home, store):
    """A 1632 with `e` and no `a` must still hand the card to a person, event named."""
    pr = make_pr("c3", commit="a" * 40)
    close = _closed_event("c4", pr.id)
    relay = _RecordingRelay([_proposal_event("c3"), close])
    reader = _relay_reader(relay)
    made = Harness(home, store, prs=reader.events(0), statuses=reader.statuses)
    try:
        made.sync()
        task_id = review_tasks(made)[0]["id"]

        report = made.sync()

        row = made.task(task_id)
        assert row["status"] == "blocked" and row["block_kind"] == "dependency"
        assert any(close["id"] in comment["body"] for comment in made.comments(task_id))
        assert report.prs["blocked"] == 1
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "closed"
        with pytest.raises(sqlite3.IntegrityError) as refused:
            made.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
        assert "closed without a merge" in str(refused.value)
    finally:
        made.close()


def test_the_status_read_asks_in_chunks_so_no_linked_root_is_truncated():
    """`limit` counts events, not roots: one filter over fifty roots answers for the first few."""
    proposals, closed, applied, ids = [], [], [], []
    for index in range(12):
        pr = make_pr(f"ab{index:x}", commit="a" * 40)
        ids.append(pr.id)
        proposals.append(_proposal_event(f"ab{index:x}"))
        closed.append(_closed_event(f"cd{index:x}", pr.id, created_at=2000 + index))
        applied.append(_applied_event(f"ef{index:x}", pr.id, "b" * 40, created_at=2100 + index))
    events = [*closed, *applied, *proposals]

    class _Shallow(_RecordingRelay):
        """A relay that honours `limit` the way a real one does: the first N hits, then stop."""

        def tagged(self, *, relays, kinds, tag, values, limit=50, a_tag=None, secret=None):
            self.asks.append({"kinds": list(kinds), "tag": tag, "values": list(values)})
            wanted = set(values)
            hits = [("wss://relay.example", event) for event in self.events
                    if int(event["kind"]) in kinds
                    and any(t[0] == tag and t[1] in wanted for t in event["tags"])]
            return hits[:limit]

    relay = _Shallow(events)
    reader = ngit.RelayPrs(["wss://relay.example"], ADDRESS,
                           fetcher=relay.many, status_fetcher=relay.tagged)

    feed = reader.statuses(ids)

    # 24 statuses over 12 roots: a single request capped at 20 loses the tail of the list.
    assert {c.pr_id for c in feed.closed} == set(ids)
    assert {m.pr_id for m in feed.merges} == set(ids)
    assert len(relay.asks) >= 2
    assert all(len(ask["values"]) <= ngit.STATUS_CHUNK for ask in relay.asks)


def test_a_status_naming_an_unknown_pr_changes_nothing(home, store):
    """The widened read is scoped by id: a status for a PR this board never linked is inert."""
    pr = make_pr("c5", commit="a" * 40)
    unknown = event_id("c6")
    relay = _RecordingRelay([
        _proposal_event("c5"),
        # An issue's resolution shares the repository `a`, so this one reaches the feed;
        # the bridge must not act on a root it never announced.
        _applied_event("c7", unknown, "b" * 40, a_tag=ADDRESS),
        # An `e`-only close for a PR the store does not link is never even asked for.
        _closed_event("c8", unknown),
    ])
    reader = _relay_reader(relay)
    made = Harness(home, store, prs=reader.events(0), statuses=reader.statuses)
    try:
        made.sync()
        task_id = review_tasks(made)[0]["id"]

        report = made.sync()

        assert made.task(task_id)["status"] == "ready"
        assert report.prs["completed"] == 0 and report.prs["blocked"] == 0
        assert [task["idempotency_key"] for task in made.tasks()] == [f"ngit:pr:{pr.id}"]
        assert [ask["values"] for ask in relay.asks if ask.get("tag") == "e"] == [[pr.id]]
    finally:
        made.close()


def test_a_status_returned_by_both_reads_is_counted_once():
    """The `#a` and `#e` reads overlap; a replayed older status must not undo a newer one."""
    pr_id = event_id("c9")
    merge = ngit_fold.Merge(pr_id=pr_id, commit="b" * 40, created_at=2000,
                       event_id=event_id("ca"))
    older = ngit_fold.Merge(pr_id=pr_id, commit="a" * 40, created_at=1000,
                       event_id=event_id("cb"))

    both = ngit_fold.merge_feeds(ngit_fold.PrFeed(merges=[merge]), ngit_fold.PrFeed(merges=[merge]))
    assert both.merges == [merge]
    # A status that names a commit is the evidence a card finishes on: an older one, or a
    # newer one with no commit, does not replace it.
    assert ngit_fold.merge_feeds(ngit_fold.PrFeed(merges=[merge]),
                            ngit_fold.PrFeed(merges=[older])).merges == [merge]
    assert ngit_fold.merge_feeds(
        ngit_fold.PrFeed(merges=[merge]),
        ngit_fold.PrFeed(merges=[ngit_fold.Merge(pr_id=pr_id, created_at=3000)])).merges == [merge]

# -- the trailing status sweep ------------------------------------------------
#
# The live shape (2026-11-08): the PR feed's cursor had reached 21:46:50 and the close had
# been published at 15:42:03, so every incremental read started *after* the close. Nothing
# re-read it, the link stayed `signalled`, and the board kept obeying an open PR. The sweep
# re-reads the two status kinds over a trailing window, every pass, and is the only reader
# that can still see that close.
#
# The clock is pinned, not read off the wall: the floor is `now - 24h`, so an ambient clock
# walked past this fixture's fixed close at 15:42 UTC on 2026-11-09 and the test failed for
# every run after that instant. These epochs keep the incident's shape relative to the
# pinned clock: the close six hours behind the poll cursor, the cursor three hours before
# "now".
SWEEP_NOW = 1794185210                                       # 2026-11-09 00:46:50Z


def test_a_close_behind_the_cursor_heals_on_the_next_pass(harness):
    """Acceptance (1): the sweep sees a close the incremental poll has moved past.

    Both ends of the gap are measured from the pinned clock, because the window they
    are measured against is: `now - sweep_hours`. The close sits deep in the default
    window so that shortening the window still breaks this test: that is the property
    it pins, and the pin is why the fixture cannot rot with the run date.
    """
    now = SWEEP_NOW
    harness.now = lambda: now
    pr, task_id = pr_with_review_task(harness)
    stopped = ngit_fold.Closed(pr_id=pr.id, event_id="9" * 64,
                          created_at=now - 20 * 3600)        # deep inside the 24h window
    reached = now - 2 * 3600                                 # the poll has read past the close
    harness.store.ngit_set_cursor(ADDRESS, "prs", reached)
    # The poll carries nothing: its window starts long after the close was published.
    harness.prs_data = ngit_fold.PrFeed()
    harness.sweep_data = ngit_fold.PrFeed(closed=[stopped])

    report = harness.sync()

    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "closed"
    row = harness.task(task_id)
    assert row["status"] == "blocked" and row["block_kind"] == "dependency"
    assert any("9" * 64 in comment["body"] for comment in harness.comments(task_id))
    assert report.prs["blocked"] == 1 and report.prs["swept"] == 1
    # The sweep read a window that reaches back past the close: its floor is exactly the
    # pinned clock minus the window, which is what makes this independent of the run date.
    assert harness.sweep_since[-1] == SWEEP_NOW - ngit_config.DEFAULT_SWEEP_HOURS * 3600
    assert harness.sweep_since[-1] <= stopped.created_at
    # ... because the window is (nearly) the whole default day, not a sliver of it: this is
    # the line a shortened `sweep_hours` breaks, and the reason the close above is 20h old.
    # The minute is slack for the clock read either side of the pass, so the pin has no tie.
    assert harness.sweep_since[-1] <= now - 23 * 3600 - 60
    # ... and left the cursor the proposals are read with exactly where it was.
    assert harness.store.ngit_cursor(ADDRESS, "prs") == str(reached)
    # The guard refuses the completion, naming the close: the card cannot be finished by it.
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "closed without a merge" in str(refused.value)


# -- a close is a close, whatever it says ------------------------------------

#: Two real kind-1632 closes from 2026-11-08, copied verbatim off relay.ngit.dev. Same
#: author, same relay set, same tags -- one names its reason, the other carries nothing.
#: The empty one was mistaken for an event the bridge drops, so it is pinned here: the
#: reader decides on kind and root tag, and `content` never enters into it.
CLOSES_FIXTURE = Path(__file__).parent / "fixtures" / "ngit-closes-2026-11-08.json"


def real_closes() -> list[dict]:
    return json.loads(CLOSES_FIXTURE.read_text(encoding="utf-8"))["events"]


def root_tag(event: dict) -> str:
    return next(tag[1] for tag in event["tags"] if tag[0] == "e" and tag[3] == "root")


def test_a_close_with_no_content_closes_its_pr_just_the_same():
    """`content` is the reason, not the signal: an empty close is still a close."""
    reasoned, silent = real_closes()
    assert reasoned["content"] and not silent["content"]  # the fixture's whole point
    for event in (reasoned, silent):
        stopped = ngit_fold.closed_from_event(event)
        assert stopped is not None
        assert stopped.event_id == event["id"]
        assert stopped.pr_id == root_tag(event)


def test_the_relay_reader_keeps_a_close_with_empty_content():
    """The feed the pass actually reads: the empty close survives the fetch and the fold."""
    _reasoned, silent = real_closes()
    feed = ngit.RelayPrs(["wss://relay.example"], ADDRESS,
                         fetcher=lambda **_: [silent]).events(0)

    assert [stopped.event_id for stopped in feed.closed] == [silent["id"]]
    assert [stopped.pr_id for stopped in feed.closed] == [root_tag(silent)]


def test_a_pass_with_no_news_does_not_reopen_a_released_guard(harness):
    """Silence is not evidence: an incremental window must not undo a terminal state.

    A status event can reach the relays after the pass whose window covered its timestamp,
    which puts it behind the cursor for good. The pass then sees nothing at all about the
    PR -- and rewriting `open` on that silence is what pinned a card whose content had
    already landed on master.
    """
    pr, task_id = pr_with_review_task(harness)
    harness.board.guard_pr(task_id, pr_id=pr.id, state="applied", tip="c0ffee",
                           merge_commit="a" * 40, detail="content landed as a" + "a" * 39)

    harness.prs_data = ([], [])  # this poll carried no news about the PR
    report = harness.sync()

    assert harness.board.guard_state(task_id)["state"] == "applied"
    assert guard_triggers(harness) == []
    assert report.prs["review_errors"] == 0
    # And the card is still completable: the guard has nothing left to refuse.
    assert harness.board.db.execute(
        "UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,)).rowcount == 1


def test_a_pass_with_no_news_does_not_reopen_a_closed_guard(harness):
    pr, task_id = pr_with_review_task(harness)
    harness.board.close_guard(task_id, event_id="9" * 64)

    harness.prs_data = ([], [])
    harness.sync()

    assert harness.board.guard_state(task_id)["state"] == "closed"
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "closed without a merge" in str(refused.value)


def test_a_close_behind_the_cursor_is_invisible_without_the_sweep(harness):
    """The same pass without the sweep: this is the state the bridge was stuck in for hours."""
    pr, task_id = pr_with_review_task(harness)
    harness.store.ngit_set_cursor(ADDRESS, "prs", 1794174410)
    harness.prs_data = ngit_fold.PrFeed()

    report = harness.sync()

    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "signalled"
    assert harness.task(task_id)["status"] == "ready"
    assert report.prs["blocked"] == 0


def test_the_sweep_never_re_announces_a_pr(harness):
    """Acceptance (2): status kinds only -- no second card, no second channel message."""
    pr, task_id = pr_with_review_task(harness)
    assert len(harness.tasks()) == 1 and len(harness.messages) == 1

    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1100)
    harness.prs_data = ngit_fold.PrFeed()
    harness.sweep_data = ngit_fold.PrFeed(merges=[merge])
    harness.sync()

    assert harness.task(task_id)["status"] == "done"
    assert len(harness.tasks()) == 1          # one card, still
    assert len(harness.messages) == 2         # the PR's announcement, then its merge
    assert harness.messages[-1][1].count("merged") == 1

    # The same window, read again on the next pass: the merge is decided once, not twice.
    report = harness.sync()
    assert len(harness.tasks()) == 1
    assert len(harness.messages) == 2
    assert report.posted == 0


def test_the_sweep_does_not_narrate_a_pr_the_bridge_never_announced(harness):
    """A status for an unknown PR root is not news: the bridge narrates what it watched."""
    harness.sweep_data = ngit_fold.PrFeed(
        merges=[ngit_fold.Merge(pr_id="7" * 64, commit="e" * 40, created_at=1100)],
        closed=[ngit_fold.Closed(pr_id="8" * 64, event_id="9" * 64, created_at=1200)])

    report = harness.sync()

    assert harness.tasks() == [] and harness.messages == []
    assert report.prs["swept"] == 2 and report.posted == 0


def test_the_report_carries_the_sweeps_own_count(harness):
    """Acceptance (3): `--dry-run --json` shows the sweep ran, and it writes nothing."""
    pr, task_id = pr_with_review_task(harness)
    harness.sweep_data = ngit_fold.PrFeed(
        closed=[ngit_fold.Closed(pr_id=pr.id, event_id="9" * 64, created_at=1200)])
    before = harness.store.ngit_cursor(ADDRESS, ngit.SWEEP_CURSOR)

    report = harness.sync(dry_run=True)
    payload = report.as_dict()

    assert payload["sweep_hours"] == ngit_config.DEFAULT_SWEEP_HOURS == 24
    assert payload["prs"]["swept"] == 1 and payload["prs"]["would_close"] == 1
    assert any(line.startswith("sweep:   1 applied/closed") for line in report.lines())
    # A dry run writes nothing, the sweep's cursor included, and the card is untouched.
    assert harness.store.ngit_cursor(ADDRESS, ngit.SWEEP_CURSOR) == before
    assert harness.task(task_id)["status"] == "ready"


def test_a_failing_sweep_is_a_report_line_not_a_lost_pass(harness):
    """A relay that will not answer for the status kinds must not cost the pass its news."""
    harness.prs_data = ([make_pr("c9")], [])
    harness.sweep_data = ngit.NgitError("relay timed out")

    report = harness.sync()

    assert report.posted == 1 and report.prs["signalled"] == 1
    assert report.errors == []                       # best effort: not a failed pass
    assert any("sweep: relay timed out" in note for note in report.notes)
    # Nothing was read, so nothing claims the window was covered.
    assert harness.store.ngit_cursor(ADDRESS, ngit.SWEEP_CURSOR) is None


def test_the_sweep_window_extends_over_the_gap_since_the_last_sweep(harness):
    """A pass that was down for longer than the window still covers what it missed."""
    harness.now = lambda: SWEEP_NOW
    harness.store.ngit_set_cursor(ADDRESS, ngit.SWEEP_CURSOR, 1794000000)

    harness.sync()

    assert harness.sweep_since[0] == 1794000000
    assert int(harness.store.ngit_cursor(ADDRESS, ngit.SWEEP_CURSOR)) == SWEEP_NOW


def test_sweep_hours_zero_turns_the_sweep_off(harness):
    harness.config = ngit_config.BridgeConfig(assignee="default", lookback_hours=0, sweep_hours=0)

    report = harness.sync()

    assert harness.sweep_since == []
    assert report.sweep_hours == 0 and report.prs["swept"] == 0
    assert harness.store.ngit_cursor(ADDRESS, ngit.SWEEP_CURSOR) is None


def test_the_sweep_source_asks_for_the_two_status_kinds_only():
    """The relay read names applied and closed, with the repository address, and nothing else."""
    seen: dict = {}
    events = [
        {"id": "a" * 64, "kind": ngit_fold.KIND_APPLIED, "pubkey": REPO_OWNER, "created_at": 1000,
         "tags": [["a", ADDRESS], ["e", "b" * 64], ["merge-commit", "c" * 40]]},
        {"id": "d" * 64, "kind": ngit_fold.KIND_CLOSED, "pubkey": REPO_OWNER, "created_at": 1100,
         "tags": [["a", ADDRESS], ["e", "b" * 64]]},
        # A proposal in the same answer is ignored: the sweep's source never reads one.
        {"id": "e" * 64, "kind": ngit_fold.KIND_PR, "pubkey": REPO_OWNER, "created_at": 1200,
         "tags": [["a", ADDRESS], ["subject", "Old news"], ["branch-name", "pr/old"],
                  ["c", "f" * 40]]},
    ]

    def fetcher(**kwargs):
        seen.update(kwargs)
        return list(events)

    feed = ngit.RelayPrs(["wss://relay.example"], ADDRESS, fetcher=fetcher).sweep(500)

    assert seen["kinds"] == [ngit_fold.KIND_APPLIED, ngit_fold.KIND_CLOSED]
    assert seen["a_tag"] == ADDRESS and seen["since"] == 500
    assert [(merge.pr_id, merge.commit) for merge in feed.merges] == [("b" * 64, "c" * 40)]
    assert [stopped.pr_id for stopped in feed.closed] == ["b" * 64]
    assert feed.prs == [] and feed.revisions == []


def test_a_swept_status_never_replaces_a_newer_one_the_poll_carried():
    """Overlap is normal; the newer event wins, so a replayed older copy cannot undo it."""
    newer = ngit_fold.Merge(pr_id="a" * 64, commit="b" * 40, created_at=2000)
    older = ngit_fold.Merge(pr_id="a" * 64, commit="c" * 40, created_at=1000)

    merged = ngit_fold.with_statuses(ngit_fold.PrFeed(merges=[newer]), ngit_fold.PrFeed(merges=[older]))

    assert [(merge.commit, merge.created_at) for merge in merged.merges] == [("b" * 40, 2000)]


def test_a_pass_with_no_news_does_not_reopen_an_approved_guard(harness):
    """An approval is terminal too: no-news silence must not re-make the refusal.

    A reviewer's approving verdict releases the guard so the card can be finished. The row
    stays `approved` -- and a pass that learned nothing about the PR must leave it alone.
    Rewriting `open` would re-make the trigger and refuse a completion the verdict earned,
    which is the exact loop cdc7550 exists to close.
    """
    pr, task_id = pr_with_review_task(harness)
    harness.board.approve_guard(task_id, verdict="a" * 64)

    harness.prs_data = ([], [])
    harness.sync()

    assert harness.board.guard_state(task_id)["state"] == "approved"
    assert guard_triggers(harness) == []
    # The card is still completable: an approval has nothing left to refuse.
    assert harness.board.db.execute(
        "UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,)).rowcount == 1


def test_a_revision_after_an_approval_reopens_the_card_and_the_guard(harness):
    """An approval covers the tip it saw; a newer tip must not inherit its release.

    The approving verdict finishes the card and drops the refusal trigger, which is the
    intended path. A revision then arrives at a new tip, and `_revisions` reopens the card
    precisely because the old verdict is stale -- so the guard must stop saying `approved`
    at the old tip. Otherwise the reopened card is unguarded: nothing re-makes the trigger
    the approval dropped, and a worker's word finishes a PR no approval covers.
    """
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)
    park_with_verdict(harness, task_id, "approved")
    report = harness.sync()

    # The approval's own path: the card is finished, the trigger is gone.
    assert report.prs["approved"] == 1
    assert harness.task(task_id)["status"] == "done"
    assert harness.board.guard_state(task_id)["state"] == "approved"
    assert guard_triggers(harness) == []

    revision = revision_of(pr, "b" * 40, created_at=3000, event="2")
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision])
    report = harness.sync()

    assert report.prs["reopened"] == 1
    assert harness.task(task_id)["status"] == "ready"
    held = harness.board.guard_state(task_id) or {}
    assert held.get("state") == "open", held
    assert held.get("tip") == "b" * 40, held
    assert guard_triggers(harness) == [f"ngit_pr_done_{task_id}"]
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "open at " + "b" * 12 in str(refused.value)


def test_a_pass_with_no_news_still_holds_an_open_guard(harness):
    """The control: monotonic does not mean toothless -- an open guard keeps refusing."""
    pr, task_id = pr_with_review_task(harness)

    harness.prs_data = ([], [])
    harness.sync()

    assert harness.board.guard_state(task_id)["state"] == "open"
    assert guard_triggers(harness) == [f"ngit_pr_done_{task_id}"]
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "open at c0ffee" in str(refused.value)


def test_re_guarding_an_unchanged_pr_does_not_bump_the_schema_version(harness):
    """A quiet pass leaves the trigger alone: DROP+CREATE is a schema change.

    The kernel includes `PRAGMA schema_version` in the board file's identity, so a pass
    that moved it made every long-lived session treat the board as migrated externally and
    re-probe it -- and the re-probe is where a worker's stale WAL sidecars turn into a
    spurious "database disk image is malformed". An unchanged refusal is not worth that.
    """
    pr, task_id = pr_with_review_task(harness)
    schema_before = harness.board.db.execute("PRAGMA schema_version").fetchone()[0]

    harness.prs_data = ([], [])
    harness.sync()
    harness.sync()

    assert harness.board.db.execute("PRAGMA schema_version").fetchone()[0] == schema_before
    assert guard_triggers(harness) == [f"ngit_pr_done_{task_id}"]
    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "open at c0ffee" in str(refused.value)


def test_a_moved_refusal_still_rebuilds_the_guard_trigger(harness):
    """The skip is on unchanged SQL only: a moved tip re-arms the refusal at the new tip."""
    pr, task_id = pr_with_review_task(harness)

    harness.board.guard_pr(task_id, pr_id=pr.id, state="open", tip="d" * 40,
                           evidence="nothing applied")

    with pytest.raises(sqlite3.IntegrityError) as refused:
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))
    assert "open at " + "d" * 12 in str(refused.value)


# -- the acceptance command runs on a host, and the host may not be ready ----------
#
# The test below runs the real `hermes kanban complete` against the harness board, so it is
# an integration test with an installed CLI. `shutil.which` only answers "a binary exists":
# with an empty `$HOME` the binary is there and every verb first provisions a dependency
# environment for that data root -- minutes of installer work, and nothing to do with the
# guard. Setting `HERMES_HOME` to the harness home does not help; a root with no committed
# environment is precisely what makes the launcher build one. So the child is told not to
# install anything (`HERMES_DISABLE_LAZY_INSTALLS`, the launcher's own switch), which leaves
# an unready host refusing in milliseconds with the reason instead of provisioning, and the
# CLI is asked one cheap question first (`list`: the same bootstrap, no mutation) on a
# deadline for the case where it does not answer at all.

CLI_PROBE_SECONDS = 20


def cli_not_ready(hermes: str, env: dict) -> str | None:
    """Why the `hermes` CLI cannot be driven on this host, or None when it answers.

    The probe's own session is what makes the deadline honest: a launcher that starts
    work has children, and killing only the process we can see would leave that work
    running after the skip.
    """
    try:
        probe = subprocess.Popen(
            [hermes, "kanban", "--board", BOARD, "list"], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    except OSError as exc:
        return f"the hermes CLI could not be started: {exc}"
    try:
        out, err = probe.communicate(timeout=CLI_PROBE_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(probe.pid, signal.SIGKILL)
        try:
            probe.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # something it spawned left the session
            probe.kill()
            probe.communicate()
        return (f"`hermes kanban list` did not answer in {CLI_PROBE_SECONDS}s on this host, "
                f"so the acceptance command would time out rather than be refused")
    if probe.returncode != 0:
        said = " ".join((err or out or "").split())
        return (f"`hermes kanban list` exited {probe.returncode} on this host"
                + (f": {said[:200]}" if said else ""))
    return None


def test_the_cli_refuses_an_open_pr_card(harness):
    """The acceptance command, run for real against the harness board.

    The host is not the subject, so a CLI that cannot answer is skipped for: its silence
    would be an environmental failure wearing a red test's clothes.
    """
    hermes = shutil.which("hermes") or ""
    if not hermes:
        pytest.skip("the hermes CLI is not installed on this host")
    env = {key: value for key, value in os.environ.items()
           if key not in ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_TASK",
                          "HERMES_KANBAN_BOARD", "HERMES_KANBAN_DB", "HERMES_KANBAN_HOME")}
    env["HERMES_KANBAN_HOME"] = str(harness.home)
    # A test may read the host; it may not install a runtime on it. With lazy installs
    # refused, a data root that has no environment answers `hermes pm repair` instead of
    # spending a minute building one inside the suite.
    env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    not_ready = cli_not_ready(hermes, env)
    if not_ready:
        pytest.skip(not_ready)
    pr, task_id = pr_with_review_task(harness)

    done = subprocess.run(
        [hermes, "kanban", "--board", BOARD, "complete", task_id, "--summary", "probe"],
        capture_output=True, text=True, env=env, timeout=120)

    assert done.returncode != 0
    assert pr.id[:8] in done.stderr and "open at c0ffee" in done.stderr
    assert harness.task(task_id)["status"] == "ready"


def test_a_task_that_cannot_be_made_still_posts_the_notice(home, store):
    pr = make_pr("b8")
    made = Harness(home, store, prs=([pr], []))
    real_create = made.board.create
    failures = {"left": 1}

    def flaky_create(**kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise ngit.BoardError("could not create a task on /boards/x: database is locked")
        return real_create(**kwargs)

    made.board.create = flaky_create
    try:
        report = made.sync()

        # The channel still hears about the PR, and why no task came with it.
        assert len(made.messages) == 1
        text = made.messages[0][1]
        assert "ready for review" in text and pr.nevent in text
        assert "no review task" in text and "database is locked" in text
        assert review_tasks(made) == []
        assert report.prs["review_errors"] == 1
        assert any("database is locked" in error for error in report.errors)
        # Nothing was stepped over: the cursor may not move past a PR still missing its task.
        assert made.store.ngit_cursor(ADDRESS, "prs") is None

        # The next poll makes the task -- and does not repeat the message it already sent.
        again = made.sync()
        assert len(made.messages) == 1
        task = review_tasks(made)[0]
        assert again.prs["tasks"] == 1 and again.prs["review_errors"] == 0
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["task_id"] == task["id"]
    finally:
        made.close()


def test_a_dry_run_writes_no_review_task(harness):
    pr = make_pr("c2")
    harness.prs_data = ([pr], [])

    harness.sync(dry_run=True)

    assert harness.tasks() == []
    assert harness.messages == []


def test_reviews_can_be_turned_off_without_losing_the_pr_message(home, store):
    pr = make_pr("c3")
    made = Harness(home, store, prs=([pr], []))
    made.config = bridge_config(assignee="default", lookback_hours=0, reviews=False)
    try:
        made.sync()
        assert review_tasks(made) == []
        assert len(made.messages) == 1
        assert "ready for review" in made.messages[0][1]
    finally:
        made.close()


def test_board_task_done_is_written_once(home):
    board = Board(home / "kanban" / "boards" / BOARD / "kanban.db")
    try:
        task_id = board.create(title="Review PR", body="", assignee="default",
                               status="ready")
        assert board.complete(task_id, author="ngit", comment="merged as abc") is True
        row = board.task(task_id)
        assert row["status"] == "done" and row["completed_at"] and row["result"]
        assert [c["body"] for c in board.comments(task_id)] == ["merged as abc"]

        assert board.complete(task_id, author="ngit", comment="merged again") is False
        assert [c["body"] for c in board.comments(task_id)] == ["merged as abc"]
    finally:
        board.close()


def test_default_branch_comes_from_the_checkout(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    # What a clone knows: the remote's HEAD names the branch PRs target.
    subprocess.run(["git", "-C", str(repo), "symbolic-ref", "refs/remotes/origin/HEAD",
                    "refs/remotes/origin/trunk"], check=True)
    assert ngit.default_branch(repo) == "trunk"


def test_default_branch_says_nothing_where_git_cannot(tmp_path):
    assert ngit.default_branch(tmp_path) == ""


# -- the label the PR carries -------------------------------------------------

def label_detail(harness, pr_id: str) -> dict:
    """What the link row says about the label: the last set published and its events."""
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr_id) or {}
    return json.loads(link.get("detail") or "{}")


def set_review_status(harness, task_id: str, status: str, *, force: bool = False) -> None:
    """Move a card the way the board would, except where a test is simulating history.

    `done` on a PR card is refused by the guard now (`done` requires `applied`), so the
    label tests use `review` -- the state a finished review actually sits in until its
    merge lands. `force=True` drops that card's trigger first, for the one test that
    simulates a card completed before the guard existed.
    """
    if force:
        harness.board.db.execute(f"DROP TRIGGER IF EXISTS ngit_pr_done_{task_id}")
    harness.board.db.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))


def hand_queued_review_task(harness, pr, *, subject: str = "re-review") -> str:
    """A review card the bridge did not make: what a reviewer queues for a revision."""
    return harness.board.create(
        title=f"Review PR {pr.id[:8]}: {subject}",
        body=f"Re-review of PR `{pr.id}`: review the tip, then report a verdict.",
        assignee="review", status="ready", created_by="holly")


def review_verdict(harness, pr_id: str, label: str, *, event_id: str = "",
                   created_at: int = 2000, relay: str = "wss://relay.example",
                   body: str = "", author: str = REVIEW_HEX) -> str:
    """One verdict comment on the PR root, as a reviewer publishes it."""
    event_id = event_id or (label[:1] or "v").ljust(64, "0")
    text = body or f"Verdict: {label}\n\nThe reviewer's reasons."
    verdict = ngit_labels.Verdict(label=label, event_id=event_id,
                                  created_at=created_at, relay=relay, body=text,
                                  author=author)
    harness.verdicts[pr_id] = verdict
    # The relay read carries the whole thread, newest first: an earlier verdict stays in
    # the history after a newer one replaces it as the one in force.
    harness.histories[pr_id] = (verdict,) + tuple(
        older for older in harness.histories.get(pr_id, ())
        if older.event_id != event_id)
    return event_id


def carry_label(harness, pr_id: str, value: str, event_id: str, *,
                relay: str = "wss://relay.example", author: str = SELF_HEX,
                content: str = "") -> None:
    """A label event already on a relay: what an earlier publish of that key left behind."""
    harness.carried[pr_id] = (*harness.carried.get(pr_id, ()),
                              ngit_labels.Label(value=value, event_id=event_id,
                                                created_at=1000, relay=relay,
                                                author=author, content=content))


def pr_with_review_task(harness, seed: str = "e1", *, commit: str = "c0ffee") -> tuple:
    pr = make_pr(seed, commit=commit)
    harness.prs_data = ([pr], [])
    harness.sync()
    return pr, review_tasks(harness)[0]["id"]


def test_a_new_pr_is_labelled_review_required_exactly_once(harness):
    pr, _task = pr_with_review_task(harness)

    assert harness.label_calls == [(pr.id, ADDRESS, ("review-required",), ())]
    detail = label_detail(harness, pr.id)
    assert detail["label"] == ["review-required"]
    assert len(detail["label_events"]) == 1

    # Two polls, one event: the label is on the PR, not republished in a loop.
    harness.prs_data = ([], [])
    report = harness.sync()
    assert len(harness.label_calls) == 1
    assert report.prs["labels"] == 0


def test_a_new_verdict_replaces_the_previous_label_rather_than_adding_to_it(harness):
    """changes-requested -> approved: the reviewer's newer label is the one that survives."""
    pr, _task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "changes-requested", event_id="c" * 64, created_at=1000)
    harness.prs_data = ([], [])
    harness.sync()
    assert harness.review_label_calls[-1][:2] == (pr.id, "changes-requested")
    # The bridge's own `review-required` is gone -- it was the queue's word, and the review
    # has now been given. The reviewer's label is the only one left.
    values = {label.value for label in harness.carried[pr.id]}
    assert values == {"changes-requested"}

    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)
    report = harness.sync()

    assert harness.review_label_calls[-1][:2] == (pr.id, "approved")
    assert {label.value for label in harness.carried[pr.id]} == {"approved"}
    assert report.prs["review_labels"] == 1
    # The bridge's own key never signed either verdict word: every label it published is a
    # queue word, and its last call only retracted the `review-required` it wrote before.
    for _pr, _address, add, _retract in harness.label_calls:
        assert not (set(add) & set(ngit_labels.VERDICT_LABELS))


def test_a_label_from_another_writer_is_left_alone(harness):
    """The bridge can only retract its own words; a foreign label is read, not deleted."""
    pr, _task = pr_with_review_task(harness)
    foreign = "o" * 64
    # An earlier writer's label, on a key that is not the gateway's. The bridge sees it in
    # the read -- so it can report it -- but NIP-09 would not delete it even if it tried.
    carry_label(harness, pr.id, "in-review", foreign, author=TRUSTED_HEX)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)

    harness.sync()

    assert foreign in {label.event_id for label in harness.carried[pr.id]}
    retracted = {event for _pr, _address, _add, retract in harness.label_calls
                 for event in retract}
    assert foreign not in retracted
    assert {label.value for label in harness.carried[pr.id]} == {"in-review", "approved"}


def test_a_label_the_link_row_never_recorded_is_still_retracted(harness):
    """A label event only the relay knows about is what a different writer leaves behind."""
    pr, _task = pr_with_review_task(harness)
    foreign = "s" * 64
    carry_label(harness, pr.id, "stale", foreign)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)

    harness.sync()

    retracted = harness.label_calls[-1][3]
    assert foreign in retracted
    assert set(label_detail(harness, pr.id)["label"]) == {"approved"}


def test_a_second_live_label_with_the_same_value_is_retracted(harness):
    """Two publishes of `review-required` leave two live events: one stays, one goes."""
    pr, _task = pr_with_review_task(harness)
    survivor = tuple(label_detail(harness, pr.id)["label_events"])
    assert len(survivor) == 1
    # A second pass published the same word: both events are live, and a value test cannot
    # see the pair.
    duplicate = "8" * 64
    carry_label(harness, pr.id, "review-required", duplicate)

    report = harness.sync()

    assert harness.label_calls[-1] == (pr.id, ADDRESS, (), (duplicate,))
    detail = label_detail(harness, pr.id)
    assert detail["label"] == ["review-required"]
    assert tuple(detail["label_events"]) == survivor
    # Nothing was published: the counter says "labels published", and this pass removed one.
    assert report.prs["labels"] == 0
    assert any("retracted 1 other live label event" in note for note in report.notes)


@pytest.mark.parametrize("wanted_shape", ["with-a", "without-a"])
def test_the_pass_leaves_one_label_when_a_pr_carries_both_shapes(harness, wanted_shape):
    """Two live labels on one PR: one carries the repository's `a`, one carries none.

    The `a`-less event is the shape `ngit pr label` writes. A read filtered on `#a` is a
    conjunction, so it never saw that event -- the pass could neither adopt it as the label
    that belongs nor retract it as the leftover, and the PR kept two review states. Read by
    `e` alone, whichever shape carries the desired word survives and the other is retracted.
    """
    pr = make_pr("e7")
    harness.prs_data = ([pr], [])
    addresses = {"with-a": ADDRESS, "without-a": ""}
    other_shape = "without-a" if wanted_shape == "with-a" else "with-a"
    wanted_event, leftover_event = "w" * 64, "l" * 64
    # `review-required` is what a new PR with a review card should carry; the `approved` is
    # a leftover from an earlier writer whichever shape holds it.
    carried = {wanted_shape: ("review-required", wanted_event),
               other_shape: ("approved", leftover_event)}
    events = [relay_label("wss://a.example", value=value, event_id=event_id, pr_id=pr.id,
                          address=addresses[shape])
              for shape, (value, event_id) in carried.items()]

    def fetch(**kwargs):
        return [] if kwargs["kinds"] == [ngit_fold.KIND_COMMENT] \
            else relay_answer(events, kwargs.get("a_tag") or "")

    harness.state = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch)
    report = harness.sync()

    assert len(harness.label_calls) == 1
    pr_id, address, add, retract = harness.label_calls[0]
    # No publish: the label that belongs is already live, in one of the two shapes.
    assert (pr_id, address, add) == (pr.id, ADDRESS, ())
    assert retract == (leftover_event,)
    detail = label_detail(harness, pr.id)
    assert detail["label"] == ["review-required"]
    assert detail["label_events"] == [wanted_event]
    assert report.prs["labels"] == 0


def test_a_duplicate_neither_the_row_nor_the_relay_names_keeps_the_newest(harness):
    """The row names an event that is gone; two live duplicates remain. Newest survives."""
    pr, _task = pr_with_review_task(harness)
    older, newer = "7" * 64, "8" * 64
    harness.carried[pr.id] = (
        ngit_labels.Label("review-required", older, created_at=1000,
                          relay="wss://relay.example", author=SELF_HEX),
        ngit_labels.Label("review-required", newer, created_at=3000,
                          relay="wss://relay.example", author=SELF_HEX))

    harness.sync()

    assert harness.label_calls[-1] == (pr.id, ADDRESS, (), (older,))
    detail = label_detail(harness, pr.id)
    assert detail["label"] == ["review-required"]
    assert detail["label_events"] == [newer]


def test_a_row_that_says_review_required_over_a_stale_relay_label_republishes_it(harness):
    """The row is not evidence the label is live: publish when no live event carries it."""
    pr, _task = pr_with_review_task(harness)
    lost = tuple(label_detail(harness, pr.id)["label_events"])
    stale = "9" * 64
    harness.carried[pr.id] = (
        ngit_labels.Label("in-review", stale, created_at=500, relay="wss://relay.example",
                          author=SELF_HEX),)

    report = harness.sync()

    assert harness.label_calls[-1] == (pr.id, ADDRESS, ("review-required",), (stale,))
    detail = label_detail(harness, pr.id)
    assert detail["label"] == ["review-required"]
    assert len(detail["label_events"]) == 1 and detail["label_events"][0] not in lost
    assert report.prs["labels"] == 1


def test_no_verdict_and_no_review_card_carries_no_label(harness):
    """Reviews turned off: no card, no verdict, no label -- and a leftover is removed."""
    harness.config = bridge_config(assignee="default", lookback_hours=0, reviews=False)
    pr = make_pr("f1", commit="c1")
    harness.prs_data = ([pr], [])
    leftover = "r" * 64
    carry_label(harness, pr.id, "review-required", leftover)

    report = harness.sync()

    assert harness.label_calls == [(pr.id, ADDRESS, (), (leftover,))]
    assert label_detail(harness, pr.id)["label"] == []
    assert report.prs["labels"] == 0


def test_no_verdict_and_no_review_card_publishes_nothing_when_there_is_nothing_to_remove(harness):
    harness.config = bridge_config(assignee="default", lookback_hours=0, reviews=False)
    pr = make_pr("f2", commit="c2")
    harness.prs_data = ([pr], [])

    harness.sync()

    assert harness.label_calls == []


def test_the_bridge_key_never_signs_a_verdict_label(harness):
    """`approved` and `changes-requested` are the reviewer's words, never the gateway's."""
    pr, _task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "changes-requested", event_id="c" * 64, created_at=2000)
    harness.sync()
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=4000)
    harness.sync()
    revision = ngit_fold.Revision(pr_id=pr.id, commit="d1ff" * 10, created_at=5000,
                                  event_id="1" * 64)
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision])
    harness.sync()

    # Every label the gateway's publisher was asked to add is a queue word.
    for _pr, _address, add, _retract in harness.label_calls:
        assert not (set(add) & set(ngit_labels.VERDICT_LABELS))
    # Every live verdict label was signed by the review key, not the gateway's.
    verdict_labels = [label for label in harness.carried[pr.id]
                      if label.value in ngit_labels.VERDICT_LABELS]
    assert verdict_labels
    assert {label.author for label in verdict_labels} == {REVIEW_HEX}


def test_with_the_review_key_removed_no_approval_is_published_and_the_label_stays(harness):
    """The act fails whole: no comment, no label, and the queue word is untouched."""
    pr, task_id = pr_with_review_task(harness)
    harness.verdict_publisher = None
    review_task_comment(harness, task_id, "Verdict: approved")
    before = list(harness.label_calls)

    report = harness.sync()

    assert harness.verdict_calls == []
    assert harness.review_label_calls == []
    assert harness.label_calls == before
    assert label_detail(harness, pr.id)["label"] == ["review-required"]
    assert report.prs["verdicts"] == 0 and report.prs["review_labels"] == 0


def test_a_revision_after_a_verdict_reads_stale_not_review_required(harness):
    """An approval that no longer covers the head is stale, not 'nobody reviewed this'."""
    pr, _task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)
    harness.prs_data = ([], [])
    harness.sync()
    approved = {label.value: label.event_id for label in harness.carried[pr.id]}

    revision = ngit_fold.Revision(pr_id=pr.id, commit="d1ff" * 10, created_at=3000,
                             event_id="1" * 64)
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision])
    report = harness.sync()

    assert harness.label_calls[-1] == (pr.id, ADDRESS, ("stale",), ())
    assert label_detail(harness, pr.id)["label"] == ["stale"]
    assert report.prs["labels"] == 1
    # The reviewer's approval stays visible: the bridge marks it stale rather than deleting
    # a signature that is not its own.
    assert approved["approved"] in {label.event_id for label in harness.carried[pr.id]}


def test_a_re_review_verdict_moves_the_label_and_the_anchor(harness):
    """The newest verdict comment is the one in force, not the first one published."""
    pr, _task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "changes-requested", event_id="c" * 64, created_at=2000)
    harness.sync()
    assert harness.review_label_calls[-1][:2] == (pr.id, "changes-requested")

    review_verdict(harness, pr.id, "approved", event_id="b" * 64, created_at=4000)
    harness.prs_data = ([], [])
    report = harness.sync()

    assert harness.review_label_calls[-1][:2] == (pr.id, "approved")
    assert label_detail(harness, pr.id)["label"] == ["approved"]
    assert report.prs["review_labels"] == 1


def test_relay_disagreement_newest_verdict_wins_and_the_pass_names_the_relay(harness):
    pr, _task = pr_with_review_task(harness)
    harness.readings[pr.id] = (("wss://relay.example", "changes-requested", 1000),
                               ("wss://other.example", "approved", 2000))
    harness.verdicts[pr.id] = ngit_labels.Verdict(
        label="approved", event_id="a" * 64, created_at=2000, relay="wss://other.example",
        author=REVIEW_HEX)

    report = harness.sync()

    assert harness.review_label_calls[-1][:2] == (pr.id, "approved")
    assert label_detail(harness, pr.id)["label_relay"] == "wss://other.example"
    notes = "\n".join(report.notes)
    assert "wss://other.example" in notes and "disagreed" in notes


def test_an_unreadable_newest_verdict_leaves_the_label_alone_and_says_why(harness):
    pr, _task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)
    harness.sync()
    published = len(harness.label_calls)

    harness.verdicts[pr.id] = ngit_labels.Verdict(
        label="", event_id="u" * 64, created_at=3000, relay="wss://relay.example",
        readable=False)
    report = harness.sync()

    assert len(harness.label_calls) == published
    assert label_detail(harness, pr.id)["label"] == ["approved"]
    notes = "\n".join(report.notes)
    assert "u" * 64 in notes and "cannot be read" in notes


def test_a_pr_the_relay_read_did_not_answer_for_keeps_its_label(harness):
    pr, _task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)
    harness.sync()
    published = len(harness.label_calls)

    harness.state = lambda pr_ids: ngit.ReadState(errors=("relay read failed",))
    report = harness.sync()

    assert len(harness.label_calls) == published
    assert label_detail(harness, pr.id)["label"] == ["approved"]
    assert any("left as it is" in note for note in report.notes)


def test_the_relay_state_is_read_once_for_the_whole_pass(harness):
    pr, _task = pr_with_review_task(harness)
    other = make_pr("f3", commit="c3", branch="pr/other")
    harness.prs_data = ([other], [])
    harness.read_calls.clear()

    harness.sync()

    assert harness.read_calls == [(pr.id, other.id)]


def test_a_merge_leaves_the_last_verdict_in_place_and_closes_the_task(harness):
    pr, task = pr_with_review_task(harness)
    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=2000)
    harness.sync()
    published = len(harness.label_calls)

    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=3000)
    harness.prs_data = ([pr], [merge])
    report = harness.sync()

    assert harness.task(task)["status"] == "done"
    assert report.prs["merged"] == 1
    # No new label: a merge does not rewrite the verdict it was decided on.
    assert len(harness.label_calls) == published
    assert label_detail(harness, pr.id)["label"] == ["approved"]


def test_a_label_that_could_not_be_published_is_retried_not_believed(home, store):
    failures = {"left": 1}

    def flaky(pr_id, address, add, retract=()):
        if failures["left"]:
            failures["left"] -= 1
            return ngit_labels.LabelResult(ok=False, error="blocked: not today")
        return ngit_labels.LabelResult(ok=True, events=("ab" * 32,), retracted=True, relays=1)

    made = Harness(home, store, labeler=flaky)
    pr = make_pr("e3", commit="c1")
    made.prs_data = ([pr], [])
    try:
        report = made.sync()
        assert report.prs["label_errors"] == 1
        assert any("blocked: not today" in error for error in report.errors)
        # Nothing was recorded as published, so the next poll tries again.
        assert "label" not in label_detail(made, pr.id)

        made.prs_data = ([], [])
        again = made.sync()
        assert again.prs["labels"] == 1
        assert label_detail(made, pr.id)["label"] == ["review-required"]
    finally:
        made.close()


def test_a_pr_announced_before_labels_existed_is_not_retrofitted(home, store):
    made = Harness(home, store)
    pr = make_pr("e4", commit="c2")
    made.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, state="signalled", board=BOARD,
                              detail={"subject": pr.subject})
    made.prs_data = ([], [])
    try:
        made.sync()
        assert made.label_calls == []
    finally:
        made.close()


def test_labels_can_be_turned_off(home, store):
    made = Harness(home, store)
    made.config = bridge_config(assignee="default", lookback_hours=0, labels=False)
    pr = make_pr("e5", commit="c3")
    made.prs_data = ([pr], [])
    try:
        report = made.sync()
        assert made.label_calls == []
        assert report.prs["labels"] == 0 and report.prs["label_errors"] == 0
        assert "label" not in label_detail(made, pr.id)
    finally:
        made.close()


def test_a_dry_run_publishes_no_label(harness):
    pr = make_pr("e6", commit="c4")
    harness.prs_data = ([pr], [])
    report = harness.sync(dry_run=True)

    assert harness.label_calls == []
    assert report.prs["would_post"] == 1


def test_a_pr_first_seen_already_merged_gets_no_label(harness):
    """`review-required` on a PR that is already merged would be a lie in the LABELS column."""
    pr = make_pr("e7", commit="c5")
    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1100)
    harness.prs_data = ([pr], [merge])

    harness.sync()

    assert harness.label_calls == []


def test_a_proposal_with_no_tip_tag_is_still_labelled(harness):
    """A kind-1618 that names no commit is still a PR waiting for a review."""
    pr = make_pr("ea", commit="")
    harness.prs_data = ([pr], [])

    harness.sync()

    assert harness.label_calls == [(pr.id, ADDRESS, ("review-required",), ())]


def test_a_late_review_task_does_not_drop_the_label_state(harness):
    """`_note_review` merges into the link's detail; replacing it would lose the event ids."""
    pr = make_pr("eb", commit="c6")
    harness.prs_data = ([pr], [])
    harness.sync()
    assert label_detail(harness, pr.id)["label"] == ["review-required"]
    # Now the state a link from before review tasks existed is in: signalled, no task,
    # and a recorded failure to make one. `ngit_link_save` keeps a task id it is not given
    # (`COALESCE`), so the row is cut back by hand -- otherwise `_late_review_task` returns
    # on the id the previous poll wrote and the merge is never exercised.
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)
    detail = label_detail(harness, pr.id)
    detail["task_error"] = "database is locked"
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, state="signalled",
                                 board=BOARD, detail=detail)
    harness.board.db.execute("UPDATE tasks SET idempotency_key = NULL WHERE id = ?",
                             (link["task_id"],))
    harness.store.db.execute(
        "UPDATE ngit_links SET task_id = NULL WHERE repo = ? AND kind = ? AND source_id = ?",
        (ADDRESS, ngit_fold.KIND_PR, pr.id))
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["task_id"] is None

    harness.prs_data = ([pr], [])
    harness.sync()

    after = label_detail(harness, pr.id)
    late = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["task_id"]
    assert late and late != link["task_id"]
    assert after["label"] == ["review-required"]
    assert after["label_events"] == detail["label_events"]
    assert harness.task(link["task_id"]) is not None


def test_the_label_vocabulary_is_a_config_default():
    assert ngit_config.BridgeConfig.from_config({}).labels is True
    assert ngit_config.BridgeConfig.from_config({"labels": False}).labels is False


def test_the_maintainer_revision_rule_is_a_config_default():
    """The YAML parse is what turns the widened default off: a key read under the wrong name
    would leave a `maintainer_revisions: false` deployment on the widened rule."""
    assert ngit_config.BridgeConfig.from_config({}).maintainer_revisions is True
    assert ngit_config.BridgeConfig.from_config(
        {"maintainer_revisions": False}).maintainer_revisions is False


# -- one card per PR: a revision reopens it, never duplicates -----------------

def pr_links(harness) -> list[dict]:
    """Every PR link the bridge holds for the one repository, regardless of the PR."""
    return harness.store.ngit_links(ADDRESS, ngit_fold.KIND_PR)


def root_links(harness) -> list[dict]:
    """The PR roots the bridge owns a card for; a fold's alias row is not one."""
    return [row for row in pr_links(harness)
            if not str(row["state"]).startswith(ngit_fold.SKIPPED_PREFIX)]


def revision_of(pr, tip: str, *, created_at: int = 2000, event: str = "1") -> ngit_fold.Revision:
    return ngit_fold.Revision(pr_id=pr.id, commit=tip, created_at=created_at,
                              event_id=event * 64)


def test_two_passes_over_two_revisions_keep_one_card_and_one_link(harness):
    """The card is the queue, the PR is the record: two revisions, still one of each."""
    pr = make_pr("f1", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]

    for number, tip in enumerate(("b" * 40, "c" * 40), start=2):
        # The worker finished its review and handed the card back.
        set_review_status(harness, task_id, "review")
        harness.prs_data = ngit_fold.PrFeed(revisions=[
            revision_of(pr, tip, created_at=1000 * number, event=str(number))])
        report = harness.sync()

        assert report.prs["revisions"] == 1 and report.prs["reopened"] == 1
        assert harness.task(task_id)["status"] == "ready"
        assert tip in harness.comments(task_id)[-1]["body"]
        assert len(harness.tasks()) == 1
        assert len(pr_links(harness)) == 1

    # The link still names the one card, and a quiet pass changes neither count.
    link = pr_links(harness)[0]
    assert link["task_id"] == task_id
    harness.prs_data = ([], [])
    report = harness.sync()
    assert report.prs["reopened"] == 0 and report.prs["revisions"] == 0
    assert len(harness.tasks()) == 1 and len(pr_links(harness)) == 1


def test_a_revision_naming_the_same_tip_again_changes_nothing(harness):
    """A relay replays the window on every reconnect; a replay is not a second revision."""
    pr = make_pr("f2", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    harness.sync()
    comments = len(harness.comments(task_id))

    report = harness.sync()

    assert report.prs["revisions"] == 0 and report.prs["reopened"] == 0
    assert harness.task(task_id)["status"] == "ready"
    assert len(harness.comments(task_id)) == comments


def test_a_co_maintainers_revision_reopens_the_review_by_default(home, store):
    """`ngit.maintainer_revisions` (on by default): the root names who opened the PR,
    not who may keep it honest, and a co-maintainer's rebase is what the queue re-reviews."""
    pr = make_pr("ra1", commit="a" * 40)
    made = Harness(home, store, prs=([pr], []))
    made.config = bridge_config(maintainers=(TRUSTED_HEX, OTHER_HEX))
    try:
        made.sync()
        task_id = review_tasks(made)[0]["id"]
        set_review_status(made, task_id, "review")
        made.prs_data = ngit_fold.PrFeed(revisions=[
            replace(revision_of(pr, "b" * 40, created_at=2000), author=OTHER_HEX)])

        report = made.sync()

        assert report.prs["revisions"] == 1 and report.prs["ignored"] == 0
        assert made.task(task_id)["status"] == "ready"
        assert "b" * 40 in made.comments(task_id)[-1]["body"]
    finally:
        made.close()


def test_the_strict_rule_refuses_a_co_maintainers_revision(home, store):
    """`maintainer_revisions=false` restores the root-author-only line the default widens."""
    pr = make_pr("ra2", commit="a" * 40)
    made = Harness(home, store, prs=([pr], []))
    made.config = bridge_config(maintainers=(TRUSTED_HEX, OTHER_HEX),
                                maintainer_revisions=False)
    try:
        made.sync()
        task_id = review_tasks(made)[0]["id"]
        set_review_status(made, task_id, "review")
        made.prs_data = ngit_fold.PrFeed(revisions=[
            replace(revision_of(pr, "b" * 40, created_at=2000), author=OTHER_HEX)])

        report = made.sync()

        assert report.prs["revisions"] == 0 and report.prs["ignored"] == 1
        assert made.task(task_id)["status"] == "review"
        assert any("not allowed to publish it" in note for note in report.notes)
    finally:
        made.close()


def test_a_second_1618_that_names_its_root_is_read_as_a_revision():
    """ngit can publish a republished proposal as another 1618 carrying `E`/`P`."""
    root, update = event_id("d1"), event_id("d2")
    events = [
        {"id": root, "kind": ngit_fold.KIND_PR, "pubkey": REPO_OWNER, "created_at": 1000,
         "tags": [["a", ADDRESS], ["subject", "Add a widget"],
                  ["branch-name", "pr/widget"], ["c", "a" * 40]]},
        {"id": update, "kind": ngit_fold.KIND_PR, "pubkey": REPO_OWNER, "created_at": 2000,
         "tags": [["a", ADDRESS], ["E", root], ["P", REPO_OWNER], ["c", "b" * 40],
                  ["alt", "git Pull Request Update"]]},
    ]
    feed = ngit.RelayPrs(["wss://relay.example"], ADDRESS,
                         fetcher=lambda **kwargs: events).events(0)

    assert [pr.id for pr in feed.prs] == [root]
    assert [(revision.pr_id, revision.commit) for revision in feed.revisions] == [
        (root, "b" * 40)]


def test_one_poll_carrying_a_proposal_and_its_republish_makes_one_card(harness):
    """The first poll must not need a link to know the two events are one PR."""
    root = make_pr("aa", commit="a" * 40, branch="pr/widget", created_at=1000)
    repeat = make_pr("ab", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.prs_data = ([root, repeat], [])

    report = harness.sync()

    assert len(harness.tasks()) == 1
    links = {row["source_id"]: row for row in pr_links(harness)}
    assert set(links) == {root.id, repeat.id}
    assert links[root.id]["state"] == "signalled"
    # The re-publish is a row, not silence: it says which root it is the same work as, and
    # it carries that root's card.
    assert links[repeat.id]["state"].startswith(ngit_fold.SKIPPED_PREFIX)
    assert json.loads(links[repeat.id]["detail"])["folded_into"] == root.id
    assert links[repeat.id]["task_id"] == review_tasks(harness)[0]["id"]
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 1
    assert report.prs["folded"] == 1
    task = review_tasks(harness)[0]
    assert task["idempotency_key"] == f"ngit:pr:{root.id}"
    assert "b" * 40 in harness.comments(task["id"])[-1]["body"]


#: The two kind-1618 roots ngit 3.0.5 published for **one** branch, 108 seconds apart, when a
#: second commit was pushed and `grasp.day.ag` answered the ref update with 404, so the client
#: could not see the branch it had already proposed: `5e1f9dbe` and `08baeaaf`.
#:
#: Everything the bridge reads is the published value. Both roots carry the same `branch-name`
#: -- the branch as typed, cut to 60 characters -- and each names its own tip; the second one's
#: `merge-base` is the first one's tip, which is what a re-push (rather than a rebase) looks
#: like. `ngit pr view --json` prints `pr/<branch>-(5e1f9dbe)` and `...-(08baeaaf)`: that
#: suffix is the client's decoration to tell two roots apart on screen, and it is not on the
#: wire, so the fold's key matches. Do not make a fold or a test depend on it.
#:
#: Only `a` is this test's repository (the pass asks relays for one address, so an event naming
#: another could never reach it); `r`, `clone`, `p` and `alt` are dropped as unread here.
_NGIT_REPUSH_BRANCH = "hermes-nostr-gateway/t_fc8bf1c9-merge-route-the-rest-of-the-"
_NGIT_REPUSH_TIPS = ("1d7aa4ad88d10ff1fa0c724667fc7c91537c5cf7",
                     "0ad9f8dad061e7505f9acad6d7f2bf9b6c6a6c6a")
_NGIT_REPUSH = (
    {"id": "5e1f9dbe4280cb804d5d0197472e5c5d6914d68e3df2127b07d5d48aaad63051",
     "kind": ngit_fold.KIND_PR,
     "pubkey": "740fcd907b10beedb9530aecf8cde87b274edd4706eafce108aa4fbb45cd2e29",
     "created_at": 1794152305,
     "content": "The authorship half of the merge route had one part: a verdict signed by a "
                "different npub.",
     "tags": [["a", ADDRESS],
              ["subject", "Merge route: a commit names its card, and a merge needs the card "
                          "finished"],
              ["branch-name", _NGIT_REPUSH_BRANCH],
              ["c", _NGIT_REPUSH_TIPS[0]],
              ["merge-base", "9b52622679dccf34e7fe646da8ac9fe70beaf112"]]},
    {"id": "08baeaaf6792bd3d1361ceed725d03271f3a2ad77d284963a41dbb93a5451b63",
     "kind": ngit_fold.KIND_PR,
     "pubkey": "740fcd907b10beedb9530aecf8cde87b274edd4706eafce108aa4fbb45cd2e29",
     "created_at": 1794152413,
     "content": "The rules are in `working-on-this-repo.md` and `queue-and-prs.md`; this is the "
                "record of what was chosen.",
     "tags": [["a", ADDRESS],
              ["subject", "Docs: the two authorship decisions, and why the trailer is not "
                          "written at merge"],
              ["branch-name", _NGIT_REPUSH_BRANCH],
              ["c", _NGIT_REPUSH_TIPS[1]],
              ["merge-base", _NGIT_REPUSH_TIPS[0]]]},
)


def test_the_two_roots_ngit_publishes_for_one_repush_name_the_same_branch():
    """The published `branch-name` has no `(<pr-id>)`: it is the branch, cut to 60 characters."""
    feed = ngit.RelayPrs(["wss://relay.example"], ADDRESS,
                         fetcher=lambda **kwargs: list(_NGIT_REPUSH)).events(0)
    first, second = sorted(feed.prs, key=lambda pr: pr.created_at)

    assert (first.id, second.id) == (_NGIT_REPUSH[0]["id"], _NGIT_REPUSH[1]["id"])
    assert first.branch == second.branch == _NGIT_REPUSH_BRANCH
    assert len(first.branch) == 60 and "(" not in first.branch
    assert (first.commit, second.commit) == _NGIT_REPUSH_TIPS


def test_one_poll_carrying_both_roots_of_a_repush_makes_one_card(home, store):
    """The incident: one branch, two roots, two review cards. It is one card and one link."""
    # The captured event's author is a real contributor; this test is about the fold, so
    # the deployment's trusted list names that key rather than rewriting the event.
    harness = Harness(home, store,
                      trusted=(TRUSTED_HEX, _NGIT_REPUSH[0]["pubkey"]))
    harness.prs_data = ngit.RelayPrs(
        ["wss://relay.example"], ADDRESS,
        fetcher=lambda **kwargs: list(_NGIT_REPUSH)).events(0)

    report = harness.sync()

    tasks = review_tasks(harness)
    assert len(tasks) == 1 and len(root_links(harness)) == 1
    assert tasks[0]["idempotency_key"] == f"ngit:pr:{_NGIT_REPUSH[0]['id']}"
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 1
    # The second root is folded as a revision: its tip is on the one card, and the channel
    # hears one announcement, not two.
    assert _NGIT_REPUSH_TIPS[1] in harness.comments(tasks[0]["id"])[-1]["body"]
    assert len(harness.messages) == 1


def test_a_repush_published_as_a_second_root_reopens_the_one_card(harness):
    """A pass that already has the root folds the re-push onto its card instead of a new one."""
    harness.prs_data = ngit.RelayPrs(
        ["wss://relay.example"], ADDRESS,
        fetcher=lambda **kwargs: [_NGIT_REPUSH[0]]).events(0)
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")

    harness.prs_data = ngit.RelayPrs(
        ["wss://relay.example"], ADDRESS,
        fetcher=lambda **kwargs: [_NGIT_REPUSH[1]]).events(0)
    report = harness.sync()

    assert len(harness.tasks()) == 1 and len(root_links(harness)) == 1
    assert harness.task(task_id)["status"] == "ready"
    assert report.prs["reopened"] == 1 and report.prs["tasks"] == 0
    assert _NGIT_REPUSH_TIPS[1] in harness.comments(task_id)[-1]["body"]
    assert len(harness.messages) == 1


def test_a_republished_proposal_reopens_the_one_card(harness):
    """A rebased branch read as a fresh proposal is the same work, not a second PR."""
    pr = make_pr("f3", commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")

    repeat = make_pr("f4", commit="b" * 40, branch="pr/widget")
    harness.prs_data = ([repeat], [])
    report = harness.sync()

    assert len(harness.tasks()) == 1 and len(root_links(harness)) == 1
    assert harness.task(task_id)["status"] == "ready"
    assert report.prs["reopened"] == 1 and report.prs["tasks"] == 0
    assert "b" * 40 in harness.comments(task_id)[-1]["body"]
    # No second channel message: the PR was announced when it opened.
    assert len(harness.messages) == 1


def test_a_republished_proposal_of_another_author_is_a_new_pr(harness):
    """Two authors' `pr/widget` branches are two proposals; only one author's is a repeat."""
    pr = make_pr("f5", commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    set_review_status(harness, review_tasks(harness)[0]["id"], "review")

    other = make_pr("f6", author=STRANGER_HEX, commit="b" * 40, branch="pr/widget")
    harness.prs_data = ([other], [])
    report = harness.sync()

    assert len(harness.tasks()) == 2 and len(pr_links(harness)) == 2
    assert report.prs["tasks"] == 1 and report.prs["reopened"] == 0


def test_a_republished_proposal_of_a_merged_pr_is_a_new_pr(harness):
    """Applied is final: the branch being pushed again is new work, not a revision."""
    pr = make_pr("f7", commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1500)
    harness.prs_data = ([pr], [merge])
    harness.sync()
    assert harness.task(task_id)["status"] == "done"

    repeat = make_pr("f8", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.prs_data = ([repeat], [])
    report = harness.sync()

    assert len(harness.tasks()) == 2 and len(pr_links(harness)) == 2
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 0


#: The incident's two roots, as relay.day.ag/chat served them: one branch, two proposals,
#: the second published four minutes after the first (t_b9179313). The shapes the card asked
#: to rule out are all here -- three `a` tags (one per maintainer coordinate), three `p`
#: tags, the client's 60-character `branch-name` cut, `merge-base` naming the first tip.
FOLDED_ROOT_FIXTURE = Path(__file__).parent / "fixtures" / "ngit-folded-root.json"


def folded_root_events() -> list[dict]:
    return list(json.loads(FOLDED_ROOT_FIXTURE.read_text())["events"])


def test_the_incident_root_is_an_ordinary_proposal():
    """The event shape is not the reason it was skipped: it parses like any other root."""
    events = folded_root_events()
    feed = repush_feed(events[1:])

    assert [pr.id for pr in feed.prs] == [events[1]["id"]]
    pr = feed.prs[0]
    assert pr.branch == "hermes-nostr-gateway/t_ffb19d6e-pool-stop-re-asking-a-relay-"
    assert pr.commit == "a9be6a51191472b0ef50a61acfc019a2b9d692b6"
    assert pr.subject == "pool: drop unused imports in the auth-close test"


def test_the_incident_root_reaches_a_card_when_it_is_the_only_proposal(home, store):
    """The old event shape makes a card: no `a`/`p` tag, branch or cut skips it."""
    events = folded_root_events()
    harness = Harness(home, store, trusted=(TRUSTED_HEX, events[1]["pubkey"]))
    harness.prs_data = repush_feed(events[1:])

    report = harness.sync()

    task = review_tasks(harness)[0]
    assert task["idempotency_key"] == f"ngit:pr:{events[1]['id']}"
    assert task["status"] == "ready"
    assert report.prs["tasks"] == 1
    link = harness.store.ngit_link(ADDRESS, ngit.KIND_PR, events[1]["id"])
    assert link["state"] == "signalled" and link["task_id"] == task["id"]


def test_the_incident_repush_leaves_a_row_saying_which_root_it_repeats(home, store):
    """121badc1 is the reproducer: a second proposal on one branch, now recorded as a fold."""
    events = folded_root_events()
    harness = Harness(home, store, trusted=(TRUSTED_HEX, events[0]["pubkey"]))
    harness.prs_data = repush_feed(events[:1])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")

    harness.prs_data = repush_feed(events[1:])
    report = harness.sync()

    assert len(harness.tasks()) == 1 and len(root_links(harness)) == 1
    links = {row["source_id"]: row for row in pr_links(harness)}
    alias = links[events[1]["id"]]
    assert alias["state"] == f"{ngit_fold.SKIPPED_PREFIX}folded onto {events[0]['id'][:8]}"
    assert json.loads(alias["detail"])["folded_into"] == events[0]["id"]
    assert alias["task_id"] == task_id
    assert report.prs["folded"] == 1
    # The same work, at the newer tip: the one card is reopened for it, one message stands.
    assert report.prs["reopened"] == 1 and report.prs["tasks"] == 0
    assert harness.task(task_id)["status"] == "ready"
    assert "a9be6a51191472b0ef50a61acfc019a2b9d692b6" in \
        harness.comments(task_id)[-1]["body"]
    assert len(harness.messages) == 1


def test_a_fold_row_never_becomes_the_root_a_later_repush_folds_onto(harness):
    """The alias is a record, not a root: a third proposal still folds onto the original."""
    root = make_pr("aa", commit="a" * 40, branch="pr/widget", created_at=1000)
    repeat = make_pr("ab", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.prs_data = ([root, repeat], [])
    harness.sync()

    third = make_pr("ac", commit="c" * 40, branch="pr/widget", created_at=3000)
    harness.prs_data = ([third], [])
    harness.sync()

    links = {row["source_id"]: row for row in pr_links(harness)}
    assert json.loads(links[third.id]["detail"])["folded_into"] == root.id
    assert len(review_tasks(harness)) == 1


def test_a_closed_root_does_not_claim_the_branch_a_republish_arrives_on():
    """Close-then-republish in one poll: the live proposal is a root, not a revision."""
    root = make_pr("ba", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("bb", commit="b" * 40, branch="pr/widget", created_at=2000)

    fresh, repeats = ngit_fold.fold_repeats([], [root, again], {}, {root.id})

    assert [pr.id for pr in fresh] == [root.id, again.id] and repeats == []


def test_a_root_closed_and_republished_in_one_poll_still_gets_a_review_card(harness):
    """The supersede: a bad root closed and the branch republished, both in one poll.

    The root is closed by the same pass that first sees it, so it has no link row for the
    fold to read; the branch claim comes from the poll's own proposals, and it is the poll
    that has to know a finished proposal cannot be a root. Without that the clean proposal
    is recorded as that dead root's revision: no card, no reader, no verdict, for ever.
    """
    root = make_pr("ca", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("cb", commit="b" * 40, branch="pr/widget", created_at=2000,
                    subject="Add a widget, from a clean branch")
    harness.prs_data = ngit_fold.PrFeed(
        prs=[root, again],
        closed=[ngit_fold.Closed(pr_id=root.id, created_at=2500, event_id="5" * 64)])

    report = harness.sync()

    tasks = review_tasks(harness)
    assert [task["idempotency_key"] for task in tasks] == [f"ngit:pr:{again.id}"]
    assert tasks[0]["status"] == "ready"
    links = {row["source_id"]: row for row in pr_links(harness)}
    assert not str(links[again.id]["state"]).startswith(ngit_fold.SKIPPED_PREFIX)
    assert links[again.id]["task_id"] == tasks[0]["id"]
    assert report.prs["folded"] == 0 and report.prs["tasks"] == 1


def test_a_fold_whose_root_is_closed_becomes_its_own_root(harness):
    """A fold is provisional: once its root is closed the alias is the live proposal."""
    root = make_pr("da", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("db", commit="b" * 40, branch="pr/widget", created_at=2000,
                    subject="Add a widget, from a clean branch")
    harness.prs_data = ([root, again], [])
    harness.sync()
    assert len(review_tasks(harness)) == 1          # folded: one card, for the root

    harness.prs_data = ngit_fold.PrFeed(
        closed=[ngit_fold.Closed(pr_id=root.id, created_at=3000, event_id="6" * 64)])
    harness.sync()

    # The row alone is enough: the poll no longer carries the alias's event.
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()

    tasks = {task["idempotency_key"]: task for task in review_tasks(harness)}
    assert f"ngit:pr:{again.id}" in tasks
    assert tasks[f"ngit:pr:{again.id}"]["status"] == "ready"
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, again.id)
    assert not str(link["state"]).startswith(ngit_fold.SKIPPED_PREFIX)
    assert link["task_id"] == tasks[f"ngit:pr:{again.id}"]["id"]
    assert report.prs["tasks"] == 1
    assert any("which is closed" in note for note in report.notes)


def test_a_fold_whose_root_is_merged_is_left_alone(harness):
    """A merge is the work landing: the duplicate that outlived it is history, not a PR."""
    root = make_pr("ea", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("eb", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.prs_data = ([root, again], [])
    harness.sync()

    harness.prs_data = ngit_fold.PrFeed(
        merges=[ngit_fold.Merge(pr_id=root.id, commit="c" * 40, created_at=3000)])
    harness.sync()

    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()

    tasks = {task["idempotency_key"]: task for task in review_tasks(harness)}
    assert f"ngit:pr:{again.id}" not in tasks
    assert report.prs["tasks"] == 0


def test_a_fold_off_a_closed_root_stays_a_record_when_reviews_are_off(harness):
    """No cards are made with reviews off, so there is nothing to release the alias into."""
    harness.config = bridge_config(assignee="default", lookback_hours=0, reviews=False)
    root = make_pr("fa", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("fb", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.prs_data = ([root, again], [])
    harness.sync()

    harness.prs_data = ngit_fold.PrFeed(
        closed=[ngit_fold.Closed(pr_id=root.id, created_at=3000, event_id="7" * 64)])
    harness.sync()

    harness.prs_data = ngit_fold.PrFeed()
    harness.sync()

    assert review_tasks(harness) == []
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, again.id)
    assert str(link["state"]).startswith(ngit_fold.SKIPPED_PREFIX)


def test_a_fold_off_a_closed_root_is_not_released_when_the_alias_is_closed_too(harness):
    """The root was closed last pass; the alias's own close arrives with the release pass."""
    root = make_pr("ra", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("rb", commit="b" * 40, branch="pr/widget", created_at=2000,
                    subject="Add a widget, from a clean branch")
    harness.prs_data = ([root, again], [])
    harness.sync()                      # the fold is made while the root is still live

    harness.prs_data = ngit_fold.PrFeed(closed=[
        ngit_fold.Closed(pr_id=root.id, created_at=3000, event_id="8" * 64)])
    harness.sync()                      # the root is now closed; the alias is still folded

    harness.prs_data = ngit_fold.PrFeed(closed=[
        ngit_fold.Closed(pr_id=again.id, created_at=3100, event_id="9" * 64)])
    report = harness.sync()             # the pass that would release it, with its close in it

    assert report.prs["tasks"] == 0
    assert not [text for _, text in harness.messages if "clean branch" in text]
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, again.id)
    assert str(link["state"]) == "closed"


def test_a_released_fold_whose_ready_line_went_out_before_is_signalled(harness):
    """A line the channel already had cannot be pending: the row must not promise a send."""
    root = make_pr("sa", commit="a" * 40, branch="pr/widget", created_at=1000)
    again = make_pr("sb", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.prs_data = ([root, again], [])
    harness.sync()

    # The alias was announced as its own proposal once, under a version that had no fold.
    harness.store.ngit_notice_put(ADDRESS, ngit_fold.KIND_PR, again.id, "ready",
                                  conversation=harness.target.conversation, text="old line")
    harness.store.ngit_notice_sent(ADDRESS, ngit_fold.KIND_PR, again.id, "ready", state="")

    harness.prs_data = ngit_fold.PrFeed(
        closed=[ngit_fold.Closed(pr_id=root.id, created_at=3000, event_id="a" * 64)])
    harness.sync()
    harness.prs_data = ngit_fold.PrFeed()
    report = harness.sync()

    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, again.id)
    assert link["state"] == "signalled"
    assert link["task_id"]
    assert report.prs["tasks"] == 1


def test_a_revision_does_not_edit_a_card_that_is_still_running(harness):
    """A worker reading the old tip is told the tip moved; its claim is not taken away."""
    pr = make_pr("f9", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "running")

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    report = harness.sync()

    assert harness.task(task_id)["status"] == "running"
    assert report.prs["revisions"] == 1 and report.prs["reopened"] == 0
    assert "b" * 40 in harness.comments(task_id)[-1]["body"]


def test_a_revision_does_not_release_a_held_card(harness):
    """A blocked card waits for a person's authorisation, not for a revision."""
    pr = make_pr("fa", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "blocked")

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    report = harness.sync()

    assert harness.task(task_id)["status"] == "blocked"
    assert report.prs["reopened"] == 0
    # The tip is still recorded: the label and the next pass read the revision.
    assert label_detail(harness, pr.id)["tip"] == "b" * 40


# -- a verdict finishes or queues ----------------------------------------------
#
# The reviewer publishes the verdict on the PR and parks the card as its hand-off. The
# verdict's consequence is the bridge's: approved finishes the review card, changes-requested
# opens the fix card that statement asks for. The review card stays parked on the verdict --
# the fix is its own unit of work -- and a revision reopens it for the fixed tip.

def task_events(harness, task_id: str, kind: str = "") -> list[dict]:
    """One card's events, oldest first, with the payload already parsed."""
    sql = "SELECT * FROM task_events WHERE task_id = ?"
    params: list = [task_id]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    rows = harness.board.db.execute(sql + " ORDER BY id", tuple(params)).fetchall()
    out = []
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        out.append({"kind": row["kind"], "run_id": row["run_id"], "payload": payload})
    return out


def park_with_verdict(harness, task_id: str, label: str, *, tip: str = "c0ffee") -> None:
    """What the review brief tells a reviewer to do at the end of its run."""
    assert harness.board.block(
        task_id, kind="needs_input", author="review",
        comment=f"Verdict: {label} -- comment {'a' * 64} on the PR root, covering tip {tip}.")


def test_an_approved_verdict_finishes_the_review_card(harness):
    """Approved -> `done`, the verdict as the result, and the merge still the operator's."""
    pr, task_id = pr_with_review_task(harness)
    event = review_verdict(
        harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000,
        body="Verdict: approved\n\nGates green at c0ffee; the docs claims check out.")
    park_with_verdict(harness, task_id, "approved")

    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "done"
    result = str(row["result"])
    assert "Verdict: approved" in result and event in result
    assert "Gates green at c0ffee" in result  # the verdict's own words, not a summary
    # The public half says the same thing, and the guard is gone: nothing is left to refuse.
    assert harness.review_label_calls[-1][:2] == (pr.id, "approved")
    assert guard_triggers(harness) == []
    assert report.prs["approved"] == 1
    assert any("approved, and finished" in note for note in report.notes)
    # Finished is not merged: no merge event was invented for it.
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] != "merged"


def test_an_approval_is_one_completion_however_many_passes_see_it(harness):
    """A poll after the pass that acted writes nothing: the card's status is the state."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)
    park_with_verdict(harness, task_id, "approved")
    harness.sync()
    comments = len(harness.comments(task_id))

    harness.prs_data = ([], [])
    report = harness.sync()

    assert harness.task(task_id)["status"] == "done"
    assert len(harness.comments(task_id)) == comments
    assert report.prs["approved"] == 0
    assert len([e for e in task_events(harness, task_id, "completed")]) == 1


def test_a_changes_requested_verdict_opens_a_fix_card(harness):
    """The verdict's consequence is one card, on the implementer's desk, with the findings.

    The review card is the PR's and stays parked on the verdict it answered -- a revision
    reopens it -- because the fix is its own unit of work and the board refuses `done` on an
    open PR. The fix card is keyed on the verdict event and carries the reviewer's words.
    """
    pr, task_id = pr_with_review_task(harness)
    event = review_verdict(
        harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64, created_at=2000,
        body="Verdict: changes-requested\n\nThe second claim is not what the code does.")
    park_with_verdict(harness, task_id, "changes-requested")

    report = harness.sync()

    # The review card did not move: it is parked on the statement it answered.
    review = harness.task(task_id)
    assert review["status"] == "blocked"
    assert review["body"].startswith("PR ")          # still the review brief
    # One fix card, on the implementer's desk, keyed on the verdict event.
    cards = fix_tasks(harness)
    assert len(cards) == 1
    card = cards[0]
    assert card["idempotency_key"] == f"ngit:pr:{pr.id}:changes:{event}"
    assert card["status"] == "ready" and card["assignee"] == "default"
    assert card["block_kind"] is None
    assert card["title"] == f"Fix PR {pr.id[:8]}: {pr.subject}"
    # The findings are the reviewer's own words, quoted rather than summarised.
    for expected in ("The second claim is not what the code does.", pr.id, "c0ffee",
                     pr.branch, "ngit pr checkout", "pytest -q", "git rev-parse"):
        assert expected in card["body"], expected
    assert report.prs["changes"] == 1
    assert any(f"fix card {card['id']}" in note for note in report.notes)
    # The fix is queued, not landed: the PR is still open and the review card still refuses.
    with pytest.raises(sqlite3.IntegrityError):
        harness.board.db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (task_id,))


def test_the_same_verdict_seen_twice_opens_one_fix_card(harness):
    """Idempotent on the verdict event: a poll after the pass that acted writes nothing."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    cards = len(fix_tasks(harness))

    report = harness.sync()

    assert len(fix_tasks(harness)) == cards == 1
    assert report.prs["changes"] == 0
    # The one note about the card was the pass that created it.
    assert not any("fix card" in note for note in report.notes)


def test_a_superseded_changes_requested_verdict_opens_no_fix_card(harness):
    """A verdict given for an earlier tip describes work the PR has already moved past."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    # The tip moved after the verdict was given (the revision event itself was consumed).
    harness.prs_data = ([], [])
    record_tip(harness, pr.id, "b" * 40, at=3000)

    report = harness.sync()

    assert fix_tasks(harness) == []
    assert report.prs["changes"] == 0
    # The PR reads `review-required` for the tip it carries, and the card stays parked for
    # the revision that will reopen it -- not for a fix already pushed.
    assert harness.label_calls[-1][2] == ("review-required",)
    assert harness.task(task_id)["status"] == "blocked"


def test_a_second_verdict_on_the_same_pr_opens_a_second_fix_card(harness):
    """Two reviews of one PR are two statements, so the second round of findings is its own work."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    first = fix_tasks(harness)[0]["id"]

    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="d" * 64,
                   created_at=3000,
                   body="Verdict: changes-requested\n\nNow the third claim as well.")
    report = harness.sync()

    cards = sorted(fix_tasks(harness), key=lambda row: str(row["idempotency_key"]))
    assert len(cards) == 2
    assert first in {row["id"] for row in cards}
    assert any(f":changes:{'d' * 64}" == str(row["idempotency_key"]).split(f"ngit:pr:{pr.id}")[1]
               for row in cards)
    assert "Now the third claim as well." in next(
        row["body"] for row in cards if row["id"] != first)
    assert report.prs["changes"] == 1


def test_an_approved_verdict_opens_no_fix_card(harness):
    """An approval finishes the review card and queues nothing: the merge is the operator's."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)
    park_with_verdict(harness, task_id, "approved")

    report = harness.sync()

    assert fix_tasks(harness) == []
    assert harness.task(task_id)["status"] == "done"
    assert report.prs["changes"] == 0 and report.prs["approved"] == 1


def test_a_fix_card_is_not_mistaken_for_the_pr_s_review_card(harness):
    """A fix is a strict extension of the review key: the anchor must stay the review card."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    fix_id = fix_tasks(harness)[0]["id"]

    assert harness.board.review_task(pr.id)["id"] == task_id
    assert [card["id"] for card in harness.board.pr_cards(pr.id)] == [task_id]
    assert [card["id"] for card in harness.board.fix_cards(pr.id)] == [fix_id]
    # The revision reopens the review card, not the fix: the next claim must review.
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=4000)])
    report = harness.sync()

    assert harness.task(task_id)["status"] == "ready"
    assert "Review this PR" in harness.task(task_id)["body"]
    assert report.prs["reopened"] == 1


def test_a_verdict_for_a_pr_this_instance_does_not_own_opens_no_fix_card(harness):
    """The fix belongs to the queue that opened the PR; the pass says once that it skipped it."""
    harness.config = ngit_config.BridgeConfig(assignee="default", lookback_hours=0,
                                       reviewers=(TRUSTED_HEX, REVIEW_HEX), owns=(OTHER_HEX,))
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")

    report = harness.sync()

    assert fix_tasks(harness) == []
    assert harness.task(task_id)["status"] == "blocked"
    assert report.prs["changes"] == 0
    skipped = [note for note in report.notes if "speaks for" in note]
    assert len(skipped) == 1 and pr.id[:8] in skipped[0]

    # Once, not once per poll: the verdict is still in force and the PR still open.
    second = harness.sync()
    assert [note for note in second.notes if "speaks for" in note] == []


def test_the_ownership_default_is_this_instance_s_own_identity(harness):
    """`ngit.owns` unset is the gateway's own key, not "everybody" and not "nobody"."""
    harness.config = ngit_config.BridgeConfig(assignee="default", lookback_hours=0,
                                       reviewers=(TRUSTED_HEX, REVIEW_HEX))
    harness.control = ControlConfig.from_config(
        {"trusted_npubs": [npub(TRUSTED_HEX), npub(SELF_HEX)]})
    pr = make_pr("a9", author=SELF_HEX, commit="c0ffee")
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")

    report = harness.sync()

    assert len(fix_tasks(harness)) == 1
    assert report.prs["changes"] == 1


def test_owns_from_falls_back_to_the_identity_and_never_to_everybody():
    assert ngit_config.owns_from(ngit_config.BridgeConfig(), SELF_HEX) == (SELF_HEX,)
    assert ngit_config.owns_from(ngit_config.BridgeConfig(owns=(TRUSTED_HEX,)), SELF_HEX) == (TRUSTED_HEX,)
    # An instance with no identity at all has nothing to compare against: no filter.
    assert ngit_config.owns_from(ngit_config.BridgeConfig(), "") == ()


def test_the_fix_card_goes_to_ngit_review_fix_assignee_when_it_names_one(harness):
    """`ngit.assignee` unless `ngit.review_fix_assignee` says where fixes go."""
    harness.config = ngit_config.BridgeConfig(assignee="default", lookback_hours=0,
                                       reviewers=(TRUSTED_HEX, REVIEW_HEX),
                                       owns=(TRUSTED_HEX,),
                                       review_fix_assignee="fixer")
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")

    harness.sync()

    assert fix_tasks(harness)[0]["assignee"] == "fixer"


def test_a_merge_finishes_a_fix_card_that_is_still_queued(harness):
    """A fix queued for a PR that landed is work nobody should claim: the merge ends it."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    fix_id = fix_tasks(harness)[0]["id"]

    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=4000)
    harness.prs_data = ([pr], [merge])
    harness.sync()

    assert harness.task(fix_id)["status"] == "done"
    assert "moot" in str(harness.task(fix_id)["result"])


def test_a_parked_fix_card_is_finished_and_the_review_card_reopened(harness):
    """A worker that parks `Revision:` instead of completing hands the same news over."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    fix_id = fix_tasks(harness)[0]["id"]
    # The push lands first, so the revision is already recorded when the park arrives.
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=4000)])
    harness.sync()
    assert harness.board.block(
        fix_id, kind="needs_input", author="default",
        comment="Revision: bbbb -- the fix is pushed and the gates are green.")

    report = harness.sync()

    assert harness.task(fix_id)["status"] == "done"
    assert "Fix pushed" in " ".join(c["body"] for c in harness.comments(fix_id))
    # The review card was already reopened by the revision; nothing else moved.
    assert harness.task(task_id)["status"] == "ready"
    assert report.prs["completed"] == 1


def test_a_fix_card_is_not_guarded_as_a_pr_landing_card(harness):
    """The fix card's work is a pushed revision, not a landing: `done` is the worker's."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    fix_id = fix_tasks(harness)[0]["id"]
    # One more pass installs the guards on the cards it sees; the fix card is not one.
    harness.sync()

    assert f"ngit_pr_done_{fix_id}" not in guard_triggers(harness)
    assert harness.board.complete(fix_id, author="default", result="fix pushed") is True


def test_a_close_blocks_a_fix_card_rather_than_leaving_it_queued(harness):
    """Nothing lands from a closed PR: the fix is a person's decision, not queue work."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.sync()
    fix_id = fix_tasks(harness)[0]["id"]

    harness.prs_data = ngit_fold.PrFeed(closed=[ngit_fold.Closed(pr_id=pr.id, event_id="e" * 64,
                                                       created_at=4000)])
    harness.sync()

    assert harness.task(fix_id)["status"] == "blocked"
    assert any("nowhere to land" in c["body"] for c in harness.comments(fix_id))


def test_a_verdict_does_not_answer_a_card_blocked_on_a_question(harness):
    """A person's question is not a verdict's to settle, however green the verdict is."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)
    assert harness.board.block(
        task_id, kind="needs_input", author="holly",
        comment="The card's premise is disproved -- a person decides whether it is re-filed.")

    report = harness.sync()

    assert harness.task(task_id)["status"] == "blocked"
    assert report.prs["approved"] == 0
    # The label is still the verdict's: the PR is approved even though the card waits.
    assert harness.review_label_calls[-1][:2] == (pr.id, "approved")


def test_a_revision_reopens_a_verdict_parked_card(harness):
    """Belt and braces: a card parked by the old brief is not stranded by a re-push.

    No verdict is readable in this pass (the relay has not served the comment), so the
    revision is the only thing that can move the card -- and it must, or the fix nobody
    saw lands on a card nobody runs.
    """
    pr, task_id = pr_with_review_task(harness)
    park_with_verdict(harness, task_id, "changes-requested")
    assert harness.task(task_id)["status"] == "blocked"

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "ready"
    assert report.prs["reopened"] == 1
    assert len(harness.tasks()) == 1 and len(pr_links(harness)) == 1
    assert len(task_events(harness, task_id, "review_reopened")) == 1
    # The brief is the review brief again, for the new tip: this claim reviews, it does not fix.
    assert "b" * 40 in row["body"] and "Review this PR" in row["body"]


def test_a_revision_leaves_a_card_blocked_on_a_question_alone(harness):
    """The marker is what separates the bridge's park from a person's: no marker, no reopen."""
    pr, task_id = pr_with_review_task(harness)
    assert harness.board.block(
        task_id, kind="needs_input", author="holly",
        comment="Which of the two incompatible claims is the intended behaviour? A person.")

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    report = harness.sync()

    assert harness.task(task_id)["status"] == "blocked"
    assert report.prs["reopened"] == 0
    assert task_events(harness, task_id, "review_reopened") == []


def test_a_review_card_parked_with_a_pushed_fix_reopens_for_review(harness):
    """The older shape: one card did review and fix, and its `Revision:` park still reopens it."""
    _pr, task_id = pr_with_review_task(harness)
    # The card as a deployment from before the fix card left it: blocked on a pushed fix.
    assert harness.board.block(
        task_id, kind="needs_input", author="default",
        comment="Revision: bbbb -- the fix is pushed and the gates are green.")

    harness.prs_data = ([], [])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "ready"
    assert report.prs["reopened"] == 1
    # The claim reviews the tip the PR carries, not the fix that already happened.
    assert "Review this PR" in row["body"] and "c0ffee" in row["body"]
    assert any("Fix pushed" in c["body"] for c in harness.comments(task_id))


# -- a re-review reads the history before it writes a verdict ------------------
#
# A revision reopens the same card, so the second reviewer inherits the first one's
# findings. Nothing used to put them in front of it: the brief was the same procedural
# one, and a reviewer could re-derive a settled finding, miss an open one, or contradict
# the last verdict without noticing. The brief now opens with that history.

def a_reviewed_pr(harness, seed: str = "e7", *, tip: str = "a" * 40) -> tuple:
    """A PR whose card has had one review, parked back in the review queue."""
    pr = make_pr(seed, commit=tip)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")
    return pr, task_id


def test_a_re_review_carries_the_earlier_verdict_its_tip_and_its_findings(harness):
    """A revision reopens the card with what the last verdict decided, not a blank brief."""
    pr, task_id = a_reviewed_pr(harness)
    review_verdict(
        harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64, created_at=2000,
        body="Verdict: changes-requested\n\nThe second claim is not what the code does.")
    harness.prs_data = ([], [])
    harness.sync()
    assert harness.task(task_id)["status"] == "review"     # parked on the verdict; a fix card is queued

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    harness.sync()

    row = harness.task(task_id)
    body = row["body"]
    assert row["status"] == "ready"
    # The history first: what was decided, over which commit, in the verdict's own words.
    assert body.index("re-review") < body.index("Review this PR and report a verdict")
    assert "changes-requested" in body
    assert "c" * 64 in body                                  # the verdict's event id
    assert "a" * 40 in body                                  # the tip it was given for
    assert "The second claim is not what the code does." in body
    assert "b" * 40 in body                                  # the tip this pass reviews
    # Both threads are named, because a quote cannot carry a conversation.
    assert "ngit pr view" in body and "--comments" in body
    assert f"kanban_show {task_id}" in body
    # And what this pass owes the findings: one answer per finding.
    assert "fixed" in body and "still open" in body and "not addressed" in body


def test_a_re_review_quotes_the_author_reply_that_moved_the_tip(harness):
    """The implementer's own `Revision:` park is on the card, so the brief carries it."""
    pr, task_id = a_reviewed_pr(harness, seed="e8")
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    harness.prs_data = ([], [])
    harness.sync()
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    harness.sync()
    assert harness.board.block(
        task_id, kind="needs_input", author="default",
        comment="Revision: bbbb -- the fix is pushed and the gates are green.")

    harness.prs_data = ([], [])
    harness.sync()

    body = harness.task(task_id)["body"]
    assert "default" in body and "Revision: bbbb" in body
    assert "This card's own thread" in body


def test_a_long_review_history_is_capped_and_the_brief_says_so(harness):
    """Five verdicts in the brief and the rest counted: a brief cannot grow without limit."""
    pr, task_id = a_reviewed_pr(harness, seed="e9")
    for number in range(1, 8):
        review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED,
                       event_id=f"{number:02d}".ljust(64, "0"), created_at=2000 + number)
    harness.prs_data = ([], [])
    harness.sync()          # the verdict pass reads all seven and re-queues the fix

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    harness.sync()

    body = harness.task(task_id)["body"]
    listed = [line for line in body.splitlines() if "covering tip" in line]
    assert len(listed) == 5, f"expected five verdicts in the brief, saw {len(listed)}"
    assert "newest 5 of 7" in body
    assert "2 older ones not shown" in body
    # The oldest ones are the ones left out, and the newest is the one this pass answers.
    assert "01".ljust(64, "0") not in body
    assert "07".ljust(64, "0") in body


def test_a_re_review_after_an_approval_reviews_the_delta_without_a_finding_list(harness):
    """An approval followed by a revision is still a re-review, but there is no checklist."""
    pr, task_id = a_reviewed_pr(harness, seed="ea")
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)
    harness.prs_data = ([], [])
    harness.sync()
    set_review_status(harness, task_id, "review")

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    harness.sync()

    body = harness.task(task_id)["body"]
    assert "re-review" in body.lower()
    assert "approved" in body and "a" * 40 in body
    assert "still open" not in body            # nothing was asked for, so nothing to answer


def test_a_first_review_brief_has_no_history_section(harness):
    """The plain brief is still the plain brief: a first review has nothing to inherit."""
    pr = make_pr("eb", commit="a" * 40)
    harness.prs_data = ([pr], [])

    harness.sync()

    body = review_tasks(harness)[0]["body"]
    assert "re-review" not in body.lower()
    assert "earlier verdict" not in body.lower()
    assert "What this pass is asked" not in body
    assert "Review this PR and report a verdict." in body


def test_a_hand_queued_re_review_gets_the_history_in_its_thread(harness):
    """The bridge does not rewrite a person's brief, so the history goes in the comment."""
    pr = make_pr("ed", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    harness.prs_data = ([], [])
    harness.sync()                       # the bridge's own card takes the verdict
    task_id = hand_queued_review_task(harness, pr)
    set_review_status(harness, task_id, "review")

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=3000)])
    harness.sync()

    comment = harness.comments(task_id)[-1]["body"]
    assert "re-review" in comment
    assert "changes-requested" in comment and "c" * 64 in comment
    assert "b" * 40 in comment
    # Its body is the person's, and the bridge leaves it exactly as written.
    assert harness.task(task_id)["body"].startswith("Re-review of PR")


def test_an_older_verdict_is_placed_on_the_tip_it_was_given_for(harness):
    """Two revisions later, the log still says which commit the verdict reviewed."""
    pr = make_pr("ec", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")

    for number, tip in enumerate(("b" * 40, "c" * 40), start=1):
        set_review_status(harness, task_id, "review")
        harness.prs_data = ngit_fold.PrFeed(revisions=[
            revision_of(pr, tip, created_at=2000 * number, event=str(number))])
        harness.sync()

    # A verdict published for the middle tip, read back on a pass whose tip is the last one.
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="d" * 64,
                   created_at=3000)
    harness.prs_data = ([], [])
    harness.sync()

    logged = label_detail(harness, pr.id)["verdicts"]
    assert [entry["event"] for entry in logged] == ["d" * 64]
    assert logged[0]["tip"] == "b" * 40


# -- reconcile: a verdict behind the pass's cursor ----------------------------
#
# The pass that reads a verdict walks what the poll carried, so a verdict already consumed
# is never read again — which made every card parked before the bridge applied verdicts
# unhealable, and every later fix to that path unhealable in production too.
# `hng ngit reconcile` asks the PR root again, for the cards parked on a verdict and only
# those: a person's block matches no marker and is never listed, let alone moved.

def record_tip(harness, pr_id: str, tip: str, *, at: int) -> None:
    """The link's note as a revision that landed would have left it (the event was consumed)."""
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr_id)
    detail = json.loads(link["detail"] or "{}")
    detail["tip"], detail["tip_at"] = tip, at
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr_id,
                                 state=str(link["state"]), detail=detail)


def test_reconcile_finishes_a_card_parked_on_a_verdict_the_pass_never_saw(harness):
    """The card the fix was written for: approved, and the poll no longer carries the verdict."""
    pr, task_id = pr_with_review_task(harness)
    event = review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64,
                           created_at=2000)
    park_with_verdict(harness, task_id, "approved")
    harness.prs_data = ([], [])
    label_calls = len(harness.label_calls)

    report = harness.reconcile()

    row = harness.task(task_id)
    assert row["status"] == "done"
    assert "Verdict: approved" in str(row["result"]) and event in str(row["result"])
    assert [(card.task_id, card.to) for card in report.cards] == [(task_id, "done")]
    assert report.errors == []
    # Finished is not merged, and the label stays the next sync's to write.
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] != "merged"
    assert len(harness.label_calls) == label_calls
    # The anchor records which verdict the card answered.
    assert label_detail(harness, pr.id)["verdict_event"] == event


def test_a_reconcile_dry_run_names_the_card_and_writes_nothing(harness):
    """The blast radius, before it lands: the card, the transition, and not one byte written."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)
    park_with_verdict(harness, task_id, "approved")
    harness.prs_data = ([], [])
    comments = len(harness.comments(task_id))
    detail = dict(label_detail(harness, pr.id))

    report = harness.reconcile(dry_run=True)

    assert [(card.task_id, card.status, card.to) for card in report.cards] == [
        (task_id, "blocked", "done")]
    assert report.cards[0].verdict == "approved" and report.cards[0].verdict_event == "a" * 64
    assert harness.task(task_id)["status"] == "blocked"
    assert len(harness.comments(task_id)) == comments
    assert task_events(harness, task_id, "completed") == []
    assert label_detail(harness, pr.id) == detail
    printed = "\n".join(report.lines())
    assert task_id in printed and pr.id[:8] in printed and "would move" in printed


def test_a_second_reconcile_changes_nothing(harness):
    """Idempotent by construction: the first run queues the fix, and the second finds it."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    harness.prs_data = ([], [])
    harness.reconcile()
    cards = len(fix_tasks(harness))
    comments = len(harness.comments(task_id))

    report = harness.reconcile()

    assert report.cards == []
    assert len(fix_tasks(harness)) == cards == 1
    assert any("already queued" in note for note in report.notes)
    # The review card stays parked on the verdict, and nothing is commented on it again.
    assert harness.task(task_id)["status"] == "blocked"
    assert len(harness.comments(task_id)) == comments


def test_reconcile_queues_the_fix_a_changes_requested_card_asks_for(harness):
    """The other half of the four: the fix goes on the implementer's desk with the findings."""
    pr, task_id = pr_with_review_task(harness)
    event = review_verdict(
        harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64, created_at=2000,
        body="Verdict: changes-requested\n\nThe second claim is not what the code does.")
    park_with_verdict(harness, task_id, "changes-requested")
    harness.prs_data = ([], [])

    report = harness.reconcile()

    # The review card does not move: the verdict is answered by a card of its own.
    assert harness.task(task_id)["status"] == "blocked"
    card = fix_tasks(harness)[0]
    assert card["idempotency_key"] == f"ngit:pr:{pr.id}:changes:{event}"
    assert card["status"] == "ready" and card["assignee"] == "default"
    assert "The second claim is not what the code does." in card["body"]
    assert [(row.task_id, row.to, row.who) for row in report.cards] == [
        (task_id, "fix card", "default")]


def test_reconcile_leaves_a_card_blocked_on_a_question_alone(harness):
    """A person's question is not a verdict's to settle, however green the verdict is."""
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)
    assert harness.board.block(
        task_id, kind="needs_input", author="holly",
        comment="Which of the two incompatible claims is intended? A person decides.")

    report = harness.reconcile()

    assert report.cards == []
    assert harness.task(task_id)["status"] == "blocked"
    assert task_events(harness, task_id, "completed") == []
    assert any("no card is parked on a verdict" in note for note in report.notes)


def test_reconcile_leaves_a_card_parked_on_a_verdict_it_cannot_read(harness):
    """Nothing to apply is not a reason to guess: the card stays where the reviewer left it."""
    _pr, task_id = pr_with_review_task(harness)
    park_with_verdict(harness, task_id, "approved")
    harness.prs_data = ([], [])

    report = harness.reconcile()

    assert report.cards == []
    assert harness.task(task_id)["status"] == "blocked"
    assert any("no verdict" in note for note in report.notes)


def test_a_verdict_a_newer_tip_has_superseded_returns_the_card_to_review(harness):
    """Finishing on a superseded verdict, or re-requesting a fix already pushed, are both wrong.

    The revision that moved the tip was consumed too, so the card is still parked on a
    verdict that covers the tip before it. The card goes back to the review queue for the
    tip the PR carries — the transition a revision writes.
    """
    pr, task_id = pr_with_review_task(harness)
    review_verdict(harness, pr.id, ngit_labels.CHANGES_REQUESTED, event_id="c" * 64,
                   created_at=2000)
    park_with_verdict(harness, task_id, "changes-requested")
    record_tip(harness, pr.id, "b" * 40, at=3000)
    # The review role's own profile, as a deployment with a separate review bot has it: the
    # card must go back to that desk, not to the implementer's.
    harness.config = ngit_config.BridgeConfig(assignee="default", lookback_hours=0,
                                       review_assignee="review")
    harness.board.db.execute("UPDATE tasks SET assignee = 'review' WHERE id = ?", (task_id,))

    report = harness.reconcile()

    row = harness.task(task_id)
    assert row["status"] == "ready" and row["assignee"] == "review"
    assert "Review this PR" in row["body"] and "b" * 40 in row["body"]
    assert [(card.task_id, card.to, card.who) for card in report.cards] == [
        (task_id, "ready", "review")]
    assert "earlier tip" in report.cards[0].why and "b" * 12 in report.cards[0].why
    assert task_events(harness, task_id, "completed") == []
    assert len(task_events(harness, task_id, "review_reopened")) == 1
    assert any("back in the review queue" in c["body"] for c in harness.comments(task_id))


def test_a_done_card_on_a_pr_that_never_merged_reopens(harness):
    """A card finished before the guard existed is still reopened by a new tip.

    The `done` state here is written past the guard on purpose: it is history, not a move a
    worker can make now.
    """
    pr, task_id = pr_with_review_task(harness)
    harness.board.comment(task_id, "review", "Verdict: approved")
    set_review_status(harness, task_id, "done", force=True)
    harness.board.db.execute("UPDATE tasks SET completed_at = 1 WHERE id = ?", (task_id,))

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    report = harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "ready" and row["completed_at"] is None
    assert report.prs["reopened"] == 1
    assert "b" * 40 in harness.comments(task_id)[-1]["body"]


def test_reopening_keeps_the_model_pin_and_resets_the_failure_count(harness):
    """A revision is not a channel-config change, and it is a fresh attempt."""
    pr = make_pr("fb", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")
    harness.board.db.execute(
        "UPDATE tasks SET model_override = ?, provider_override = ?,"
        " consecutive_failures = 3, last_failure_error = 'boom' WHERE id = ?",
        ("deepseek-v4.1-flash", "opencode-go", task_id))

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    harness.sync()

    row = harness.task(task_id)
    assert row["status"] == "ready"
    assert row["model_override"] == "deepseek-v4.1-flash"
    assert row["provider_override"] == "opencode-go"
    assert row["consecutive_failures"] == 0
    assert row["last_failure_error"] is None


def test_a_late_update_against_an_applied_pr_changes_nothing(harness):
    pr = make_pr("fc", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1500)
    harness.prs_data = ([pr], [merge])
    harness.sync()
    assert harness.task(task_id)["status"] == "done"
    before = [comment["body"] for comment in harness.comments(task_id)]

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    report = harness.sync()

    assert harness.task(task_id)["status"] == "done"
    assert [comment["body"] for comment in harness.comments(task_id)] == before
    assert report.prs["reopened"] == 0 and report.prs["revisions"] == 0


def test_a_revision_cannot_reopen_while_the_merge_notice_is_still_queued(home, store):
    """The merge is on the row before the notice lands, so the card cannot be revived."""
    def down(who, text, key=""):
        raise ngit.NotifyError("the daemon is not running")

    made = Harness(home, store, notifier=down)
    try:
        pr = make_pr("fd", commit="a" * 40)
        made.prs_data = ([pr], [])
        made.sync()
        task_id = review_tasks(made)[0]["id"]
        merge = ngit_fold.Merge(pr_id=pr.id, commit="d" * 40, created_at=1500)
        made.prs_data = ([pr], [merge])
        made.sync()
        assert made.task(task_id)["status"] == "done"
        assert made.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)["state"] == "pending"

        made.prs_data = ngit_fold.PrFeed(revisions=[
            revision_of(pr, "b" * 40, created_at=2000)])
        report = made.sync()

        assert made.task(task_id)["status"] == "done"
        assert report.prs["reopened"] == 0
    finally:
        made.close()


def test_a_revision_of_a_pr_this_bridge_never_announced_creates_nothing(harness):
    pr = make_pr("fe", commit="a" * 40)
    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])

    report = harness.sync()

    assert harness.tasks() == [] and pr_links(harness) == []
    assert report.prs["revisions"] == 0 and report.prs["reopened"] == 0


def test_a_dry_run_counts_a_reopen_and_writes_nothing(harness):
    pr = make_pr("ff", commit="a" * 40)
    harness.prs_data = ([pr], [])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")
    comments = len(harness.comments(task_id))

    harness.prs_data = ngit_fold.PrFeed(revisions=[revision_of(pr, "b" * 40, created_at=2000)])
    report = harness.sync(dry_run=True)

    assert report.prs["revisions"] == 1 and report.prs["would_reopen"] == 1
    assert harness.task(task_id)["status"] == "review"
    assert len(harness.comments(task_id)) == comments
    assert label_detail(harness, pr.id).get("tip") != "b" * 40


# -- the board anchor ---------------------------------------------------------

def test_a_project_board_gives_the_task_a_worktree_and_a_branch(home, store):
    anchor = Anchor.for_board(home, BOARD)
    made = Harness(home, store, issues=[make_issue("c1")], anchor=anchor)
    issue = made.issues[0]
    made.details = {issue.hex: issue}
    try:
        made.sync()
        task = made.tasks()[0]
        assert task["workspace_kind"] == "worktree"
        assert task["project_id"] == "p_example"
        assert task["workspace_path"].endswith(f"/.worktrees/{task['id']}")
        assert task["branch_name"].startswith(f"{PROJECT}/{task['id']}")
    finally:
        made.close()


# -- resolving the channel ----------------------------------------------------

def test_resolve_repository_reads_an_ngit_repositories_entry(tmp_path):
    """A deps repo has no channel: the entry names the checkout and the board, and the
    target carries no conversation because nothing is announced."""
    repo = tmp_path / "attestr"
    repo.mkdir()
    cfg = {"ngit": {"repositories": [
        {"name": "attestr", "path": str(repo), "board": "gateway"}]}}

    target = ngit.resolve_repository(cfg, name="attestr")

    assert target.repo == repo and target.board == "gateway"
    assert target.conversation == ""


def test_resolve_repository_accepts_the_wake_token(tmp_path):
    """A wake passes `repo:<name>`; the command line passes the name. One spelling each."""
    repo = tmp_path / "attestr"
    repo.mkdir()
    cfg = {"ngit": {"repositories": [
        {"name": "attestr", "path": str(repo), "board": "gateway"}]}}

    assert ngit.resolve_repository(cfg, name="repo:attestr").repo == repo


def test_resolve_repository_refuses_an_unknown_name():
    with pytest.raises(ngit.NgitError) as exc:
        ngit.resolve_repository({"ngit": {"repositories": []}}, name="attestr")

    assert "no ngit.repositories entry" in str(exc.value)


def test_repositories_from_requires_a_path_and_a_board():
    """A repository config entry is used whole or not at all: no board, no queue to card."""
    entries = ngit_config.repositories_from([
        {"name": "attestr", "path": "/tmp/attestr", "board": "gateway",
         "issues": False, "reviews": False},
        {"name": "noboard", "path": "/tmp/noboard"},
        {"path": "/tmp/unnamed", "board": "gateway"},
        {"name": "attestr", "path": "/tmp/dupe", "board": "gateway"},
    ])

    assert [(entry.name, entry.board) for entry in entries] == [
        ("attestr", "gateway"), ("unnamed", "gateway")]
    # A per-entry switch is a tri-state: named is honoured, absent inherits the global one.
    assert (entries[0].issues, entries[0].reviews, entries[0].prs) == (False, False, None)
    assert (entries[1].issues, entries[1].reviews) == (None, None)


def test_resolve_target_reads_the_one_mapping(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    cfg = {"concord": {"projects": [
        {"channel": CHANNEL, "path": str(repo), "project": PROJECT, "board": BOARD},
    ]}}

    target = ngit.resolve_target(cfg, channel=f"concord:{COMMUNITY}:{CHANNEL}")

    assert target.repo == repo and target.board == BOARD and target.project == PROJECT


def test_resolve_target_matches_an_entry_keyed_by_the_conversation(tmp_path):
    """A cron job has the conversation and nothing else, so an entry may carry exactly that."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    conversation = f"concord:{COMMUNITY}:{CHANNEL}"
    cfg = {"concord": {"projects": [
        {"channel": conversation, "path": str(repo), "project": PROJECT, "board": BOARD},
    ]}}

    target = ngit.resolve_target(cfg, channel=conversation)

    assert target.repo == repo and target.board == BOARD


def test_resolve_target_finds_a_scoped_entry_by_the_bare_channel_id(tmp_path):
    """A timer instance is named by the id alone, so the id must resolve a scoped entry."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    cfg = {"concord": {"projects": [
        {"channel": CHANNEL, "community": COMMUNITY, "path": str(repo),
         "project": PROJECT, "board": BOARD},
    ]}}

    target = ngit.resolve_target(cfg, channel=CHANNEL)

    assert target.repo == repo and target.board == BOARD
    # A notice is addressed by the whole conversation, so the id is expanded before the
    # target is returned: the pass was never told the community, the entry was.
    assert target.conversation == f"concord:{COMMUNITY}:{CHANNEL}"


def test_resolve_target_refuses_a_bare_id_that_cannot_name_its_conversation(tmp_path):
    """No `community:` and only an id: the notice could not be addressed, so say so first."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    cfg = {"concord": {"projects": [
        {"channel": CHANNEL, "path": str(repo), "project": PROJECT, "board": BOARD},
    ]}}

    with pytest.raises(ngit.NgitError, match="cannot address the channel"):
        ngit.resolve_target(cfg, channel=CHANNEL)


def test_resolve_target_keeps_the_community_scoping_for_a_conversation(tmp_path):
    """A conversation naming another community must not borrow this entry by its id."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    cfg = {"concord": {"projects": [
        {"channel": CHANNEL, "community": COMMUNITY, "path": str(repo),
         "project": PROJECT, "board": BOARD},
    ]}}

    with pytest.raises(ngit.NgitError, match="no concord.projects entry"):
        ngit.resolve_target(cfg, channel=f"concord:{'ef' * 32}:{CHANNEL}")


def test_resolve_target_refuses_an_unmapped_channel():
    with pytest.raises(ngit.NgitError, match="no concord.projects entry"):
        ngit.resolve_target({"concord": {"projects": []}},
                            channel=f"concord:{COMMUNITY}:{CHANNEL}")


def test_resolve_target_refuses_a_channel_with_no_board(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    cfg = {"concord": {"projects": [{"channel": CHANNEL, "path": str(repo)}]}}
    with pytest.raises(ngit.NgitError, match="declares no board"):
        ngit.resolve_target(cfg, channel=f"concord:{COMMUNITY}:{CHANNEL}")


def test_overrides_win_over_the_mapping(tmp_path):
    repo, other = tmp_path / "checkout", tmp_path / "other"
    repo.mkdir()
    other.mkdir()
    cfg = {"concord": {"projects": [
        {"channel": CHANNEL, "path": str(repo), "project": PROJECT, "board": BOARD}]}}
    target = ngit.resolve_target(cfg, channel=f"concord:{COMMUNITY}:{CHANNEL}",
                                 repo=str(other), board="other-board")
    assert target.repo == other and target.board == "other-board"


# -- parsing what ngit and the relays say -------------------------------------

def test_issue_list_json_is_read_as_ngit_prints_it():
    identifier = event_id("d1")
    issue = ngit_fold.issue_from_json({
        "author": npub(TRUSTED_HEX), "comment_count": 2, "id": nevent(identifier),
        "labels": ["bug"], "status": "open", "subject": "A subject"})

    assert issue.hex == identifier and issue.id == nevent(identifier)
    assert issue.author == npub(TRUSTED_HEX) and issue.comment_count == 2
    assert issue.subject == "A subject" and issue.body == ""


def test_issue_view_json_carries_the_body_and_comments():
    ref = ngit_fold.issue_from_json({"author": npub(TRUSTED_HEX), "id": nevent(event_id("d2")),
                                "subject": "A subject", "comment_count": 1})
    detail = ngit_fold.issue_detail_from_json({
        "author": npub(TRUSTED_HEX), "id": ref.id, "subject": "A subject",
        "description": "The body.", "comment_count": 1, "status": "open",
        "comments": [{"author": npub(STRANGER_HEX), "body": "A comment",
                      "created_at": 7, "id": nevent(event_id("d3"), ngit_fold.KIND_COMMENT),
                      "reply_to": None}],
    }, ref)

    assert detail.body == "The body."
    assert detail.comments[0].body == "A comment"
    assert detail.comments[0].author == npub(STRANGER_HEX)
    assert detail.comments[0].hex == event_id("d3")


def test_pull_request_event_is_read_from_its_tags():
    pr = ngit_fold.pull_request_from_event({
        "id": event_id("d4"), "pubkey": TRUSTED_HEX, "kind": ngit_fold.KIND_PR,
        "created_at": 10, "content": "The description.",
        "tags": [["a", ADDRESS], ["subject", "A PR subject"], ["branch-name", "pr/x"]]})

    assert pr.id == event_id("d4") and pr.author == npub(TRUSTED_HEX)
    assert pr.subject == "A PR subject" and pr.branch == "pr/x"
    assert pr.nevent.startswith("nevent1")


def test_applied_event_names_the_root_pr_and_the_merge_commit():
    merge = ngit_fold.merge_from_event({
        "id": event_id("d5"), "pubkey": REPO_OWNER, "kind": ngit_fold.KIND_APPLIED,
        "created_at": 20, "content": "",
        "tags": [["e", event_id("d6"), "", "root"], ["merge-commit", "a" * 40]]},
        [REPO_OWNER])

    assert merge is not None
    assert merge.pr_id == event_id("d6") and merge.commit == "a" * 40


def test_a_merged_pr_is_read_from_the_tag_ngit_publishes():
    """A kind-1631 as relay.ngit.dev carries it: alt, the root `e`, one `q`, a `p` per
    maintainer and author, an `a` per maintainer, the repository's `r`, then ngit's own
    `merge-commit-id` and the merge commit as a second `r` -- NIP-34's `merge-commit`
    spelling is never published by ngit 3.0.4."""
    merge_commit = "992291e33c9c1159ea53a52e9994a78f03ab80ee"
    merge = ngit_fold.merge_from_event({
        "id": event_id("d8"), "pubkey": REPO_OWNER, "kind": ngit_fold.KIND_APPLIED,
        "created_at": 30, "content": "",
        "tags": [
            ["alt", "git proposal merged / applied"],
            ["e", event_id("d9"), "wss://relay.ngit.dev", "root"],
            ["q", event_id("da")],
            ["p", REPO_OWNER], ["p", TRUSTED_HEX], ["p", STRANGER_HEX],
            ["a", ADDRESS],
            ["a", f"30617:{TRUSTED_HEX}:example-repo"],
            ["a", f"30617:{STRANGER_HEX}:example-repo"],
            ["r", "f" * 40],
            ["merge-commit-id", merge_commit],
            ["r", merge_commit],
        ]}, [REPO_OWNER])

    assert merge is not None
    assert merge.pr_id == event_id("d9")
    assert merge.commit == merge_commit


def test_an_applied_patch_names_the_first_commit_it_was_replayed_as():
    """ngit switches the tag to `applied-as-commits` when it replays a patch under fresh
    commit ids; there is no merge commit to name, and the first commit is the one used."""
    merge = ngit_fold.merge_from_event({
        "id": event_id("db"), "pubkey": REPO_OWNER, "kind": ngit_fold.KIND_APPLIED,
        "created_at": 40, "content": "",
        "tags": [["e", event_id("dc"), "", "root"],
                 ["applied-as-commits", "1" * 40, "2" * 40],
                 ["r", "1" * 40], ["r", "2" * 40]]}, [REPO_OWNER])

    assert merge is not None
    assert merge.pr_id == event_id("dc") and merge.commit == "1" * 40


def test_an_applied_event_without_a_root_reference_is_ignored():
    merge = ngit_fold.merge_from_event({"id": event_id("d7"), "kind": ngit_fold.KIND_APPLIED,
                                  "tags": [["a", ADDRESS]]})
    assert merge is None


# -- reading through the ngit CLI ---------------------------------------------

def test_run_ngit_parses_stdout_and_appends_the_json_flag(monkeypatch, tmp_path):
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"], seen["cwd"] = command, kwargs["cwd"]
        return subprocess.CompletedProcess(command, 0, stdout='[{"id": "x"}]', stderr="")

    monkeypatch.setattr(ngit.subprocess, "run", fake_run)
    assert ngit.run_ngit(tmp_path, ["issue", "list"]) == [{"id": "x"}]
    assert seen["command"] == ["ngit", "issue", "list", "--json"]
    assert seen["cwd"] == str(tmp_path)


def test_run_ngit_reports_the_stderr_line_not_a_traceback(monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 2, stdout="",
                                          stderr="not a git repository\nsecond line")

    monkeypatch.setattr(ngit.subprocess, "run", fake_run)
    with pytest.raises(ngit.NgitError, match="second line"):
        ngit.run_ngit(tmp_path, ["issue", "list"])


def test_run_ngit_names_the_binary_and_the_floor_when_it_is_missing(monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        raise FileNotFoundError("ngit")

    monkeypatch.setattr(ngit.subprocess, "run", fake_run)
    with pytest.raises(ngit.NgitError) as raised:
        ngit.run_ngit(tmp_path, ["issue", "list"])
    message = str(raised.value)
    # "ngit is not installed" is not actionable: name the binary, the floor and the fix.
    assert ngit.NGIT_FLOOR in message
    assert "ngit" in message
    assert "PATH" in message
    assert "is not installed" not in message


def test_run_ngit_rejects_output_that_is_not_one_document(monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout="not json", stderr="")

    monkeypatch.setattr(ngit.subprocess, "run", fake_run)
    with pytest.raises(ngit.NgitError, match="one JSON document"):
        ngit.run_ngit(tmp_path, ["issue", "list"])


def test_the_repo_address_comes_from_the_announcement_coordinate(tmp_path):
    # An naddr made from the placeholder address, so the test carries no real repo's key.
    coordinate = sdk.Nip19Coordinate(sdk.Coordinate.parse(ADDRESS),
                                     [sdk.RelayUrl.parse("wss://relay.example")]).to_bech32()

    def fake_run(repo, args, *, timeout=120.0):
        return {"is_nostr_repo": True, "coordinate": coordinate,
                "identifier": "example-repo"}

    repository = ngit.Ngit(tmp_path, runner=fake_run).repository()
    assert repository.address == ADDRESS
    # The read set for its issues and PRs comes from the announcement's own hints.
    assert repository.relays == ("wss://relay.example",)


def test_the_hosting_servers_are_part_of_the_read_set(tmp_path):
    """A retracted label must reach every server that hosts the repo, not just the hint."""
    coordinate = sdk.Nip19Coordinate(sdk.Coordinate.parse(ADDRESS),
                                     [sdk.RelayUrl.parse("wss://relay.example")]).to_bech32()

    def fake_run(repo, args, *, timeout=120.0):
        return {"is_nostr_repo": True, "coordinate": coordinate,
                "grasp_servers": ["relay.example", "other.example", "relay.example",
                                  "wss://third.example"]}

    repository = ngit.Ngit(tmp_path, runner=fake_run).repository()

    assert repository.relays == ("wss://relay.example", "wss://other.example",
                                 "wss://third.example")


def test_a_checkout_with_no_nostr_remote_has_no_address(tmp_path):
    def fake_run(repo, args, *, timeout=120.0):
        return {"is_nostr_repo": False}

    assert ngit.Ngit(tmp_path, runner=fake_run).repository().address == ""


def test_a_failing_repo_read_does_not_stop_the_sync(tmp_path):
    def fake_run(repo, args, *, timeout=120.0):
        raise ngit.NgitError("not a git repository")

    assert ngit.Ngit(tmp_path, runner=fake_run).repository().address == ""


# -- the CLI wiring -----------------------------------------------------------

def write_config(tmp_path: Path, projects: list[dict], *,
                 assignee: str | None = "default") -> str:
    path = tmp_path / "config.yaml"
    document: dict = {
        "identity": {"secret_env": "HNG_TEST_SECRET"},
        "store": str(tmp_path / "gateway.db"),
        "concord": {"projects": projects},
        "control": {"trusted_npubs": [npub(TRUSTED_HEX)]},
    }
    if assignee is not None:
        document["ngit"] = {"assignee": assignee}
    path.write_text(json.dumps(document))
    return str(path)


def test_cli_refuses_to_queue_work_with_no_assignee(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HNG_TEST_SECRET", "44" * 32)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    config = write_config(tmp_path, [{"channel": CHANNEL, "path": str(tmp_path),
                                      "project": PROJECT, "board": BOARD}],
                          assignee=None)
    code = cli.main(["--config", config, "ngit", "sync",
                     "--channel", f"concord:{COMMUNITY}:{CHANNEL}"])
    assert code == 2
    assert "ngit.assignee" in capsys.readouterr().err


def test_cli_refuses_an_unmapped_channel(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HNG_TEST_SECRET", "44" * 32)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    config = write_config(tmp_path, [])
    code = cli.main(["--config", config, "ngit", "sync",
                     "--channel", f"concord:{COMMUNITY}:{CHANNEL}"])
    assert code == 2
    assert "no concord.projects entry" in capsys.readouterr().err


def test_cli_refuses_a_board_that_is_not_there(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HNG_TEST_SECRET", "44" * 32)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    config = write_config(tmp_path, [{"channel": CHANNEL, "path": str(tmp_path),
                                      "project": PROJECT, "board": "no-such-board"}])
    code = cli.main(["--config", config, "ngit", "sync",
                     "--channel", f"concord:{COMMUNITY}:{CHANNEL}"])
    assert code == 2
    assert "no board database" in capsys.readouterr().err


# -- the host is described by the test, never measured -----------------------
#
# CI has no `ngit` on PATH, so a test about the preflight's message, its exit code or its
# ordering stubs `probe_ngit` and leaves the host out of it. The suite must pass on a
# machine with no `ngit` at all.

def below_floor() -> str:
    """One patch release under the floor, derived so a floor bump does not rot this."""
    parts = ngit.parse_version(ngit.NGIT_FLOOR)
    return ".".join(str(part) for part in (*parts[:-1], parts[-1] - 1))


def sync_with_probe(tmp_path, monkeypatch, probe: ngit.NgitProbe) -> int:
    """`hng ngit sync` with a valid config and the host lookup replaced by `probe`."""
    monkeypatch.setenv("HNG_TEST_SECRET", "44" * 32)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.setattr(ngit, "probe_ngit", lambda binary: probe)
    config = write_config(tmp_path, [{"channel": CHANNEL, "path": str(tmp_path),
                                      "project": PROJECT, "board": BOARD}])
    return cli.main(["--config", config, "ngit", "sync",
                     "--channel", f"concord:{COMMUNITY}:{CHANNEL}"])


def test_cli_refuses_a_host_with_no_ngit_at_all(home, tmp_path, monkeypatch, capsys):
    assert sync_with_probe(tmp_path, monkeypatch, ngit.NgitProbe()) == 2
    err = capsys.readouterr().err
    assert "`ngit`" in err
    assert f"ngit >= {ngit.NGIT_FLOOR}" in err
    assert ngit.NGIT_INSTALL_HINT in err


def test_cli_refuses_an_ngit_below_the_floor(home, tmp_path, monkeypatch, capsys):
    old = below_floor()
    probe = ngit.NgitProbe(path="/opt/ngit/bin/ngit", stdout=f"ngit {old}\n")
    assert sync_with_probe(tmp_path, monkeypatch, probe) == 2
    err = capsys.readouterr().err
    assert f"ngit {old}" in err
    assert f">= {ngit.NGIT_FLOOR}" in err
    assert ngit.NGIT_INSTALL_HINT in err


def test_cli_preflight_names_the_binary_and_the_floor_on_a_real_host(
        home, tmp_path, monkeypatch, capsys):
    """No stub at all: PATH holds no `ngit`, so this is the message a real host shows."""
    monkeypatch.setenv("HNG_TEST_SECRET", "44" * 32)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.delenv("HNG_NGIT", raising=False)
    config = write_config(tmp_path, [{"channel": CHANNEL, "path": str(tmp_path),
                                      "project": PROJECT, "board": BOARD}])
    code = cli.main(["--config", config, "ngit", "sync",
                     "--channel", f"concord:{COMMUNITY}:{CHANNEL}"])
    assert code == 2
    err = capsys.readouterr().err
    assert "`ngit` was not found on PATH" in err
    assert f"ngit >= {ngit.NGIT_FLOOR}" in err
    assert "cargo install ngit" in err and "ngit update" in err
    assert "not installed" not in err


@pytest.mark.parametrize("projects, assignee, expected", [
    ([{"channel": CHANNEL, "path": "", "project": PROJECT, "board": BOARD}], None,
     "ngit.assignee"),
    ([], "default", "no concord.projects entry"),
    ([{"channel": CHANNEL, "path": "", "project": PROJECT, "board": "no-such-board"}],
     "default", "no board database"),
])
def test_cli_validates_the_config_before_it_reads_the_host(
        home, tmp_path, monkeypatch, capsys, projects, assignee, expected):
    """A bad config is the operator's to fix: the host is not consulted at all."""

    def forbidden(binary):
        raise AssertionError("the host was probed before the config was validated")

    monkeypatch.setattr(ngit, "probe_ngit", forbidden)
    monkeypatch.setenv("HNG_TEST_SECRET", "44" * 32)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    for project in projects:
        project["path"] = str(tmp_path)
    config = write_config(tmp_path, projects, assignee=assignee)
    code = cli.main(["--config", config, "ngit", "sync",
                     "--channel", f"concord:{COMMUNITY}:{CHANNEL}"])
    assert code == 2
    assert expected in capsys.readouterr().err


def test_ngit_status_is_one_judgement_on_the_probe(monkeypatch):
    monkeypatch.setattr(ngit, "probe_ngit",
                        lambda binary: ngit.NgitProbe(path="/opt/ngit/bin/ngit",
                                                      stdout=f"ngit {ngit.NGIT_FLOOR}\n"))
    status = ngit.ngit_status()
    assert status.usable
    assert status.path == "/opt/ngit/bin/ngit"
    assert status.version == ngit.NGIT_FLOOR


@pytest.mark.parametrize("probe, expected", [
    (ngit.NgitProbe(path="/opt/ngit/bin/ngit", error="Permission denied"),
     "could not be run"),
    (ngit.NgitProbe(path="/opt/ngit/bin/ngit", stdout="ngit\n"), "did not name a version"),
    (ngit.NgitProbe(path="/opt/ngit/bin/ngit", stdout="ngit 3\n", stderr="boom", code=1),
     "did not name a version"),
])
def test_ngit_status_names_the_fix_when_the_binary_is_unusable(monkeypatch, probe, expected):
    monkeypatch.setattr(ngit, "probe_ngit", lambda binary: probe)
    status = ngit.ngit_status()
    assert not status.usable
    assert expected in status.problem
    assert ngit.NGIT_FLOOR in status.problem
    assert ngit.NGIT_INSTALL_HINT in status.problem


# -- the relay read the label pass is derived from ----------------------------

LABEL_PR = "ab" * 32


def relay_comment(relay: str, *, event_id: str, body: str, created_at: int,
                  pubkey: str = TRUSTED_HEX) -> tuple[str, dict]:
    return (relay, {"id": event_id, "kind": ngit_fold.KIND_COMMENT, "content": body,
                    "created_at": created_at, "relay": relay, "pubkey": pubkey,
                    "tags": [["E", LABEL_PR], ["K", "1618"]]})


def relay_label(relay: str, *, value: str, event_id: str, pr_id: str = LABEL_PR,
                namespace: str = "#t", address: str = "",
                pubkey: str = SELF_HEX) -> tuple[str, dict]:
    """One kind-1985 label off a relay. `address` empty is the shape `ngit pr label` writes."""
    tags = [["L", namespace], ["l", value, namespace]]
    if address:
        tags.append(["a", address])
    tags.append(["e", pr_id])
    return (relay, {"id": event_id, "kind": ngit_labels.KIND_LABEL, "content": "",
                    "created_at": 1000, "relay": relay, "pubkey": pubkey,
                    "tags": tags})


def relay_answer(events: list[tuple[str, dict]], a_tag: str = "") -> list[tuple[str, dict]]:
    """What a relay returns for one filter: `#a` is a conjunction, so it drops what lacks it."""
    if not a_tag:
        return list(events)
    return [(relay, event) for relay, event in events
            if any(str(tag[0]) == "a" and str(tag[1]) == a_tag
                   for tag in event.get("tags") or ())]


def test_the_relay_read_takes_the_newest_verdict_and_keeps_each_relay_s_answer():
    calls: list[dict] = []

    def fetch(**kwargs):
        calls.append(kwargs)
        if kwargs["kinds"] == [ngit_fold.KIND_COMMENT]:
            return [relay_comment("wss://a.example", event_id="c" * 64,
                                  body="Verdict: changes-requested", created_at=1000),
                    relay_comment("wss://b.example", event_id="d" * 64,
                                  body="Verdict: approved", created_at=2000)]
        return [relay_label("wss://a.example", value="in-review", event_id="l" * 64)]

    reader = ngit.RelayLabels(["wss://a.example", "wss://b.example"], ADDRESS, fetcher=fetch,
                              reviewers=[TRUSTED_HEX])
    read = reader.read([LABEL_PR]).prs[LABEL_PR]

    assert read.verdict is not None
    assert (read.verdict.label, read.verdict.relay) == ("approved", "wss://b.example")
    assert read.relay == "wss://b.example"
    assert [label.value for label in read.labels] == ["in-review"]
    assert "wss://a.example" in read.disagreement()
    # One filter per PR, one request per relay per kind: the relay that answered is kept.
    assert calls[0]["tag"] == "E" and calls[0]["values"] == [LABEL_PR]
    # The label read asks by `e` alone: a `#a` in the same filter is a conjunction and would
    # hide a label written without one. The repository is checked on the events instead.
    assert calls[1]["tag"] == "e" and calls[1].get("a_tag") is None


def test_a_label_for_another_pr_or_another_namespace_is_not_this_pr_s():
    def fetch(**kwargs):
        if kwargs["kinds"] == [ngit_fold.KIND_COMMENT]:
            return []
        return [relay_label("wss://a.example", value="approved", event_id="l" * 64,
                            pr_id="cd" * 32),
                relay_label("wss://a.example", value="approved", event_id="m" * 64,
                            namespace="#other")]

    reader = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch)
    read = reader.read([LABEL_PR]).prs[LABEL_PR]

    assert read.labels == ()


def test_the_label_read_sees_a_label_that_carries_no_repository_tag():
    """`ngit pr label` writes `e` and `p` and no `a`; a filter on the repository never sees it.

    Both shapes are live on the same PR, so both have to come back: a label the read cannot
    see is one the pass can never retract. An event carrying *another* repository's `a` is
    still dropped -- the tolerance is "this repository or none", not "any".
    """
    def fetch(**kwargs):
        if kwargs["kinds"] == [ngit_fold.KIND_COMMENT]:
            return []
        return relay_answer([
            relay_label("wss://a.example", value="approved", event_id="a" * 64,
                        address=ADDRESS),
            relay_label("wss://a.example", value="review-required", event_id="r" * 64),
            relay_label("wss://a.example", value="in-review", event_id="o" * 64,
                        address="30617:" + "99" * 32 + ":other"),
        ], kwargs.get("a_tag") or "")

    reader = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch)
    read = reader.read([LABEL_PR]).prs[LABEL_PR]

    assert [(label.value, label.event_id) for label in read.labels] == [
        ("approved", "a" * 64), ("review-required", "r" * 64)]


def test_a_read_with_no_relays_is_an_error_not_an_empty_answer():
    read = ngit.RelayLabels([], ADDRESS).read([LABEL_PR])
    assert read.prs == {}
    assert any("empty" in problem for problem in read.errors)


def test_a_read_that_finds_nothing_is_an_answer_not_an_error():
    """A repo whose open PRs have no comments yet is quiet, not failing."""
    def fetch(**kwargs):
        return []

    read = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch).read([LABEL_PR])
    assert read.errors == ()
    assert read.prs[LABEL_PR].verdict is None and read.prs[LABEL_PR].labels == ()


def test_a_reader_that_raises_is_an_error_not_an_exception():
    def fetch(**kwargs):
        raise OSError("relay hung up")

    read = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch).read([LABEL_PR])
    assert read.prs == {}
    assert any("OSError" in problem for problem in read.errors)



# -- the ready-label gate -----------------------------------------------------

def test_an_issue_waits_until_a_trusted_ready_label_is_added(harness):
    """Filing is not asking for work: the card appears when a trusted npub says so."""
    issue = make_issue("f1", subject="Add a flag")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.unready.add(issue.hex)

    first = harness.sync()

    assert harness.tasks() == []
    assert first.issues["waiting"] == 1 and first.issues["created"] == 0
    assert harness.store.ngit_link(ADDRESS, ngit_fold.KIND_ISSUE, issue.hex)["state"] == "waiting"
    assert len(harness.messages) == 1
    assert "ready" in harness.messages[0][1] and issue.id in harness.messages[0][1]

    # The same issue on the next poll says nothing new: the link is the memory.
    again = harness.sync()
    assert again.issues["existing"] == 1 and len(harness.messages) == 1

    # A trusted author labels it ready: now the card is made, with the usual notice.
    harness.unready.discard(issue.hex)
    third = harness.sync()

    tasks = harness.tasks()
    assert len(tasks) == 1 and tasks[0]["status"] == "ready"
    assert tasks[0]["idempotency_key"] == f"ngit:issue:{issue.hex}"
    assert third.issues["created"] == 1 and third.issues["ready"] == 1
    assert len(harness.messages) == 2
    assert tasks[0]["id"] in harness.messages[1][1]


def test_a_ready_label_from_an_untrusted_npub_does_not_queue(home, store):
    issue = make_issue("f2")
    made = Harness(home, store, issues=[issue], trusted=())
    made.details = {issue.hex: issue}
    made.ready_labels[issue.hex] = (ngit_labels.Label(
        value="ready", event_id="a" * 64, author=STRANGER_HEX),)
    try:
        report = made.sync()
        assert made.tasks() == []
        assert report.issues["waiting"] == 1
    finally:
        made.close()


def test_the_gate_can_be_turned_off(harness):
    harness.no_gate()
    issue = make_issue("f3", author=STRANGER_HEX)
    harness.issues = [issue]
    harness.details = {issue.hex: issue}

    report = harness.sync()

    assert harness.tasks()[0]["status"] == "blocked"
    assert report.issues["held"] == 1


# -- mentions ----------------------------------------------------------------

def mention_event(seed: str, *, author: str = TRUSTED_HEX, root: str,
                  content: str = "what does this do?", tags: list | None = None,
                  created_at: int = 100) -> dict:
    """A NIP-22 comment, the way gitworkshop writes an @npub mention."""
    return {
        "id": event_id(seed),
        "pubkey": author,
        "kind": ngit_labels.KIND_COMMENT,
        "created_at": created_at,
        "content": content,
        "tags": tags if tags is not None else [
            ["E", root, "", REPO_OWNER], ["K", "1621"], ["P", REPO_OWNER],
            ["e", root, "", REPO_OWNER], ["k", "1621"], ["p", SELF_HEX],
        ],
    }


def test_a_comment_that_mentions_the_gateway_becomes_one_reply_task(harness):
    issue = make_issue("a1", subject="How do I configure this?")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.comments_by_root[issue.hex] = [mention_event("a2", root=issue.hex)]

    report = harness.sync()

    assert report.mentions["created"] == 1 and report.mentions["seen"] == 1
    reply = [task for task in harness.tasks() if task["idempotency_key"].startswith(
        "ngit:mention:")][0]
    assert reply["status"] == "ready" and reply["assignee"] == "default"
    assert "mentioned this gateway" in reply["body"]
    assert issue.id in reply["body"]              # the thread, as the nevent people use
    assert "ngit issue comment" in reply["body"] and "--reply-to" in reply["body"]
    assert harness.store.ngit_mention(ADDRESS, event_id("a2"))["task_id"] == reply["id"]

    # A re-poll reads the same comment and files nothing again.
    again = harness.sync()
    assert again.mentions["created"] == 0 and again.mentions["existing"] == 1
    assert len([task for task in harness.tasks()
                if task["idempotency_key"].startswith("ngit:mention:")]) == 1


def test_a_mention_from_an_untrusted_npub_is_remembered_and_ignored(harness):
    issue = make_issue("b1")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.comments_by_root[issue.hex] = [
        mention_event("b2", author=STRANGER_HEX, root=issue.hex)]

    report = harness.sync()

    assert report.mentions["ignored"] == 1 and report.mentions["created"] == 0
    assert not [task for task in harness.tasks()
                if task["idempotency_key"].startswith("ngit:mention:")]
    row = harness.store.ngit_mention(ADDRESS, event_id("b2"))
    assert row is not None and not row["task_id"]


def test_a_comment_that_names_somebody_else_is_not_a_mention(harness):
    issue = make_issue("c1")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.comments_by_root[issue.hex] = [
        mention_event("c2", root=issue.hex, content="just a thought",
                      tags=[["E", issue.hex], ["K", "1621"], ["p", OTHER_HEX]])]

    report = harness.sync()

    assert report.mentions["seen"] == 0 and report.mentions["created"] == 0


def test_a_reference_with_no_p_tag_is_not_read_as_a_mention(harness):
    """The mention read is `#p` over the role keys: a tagless reference has no handle."""
    issue = make_issue("d1")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.comments_by_root[issue.hex] = [
        mention_event("d2", root=issue.hex,
                      content=f"nostr:{npub(SELF_HEX)} can you look?",
                      tags=[["E", issue.hex], ["K", "1621"]])]

    report = harness.sync()

    assert report.mentions["created"] == 0
    assert harness.comment_reads[-1] == tuple(role.key for role in harness.roles)


def test_a_mention_on_a_root_past_the_first_links_is_read(harness):
    """The read asks about the roles, not about the link table: no root is out of range."""
    for index in range(210):
        old = make_pr(f"c{index:x}", commit="a" * 40, created_at=1000 + index)
        harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, old.id, state="signalled",
                                     detail={"author": old.author, "subject": old.subject,
                                             "branch": old.branch})
    newest = make_pr("cd", commit="b" * 40, created_at=9000)
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, newest.id, state="signalled",
                                 detail={"author": newest.author, "subject": newest.subject,
                                         "branch": newest.branch})
    harness.comments_by_root[newest.id] = [mention_event("ce", root=newest.id)]

    report = harness.sync()

    assert report.mentions["created"] == 1
    assert harness.comment_reads[-1] == tuple(role.key for role in harness.roles)


def test_the_mention_read_asks_by_key_not_by_root():
    """`comments_to` sends one `p` filter per role key and files each comment under its root."""
    calls: list[dict] = []

    def fetch(**kwargs):
        calls.append(kwargs)
        return [
            ("wss://a.example", {"id": "1" * 64, "kind": ngit_fold.KIND_COMMENT, "content": "rebase",
                                 "created_at": 1000, "pubkey": TRUSTED_HEX,
                                 "tags": [["E", "aa" * 32], ["p", SELF_HEX]]}),
            ("wss://a.example", {"id": "2" * 64, "kind": ngit_fold.KIND_COMMENT, "content": "hi",
                                 "created_at": 1100, "pubkey": TRUSTED_HEX,
                                 "tags": [["e", "bb" * 32], ["p", SELF_HEX]]}),
            ("wss://a.example", {"id": "3" * 64, "kind": ngit_fold.KIND_COMMENT, "content": "x",
                                 "created_at": 1200, "pubkey": TRUSTED_HEX,
                                 "tags": [["p", SELF_HEX]]}),
        ]

    reader = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch)
    grouped, answered = reader.comments_to([SELF_HEX, TRUSTED_HEX])

    assert len(calls) == 1
    assert calls[0]["tag"] == "p" and calls[0]["values"] == [SELF_HEX, TRUSTED_HEX]
    assert calls[0]["kinds"] == [ngit_fold.KIND_COMMENT]
    assert [event["id"] for event in grouped["aa" * 32]] == ["1" * 64]
    assert [event["id"] for event in grouped["bb" * 32]] == ["2" * 64]
    assert len(grouped) == 2
    assert "wss://a.example" in answered


def test_a_mention_on_a_pull_request_uses_the_pr_command(harness):
    pr = make_pr("e1", subject="Add a widget")
    harness.prs_data = ngit_fold.PrFeed(prs=(pr,), merges=(), revisions=(), closed=())
    harness.comments_by_root[pr.id] = [mention_event(
        "e2", root=pr.id, content="why this approach?",
        tags=[["E", pr.id], ["K", "1618"], ["p", SELF_HEX]])]

    harness.sync()

    reply = [task for task in harness.tasks() if task["idempotency_key"].startswith(
        "ngit:mention:")][0]
    assert "on PR" in reply["title"] and "ngit pr comment" in reply["body"]


def finish_card(harness, task_id: str, at: int) -> None:
    """Put a card in `done` at a chosen second: the fact a re-review turns on.

    The board refuses `done` on an open PR card today, so this uses the same escape the
    label tests do (drop this card's trigger) -- the state being simulated is one written
    before that guard existed, which is exactly the state the bridge has to heal.
    """
    set_review_status(harness, task_id, "done", force=True)
    harness.board.db.execute("UPDATE tasks SET completed_at = ? WHERE id = ?", (at, task_id))
    harness.board.db.commit()


def move_tip(harness, pr_id: str, tip: str, at: int) -> None:
    """Record a branch moving, the way a revision pass does: the tip and when it moved."""
    row = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr_id)
    detail = json.loads(row["detail"])
    detail["tip"], detail["tip_at"] = tip, at
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr_id, state=str(row["state"]),
                                 task_id=str(row["task_id"] or ""), detail=detail)


def test_a_review_request_on_a_pr_puts_its_review_back_in_the_queue(harness):
    """A comment that names the review role is work, not a message: the card goes back."""
    pr, task_id = pr_with_review_task(harness)
    finish_card(harness, task_id, at=1500)   # after the tip the link already records
    harness.comments_by_root[pr.id] = [mention_event(
        "r1", root=pr.id, created_at=2000,
        content=f"nostr:{npub(REVIEW_HEX)} - re-review pls.",
        tags=[["E", pr.id], ["K", "1618"], ["p", REVIEW_HEX]])]

    report = harness.sync()

    assert report.mentions["requested"] == 1 and report.mentions["created"] == 0
    assert harness.task(task_id)["status"] == "ready"
    assert any("Re-review requested" in comment["body"]
               for comment in harness.comments(task_id))
    row = harness.store.ngit_mention(ADDRESS, event_id("r1"))
    assert not row["task_id"] and json.loads(row["detail"])["role"] == roles_mod.REVIEW

    # The decision is made once: the same comment on the next poll is known, not replayed.
    again = harness.sync()
    assert again.mentions["requested"] == 0 and again.mentions["existing"] == 1


def test_a_review_request_older_than_the_card_is_not_replayed(harness):
    """The review it asked for already happened; re-queuing it would review a stale tip."""
    pr, task_id = pr_with_review_task(harness)
    finish_card(harness, task_id, at=1500)
    harness.comments_by_root[pr.id] = [mention_event(
        "r2", root=pr.id, created_at=900,
        content=f"nostr:{npub(REVIEW_HEX)} please look again",
        tags=[["E", pr.id], ["K", "1618"], ["p", REVIEW_HEX]])]

    report = harness.sync()

    assert report.mentions["requested"] == 0
    assert harness.task(task_id)["status"] == "done"
    row = harness.store.ngit_mention(ADDRESS, event_id("r2"))
    assert "finished after this request" in json.loads(row["detail"])["why"]


def test_a_mention_of_a_role_without_a_profile_becomes_a_task_to_run_it(harness):
    """The Deps Bot's answer is a run, not a reply: the task carries the command."""
    extra = roles_mod.roles_from_config({"deps": {"signer": npub(DEPS_HEX)}},
                                        self_npub=SELF_HEX)
    assert [role.name for role in extra] == [roles_mod.GATEWAY, roles_mod.DEPS]
    harness.roles = harness.roles + extra[1:]
    issue = make_issue("g1")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.comments_by_root[issue.hex] = [mention_event(
        "g2", root=issue.hex, content=f"nostr:{npub(DEPS_HEX)} is this bumped?",
        tags=[["E", issue.hex], ["K", "1621"], ["p", DEPS_HEX]])]

    harness.sync()

    task = [task for task in harness.tasks()
            if str(task["idempotency_key"]).startswith("ngit:mention:")][0]
    assert task["assignee"] == "default"
    assert "hng deps run --repo" in task["body"]
    assert roles_mod.DEPS in task["title"]


def test_a_card_finished_before_the_branch_moved_is_requeued(harness):
    """The heal for a tip recorded without a re-open: the card goes back for the new tip."""
    pr, task_id = pr_with_review_task(harness)
    finish_card(harness, task_id, at=1000)
    move_tip(harness, pr.id, "b" * 40, at=1100)

    report = harness.sync()

    assert report.prs["healed"] == 1
    assert harness.task(task_id)["status"] == "ready"
    assert any("branch moved" in comment["body"] for comment in harness.comments(task_id))
    # One heal per state, not one per poll.
    again = harness.sync()
    assert again.prs["healed"] == 0


def test_a_card_finished_after_the_tip_moved_is_left_alone(harness):
    """The reviewer read the branch after the move: nothing is stale."""
    pr, task_id = pr_with_review_task(harness)
    move_tip(harness, pr.id, "b" * 40, at=100)
    finish_card(harness, task_id, at=200)

    report = harness.sync()

    assert report.prs["healed"] == 0
    assert harness.task(task_id)["status"] == "done"


def test_issue_labels_accepts_any_namespace_and_keeps_the_author():
    """The issue gate asks "who said ready", not which display namespace wrote it."""
    issue_id = "f" * 64

    def fetch(**kwargs):
        return [("wss://a.example", {
            "id": "a" * 64, "kind": ngit_labels.KIND_LABEL, "pubkey": TRUSTED_HEX,
            "created_at": 10,
            "tags": [["L", "ngit.tools"], ["l", "ready", "ngit.tools"],
                     ["a", ADDRESS], ["e", issue_id]],
            "content": "ok",
        })]

    labels = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch).issue_labels(
        [issue_id])
    assert [(label.value, label.author) for label in labels[issue_id]] == [
        ("ready", npub(TRUSTED_HEX))]


def test_issue_labels_ignores_a_label_for_another_repository():
    issue_id = "e" * 64

    def fetch(**kwargs):
        return [("wss://a.example", {
            "id": "b" * 64, "kind": ngit_labels.KIND_LABEL, "pubkey": TRUSTED_HEX,
            "created_at": 10,
            "tags": [["l", "ready"], ["a", "30617:" + "99" * 32 + ":other"],
                     ["e", issue_id]],
        })]

    labels = ngit.RelayLabels(["wss://a.example"], ADDRESS, fetcher=fetch).issue_labels(
        [issue_id])
    assert labels[issue_id] == ()


def issue_with_tag_label(seed: str, *, author: str = TRUSTED_HEX,
                         labels: tuple[str, ...] = ("ready",),
                         a_tag: str = ADDRESS) -> dict:
    """A kind-1621 with NIP-34 labels on the event itself: `t` tags, no 1985 event."""
    tags = [["a", a_tag, "wss://relay.example"], ["subject", "Add dark mode"]]
    tags += [["t", label] for label in labels]
    return {"id": event_id(seed), "kind": ngit_fold.KIND_ISSUE, "content": "",
            "created_at": 1000, "pubkey": author, "tags": tags}


def test_issue_own_labels_reads_the_t_tags_and_names_the_issue_author():
    issue_id = event_id("e1")
    event = issue_with_tag_label("e1", labels=("ready", "feature"))
    relay = _LabelRelay([event])
    reader = ngit.RelayLabels(["wss://relay.example"], ADDRESS, fetcher=relay)

    labels = reader.issue_own_labels([issue_id])[issue_id]

    assert [(label.value, label.author) for label in labels] == [
        ("ready", npub(TRUSTED_HEX)), ("feature", npub(TRUSTED_HEX))]
    read = [ask for ask in relay.asks if ask["kinds"] == [ngit_fold.KIND_ISSUE]][0]
    assert read == {"kinds": [ngit_fold.KIND_ISSUE], "tag": "a", "values": [ADDRESS],
                    "a_tag": None}


def test_issue_own_labels_ignores_an_issue_for_another_repository():
    issue_id = event_id("e2")
    foreign = issue_with_tag_label("e2", a_tag="30617:" + "99" * 32 + ":other")
    relay = _LabelRelay([foreign])
    reader = ngit.RelayLabels(["wss://relay.example"], ADDRESS, fetcher=relay)

    assert reader.issue_own_labels([issue_id]).get(issue_id, ()) == ()


def test_a_ready_label_on_the_issue_event_itself_queues(home, store):
    """NIP-34 labels live in `t` tags on the issue; `ngit issue create --label ready` writes
    no kind-1985 event, and the issue's trusted author is the label's author."""
    issue = make_issue("e3", author=TRUSTED_HEX, subject="Add dark mode")
    event = issue_with_tag_label("e3", author=TRUSTED_HEX, labels=("ready",))
    relay = _LabelRelay([event])
    reader = ngit.RelayLabels(["wss://relay.example"], ADDRESS, fetcher=relay)
    made = Harness(home, store, issues=[issue], state=reader)
    made.details = {issue.hex: issue}
    try:
        report = made.sync()

        assert report.issues["created"] == 1 and report.issues["ready"] == 1
        task = made.tasks()[0]
        assert task["status"] == "ready"
        assert task["idempotency_key"] == f"ngit:issue:{issue.hex}"
    finally:
        made.close()


def test_a_t_ready_label_from_a_stranger_does_not_queue(home, store):
    issue = make_issue("e4", author=STRANGER_HEX, subject="Add dark mode")
    event = issue_with_tag_label("e4", author=STRANGER_HEX, labels=("ready",))
    relay = _LabelRelay([event])
    reader = ngit.RelayLabels(["wss://relay.example"], ADDRESS, fetcher=relay)
    made = Harness(home, store, issues=[issue], state=reader)
    made.details = {issue.hex: issue}
    try:
        report = made.sync()

        assert made.tasks() == []
        assert report.issues["waiting"] == 1
    finally:
        made.close()


class _LabelRelay:
    """A relay answering one `#e` filter, conjoined with `#a` when the filter carries one.

    That conjunction is the defect this section pins: the filter the gate used to send
    carried both tags, so a label event with no `a` was never served, however tolerant the
    parser was.
    """

    def __init__(self, events: list[dict]):
        self.events = [dict(event) for event in events]
        self.asks: list[dict] = []

    def __call__(self, *, relays, kinds, tag, values, limit=50, a_tag=None, secret=None):
        self.asks.append({"kinds": list(kinds), "tag": tag, "values": list(values),
                          "a_tag": a_tag})
        wanted = set(values)
        return [("wss://relay.example", event) for event in self.events
                if int(event["kind"]) in kinds
                and any(t[0] == tag and t[1] in wanted for t in event["tags"])
                and (not a_tag or ["a", a_tag] in event["tags"])]


def issue_label_event(seed: str, issue_id: str, *, value: str = "ready", a_tag: str = "",
                      author: str = TRUSTED_HEX) -> dict:
    """A kind-1985 on an issue: `e`+`p` always, this repository's `a` only when carried.

    This is the shape `ngit issue label` writes on 3.0.5 (`src/bin/ngit/sub_commands/
    label.rs`): `["L", "#t"]`, one `["l", value, "#t"]`, `["e", id, relay]`, `["p", author]`
    and `["alt", ...]` -- no `a` tag at all. The bridge's own writer carries this
    repository's `a` (`ngit_labels.label_event`); both shapes have to count.
    """
    tags = [["L", "#t"], ["l", value, "#t"], ["e", issue_id, "wss://relay.example"],
            ["p", author], ["alt", f"labelled issue with #{value}"]]
    if a_tag:
        tags.append(["a", a_tag])
    return {"id": event_id(seed), "kind": ngit_labels.KIND_LABEL, "content": "",
            "created_at": 1000, "pubkey": author, "tags": tags}


def test_the_issue_gate_sees_both_label_shapes_and_queues(home, store):
    """One issue, two live `ready` labels: this repository's `a`+`e`, and `e` alone."""
    issue = make_issue("d7", subject="Add a flag")
    carried = issue_label_event("d8", issue.hex, a_tag=ADDRESS)
    bare = issue_label_event("d9", issue.hex)
    relay = _LabelRelay([carried, bare])
    reader = ngit.RelayLabels(["wss://relay.example"], ADDRESS, fetcher=relay)
    made = Harness(home, store, issues=[issue], state=reader)
    made.details = {issue.hex: issue}
    try:
        report = made.sync()

        # The relay was asked by `#e` alone; the repository scoped the events afterwards.
        read = [ask for ask in relay.asks if ask["kinds"] == [ngit_labels.KIND_LABEL]][0]
        assert read == {"kinds": [ngit_labels.KIND_LABEL], "tag": "e",
                        "values": [issue.hex], "a_tag": None}
        labels = reader.issue_labels([issue.hex])[issue.hex]
        assert {label.event_id for label in labels} == {carried["id"], bare["id"]}
        assert report.issues["created"] == 1 and report.issues["ready"] == 1
        task = made.tasks()[0]
        assert task["status"] == "ready"
        assert task["idempotency_key"] == f"ngit:issue:{issue.hex}"
    finally:
        made.close()


def test_a_ready_label_for_another_repository_still_does_not_queue(home, store):
    """Reading by `#e` alone lets the event through; its foreign `a` is what refuses it."""
    issue = make_issue("da", subject="Add a flag")
    foreign = issue_label_event("db", issue.hex, a_tag="30617:" + "99" * 32 + ":other")
    relay = _LabelRelay([foreign])
    reader = ngit.RelayLabels(["wss://relay.example"], ADDRESS, fetcher=relay)
    made = Harness(home, store, issues=[issue], state=reader)
    made.details = {issue.hex: issue}
    try:
        report = made.sync()

        assert made.tasks() == []
        assert report.issues["waiting"] == 1
        assert reader.issue_labels([issue.hex])[issue.hex] == ()
    finally:
        made.close()


# -- the verdict on the PR -----------------------------------------------------

def verdict_detail(harness, pr_id: str) -> dict:
    """What the link row remembers about the verdict it published."""
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr_id) or {}
    return json.loads(link.get("detail") or "{}").get("verdict_published") or {}


def review_task_comment(harness, task_id: str, body: str) -> int:
    """A reviewer's comment on the card, as the board records it."""
    return harness.board.comment(task_id, "review", body)


def test_a_review_cards_verdict_is_published_on_the_pr_once(harness):
    """The card is the queue; the PR is the record. One pass carries the words across."""
    pr, task_id = pr_with_review_task(harness, commit="c0ffee")
    body = "Verdict: approved\n\nReviewed the diff and ran both gates: 1204 passed."
    review_task_comment(harness, task_id, body)

    report = harness.sync()

    assert harness.verdict_calls == [(pr.id, body, harness.comments(task_id)[0]["created_at"],
                                     npub(TRUSTED_HEX))]
    # And the revision it was written about, which the merge route reads back.
    assert harness.verdict_tips == ["c0ffee"]
    assert report.prs["verdicts"] == 1
    assert verdict_detail(harness, pr.id)["task"] == task_id
    assert verdict_detail(harness, pr.id)["event"].startswith("v001")

    # A quiet poll publishes nothing: the row remembers what the PR already carries.
    harness.prs_data = ([], [])
    report = harness.sync()
    assert len(harness.verdict_calls) == 1
    assert report.prs["verdicts"] == 0


def test_a_verdict_older_than_the_current_tip_is_published_without_one(harness):
    """A comment written before the tip moved is about the earlier commit; saying otherwise
    would let the merge route read an approval of a revision nobody looked at."""
    later = int(time.time()) + 600
    pr = make_pr("e7", commit="d0d0", created_at=later)
    harness.prs_data = ([pr], [])
    harness.sync()
    review_task_comment(harness, review_tasks(harness)[0]["id"], "Verdict: approved")

    harness.sync()

    assert harness.verdict_calls, "the verdict was published"
    assert harness.verdict_tips == [""]


def test_the_verdict_is_published_verbatim_not_summarised(harness):
    """`ngit pr view --comments` shows the review's own words, so the body is copied whole."""
    pr, task_id = pr_with_review_task(harness)
    body = ("## Verdict: changes needed (2 small items)\n\n"
            "1. src/x.py:41 — the second hunk drops the await.\n"
            "2. tests/test_x.py:9 — the gate passes on an empty result.\n\n"
            "Everything else is right; the diagnosis is sound.")
    review_task_comment(harness, task_id, body)

    harness.sync()

    published = ngit_verdict.card_verdict(task_id, harness.comments(task_id))
    assert published is not None
    assert published.label == "changes-requested"
    assert published.body == body
    assert harness.verdict_calls[0][1] == body


def test_a_review_verdict_publishes_once_per_card_not_once_per_poll(harness):
    """Idempotent on the card: a verdict nobody changed is not republished."""
    pr, task_id = pr_with_review_task(harness)
    review_task_comment(harness, task_id, "Verdict: approved")

    harness.sync()
    harness.sync()
    harness.sync()

    assert len(harness.verdict_calls) == 1


def test_a_second_review_card_publishes_its_own_verdict(harness):
    """A re-review is a new card and a new statement; the PR gets that one too."""
    pr, first = pr_with_review_task(harness)
    review_task_comment(harness, first, "Verdict: changes-requested\n\nTwo fixes.")
    harness.sync()

    second = hand_queued_review_task(harness, pr)
    review_task_comment(harness, second, "Verdict: approved\n\nBoth fixed.")
    harness.sync()

    assert [call[1] for call in harness.verdict_calls] == [
        "Verdict: changes-requested\n\nTwo fixes.", "Verdict: approved\n\nBoth fixed."]
    assert verdict_detail(harness, pr.id)["task"] == second


def test_a_failed_publish_is_reported_and_retried_on_the_next_pass(harness):
    pr, task_id = pr_with_review_task(harness)
    review_task_comment(harness, task_id, "Verdict: approved")
    harness.verdict_ok = False

    report = harness.sync()

    assert report.prs["verdict_errors"] == 1
    assert any("did not serve it back" in error for error in report.errors)
    assert verdict_detail(harness, pr.id) == {}

    harness.verdict_ok = True
    report = harness.sync()
    assert report.prs["verdicts"] == 1
    assert verdict_detail(harness, pr.id)["task"] == task_id


def test_a_dry_run_publishes_no_verdict_and_says_what_it_would_do(harness):
    pr, task_id = pr_with_review_task(harness)
    review_task_comment(harness, task_id, "Verdict: approved")

    report = harness.sync(dry_run=True)

    assert harness.verdict_calls == []
    assert report.prs["would_verdict"] == 1
    assert any("verdict(s) would be published" in line for line in report.lines())


def test_a_merged_pr_is_not_given_a_verdict_after_the_fact(harness):
    """The verdict is what the merge was decided on; publishing it afterwards is noise."""
    pr, task_id = pr_with_review_task(harness)
    review_task_comment(harness, task_id, "Verdict: approved")
    merge = ngit_fold.Merge(pr_id=pr.id, commit="b" * 40, created_at=1100)
    harness.prs_data = ([], [merge])

    harness.sync()

    assert harness.verdict_calls == []


def test_the_channel_gets_one_review_line_naming_the_card(harness):
    """`review <pr nevent> -> approved (task <id>)`, through the queue, and only once.

    The PR is named by its nevent, not its bare hex id: the notice lands in a Nostr plane,
    where a client renders the referenced event according to its own logic.
    """
    pr, task_id = pr_with_review_task(harness)
    review_task_comment(harness, task_id, "Verdict: approved")

    harness.sync()

    line = f"review {pr.nevent} -> approved (task {task_id})"
    assert [text for _who, text in harness.messages].count(line) == 1
    assert pr.id not in line

    # The notice is a receipt in the outbox, not a link state: the PR's lifecycle did not
    # move because a message about it went out.
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)
    assert link["state"] == "signalled"

    harness.prs_data = ([], [])
    harness.sync()
    assert [text for _who, text in harness.messages].count(line) == 1


def test_a_review_line_builds_the_nevent_when_the_link_row_never_stored_one(harness):
    """A row saved before the stored reference existed still yields a renderable reference."""
    pr, task_id = pr_with_review_task(harness)
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr.id)
    note = json.loads(link["detail"] or "{}")
    note.pop("nevent", None)
    harness.store.ngit_link_save(ADDRESS, ngit_fold.KIND_PR, pr.id, state=link["state"],
                                 task_id=link["task_id"], board=link["board"], detail=note)
    review_task_comment(harness, task_id, "Verdict: approved")

    harness.sync()

    line = f"review {pr.nevent} -> approved (task {task_id})"
    assert line in [text for _who, text in harness.messages]


def test_an_event_reference_is_built_from_whatever_the_row_holds():
    """The id, author and kind are enough to encode a reference a client can render."""
    ident = event_id("ab")
    built = ngit_fold.nevent_for(ident, author=npub(TRUSTED_HEX), kind=ngit_fold.KIND_PR)
    assert built == nevent(ident, kind=ngit_fold.KIND_PR, author=TRUSTED_HEX)
    # A value that is not an event id stays as it was, so a message can always print it.
    assert ngit_fold.nevent_for("not-an-event-id") == "not-an-event-id"
    assert ngit_fold.nevent_for(ident, kind=ngit_fold.KIND_PR).startswith("nevent1")


def test_a_verdict_with_no_publisher_configured_publishes_nothing(harness):
    """A deployment that has not adopted the review bot is quiet, not broken."""
    pr, task_id = pr_with_review_task(harness)
    harness.verdict_publisher = None
    review_task_comment(harness, task_id, "Verdict: approved")

    report = harness.sync()

    assert report.prs["verdicts"] == 0 and report.prs["verdict_errors"] == 0


def test_a_verdict_publishing_pass_still_reads_the_verdict_off_the_pr(harness):
    """One event, two readers: the label pass sees what the verdict publisher put there."""
    pr, task_id = pr_with_review_task(harness)
    review_task_comment(harness, task_id, "Verdict: approved")

    harness.sync()

    # The relay reader is asked for the PR's verdict every label pass; the test's answer is
    # empty here, so the label keeps its `review-required` -- but the card's own words have
    # been published, which is what the next pass (or a relay read) turns into `approved`.
    assert harness.read_calls
    assert harness.label_calls[-1][2] == ("review-required",)


# -- the ngit 3.0.5 re-push, from the recorded events -------------------------
#
# One branch pushed twice, published as two kind-1618 roots: the shape that made two review
# cards (`t_b88f06ec`, `t_f21e5cbc`) for one piece of work. The events below are the two real
# ones, kept whole in `fixtures/ngit-repush-two-roots.json`; the fixture's note says where
# they came from and why the `(<8 hex>)` in `ngit pr view --json` is not on the wire.

REPUSH_FIXTURE = Path(__file__).parent / "fixtures" / "ngit-repush-two-roots.json"


def repush_events() -> list[dict]:
    return list(json.loads(REPUSH_FIXTURE.read_text())["events"])


def repush_feed(events) -> ngit_fold.PrFeed:
    """What the pass reads for these events: the repository's own 1618s, parsed as usual."""
    return ngit.RelayPrs(["wss://relay.example"], ADDRESS,
                         fetcher=lambda **kwargs: list(events)).events(0)


def test_the_repush_fixture_carries_two_roots_of_one_published_branch():
    """The wire has no `(<pr id>)`: both roots name the same branch, each with its own tip."""
    feed = repush_feed(repush_events())
    first, second = sorted(feed.prs, key=lambda pr: pr.created_at)

    assert (first.id, second.id) == (
        "5e1f9dbe4280cb804d5d0197472e5c5d6914d68e3df2127b07d5d48aaad63051",
        "08baeaaf6792bd3d1361ceed725d03271f3a2ad77d284963a41dbb93a5451b63")
    assert first.branch == second.branch
    assert first.branch == "hermes-nostr-gateway/t_fc8bf1c9-merge-route-the-rest-of-the-"
    # ngit cuts `branch-name` to 60 characters and never decorates it. The client's
    # `pr/<branch>-(<8 hex>)` is a ref it builds to tell two roots apart on screen; a test
    # that folds on it would be folding on a string no relay ever carried.
    assert len(first.branch) == 60
    assert "(" not in first.branch and not first.branch.startswith("pr/")
    # Neither names a root (`E`), so both are proposals, and the second's `merge-base` is
    # the first's tip: a re-push, not a rebase.
    assert (first.commit, second.commit) == (
        "1d7aa4ad88d10ff1fa0c724667fc7c91537c5cf7",
        "0ad9f8dad061e7505f9acad6d7f2bf9b6c6a6c6a")
    assert feed.revisions == []


def test_the_two_roots_of_one_repush_make_one_card(harness):
    """The incident's shape, folded: one root link, one card, one announcement."""
    events = repush_events()
    harness.prs_data = repush_feed(events[:1])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")

    harness.prs_data = repush_feed(events[1:])
    report = harness.sync()

    tasks = review_tasks(harness)
    assert len(tasks) == 1 and tasks[0]["id"] == task_id
    assert len(root_links(harness)) == 1
    # The oldest proposal is the root: the card keeps the id it was made with.
    assert tasks[0]["idempotency_key"] == f"ngit:pr:{events[0]['id']}"
    # The second root is the same work: the card reopens with its tip, and no second card,
    # link or channel message follows.
    assert report.prs["reopened"] == 1 and report.prs["tasks"] == 0
    assert harness.task(task_id)["status"] == "ready"
    assert events[1]["tags"][[tag[0] for tag in events[1]["tags"]].index("c")][1] in \
        harness.comments(task_id)[-1]["body"]
    assert len(harness.messages) == 1


# -- the suffix `ngit pr checkout` puts in the branch name --------------------
#
# `ngit pr checkout <root>` creates `pr/<branch>-(<root event id, first 8 hex>)`, and a push
# made from that branch publishes the checked-out name as `branch-name` (ngit strips one
# leading `pr/` and cuts the rest to 60 characters). A branch of 49 characters or fewer
# therefore publishes `<branch>-(<8 hex>)` on a re-push. `_fold_root` strips that suffix when
# -- and only when -- the hex is the event id of the root the name claims, so this folds onto
# the first root while a branch that merely looks decorated stays a different branch. The
# incident's own branch was 74 characters, so the 60-character cut removed the suffix -- which
# is why its two events (the fixture above) carry one name.

SUFFIX_FIXTURE = Path(__file__).parent / "fixtures" / "ngit-suffixed-branch-repush.json"


def suffixed_repush_events() -> list[dict]:
    return list(json.loads(SUFFIX_FIXTURE.read_text())["events"])


def test_the_suffixed_fixture_is_one_branch_the_client_decorated():
    """The wire shape of a re-push from a checked-out PR branch: `name-(<8 hex>)`."""
    feed = repush_feed(suffixed_repush_events())
    first, second = sorted(feed.prs, key=lambda pr: pr.created_at)

    assert second.branch == f"{first.branch}-({first.id[:8]})"
    assert len(second.branch) <= 60  # within the writer's cut, so this shape can be published
    assert "E" not in [tag[0] for tag in suffixed_repush_events()[1]["tags"]]
    assert feed.revisions == []


def test_a_repush_from_the_checked_out_branch_makes_one_card(harness):
    """Two names, one branch: one root, one card and one revision, as the docs promise."""
    events = suffixed_repush_events()
    harness.prs_data = repush_feed(events[:1])
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    set_review_status(harness, task_id, "review")

    harness.prs_data = repush_feed(events[1:])
    report = harness.sync()

    tasks = review_tasks(harness)
    assert len(tasks) == 1 and tasks[0]["id"] == task_id
    assert len(root_links(harness)) == 1
    assert report.prs["reopened"] == 1 and report.prs["tasks"] == 0
    assert harness.task(task_id)["status"] == "ready"


def test_one_poll_carrying_both_checked_out_names_still_makes_one_card(harness):
    """The first poll may carry the re-push too; the oldest proposal is still the only card."""
    events = suffixed_repush_events()
    harness.prs_data = repush_feed(events)
    report = harness.sync()

    tasks = review_tasks(harness)
    assert len(tasks) == 1 and len(root_links(harness)) == 1
    assert tasks[0]["idempotency_key"] == f"ngit:pr:{events[0]['id']}"
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 1
    assert len(harness.messages) == 1


def test_a_branch_that_only_looks_decorated_is_a_new_pr(harness):
    """The suffix folds only when its hex opens the root it names, not on shape alone."""
    pr = make_pr("f3", commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    set_review_status(harness, review_tasks(harness)[0]["id"], "review")

    # Exactly eight lowercase hex in parens at the end -- ngit's shape -- but `deadbeef` does
    # not open this root, so it names a different branch, not the checked-out one.
    lookalike = make_pr("f4", commit="b" * 40, branch="pr/widget-(deadbeef)",
                        created_at=2000)
    harness.prs_data = ([lookalike], [])
    report = harness.sync()

    assert len(harness.tasks()) == 2 and len(pr_links(harness)) == 2
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 0


def test_two_cards_that_both_pushed_head_are_two_prs(harness):
    """`HEAD` is the client's checked-out commit, not the work's branch: it folds nothing.

    Two cards pushed `HEAD:refs/heads/pr/HEAD` in the same afternoon; the first is applied,
    and folding the second onto it left a live PR with no link, no card and no reply task
    for the comments on it. The branch names nothing, so it cannot name a re-push either.
    """
    docs = make_pr("aa", commit="a" * 40, branch="HEAD",
                   subject="Docs: merged work takes applied")
    tests = make_pr("ab", commit="b" * 40, branch="HEAD",
                    subject="tests: the sweep test's close is relative to now", created_at=2000)
    harness.prs_data = ([docs], [])
    harness.sync()
    harness.prs_data = ([tests], [])
    report = harness.sync()

    assert len(pr_links(harness)) == 2 and len(review_tasks(harness)) == 2
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 0


def test_a_decorated_branch_from_another_author_is_a_new_pr(harness):
    """The suffix names a root, not a branch: the author is still half the fold key."""
    pr = make_pr("f3", commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], [])
    harness.sync()
    set_review_status(harness, review_tasks(harness)[0]["id"], "review")

    other = make_pr("f4", author=STRANGER_HEX, commit="b" * 40,
                    branch=f"pr/widget-({pr.id[:8]})", created_at=2000)
    harness.prs_data = ([other], [])
    report = harness.sync()

    assert len(harness.tasks()) == 2 and len(pr_links(harness)) == 2
    assert report.prs["tasks"] == 1 and report.prs["revisions"] == 0


# -- an issue resolved by a maintainer's kind-1631 ----------------------------

RESOLVE_COMMIT = "b" * 40


def resolution(issue: ngit_fold.Issue, *, author: str = TRUSTED_HEX,
               commit: str = RESOLVE_COMMIT, event_id: str = "7" * 64) -> ngit_fold.Merge:
    """The status `hng ngit resolved` publishes: a kind-1631 naming the issue root."""
    return ngit_fold.Merge(pr_id=issue.hex, commit=commit, created_at=1500,
                      event_id=event_id, author=author)


def test_a_maintainer_resolution_finishes_the_issue_card_and_tells_the_channel_once(harness):
    """The merge route writes the record; the pass reads it back and closes the loop."""
    issue = make_issue("e1", subject="Fix the parser")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task_id = harness.tasks()[0]["id"]
    assert harness.task(task_id)["status"] == "ready"
    before = len(harness.messages)

    asked: list[list[str]] = []

    def statuses(ids):
        asked.append(list(ids))
        return ngit_fold.PrFeed(merges=[resolution(issue)])

    harness.statuses = statuses
    report = harness.sync()

    link = harness.store.ngit_link(harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)
    # The status read covers the linked issue root, not only PR roots.
    assert issue.hex in asked[0]
    assert link["state"] == "resolved"
    assert report.issues["resolved"] == 1
    card = harness.task(task_id)
    assert card["status"] == "done" and card["completed_at"]
    assert any("is resolved by the merge" in comment["body"]
               for comment in harness.comments(task_id))
    # One channel line, naming the commit that landed.
    assert len(harness.messages) == before + 1
    assert "resolved as " + RESOLVE_COMMIT in harness.messages[-1][1]

    # A later poll has nothing left to do: the link is final and the notice is not re-sent.
    report = harness.sync()
    assert report.issues["resolved"] == 0
    assert len(harness.messages) == before + 1


def test_a_strangers_resolution_is_ignored(harness):
    """Only a maintainer's kind-1631 resolves an issue, exactly as for a PR."""
    issue = make_issue("e2")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task_id = harness.tasks()[0]["id"]

    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[resolution(issue, author=STRANGER_HEX)])
    report = harness.sync()

    link = harness.store.ngit_link(harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)
    assert link["state"] == "ready"
    assert harness.task(task_id)["status"] == "ready"
    assert report.issues["resolved"] == 0
    assert any("ignored a merge status" in note for note in report.notes)


def test_a_resolution_for_a_root_the_board_does_not_link_is_ignored(harness):
    """A relay can answer with more than it was asked for; an unknown root changes nothing."""
    issue = make_issue("e3")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task_id = harness.tasks()[0]["id"]
    other = make_issue("e4")          # never filed, never linked

    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[resolution(other)])
    report = harness.sync()

    assert report.issues["resolved"] == 0
    assert report.errors == []
    assert harness.task(task_id)["status"] == "ready"


# -- a merge made off-box: the pass publishes the issue's record ---------------

class FakeResolver:
    """The pass's one write, replaced: it records the call and answers as a relay would.

    `existing` is what the publisher says when the issue already carries a record -- the
    state `scripts/merge_pr.sh` leaves behind -- and `error` is a publish that did not land.

    A call is recorded as `(issue_id, commit, pr_id, authors, issue_author)`: the last one is
    who the comment beside the record is about, and it is the issue's own author rather than
    whoever signed the record.
    """

    def __init__(self, *, existing: str = "", error: str = "", note: str = ""):
        self.calls: list[tuple[str, str, str, tuple[str, ...], str]] = []
        self.existing = existing
        self.error = error
        self.note = note

    def __call__(self, issue_id: str, *, commit: str, pr_id: str = "",
                 authors=(), issue_author: str = "") -> ngit_fold.Resolution:
        self.calls.append((issue_id, commit, pr_id, tuple(authors), issue_author))
        if self.error:
            return ngit_fold.Resolution(error=self.error)
        if self.existing:
            return ngit_fold.Resolution(ok=True, event_id=self.existing, existing=True,
                                        note=self.note)
        return ngit_fold.Resolution(ok=True, event_id=f"r{len(self.calls):03d}".ljust(64, "0"),
                               relays=2, note=self.note)


def _repo(harness) -> Path:
    """The checkout the harness points the pass at, as a git repository."""
    repo = harness.repo
    sandbox_git(repo, "init", "-b", "master")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    sandbox_git(repo, "add", "base.txt")
    sandbox_git(repo, "commit", "-qm", "base")
    return repo


def _commit(repo: Path, name: str, card: str) -> None:
    (repo / name).write_text(name + "\n", encoding="utf-8")
    sandbox_git(repo, "add", name)
    sandbox_git(repo, "commit", "-qm", f"the change in {name}\n\nCard: {card}")


def off_box_merge(harness, *cards: str) -> str:
    """A true merge in the checkout, as another box's merge button would leave it."""
    repo = _repo(harness)
    sandbox_git(repo, "checkout", "-qb", "work")
    for number, card in enumerate(cards):
        _commit(repo, f"work{number}.txt", card)
    sandbox_git(repo, "checkout", "-q", "master")
    sandbox_git(repo, "merge", "--no-ff", "-q", "-m", "Merge the proposal", "work")
    return sandbox_git(repo, "rev-parse", "HEAD").stdout.strip()


def off_box_replay(harness, *cards: str) -> tuple[str, list[str]]:
    """A replay: new commits on `master`, no merge commit, the tip last."""
    repo = _repo(harness)
    made: list[str] = []
    for number, card in enumerate(cards):
        _commit(repo, f"replay{number}.txt", card)
        made.append(sandbox_git(repo, "rev-parse", "HEAD").stdout.strip())
    return made[-1], made


def issue_and_pr(harness) -> tuple[ngit_fold.Issue, str, ngit_fold.PullRequest]:
    """An issue whose card the work was done under, and the PR that went with it."""
    issue = make_issue("f1", subject="Fix the parser", body="The parser drops lines.")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    card = harness.tasks()[0]["id"]
    pr = make_pr("f2", commit="c0ffee")
    harness.prs_data = ([pr], [])
    harness.sync()
    return issue, card, pr


def remote_status(pr: ngit_fold.PullRequest, commit: str, *, author: str = TRUSTED_HEX,
                  commits: tuple[str, ...] = (), event: str = "9") -> ngit_fold.Merge:
    """A maintainer's applied status, as relay.ngit.dev would carry it."""
    return ngit_fold.Merge(pr_id=pr.id, commit=commit, created_at=2500, event_id=event * 64,
                      author=author, commits=commits)


def test_a_merge_made_off_box_resolves_the_issue_its_card_answered(harness):
    """GitWorkshop publishes the PR's status and no issue record: the pass writes that half."""
    issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])

    report = harness.sync()

    assert [call[:3] for call in resolver.calls] == [(issue.hex, merge, pr.id)]
    assert TRUSTED_HEX in resolver.calls[0][3]
    # The comment beside the record is about the issue's author, not whoever signed the record.
    assert resolver.calls[0][4] == as_hex(issue.author)
    assert report.issues["published"] == 1
    assert report.issues["resolved"] == 1
    link = harness.store.ngit_link(harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)
    assert link["state"] == "resolved"
    detail = json.loads(link["detail"])
    assert detail["resolved"] == merge
    assert detail["resolved_event"] == "r001".ljust(64, "0")
    finished = harness.task(card)
    assert finished["status"] == "done" and finished["completed_at"]
    assert any("is resolved by the merge" in comment["body"]
               for comment in harness.comments(card))
    # One channel line for the resolution, naming the commit that landed.
    assert sum(1 for _who, text in harness.messages if "resolved as " + merge in text) == 1


def test_a_comment_that_did_not_publish_is_reported_without_losing_the_record(harness):
    """The record is the board's fact; the comment beside it is a line to retry."""
    _issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    resolver = FakeResolver(
        note="the issue's comment did not publish: no relay took the comment")
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])

    report = harness.sync()

    # The link still moves and the card still finishes: a sentence that did not publish must
    # not put the issue back to open.
    assert report.issues["resolved"] == 1
    assert report.errors == []
    assert any("comment did not publish" in note for note in report.notes)


def test_a_second_pass_publishes_nothing(harness):
    """The link is the state: a re-poll of the same status writes no second record."""
    _issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])
    harness.sync()

    report = harness.sync()

    assert len(resolver.calls) == 1
    assert report.issues["published"] == 0 and report.issues["resolved"] == 0


def test_a_strangers_applied_status_is_ignored(harness):
    """Only a maintainer's status is read; a stranger's publishes nothing."""
    issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(
        merges=[remote_status(pr, merge, author=STRANGER_HEX)])

    report = harness.sync()

    assert resolver.calls == []
    assert report.issues["published"] == 0 and report.issues["resolved"] == 0
    link = harness.store.ngit_link(harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)
    assert link["state"] != "resolved"
    assert any("ignored a merge status" in note for note in report.notes)


def test_a_merge_commit_the_checkout_lacks_degrades_with_an_error_line(harness):
    """Never guess a commit: an unreadable merge is a report line, and the issue stays open."""
    issue, _card, pr = issue_and_pr(harness)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(
        merges=[remote_status(pr, "f" * 40)])

    report = harness.sync()

    assert resolver.calls == []
    assert report.issues["published"] == 0
    assert any("is not in the checkout" in error for error in report.errors)
    link = harness.store.ngit_link(harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)
    assert link["state"] != "resolved"


def test_a_replayed_merge_is_read_through_the_commits_the_status_names(harness):
    """`ngit pr apply` leaves no merge commit; the `applied-as-commits` list is the set."""
    issue, card, pr = issue_and_pr(harness)
    tip, commits = off_box_replay(harness, card)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(
        merges=[remote_status(pr, tip, commits=tuple(commits))])

    report = harness.sync()

    assert [call[:3] for call in resolver.calls] == [(issue.hex, tip, pr.id)]
    assert report.issues["published"] == 1 and report.issues["resolved"] == 1


def test_a_trailer_naming_a_card_with_no_issue_link_is_a_no_op(harness):
    """Most cards answer no issue: the pass publishes nothing and reports nothing."""
    _issue, _card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, "t_99999999")
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])

    report = harness.sync()

    assert resolver.calls == []
    assert report.issues["published"] == 0 and report.errors == []


def test_a_merge_the_merge_script_already_recorded_publishes_nothing(harness):
    """The two routes converge on one event: the pass adopts the record it finds."""
    issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[
        remote_status(pr, merge), resolution(issue)])

    report = harness.sync()

    assert resolver.calls == []
    assert report.issues["published"] == 0 and report.issues["resolved"] == 1
    detail = json.loads(harness.store.ngit_link(
        harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)["detail"])
    assert detail["resolved_event"] == "7" * 64      # the merge route's event, not a new one


def test_a_record_already_on_the_issue_is_adopted_instead_of_published_again(harness):
    """`merge_pr.sh` may have published behind this pass's cursor: the publisher says so."""
    issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    existing = "8" * 64
    resolver = FakeResolver(existing=existing)
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])

    report = harness.sync()

    assert len(resolver.calls) == 1
    assert report.issues["published"] == 0 and report.issues["resolved"] == 1
    detail = json.loads(harness.store.ngit_link(
        harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)["detail"])
    assert detail["resolved_event"] == existing


def test_a_dry_run_decides_the_record_and_writes_nothing(harness):
    """The pass says what it would publish, and publishes none of it."""
    issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    resolver = FakeResolver()
    harness.resolver = resolver
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])

    report = harness.sync(dry_run=True)

    assert resolver.calls == []
    assert report.issues["would_publish"] == 1 and report.issues["would_resolve"] == 1
    link = harness.store.ngit_link(harness.target.key, ngit_fold.KIND_ISSUE, issue.hex)
    assert link["state"] != "resolved"
    assert harness.task(card)["status"] != "done"


def test_a_pass_with_no_maintainer_key_says_what_to_run(harness):
    """No key, no record: silence would read as "nothing to do", so the pass names the fix."""
    _issue, card, pr = issue_and_pr(harness)
    merge = off_box_merge(harness, card)
    harness.statuses = lambda ids: ngit_fold.PrFeed(merges=[remote_status(pr, merge)])

    report = harness.sync()

    assert report.issues["published"] == 0
    assert any("hng ngit resolved" in note for note in report.notes)


# -- a row for every proposal, and a count for a link nothing advances -------------


class _Busy:
    """A notifier that cannot reach the daemon: the notice stays queued, as it would."""

    def __call__(self, who, text, key=""):
        raise ngit.NotifyBusy("daemon busy")


def test_a_notice_this_pass_queued_is_not_stale(home, store):
    """`pending` is normal within the pass that queued it; only surviving a pass is news."""
    harness = Harness(home, store, notifier=_Busy())
    pr = make_pr("aa", commit="a" * 40)
    harness.prs_data = ([pr], [])

    report = harness.sync()

    assert report.prs["pending"] == 1
    assert report.prs["stale_pending"] == 0
    assert not any(line.startswith("stale:") for line in report.lines())


def test_a_row_pending_across_a_pass_is_counted_once(home, store):
    """The backfill's leftovers: seen, queued, and still waiting a pass later."""
    harness = Harness(home, store, notifier=_Busy())
    pr = make_pr("aa", commit="a" * 40)
    harness.store.ngit_link_save(ADDRESS, ngit.KIND_PR, pr.id, state="pending",
                                 task_id="t_example",
                                 detail={"author": pr.author, "branch": pr.branch,
                                         "subject": pr.subject, "commit": pr.commit,
                                         "nevent": pr.nevent})
    harness.store.ngit_notice_put(ADDRESS, ngit.KIND_PR, pr.id, "ready",
                                  conversation=harness.target.conversation, text="a PR")

    report = harness.sync()

    assert report.prs["stale_pending"] == 1
    assert report.prs["stale_orphaned"] == 0
    stale = [line for line in report.lines() if line.startswith("stale:")]
    assert len(stale) == 1 and "1 link row(s)" in stale[0]


def test_a_pending_row_with_no_notice_is_named_in_the_count(home, store):
    """`pending` with nothing in the queue is the row nothing will ever advance."""
    harness = Harness(home, store, notifier=_Busy())
    pr = make_pr("aa", commit="a" * 40)
    harness.store.ngit_link_save(ADDRESS, ngit.KIND_PR, pr.id, state="pending")

    report = harness.sync()

    assert report.prs["stale_pending"] == 1
    assert report.prs["stale_orphaned"] == 1


def test_audit_marks_every_open_root_linked_or_unlinked(harness):
    """The command that would have caught the incident in seconds."""
    linked = make_pr("aa", commit="a" * 40, branch="pr/one", created_at=1000)
    missing = make_pr("ab", commit="b" * 40, branch="pr/two", created_at=2000)
    harness.store.ngit_link_save(ADDRESS, ngit.KIND_PR, linked.id, state="signalled",
                                 task_id="t_card",
                                 detail={"author": linked.author, "branch": linked.branch})

    report = ngit.audit(harness.store, lambda since: ngit.PrFeed(prs=[linked, missing]),
                        ADDRESS, channel=harness.target.conversation, address=ADDRESS)

    marks = {entry.pr_id: entry.verdict for entry in report.entries}
    assert marks == {linked.id: ngit.AUDIT_LINKED, missing.id: ngit.AUDIT_UNLINKED}
    assert report.linked == 1 and report.unlinked == 1
    assert "no link row" in next(
        entry.why for entry in report.entries if entry.pr_id == missing.id)
    assert any(line.startswith("  UNLINKED") for line in report.lines())


def test_audit_explains_an_unlinked_root_that_folds_onto_a_linked_one(harness):
    """An unlinked re-push is still the bug, and the audit names the root it repeats."""
    root = make_pr("aa", commit="a" * 40, branch="pr/widget", created_at=1000)
    repeat = make_pr("ab", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness.store.ngit_link_save(ADDRESS, ngit.KIND_PR, root.id, state="signalled",
                                 detail={"author": root.author, "branch": root.branch})

    report = ngit.audit(harness.store, lambda since: ngit.PrFeed(prs=[root, repeat]),
                        ADDRESS)

    mark = next(entry for entry in report.entries if entry.pr_id == repeat.id)
    assert mark.verdict == ngit.AUDIT_UNLINKED
    assert f"folds onto {root.id[:8]}" in mark.why


def test_audit_marks_a_folded_root_and_names_its_root(home, store):
    """After the pass, the same root is accounted for: a row saying which root it repeats."""
    root = make_pr("aa", commit="a" * 40, branch="pr/widget", created_at=1000)
    repeat = make_pr("ab", commit="b" * 40, branch="pr/widget", created_at=2000)
    harness = Harness(home, store)
    harness.prs_data = ([root, repeat], [])
    harness.sync()

    report = ngit.audit(harness.store, lambda since: ngit.PrFeed(prs=[root, repeat]),
                        ADDRESS, channel=harness.target.conversation, address=ADDRESS)

    marks = {entry.pr_id: entry for entry in report.entries}
    assert marks[root.id].verdict == ngit.AUDIT_LINKED
    assert marks[repeat.id].verdict == ngit.AUDIT_FOLDED
    assert root.id[:8] in marks[repeat.id].why
    assert report.unlinked == 0


def test_audit_of_the_incident_feed_accounts_for_the_second_root(home, store):
    """The reproducer, end to end: the second root is a fold, not a hole."""
    events = folded_root_events()
    harness = Harness(home, store, trusted=(TRUSTED_HEX, events[0]["pubkey"]))
    harness.prs_data = repush_feed(events[:1])
    harness.sync()
    harness.prs_data = repush_feed(events[1:])
    harness.sync()

    feed = ngit.PrFeed(prs=[ngit.pull_request_from_event(event) for event in events])
    report = ngit.audit(harness.store, lambda since: feed, ADDRESS,
                        channel=harness.target.conversation, address=ADDRESS)

    marks = {entry.pr_id: entry for entry in report.entries}
    assert marks[events[1]["id"]].verdict == ngit.AUDIT_FOLDED
    assert events[0]["id"][:8] in marks[events[1]["id"]].why
    assert report.unlinked == 0


def test_audit_leaves_a_merged_root_out_of_the_open_set(harness):
    """A root a maintainer's applied status names is not open, so it is not audited."""
    pr = make_pr("aa", commit="a" * 40)
    merge = ngit.Merge(pr_id=pr.id, commit="b" * 40, created_at=1500)

    report = ngit.audit(harness.store,
                        lambda since: ngit.PrFeed(prs=[pr], merges=[merge]), ADDRESS)

    assert report.entries == []


def test_audit_trusts_a_merged_row_when_the_relay_has_aged_the_status_out(harness):
    """A finished PR must not read as open again because a relay dropped the status event."""
    pr = make_pr("aa", commit="a" * 40)
    harness.store.ngit_link_save(ADDRESS, ngit.KIND_PR, pr.id, state="merged",
                                 task_id="t_card")

    report = ngit.audit(harness.store, lambda since: ngit.PrFeed(prs=[pr]), ADDRESS)

    assert report.entries == []


# -- a label can vouch for an author -------------------------------------------
#
# The issue gate has always trusted a `ready` label's author over the issue's own; the
# PR gate gains the same shape in its own vocabulary: a `review-required` label from a
# key the gate itself trusts authorises the review an `hng ngit answer --yes` would.


def gate_link_state(harness, pr_id: str) -> str:
    """The state the link row carries: the gate's own record of what it asked."""
    link = harness.store.ngit_link(ADDRESS, ngit_fold.KIND_PR, pr_id) or {}
    return str(link.get("state") or "")


def test_a_review_required_label_from_a_trusted_key_queues_the_review(harness):
    """A stranger's PR carrying a trusted key's `review-required` label: queued, not asked."""
    pr = make_pr("lc1", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="c" * 64, author=TRUSTED_HEX),)

    report = harness.sync()

    task = review_tasks(harness)[0]
    assert task["status"] == "ready"
    assert task["idempotency_key"] == f"ngit:pr:{pr.id}"
    assert report.prs["held"] == 0 and report.errors == []
    text = harness.messages[0][1]
    assert "review authorised by the review-required label" in text
    assert npub(TRUSTED_HEX) in text
    # The hold's machinery never ran: no blocked card, no question.
    assert "Unrecognised author" not in text
    # And the row says what the message said. `asked` is a PR held for an author answer,
    # which the review walk skips on every later pass: the announcement would be the last
    # thing this gate ever did with the PR.
    assert gate_link_state(harness, pr.id) == "signalled"


def test_a_review_required_label_from_a_stranger_does_not_queue(harness):
    """The label's own author is judged: a stranger vouching for a stranger vouches nothing."""
    pr = make_pr("lc2", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="d" * 64, author=STRANGER_HEX),)

    report = harness.sync()

    task = review_tasks(harness)[0]
    assert task["status"] == "blocked"
    assert report.prs["held"] == 1
    assert "Unrecognised author" in harness.messages[0][1]
    # Nothing authorised it, so the question stands -- and the link may say so.
    assert gate_link_state(harness, pr.id) == "asked"


def test_a_vouched_pr_is_reviewed_after_the_announcement(harness):
    """The vouch authorises the review, not only the announcement.

    With the link delivered as `asked` the pass never read the PR again: an approval on the
    root never reached the card and the public label stayed `review-required` for the PR's
    whole life, however plain the verdict was.
    """
    pr = make_pr("lc5", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="c" * 64, author=TRUSTED_HEX),)
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    assert gate_link_state(harness, pr.id) == "signalled"

    # A reviewer took the card, and its approval lands on the PR root.
    set_review_status(harness, task_id, "review")
    review_verdict(harness, pr.id, ngit_labels.APPROVED, event_id="a" * 64, created_at=2000)

    harness.prs_data = ([], [])
    report = harness.sync()

    assert report.prs["approved"] == 1
    assert harness.task(task_id)["status"] == "done"
    assert "Verdict: approved" in str(harness.task(task_id)["result"])
    # The public word moved with the card: the queue's label is retracted (it is the
    # bridge's own event) and the verdict's is on. The vouch itself is the maintainer's
    # signature, and the bridge never retracts another key's label.
    carried = {label.event_id: label.value for label in harness.carried[pr.id]}
    assert ngit_labels.APPROVED in carried.values()
    bridge_events = {event for _pr, _address, add, _retract in harness.label_calls
                     for event in add}
    assert not (bridge_events & set(carried))


def test_a_held_card_is_released_when_the_label_arrives(harness):
    """The label-route twin of `hng ngit answer --yes`, walked the way production walks it.

    The first pass holds the card and the question is delivered, which is what puts the
    link in `asked` -- the state the gate actually holds a card in. The label then arrives,
    and the release has to free the card *and* leave the row where an answer leaves it, or
    the review freeze the release exists to end comes back.
    """
    pr = make_pr("lc3", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    assert harness.task(task_id)["status"] == "blocked"
    assert gate_link_state(harness, pr.id) == "asked"

    # The question was asked and answered on the relay, not at a terminal.
    harness.prs_data = ngit_fold.PrFeed()
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="e" * 64, author=TRUSTED_HEX),)

    report = harness.sync()

    assert harness.task(task_id)["status"] == "ready"
    assert report.prs["label_released"] == 1 and report.errors == []
    body = harness.comments(task_id)[-1]["body"]
    assert "review-required" in body and npub(TRUSTED_HEX) in body
    # The question was answered, not asked again: no second channel message.
    assert len(harness.messages) == 1
    # And the row is where `answer --yes` leaves it, so the review state resumes: a row
    # left in `asked` would keep the PR out of the review walk for ever.
    assert gate_link_state(harness, pr.id) == "signalled"


def test_the_regate_does_not_re_hold_a_label_authorised_card(harness):
    """`_regate_ready_prs` re-holds cards a deployment queued without a gate, not vouched ones."""
    pr = make_pr("lc4", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="f" * 64, author=TRUSTED_HEX),)
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    assert harness.task(task_id)["status"] == "ready"
    harness.prs_data = ngit_fold.PrFeed()

    report = harness.sync()

    assert harness.task(task_id)["status"] == "ready"
    assert report.prs["held"] == 0


def test_the_gate_reads_its_vouches_once_for_the_whole_pass(harness):
    """One label read for every untrusted PR the pass looks at, not one read per PR.

    A vouch read is a comment REQ and a label REQ per relay; asking per PR spent the pass's
    relay budget on the same question twice, and a poll of twenty proposals spent it twenty
    times.
    """
    first = make_pr("lc6", author=STRANGER_HEX, commit="a" * 40, branch="pr/one")
    second = make_pr("lc7", author=STRANGER_HEX, commit="b" * 40, branch="pr/two")
    harness.prs_data = ([first, second], ())

    harness.sync()

    ids = {first.id, second.id}
    # The gate's own read carries both proposals, and it is the only read: neither is
    # awaited by a review-state read (both cards are held, so there is no state to read).
    assert len(harness.read_calls) == 1
    assert set(harness.read_calls[0]) == ids
    assert [task["status"] for task in review_tasks(harness)] == ["blocked", "blocked"]


def test_the_bridges_own_queue_label_is_not_a_vouch(harness):
    """A machine signing the queue's word about its own PR is not a person vouching.

    This deployment's maintainer list names the gateway's own npub, so a bridge-published
    `review-required` is a label by a key the author gate admits. Counting it would let the
    gate authorise itself on every PR it has ever labelled.
    """
    harness.config = bridge_config(maintainers=(TRUSTED_HEX, SELF_HEX))
    pr = make_pr("lc8", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    assert harness.task(task_id)["status"] == "blocked"

    # The PR carries the queue's own word, signed by the gateway's key.
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="h" * 64, author=SELF_HEX),)
    harness.prs_data = ngit_fold.PrFeed()

    report = harness.sync()

    assert harness.task(task_id)["status"] == "blocked"
    assert report.prs["label_released"] == 0
    assert gate_link_state(harness, pr.id) == "asked"


def test_a_persons_question_is_not_answered_by_a_label(harness):
    """The label answers the author gate, never a review card's own blocked question.

    `signalled` is where a release leaves the row -- and where a worker's blocked question
    leaves it, once a person has answered the author gate at a terminal. Nothing on the row
    tells the two apart, so nothing automatic may release it.
    """
    pr = make_pr("lc9", author=STRANGER_HEX, commit="a" * 40, branch="pr/widget")
    harness.prs_data = ([pr], ())
    harness.sync()
    task_id = review_tasks(harness)[0]["id"]
    # The author question is answered at a terminal; the review worker then parks its own.
    assert harness.board.release(task_id, author="operator", comment="authorised by hand")
    harness.store.ngit_link_state(ADDRESS, ngit_fold.KIND_PR, pr.id, "signalled")
    harness.board.block(task_id, kind="needs_input", author="review",
                        comment="Verdict: needs_input -- which of the two APIs?")
    harness.prs_data = ngit_fold.PrFeed()
    harness.carried[pr.id] = (ngit_labels.Label(
        value="review-required", event_id="i" * 64, author=TRUSTED_HEX),)

    report = harness.sync()

    assert harness.task(task_id)["status"] == "blocked"
    assert report.prs["label_released"] == 0


# -- claim labels: the reviewer's `reviewing`, the bridge's issue words --------


def set_task_status(harness, task_id: str, status: str, *,
                    claim_expires: int | None = None) -> None:
    """Move a card the way the board would; the label pass reads only the row."""
    harness.board.db.execute(
        "UPDATE tasks SET status = ?, claim_expires = ? WHERE id = ?",
        (status, claim_expires, task_id))


def test_a_claimed_review_card_puts_reviewing_on_the_pr_with_its_tip(harness):
    """The reviewer's column says a review is running, for the revision it is reading."""
    pr, task = pr_with_review_task(harness, seed="e8", commit="abc123")
    set_task_status(harness, task, "running", claim_expires=int(time.time()) + 600)

    harness.prs_data = ([], [])
    report = harness.sync()

    assert harness.review_label_calls[-1] == (pr.id, "reviewing", "abc123")
    values = {label.value for label in harness.carried[pr.id]}
    assert values == {"reviewing", "review-required"}
    claim = next(label for label in harness.carried[pr.id] if label.value == "reviewing")
    assert claim.author == REVIEW_HEX
    assert "Tip: abc123" in claim.content
    assert report.prs["review_labels"] == 1
    # The claim is the reviewer's word: the bridge's key never signs it.
    for _pr, _address, add, _retract in harness.label_calls:
        assert not (set(add) & set(ngit_labels.REVIEWER_LABELS))

    # A quiet poll sees the claim it published and does not publish it again.
    calls = len(harness.review_label_calls)
    harness.sync()
    assert len(harness.review_label_calls) == calls


def test_a_verdict_replaces_the_claim_and_leaves_no_reviewing_label(harness):
    pr, task = pr_with_review_task(harness, seed="e9", commit="abc123")
    set_task_status(harness, task, "running")
    harness.prs_data = ([], [])
    harness.sync()
    assert {label.value for label in harness.carried[pr.id]} == {
        "reviewing", "review-required"}

    review_verdict(harness, pr.id, "approved", event_id="a" * 64, created_at=3000)
    harness.prs_data = ([], [])
    harness.sync()

    assert harness.review_label_calls[-1][:2] == (pr.id, "approved")
    assert {label.value for label in harness.carried[pr.id]} == {"approved"}


def test_an_abandoned_review_claim_retracts_the_reviewing_label(harness):
    pr, task = pr_with_review_task(harness, seed="ea", commit="abc123")
    set_task_status(harness, task, "running")
    harness.prs_data = ([], [])
    harness.sync()
    assert any(label.value == "reviewing" for label in harness.carried[pr.id])

    # The card stopped running without a verdict: the claim is over, and so is its word.
    set_task_status(harness, task, "blocked")
    harness.prs_data = ([], [])
    report = harness.sync()

    assert not any(label.value == "reviewing" for label in harness.carried[pr.id])
    assert {label.value for label in harness.carried[pr.id]} == {"review-required"}
    assert any("retracted the reviewer's `reviewing` label" in note for note in report.notes)


def test_a_crashed_reviewers_expired_claim_is_not_reviewing(harness):
    """The row still says running, but the lease ran out: nothing is being reviewed."""
    pr, task = pr_with_review_task(harness, seed="eb", commit="abc123")
    set_task_status(harness, task, "running", claim_expires=1)

    harness.prs_data = ([], [])
    harness.sync()

    assert not any(label.value == "reviewing" for label in harness.carried[pr.id])


def test_an_issue_carries_in_progress_while_its_card_is_claimed_and_running(harness):
    issue = make_issue("c1", subject="Fix the parser")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task = harness.tasks()[0]
    # Queued on the board: the word is the card's, so a ready card says nothing.
    assert not any(call[0] == issue.hex for call in harness.label_calls)

    set_task_status(harness, task["id"], "running", claim_expires=int(time.time()) + 600)
    report = harness.sync()

    assert harness.label_calls[-1] == (issue.hex, ADDRESS, ("in-progress",), ())
    assert {label.value for label in harness.carried[issue.hex]} == {"in-progress"}
    assert report.issues["labels"] == 1

    # A quiet poll sees the word it wrote and does not publish it again.
    calls = len(harness.label_calls)
    harness.sync()
    assert len(harness.label_calls) == calls


def test_the_issue_word_follows_the_card_blocked_then_ends(harness):
    issue = make_issue("c2", subject="Fix the parser")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task = harness.tasks()[0]
    set_task_status(harness, task["id"], "running")
    harness.sync()
    assert {label.value for label in harness.carried[issue.hex]} == {"in-progress"}

    set_task_status(harness, task["id"], "blocked")
    harness.sync()
    assert {label.value for label in harness.carried[issue.hex]} == {"blocked"}
    assert harness.label_calls[-1][2] == ("blocked",)
    assert len(harness.label_calls[-1][3]) == 1  # the `in-progress` event retracted

    set_task_status(harness, task["id"], "done")
    harness.sync()
    assert not any(label.value for label in harness.carried.get(issue.hex, ()))
    assert harness.label_calls[-1][2] == ()
    assert len(harness.label_calls[-1][3]) == 1  # the `blocked` event retracted


def test_an_expired_issue_claim_drops_in_progress(harness):
    issue = make_issue("c3", subject="Fix the parser")
    harness.issues = [issue]
    harness.details = {issue.hex: issue}
    harness.sync()
    task = harness.tasks()[0]
    set_task_status(harness, task["id"], "running", claim_expires=int(time.time()) + 600)
    harness.sync()
    assert {label.value for label in harness.carried[issue.hex]} == {"in-progress"}

    # The worker died: the row still says running, the lease is in the past.
    set_task_status(harness, task["id"], "running", claim_expires=1)
    harness.sync()
    assert not any(label.value == "in-progress"
                   for label in harness.carried.get(issue.hex, ()))
