# Umbrel app package

This directory is the source of the official Umbrel App Store package for the gateway.

```
umbrel/
├── hermes-nostr-gateway/      the package — exactly the folder a pull request to
│   ├── umbrel-app.yml         getumbrel/umbrel-apps adds at its top level
│   ├── docker-compose.yml
│   ├── hooks/pre-start
│   └── data/gateway/config.yaml
└── hermes-agent-data-dir.patch   the one-line change to hermes-agent's exports.sh that
                                  the same pull request carries (it exports the data
                                  folder dependent apps mount)
```

The design — why the app depends on `hermes-agent`, where the socket lives, why `hng web`
is a separate service — is in [`docs/umbrel.md`](../docs/umbrel.md).

## What the app does

* `gateway` runs `hng serve` from the repository's own image, with its state under
  `${APP_DATA_DIR}/data/gateway` and a Nostr identity generated on first start
  (`hooks/pre-start`).
* `web` runs `hng web` and is what `app_proxy` opens: the status and setup page. It shows
  the gateway's npub, relay and plane health, whether Hermes Agent has the Nostr plugin,
  and the one editable setting — the operator npubs (`groups.operator`). It also enforces
  its own HTTP Basic login on every route — username `admin`, password the per-install
  `APP_PASSWORD` Umbrel shows in the app's details (`deterministicPassword: true`) — so it
  is guarded independently of `app_proxy` on Umbrel's shared Docker network.
* Hermes Agent's data folder (`/opt/data` in its container) is mounted at `/hermes-agent`
  and the socket is written where the Nostr plugin looks by default:
  `~/.local/state/hermes-nostr-gateway/gateway.sock`. Both containers run as 1000:1000,
  so the socket's `SO_PEERCRED` check passes. The plugin itself is installed from
  Hermes's own plugin catalog in the Hermes Agent app — the package never writes into
  Hermes's plugin tree.
* The manifest declares `dependencies: [hermes-agent]`, so Umbrel installs or requires the
  Hermes Agent app first and sources its exports before the gateway's own.

## Before the store pull request

Two values cannot exist in this repository and are filled at submission — they are the
only findings `npm run lint:apps -- hermes-nostr-gateway --check-images` reports against
the package as committed:

1. **The image digest.** `docker-compose.yml` names the image by tag
   (`ghcr.io/dadofsambonzuki/hermes-nostr-gateway:0.1.0`); the App Store requires
   `tag@sha256:<digest>` from a public registry, with a manifest for both `linux/amd64`
   and `linux/arm64`.
2. **`submission:`** in `umbrel-app.yml` — the pull-request URL, known only once the
   pull request exists.

The image itself is not published anywhere yet (the repository ships a `Dockerfile`, not a
registry image). **The arm64 half is the real blocker:** the pinned `nostr-sdk` wheel is
built from the patched fork and only the `linux_x86_64` wheel is published
(`dadofsambonzuki/nostr-sdk-ffi` release `wheel-0.45.1-nip44v2`). The Dockerfile's build
assertion — that `nip44_v2_conversation_key` is present — refuses the PyPI release, so an
arm64 image needs that wheel built for `aarch64` first. Until it is, only the amd64
image can be built, and the App Store's multi-architecture lint will refuse it.

## Submission runbook

From a clone of this repository, with `gh` authenticated as the maintainer:

```sh
# 1. Build and push the image for both architectures (needs buildx + registry login).
#    Today this needs the aarch64 wheel above; on an x86_64-only registry push, skip
#    linux/arm64 and expect the App Store lint to refuse the image.
docker buildx build --platform linux/amd64,linux/arm64 \
  -t ghcr.io/dadofsambonzuki/hermes-nostr-gateway:0.1.0 --push .

# 2. Read the multi-arch index digest back.
docker buildx imagetools inspect ghcr.io/dadofsambonzuki/hermes-nostr-gateway:0.1.0
#    -> Digest: sha256:<digest>

# 3. Fork getumbrel/umbrel-apps, copy the package in, apply the Hermes Agent export and
#    pin the digest.
gh repo fork getumbrel/umbrel-apps --clone && cd umbrel-apps
cp -r <this-repo>/umbrel/hermes-nostr-gateway .
git apply <this-repo>/umbrel/hermes-agent-data-dir.patch
sed -i 's|hermes-nostr-gateway:0.1.0|hermes-nostr-gateway:0.1.0@sha256:<digest>|g' \
  hermes-nostr-gateway/docker-compose.yml

# 4. Lint it the way the App Store does (needs Node).
npm install
npm run lint:apps -- hermes-nostr-gateway --check-images
#    -> 0 errors; until step 5, one error remains: manifest.submission

# 5. Open the pull request, then set submission to its URL in a follow-up commit.
git checkout -b add-hermes-nostr-gateway
git add hermes-nostr-gateway hermes-agent/exports.sh
git commit -m 'Add Hermes Nostr Gateway'
git push -u origin add-hermes-nostr-gateway
gh pr create --title 'Add Hermes Nostr Gateway' --body-file <pr-body.md>
#    after the PR exists:
sed -i 's|^submission: ""$|submission: <PR URL>|' hermes-nostr-gateway/umbrel-app.yml
git commit -am 'Set submission URL' && git push
```

Before opening the pull request, read the app on a real Umbrel (`umbrel-test-app` in the
App Store repository's `.agents/skills`): install it beside Hermes Agent, open the page,
add an npub, restart, install the Nostr plugin in Hermes Agent, DM the gateway's npub and
confirm the agent answers; then restart the app and confirm the identity and operator
list survived.

## Pull-request body (draft)

> **Add Hermes Nostr Gateway** — app id `hermes-nostr-gateway`, version `0.1.0`.
>
> Hermes Nostr Gateway gives Hermes Agent a Nostr address: DMs, mentions and replies
> addressed to it arrive in Hermes as chats, with a policy that refuses anyone the owner
> has not listed. It depends on the existing `hermes-agent` app; `hermes-agent/exports.sh`
> gains one export (its data folder) so the gateway can put its Unix socket where Hermes's
> Nostr plugin looks by default.
>
> - **Upstream:** https://github.com/dadofsambonzuki/hermes-nostr-gateway (maintainer: the
>   submitter; this is the app's own repository, proposing its package).
> - **Image:** `ghcr.io/dadofsambonzuki/hermes-nostr-gateway:0.1.0@sha256:<digest>`, built
>   from the repository's `Dockerfile` for linux/amd64 and linux/arm64.
> - **How it opens:** `app_proxy` → `web` (`hng web`), a status and setup page: health
>   verdict, the gateway's npub, Hermes plugin state, relay/plane tables, and a form for
>   the operator npubs. The page also requires HTTP Basic auth (`admin` and the per-install
>   `APP_PASSWORD` Umbrel displays, via `deterministicPassword: true`), so it is guarded
>   independently of `app_proxy` on the shared Docker network.
> - **Dependency contract:** the gateway mounts `${APP_HERMES_AGENT_DATA_DIR}` (exported
>   by the `hermes-agent/exports.sh` change) at `/hermes-agent` and writes its control
>   socket to `~/.local/state/hermes-nostr-gateway/gateway.sock` inside Hermes's home, the
>   Nostr plugin's default path. Hermes's folder is mounted read-only in the web service.
> - **Permissions:** none. No host mounts, no Docker socket, no privileged mode; the
>   only host path in compose is the dependency's exported data folder.
> - **State:** `${APP_DATA_DIR}/data/gateway` (config, identity, store, media cache).
> - **Testing:** package tests in the app repository
>   (`tests/test_umbrel_package.py`, `tests/test_status_page.py`); `npm run lint:apps --
>   hermes-nostr-gateway --check-images` clean; installed and exercised on an Umbrel.

## What is verified here and what is not

Verified in the repository's test suite (`tests/test_umbrel_package.py`): the manifest
fields the App Store lint requires, the dependency, the compose wiring and mounts, the
shipped config's agreement with the adapter's default socket path and the daemon's own
policy engine, and the pre-start hook (syntax, identity generated once and valid, socket
directory created). `hng web` is covered by `tests/test_status_page.py` and was run
against a live `hng serve`.

Not verified: an actual image build (nothing is published), the App Store linter with
`--check-images`, and an install on a real Umbrel — those are the runbook's steps.
