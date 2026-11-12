"""What to do next, in the machine-readable half of a result.

`hng doctor` has carried a `fix` on every failing check since it was written, and that is why a
fresh host can be driven to green from its `--json` alone. The other verbs report what happened
and leave the next step to whoever is reading, which is fine for a person and useless to a cron:
a scheduler that lays out a dry-run report overnight still has to know that one count means
"retry" and the other means "fix the config".

This module is that idea applied where the answer is already known -- a refusal's `reason` names
its remedy, a pass's `errors` name the retry, a publish's read-back names the backoff. It is
prose, never a decision: nothing here is read by the daemon, and nothing here changes what a
verb does. Each answer is a sentence an operator can act on and a script can grep, and an
unknown reason says so rather than inventing advice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

#: What each refusal reason means for the reader, in the imperative, naming the lever.
#:
#: The words come from the engine that refused: `policy` (a score, a rate limit, a bot cap),
#: `store` (a reach-`drop` row with no reason reads as `not_allowlisted`; a cut digest is
#: `digest_quota`), and routing (`route_*`/`profile_*`, which are *not* final -- the row is
#: re-offered, so fixing the config delivers it without anyone resending).
DROP_FIX: dict[str, str] = {
    "not_allowlisted":
        "a rule or `defaults` reaches `drop`: add a rule above it for this sender or plane in "
        "`policies`, then check the answer with `hng policy-test`",
    "rate_limited":
        "a sender or rule bucket is exhausted: the window resets on its own, so change "
        "`rate_limit` only if this sender should never be limited",
    "echo":
        "a bot peer repeated our own recent text: nothing to do, the bot-loop guard refused a "
        "mirror",
    "bot_reply_cap":
        "the bot-peer hourly cap: it resets on its own; raise `bots` only if this peer's traffic "
        "is wanted",
    "digest_quota":
        "the digest overflowed and its tail was cut: raise the digest's message or character "
        "cap if these should have been kept",
    "route_unresolved":
        "not final, the frame is re-offered: fix `routing`/`profiles` and it is delivered with "
        "no resend; `hng route --check` names the gap",
    "route_invalid":
        "not final, the frame is re-offered: fix the rule `hng route --check` points at",
    "route_key_missing":
        "not final, the frame is re-offered: name an environment variable the route can read "
        "(`hng route --check` prints it)",
    "profile_unknown":
        "not final, the frame is re-offered: the profile does not exist in Hermes, so add it or "
        "point `profiles` at one that does (`hng profiles --check`)",
    "profile_invalid":
        "not final, the frame is re-offered: the profile is unusable for a turn, and "
        "`hng profiles --check` says why",
}

#: Said once for a reason this build does not know: a newer daemon may have written the row.
UNKNOWN_FIX = ("no advice for this reason in this build: the row's `reason` and `why` are the "
               "facts, and `hng doctor --json` is the preflight")


def drop_fix(reason: str) -> str:
    """The remedy for one refusal reason, never an empty string."""
    return DROP_FIX.get((reason or "").strip(), UNKNOWN_FIX)


def drops_next(result: Mapping[str, Any]) -> str:
    """The distinct remedies for the *live* refusals in a `hng drops --json` result.

    Expired rows are evidence, not work: they are counted and left out of the advice, because
    a message that is past its TTL cannot be delivered however the config is changed.
    """
    live = [row for row in result.get("drops") or () if not row.get("expired")]
    if not live:
        return ""
    fixes = list(dict.fromkeys(drop_fix(str(row.get("reason") or "")) for row in live))
    return f"{len(live)} live refusal(s): " + "; ".join(fixes)


def pass_next(report: Any) -> str:
    """The next step after one bridge pass, from the counts it reported.

    A pass re-reads the repository every time, so a failure is not a debt that has to be paid
    before the next one runs: only `failed` and `errors` are real, and most of those clear on
    the next pass. Queued notices are retried with the same idempotency key, and a note is the
    pass saying a piece of configuration left some work unarmed.
    """
    steps: list[str] = []
    errors = list(getattr(report, "errors", ()) or ())
    if errors:
        steps.append(f"{len(errors)} error(s): a pass re-reads the repository, so most clear "
                     "on the next run; if this one repeats, its text and `hng doctor --json` "
                     "name the cause")
    failed = int(getattr(report, "failed", 0) or 0)
    if failed:
        steps.append(f"{failed} notice(s) did not reach the daemon: they stay queued and the "
                     "next pass retries them with the same key; `hng status --json` says "
                     "whether the daemon is up")
    notes = list(getattr(report, "notes", ()) or ())
    if notes and not errors:
        steps.append(f"{len(notes)} note(s) say work was not armed: the note names the "
                     "configuration to set, and `hng doctor --json` covers it")
    return "; ".join(steps)


def publish_next(reports: Iterable[Any]) -> str:
    """The next step after `hng profile publish`, from what each relay answered.

    The four answers are different facts, so they get different sentences: a refusal is a
    decision and a retry is a debt (`advertise` remembers it with a backoff), while an
    `absent` read-back is a receipt that is not retention and a `superseded` one means a newer
    event of the same kind is already being served.
    """
    retrying: dict[str, Any] = {}
    refused: dict[str, Any] = {}
    absent: set[str] = set()
    superseded: set[str] = set()
    stale: set[str] = set()
    for report in reports:
        retrying.update(getattr(report, "retrying", {}) or {})
        refused.update(getattr(report, "refused", {}) or {})
        for relay, verdict in (getattr(report, "readback", {}) or {}).items():
            if verdict == "absent":
                absent.add(relay)
            elif verdict == "superseded":
                superseded.add(relay)
            elif verdict == "stale":
                stale.add(relay)
    steps: list[str] = []
    if retrying:
        steps.append(f"{len(retrying)} relay(s) are backing off a transient failure and are "
                     "retried on the next publish; `hng profile show` says when each is due")
    if refused:
        steps.append(f"{len(refused)} relay(s) refused the copy outright: a refusal is a "
                     "decision, not a retry, so meet what the relay asked for or drop it from "
                     "the publish set (a 'gave up after N attempts' reason started as an "
                     "outage)")
    if absent:
        steps.append(f"{len(absent)} relay(s) accepted the copy and do not serve it: a receipt "
                     "is not retention, so publish again and read the verdict back")
    if stale:
        steps.append(f"{len(stale)} relay(s) serve an older event of the same kind, so the "
                     "write did not land: publish again")
    if superseded:
        steps.append(f"{len(superseded)} relay(s) serve a newer event of the same kind: this "
                     "copy is behind, so publish again only if that newer one is wrong")
    return "; ".join(steps)
