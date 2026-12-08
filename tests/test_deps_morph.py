"""When a run should revise the open proposal instead of opening a second one.

The pipeline used to publish `pr/deps-<today>` every time the fix set changed, which is a
second PR rewriting the same lockfile hunks — the one shape that cannot merge. These tests
pin the branch decision and the one case that must not be touched: a proposal already
approved, where a new tip would silently void the verdict waiting on a merge.
"""

from __future__ import annotations

import json

from hermes_nostr_gateway.deps import Pipeline, Proposal


class Result:
    def __init__(self, ok: bool, stdout: str = ""):
        self.ok = ok
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0 if ok else 1

    def detail(self) -> str:
        return "failed"


class StandIn:
    """Just enough Pipeline for the two decisions, with the relay answer canned."""

    _proposal_approved = Pipeline._proposal_approved
    _morph_branch = Pipeline._morph_branch

    def __init__(self, reply):
        self.reply = reply
        self.calls: list[list[str]] = []

    def run_cmd(self, argv, **_kwargs):
        self.calls.append(list(argv))
        return self.reply if isinstance(self.reply, Result) else self.reply(argv)


def proposal(branch="pr/deps-2026-11-07", pr_id="abc123"):
    return Proposal(branch=branch, pr_id=pr_id, commit="deadbeef")


def labels(*names) -> Result:
    return Result(True, json.dumps({"labels": list(names), "status": "open"}))


# -- which branch ----------------------------------------------------------

def test_nothing_open_means_a_fresh_branch(tmp_path):
    assert StandIn(labels())._morph_branch(tmp_path, None) is None


def test_an_open_proposal_is_revised_on_its_own_branch(tmp_path):
    pipeline = StandIn(labels())
    assert pipeline._morph_branch(tmp_path, proposal()) == "pr/deps-2026-11-07"


def test_an_approved_proposal_is_left_alone(tmp_path):
    """Re-pushing would move the tip and void the verdict that is waiting on a merge."""
    pipeline = StandIn(labels("approved"))
    assert pipeline._morph_branch(tmp_path, proposal()) == ""
    assert pipeline.calls == [["ngit", "pr", "view", "abc123", "--json"]]


def test_changes_requested_is_not_an_approval(tmp_path):
    pipeline = StandIn(labels("approved", "changes-requested"))
    assert pipeline._morph_branch(tmp_path, proposal()) == "pr/deps-2026-11-07"


def test_an_unreadable_queue_still_morphs(tmp_path):
    """Not knowing is not a reason to open a competing PR."""
    pipeline = StandIn(Result(False))
    assert pipeline._morph_branch(tmp_path, proposal()) == "pr/deps-2026-11-07"


def test_a_records_without_a_branch_opens_a_new_one(tmp_path):
    pipeline = StandIn(labels())
    assert pipeline._morph_branch(tmp_path, proposal(branch="")) is None


def test_no_pr_id_skips_the_lookup(tmp_path):
    pipeline = StandIn(labels())
    assert pipeline._morph_branch(tmp_path, proposal(pr_id="")) == "pr/deps-2026-11-07"
    assert pipeline.calls == []


class Closer(StandIn):
    """Just enough Pipeline for the superseded-event decision."""

    _close_superseded = Pipeline._close_superseded

    def __init__(self, reply):
        super().__init__(reply)
        self.failures: list[str] = []
        self.said: list[str] = []

    def say(self, message):
        self.said.append(message)


def test_a_morph_closes_the_event_it_replaced(tmp_path):
    pipeline = Closer(Result(True))
    pipeline._close_superseded(tmp_path, proposal(), "pr/deps-2026-11-07")
    assert pipeline.calls == [[
        "ngit", "pr", "close", "abc123",
        "--reason", "superseded by a re-push of pr/deps-2026-11-07"]]
    assert pipeline.failures == []


def test_nothing_to_close_without_a_proposal_id(tmp_path):
    pipeline = Closer(Result(True))
    pipeline._close_superseded(tmp_path, proposal(pr_id=""), "pr/deps-2026-11-07")
    assert pipeline.calls == []


def test_a_close_that_fails_is_a_note_not_a_crash(tmp_path):
    pipeline = Closer(Result(False))
    pipeline._close_superseded(tmp_path, proposal(), "pr/deps-2026-11-07")
    assert pipeline.failures == ["superseded proposal abc123 left open"]
    assert any("could not close" in line for line in pipeline.said)
