"""The ngit bridge: a channel's repo issues become work, its PRs are announced in it.

One mapping, two directions. `concord.projects` already says which checkout a channel's
work belongs to; it now also says which board that work queues on (see `projects.py`), so
the same lookup serves the inbound and the outbound half of the bridge (both in
`ngit_pass.py`; this file is the half that reads):

    inbound   kind-1621 issue    -> a task on the channel's board
              kind-1111 comment  -> a task comment, in the order the issue carries them
              a comment naming a role -> the role's answer (see `roles.py`): a reply task for
                                   the gateway, the PR's review re-queued for the review
                                   role, the run to make for a role with no profile -- from
                                   a trusted npub only, on the same gate on every plane
              kind-1631 resolved -> the issue the card's work answered is resolved by a
                                   merge: the link moves to `resolved`, one line in the
                                   channel, and a card still open is completed by it
    outbound  kind-1618 PR       -> one "ready for review" message in the channel, and one
                                   review task on that board (a verdict, never a merge:
                                   merging is the operator's)
              kind-1619 revision -> reopens that one task with the new tip, as one comment;
                                   a revision never makes a second card
              a card finished before the tip moved -> re-queued for the tip the PR carries
                                   (the heal for a move that was recorded without a re-open)
              a verdict comment  -> finishes the review task's role: approved completes it
                                   with the verdict as its result, changes-requested queues
                                   one fix card (keyed on the verdict event) for the
                                   implementer, with the findings; the review card stays
                                   parked on the verdict and a revision reopens it
              a verdict already behind the cursor -> `hng ngit reconcile --channel <id>`
                                   reads the PR root again and applies it to the card parked
                                   on it; a dry run names the cards and the transitions first
              kind-1631 applied  -> one "merged as <commit>" follow-up, which also completes
                                   every card the PR owns, naming the merge commit
              kind-1632 closed   -> blocks the PR's cards for a person, naming the event:
                                   a close is not a merge and cannot finish a card

**`applied` has two witnesses.** The status record is one: a kind-1631 names the commit.
The other is the checkout itself, because `ngit pr apply` replays a proposal's patches as
**new** commits -- the tip the PR event names never becomes an ancestor of the branch it
landed on -- and the kind-1631 is published by a merge route that may not have run. So a
PR the record leaves open is asked about directly: is every patch it adds already on the
base branch (`git patch-id`, `applied.py`)? If it is, the PR is applied, its cards are
finished by the same path a recorded merge takes, and the comment says the content is the
proof. If it is not, the refusal says what was compared, so "open at <tip>" is never said
about a proposal whose content is already in.

**`done` requires `applied`, or an approval.** A PR card whose PR is still open cannot be
completed by a worker -- the agent's tool, `hermes kanban complete`, or `--force` -- because
the bridge installs a guard on the board itself (`ngit_guard`). A merge releases it, a
reviewer's approving verdict releases it, and a close keeps it refusing. A worker finishes at
`review`; the verdict or the merge finishes the card.

A review task is a task like any other: the bridge names the PR, says which profile it is
dispatched to, and stops there. The model is the board's to decide -- the board's default,
then the assignee profile's own model -- so reviewing on a different model is the operator's
call (`hermes kanban set-model`), not a second knob in this config.

Authorisation is the control pane's, and it is expressed on the repository. An issue is queued
only when a trusted npub (`control.trusted_npubs` or the concord plane's own list) has published
the configured `ready` label on it: until then the issue is recorded `waiting`, with no card and
one line in the channel, so filing is not the same thing as asking for work. The label is
published where the contributor can see it, which a channel question is not. `ready_label: ""`
restores the author-keyed rule (a trusted author's issue is queued on sight; anyone else's is
held `blocked` and asked about once). A comment that @mentions this gateway is the other thing
addressed to the bot rather than the repo, and becomes one reply task for a trusted author.

State (the `ngit_*` tables in `store.py`): one link per issue and per PR root, carrying the
task id and the lifecycle the bridge reached, plus a per-repo high-water mark so a poll asks
only for what is new. A task deleted by hand leaves its `deleted` link behind, so the next
sync does not silently recreate it; `--recreate` is how an operator asks for it back.

A PR notice is queued before it is posted and marked sent only when the daemon took it, so a
poll that is cut off mid-send (a turn holds the daemon past the socket timeout) leaves the
notice `pending` rather than lost. Each notice carries an idempotency key, which is what makes
retrying it safe: the daemon answers a repeated key with the message it already published.

Nothing about a particular box is compiled in: the repo path, board slug, conversation and
trusted npubs all arrive from configuration, and the one thing read from the checkout is the
repository's own NIP-34 address.

The module is the bridge's *read* surface: the `ngit` binary preflight, the two relay
readers (`RelayPrs`, `RelayLabels`), the channel-to-checkout resolution and the CLI's
`answer`. The rest lives beside it, one file per reason to change: `ngit_fold` (events
into one record), `ngit_report` (what a pass says), `ngit_pass` (the state machine),
`ngit_guard`, `ngit_verdict`, `ngit_labels`, `ngit_merge`, `ngit_close`, `ngit_watch`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import nostr_sdk as sdk

from . import ngit_guard
from .control import ControlConfig, as_hex
from .fetch import fetch_many_blocking, fetch_tagged_blocking
from .kanban import Board, BoardError
from .ngit_config import REPO_TOKEN_PREFIX, BridgeConfig, Target
from .ngit_fold import (
    _HEX,
    KIND_APPLIED,
    KIND_CLOSED,
    KIND_COMMENT,
    KIND_ISSUE,
    KIND_PR,
    KIND_PR_REVISION,
    Closed,
    Issue,
    Merge,
    PrFeed,
    PullRequest,
    Revision,
    _as_list,
    _detail,
    _fold_root,
    _tags,
    closed_from_event,
    event_hex,
    folded_into,
    is_future,
    is_skipped,
    issue_detail_from_json,
    issue_from_json,
    merge_feeds,
    merge_from_event,
    npub_of,
    pull_request_from_event,
    revision_from_event,
)
from .ngit_labels import (
    KIND_LABEL,
    Label,
    Verdict,
    live_label,
    newest_verdict,
    verdict_history,
)
from .projects import ProjectMap, board_dir, hermes_home
from .store import Store

log = logging.getLogger("hng.ngit")

#: The plane whose trusted list decides an issue's author. Concord, because that is the
#: plane a channel belongs to; `trusted_in` unions it with the global list.
TRUSTED_PLANE = "concord"


#: States a link can hold. `held` means the question has not reached the channel yet (a
#: retry is correct); `asked` means it did (asking again is not). For a PR, `pending` is the
#: same idea: it is known, and its notice is either queued or posted but not yet confirmed.
#: `held`/`asked`/`declined` are the author gate: a PR whose author nobody recognises sits
#: on one of them until a trusted person answers, and none of the three is authorised work.
ISSUE_STATES = frozenset({"ready", "held", "asked", "authorised", "declined", "deleted",
                          "waiting"})
PR_STATES = frozenset({"pending", "signalled", "held", "asked", "declined",
                       "merged", "closed"})


#: Guard states the pass must never walk back. A PR does not un-merge, a closed proposal does
#: not reopen (a re-push is a second root, not a revival), and an approving verdict stays an
#: approval -- so `applied`, `closed` and `approved` are final on the board. This matters
#: because the PR feed is **incremental**: a pass whose window held no news about a PR has not
#: learned that it is open, only that nothing arrived, and relay delivery can put a status
#: event behind the cursor for good. Rewriting `open` on that silence is what pinned a closed
#: PR's card in place; on an `approved` guard it would re-make the refusal trigger on a card
#: the verdict already finished (see docs/queue-and-prs.md, "The guard is monotonic").
#:
#: `approved` carries one caveat the other two do not: it is final only for the tip it was
#: given for. The approval *released* the trigger, so an approval left standing over a newer
#: tip is not merely stale -- it leaves the card `_revisions` just reopened with nothing to
#: refuse its completion. `_guard_covers_tip` is where that is decided.
TERMINAL_GUARD_STATES = frozenset({ngit_guard.APPLIED, ngit_guard.APPROVED, ngit_guard.CLOSED})


#: Seconds of overlap on a relay cursor. Relays apply `since` inclusively and clocks drift;
#: the link table, not the cursor, is what stops a replayed event being reported twice.
CURSOR_OVERLAP_S = 300


#: How many linked PRs one `#e` status read asks about. A status cannot change anything for
#: a PR the board has already finished, so the set is the open links; the cap bounds a board
#: that never closed anything, and the newest links are the ones news is about.
MAX_STATUS_PRS = 50


#: How many status events one request keeps. The relay's `limit` counts events, not roots:
#: one filter naming every linked root can spend its whole read-ahead on the first few
#: roots' statuses (applied, closed, a retry of either) and stop before the last ones --
#: and the status that goes missing is the close on a repo busy enough to need the widening.
STATUS_READ_AHEAD = 20


#: How many roots one `#e` status request names. At eight roots a request the read-ahead
#: above covers every root's applied and closed status and still has room for a retried
#: publish, so no root's status can be truncated away by a neighbour's history.
STATUS_CHUNK = 8


#: The cursor row the sweep keeps: when it last read through. Separate from `prs` on purpose --
#: the sweep must never move the cursor proposals are read with, because an event it reported is
#: not an event the incremental poll delivered.
SWEEP_CURSOR = "prs_reconcile"


#: How long one notice waits for the daemon. A turn can hold the daemon for longer than a
#: socket round trip takes, so the timeout is generous -- but it still has to end: the notice
#: is queued, and giving up on it is what lets the poll finish and the next one retry.
NOTIFY_TIMEOUT_S = 20.0


#: The oldest `ngit` the bridge will drive. Pinned because the bridge parses `--json`
#: documents and reads the `merge-commit-id` tag, and a missing or older binary must fail at
#: a preflight rather than at 03:00 in a cron log. Bump this when a document the bridge
#: reads changes shape, and keep `hng doctor` on the same constant.
NGIT_FLOOR = "3.0.4"


#: Named in every dependency error: a version, and how to get it.
NGIT_INSTALL_HINT = (
    f"install ngit >= {NGIT_FLOOR} (`cargo install ngit --version {NGIT_FLOOR}`, or "
    "`ngit update` when it is already installed) and put the directory holding it on PATH")


# -- the ngit binary ----------------------------------------------------------


class NgitError(RuntimeError):
    """A sync or an answer cannot proceed; the message says what the operator must fix."""


@dataclass(frozen=True)
class NgitStatus:
    """What `ngit` is on this host: where it is, what version, or why it is unusable."""

    binary: str
    path: str = ""
    version: str = ""
    problem: str = ""

    @property
    def usable(self) -> bool:
        return not self.problem

    def as_dict(self) -> dict[str, Any]:
        return {"binary": self.binary, "path": self.path, "version": self.version,
                "floor": NGIT_FLOOR, "usable": self.usable, "problem": self.problem}


def ngit_binary() -> str:
    """The command the bridge runs: `ngit`, or `$HNG_NGIT` for a build outside PATH."""
    return os.environ.get("HNG_NGIT") or "ngit"


@dataclass(frozen=True)
class NgitProbe:
    """One look at the host: where `ngit` is, and what it said when asked.

    An empty `path` means there is no such command; `error` means it exists but could not
    be run at all; otherwise `stdout`, `stderr` and `code` are what `--version` produced.
    Nothing here judges the answer -- that is `ngit_status`'s job -- so this is the one
    structure a test has to invent to describe a host without an `ngit` on it.
    """

    path: str = ""
    stdout: str = ""
    stderr: str = ""
    code: int = 0
    error: str = ""


def probe_ngit(binary: str) -> NgitProbe:
    """Find `binary` and ask its version: the single host lookup, so it can be stubbed.

    The suite runs on machines with no `ngit` at all (CI is one), so a test that is about
    the message, the exit code or the ordering stubs this and leaves the host out of it.
    """
    found = shutil.which(binary)
    if not found:
        return NgitProbe()
    try:
        done = subprocess.run([found, "--version"], capture_output=True, text=True,
                              timeout=15.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return NgitProbe(path=found, error=str(exc))
    return NgitProbe(path=found, stdout=done.stdout or "", stderr=done.stderr or "",
                     code=done.returncode)


def parse_version(text: str) -> tuple[int, ...]:
    """A version out of `ngit --version` output, dotted numeric components only.

    The line is `ngit 3.0.4`; update notices on stderr are ignored because only stdout is
    read. Returns an empty tuple when nothing parseable is there.
    """
    for token in (text or "").split():
        candidate = token.strip().lstrip("v")
        parts = candidate.split(".")
        if parts and all(part.isdigit() for part in parts if part) and len(parts) >= 2:
            return tuple(int(part) for part in parts if part)
    return ()


def ngit_status() -> NgitStatus:
    """Resolve the binary and its version once, for the preflight and for `doctor`.

    Never raises: a missing or too-old binary is an answer, not an exception, so both
    callers can report it in their own shape. The problem text names the binary, the floor
    and how to install it, because "ngit is not installed" is not actionable.

    The host is read exactly once, by `probe_ngit`, and everything here is a judgement on
    what came back. That seam is what lets the suite describe a host with no `ngit` at all.
    """
    binary = ngit_binary()
    probe = probe_ngit(binary)
    if not probe.path:
        return NgitStatus(binary=binary, problem=f"`{binary}` was not found on PATH; "
                                                 f"the bridge needs ngit >= {NGIT_FLOOR}: "
                                                 f"{NGIT_INSTALL_HINT}")
    found = probe.path
    if probe.error:
        return NgitStatus(binary=binary, path=found,
                          problem=f"`{found} --version` could not be run ({probe.error}); "
                                  f"the bridge needs ngit >= {NGIT_FLOOR}: "
                                  f"{NGIT_INSTALL_HINT}")
    version = parse_version(probe.stdout)
    if probe.code != 0 or not version:
        detail = ((probe.stderr or probe.stdout or "").strip().splitlines() or [""])[0][:200]
        return NgitStatus(binary=binary, path=found,
                          problem=f"`{binary} --version` did not name a version "
                                  f"({detail or f'exit {probe.code}'}); the bridge "
                                  f"needs ngit >= {NGIT_FLOOR}: {NGIT_INSTALL_HINT}")
    text = ".".join(str(part) for part in version)
    if version < parse_version(NGIT_FLOOR):
        return NgitStatus(binary=binary, path=found, version=text,
                          problem=f"found ngit {text} at {found}, but the bridge needs "
                                  f">= {NGIT_FLOOR}: {NGIT_INSTALL_HINT}")
    return NgitStatus(binary=binary, path=found, version=text)


def require_ngit() -> NgitStatus:
    """The preflight for anything that shells out to `ngit`: raise with the fix, or pass."""
    status = ngit_status()
    if not status.usable:
        raise NgitError(status.problem)
    return status


# -- reading a repository and its relays --------------------------------------


def run_ngit(repo: Path, args: Sequence[str], *, timeout: float = 120.0) -> Any:
    """One `ngit ... --json` call from inside the checkout.

    Only stdout is parsed: ngit keeps relay progress and notices on stderr, and `--json`
    promises exactly one document. A non-zero exit carries the stderr line, never a
    traceback, because this runs from cron and its output is a log line.
    """
    command = [ngit_binary(), *args, "--json"]
    try:
        done = subprocess.run(command, cwd=str(repo), capture_output=True, text=True,
                              timeout=timeout)
    except FileNotFoundError as exc:
        raise NgitError(ngit_status().problem
                        or f"`{ngit_binary()}` could not be run") from exc
    except subprocess.TimeoutExpired as exc:
        raise NgitError(f"ngit {args[0] if args else ''} timed out after {timeout:.0f}s"
                        ) from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        raise NgitError(f"ngit {' '.join(args)} failed ({done.returncode}): "
                        f"{(detail[-1] if detail else 'no output')[:300]}")
    text = (done.stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise NgitError(f"ngit {' '.join(args)} did not print one JSON document: "
                        f"{text[:200]}") from exc


@dataclass(frozen=True)
class RepoRef:
    """What a checkout says about its Nostr repository: its address and where to read it."""

    address: str = ""
    #: The announcement's relay hints: where that repository's issues and PRs are published.
    relays: tuple[str, ...] = ()
    #: The announcement's maintainers, as hex. Status events (a merge, a close) are theirs
    #: to publish; a stranger who tags the repository is not a maintainer.
    maintainers: tuple[str, ...] = ()


def _relay_url(host: str) -> str:
    """A hosting server as a relay URL: `ngit repo --json` names them without a scheme."""
    value = (host or "").strip()
    if not value:
        return ""
    if "://" in value:
        return value
    return f"wss://{value}"


class Ngit:
    """The `ngit` CLI, as this bridge uses it: a repo's address and its issues."""

    def __init__(self, repo: Path, *, runner: Callable[..., Any] = run_ngit):
        self.repo = Path(repo)
        self._run = runner

    def repository(self) -> RepoRef:
        """The repository announcement, from `ngit repo --json`.

        Empty for a checkout that is not announced on Nostr: the bridge then keys its state
        on the path and imports no PRs, rather than guessing an address. A failing call is
        not fatal here either: the issue import reports it, and aborting before that would
        turn a missing nostr remote into a sync that does nothing at all.
        """
        try:
            data = self._run(self.repo, ["repo"])
        except NgitError as exc:
            log.warning("ngit: cannot read %s's repository: %s", self.repo, exc)
            return RepoRef()
        if not isinstance(data, dict) or not data.get("is_nostr_repo"):
            return RepoRef()
        # The servers that host this repository are the relays its events live on -- and a
        # retracted label has to reach every one of them, so they are read from the checkout
        # rather than left to the announcement's hints alone.
        hosts = tuple(_relay_url(str(host)) for host in _as_list(data.get("grasp_servers")))
        # Maintainers come from the announcement, not from whoever tagged it. ngit spells
        # the resolved set `confirmed_maintainers` and the raw set `maintainers`; the
        # confirmed list is the one that has been through its signature check.
        who = _as_list(data.get("confirmed_maintainers")) or _as_list(data.get("maintainers"))
        maintainers = tuple(dict.fromkeys(
            as_hex(str(key)) for key in who if as_hex(str(key or ""))))
        coordinate = str(data.get("coordinate") or "").strip()
        if coordinate:
            try:
                parsed = sdk.Nip19Coordinate.from_bech32(coordinate)
                found = parsed.coordinate()
                address = (f"{found.kind()}:{found.public_key().to_hex()}:"
                           f"{found.identifier()}")
                # The naddr carries the announcement's relay hints, which is exactly the
                # read set for its issues and PRs (NIP-34); the hosting servers are the
                # rest of it.
                hints = tuple(str(url) for url in parsed.relays())
                return RepoRef(address=address,
                               relays=tuple(dict.fromkeys((*hints, *[h for h in hosts if h]))),
                               maintainers=maintainers)
            except Exception:  # noqa: BLE001 - fall through to the explicit fields
                log.debug("ngit: could not decode repo coordinate %s", coordinate[:24])
        owner = as_hex(str(data.get("selected_maintainer") or ""))
        identifier = str(data.get("identifier") or "").strip()
        address = f"30617:{owner}:{identifier}" if owner and identifier else ""
        return RepoRef(address=address, relays=tuple(h for h in hosts if h),
                       maintainers=maintainers)

    def issues(self) -> list[Issue]:
        data = self._run(self.repo, ["issue", "list"])
        out: list[Issue] = []
        for item in _as_list(data):
            if isinstance(item, dict) and item.get("id"):
                out.append(issue_from_json(item))
        return out

    def detail(self, ref: Issue) -> Issue:
        data = self._run(self.repo, ["issue", "view", ref.id, "--comments"])
        if not isinstance(data, dict):
            raise NgitError(f"ngit issue view {ref.id} returned no issue")
        return issue_detail_from_json(data, ref)


class RelayPrs:
    """PR events for one repository address, read from relays.

    Two reads, because NIP-34 spells a status twice over. Kinds 1618/1619/1631/1632 are
    fetched under the repository's `#a` filter -- a proposal with no `a` cannot be
    attributed to a repository, so attributing one would mean reading every ngit repo's
    PRs. Kinds 1631/1632 alone are also fetched by `#e` over the root ids the caller already
    knows (PRs and issues alike), because `ngit pr close` publishes a status with
    `e`/`alt`/`p` and no `a`: the `#a` read can never return it, and the relay's `e` index
    can. Attribution of a status is by id already (`merge_from_event`/`closed_from_event`
    resolve the root the caller asks about), so the wider read cannot act on a root the
    board does not link.

    The trust rule is per kind, and it is a second split on top of that. Proposals and
    revisions are read from everyone -- a stranger's PR must be seen so it can be *held*,
    not silently dropped -- while a merge status is read only from the repository's
    maintainers, and is checked again when parsed. An empty maintainer set accepts no
    status at all.
    """

    def __init__(self, relays: Sequence[str], address: str, *,
                 fetcher: Callable[..., list[dict[str, Any]]] = fetch_many_blocking,
                 status_fetcher: Callable[..., list[Any]] = fetch_tagged_blocking,
                 secret: str | None = None, maintainers: Sequence[str] | None = None,
                 now: Callable[[], float] = time.time):
        self.relays = tuple(str(url) for url in relays if url)
        self.address = address
        self._fetch = fetcher
        self._fetch_statuses = status_fetcher
        self.secret = secret
        #: `None` is "no allowlist at this layer": a bare reader parses every status and the
        #: pass's own check is the gate. A sequence -- including an empty one -- is an
        #: explicit allowlist, and an empty one accepts no merge at all.
        self.maintainers = (None if maintainers is None else
                            tuple(as_hex(who) for who in maintainers
                                  if str(who or "").strip()))
        self._now = now

    def events(self, since: int) -> PrFeed:
        """Every PR, revision, applied and closed-status event newer than `since`."""
        return self._feed(since, kinds=(KIND_PR, KIND_PR_REVISION, KIND_APPLIED, KIND_CLOSED))

    def _feed(self, since: int, *, kinds: Sequence[int]) -> PrFeed:
        if not self.relays:
            raise NgitError("ngit.relays (or relays.read) is empty: nowhere to read PR events")
        if not self.address:
            raise NgitError("this checkout has no NIP-34 address: no PRs to read")
        wanted = {int(kind) for kind in kinds}
        raw: list[Any] = []
        if self.maintainers is None:
            # No allowlist at this layer: one read under the repository's address, every
            # kind asked for. The pass's own check is the gate, and a bare reader (a test,
            # a probe) parses what the relay answers.
            raw = self._fetch(relays=self.relays, kinds=list(kinds), a_tag=self.address,
                              since=int(since), limit=500, secret=self.secret) or []
            return self._fold(raw, wanted=wanted)
        # Proposals and revisions are read from everyone: a stranger's PR is read so it can
        # be held, not silently dropped.
        public = [kind for kind in kinds if int(kind) in (KIND_PR, KIND_PR_REVISION)]
        if public:
            raw += self._fetch(relays=self.relays, kinds=public, a_tag=self.address,
                               since=int(since), limit=500, secret=self.secret) or []
        # A merge status is a maintainer's act: narrowed at the relay, and checked again in
        # `_fold`. An empty allowlist reads no merge status at all.
        if KIND_APPLIED in wanted and self.maintainers:
            raw += self._fetch(relays=self.relays, kinds=[KIND_APPLIED],
                               authors=self.maintainers, a_tag=self.address,
                               since=int(since), limit=500, secret=self.secret) or []
        # A close may come from a maintainer or from the PR's own author, and the author is
        # only known per PR. It is read broadly and decided per PR by the fold and `Sync`.
        if KIND_CLOSED in wanted:
            raw += self._fetch(relays=self.relays, kinds=[KIND_CLOSED],
                               a_tag=self.address, since=int(since), limit=500,
                               secret=self.secret) or []
        return self._fold(raw, wanted=wanted)

    def statuses(self, pr_ids: Sequence[str]) -> PrFeed:
        """Kinds 1631/1632 that name these PRs by `e`, whether or not they carry an `a`.

        Unbounded by the cursor on purpose: a status that landed behind it is exactly the
        one a `#a` read has stopped looking for, and a PR's status set is small enough to
        re-read while the link is still open. The caller passes the ids it links, and the
        fold drops a status for any other root, so nothing here can act on an unknown PR.
        """
        ids = [pr for pr in (event_hex(str(item)) for item in pr_ids) if pr]
        if not ids:
            return PrFeed()
        if not self.relays:
            raise NgitError("ngit.relays (or relays.read) is empty: "
                            "nowhere to read a PR status")
        # One request per chunk of roots. `limit` is events, not roots: a single filter over
        # fifty links lets a relay answer with the read-ahead's worth of the first roots'
        # statuses and stop, and the root whose close was never seen is the one behind them.
        feed = PrFeed()
        for start in range(0, len(ids), STATUS_CHUNK):
            raw = self._fetch_statuses(relays=self.relays, kinds=[KIND_APPLIED, KIND_CLOSED],
                                       tag="e", values=ids[start:start + STATUS_CHUNK],
                                       limit=STATUS_READ_AHEAD, secret=self.secret)
            # `fetch_tagged` names the relay that answered each event; a reader that just
            # returns events is fine too, since a status is attributed by its own root id.
            events = [item[1] if isinstance(item, tuple) else item for item in raw or ()]
            feed = merge_feeds(feed, self._fold(events, wanted={KIND_APPLIED, KIND_CLOSED}))
        return feed

    def sweep(self, since: int) -> PrFeed:
        """The applied/closed statuses newer than `since`: what the trailing sweep reads.

        Proposals and revisions are deliberately not asked for. The sweep exists to heal a
        link whose status event landed behind the cursor, and a proposal it re-read would be a
        second chance to announce a PR the channel may never have heard about -- a second card
        and a second message for something that is old news or was never news at all.
        """
        return self._feed(since, kinds=(KIND_APPLIED, KIND_CLOSED))

    def _fold(self, raw: Sequence[Any], *, wanted: set[int] | None = None) -> PrFeed:
        """One relay answer, split into proposals, revisions, merges and closes."""
        now = float(self._now())
        prs: dict[str, PullRequest] = {}
        merges: dict[str, Merge] = {}
        revisions: dict[str, Revision] = {}
        closed: dict[str, Closed] = {}
        seen_ids: set[str] = set()
        for event in raw:
            if not isinstance(event, dict) or not event.get("id"):
                continue
            event_id = str(event.get("id") or "")
            if event_id in seen_ids:
                continue
            seen_ids.add(event_id)
            if is_future(int(event.get("created_at") or 0), now):
                log.warning("ngit: ignored a future-dated event %s…", event_id[:12])
                continue
            kind = int(event.get("kind") or 0)
            if wanted is not None and kind not in wanted:
                # A relay may answer with more than it was asked for. The sweep's promise is
                # that it reads status kinds only, so the filter is here as well as in the
                # request: a proposal arriving anyway must not become a second announcement.
                continue
            if kind in (KIND_PR, KIND_PR_REVISION):
                # A `c` tag with an `E` that names another event is an update, whatever
                # kind the client published it as: NIP-34 spells it 1619, and a
                # republished proposal can carry the same tags on a 1618. Only a 1618
                # with no root reference is a new PR.
                revision = revision_from_event(event)
                if revision is not None and revision.pr_id != str(event.get("id") or ""):
                    seen = revisions.get(revision.pr_id)
                    if seen is None or revision.created_at >= seen.created_at:
                        revisions[revision.pr_id] = revision
                    continue
                if kind == KIND_PR_REVISION:
                    # A 1619 that names no root cannot be attached to a PR; guessing at
                    # one would move a review to the wrong record.
                    continue
                pr = pull_request_from_event(event)
                # A re-publish can repeat a subject; the id is the PR.
                prs[pr.id] = pr
            elif kind == KIND_APPLIED:
                merge = merge_from_event(event, self.maintainers)
                if merge is not None:
                    merges[merge.pr_id] = merge
            elif kind == KIND_CLOSED:
                stopped = closed_from_event(event)
                if stopped is not None:
                    seen = closed.get(stopped.pr_id)
                    if seen is None or stopped.created_at >= seen.created_at:
                        closed[stopped.pr_id] = stopped
        return PrFeed(prs=list(prs.values()), merges=list(merges.values()),
                      revisions=list(revisions.values()), closed=list(closed.values()))


#: How many events one tagged read asks a relay for. A verdict is the newest comment that
#: states one; fifty comments back is deep enough for a review thread that had a discussion
#: after the verdict, and shallow enough that a relay is not asked for a PR's whole history.
READ_AHEAD = 50


#: What `Sync._apply_verdict` did, in the terms its callers report: an approval finished the
#: card, a changes request returned it, or (`""`) nothing was written. The card's own status
#: is the state -- this is only what the report says the card became.
APPLIED_APPROVED = "approved"
APPLIED_CHANGES = "changes"


@dataclass(frozen=True)
class PrRead:
    """What the relays said about one PR: its newest verdict and the labels it carries.

    `readings` is one entry per relay that held a verdict comment: the pass uses it to say
    which relay it read and where the relays disagreed. Two relays can hold different newest
    verdicts (one of them missed an event); the newest wins, and the others are named rather
    than silently dropped.

    `history` is every verdict the PR root carries, newest first -- what a re-review's brief
    is built from, and the read the pass records so a later one does not have to ask again.
    """

    verdict: Optional[Verdict] = None
    labels: tuple[Label, ...] = ()
    readings: tuple[tuple[str, str, int], ...] = ()
    history: tuple[Verdict, ...] = ()

    @property
    def relay(self) -> str:
        """The relay the newest verdict came from, or "" when the PR has no verdict."""
        return self.verdict.relay if self.verdict is not None else ""

    def disagreement(self) -> str:
        """The relays that saw a different verdict from the one that won."""
        if len(self.readings) < 2 or len({label for _, label, _ in self.readings}) < 2:
            return ""
        return "; ".join(f"{relay} saw {label or 'an unreadable verdict'}"
                         for relay, label, _ in self.readings)


@dataclass(frozen=True)
class ReadState:
    """One pass's relay read: what each PR carries, and what went wrong reading it."""

    prs: dict[str, PrRead] = field(default_factory=dict)
    relays: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


#: `state(pr_ids) -> ReadState`.
StateSource = Callable[[Sequence[str]], ReadState]


def _tag_value(event: Mapping[str, Any], letter: str) -> str:
    """The first value of one tag letter on an event, or ""."""
    for tag in event.get("tags") or ():
        if isinstance(tag, (list, tuple)) and len(tag) >= 2 and str(tag[0]) == letter:
            return str(tag[1])
    return ""


class RelayLabels:
    """Read a PR root's verdict and its live labels straight from the relays.

    One REQ per relay per kind, each carrying one filter per PR: the relay that answered is
    part of the answer. That is what lets the pass say which relay's verdict it read, and
    what makes two relays holding different newest verdicts a report line instead of an
    invisible flicker.

    Comments are matched by their NIP-22 root (`E` = the PR), which is what "the verdict on
    the PR root" means; a reply inside the thread carries the same root and counts too, in
    the order it was published.

    Labels are read by `e` (the PR) **alone**, because `#e` and `#a` in one filter are a
    conjunction: a label event that names the PR and carries no repository `a` at all --
    the shape `ngit pr label` writes -- would never come back, and a label the pass cannot
    read is one it cannot retract. The repository check is applied afterwards instead, with
    `issue_labels`' tolerance: this repository's `a` when the event carries one at all. So
    another repository's label on the same event id is still not mistaken for this one's,
    and every shape that states this PR's review state reaches `reconcile_labels`.
    """

    def __init__(self, relays: Sequence[str], address: str = "", *,
                 fetcher: Callable[..., list[tuple[str, dict[str, Any]]]] = fetch_tagged_blocking,
                 secret: str | None = None, reviewers: Sequence[str] = ()):
        self.relays = tuple(str(url) for url in relays if str(url or "").strip())
        self.address = str(address or "")
        self._fetch = fetcher
        self.secret = secret
        #: The only keys whose kind-1111 comment can state a verdict. Empty accepts none:
        #: the relay filter and the parser both apply it, so a forged `Verdict:` line
        #: neither changes a card nor publishes a label.
        self.reviewers = tuple(str(who) for who in reviewers if str(who or "").strip())

    def read(self, pr_ids: Sequence[str]) -> ReadState:
        ids = [str(pr) for pr in pr_ids if str(pr or "").strip()]
        if not ids:
            return ReadState()
        if not self.relays:
            return ReadState(errors=("ngit.relays (or relays.read) is empty: "
                                     "nowhere to read a verdict from",))
        try:
            comments = self._fetch(relays=self.relays, kinds=[KIND_COMMENT], tag="E",
                                   values=ids, limit=READ_AHEAD, secret=self.secret,
                                   authors=self.reviewers) if self.reviewers else []
            carried = self._fetch(relays=self.relays, kinds=[KIND_LABEL], tag="e",
                                  values=ids, limit=READ_AHEAD, secret=self.secret)
        except Exception as exc:  # noqa: BLE001 - a read that failed is a report line
            return ReadState(errors=(f"relay read failed: {type(exc).__name__}: {exc}"[:200],))

        roots: dict[str, list[dict[str, Any]]] = {pr: [] for pr in ids}
        for _relay, event in comments or ():
            root = _tag_value(event, "E")
            if root in roots:
                roots[root].append(event)
        labels: dict[str, list[Label]] = {pr: [] for pr in ids}
        seen: set[tuple[str, str]] = set()
        for _relay, event in carried or ():
            label = live_label(event)
            root = _tag_value(event, "e")
            if label is None or root not in labels:
                continue
            # The read is by `e` alone, so this is where the repository scopes it: an event
            # carrying another repository's `a` is not this PR's state, and one carrying no
            # `a` at all is -- the same tolerance `issue_labels` applies to the issue gate.
            addresses = _tags(event, "a")
            if self.address and addresses and self.address not in addresses:
                continue
            if (root, label.event_id) in seen:
                continue
            seen.add((root, label.event_id))
            labels[root].append(label)
        answered = tuple(dict.fromkeys(
            str(relay) for relay, _ in [*(comments or ()), *(carried or ())]))

        prs: dict[str, PrRead] = {}
        for pr in ids:
            readings = []
            for relay in self.relays:
                on_relay = [event for event in roots[pr]
                            if str(event.get("relay") or "") == relay]
                found = newest_verdict(on_relay, self.reviewers)
                if found is not None:
                    readings.append((relay, found.label, found.created_at))
            prs[pr] = PrRead(verdict=newest_verdict(roots[pr], self.reviewers),
                             labels=tuple(labels[pr]),
                             readings=tuple(readings),
                             history=verdict_history(roots[pr], self.reviewers))
        return ReadState(prs=prs, relays=answered)

    #: The pass calls the reader; `read` is the name a caller that has the object uses.
    __call__ = read

    def issue_labels(self, ids: Sequence[str]) -> dict[str, tuple[Label, ...]]:
        """Every label each issue carries, whichever NIP-32 namespace wrote it.

        `read` folds labels through `live_label`, which keeps only the `#t` namespace the
        review column displays. The issue gate asks a different question — does this issue
        carry a label called `ready`, and who published it — and the editor a maintainer
        uses is not necessarily the review writer, so no namespace is assumed. The target
        scopes it: an `e` tag naming *this* issue, plus this repository's `a` when the event
        carries one at all.

        The read is by `e` alone. NIP-01 filters are conjunctive, so `#e` + `#a` never
        serves a label event that carries no `a` -- the shape `ngit issue label` writes --
        and the tolerance above could never fire for a repository the bridge knows the
        address of. The repository scopes the *events*, after the relay has answered.
        """
        wanted = [str(root) for root in ids if str(root or "").strip()]
        if not wanted:
            return {}
        if not self.relays:
            raise NgitError("no relays configured: labels cannot be read")
        events = self._fetch(relays=self.relays, kinds=[KIND_LABEL], tag="e",
                             values=wanted, limit=READ_AHEAD, secret=self.secret)
        found: dict[str, list[Label]] = {root: [] for root in wanted}
        seen: set[tuple[str, str]] = set()
        for _relay, event in events or ():
            root = _tag_value(event, "e")
            if root not in found:
                continue
            addresses = _tags(event, "a")
            if self.address and addresses and self.address not in addresses:
                continue
            event_id = str(event.get("id") or "")
            for tag in event.get("tags") or ():
                if not isinstance(tag, (list, tuple)) or len(tag) < 2 or tag[0] != "l":
                    continue
                value = str(tag[1] or "").strip()
                if not value or (root, f"{event_id}:{value}") in seen:
                    continue
                seen.add((root, f"{event_id}:{value}"))
                found[root].append(Label(
                    value=value, event_id=event_id,
                    created_at=int(event.get("created_at") or 0),
                    relay=str(event.get("relay") or ""),
                    author=npub_of(str(event.get("pubkey") or ""))))
        return {root: tuple(labels) for root, labels in found.items()}

    def issue_own_labels(self, ids: Sequence[str]) -> dict[str, tuple[Label, ...]]:
        """The `t` labels carried on the issue event itself -- NIP-34's own shape.

        NIP-34 puts an issue's labels in `t` tags on the kind-1621 event, so a client that
        files the issue with a label (`ngit issue create --label ready`, GitWorkshop) leaves
        no kind-1985 event to read. The author of such a label is the issue's own pubkey,
        which is the answer the gate's "who said it" question needs.

        Read by the repository address (`#a`) and matched back to the ids asked for: the
        grasp relays refuse an ids-only filter (a bare `CLOSED:`), while every issue
        announcement carries the repository's `a` tag.
        """
        wanted = [str(root) for root in ids if str(root or "").strip()]
        if not wanted:
            return {}
        if not self.relays:
            raise NgitError("no relays configured: labels cannot be read")
        if not self.address:
            raise NgitError("no repository address: issue labels cannot be read")
        events = self._fetch(relays=self.relays, kinds=[KIND_ISSUE], tag="a",
                             values=[self.address], limit=READ_AHEAD, secret=self.secret)
        by_id: dict[str, dict[str, Any]] = {}
        for _relay, event in events or ():
            event_id = str(event.get("id") or "")
            if event_id in wanted:
                by_id.setdefault(event_id, event)
        found: dict[str, tuple[Label, ...]] = {}
        for root in wanted:
            event = by_id.get(root)
            if event is None:
                continue
            author = npub_of(str(event.get("pubkey") or ""))
            created_at = int(event.get("created_at") or 0)
            relay = str(event.get("relay") or "")
            labels: list[Label] = []
            seen: set[str] = set()
            for tag in event.get("tags") or ():
                if not isinstance(tag, (list, tuple)) or len(tag) < 2 or tag[0] != "t":
                    continue
                value = str(tag[1] or "").strip()
                if not value or value in seen:
                    continue
                seen.add(value)
                labels.append(Label(value=value, event_id=root, created_at=created_at,
                                    relay=relay, author=author))
            found[root] = tuple(labels)
        return found

    def comments(self, ids: Sequence[str]) -> tuple[dict[str, list[dict[str, Any]]],
                                                    tuple[str, ...]]:
        """Raw kind-1111 comments per root, and the relays that answered any of them.

        The read `ngit_thread.thread_reader` uses: a card holds the ids it is about, so the
        filter set is as small as the thread. `read` keeps only what a verdict needs, and a
        verdict does not need the `p` tags; a mention *is* those tags, so the mention pass
        reads by them instead (`comments_to`) -- the address is the handle, and it cannot
        fall outside a batch.
        """
        wanted = [str(root) for root in ids if str(root or "").strip()]
        if not wanted:
            return {}, ()
        if not self.relays:
            raise NgitError("no relays configured: comments cannot be read")
        events = self._fetch(relays=self.relays, kinds=[KIND_COMMENT], tag="E",
                             values=wanted, limit=READ_AHEAD, secret=self.secret)
        grouped: dict[str, list[dict[str, Any]]] = {}
        seen: set[str] = set()
        for _relay, event in events or ():
            event_id = str(event.get("id") or "")
            if not event_id or event_id in seen:
                continue
            seen.add(event_id)
            root = _tag_value(event, "E")
            if root in wanted:
                grouped.setdefault(root, []).append(event)
        answered = tuple(dict.fromkeys(str(relay) for relay, _ in events or ()))
        return grouped, answered

    def comments_to(self, keys: Sequence[str]) -> tuple[dict[str, list[dict[str, Any]]],
                                                        tuple[str, ...]]:
        """Raw kind-1111 comments that p-tag one of `keys`, grouped by thread root.

        The mention read is driven by the addressing and not by the link table: one filter
        per role key on `p` (NIP-27's spelling of an @npub), so the cost is the number of
        keys a person can address and not the number of roots the repository has. A read
        built from the linked roots had to be capped -- one filter per PR is a REQ no relay
        will answer -- and the cap took the oldest links, so a comment on a newer PR was
        never read at all.

        Each comment is filed under the root its `E` tag (or `e`) names; whether that root
        is a thread this installation links is the caller's question.
        """
        wanted = [str(key).strip() for key in keys if str(key or "").strip()]
        if not wanted:
            return {}, ()
        if not self.relays:
            raise NgitError("no relays configured: comments cannot be read")
        events = self._fetch(relays=self.relays, kinds=[KIND_COMMENT], tag="p",
                             values=wanted, limit=READ_AHEAD, secret=self.secret)
        grouped: dict[str, list[dict[str, Any]]] = {}
        seen: set[str] = set()
        for _relay, event in events or ():
            event_id = str(event.get("id") or "")
            if not event_id or event_id in seen:
                continue
            seen.add(event_id)
            root = _tag_value(event, "E") or _tag_value(event, "e")
            if root:
                grouped.setdefault(root, []).append(event)
        answered = tuple(dict.fromkeys(str(relay) for relay, _ in events or ()))
        return grouped, answered


# -- auditing the link table against the relays -------------------------------


#: What `audit` says about one open PR root. `linked` is a row the pass owns; `folded` is a
#: row that names the root its short-lived duplicate folded onto; `skipped` is any other row
#: that records a deliberate non-action; `unlinked` is the bug -- no row at all.
AUDIT_LINKED = "linked"
AUDIT_FOLDED = "folded"
AUDIT_SKIPPED = "skipped"
AUDIT_UNLINKED = "unlinked"


@dataclass
class AuditEntry:
    """One open PR root the relay carries, and what the link table says about it."""

    pr_id: str
    subject: str = ""
    author: str = ""
    branch: str = ""
    created_at: int = 0
    verdict: str = AUDIT_UNLINKED
    state: str = ""
    task_id: str = ""
    why: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"pr": self.pr_id, "subject": self.subject, "author": self.author,
                "branch": self.branch, "created_at": self.created_at,
                "verdict": self.verdict, "state": self.state, "task": self.task_id,
                "why": self.why}

    def line(self) -> str:
        mark = {AUDIT_LINKED: "linked  ", AUDIT_FOLDED: "folded  ",
                AUDIT_SKIPPED: "skipped ", AUDIT_UNLINKED: "UNLINKED"}[self.verdict]
        detail = self.why or self.state
        card = f"  {self.task_id}" if self.task_id else ""
        return (f"  {mark} {self.pr_id[:8]}{card}  {detail}"
                f" -- {self.subject or '(no subject)'}")[:200]


@dataclass
class AuditReport:
    """Every open PR root a repository's relays carry, and what the bridge did with it.

    The check the bridge did not have: a pass only looks at what the relay carried from its
    cursor, and a root it passed over used to leave nothing at all. This asks the relays for
    the repository's open roots and asks the store about each one, so a proposal the bridge
    cannot account for is a command's answer rather than an operator's hunch.
    """

    channel: str = ""
    repo: str = ""
    address: str = ""
    entries: list[AuditEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def count(self, verdict: str) -> int:
        return sum(1 for entry in self.entries if entry.verdict == verdict)

    @property
    def linked(self) -> int:
        return self.count(AUDIT_LINKED)

    @property
    def folded(self) -> int:
        return self.count(AUDIT_FOLDED)

    @property
    def skipped(self) -> int:
        return self.count(AUDIT_SKIPPED)

    @property
    def unlinked(self) -> int:
        return self.count(AUDIT_UNLINKED)

    def as_dict(self) -> dict[str, Any]:
        return {"channel": self.channel, "repo": self.repo, "repo_address": self.address,
                "open": len(self.entries), "linked": self.linked, "folded": self.folded,
                "skipped": self.skipped, "unlinked": self.unlinked,
                "prs": [entry.as_dict() for entry in self.entries],
                "errors": list(self.errors), "notes": list(self.notes)}

    def lines(self) -> list[str]:
        out = [f"channel: {self.channel}",
               f"repo:    {self.repo}" + (f" ({self.address})" if self.address else ""),
               f"open:    {len(self.entries)} PR root(s) on the relay:"
               f" {self.linked} linked, {self.folded} folded, {self.skipped} skipped,"
               f" {self.unlinked} unlinked"]
        out.extend(entry.line() for entry in self.entries)
        for error in self.errors:
            out.append(f"error:   {error}")
        for note in self.notes:
            out.append(f"note:    {note}")
        return out


def audit(store: Store, reader: Callable[[int], PrFeed], repo_key: str, *, since: int = 0,
          channel: str = "", repo: str = "", address: str = "") -> AuditReport:
    """List every open PR root the relays carry and say whether this bridge accounts for it.

    `reader` is the pass's own PR source (`RelayPrs.events`): the same `#a` read and the same
    maintainer allowlist for statuses, so the audit cannot disagree with a pass about which
    roots are open. `since` defaults to 0 -- the audit asks the relays for the repository,
    not for what arrived after a cursor the audit did not reach. A proposal with no `a` tag
    cannot be attributed to a repository by any reader, so neither the pass nor this audit
    can see it: that is a client bug, not a skip this bridge can record.

    A root is *open* when no applied (1631) or closed (1632) status names it and the
    bridge's own row does not record it as landed: a relay that has aged the status out must
    not make a finished PR look open again. What the link table says decides the mark:

    * `linked` -- a row the pass owns (pending, signalled, held, ...);
    * `folded` -- a `skipped: folded onto <root>` row: the same work as that root;
    * `skipped` -- any other `skipped:` row, with its own words as the reason;
    * `unlinked` -- no row at all, which is the state this command exists to make visible.

    Read-only: no card, notice, cursor or link row is written.
    """
    report = AuditReport(channel=channel, repo=repo or str(repo_key), address=address)
    feed = reader(since)
    applied = {merge.pr_id for merge in feed.merges}
    closed = {stopped.pr_id for stopped in feed.closed}
    links = {str(row.get("source_id") or ""): row
             for row in store.ngit_links(repo_key, KIND_PR)}
    # The roots a fold would answer to: the live link rows, then the poll's own proposals
    # oldest first, so an unlinked root can be explained by the root it repeats.
    known: dict[tuple[str, str], str] = {}
    for link in store.ngit_links(repo_key, KIND_PR):
        note = _detail(link)
        author, branch = str(note.get("author") or ""), str(note.get("branch") or "")
        if (author and branch and not is_skipped(link)
                and str(link.get("state") or "") not in ("merged", "closed")
                and not note.get("merge")):
            known.setdefault((author, branch), str(link.get("source_id") or ""))
    for pr in sorted(feed.prs, key=lambda p: (p.created_at, p.id)):
        if pr.branch and pr.commit:
            known.setdefault((pr.author, pr.branch), pr.id)
    for pr in sorted(feed.prs, key=lambda p: (p.created_at, p.id)):
        if pr.id in applied or pr.id in closed:
            continue
        entry = AuditEntry(pr_id=pr.id, subject=pr.subject, author=pr.author,
                           branch=pr.branch, created_at=pr.created_at)
        link = links.get(pr.id)
        if (link is not None and not is_skipped(link)
                and (str(link.get("state") or "") in ("merged", "closed")
                     or _detail(link).get("merge"))):
            # The bridge's own record says it landed, even where the relay no longer serves
            # the status that said so: not open, so not this audit's question.
            continue
        root = (_fold_root(known, pr.author, pr.branch, pr_id=pr.id)
                if pr.branch and pr.commit else None)
        if link is None:
            entry.verdict = AUDIT_UNLINKED
            entry.why = (f"no link row; folds onto {root[:8]}" if root
                         else "no link row")
        elif is_skipped(link):
            entry.state = str(link.get("state") or "")
            entry.task_id = str(link.get("task_id") or "")
            into = folded_into(link)
            if into:
                entry.verdict = AUDIT_FOLDED
                entry.why = f"folded onto {into[:8]}"
            else:
                entry.verdict = AUDIT_SKIPPED
                entry.why = entry.state
        else:
            entry.verdict = AUDIT_LINKED
            entry.state = str(link.get("state") or "")
            entry.task_id = str(link.get("task_id") or "")
            entry.why = entry.state
        report.entries.append(entry)
    if report.unlinked:
        report.notes.append(
            f"{report.unlinked} open PR root(s) have no row in ngit_links: the pass has not"
            " seen them, or it passed them over without recording why")
    if not report.entries:
        report.notes.append("no open PR root the relays answered")
    return report


# -- the daemon notifier ------------------------------------------------------
#
# Its two failures are the channel's half of "the notice is queued, not sent": one is worth
# an error, the other is a wait.


class NotifyError(RuntimeError):
    """The daemon was asked and refused, or could not be reached at all: a message that will
    not land until something is fixed."""


class NotifyBusy(NotifyError):
    """The daemon did not answer in time, which is what a running turn looks like from here.

    It is not a failure: the notice stays queued and the next poll tries again. Telling the
    two apart is what lets a busy gateway be a quiet delay instead of an error every ten
    minutes in the cron log.
    """


class DaemonNotifier:
    """Post a channel message through the running daemon: the reply path, no new transport.

    The daemon already holds the community and the channel keys; a one-shot CLI would have
    to derive both again. `send` is the same op a reply takes, so a bridge message is
    published as us, verified, and recorded in the store like any other.

    Two failures are told apart, because they mean different things to the caller. A daemon
    that does not answer in time is busy -- a turn holds it -- and the notice can wait. A
    daemon that is not there, or that says no, will say no again, and the operator has to
    hear about it.
    """

    def __init__(self, socket_path: str | Path, *, timeout: float = NOTIFY_TIMEOUT_S):
        self.socket_path = Path(socket_path)
        self.timeout = timeout

    def __call__(self, conversation: str, text: str, key: str = "") -> None:
        from .server import request

        frame: dict[str, Any] = {"op": "send", "to": conversation, "text": text}
        if key:
            # The correlation id is the idempotency key: the daemon answers a repeated one
            # with the message it already published, so a retry after a lost acknowledgement
            # cannot post the notice twice.
            frame["id"] = key

        def call() -> dict[str, Any]:
            return asyncio.run(request(self.socket_path, frame, timeout=self.timeout))

        try:
            reply = _in_thread_if_running(call)
        except TimeoutError as exc:
            raise NotifyBusy(
                f"the daemon did not answer within {self.timeout:g}s") from exc
        except ConnectionError as exc:
            # The daemon took the request and closed without answering: it restarted, or the
            # handler died. The message may or may not have gone out -- the key settles
            # that on the retry.
            raise NotifyBusy(f"the daemon closed the connection ({exc})") from exc
        except (OSError, ValueError) as exc:
            raise NotifyError(f"the daemon did not answer ({exc})") from exc
        if reply.get("type") == "error" or not reply.get("ok"):
            raise NotifyError(str(reply.get("error") or "the send was refused")[:200])


def _in_thread_if_running(call: Callable[[], Any]) -> Any:
    """Run a blocking asyncio call even when the caller already holds a loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return call()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(call).result()


# -- resolving a channel to its repo and board --------------------------------


def _split_conversation(value: str) -> tuple[str, str]:
    """`concord:<community>:<channel>` -> (community, channel); anything else -> ("", value)."""
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) == 3 and parts[0].lower() == "concord":
        return parts[1].strip().lower(), parts[2].strip().lower()
    return "", text


def looks_hex(value: str) -> bool:
    """A 64-character hex id, which is how a Concord channel or community is spelled."""
    return len(value) == 64 and set(value.lower()) <= _HEX


def resolve_target(cfg: dict[str, Any], *, channel: str, repo: str | None = None,
                   board: str | None = None) -> Target:
    """The repo and board a channel's work belongs to, from the one configured mapping.

    `--repo` and `--board` override what the mapping says, never replace it: a channel with
    no `concord.projects` entry is a configuration error, because a bridge that guessed a
    checkout would file work in the wrong tree.
    """
    conversation = str(channel or "").strip()
    if not conversation:
        raise NgitError("--channel is required: the Concord conversation this repo belongs to")
    mapping = ProjectMap.from_config(cfg.get("concord") or {})
    community, channel_ref = _split_conversation(conversation)
    project = mapping.resolve(community_id=community,
                              channel_id=channel_ref if looks_hex(channel_ref) else "",
                              channel_name="" if looks_hex(channel_ref) else channel_ref)
    if project is None and not community and looks_hex(channel_ref):
        # A scheduled pass names a channel by its id alone -- the systemd timer instance
        # is the id -- and was never told a community, so an entry that declares one still
        # has to resolve. A conversation that names a community keeps its scoping.
        project = mapping.resolve_id(channel_ref)
    if project is None:
        # An entry may also be keyed by the whole conversation, which is the one string a
        # crontab pass has: `channel: concord:<community>:<channel>`.
        project = mapping.resolve(community_id=community, channel_name=conversation)
    if project is None:
        known = ", ".join(sorted(p.channel for p in mapping.all())) or "none"
        raise NgitError(f"no concord.projects entry maps {conversation} to a checkout "
                        f"(mapped channels: {known}); see `hng projects`")
    path = Path(repo).expanduser() if repo else project.path
    if not path.is_dir():
        raise NgitError(f"checkout {path} does not exist")
    slug = str(board or project.board or "").strip()
    if not slug:
        raise NgitError(f"channel {project.channel!r} declares no board: set `board:` on its"
                        " concord.projects entry or pass --board")
    address = conversation
    if community and channel_ref:
        address = f"concord:{community}:{channel_ref}"
    elif looks_hex(channel_ref):
        # A timer pass was told the channel id and nothing else, so the entry's own scope is
        # the only place the community can come from. A notice is addressed by the whole
        # conversation (`concord:<community>:<channel>`), so the id alone is not enough:
        # refuse at the preflight rather than fail every notice at delivery.
        if not project.community:
            raise NgitError(
                f"channel {channel_ref} has no community in its concord.projects entry, so a "
                "pass named by the id alone cannot address the channel; add `community:` to "
                f"the entry or pass --channel concord:<community-id>:{channel_ref}")
        address = (f"concord:{project.community.strip().lower()}:"
                   f"{project.channel.strip().lower()}")
    return Target(conversation=address, repo=path, board=slug, project=project.project,
                  name=project.name)


def resolve_repository(cfg: dict[str, Any], *, name: str) -> Target:
    """A checkout watched without a channel, from `ngit.repositories`.

    The dependency bot's repositories have no Concord channel, so there is no conversation
    to announce into and no `concord.projects` entry to resolve: the entry names the
    checkout and the board. The pass still links their PRs, applies their verdicts, closes
    their cards on a merge and answers a comment that names a role -- the board is the one
    destination, and `Target.conversation` is empty because nothing is announced.

    The name is the entry's `name`, and a `repo:<name>` token (what a wake passes) is
    accepted unchanged so the watcher and the command line spell one thing.
    """
    settings = BridgeConfig.from_config(cfg.get("ngit"))
    wanted = str(name or "").strip()
    if wanted.startswith(REPO_TOKEN_PREFIX):
        wanted = wanted[len(REPO_TOKEN_PREFIX):]
    if not wanted:
        raise NgitError("--repository is required: the name of an ngit.repositories entry")
    entry = next((item for item in settings.repositories if item.name == wanted), None)
    if entry is None:
        known = ", ".join(item.name for item in settings.repositories) or "none"
        raise NgitError(f"no ngit.repositories entry is named {wanted!r} "
                        f"(configured: {known}); see `hng projects`")
    path = entry.path.expanduser()
    if not path.is_dir():
        raise NgitError(f"checkout {path} does not exist")
    return Target(conversation="", repo=path, board=entry.board, issues=entry.issues,
                  prs=entry.prs, reviews=entry.reviews, name=entry.name)


def board_path(slug: str, *, home: str | Path | None = None) -> Path:
    return board_dir(hermes_home(home), slug) / "kanban.db"


def default_branch(repo: Path) -> str:
    """The branch this checkout's PRs target, from git rather than from the event.

    NIP-34's kind 1618 names the *source* branch (`branch-name`) and has no target tag, so
    the target is the repository's default -- what `ngit pr merge` falls back to. `origin/HEAD`
    answers it for a clone; a checkout that has no remote HEAD answers with the branch it has
    out. Empty when neither answers, and the review task then says so instead of guessing.
    """
    for args in (["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                 ["symbolic-ref", "--short", "HEAD"]):
        try:
            done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                                  text=True, timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            return ""
        name = (done.stdout or "").strip()
        if done.returncode == 0 and name:
            return name[len("origin/"):] if name.startswith("origin/") else name
    return ""


# -- answering a held issue ----------------------------------------------------


def answer(store: Store, control: ControlConfig, *, ref: str, yes: bool, by: str,
           reason: str = "", home: str | Path | None = None,
           now: Callable[[], float] = time.time) -> dict[str, Any]:
    """Promote (yes) or decline (no) a held issue's or PR's task, recording who decided.

    The answer is a person's, so it must come from a trusted npub: a stranger who filed the
    issue or opened the PR must not also be able to authorise it. The decision is written as
    a task comment first and the link state second, so an audit line exists even if the later
    write fails.
    """
    who = as_hex(by)
    if not who:
        raise NgitError(f"--by {by!r} is not an npub or hex key")
    if not control.is_trusted(who, TRUSTED_PLANE):
        raise NgitError(f"{npub_of(who)} is not a trusted npub: only a trusted author can "
                        "answer this question")

    link = _link_for(store, ref)
    task_id = str(link.get("task_id") or "")
    slug = str(link.get("board") or "")
    if not task_id or not slug:
        raise NgitError(f"the link for {ref} records no task on a board")
    detail = _detail(link)
    issue_nevent = str(detail.get("nevent") or ref)

    try:
        board = Board(board_path(slug, home=home))
    except BoardError as exc:
        raise NgitError(str(exc)) from exc
    try:
        task = board.task(task_id)
        if task is None:
            raise NgitError(f"task {task_id} is no longer on board {slug}")
        if task["status"] != "blocked":
            return {"task": task_id, "status": task["status"], "changed": False,
                    "issue": issue_nevent, "by": npub_of(who),
                    "note": "the task is not blocked; nothing to answer"}

        stamp = dt.datetime.fromtimestamp(int(now()), dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        kind = int(link.get("kind") or 0)
        noun = "PR" if kind == KIND_PR else "issue"
        try:
            if yes:
                promoted = board.release(
                    task_id, author="ngit",
                    comment=f"Authorised by {npub_of(who)} at {stamp}: {noun} {issue_nevent}"
                            " -> ready")
                if not promoted:
                    raise NgitError(f"task {task_id} changed state while answering; "
                                    "nothing was recorded, try again")
                if kind == KIND_PR:
                    store.ngit_link_save(
                        link["repo"], kind, link["source_id"], state="signalled",
                        detail={**_detail(link), "authorised": True})
                else:
                    store.ngit_link_state(link["repo"], kind, link["source_id"],
                                          "authorised")
                return {"task": task_id, "status": "ready", "changed": True,
                        "issue": issue_nevent, "by": npub_of(who)}
            board.comment(task_id, "ngit",
                          f"Declined by {npub_of(who)} at {stamp}: "
                          f"{reason.strip() or 'no reason given'}; the task stays blocked.")
            store.ngit_link_state(link["repo"], kind, link["source_id"], "declined")
            return {"task": task_id, "status": "blocked", "changed": True,
                    "issue": issue_nevent, "by": npub_of(who), "reason": reason.strip()}
        except BoardError as exc:
            raise NgitError(f"could not record the answer on {task_id}: {exc}") from exc
    finally:
        board.close()


def _link_for(store: Store, ref: str) -> dict[str, Any]:
    text = str(ref or "").strip()
    if not text:
        raise NgitError("no task or issue given")
    if text.startswith("t_"):
        link = store.ngit_link_for_task(text)
    else:
        link = store.ngit_link_for_source(KIND_ISSUE, event_hex(text))
        if link is None:
            link = store.ngit_link_for_source(KIND_PR, event_hex(text))
    if link is None or int(link.get("kind") or 0) not in (KIND_ISSUE, KIND_PR):
        raise NgitError(f"no ngit issue or PR is linked to {text!r}")
    return link
