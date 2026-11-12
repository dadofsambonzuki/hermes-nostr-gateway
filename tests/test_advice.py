"""The `fix`/`next` half of a result: a reason names its remedy, a count names the next step.

These are unit tests on purpose -- the prose is a contract with a cron, and it must not depend
on a board, a relay or a daemon to be checkable.
"""

from __future__ import annotations

from types import SimpleNamespace

from hermes_nostr_gateway import advice
from hermes_nostr_gateway.advertise import KindReport


def test_every_reason_this_build_writes_has_a_remedy():
    """A reason with no advice is a vocabulary the reader cannot act on."""
    written = {"not_allowlisted", "rate_limited", "echo", "bot_reply_cap", "digest_quota",
               "route_unresolved", "route_invalid", "route_key_missing", "profile_unknown",
               "profile_invalid"}
    assert written <= set(advice.DROP_FIX), "a refusal reason has no remedy"
    for reason in written:
        assert advice.DROP_FIX[reason].strip(), f"{reason} has empty advice"


def test_an_unknown_reason_says_so_instead_of_inventing_advice():
    assert advice.drop_fix("invented_in_a_future_build") == advice.UNKNOWN_FIX
    assert advice.drop_fix("") == advice.UNKNOWN_FIX


def test_drops_next_counts_live_rows_once_per_remedy():
    """Expired rows are evidence, not work: a message past its TTL cannot be delivered."""
    result = {
        "drops": [
            {"reason": "rate_limited", "expired": True},
            {"reason": "rate_limited", "expired": False},
            {"reason": "route_key_missing", "expired": False},
            {"reason": "not_allowlisted", "expired": False},
        ],
        "live": 3,
        "expired": 1,
    }
    line = advice.drops_next(result)
    assert line.startswith("3 live refusal(s): ")
    assert line.count(advice.DROP_FIX["rate_limited"]) == 1
    assert advice.DROP_FIX["route_key_missing"] in line
    assert advice.DROP_FIX["not_allowlisted"] in line
    assert advice.drop_fix("rate_limited") in line


def test_drops_next_is_empty_when_nothing_is_live():
    assert advice.drops_next({"drops": [], "live": 0, "expired": 4}) == ""
    assert advice.drops_next({"drops": [{"reason": "echo", "expired": True}]}) == ""


def test_pass_next_names_the_retry_or_the_option_to_inspect():
    errors = advice.pass_next(SimpleNamespace(errors=["board locked"], failed=0, notes=[]))
    assert "1 error(s)" in errors and "re-reads the repository" in errors
    assert "hng doctor --json" in errors

    failed = advice.pass_next(SimpleNamespace(errors=[], failed=3, notes=[]))
    assert "3 notice(s)" in failed and "queued" in failed and "hng status --json" in failed

    notes = advice.pass_next(SimpleNamespace(errors=[], failed=0,
                                             notes=["no relays to read PRs from"]))
    assert "not armed" in notes

    assert advice.pass_next(SimpleNamespace(errors=[], failed=0, notes=[])) == ""


def test_publish_next_separates_a_refusal_from_a_retry_and_a_receipt():
    def report(**kwargs) -> KindReport:
        return KindReport(kind=10400, content_hash="abc", status="partial", **kwargs)

    retrying = advice.publish_next([report(retrying={"wss://a": {"attempts": 1}})])
    assert "backing off" in retrying and "hng profile show" in retrying

    refused = advice.publish_next([report(refused={"wss://a": "auth required"})])
    assert "refused the copy outright" in refused and "not a retry" in refused

    absent = advice.publish_next([report(readback={"wss://a": "absent"})])
    assert "accepted the copy and do not serve it" in absent

    stale = advice.publish_next([report(readback={"wss://a": "stale"})])
    assert "older event" in stale

    superseded = advice.publish_next([report(readback={"wss://a": "superseded"})])
    assert "newer event" in superseded and "only if" in superseded

    clean = advice.publish_next([report(readback={"wss://a": "retained"})])
    assert clean == ""
