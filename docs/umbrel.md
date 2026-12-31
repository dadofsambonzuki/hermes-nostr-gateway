# The Umbrel app

`umbrel/hermes-nostr-gateway/` is the official App Store package for the gateway. It is kept
in this repository — not only in a pull request to `getumbrel/umbrel-apps` — because the
package encodes two facts about this code that must change with it: the socket path the
Hermes plugin uses, and the policy a fresh install starts with. `tests/test_umbrel_package.py`
pins both.

`umbrel/README.md` is the submission runbook. This file is the design.

## One app, one dependency, no second Hermes

The package depends on the `hermes-agent` app (`dependencies: [hermes-agent]` in
`umbrel-app.yml`), which is already in the App Store. It does **not** bundle a Hermes of its
own: the Hermes Agent app is where the owner's agents, chats and models live, and a second
Hermes beside it would be a second set of chats for the same person to keep straight
(Murmur bundles its own because Murmur *is* a chat face; this app is a transport).

The dependency is load-bearing in both directions:

* Umbrel installs or requires Hermes Agent first, and sources its `exports.sh` before this
  app's environment is finalised.
* The package mounts Hermes's data folder (`/opt/data` in the Hermes container) at
  `/hermes-agent` in both of its own services, and writes its control socket to
  `/hermes-agent/.local/state/hermes-nostr-gateway/gateway.sock`.

That path is not arbitrary. The Hermes plugin's default socket is
`~/.local/state/hermes-nostr-gateway/gateway.sock` (`DEFAULT_SOCKET` in
`integrations/hermes-plugin/adapter.py`), and the Hermes container runs with `HOME=/opt/data`
(upstream's `useradd -d /opt/data`, and `docker/main-wrapper.sh` exports the same). So the
plugin — installed from Hermes's own plugin catalog, **not** written into Hermes by this
package — connects to the daemon with no path typed anywhere. The user's only Hermes step is
installing and enabling the Nostr plugin from its plugin catalog (Hermes Market → Plugins);
the gateway's page says whether that has happened (it looks for `plugins/nostr/plugin.yaml`
or `adapter.py` in Hermes's folder, mounted read-only in the web service).

The socket stays a Unix socket — the daemon has no network listener and checks peers with
`SO_PEERCRED` — and it still works across the two containers because both run as uid 1000
(the gateway image's `gateway` user is 1000; umbrelOS remaps Hermes's `hermes` user to
1000). The daemon creates the socket `0600`; its peer is the Hermes process at the same uid.

### Where Hermes's data folder path comes from

`hermes-agent/exports.sh` exported only the Webapp key. This package needs the data folder
itself, and hard-coding `${UMBREL_ROOT}/app-data/hermes-agent/data/hermes` would break the
moment the owner moves the Hermes app's data to another disk (umbrelOS 2's `dataRoot:
data` relocation). So the submission PR adds one export to `hermes-agent/exports.sh`
(`umbrel/hermes-agent-data-dir.patch`):

```sh
export APP_HERMES_AGENT_DATA_DIR="${EXPORTS_APP_DATA_DIR}/hermes"
```

`namecoin/exports.sh` exports `APP_NAMECOIN_DATA_DIR` the same way; dependent apps mount
`${APP_*_DATA_DIR}` read-only across the store (e.g. `${APP_BITCOIN_DATA_DIR}:/bitcoin:ro`).
This is the one shared change the submission carries.

## The browser face is `hng web`, in its own process

The App Store requires an app to open in a browser, and an Umbrel owner has no shell. The
daemon deliberately has no HTTP listener, so the package runs a second service from the
same image:

```
app_proxy → web   (hng web --listen 0.0.0.0:8099; HTTP Basic auth from APP_PASSWORD)
             gateway (hng serve)
```

`hng web` (`src/hermes_nostr_gateway/status_page.py`) serves one page and one JSON route.
When `HNG_WEB_PASSWORD` is set — the package always sets it, from Umbrel's per-install
`APP_PASSWORD` — every route requires HTTP Basic auth first, with the manifest's
`defaultUsername` (`admin`) and that password (which `deterministicPassword: true` makes
Umbrel show the owner):

* `GET /` — the same `health` frame `hng health --json` prints (verdict, summary, per-plane
  and per-relay verdicts), the gateway's own npub, whether Hermes has the Nostr plugin, and
  the operator npubs;
* `GET /health.json` — that frame for a script or monitor (same credentials);
* `POST /setup` — the one write: the operator npubs, saved into `groups.operator` in the
  shipped config.

Why a separate process rather than a route on the daemon: the daemon's only client is the
adapter on a local socket, and adding a TCP listener to it would widen the thing that holds
the identity key and the relays. `hng web` builds no Gateway and starts no relay worker; it
asks the daemon's socket for its health frame (falling back to the store's history labelled
`daemon: false`), reads the config, and writes only `groups.operator`. It never renders the
identity secret or the rest of the config.

**The page authenticates itself, and why it has to.** Umbrel's app gateway login only
covers browser traffic through the host gateway: umbreld puts every installed app on the
shared `umbrel_main_network`, so any peer app container can reach
`hermes-nostr-gateway_web_1:8099` directly. The setting this page edits is the gateway's
own trust boundary — only the operator npubs it lists may send instructions to the agent —
and a per-process CSRF token is not a credential (`GET /` hands it to whoever asks). So the
package passes Umbrel's per-install `APP_PASSWORD` as `HNG_WEB_PASSWORD` and `hng web`
enforces HTTP Basic auth (constant-time compare; 401 with `WWW-Authenticate` before any
route) on top of the CSRF token, following the App Store standard's "treat the shared
Docker network as untrusted". With `HNG_WEB_PASSWORD` unset — a plain local `hng web`,
bound to loopback by default — the page is open as before. The daemon still reads policy at
startup, so a save is followed by "restart the app" rather than pretending to hot-reload.

## Identity: generated once, in the data volume

The daemon refuses to start without a key, and an official package cannot ask an owner to
run `hng` to make one. `hooks/pre-start` generates a 32-byte Nostr key on first start into
`${APP_DATA_DIR}/data/gateway/identity/secret.json` (mode 0600, never printed) and leaves it
alone afterwards — it is the app's identity across restarts, updates and backups. It is not
derived from `APP_SEED`: Umbrel's `derive_entropy` values are for local app secrets, not for
cryptocurrency keys, and this is a real signing key.

The shipped `data/gateway/config.yaml` is seeded on install the same way `nostr-relay` seeds
its `config.toml`: state paths under `/var/lib/hermes-nostr-gateway` (the volume),
`socket:` at the Hermes-side path above, three public relays, `groups.operator: []`, and the
first-match policy set from `config.example.yaml` (stranger refusal first, then operator DMs,
mentions and reactions). A fresh install therefore refuses everyone until the owner adds
their npub on the page — the safe direction.

## What is still open

The package is complete but cannot be submitted until a public, multi-architecture image
exists. The repository's `Dockerfile` builds one architecture from the environment it runs
on, and the patched `nostr-sdk` wheel it pins is published only for `x86_64`; the App Store
lint requires a manifest for `linux/amd64` and `linux/arm64` and refuses a digest-less tag.
`umbrel/README.md` lists the exact steps (and the two values — image digest and PR URL —
that exist only at submission). Until then, the package's own tests prove what can be
proven without a registry or an Umbrel: manifest shape, compose wiring, policy, hook, and
the agreement between the shipped config's socket and the Hermes plugin's default.
