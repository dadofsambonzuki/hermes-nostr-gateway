"""PR preview environments for ngit repositories: build a tip, serve it privately.

A preview is a disposable build of one PR tip into a static directory, served at a stable
per-PR path naming the PR and an unguessable capability token -- no tip:

    <public_url>/p/<pr-short>/<token>/

The lifecycle belongs to the ngit bridge (`ngit_pass` calls `PreviewManager`): an eligible
PR whose tip has no successful build is built, a new revision rebuilds in place at the same
URL (the directory is swapped), a close or merge retires it, and an old preview expires
after `retention_hours`. Only a `ready` row is served: a failed build clears its output and
advertises no URL.

Isolation is not optional. The build runs on a `git archive` snapshot (submodule contents
resolved into it) in a dedicated directory, never in the live checkout; its environment is
an explicit allowlist rather than the gateway's (no identity, no review key, no config); and
by default it runs inside a bubblewrap mount namespace in which the home directory, the
gateway tree and the store do not exist. A build that leaves no non-empty `index.html` is a
failure, not a `ready` preview. A successful build is announced on the PR's kanban card and
-- once per PR, on the first ready build -- as a NIP-22 kind-1111 comment on the PR root
signed by the gateway identity. The URL carries no tip so that comment, which a Nostr event
cannot edit, stays the PR's permanent link while a revision rebuilds what the link serves.
Failures stay on the card.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import posixpath
import re
import secrets
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

from .ngit_config import PreviewConfig
from .store import Store

log = logging.getLogger("hng.previews")

#: Where preview snapshots and output live when `ngit.previews_root` is not set. It sits in
#: the daemon's state directory, which its systemd unit already allows the woken passes to
#: write (`ReadWritePaths`).
DEFAULT_PREVIEWS_ROOT = "~/.local/state/hermes-nostr-gateway/previews"

#: Loopback only by default: the capability URL is the access control, and a reverse proxy
#: (or a tunnel) is what puts it on a real hostname.
DEFAULT_PREVIEWS_LISTEN = "127.0.0.1:8477"

#: The states a preview row moves through. Only `ready` is served by `preview_server`.
PENDING = "pending"
BUILDING = "building"
READY = "ready"
FAILED = "failed"
REMOVED = "removed"
EXPIRED = "expired"

_STATUSES = (PENDING, BUILDING, READY, FAILED, REMOVED, EXPIRED)

_OID = re.compile(r"^[0-9a-f]{40}$")
_SLUG_BAD = re.compile(r"[^A-Za-z0-9._-]+")

#: Submodule transports a snapshot may fetch over. `.gitmodules` comes from the PR and
#: snapshot extraction runs on the host outside the build sandbox, so only network git
#: transports are fetched: a `file://` URL, absolute path or remote helper (`ext::`) would
#: copy another repository on this host into the build.
_SUBMODULE_SCHEMES = ("https", "http", "ssh", "git")
_SUBMODULE_MAX_DEPTH = 5


class PreviewError(RuntimeError):
    """A preview step failed for a reason a person reads in one line."""


@dataclass(frozen=True)
class BuildResult:
    """What one build attempt did."""

    ok: bool
    status: str
    pr_id: str = ""
    tip: str = ""
    url: str = ""
    error: str = ""
    log_tail: str = ""
    size_bytes: int = 0
    duration_s: float = 0.0
    deferred: bool = False


def previews_root(value: str = "") -> Path:
    """The configured preview directory, or the gateway state directory's default."""
    text = str(value or "").strip() or DEFAULT_PREVIEWS_ROOT
    return Path(os.path.expanduser(text))


def parse_listen(value: str = "") -> tuple[str, int]:
    """`host:port` for `hng preview serve`; loopback by default."""
    text = str(value or "").strip() or DEFAULT_PREVIEWS_LISTEN
    host, sep, port_text = text.rpartition(":")
    if not sep or not host:
        raise PreviewError(f"previews_listen must be host:port, got {text!r}")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise PreviewError(f"previews_listen port is not a number: {text!r}") from exc
    if not (0 <= port <= 65535):
        raise PreviewError(f"previews_listen port is outside 0..65535: {text!r}")
    return host.strip("[]"), port


def safe_slug(value: str) -> str:
    """One path segment for a repository name: no separators, no `..`."""
    text = _SLUG_BAD.sub("-", str(value or "").strip()).strip("-.") or "preview"
    return text[:64]


def preview_id(pr_id: str) -> str:
    """The short PR identity used in paths: the first eight hex characters of its root."""
    text = str(pr_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8,64}", text):
        raise PreviewError(f"PR id {pr_id!r} is not a hex event id")
    return text[:8]


def preview_urls(config: PreviewConfig, pr_id: str, token: str) -> tuple[str, str, str]:
    """(full URL, URL path, proxy-stripped path) for one PR's preview.

    The path is the PR and its token, with no tip: the link is stable for the PR's life so
    the comment posted on the PR never has to be edited -- a Nostr event is immutable -- and a
    revision silently rebuilds what the same URL serves instead. The token is the unguessable
    part; `access: none` omits it only when the operator has said the content is public. The
    tip stays in the row as the record of what is built.
    """
    short = preview_id(pr_id)
    rel = f"p/{short}"
    if config.access == "token":
        rel += f"/{token}"
    base = config.public_url.rstrip("/")
    url = f"{base}/{rel}/"
    return url, urlsplit(url).path, rel


# -- getting the tip's files --------------------------------------------------


def _run_git(args: list[str], *, timeout: float = 120.0,
             env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(["git", *args], capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        raise PreviewError("git could not be run: it is not on PATH") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise PreviewError(f"git {args[0] if args else ''} could not run: {exc}") from exc


def _git(repo: Path, args: list[str], *, timeout: float = 120.0) -> subprocess.CompletedProcess[bytes]:
    return _run_git(["-C", str(repo), *args], timeout=timeout)


def _has_commit(repo: Path, tip: str) -> bool:
    done = _git(repo, ["cat-file", "-e", f"{tip}^{{commit}}"], timeout=30)
    return done.returncode == 0


def _has_commit_in(git_dir: Path, sha: str) -> bool:
    done = _run_git(["--git-dir", str(git_dir), "cat-file", "-e", f"{sha}^{{commit}}"],
                    timeout=30)
    return done.returncode == 0


def fetch_commit(repo: Path, tip: str, branch: str = "", *, timeout: float = 120.0) -> str:
    """Make `tip` an object in `repo`, fetching the PR branch from origin if needed.

    The event's `c` tag is the tip a reviewer saw; the branch head on the server may have
    moved or been deleted, so a fetched commit is only accepted when it is the exact tip.
    """
    tip = str(tip or "").strip().lower()
    if not _OID.match(tip):
        raise PreviewError(f"tip {tip!r} is not a full 40-character commit id")
    if _has_commit(repo, tip):
        return tip
    name = str(branch or "").strip()
    refs: list[str] = []
    if name:
        refs += [name, f"refs/heads/{name}"]
        if not name.startswith("pr/"):
            refs += [f"pr/{name}", f"refs/heads/pr/{name}"]
    # Ask for the branch by its published ref; a bare fetch of the commit id is the last
    # resort for a server that refuses branch refs.
    refs = list(dict.fromkeys(ref for ref in refs if ref))
    errors: list[str] = []
    for ref in refs:
        done = _git(repo, ["fetch", "--no-tags", "--quiet", "origin", ref], timeout=timeout)
        if done.returncode != 0:
            text = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip()
            errors.append(f"{ref}: {text.splitlines()[-1] if text else 'failed'}")
            continue
        if _has_commit(repo, tip):
            return tip
        head = _git(repo, ["rev-parse", "FETCH_HEAD"], timeout=30)
        got = (head.stdout or b"").decode("ascii", "replace").strip()
        errors.append(f"{ref}: fetched {got[:12] or 'nothing'}, not the tip {tip[:12]}")
    done = _git(repo, ["fetch", "--no-tags", "--quiet", "origin", tip], timeout=timeout)
    if done.returncode == 0 and _has_commit(repo, tip):
        return tip
    why = "; ".join(errors[-2:]) or "no branch was named"
    raise PreviewError(
        f"commit {tip[:12]} is not in the checkout and could not be fetched from origin"
        f" ({why})")


def _archive_into(git_args: list[str], tree_ish: str, dest: Path, *, total: int,
                  max_bytes: int, what: str) -> int:
    """Stream `git archive <tree_ish>` into `dest`; return the new snapshot byte total.

    Only regular files and directories plus relative, non-escaping symlinks are extracted: a
    PR cannot plant an entry that writes outside the snapshot before the build even starts.
    """
    try:
        proc = subprocess.Popen(
            ["git", *git_args, "archive", "--format=tar", tree_ish],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise PreviewError(f"{what} could not start: {exc}") from exc
    err = b""
    try:
        assert proc.stdout is not None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
                for member in archive:
                    raw = str(member.name or "").replace("\\", "/")
                    pure = PurePosixPath(raw)
                    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
                        raise PreviewError(
                            f"snapshot entry escapes the build directory: {raw!r}")
                    target = dest.joinpath(*pure.parts)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if member.issym():
                        link = str(member.linkname or "")
                        joined = posixpath.normpath(
                            posixpath.join(pure.parent.as_posix(), link))
                        if (not link or link.startswith("/") or joined.startswith("../")
                                or joined == ".."):
                            log.warning("previews: skipping an escaping symlink in %s: %s",
                                        tree_ish[:12], raw)
                            continue
                        if target.exists() or target.is_symlink():
                            target.unlink()
                        os.symlink(link, target)
                        continue
                    if not (member.isfile() or member.islnk()):
                        continue
                    handle = archive.extractfile(member)
                    if handle is None:
                        continue
                    total += int(member.size or 0)
                    if total > max_bytes:
                        raise PreviewError(
                            f"the PR snapshot is over {max_bytes // (1024 * 1024)} MB")
                    mode = 0o755 if int(member.mode or 0) & 0o111 else 0o644
                    with open(target, "wb") as output:
                        shutil.copyfileobj(handle, output)
                        output.flush()
                    os.chmod(target, mode)
        except tarfile.TarError as exc:
            raise PreviewError(f"{what} produced no readable tar: {exc}") from exc
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            if proc.stderr is not None:
                err = proc.stderr.read()
                proc.stderr.close()
        except (OSError, ValueError):
            err = b""
        try:
            proc.wait(timeout=30)
        except (subprocess.SubprocessError, OSError):
            proc.kill()
            try:
                proc.wait(timeout=5)
            except (subprocess.SubprocessError, OSError):
                pass
    if proc.returncode != 0:
        text = (err or b"").decode("utf-8", "replace").strip()
        raise PreviewError(
            f"{what} failed ({proc.returncode}): {text[:200] or 'no output'}")
    return total


def _parse_gitmodules(text: str) -> dict[str, dict[str, str]]:
    """`path -> {name, url, branch}` from `git config --list` output for `.gitmodules`."""
    by_name: dict[str, dict[str, str]] = {}
    for line in str(text or "").splitlines():
        key, sep, value = line.partition("=")
        match = re.fullmatch(r"submodule\.(.+)\.(path|url|branch)", key.strip())
        if not sep or not match:
            continue
        name, field = match.group(1), match.group(2)
        by_name.setdefault(name, {"name": name})[field] = value.strip().strip('"')
    return {entry["path"]: entry for entry in by_name.values() if entry.get("path")}


def _gitmodules_at(git_args: list[str], tree_ish: str) -> dict[str, dict[str, str]]:
    """The `.gitmodules` mapping in `tree_ish`; empty when the tree has no such blob."""
    done = _run_git([*git_args, "config", "--blob", f"{tree_ish}:.gitmodules", "--list"],
                    timeout=30)
    if done.returncode != 0:
        return {}
    return _parse_gitmodules((done.stdout or b"").decode("utf-8", "replace"))


def _submodule_entries(git_args: list[str], tree_ish: str) -> list[tuple[str, str]]:
    """`(path, commit)` for every gitlink in the tree `tree_ish`."""
    done = _run_git([*git_args, "ls-tree", "-r", "-z", tree_ish])
    if done.returncode != 0:
        text = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip()
        raise PreviewError(
            f"git ls-tree {tree_ish[:12]} failed ({done.returncode}): "
            f"{text[:200] or 'no output'}")
    entries: list[tuple[str, str]] = []
    for record in (done.stdout or b"").split(b"\0"):
        if not record:
            continue
        meta, tab, raw_path = record.partition(b"\t")
        fields = meta.split()
        if not tab or len(fields) != 3 or fields[0] != b"160000":
            continue
        entries.append((raw_path.decode("utf-8", "replace"),
                        fields[2].decode("ascii", "replace")))
    return entries


def _resolve_submodule_url(base: str, url: str) -> str:
    """Resolve a `.gitmodules` url, resolving `./` and `../` against the superproject's.

    Follows git's rule: a url starting `../` removes the last path segment of `base` (so
    `../sibling.git` names a repository beside the superproject's), `./` appends to it.
    """
    text = str(url or "").strip()
    if not text or not text.startswith(("./", "../")):
        return text
    base = str(base or "").strip().rstrip("/")
    if not base:
        return ""
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/]*)(.*)$", base)
    if match:
        prefix, authority, path = match.group(1), match.group(2), match.group(3)
        while text.startswith(("./", "../")):
            if text.startswith("../"):
                text = text[3:]
                if "/" in path:
                    path = path.rsplit("/", 1)[0]
            else:
                text = text[2:]
        return f"{prefix}{authority}{path}/{text}"
    match = re.match(r"^([^/@:]+@[^/:]+):(.*)$", base)
    if match:
        prefix, path = match.group(1) + ":", match.group(2)
        while text.startswith(("./", "../")):
            if text.startswith("../"):
                text = text[3:]
                if "/" in path:
                    path = path.rsplit("/", 1)[0]
            else:
                text = text[2:]
        return f"{prefix}{path}/{text}" if path else f"{prefix}{text}"
    return ""


def _checked_submodule_url(url: str, *, path: str) -> str:
    """Refuse fetching a submodule over anything but a network git transport.

    Snapshot extraction runs on the host outside the build sandbox, so a `.gitmodules` url
    pointing at a local path, a `file://` url or a remote helper (`ext::`) would copy
    another repository on this host into the preview. Only git network transports are
    fetched, and the fetch runs with terminal prompts disabled.
    """
    text = str(url or "").strip()
    if not text or text.startswith("-"):
        raise PreviewError(f"submodule {path!r} has no usable url to fetch from")
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://", text)
    if match:
        if match.group(1).lower() in _SUBMODULE_SCHEMES:
            return text
        raise PreviewError(
            f"submodule {path!r} url {text!r} uses the {match.group(1)}:// transport; "
            f"preview snapshots only fetch {', '.join(_SUBMODULE_SCHEMES)} remotes")
    if re.fullmatch(r"[A-Za-z0-9._~-]+@[A-Za-z0-9._-]+:[^\s]+", text):
        return text
    raise PreviewError(
        f"submodule {path!r} url {text!r} is not a network git remote; preview snapshots "
        "do not read local paths or file:// urls")


class _SnapshotExtractor:
    """One tip's tree into a snapshot directory, including submodule contents.

    `git archive` leaves a gitlink as an empty directory. Each submodule's pinned commit is
    extracted from the checkout's own module object store when it is already there (no
    network), and otherwise fetched from the url `.gitmodules` names — only when the
    preview allows network and only over a network transport. A submodule that cannot be
    resolved fails the snapshot loudly: a tree with a missing hugo theme builds into
    zero-byte pages that still exit 0.
    """

    def __init__(self, repo: Path, dest: Path, *, max_bytes: int, network: bool):
        self.repo = Path(repo)
        self.dest = Path(dest)
        self.max_bytes = int(max_bytes)
        self.network = bool(network)
        self.total = 0
        self._temp: list[Path] = []

    def run(self, tip: str) -> int:
        self.dest.mkdir(parents=True, exist_ok=True)
        try:
            self.total = _archive_into(
                ["-C", str(self.repo)], tip, self.dest, total=self.total,
                max_bytes=self.max_bytes, what=f"git archive {tip[:12]}")
            self._submodules(["-C", str(self.repo)], tip, depth=0,
                             base_url=self._origin_url(), prefix=PurePosixPath(),
                             parent_git_dir=self._common_git_dir())
            return self.total
        finally:
            for path in self._temp:
                shutil.rmtree(path, ignore_errors=True)

    def _origin_url(self) -> str:
        done = _git(self.repo, ["config", "--get", "remote.origin.url"], timeout=30)
        if done.returncode != 0:
            return ""
        return (done.stdout or b"").decode("utf-8", "replace").strip()

    def _remote_url(self, git_args: list[str]) -> str:
        done = _run_git([*git_args, "config", "--get", "remote.origin.url"], timeout=30)
        if done.returncode != 0:
            return ""
        return (done.stdout or b"").decode("utf-8", "replace").strip()

    def _common_git_dir(self) -> Path | None:
        done = _git(self.repo, ["rev-parse", "--git-common-dir"], timeout=30)
        if done.returncode != 0:
            return None
        text = (done.stdout or b"").decode("utf-8", "replace").strip()
        if not text:
            return None
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = self.repo / candidate
        return candidate.resolve()

    def _local_module_dir(self, full: PurePosixPath, path: str, name: str, sha: str,
                          parent_git_dir: Path | None) -> Path | None:
        """A local git dir holding `sha`: the checkout's submodule store, if initialised.

        `full` is the module's path from the superproject root (so a nested module's
        checkout is found under its parent's checkout directory); its object store lives
        in the parent module's git dir at `modules/<name|path>`, not the superproject's.
        """
        candidates: list[Path] = []
        checkout = self.repo.joinpath(*full.parts)
        if (checkout / ".git").exists():
            done = _run_git(["-C", str(checkout), "rev-parse", "--absolute-git-dir"],
                            timeout=30)
            if done.returncode == 0:
                text = (done.stdout or b"").decode("utf-8", "replace").strip()
                if text:
                    candidates.append(Path(text))
        if parent_git_dir is not None:
            modules = (parent_git_dir / "modules").resolve()
            for key in dict.fromkeys((name, path)):
                if not key:
                    continue
                candidate = (modules / key).resolve()
                if candidate.is_relative_to(modules):
                    candidates.append(candidate)
        for candidate in candidates:
            if candidate.is_dir() and _has_commit_in(candidate, sha):
                return candidate
        return None

    def _fetch_module(self, path: str, url: str, sha: str, branch: str) -> Path:
        """Fetch `sha` from `url` into a throwaway bare repo; return its git dir."""
        work = Path(tempfile.mkdtemp(prefix=".submodule-", dir=str(self.dest.parent)))
        self._temp.append(work)
        git_dir = work / "git"
        _run_git(["init", "--quiet", "--bare", str(git_dir)], timeout=30)
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        attempts: list[str] = []
        tries: list[tuple[str, list[str]]] = [
            (f"commit {sha[:12]}", ["fetch", "--no-tags", "--quiet", "--depth", "1", url, sha]),
        ]
        if branch:
            tries.append((f"branch {branch}", [
                "fetch", "--no-tags", "--quiet", "--depth", "1", url,
                f"refs/heads/{branch}:refs/heads/{branch}"]))
        tries.append(("all branches", [
            "fetch", "--no-tags", "--quiet", url, "+refs/heads/*:refs/heads/*"]))
        for label, args in tries:
            try:
                done = _run_git(["--git-dir", str(git_dir), *args], timeout=120.0, env=env)
            except PreviewError as exc:
                attempts.append(f"{label}: {exc}")
                break
            if done.returncode == 0 and _has_commit_in(git_dir, sha):
                return git_dir
            text = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip()
            attempts.append(f"{label}: {text.splitlines()[-1] if text else 'failed'}")
        raise PreviewError(
            f"submodule {path!r} at {sha[:12]} could not be fetched from {url} "
            f"({'; '.join(attempts[-2:]) or 'no attempt succeeded'})")

    def _submodules(self, git_args: list[str], tree_ish: str, *, depth: int,
                    base_url: str, prefix: PurePosixPath,
                    parent_git_dir: Path | None) -> None:
        entries = _submodule_entries(git_args, tree_ish)
        if not entries:
            return
        if depth >= _SUBMODULE_MAX_DEPTH:
            names = ", ".join(path for path, _sha in entries)
            raise PreviewError(
                f"submodules nested more than {_SUBMODULE_MAX_DEPTH} deep: {names}")
        modules = _gitmodules_at(git_args, tree_ish)
        for path, sha in entries:
            pure = PurePosixPath(path)
            if pure.is_absolute() or ".." in pure.parts or not pure.parts:
                raise PreviewError(f"submodule path escapes the build directory: {path!r}")
            full = prefix / pure
            label = full.as_posix()
            info = modules.get(path, {})
            name = str(info.get("name") or path)
            url = _resolve_submodule_url(base_url, str(info.get("url") or ""))
            module_dir = self._local_module_dir(full, path, name, sha, parent_git_dir)
            if module_dir is None:
                if not url:
                    raise PreviewError(
                        f"submodule {label!r} at {sha[:12]} has no url in .gitmodules and "
                        "its commit is not in the checkout's module store")
                if not self.network:
                    raise PreviewError(
                        f"submodule {label!r} at {sha[:12]} is not in the checkout's module "
                        f"store and needs a fetch from {url}, but network is disabled for "
                        "preview builds")
                url = _checked_submodule_url(url, path=label)
                module_dir = self._fetch_module(label, url, sha,
                                                str(info.get("branch") or ""))
            module_args = ["--git-dir", str(module_dir)]
            target = self.dest.joinpath(*full.parts)
            target.mkdir(parents=True, exist_ok=True)
            self.total = _archive_into(
                module_args, sha, target, total=self.total, max_bytes=self.max_bytes,
                what=f"submodule {label} ({sha[:12]})")
            nested_base = self._remote_url(module_args) or url
            self._submodules(module_args, sha, depth=depth + 1, base_url=nested_base,
                             prefix=full, parent_git_dir=module_dir)


def extract_snapshot(repo: Path, tip: str, dest: Path, *, max_bytes: int,
                     network: bool = True) -> int:
    """Extract the committed tree of `tip` into an empty `dest`; return bytes written.

    `git archive` reads the object graph and never touches the working tree or hooks, and
    leaves each submodule entry as an empty directory: submodule contents are extracted
    after it (from the checkout's module store when present, else fetched when `network`
    allows). `network` is the same switch as the build sandbox's network.
    """
    return _SnapshotExtractor(repo, dest, max_bytes=max_bytes, network=network).run(tip)


# -- running the build --------------------------------------------------------


def _path_entries() -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for entry in os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin").split(":"):
        text = entry.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        path = Path(os.path.expanduser(text))
        if path.is_dir():
            out.append(path)
    return out


def _tool_root(path: Path) -> Path | None:
    """The tool directory a `~/.hermes/tools/<tool>/bin` PATH entry belongs to.

    Binding the tool root (not only its `bin`) is what keeps `npm`'s symlink into `lib/`
    resolvable inside the sandbox.
    """
    parts = path.parts
    if ".hermes" in parts and "tools" in parts:
        index = parts.index("tools")
        if index + 1 < len(parts):
            return Path(*parts[:index + 2])
    return None


def _home_bind_source(entry: Path) -> Path | None:
    """The read-only source to expose from a PATH directory inside the home tree.

    A build needs the tool directories on PATH (`node`, `npm`, `pnpm`, a language bin), not
    the operator's home. A PATH entry that is the home directory itself, an ancestor of it,
    or an unrelated directory is skipped rather than mounted; only a `.hermes/tools` tool
    root or a directory literally named `bin` is exposed.
    """
    try:
        home = Path.home().resolve()
        resolved = entry.resolve()
    except OSError:
        return None
    if resolved == home or home.is_relative_to(resolved):
        return None
    tool = _tool_root(resolved)
    if tool is not None and tool.is_relative_to(home):
        return tool
    if resolved.name == "bin":
        return resolved
    return None


def build_environment(config: PreviewConfig, *, home: Path, tmp: Path,
                      cache: Path) -> dict[str, str]:
    """The only environment a build sees: explicit, minimal, no inherited variables."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "XDG_CACHE_HOME": str(cache),
        "CI": "true",
    }
    env.update(config.environment())
    return env


def _sandbox_command(config: PreviewConfig, work: Path) -> tuple[list[str], dict[str, str]]:
    """The argv and process environment that runs `config.command` on the snapshot."""
    if config.sandbox == "none":
        home = work / ".home"
        tmp = work / ".tmp"
        cache = work / ".cache"
        for directory in (home, tmp, cache):
            directory.mkdir(parents=True, exist_ok=True)
        env = build_environment(config, home=home, tmp=tmp, cache=cache)
        return ["/bin/sh", "-c", config.command], env

    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise PreviewError(
            "bubblewrap (bwrap) is not installed: preview builds need it so the gateway's "
            "files are not reachable from the build. Install bubblewrap, or set "
            "ngit.previews.<repo>.sandbox: none only if you accept that risk")
    inner_home = Path("/tmp/home")
    env = build_environment(config, home=inner_home, tmp=Path("/tmp"),
                            cache=Path("/tmp/.cache"))
    argv: list[str] = [
        bwrap, "--die-with-parent", "--unshare-pid", "--unshare-uts", "--unshare-ipc",
        "--proc", "/proc", "--dev", "/dev",
    ]
    if not config.network:
        argv.append("--unshare-net")
    bound: set[str] = set()

    def ro(source: Path, dest: Path | None = None) -> None:
        key = str(dest or source)
        if key in bound:
            return
        bound.add(key)
        argv.extend(["--ro-bind", str(source), str(dest or source)])

    for base in ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        path = Path(base)
        if path.exists() or path.is_symlink():
            ro(path)
    for base in ("/etc/ssl/certs", "/etc/ssl/openssl.cnf", "/etc/ca-certificates",
                 "/etc/alternatives", "/etc/resolv.conf", "/etc/hosts",
                 "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/mime.types",
                 "/etc/localtime", "/etc/timezone"):
        path = Path(base)
        if path.exists():
            ro(path)
    # Hide the whole home tree, then expose only the tool directories on PATH (node, npm,
    # pnpm, ...). The gateway checkout, config and state DB are not among them, and an
    # overly broad PATH entry (the home itself) is refused rather than mounted.
    argv.extend(["--tmpfs", "/home"])
    home = Path.home()
    for entry in _path_entries():
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        # Never bind the root, the home tree or an ancestor of home, whatever PATH says.
        if resolved == Path("/") or resolved == home or home.is_relative_to(resolved):
            continue
        if str(entry).startswith("/home/"):
            source = _home_bind_source(entry)
            if source is not None:
                ro(source)
        else:
            ro(entry)
    argv.extend([
        "--bind", str(work), "/work",
        "--chdir", "/work",
        "--tmpfs", "/tmp",
        "--dir", "/tmp/home",
        "--dir", "/tmp/.cache",
        "--clearenv",
    ])
    for key, value in env.items():
        argv.extend(["--setenv", key, value])
    argv.extend(["--", "/bin/sh", "-c", config.command])
    return argv, {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def _run_command(argv: list[str], *, cwd: Path, env: Mapping[str, str], timeout_s: int,
                 max_log_bytes: int) -> tuple[int, str, bool]:
    """Run one command with a hard timeout and a capped combined output stream."""
    try:
        proc = subprocess.Popen(
            argv, cwd=str(cwd), env=dict(env), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        raise PreviewError(f"the build command could not start: {exc}") from exc
    captured = bytearray()

    def drain() -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                if len(captured) < max_log_bytes:
                    captured.extend(chunk[: max_log_bytes - len(captured)])
        except (OSError, ValueError):
            return

    reader = threading.Thread(target=drain, name="hng-preview-log", daemon=True)
    reader.start()
    timed_out = False
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            code = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            code = -1
    finally:
        reader.join(timeout=5)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    return int(code), bytes(captured).decode("utf-8", "replace"), timed_out


def measure_output(out_dir: Path, *, max_bytes: int) -> int:
    """Total bytes under `out_dir`, refusing symlinks that escape it or oversize output."""
    root = out_dir.resolve()
    total = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        here = Path(current)
        for name in [*dirs, *files]:
            path = here / name
            if path.is_symlink():
                target = os.readlink(path)
                resolved = (path.parent / target).resolve()
                if not resolved.is_relative_to(root):
                    raise PreviewError(
                        f"build output contains a symlink leaving the output directory: "
                        f"{path.relative_to(root)}")
                continue
            if path.is_file():
                total += path.stat().st_size
                if total > max_bytes:
                    raise PreviewError(
                        f"build output is over {max_bytes // (1024 * 1024)} MB")
    return total


def require_entry_page(out_dir: Path) -> int:
    """Refuse output with no non-empty `index.html`; return its byte size.

    A build tool that cannot find its layouts (a hugo theme kept as a submodule, a missing
    entry template) can exit 0 and write zero-byte pages while `measure_output` still counts
    the directory as megabytes. Reporting that as `ready` serves `200` with `content-length:
    0`, so the root document must be a real page before a preview is advertised.
    """
    root = out_dir.resolve()
    entry = root / "index.html"
    if entry.is_symlink() and not entry.resolve().is_relative_to(root):
        raise PreviewError("build output index.html is a symlink leaving the output directory")
    if not entry.is_file():
        raise PreviewError(
            "build produced no index.html at the output root; refusing to report a preview "
            "that would serve nothing")
    size = entry.stat().st_size
    if size <= 0:
        html = empty = 0
        for current, _dirs, files in os.walk(root, followlinks=False):
            for name in files:
                if not name.lower().endswith((".html", ".htm")):
                    continue
                path = Path(current) / name
                if path.is_symlink() or not path.is_file():
                    continue
                html += 1
                if path.stat().st_size == 0:
                    empty += 1
        detail = f"; {empty} of {html} HTML files are 0 bytes" if html else ""
        raise PreviewError(
            f"build produced an empty index.html (0 bytes{detail}); refusing to report a "
            "preview that would serve a blank page")
    return size


def _remove_tree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        try:
            path.unlink()
        except OSError:
            pass
        return
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


class PrCommentPublisher:
    """Publish a NIP-22 kind-1111 comment on a PR root, signed by the gateway identity.

    A preview announcement is an output, not a permission decision, so it signs with the
    gateway's own key -- no separate Preview Bot role and no allowlist entry. The relay set
    is the one the bridge reads PRs from, so a reader that can see the PR can see its link.
    """

    def __init__(self, relays: Sequence[str], *, secret: str = "",
                 publish: Callable[..., dict[str, tuple[bool, str | None]]] | None = None,
                 sign: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 now: Callable[[], float] = time.time):
        self.relays = tuple(str(relay).strip() for relay in relays if str(relay or "").strip())
        self._secret = str(secret or "")
        self._publish = publish
        self._sign = sign
        self._now = now

    def _signed(self, event: dict[str, Any]) -> dict[str, Any]:
        if self._sign is not None:
            return self._sign(event)
        import nostr_sdk as sdk

        from .crypto import parse_secret, sign_event

        keys = sdk.Keys.parse(parse_secret(self._secret))
        return sign_event(event, keys)

    def __call__(self, pr_id: str, body: str, *, author: str = "") -> bool:
        """Sign one comment, send it to every relay, and say whether any accepted it."""
        if not self.relays:
            return False
        try:
            from .control import as_hex
            from .ngit_verdict import comment_event

            unsigned = comment_event(pr_id=pr_id, body=body, created_at=int(self._now()),
                                     author=as_hex(str(author or "")))
            signed = self._signed(unsigned)
            publish = self._publish
            if publish is None:
                from .publisher import publish as publish_events

                publish = publish_events
            results = publish(signed, list(self.relays), secret=self._secret) or {}
        except Exception as exc:  # noqa: BLE001 - announcing must not fail a preview build
            log.warning("previews: could not comment on PR %s: %s", str(pr_id)[:8], exc)
            return False
        return any(bool(good) for good, _why in results.values())


class PreviewManager:
    """One repository's preview lifecycle: build, retire, expire, inspect."""

    def __init__(self, *, store: Store, repo_key: str, repo_path: Path, config: PreviewConfig,
                 root: Path, board: Any | None = None,
                 board_factory: Callable[[str], Any | None] | None = None,
                 pr_comment: Callable[..., bool] | None = None,
                 now: Callable[[], float] = time.time):
        self.store = store
        self.repo_key = str(repo_key)
        self.repo_path = Path(repo_path)
        self.config = config
        self.root = Path(root)
        self.board = board
        self.board_factory = board_factory
        #: Publishes the stable link as a kind-1111 comment on the PR root. Optional so a
        #: deployment without relays, and tests that only care about the build, skip it.
        self.pr_comment = pr_comment
        self._now = now

    # -- paths and urls ---------------------------------------------------

    def preview_dir(self, pr_id: str) -> Path:
        return self.root / safe_slug(self.config.name) / preview_id(pr_id)

    @contextmanager
    def _slot(self) -> Iterator[bool]:
        """A per-repo concurrency slot, held by an advisory lock a second pass can see."""
        locks = self.root / ".locks"
        try:
            locks.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PreviewError(f"cannot create preview lock directory {locks}: {exc}") from exc
        handle = None
        for index in range(max(1, self.config.concurrency)):
            lock_path = locks / f"{safe_slug(self.config.name)}-{index}.lock"
            try:
                stream = open(lock_path, "a+", encoding="utf-8")
            except OSError as exc:
                raise PreviewError(f"cannot open preview lock {lock_path}: {exc}") from exc
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                stream.close()
                continue
            handle = stream
            break
        if handle is None:
            yield False
            return
        try:
            yield True
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    @contextmanager
    def _preview_lock(self, pr_id: str) -> Iterator[bool]:
        """An advisory lock for one preview row: a build and its teardown never overlap.

        `_slot` bounds how many builds one repository runs at once; this bounds one row.
        Without it a sync pass retiring a merged PR deletes the snapshot while a build is
        still reading it (an npm extraction dying on ENOENT mid-tree, a missing package.json
        after `npm ci`), and a second build of the same PR could run under a second slot.
        A crashed process releases the lock, so a stale `building` row is never stuck here.
        """
        locks = self.root / ".locks"
        try:
            locks.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PreviewError(f"cannot create preview lock directory {locks}: {exc}") from exc
        lock_path = locks / f"{safe_slug(self.config.name)}-pr-{preview_id(pr_id)}.lock"
        try:
            stream = open(lock_path, "a+", encoding="utf-8")
        except OSError as exc:
            raise PreviewError(f"cannot open preview lock {lock_path}: {exc}") from exc
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            yield False
            return
        try:
            yield True
        finally:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()

    # -- build ------------------------------------------------------------

    def build(self, pr_id: str, *, tip: str, branch: str = "", nevent: str = "",
              subject: str = "", task_id: str = "", board: str = "", author: str = "",
              announce: bool = True, force: bool = False) -> BuildResult:
        """Build one PR tip into its preview directory and report what happened."""
        pr_id = str(pr_id or "").strip().lower()
        tip = str(tip or "").strip().lower()
        now = int(self._now())
        existing = self.store.preview_get(self.repo_key, pr_id)
        if (existing and not force and str(existing.get("status") or "") == READY
                and str(existing.get("tip") or "") == tip and existing.get("url")):
            return BuildResult(ok=True, status=READY, pr_id=pr_id, tip=tip,
                               url=str(existing.get("url")), size_bytes=int(
                                   existing.get("size_bytes") or 0))
        token = str((existing or {}).get("token") or "")
        if not token or str((existing or {}).get("status") or "") in (REMOVED, EXPIRED):
            token = secrets.token_urlsafe(24)
        preview_dir = self.preview_dir(pr_id)
        task_id = task_id or str((existing or {}).get("task_id") or "")
        board_slug = board or str((existing or {}).get("board") or "")
        nevent = nevent or str((existing or {}).get("nevent") or "")
        subject = subject or str((existing or {}).get("subject") or "")
        branch = branch or str((existing or {}).get("branch") or "")
        base = {
            "repo_name": self.config.name, "branch": branch, "tip": tip, "token": token,
            "dir": str(preview_dir), "task_id": task_id or None,
            "board": board_slug or None, "nevent": nevent, "subject": subject,
        }
        if not _OID.match(tip):
            return self._fail(pr_id, tip, base, "the PR tip is not a full 40-character"
                                               " commit id", now, announce=announce)
        with ExitStack() as locks:
            if not locks.enter_context(self._preview_lock(pr_id)):
                # A build of this same PR is in flight in another process: leave its row
                # and snapshot alone rather than overwriting them with a deferred state.
                return BuildResult(ok=False, status=PENDING, pr_id=pr_id, tip=tip,
                                   deferred=True,
                                   error="a preview build for this PR is already running")
            if not locks.enter_context(self._slot()):
                self.store.preview_save(
                    self.repo_key, pr_id, now=now, status=PENDING, url="", url_path="",
                    rel_path="", error=None, reason="another preview build is running",
                    **base)
                return BuildResult(ok=False, status=PENDING, pr_id=pr_id, tip=tip,
                                   deferred=True, error="another preview build is running")
            started = time.monotonic()
            # The old output and log go before a new tip is attempted: a failed rebuild
            # must not leave the previous tip being served or an old log being read.
            _remove_tree(preview_dir / "out")
            _remove_tree(preview_dir / "work")
            _remove_tree(preview_dir / "build.log")
            work = preview_dir / "work"
            self.store.preview_save(
                self.repo_key, pr_id, now=now, status=BUILDING, url="", url_path="",
                rel_path="", error=None, reason=None, log_tail=None, size_bytes=0, **base)
            try:
                preview_dir.mkdir(parents=True, exist_ok=True)
                work.mkdir(parents=True, exist_ok=False)
                fetch_commit(self.repo_path, tip, branch)
                extract_snapshot(self.repo_path, tip, work,
                                 max_bytes=self.config.max_source_mb * 1024 * 1024,
                                 network=self.config.network)
                argv, env = _sandbox_command(self.config, work)
                code, output, timed_out = _run_command(
                    argv, cwd=work, env=env, timeout_s=self.config.timeout_s,
                    max_log_bytes=self.config.max_log_bytes)
                _write_log(preview_dir / "build.log", output)
                tail = output[-2000:]
                if timed_out:
                    raise PreviewError(f"build timed out after {self.config.timeout_s}s")
                if code != 0:
                    raise PreviewError(f"build command exited {code}")
                output_rel = self.config.output.replace("\\", "/")
                out_src = (work / output_rel).resolve()
                work_root = work.resolve()
                if out_src == work_root or not out_src.is_relative_to(work_root):
                    raise PreviewError(f"build output {output_rel!r} escaped the snapshot")
                if not out_src.is_dir():
                    raise PreviewError(
                        f"build finished but output directory {output_rel!r} does not exist")
                size = measure_output(
                    out_src, max_bytes=self.config.max_output_mb * 1024 * 1024)
                require_entry_page(out_src)
                out_dest = preview_dir / "out"
                _remove_tree(out_dest)
                shutil.move(str(out_src), str(out_dest))
                url, url_path, rel_path = preview_urls(self.config, pr_id, token)
                record = self.store.preview_save(
                    self.repo_key, pr_id, now=int(self._now()), status=READY, url=url,
                    url_path=url_path, rel_path=rel_path, error=None, reason=None,
                    log_tail=tail, size_bytes=size, built_at=int(self._now()), **base)
                duration = time.monotonic() - started
                if announce:
                    self._announce(record, _success_message(record, duration))
                    self._announce_pr(record, author=author)
                return BuildResult(ok=True, status=READY, pr_id=pr_id, tip=tip, url=url,
                                   log_tail=tail, size_bytes=size, duration_s=duration)
            except Exception as exc:  # noqa: BLE001 - any failure becomes a recorded failure
                error = str(exc) if isinstance(exc, PreviewError) else (
                    f"{type(exc).__name__}: {exc}")
                _remove_tree(preview_dir / "out")
                tail = ""
                try:
                    log_path = preview_dir / "build.log"
                    if log_path.is_file():
                        tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
                except OSError:
                    tail = ""
                if isinstance(exc, PreviewError):
                    # The runner already wrote the log; a failure before it leaves no file.
                    pass
                return self._fail(pr_id, tip, base, error[:500], int(self._now()),
                                  announce=announce, log_tail=tail)
            finally:
                _remove_tree(work)

    def _fail(self, pr_id: str, tip: str, base: Mapping[str, Any], error: str, now: int, *,
              announce: bool, log_tail: str = "") -> BuildResult:
        record = self.store.preview_save(
            self.repo_key, pr_id, now=now, status=FAILED, url="", url_path="", rel_path="",
            error=error, reason=None, log_tail=log_tail[-2000:], size_bytes=0,
            built_at=now, **base)
        if announce:
            self._announce(record, _failure_message(record, error, log_tail))
        return BuildResult(ok=False, status=FAILED, pr_id=pr_id, tip=tip, error=error,
                           log_tail=log_tail[-2000:])

    def _announce(self, record: Mapping[str, Any], body: str) -> bool:
        """Post the result on the PR's card, once per (tip, status)."""
        key = f"{record.get('tip')}:{record.get('status')}"
        if str(record.get("announced") or "") == key:
            return False
        task_id = str(record.get("task_id") or "")
        if not task_id:
            return False
        board = self.board
        opened = False
        if board is None and self.board_factory is not None and record.get("board"):
            try:
                board = self.board_factory(str(record["board"]))
                opened = board is not None
            except Exception as exc:  # noqa: BLE001 - the comment is best effort
                log.warning("previews: cannot open board for %s: %s", task_id, exc)
                board = None
        if board is None:
            return False
        try:
            board.comment(task_id, "previews", body)
        except Exception as exc:  # noqa: BLE001 - the card note must not fail the build
            log.warning("previews: could not comment on %s: %s", task_id, exc)
            return False
        finally:
            if opened and board is not None:
                try:
                    board.close()
                except Exception:  # noqa: BLE001
                    pass
        self.store.preview_save(
            self.repo_key, str(record.get("pr_id") or ""),
            announced=key, now=int(self._now()))
        return True

    def _announce_pr(self, record: Mapping[str, Any], *, author: str = "") -> bool:
        """Post the stable preview link on the PR once per URL.

        The card comment is per tip; this one is per PR, because the URL is stable and a
        Nostr comment cannot be edited. A second comment goes out only when the URL changed
        (the token is re-minted after the preview was removed or expired), and a failed
        build never reaches the PR at all. The announced URL is recorded on the row so a
        per-tip rebuild that produces the same link stays quiet.
        """
        if self.pr_comment is None:
            return False
        url = str(record.get("url") or "")
        if not url or str(record.get("pr_announced") or "") == url:
            return False
        pr_id = str(record.get("pr_id") or "")
        try:
            posted = bool(self.pr_comment(pr_id, _pr_comment_message(record), author=author))
        except Exception as exc:  # noqa: BLE001 - the announcement must not fail the build
            log.warning("previews: could not comment on PR %s: %s", pr_id[:8], exc)
            return False
        if not posted:
            return False
        self.store.preview_save(
            self.repo_key, pr_id, pr_announced=url, now=int(self._now()))
        return True

    # -- retire / expire --------------------------------------------------

    def retire(self, pr_id: str, reason: str = "retired") -> dict[str, Any] | None:
        """Remove a preview's files and mark it removed; the URL stops being served.

        Returns None when there is no row, or when a build of the same preview holds its
        lock: a pass must not delete the snapshot a build is reading. The next pass retries.
        A row already removed with no URL is a no-op that touches no files, so a sweep that
        keeps seeing a merged PR cannot keep deleting whatever is under the path.
        """
        pr_id = str(pr_id)
        row = self.store.preview_get(self.repo_key, pr_id)
        if row is None:
            return None
        if str(row.get("status") or "") == REMOVED and not row.get("url"):
            return row
        preview_dir = self.preview_dir(pr_id)
        with self._preview_lock(pr_id) as acquired:
            if not acquired:
                log.info("previews: %s is building; retirement of %s waits for the next pass",
                         self.config.name, pr_id[:8])
                return None
            _remove_tree(preview_dir)
            return self.store.preview_save(
                self.repo_key, pr_id, now=int(self._now()), status=REMOVED, reason=reason,
                url="", url_path="", rel_path="", error=None, log_tail=None, size_bytes=0)

    def clean(self, pr_id: str) -> dict[str, Any] | None:
        """The CLI's `clean`: remove the directory and mark the row removed."""
        return self.retire(pr_id, "cleaned")

    def expire(self, *, now: int | None = None, dry_run: bool = False) -> list[dict[str, Any]]:
        """Retire previews older than `retention_hours`; returns the rows affected."""
        stamp = int(now if now is not None else self._now())
        cutoff = stamp - self.config.retention_hours * 3600
        expired: list[dict[str, Any]] = []
        for row in self.store.previews_list(self.repo_key):
            if str(row.get("status") or "") not in (READY, FAILED):
                continue
            when = int(row.get("built_at") or row.get("updated_at") or 0)
            if when > cutoff:
                continue
            if dry_run:
                expired.append(row)
                continue
            preview_dir = self.preview_dir(str(row.get("pr_id") or ""))
            with self._preview_lock(str(row["pr_id"])) as acquired:
                if not acquired:
                    log.info("previews: %s is building; expiry of %s waits for a later pass",
                             self.config.name, str(row["pr_id"])[:8])
                    continue
                _remove_tree(preview_dir)
                expired.append(self.store.preview_save(
                    self.repo_key, str(row["pr_id"]), now=stamp, status=EXPIRED,
                    reason=f"older than {self.config.retention_hours}h", url="", url_path="",
                    rel_path="", log_tail=None, size_bytes=0))
        return expired

    def inspect(self, pr_id: str) -> dict[str, Any] | None:
        """The row plus the log tail from disk, for `hng preview inspect`."""
        row = self.store.preview_get(self.repo_key, str(pr_id))
        if row is None:
            return None
        log_path = self.preview_dir(str(pr_id)) / "build.log"
        if log_path.is_file():
            try:
                row = {**row, "log_tail": log_path.read_text(
                    encoding="utf-8", errors="replace")[-2000:]}
            except OSError:
                pass
        return row


def _write_log(path: Path, output: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(output.encode("utf-8", "replace"))
    except OSError as exc:
        log.warning("previews: could not write build log %s: %s", path, exc)


def _pr_comment_message(record: Mapping[str, Any]) -> str:
    """What the PR comment says: the stable link, plus the tip and size of the build that
    created the comment. A rebuild does not edit it; the URL serves the new build."""
    mb = int(record.get("size_bytes") or 0) / (1024 * 1024)
    return (
        f"preview ready: {record.get('url')}\n"
        f"PR {preview_id(str(record.get('pr_id') or ''))} tip "
        f"{str(record.get('tip') or '')[:8]} · {mb:.1f} MB")


def _success_message(record: Mapping[str, Any], duration: float) -> str:
    mb = int(record.get("size_bytes") or 0) / (1024 * 1024)
    return (
        f"Preview ready: {record.get('url')}\n"
        f"PR {preview_id(str(record.get('pr_id') or ''))} tip "
        f"{str(record.get('tip') or '')[:12]} · {mb:.1f} MB · built in {duration:.1f}s")


def _failure_message(record: Mapping[str, Any], error: str, log_tail: str) -> str:
    tail = (log_tail or "").strip()
    if len(tail) > 1200:
        tail = tail[-1200:]
    lines = [
        f"Preview build failed for PR {preview_id(str(record.get('pr_id') or ''))} at tip "
        f"{str(record.get('tip') or '')[:12] or 'unknown'}: {error}",
    ]
    if tail:
        lines += ["", tail]
    lines += [
        "",
        f"No preview URL is advertised. A new revision rebuilds it; retry by hand with "
        f"`hng preview build {preview_id(str(record.get('pr_id') or ''))}`.",
    ]
    return "\n".join(lines)


def short_url(url: str) -> str:
    """A URL with the token redacted, for logs and reports."""
    if not url:
        return ""
    parsed = urlsplit(url)
    parts = [part for part in parsed.path.split("/") if part]
    if "p" in parts:
        index = parts.index("p")
        if len(parts) - index - 1 >= 2:
            # `/p/<pr>/<token>`: the final segment is the capability token.
            parts[-1] = "<token>"
    return parsed._replace(path="/" + "/".join(parts) + "/").geturl()


def token_sha256(token: str) -> str:
    """A non-reversible fingerprint for logging a capability token without printing it."""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()[:12]
