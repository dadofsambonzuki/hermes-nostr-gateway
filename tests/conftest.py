"""Shared test setup: short sockets, and one owner for the bindings' process-global loop.

A Unix socket path is capped near 108 bytes. This box sets TMPDIR to a deep directory,
and pytest's per-test tmp_path then pushes the marmot tests' socket paths past the cap —
they fail with ENAMETOOLONG on a green tree. Redirect the temp base before pytest creates
any tmp_path directory.
"""
import os
import tempfile

import pytest

from hermes_nostr_gateway import sdkloop

#: The bridge's fixtures (a miniature board, its store, and a sync with every collaborator
#: injected) are shared with the security-review tests. Importing them here is what makes
#: them pytest fixtures for every module rather than one test file's private helpers.
from test_ngit import harness, home, store  # noqa: F401

if len(tempfile.gettempdir()) > 20:
    os.environ["TMPDIR"] = "/tmp"
    tempfile.tempdir = None

#: What the process looks like before any test runs: no binding, no home.
_BASELINE = (sdkloop.current(), sdkloop._HOME)


@pytest.fixture(autouse=True)
def _peer_memory_isolation(tmp_path, monkeypatch):
    """Keep the adapter's durable peer set out of this box's live state file.

    ``PeerMemory`` writes ``$HERMES_HOME/state/nostr-adapter-peers.json`` by default, and
    the adapter tests deliver frames from fake senders — without this, a test run would
    teach the live send guard that ``peer`` is an addressable destination. The environment
    fallback is the route a test can reach: inside Hermes the profile-scoped read answers
    first, and outside it (this suite) the adapter falls back to ``os.environ``.
    """
    monkeypatch.setenv("NOSTR_PEERS_FILE", str(tmp_path / "nostr-adapter-peers.json"))


@pytest.fixture(autouse=True)
def sdkloop_binding():
    """Own uniffi's process-global loop between tests: snapshot it, then put it back.

    `_UNIFFI_GLOBAL_EVENT_LOOP` and `sdkloop._HOME` are process-global, and a test that
    starts a pool or a gateway binds its own event loop and never unbinds it. The next
    test then inherits a loop that is already closed — which stays invisible until
    something signs on it from a Rust worker thread, where there is no running loop to
    fall back to. NIP-42 does exactly that, so the failure lands in a *neighbour*: in a
    full run `test_nip42_auth.py` inherited state from tests it has nothing to do with.

    So the binding is owned here rather than by the tests that move it (a fixture, not a
    per-test patch): every test starts from the binding the process had before any test
    ran, and hands it back the same way. `test_binding_isolation.py` proves a leak no
    longer crosses a test boundary, so deleting this fixture fails loudly instead of
    quietly re-introducing the flake.
    """
    if sdkloop.current() is not _BASELINE[0] or sdkloop._HOME is not _BASELINE[1]:
        raise AssertionError(
            "the bindings' loop was left behind by the previous test: "
            f"{sdkloop.current()!r}, home {sdkloop._HOME!r} — a test may move the binding "
            "while it runs but must not hand a loop to the next one")
    try:
        yield
    finally:
        sdkloop._HOME = _BASELINE[1]
        sdkloop._set(_BASELINE[0])  # exact restore: `restore()` substitutes home
