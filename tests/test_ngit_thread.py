"""The issue<->PR join as comments: what each says, and how a second run stays quiet.

A link is two NIP-22 comments and a resolution is a third, and the whole design rests on one
property a unit test can prove without a relay: the writer reads the thread first. So every case
here is a thread the writer is handed -- empty, already stating the link, or unreadable -- and what
it publishes on the way out. The marker lines are asserted literally, because they are what makes
the second run quiet: a body whose `PR:` line drifts publishes a duplicate on every retry.

The last block drives the command the open and merge routes actually run, against a store and a
fake relay, so the issue is the one `ngit_links` holds and the injection points are the real ones.
"""

from __future__ import annotations

import nostr_sdk as sdk
import pytest

from hermes_nostr_gateway import crypto, ngit, ngit_fold, ngit_thread, pr_status
from hermes_nostr_gateway.store import Store

RELAYS = ("wss://relay.example", "wss://other.example")
OWNER = "c" * 64
AUTHOR = "d" * 64
ADDRESS = f"30617:{OWNER}:example-repo"
PR_ID = "a" * 64
ISSUE_ID = "1" * 64
COMMIT = "b" * 40
CARD = "t_abcd1234"
SECRET = sdk.Keys.generate().secret_key().to_hex()
NOW = 1_800_000_100
PR_SUBJECT = "Link an issue to the proposal that answers it"
ISSUE_SUBJECT = "Issue-PR linking and autoclose"


def nevent(event_id: str = PR_ID, kind: int = ngit_fold.KIND_PR) -> str:
    return ngit_fold.nevent_of({"id": event_id, "pubkey": AUTHOR, "kind": kind})


def comment_on(root: str, body: str, *, event_id: str = "f" * 64) -> dict:
    """One relay event: a NIP-22 comment on that root."""
    return {"id": event_id, "kind": ngit_thread.KIND_COMMENT, "pubkey": AUTHOR,
            "created_at": 1_800_000_000, "content": body, "tags": [["E", root]]}


def reader_of(**threads: dict) -> object:
    """A reader answering these roots only, the shape `RelayLabels.comments` returns."""
    def read(ids):
        return {root: [dict(event) for event in events]
                for root, events in threads.items() if root in ids}
    return read


def capturing(out: list) -> object:
    """A publisher that keeps the event and reports every relay as delivered."""
    def fake(event, relays, secret=None):
        out.append(event)
        return {relay: (True, None) for relay in relays}
    return fake


def link(**overrides) -> tuple[ngit_thread.Link, list]:
    """Publish a link against a fake relay: the `Link` to assert on, and the events sent."""
    published: list = []
    kwargs = dict(
        pr_id=PR_ID, issue_id=ISSUE_ID, address=ADDRESS, relays=RELAYS, secret=SECRET,
        pr_nevent=nevent(), pr_subject=PR_SUBJECT,
        issue_nevent=nevent(ISSUE_ID, ngit_fold.KIND_ISSUE), issue_subject=ISSUE_SUBJECT,
        pr_author=AUTHOR, issue_author=AUTHOR,
    )
    kwargs.update(overrides)
    kwargs.setdefault("reader", reader_of())
    kwargs.setdefault("publish", capturing(published))
    return ngit_thread.publish_link(**kwargs), published


# -- the comment's shape ------------------------------------------------------

def test_a_comment_is_nip22_and_carries_the_root_and_its_kind():
    event = ngit_thread.comment_event(root_id=ISSUE_ID, root_kind=ngit_fold.KIND_ISSUE,
                                      body="hello", root_author=AUTHOR)

    assert event["kind"] == ngit_thread.KIND_COMMENT == 1111
    assert ["E", ISSUE_ID] in event["tags"] and ["K", "1621"] in event["tags"]
    assert ["e", ISSUE_ID] in event["tags"] and ["k", "1621"] in event["tags"]
    assert ["P", AUTHOR] in event["tags"] and ["p", AUTHOR] in event["tags"]
    # No `a`: a NIP-22 comment carries none, and a reader filtering on the repository address
    # would never see one that tried.
    assert not [tag for tag in event["tags"] if tag[0] == "a"]


def test_a_comment_with_no_known_author_names_none():
    event = ngit_thread.comment_event(root_id=PR_ID, root_kind=ngit_fold.KIND_PR, body="hello")

    assert not [tag for tag in event["tags"] if tag[0] in ("P", "p")]


def test_the_issue_thread_names_the_proposal_by_id_reference_and_subject():
    body = ngit_thread.issue_body(pr_id=PR_ID, pr_nevent=nevent(), pr_subject=PR_SUBJECT)

    assert PR_ID[:8] in body
    assert f"nostr:{nevent()}" in body
    assert PR_SUBJECT in body
    assert f"\n{ngit_thread.MARK_PR} {PR_ID}\n" in f"\n{body}\n"


def test_the_proposal_thread_names_the_issue():
    body = ngit_thread.pr_body(issue_id=ISSUE_ID,
                               issue_nevent=nevent(ISSUE_ID, ngit_fold.KIND_ISSUE),
                               issue_subject=ISSUE_SUBJECT)

    assert ISSUE_ID[:8] in body and ISSUE_SUBJECT in body
    assert f"\n{ngit_thread.MARK_ISSUE} {ISSUE_ID}\n" in f"\n{body}\n"


def test_the_resolution_names_the_commit_and_the_proposal():
    body = ngit_thread.resolution_body(commit=COMMIT, pr_id=PR_ID, pr_nevent=nevent(),
                                       pr_subject=PR_SUBJECT)

    assert COMMIT[:12] in body and PR_ID[:8] in body
    assert f"nostr:{nevent()}" in body
    assert f"\n{ngit_thread.MARK_RESOLVED} {COMMIT}\n" in f"\n{body}\n"


def test_a_resolution_with_no_proposal_still_names_the_commit():
    """`hng ngit resolved <issue> --commit <sha>` is a legal call: no PR, and the fact stands."""
    body = ngit_thread.resolution_body(commit=COMMIT)

    assert COMMIT[:12] in body
    assert "PR" not in body
    assert body.rstrip().endswith(f"{ngit_thread.MARK_RESOLVED} {COMMIT}")


def test_no_comment_reads_as_a_verdict():
    """A verdict is read from the first lines of a comment; these must never look like one."""
    from hermes_nostr_gateway.ngit_labels import _verdict_in, verdict_in

    for body in (ngit_thread.issue_body(pr_id=PR_ID, pr_subject=PR_SUBJECT),
                 ngit_thread.pr_body(issue_id=ISSUE_ID, issue_subject=ISSUE_SUBJECT),
                 ngit_thread.resolution_body(commit=COMMIT, pr_id=PR_ID, pr_subject=PR_SUBJECT)):
        assert verdict_in(body) is None
        assert _verdict_in(body) is None


# -- the marker ---------------------------------------------------------------

def test_the_marker_is_matched_on_its_own_line():
    thread = [comment_on(ISSUE_ID, f"Work in progress.\n{ngit_thread.MARK_PR} {PR_ID}\n")]

    assert ngit_thread.carrying(thread, ngit_thread.MARK_PR, PR_ID) == "f" * 64


def test_a_comment_that_merely_discusses_the_id_is_not_the_statement():
    thread = [comment_on(ISSUE_ID, f"see PR {PR_ID} for the approach")]

    assert ngit_thread.carrying(thread, ngit_thread.MARK_PR, PR_ID) == ""


def test_another_proposal_is_not_this_one():
    other = "9" * 64
    thread = [comment_on(ISSUE_ID, f"{ngit_thread.MARK_PR} {other}\n")]

    assert ngit_thread.carrying(thread, ngit_thread.MARK_PR, PR_ID) == ""


def test_a_short_id_is_refused_because_it_names_nothing_a_reader_can_open():
    with pytest.raises(ngit.NgitError, match="64-character"):
        ngit_thread.publish_link(pr_id=PR_ID[:8], issue_id=ISSUE_ID, address=ADDRESS,
                                 relays=RELAYS, secret=SECRET, reader=reader_of())


def test_a_short_commit_is_refused_on_a_resolution_too():
    with pytest.raises(ngit.NgitError, match="40-character"):
        ngit_thread.publish_resolution(issue_id=ISSUE_ID, commit=COMMIT[:8], address=ADDRESS,
                                       relays=RELAYS, secret=SECRET, reader=reader_of())


# -- what the link publishes --------------------------------------------------

def test_a_link_publishes_both_halves_when_neither_exists():
    linked, published = link()

    assert linked.ok
    assert len(published) == 2
    issue_comment, pr_comment = published
    assert issue_comment["kind"] == ngit_thread.KIND_COMMENT
    assert ["E", ISSUE_ID] in issue_comment["tags"]
    assert f"{ngit_thread.MARK_PR} {PR_ID}" in issue_comment["content"]
    assert ["E", PR_ID] in pr_comment["tags"]
    assert f"{ngit_thread.MARK_ISSUE} {ISSUE_ID}" in pr_comment["content"]
    # One key signs both, and a reader can verify what was sent.
    assert crypto.verify_event(issue_comment) and crypto.verify_event(pr_comment)
    assert "2/2 relays" in linked.issue.line() and "2/2 relays" in linked.pr.line()


def test_a_half_already_on_the_thread_is_adopted_and_the_other_half_publishes():
    existing = "7" * 64
    thread = [comment_on(ISSUE_ID, f"{ngit_thread.MARK_PR} {PR_ID}\n", event_id=existing)]

    linked, published = link(reader=reader_of(**{ISSUE_ID: thread}))

    assert linked.ok
    assert linked.issue.existing and linked.issue.event_id == existing
    assert existing in linked.issue.line()
    assert [event["tags"] for event in published] == [[["E", PR_ID], ["K", "1618"],
                                                       ["P", AUTHOR], ["e", PR_ID],
                                                       ["k", "1618"], ["p", AUTHOR]]]


def test_two_runs_publish_once():
    """The second run reads back the first run's comments and stops."""
    published: list = []
    threads: dict = {}

    def read(ids):
        return {root: [event for event in threads.get(root, []) if root in ids] for root in ids}

    def fake(event, relays, secret=None):
        published.append(event)
        threads.setdefault(ngit_fold.event_hex(str(event["tags"][0][1])), []).append(event)
        return {relay: (True, None) for relay in relays}

    first, _ = link(reader=read, publish=fake)
    second, again = link(reader=read, publish=fake)

    assert first.ok and second.ok
    assert len(published) == 2 and again == []
    assert second.issue.existing and second.pr.existing


def test_a_thread_that_cannot_be_read_publishes_nothing():
    """No guessing: a publish without the read is how a retry adds a second copy."""
    def broken(ids):
        raise RuntimeError("relay refused the REQ")

    with pytest.raises(ngit.NgitError, match="could not be read"):
        link(reader=broken)


def test_a_publish_no_relay_took_is_not_ok():
    def refused(event, relays, secret=None):
        return {relay: (False, "auth-required") for relay in relays}

    linked, _ = link(publish=refused)

    assert not linked.ok
    assert "auth-required" in linked.issue.line()


# -- the resolution comment ---------------------------------------------------

def test_a_resolution_publishes_one_comment_on_the_issue():
    published: list = []

    said = ngit_thread.publish_resolution(
        issue_id=ISSUE_ID, commit=COMMIT, address=ADDRESS, relays=RELAYS, secret=SECRET,
        pr_id=PR_ID, pr_nevent=nevent(), pr_subject=PR_SUBJECT, issue_author=AUTHOR,
        reader=reader_of(), publish=capturing(published))

    assert said.ok and not said.existing
    assert len(published) == 1
    event = published[0]
    assert ["E", ISSUE_ID] in event["tags"] and ["K", "1621"] in event["tags"]
    assert f"{ngit_thread.MARK_RESOLVED} {COMMIT}" in event["content"]
    assert crypto.verify_event(event)


def test_a_resolution_already_on_the_thread_publishes_nothing():
    thread = [comment_on(ISSUE_ID, f"Done.\n{ngit_thread.MARK_RESOLVED} {COMMIT}\n")]
    published: list = []

    said = ngit_thread.publish_resolution(
        issue_id=ISSUE_ID, commit=COMMIT, address=ADDRESS, relays=RELAYS, secret=SECRET,
        reader=reader_of(**{ISSUE_ID: thread}), publish=capturing(published))

    assert said.ok and said.existing and published == []


def test_a_resolution_of_a_different_commit_is_a_different_fact():
    thread = [comment_on(ISSUE_ID, f"{ngit_thread.MARK_RESOLVED} {'0' * 40}\n")]
    published: list = []

    said = ngit_thread.publish_resolution(
        issue_id=ISSUE_ID, commit=COMMIT, address=ADDRESS, relays=RELAYS, secret=SECRET,
        reader=reader_of(**{ISSUE_ID: thread}), publish=capturing(published))

    assert not said.existing and len(published) == 1


# -- the command the routes run -----------------------------------------------

def _linked(tmp_path, monkeypatch, *, threads: dict | None = None) -> tuple[object, list]:
    """A config, a store holding the card's issue link, and the events published."""
    key_file = tmp_path / "key.txt"
    key_file.write_text(SECRET + "\n", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(f"store: {tmp_path / 'gateway.db'}\nidentity:\n"
                      f"  secret_file: {key_file}\nngit:\n  assignee: default\n",
                      encoding="utf-8")
    store = Store(tmp_path / "gateway.db", identity="test")
    store.ngit_link_save(
        ADDRESS, ngit_fold.KIND_ISSUE, ISSUE_ID, board="example", state="ready", task_id=CARD,
        detail={"nevent": nevent(ISSUE_ID, ngit_fold.KIND_ISSUE), "subject": ISSUE_SUBJECT,
                "author": ngit_fold.npub_of(AUTHOR)})
    store.close()
    monkeypatch.setattr(ngit.Ngit, "repository", lambda self: ngit.RepoRef(
        address=ADDRESS, relays=RELAYS, maintainers=(pr_status.signer_pubkey(SECRET),)))
    monkeypatch.setattr(pr_status, "pr_detail", lambda repo, ref: {
        "id": nevent(), "author": ngit_fold.npub_of(AUTHOR), "subject": PR_SUBJECT,
        "status": "open"})
    monkeypatch.setattr(ngit_thread, "thread_reader",
                        lambda *args, **kwargs: reader_of(**(threads or {})))
    published: list = []
    monkeypatch.setattr(ngit_thread, "publish_events", capturing(published))
    return config, published


def test_the_hng_link_command_publishes_both_comments(tmp_path, monkeypatch, capsys):
    from hermes_nostr_gateway import cli

    config, published = _linked(tmp_path, monkeypatch)

    code = cli.main(["--config", str(config), "ngit", "link", "--pr", PR_ID, "--card", CARD,
                     "--repo", str(tmp_path), "--nsec-file", str(tmp_path / "key.txt")])

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"link-record {PR_ID[:8]} <-> {ISSUE_ID[:8]}" in out.out
    assert len(published) == 2
    assert ["E", ISSUE_ID] in published[0]["tags"]      # the issue's thread first
    assert ["E", PR_ID] in published[1]["tags"]
    # The subject and the reference come from `ngit pr view`, and the author's `P` from the link.
    assert PR_SUBJECT in published[0]["content"]
    assert nevent() in published[0]["content"]
    assert ["P", AUTHOR] in published[0]["tags"]


def test_a_card_with_no_issue_link_is_a_quiet_no_op(tmp_path, monkeypatch, capsys):
    """The open route runs this for every card its commits name; most cards have no issue."""
    from hermes_nostr_gateway import cli

    config, published = _linked(tmp_path, monkeypatch)

    code = cli.main(["--config", str(config), "ngit", "link", "--pr", PR_ID,
                     "--card", "t_99999999", "--repo", str(tmp_path),
                     "--nsec-file", str(tmp_path / "key.txt")])

    out = capsys.readouterr()
    assert code == 0
    assert out.out.strip() == "" and out.err.strip() == ""
    assert published == []


def test_the_command_without_a_card_says_why_and_publishes_nothing(tmp_path, monkeypatch,
                                                                  capsys):
    from hermes_nostr_gateway import cli

    config, published = _linked(tmp_path, monkeypatch)

    code = cli.main(["--config", str(config), "ngit", "link", "--pr", PR_ID,
                     "--repo", str(tmp_path), "--nsec-file", str(tmp_path / "key.txt")])

    out = capsys.readouterr()
    assert code == 1
    assert "--card" in out.err
    assert published == []


def test_the_dry_run_prints_both_events_and_publishes_nothing(tmp_path, monkeypatch, capsys):
    from hermes_nostr_gateway import cli

    config, published = _linked(tmp_path, monkeypatch)

    code = cli.main(["--config", str(config), "ngit", "link", "--pr", PR_ID, "--card", CARD,
                     "--repo", str(tmp_path), "--nsec-file", str(tmp_path / "key.txt"),
                     "--dry-run"])

    out = capsys.readouterr()
    assert code == 0, out.err
    assert out.out.count("would publish") == 2
    assert ISSUE_ID in out.out and PR_ID in out.out
    assert published == []


def test_a_dry_run_names_a_half_that_is_already_there(tmp_path, monkeypatch, capsys):
    from hermes_nostr_gateway import cli

    existing = "7" * 64
    config, published = _linked(tmp_path, monkeypatch, threads={
        ISSUE_ID: [comment_on(ISSUE_ID, f"{ngit_thread.MARK_PR} {PR_ID}\n", event_id=existing)]})

    code = cli.main(["--config", str(config), "ngit", "link", "--pr", PR_ID, "--card", CARD,
                     "--repo", str(tmp_path), "--nsec-file", str(tmp_path / "key.txt"),
                     "--dry-run"])

    out = capsys.readouterr()
    assert code == 0, out.err
    assert f"already stated by event {existing}" in out.out
    assert out.out.count("would publish") == 1
    assert published == []
