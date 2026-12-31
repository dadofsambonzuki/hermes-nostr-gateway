# PR preview environments

A preview is a disposable build of one PR tip into a static directory, served at a
deterministic but unguessable URL, and announced on the PR's kanban card and, once per PR,
as a comment on the PR itself. The lifecycle belongs to the ngit bridge: an eligible PR is
built, a revision rebuilds it in place at the same URL, a close or merge tears it down, and
an old preview expires after a retention window.

The first slice is **static build output** (a Vite/React `dist/`, a static site, anything
whose build command leaves a directory to serve). Dynamic backends can be added later without
changing the URL, state or isolation rules below.

## Configuration

Everything lives in the existing `ngit:` block. A repository without an entry builds no
previews; an entry with `enabled: false` keeps its settings and builds nothing.

```yaml
ngit:
  previews_root: ~/.local/state/hermes-nostr-gateway/previews
  previews_listen: 127.0.0.1:8477
  previews:
    mastery:
      build:
        command: npm ci && npm run build
        output: dist
      public_url: https://preview.example/mastery
```

`ngit.previews` is keyed by repository name: the `name` or `project` a `concord.projects`
entry declares, or the `name` of an `ngit.repositories` entry (the checkout directory name is
the last fallback).

Per-entry keys, with defaults:

| key | default | meaning |
|---|---|---|
| `build.command` | required | shell command run on a snapshot of the PR tip |
| `build.output` | `dist` | static directory, relative to the snapshot, that is served |
| `public_url` | required | base URL of the preview host/path for this repository |
| `access` | `token` | `token` puts an unguessable capability token in the URL; `none` is for public content only |
| `sandbox` | `bwrap` | build inside a bubblewrap mount namespace; `none` is an explicit opt-out (not recommended) |
| `timeout_s` | `120` | hard build timeout; the process group is killed |
| `builds_per_pass` | `2` | previews one sync pass builds for this repo before deferring the rest to the next pass |
| `max_source_mb` | `512` | snapshot size cap |
| `max_output_mb` | `200` | built output size cap |
| `max_log_bytes` | `65536` | captured stdout/stderr cap (the rest is drained and discarded) |
| `retention_hours` | `168` | a preview older than this since its last build is expired and removed |
| `concurrency` | `1` | build slots per repository, enforced with advisory lock files |
| `network` | `true` | `false` adds `--unshare-net` to the bubblewrap sandbox and forbids fetching a submodule commit that is not already in the checkout's module store |
| `env` | none | explicit extra environment variables for the build; nothing is inherited |

A malformed entry (no command, an absolute or `..` output path, a `public_url` without
http(s)) is logged and skipped rather than half-applied.

## URL and access

The URL for a PR is stable for its life, with no tip in the path:

```text
<public_url>/p/<pr-short>/<token>/
```

`pr-short` is the first eight characters of the PR root event id. The token is 24 bytes from
the OS random source (text-safe base64), and stays with the PR across revisions. The URL
deliberately carries **no tip**: a Nostr comment cannot be edited, so the link is posted
once on the PR and a revision silently rebuilds what the same URL serves rather than minting
a new URL the old comment could never name. The current tip is recorded on the `previews`
row (`tip`), not in the link. The token is re-minted only when the previous preview was
`removed` or `expired`; that changes the URL, and the new URL gets a new PR comment because
the previously announced URL is now dead. With `access: none` the token segment is omitted;
that is only for content the operator has decided is public.

Previews are **private by default**:

- the token path is a capability URL; an unknown token, a failed or retired preview, a link
  whose token was rotated, and a missing file all get the same bare `404`;
- `hng preview serve` listens on loopback (`127.0.0.1:8477`); a reverse proxy or tunnel is
  what puts it on a real hostname;
- the link is posted on the PR's kanban card and, once per PR, as a NIP-22 kind-1111 comment
  on the PR root, signed by the gateway identity (the preview is an output, not a permission
  decision, so it needs no separate bot key or allowlist entry). The comment is never edited:
  the stable URL is what lets it stay valid across rebuilds;
- responses carry `Cache-Control: no-store`, `Referrer-Policy: no-referrer` and
  `X-Content-Type-Options: nosniff`.

The server accepts both the full path (`/mastery/p/…`) and the relative path (`/p/…`) for a
proxy configured to strip the public path prefix. A request for a directory URL without its
trailing slash redirects to the slash so relative asset links resolve inside the preview.
Dotless paths that name no file fall back to `index.html` for SPA routes; paths with an
extension are a 404.

## Lifecycle in the ngit bridge

The pass owns the lifecycle. `ngit sync` (and the watcher that wakes it) ends with one
preview walk over the link table and the `previews` table, after notices have been delivered
so a merge's `merged` state is visible:

- **Eligible** means a PR link in `pending`/`signalled` state whose author is trusted by the
  control pane or a repository maintainer, or that was authorised by a trusted
  `review-required` label or `hng ngit answer --yes`. A held stranger's PR gets no build.
- **Open or revised** — a link whose current tip has no `ready` preview for that tip — is
  built. The first pass after enabling previews builds the currently open eligible PRs,
  bounded by `builds_per_pass`; the rest follow on later passes.
- **Revision** — the link's tip moves, so the preview rebuilds in place at the same stable
  URL path. While building, the record is not `ready`, so the URL stops serving immediately;
  on success the same URL serves the new build and the card gets its per-tip comment. The PR
  comment is posted once per URL, not per tip; it is posted again only if there was no
  earlier announcement or the previously announced URL differs (the token was rotated after
  expiry). The announced URL is recorded on the row (`pr_announced`).
- **Failure** — the old output is removed before the new tip is attempted, the record becomes
  `failed` with `url`/`url_path` cleared, and the card gets a comment with the error and the
  tail of the build log. No URL is advertised and **nothing is commented on the PR** — a
  failed build on every push would be noise. The same failing tip is not retried
  automatically; a new revision or `hng preview build <pr>` retries it.
- **Merge or close** — the preview's directory is removed and the row becomes `removed`
  (`reason`: `merged`/`closed`, or `declined`/`skipped` for a PR that never ran). The link
  404s; the PR comment stays, because a Nostr event cannot be retracted by teardown.
- **Expiry** — a `ready`/`failed` row whose last build is older than `retention_hours` is
  removed and marked `expired`; it is not rebuilt for the same tip (a new revision or a manual
  build brings it back).
- **Concurrency** — at most `concurrency` builds run per repository at once (one process
  builds one preview at a time; a second pass that finds every slot held defers the build as
  `pending`).

The pass report gains a `previews` object (`built`, `failed`, `deferred`, `removed`,
`expired`, and `would_*` in a dry run) and a `previews:` line when anything happened. A
failed build is a report note, not a pass error: a broken PR build must not make the bridge
exit non-zero every ten minutes.

A build runs inside the sync pass. Keep `builds_per_pass × timeout_s` under the pass unit's
`TimeoutStartSec` (300 s in the shipped template, so the defaults are two 120 s builds); a
longer build budget belongs with a longer unit timeout. A pass killed mid-build leaves a
`building` row; the next pass treats it as due and rebuilds.

## Build isolation

A preview build is untrusted code (a PR tip), so it gets nothing it does not need:

- **Snapshot, not checkout.** `git fetch origin <branch>` (only when the tip is not already an
  object), `git archive <tip>` streamed into a fresh `work/` directory. `git archive` leaves a
  submodule entry as an empty directory, so each submodule's pinned commit is extracted into
  its place: from the checkout's `.git/modules` object store when that commit is already
  there, otherwise fetched from the url `.gitmodules` names over `https`/`http`/`ssh`/`git`
  (or an scp-style remote) when `network` allows. A `file://` url or local path is refused
  because extraction runs on the host outside the sandbox; a submodule that cannot be
  resolved fails the snapshot loudly rather than handing the build a tree with a missing
  theme. The live checkout, its hooks, its config and its working tree are never the build's
  `cwd`; escaping archive paths are refused and symlinks that leave the snapshot are skipped.
- **Explicit environment.** Nothing is inherited from the gateway process: `PATH`, `LANG`/
  `LC_ALL`, `CI=true`, and disposable `HOME`/`TMPDIR`/`XDG_CACHE_HOME` under the build's own
  temp area, plus whatever the operator wrote under `env:`. No identity, review key, config
  path or store path is passed.
- **Bubblewrap by default.** The build runs in a mount namespace with only `/usr`, `/bin`,
  `/lib*`, a short list of `/etc` files needed for DNS/TLS, the PATH tool directories (so
  `node`/`npm`/`pnpm` resolve) and the snapshot at `/work`; `/home` and `/tmp` are empty
  tmpfs mounts, so the gateway checkout, config, state DB, school/family data and the live
  checkout are not readable. `/etc/hermes-nostr-gateway` is not mounted. `network: false`
  adds `--unshare-net`.
- **Bounded.** Hard timeout with process-group kill; log output capped and drained; snapshot
  size capped; output size measured before it is moved into place; the output root must hold a
  non-empty `index.html` (a build that writes no page, or only zero-byte pages, fails instead
  of reporting `ready`); symlinks in the built output that escape the output directory are
  refused; the snapshot is deleted after every attempt (success or failure).

If `bwrap` is not installed, a build fails with an error naming the dependency rather than
silently running with less isolation. `sandbox: none` is an explicit opt-out and should only
be used where the host cannot run bubblewrap and the operator accepts the risk.

The output directory is moved atomically into `previews/<repo>/<pr-short>/out/` and served
only while the row is `ready`; the build never writes into the gateway tree or the live
checkout.

## Serving

`hng preview serve` reads the `previews` table and serves static files from the matching
ready row's `out/` directory. Ship it with `deploy/hermes-nostr-gateway-preview.service` (one
process, loopback listener, `ProtectHome=read-only` with the state directory writable for
the store):

```sh
sudo install -m 0644 deploy/hermes-nostr-gateway-preview.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hermes-nostr-gateway-preview
```

A reverse proxy on the preview hostname forwards to `127.0.0.1:8477`; the proxy should
preserve the path (`handle /mastery/*` style) or strip it, both are matched. TLS terminates
at the proxy, which is also where a network restriction (VPN, IP allowlist, SSO) can be
added on top of the capability URL.

## CLI

```sh
hng preview build <pr> --repository <name>   # or --channel <conversation>; rebuilds and comments
hng preview inspect <pr> --repository <name> # status, tip, URL only while ready, log tail
hng preview clean <pr> --repository <name>   # remove files, mark removed
hng preview list [--status ready] [--json]   # every stored preview
hng preview serve [--listen 127.0.0.1:8477]  # the static server
```

`<pr>` is the PR event id, its nevent, or a unique hex prefix (eight characters usually).
`build` is a manual retry/debug action: it bypasses the automatic failure no-retry rule and
builds even if the preview was expired or removed, but refuses a merged/closed/declined PR
unless `--force` is passed, and comments on the card unless `--no-announce` is given. Build
failure exits 1 and prints the error and log tail.

## State

`previews` in the gateway store, one row per `(repo, pr_id)`:

`repo`, `pr_id`, `repo_name`, `branch`, `tip`, `status` (`pending`, `building`, `ready`,
`failed`, `removed`, `expired`), `token`, `url`/`url_path`/`rel_path` (written only while
`ready`; the path is `<pr-short>/<token>` with no tip), `dir`, `task_id`, `board`, `nevent`,
`subject`, `error`, `reason`, `log_tail`, `size_bytes`, `announced` (the last `tip:status`
commented on the card), `pr_announced` (the URL last commented on the PR root), `created_at`,
`updated_at`, `built_at`.

## Open questions, answered

- **URL shape:** path-based, `<public_url>/p/<pr>/<token>/` with no tip so the link is stable
  and its PR comment never has to be edited; a per-PR subdomain would need DNS/wildcard/cert
  plumbing for no benefit at this scale.
- **Access control:** an unguessable per-PR token in the path, loopback listener, and card
  and PR-comment posting. Network-level restrictions belong at the reverse proxy; a signed
  cookie or basic auth would add an account system the gateway does not otherwise have.
- **Review gate:** previews follow the existing author trust gate — trusted author,
  maintainer, `review-required` vouch, or `hng ngit answer --yes`. Maintainers get the link
  on the review card immediately; a stranger's PR builds nothing until authorised.
- **Dynamic previews:** not in this version; static output covers the stacked-PR web-app
  case and keeps the isolation surface small.
