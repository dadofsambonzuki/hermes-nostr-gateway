"""The `ngit:` block, and one channel resolved to the repo and board its work belongs to.

Why this module exists
----------------------
`BridgeConfig` is the one place a deployment's choices are read: what is trusted, what is
sent, how much one poll may do. `Target` is the same idea in the other direction -- one
channel, its checkout, its board, its repository address -- resolved once from
`concord.projects` and then used by both halves of the bridge.

Both were in `ngit.py` only because that is where they were first written. They change for a
different reason from the readers and the pass (a new knob, a new mapping rule), and every
card that added a knob edited the same file as every card that added a transition. The two
defaults live here because they are this module's own field defaults.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .control import as_hex

log = logging.getLogger("hng.ngit")

#: How far back every pass re-reads the two PR status kinds (`Sync._sweep`). The cursor is a
#: watermark on what a poll *reached*, not proof of what it delivered: a kind-1631/1632 that
#: lands at a relay after the poll whose window covered its timestamp sits behind the cursor for
#: good, and the link stays `signalled` while the board keeps obeying it. Re-reading the status
#: kinds over a trailing window is cheap -- a repository publishes a handful a week -- and every
#: transition they drive is idempotent. `0` turns the sweep off.
DEFAULT_SWEEP_HOURS = 24


#: Seconds the daemon's watcher waits after the last event for a channel before running a
#: pass. Long enough that a PR revision and its status event coalesce, short enough that
#: "within a minute" holds. See docs/ngit-bridge.md, "Waking the pass".
DEFAULT_WATCH_DEBOUNCE_S = 30.0

#: What a repository watched without a channel is called by a wake and a scheduled pass:
#: `repo:<name>`. A Concord channel is named by its id and a repository entry is not a
#: conversation, so the token is the one string both the watcher and `hng ngit sync` take.
REPO_TOKEN_PREFIX = "repo:"


@dataclass(frozen=True)
class RepositoryEntry:
    """A checkout the bridge watches without a channel: a deps repo, and the like.

    `concord.projects` maps a channel to a checkout because a notice has somewhere to go.
    A repository this bot only writes to -- the dependency bot's checkouts, filed on a board
    and never announced in a channel -- has no conversation, so it is configured directly:
    a name (the token a wake and a pass use), the checkout, and the board its cards queue on.
    """

    name: str
    path: Path
    board: str
    #: Per-entry overrides of the global `issues`/`prs`/`reviews` switches; `None` inherits.
    #: The deps bot's repositories need `reviews: false`: their review card is the pipeline's
    #: (`deps:pr:<id>`), and a second card for the same PR root breaks the queue's one card
    #: per root. `issues: false` keeps the checkout's own issues out of the queue.
    issues: bool | None = None
    prs: bool | None = None
    reviews: bool | None = None

    @property
    def token(self) -> str:
        """What a wake and the scheduler call this target: `repo:<name>`."""
        return f"{REPO_TOKEN_PREFIX}{self.name}"


def repositories_from(raw: Any) -> tuple[RepositoryEntry, ...]:
    """The `ngit.repositories` list: extra checkouts watched without a channel.

    A misspelled or incomplete entry is reported rather than half-used: a repository whose
    cards have nowhere to queue would link PRs and mention nobody.
    """
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        log.warning("ngit.repositories: expected a list, got %r", type(raw).__name__)
        return ()
    out: list[RepositoryEntry] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            log.warning("ngit.repositories: ignoring an entry that is not a mapping")
            continue
        text = str(entry.get("path") or "").strip()
        path = Path(text).expanduser()
        name = str(entry.get("name") or "").strip() or path.name
        board = str(entry.get("board") or "").strip()
        if not text:
            log.warning("ngit.repositories: ignoring an entry with no path")
            continue
        if not board:
            log.warning("ngit.repositories: %s names no board; its cards have nowhere to "
                        "queue, so it is not watched", name)
            continue
        if name in seen:
            log.warning("ngit.repositories: %s is named twice; keeping the first", name)
            continue
        seen.add(name)
        flags = {key: (None if entry.get(key) is None else bool(entry.get(key)))
                 for key in ("issues", "prs", "reviews")}
        out.append(RepositoryEntry(name=name, path=path, board=board, **flags))
    return tuple(out)



@dataclass(frozen=True)
class PreviewConfig:
    """One repository's preview environment: how to build it, where to serve it, how to

    keep it private. A preview is a dry build of a PR tip in a disposable snapshot; the
    static output is served under `public_url` at a path naming the PR, the tip and an
    unguessable token. Defaults are the safe ones: a capability-URL token (never a guessable
    path), a sandboxed build (bubblewrap), bounded time/output, and a week's retention.
    """

    name: str
    command: str
    output: str = "dist"
    public_url: str = ""
    #: `token` (the default) puts a per-PR capability token in the URL; `none` is for public
    #: content only and says so in the docs.
    access: str = "token"
    timeout_s: int = 120
    max_output_mb: int = 200
    max_source_mb: int = 512
    max_log_bytes: int = 65536
    retention_hours: int = 168
    concurrency: int = 1
    #: How many previews one sync pass builds for this repo before deferring the rest.
    builds_per_pass: int = 2
    #: `bwrap` (the default) runs the build inside a bubblewrap mount namespace with only
    #: the snapshot and tool directories visible; `none` is an explicit opt-out.
    sandbox: str = "bwrap"
    network: bool = True
    #: Explicit extra environment variables for the build. Nothing is inherited: no secret,
    #: credential or gateway config reaches a build unless the operator writes it here.
    env: tuple[tuple[str, str], ...] = ()
    #: A configured but switched-off entry keeps its settings and builds nothing.
    enabled: bool = True

    def environment(self) -> dict[str, str]:
        """The configured extra env vars as a plain mapping."""
        return dict(self.env)


def _preview_output_problem(output: str) -> str:
    """Why a build output directory cannot be used, or "" when it is a safe relative path."""
    text = str(output or "").strip()
    if not text:
        return "output is empty"
    if text.startswith("/") or text.startswith("~"):
        return "output must be relative to the snapshot, not absolute"
    parts = Path(text).parts
    if any(part in ("..", "") for part in parts):
        return "output may not contain '..'"
    if not parts or parts == (".",):
        return "output must name a subdirectory (for example dist), not the whole snapshot"
    return ""


def previews_from(raw: Any) -> tuple[PreviewConfig, ...]:
    """The `ngit.previews` mapping: name -> build command, static output, public URL.

    An entry that cannot be used is reported and skipped rather than half-applied: a
    preview whose URL has no scheme or whose output escapes the snapshot would publish
    something nobody meant.
    """
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        log.warning("ngit.previews: expected a mapping of repository name to settings, got %r",
                    type(raw).__name__)
        return ()
    out: list[PreviewConfig] = []
    seen: set[str] = set()
    for raw_name, entry in raw.items():
        name = str(raw_name or "").strip()
        if not name or not isinstance(entry, dict):
            log.warning("ngit.previews: ignoring entry %r that is not a mapping", raw_name)
            continue
        if name in seen:
            log.warning("ngit.previews: %s is named twice; keeping the first", name)
            continue
        build = entry.get("build") if isinstance(entry.get("build"), dict) else {}
        command = str(build.get("command") or entry.get("command") or "").strip()
        output = str(build.get("output") or entry.get("output") or "dist").strip()
        public_url = str(entry.get("public_url") or "").strip().rstrip("/")
        if not command:
            log.warning("ngit.previews.%s: no build.command; previews are not built for it",
                        name)
            continue
        problem = _preview_output_problem(output)
        if problem:
            log.warning("ngit.previews.%s: %s; previews are not built for it", name, problem)
            continue
        parsed = urlsplit(public_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            log.warning("ngit.previews.%s: public_url must be an http(s) URL; previews are"
                        " not built for it", name)
            continue
        access = str(entry.get("access") or "token").strip().lower()
        if access not in ("token", "none"):
            log.warning("ngit.previews.%s: access must be token or none, got %r; using token",
                        name, access)
            access = "token"
        sandbox = str(entry.get("sandbox") or "bwrap").strip().lower()
        if sandbox not in ("bwrap", "none"):
            log.warning("ngit.previews.%s: sandbox must be bwrap or none, got %r; using bwrap",
                        name, sandbox)
            sandbox = "bwrap"

        def number(key: str, default: int, low: int, high: int,
                   *, _entry: dict = entry, _name: str = name) -> int:
            value = _entry.get(key, default)
            try:
                out_value = int(value)
            except (TypeError, ValueError):
                log.warning("ngit.previews.%s: %s is not a number; using %d", _name, key,
                            default)
                return default
            if out_value < low or out_value > high:
                clamped = max(low, min(high, out_value))
                log.warning("ngit.previews.%s: %s=%s is outside %d..%d; using %d",
                            _name, key, value, low, high, clamped)
                return clamped
            return out_value

        raw_env = entry.get("env")
        env: list[tuple[str, str]] = []
        if isinstance(raw_env, dict):
            for key, value in raw_env.items():
                env_key = str(key or "").strip()
                if not env_key or "=" in env_key or "\x00" in env_key:
                    log.warning("ngit.previews.%s: ignoring an invalid env name %r", name, key)
                    continue
                env.append((env_key, str(value)))
        elif raw_env not in (None, ""):
            log.warning("ngit.previews.%s: env must be a mapping of names to values", name)
        seen.add(name)
        out.append(PreviewConfig(
            name=name, command=command, output=output, public_url=public_url,
            access=access,
            timeout_s=number("timeout_s", 120, 1, 7200),
            max_output_mb=number("max_output_mb", 200, 1, 8192),
            max_source_mb=number("max_source_mb", 512, 1, 8192),
            max_log_bytes=number("max_log_bytes", 65536, 512, 1_048_576),
            retention_hours=number("retention_hours", 168, 1, 24 * 365),
            concurrency=number("concurrency", 1, 1, 8),
            builds_per_pass=number("builds_per_pass", 2, 1, 16),
            sandbox=sandbox, network=entry.get("network") is not False,
            env=tuple(env), enabled=bool(entry.get("enabled", True)),
        ))
    return tuple(out)


@dataclass(frozen=True)
class Target:
    """One channel's project, resolved once and used in both directions."""

    conversation: str
    repo: Path
    board: str
    project: str = ""
    #: The configured repository name: `concord.projects` `name`, or the `ngit.repositories`
    #: entry's `name`. Preview config is keyed by a repository name before the project slug
    #: and checkout directory name are tried.
    name: str = ""
    #: The repo's NIP-34 address (`30617:<hex>:<identifier>`), or "" for a plain checkout.
    address: str = ""
    #: The branch a PR targets: the checkout's own. A kind-1618 event names its source
    #: branch and no target, so this is what a review task says the diff is against.
    default_branch: str = ""
    #: Per-target overrides of the global `issues`/`prs`/`reviews` switches (`None` inherits),
    #: set from an `ngit.repositories` entry. A deps repo needs `reviews: false` so its
    #: pipeline's review card is not doubled by the bridge.
    issues: bool | None = None
    prs: bool | None = None
    reviews: bool | None = None

    @property
    def key(self) -> str:
        """What state rows are keyed on: the Nostr repo when there is one, else the path."""
        return self.address or str(self.repo)


@dataclass(frozen=True)
class BridgeConfig:
    """The `ngit:` block. Defaults are the safe ones: nothing is trusted, nothing is sent."""

    assignee: str = ""
    reviews: bool = True
    review_assignee: str = "default"
    relays: tuple[str, ...] = ()
    lookback_hours: int = 168
    #: The trailing window the status sweep re-reads on every pass (`Sync._sweep`). Cheap
    #: because it names two kinds, and it is what heals a status event that landed late.
    sweep_hours: int = DEFAULT_SWEEP_HOURS
    issues: bool = True
    prs: bool = True
    priority: int = 0
    #: Keys whose kind-1631/1632 status events are accepted. Empty accepts none; a config
    #: entry is unioned with the repository announcement's own maintainers, which is where
    #: the bridge normally gets them.
    maintainers: tuple[str, ...] = ()
    #: Whether a kind-1619 revision from any confirmed maintainer re-opens the review, or
    #: only the PR root author's does. The default accepts a maintainer's: a proposal's
    #: root names who opened it, not who may keep it honest, and on a fork a migration or
    #: a co-maintainer's rebase is exactly the act the queue exists to re-review. False
    #: restores the strict root-author-only rule, which is the harder line a deployment
    #: whose maintainers' keys are less carefully held may prefer.
    maintainer_revisions: bool = True
    #: Keys whose kind-1111 comment can state a verdict, *in addition* to the repository's
    #: maintainers. `cli.review_allowlist` inherits the allowlist from whoever owns the
    #: repository and adds this list, so it names the reviewers who are not maintainers;
    #: empty adds nobody, never nobody-at-all -- the maintainers and the review role's own
    #: key still count. "Anyone who tags the PR" is the vulnerability this key removes.
    reviewers: tuple[str, ...] = ()
    #: The review role's signing key, when it is stored where the bridge can read it. Its
    #: public half is always part of the allowlist -- the role signs the verdicts it
    #: publishes, so a pass that could not read them back would open a review it cannot
    #: close -- and it is the key a published verdict is signed with: a path outside every
    #: checkout (mode 0600), never a value, because this config is tracked.
    review_secret_file: str = ""
    #: Whether a verdict is read and published at all. False is the same posture as an empty
    #: reviewer list, and it keeps a deployment that wants labels only from acting on a
    #: comment; it also turns off publishing the review card's verdict on the PR as a NIP-22
    #: kind-1111 comment and its kind-1985 label (inert until `review_secret_file` names the
    #: review role's key).
    verdicts: bool = True
    #: How many new tasks one poll may create. A backlog (or a spam run of issues from an
    #: open relay) is spread over polls instead of filling the board and the channel in one
    #: go; nothing is dropped, and the report says how much is still waiting.
    max_new: int = 20
    #: How many channel notices one poll may decide on -- and, separately, how many queued
    #: ones it may hand to the daemon. The first run (or a catch-up after downtime) must not
    #: dump a month of merged PRs into a channel; the rest follow on later polls.
    max_prs: int = 10
    #: Whether the daemon listens for the mapped repositories' events and wakes a pass when
    #: one arrives. `None` is "the default": on when the bridge is configured (an assignee
    #: is set, so a pass can actually run), off otherwise. Cron stays the floor either way.
    watch: bool | None = None
    #: How long the watcher coalesces a channel's events before running its pass.
    watch_debounce_s: float = DEFAULT_WATCH_DEBOUNCE_S
    #: Whether each PR's queue state is published on the PR as a NIP-34 label. On by
    #: default -- the LABELS column is what a reader looks at -- and off for a deployment
    #: that does not want the extra events on its repository's relays. The verdict words
    #: (`changes-requested`, `approved`) travel with the verdict and are signed by the review
    #: role; this flag controls the bridge's queue words (`review-required`, `stale`) and
    #: whether the review publisher writes its label at all.
    labels: bool = True
    #: The label that queues an issue, published by a trusted npub. Empty turns the gate off
    #: (a trusted author's issue becomes a task on sight, the old behaviour). A label is the
    #: authorisation: the issue's own author is not consulted once a trusted person has said
    #: "work on this", which is what keeps a roadside issue from becoming a card.
    ready_label: str = "ready"
    #: Whether an @mention of this gateway in an issue or PR comment becomes a reply task.
    #: On by default: being mentioned is the one request in a repo that is aimed at the bot.
    mentions: bool = True
    #: The profile a mention reply task is dispatched to. Empty means `assignee`.
    mention_assignee: str = ""
    #: The nsec/hex file a mention reply is signed with, so the reply is the bot's own words
    #: in its own voice (the gateway identity). Empty means the deployment cannot publish a
    #: reply and the task says so.
    reply_secret_file: str = ""
    #: The npubs this instance speaks for. A changes-requested verdict queues a fix card,
    #: and only the instance that answers for the PR's author queues it: two instances
    #: watching one repository must not both hand the same fix to their own implementer, and
    #: an external author's PR stays theirs. Empty is the default *filter* -- the gateway's
    #: own identity, filled where the key is known -- and a deployment with no identity at
    #: all acts on what it reads, which is how this pass behaved before the key existed.
    owns: tuple[str, ...] = ()
    #: The profile a changes-requested verdict's fix card is dispatched to. Empty is
    #: `assignee`: the work a verdict asks for belongs to whoever a new issue would go to
    #: unless an operator says otherwise.
    review_fix_assignee: str = ""
    #: Checkouts watched without a channel (`ngit.repositories`): the deps bot's repositories.
    #: A channel mapping needs a conversation because a notice is posted there; these are
    #: linked and carded on their board only, which is what makes their PR comments, verdicts
    #: and merge status visible to the pass at all.
    repositories: tuple[RepositoryEntry, ...] = ()
    #: Per-repository PR previews (`ngit.previews`): build command, static output and where
    #: the built site is served. Disabled by default; a repo without an entry builds none.
    previews: tuple[PreviewConfig, ...] = ()
    #: Where preview snapshots and their built output live. Empty means the gateway state
    #: directory (`~/.local/state/hermes-nostr-gateway/previews`).
    previews_root: str = ""
    #: The loopback address `hng preview serve` listens on (`host:port`).
    previews_listen: str = "127.0.0.1:8477"

    @classmethod
    def from_config(cls, raw: Any) -> "BridgeConfig":
        block = raw if isinstance(raw, dict) else {}
        if raw not in (None, {}) and not isinstance(raw, dict):
            log.warning("ngit: expected a mapping, got %r", type(raw).__name__)
        relays = block.get("relays")
        if isinstance(relays, str):
            relays = [relays]
        if not isinstance(relays, (list, tuple)):
            relays = []
        cleaned = tuple(str(url).strip() for url in relays if str(url or "").strip())

        def keys(name: str) -> tuple[str, ...]:
            """A list of npubs/hex keys from the block, skipping anything unreadable."""
            value = block.get(name)
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, (list, tuple)):
                return ()
            out: list[str] = []
            for entry in value:
                text = str(entry or "").strip()
                if text and as_hex(text):
                    out.append(text)
                elif text:
                    log.warning("ngit.%s: ignoring an unreadable key %r", name, text[:24])
            return tuple(dict.fromkeys(out))
        # Tri-state on purpose: absent means "the default" (on once the bridge is
        # configured), and only an explicit false turns the watcher off.
        watch = block.get("watch")
        try:
            debounce = float(block.get("watch_debounce_s", DEFAULT_WATCH_DEBOUNCE_S)
                             or DEFAULT_WATCH_DEBOUNCE_S)
        except (TypeError, ValueError):
            log.warning("ngit: watch_debounce_s is not a number; using %gs",
                        DEFAULT_WATCH_DEBOUNCE_S)
            debounce = DEFAULT_WATCH_DEBOUNCE_S
        if debounce <= 0:
            log.warning("ngit: watch_debounce_s must be positive; using %gs",
                        DEFAULT_WATCH_DEBOUNCE_S)
            debounce = DEFAULT_WATCH_DEBOUNCE_S
        # 0 is a legitimate value here -- it is how a deployment turns the sweep off -- so the
        # absent key falls back to the default and a bad one falls back with a line.
        try:
            sweep_hours = max(0, int(block.get("sweep_hours", DEFAULT_SWEEP_HOURS)))
        except (TypeError, ValueError):
            log.warning("ngit: sweep_hours is not a number; using %dh", DEFAULT_SWEEP_HOURS)
            sweep_hours = DEFAULT_SWEEP_HOURS
        return cls(
            assignee=str(block.get("assignee") or "").strip(),
            reviews=bool(block.get("reviews", True)),
            review_assignee=str(block.get("review_assignee") or "default").strip(),
            relays=cleaned,
            lookback_hours=int(block.get("lookback_hours", 168) or 0),
            sweep_hours=sweep_hours,
            issues=bool(block.get("issues", True)),
            prs=bool(block.get("prs", True)),
            priority=int(block.get("priority", 0) or 0),
            max_new=max(1, int(block.get("max_new", 20) or 1)),
            max_prs=max(1, int(block.get("max_prs", 10) or 1)),
            maintainers=keys("maintainers"),
            maintainer_revisions=bool(block.get("maintainer_revisions", True)),
            reviewers=keys("reviewers"),
            review_secret_file=str(block.get("review_secret_file") or "").strip(),
            verdicts=bool(block.get("verdicts", True)),
            watch=None if watch is None else bool(watch),
            watch_debounce_s=debounce,
            labels=bool(block.get("labels", True)),
            ready_label=str(block.get("ready_label", "ready") or "").strip(),
            mentions=bool(block.get("mentions", True)),
            mention_assignee=str(block.get("mention_assignee") or "").strip(),
            reply_secret_file=str(block.get("reply_secret_file") or "").strip(),
            owns=keys("owns"),
            review_fix_assignee=str(block.get("review_fix_assignee") or "").strip(),
            repositories=repositories_from(block.get("repositories")),
            previews=previews_from(block.get("previews")),
            previews_root=str(block.get("previews_root") or "").strip(),
            previews_listen=str(block.get("previews_listen") or "127.0.0.1:8477").strip(),
        )


def preview_for(config: BridgeConfig, target: Target) -> PreviewConfig | None:
    """The preview entry for one target: its configured name, project slug, or directory.

    `ngit.previews` is keyed by repository name; a `concord.projects` entry's `name`, its
    Hermes `project` slug and the checkout directory name are all what an operator would
    naturally key it by, and they are tried in that order. Disabled entries answer None.
    """
    by_name = {preview.name: preview for preview in config.previews}
    for candidate in (target.name, target.project, Path(target.repo).name):
        preview = by_name.get(str(candidate or "").strip())
        if preview is not None:
            return preview if preview.enabled else None
    return None


def owns_from(config: BridgeConfig, identity: str) -> tuple[str, ...]:
    """The npubs this instance answers for: the configured list, else its own key.

    The default is the identity the bridge already writes as -- never "everybody". Queueing
    a fix is work for the queue that can push to the PR's branch, so an instance that did not
    open the PR should not queue it, however many repositories it watches. An instance with
    no identity at all has nothing to compare against, and says so by acting on what it reads
    (the behaviour before this key existed).
    """
    return tuple(config.owns) or ((str(identity),) if identity else ())
