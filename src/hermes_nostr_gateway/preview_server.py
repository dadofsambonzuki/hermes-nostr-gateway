"""Serving built previews: static files only, matched by the capability path.

A separate small HTTP server rather than a route on the gateway daemon: the daemon's Unix
socket has no auth surface and serves no files, and a preview is static bytes that only need
to be read. The server listens on loopback by default; a reverse proxy puts it on the
preview hostname.

A request is served only when its path starts with a `ready` preview's stored URL path (the
PR, tip and capability token in `url_path`, or the same path without the public prefix for a
proxy that strips it). Everything else -- an unknown token, an old tip, a failed or retired
preview, a missing file, a path that escapes the output directory -- is the same 404 with no
detail, so a probe cannot tell a guessed token from a missing asset. A page with no file and
no extension falls back to `index.html` for static SPA routes.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .store import Store

log = logging.getLogger("hng.preview")

#: Modern types the stdlib table can be vague about on older hosts.
_MIME = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    ".woff2": "font/woff2",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".txt": "text/plain; charset=utf-8",
}

_REASONS = {
    200: "OK",
    302: "Found",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
}

#: A request line plus headers bigger than this is refused without parsing further.
_MAX_HEAD = 16 * 1024
_READ_TIMEOUT_S = 5.0
_CHUNK = 64 * 1024


def content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _MIME:
        return _MIME[suffix]
    guessed, _encoding = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def safe_request_path(target: str) -> str | None:
    """The decoded path of a request target, or None when it is not a safe path."""
    try:
        split = urlsplit(str(target or ""))
    except ValueError:
        return None
    raw = unquote(split.path or "")
    if not raw.startswith("/") or "\x00" in raw or "\\" in raw:
        return None
    if any(part == ".." for part in raw.split("/")):
        return None
    return raw


class PreviewServer:
    """Static preview server over the `previews` table in a `Store`."""

    def __init__(self, store: Store, *, host: str = "127.0.0.1", port: int = 8477):
        self.store = store
        self.host = str(host or "127.0.0.1")
        self.port = int(port)
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None

    @property
    def address(self) -> tuple[str, int]:
        return self.host, int(self._bound_port if self._bound_port is not None else self.port)

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        log.info("preview server listening on %s:%d", self.host, self.address[1])

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=2)
        except (asyncio.TimeoutError, TimeoutError):
            log.warning("preview server still had open connections at shutdown")

    # -- matching ---------------------------------------------------------

    def _match(self, path: str) -> tuple[dict[str, Any], str, str] | None:
        """(row, prefix, remainder) for the longest ready preview path that covers `path`."""
        best: tuple[dict[str, Any], str, str] | None = None
        try:
            rows = self.store.previews_list(status="ready")
        except Exception as exc:  # noqa: BLE001 - a store hiccup is a 404, not a crash
            log.warning("preview server cannot read previews: %s", exc)
            return None
        for row in rows:
            candidates: list[str] = []
            full = str(row.get("url_path") or "").rstrip("/")
            if full:
                candidates.append(full)
            rel = "/" + str(row.get("rel_path") or "").strip("/")
            if rel != "/":
                candidates.append(rel)
            for prefix in candidates:
                if path == prefix or path.startswith(prefix + "/"):
                    if best is None or len(prefix) > len(best[1]):
                        rest = path[len(prefix):].lstrip("/")
                        best = (row, prefix, rest)
        return best

    # -- request handling -------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        method = ""
        label = "-"
        status = 400
        head_only = False
        try:
            line = await asyncio.wait_for(reader.readline(), _READ_TIMEOUT_S)
            if not line:
                return
            if len(line) > _MAX_HEAD:
                status = 400
                return await self._respond(writer, status)
            parts = line.decode("latin-1").rstrip("\r\n").split(" ")
            if len(parts) != 3:
                return await self._respond(writer, 400)
            method, target, version = parts
            head_only = method == "HEAD"
            total = len(line)
            while True:
                header = await asyncio.wait_for(reader.readline(), _READ_TIMEOUT_S)
                total += len(header)
                if total > _MAX_HEAD:
                    return await self._respond(writer, 400, head_only=head_only)
                if header in (b"\r\n", b"\n", b""):
                    break
            if not version.startswith("HTTP/"):
                return await self._respond(writer, 400, head_only=head_only)
            if method not in ("GET", "HEAD"):
                return await self._respond(writer, 405, head_only=head_only)
            path = safe_request_path(target)
            if path is None:
                return await self._respond(writer, 400, head_only=head_only)
            matched = self._match(path)
            if matched is None:
                return await self._respond(writer, 404, head_only=head_only)
            row, prefix, rest = matched
            label = f"{row.get('repo_name') or '?'}/{str(row.get('pr_id') or '')[:8]}"
            if path == prefix:
                # A directory URL needs its trailing slash so relative asset links resolve
                # under the preview, not beside it.
                status = 302
                return await self._respond(
                    writer, 302, head_only=head_only,
                    headers={"Location": prefix + "/", "Cache-Control": "no-store"})
            served = self._resolve_file(row, rest)
            if served is None:
                status = 404
                return await self._respond(writer, 404, head_only=head_only)
            status = await self._send_file(writer, served, head_only=head_only)
            log.info("preview %s %s %s -> %d (%s)", method, label, rest or "index",
                     status, served.name)
            return
        except (asyncio.TimeoutError, TimeoutError, asyncio.LimitOverrunError,
                ConnectionError, ValueError, UnicodeDecodeError):
            status = 400
            try:
                await self._respond(writer, 400)
            except (ConnectionError, OSError):
                pass
        except Exception as exc:  # noqa: BLE001 - one request must not kill the server
            log.exception("preview request failed: %s", exc)
            status = 404
            try:
                await self._respond(writer, 404, head_only=head_only)
            except (ConnectionError, OSError):
                pass
        finally:
            if status not in (200, 302) or method not in ("GET", "HEAD"):
                log.info("preview %s %s -> %d", method or "-", label, status)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    def _resolve_file(self, row: dict[str, Any], rest: str) -> Path | None:
        """The file under the preview's `out/` a remainder names, or None."""
        directory = str(row.get("dir") or "")
        if not directory:
            return None
        out_dir = Path(directory) / "out"
        try:
            root = out_dir.resolve()
        except OSError:
            return None
        if not root.is_dir():
            return None

        def inside(candidate: Path) -> Path | None:
            try:
                resolved = candidate.resolve()
            except (OSError, RuntimeError):
                return None
            if not resolved.is_relative_to(root) or not resolved.is_file():
                return None
            return resolved

        rel = rest.strip("/")
        if rel:
            found = inside(out_dir / rel)
            if found is not None:
                return found
            directory_candidate = inside(out_dir / rel / "index.html")
            if directory_candidate is not None:
                return directory_candidate
            # An asset path with an extension is a miss; a dotless path is an SPA route.
            if "." in Path(rel).name:
                return None
        return inside(out_dir / "index.html")

    async def _respond(self, writer: asyncio.StreamWriter, status: int, body: bytes = b"",
                       *, head_only: bool = False,
                       headers: dict[str, str] | None = None) -> None:
        reason = _REASONS.get(status, "Error")
        if not body and status != 200:
            body = (reason + "\n").encode("utf-8")
        base = {
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        }
        if headers:
            base.update(headers)
        head = f"HTTP/1.1 {status} {reason}\r\n" + "".join(
            f"{key}: {value}\r\n" for key, value in base.items()) + "\r\n"
        writer.write(head.encode("latin-1"))
        if not head_only and body:
            writer.write(body)
        await writer.drain()

    async def _send_file(self, writer: asyncio.StreamWriter, path: Path, *,
                         head_only: bool) -> int:
        try:
            size = path.stat().st_size
            stream = open(path, "rb")
        except OSError:
            await self._respond(writer, 404, head_only=head_only)
            return 404
        try:
            headers = {
                "Content-Type": content_type(path),
                "Content-Length": str(size),
                "Connection": "close",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            }
            head = "HTTP/1.1 200 OK\r\n" + "".join(
                f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n"
            writer.write(head.encode("latin-1"))
            if not head_only:
                while True:
                    chunk = stream.read(_CHUNK)
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()
            else:
                await writer.drain()
            return 200
        finally:
            stream.close()
