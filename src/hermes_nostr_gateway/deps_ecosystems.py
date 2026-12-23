"""Which ecosystem a dependency proposal is made in.

The pipeline was written around npm: `proposal_state()` hashed ``package-lock.json``, the
fixer shelled ``osv-scanner fix -M package.json -L package-lock.json`` and the commit added
the same two files. A repository using uv, Cargo or Go had no way in — it was scanned for
advisories and then told there was "no npm lockfile here".

This module is the table that code now reads instead: how to recognise an ecosystem, how to
upgrade one vulnerable package in it, which files a proposal therefore touches, and which
gates must pass before it is published. All four share the shape: one package per proposal, its own branch, its own gates.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

#: An ecosystem's fixer, given the checkout, one vulnerable package and its fixed version.
Fixer = Callable[[Path, str, str | None], tuple[tuple[str, ...], ...]]
#: An ecosystem's gates, given the checkout (some depend on what the repository contains).
Gates = Callable[[Path], tuple[tuple[str, ...], ...]]
#: An ecosystem's lockfile reader: the versions of one package it resolves to now.
Resolver = Callable[[Path, str], list[str]]


class EcosystemError(ValueError):
    """A repository asked for an ecosystem its checkout does not provide."""


@dataclass(frozen=True)
class Ecosystem:
    """One dependency ecosystem: what it touches, how it bumps, what must pass."""

    name: str
    #: The files a proposal touches, most identifying first (the lockfile is hashed).
    files: tuple[str, ...]
    fix: Fixer
    gates: Gates
    resolved: Resolver

    @property
    def lockfile(self) -> str:
        return self.files[0]

    def present(self, directory: Path) -> bool:
        return (directory / self.lockfile).is_file()

    def fix_commands(self, directory: Path, package: str,
                     version: str | None) -> tuple[tuple[str, ...], ...]:
        return self.fix(directory, package, version)

    def versions(self, directory: Path, package: str) -> list[str]:
        """The versions of *package* the lockfile resolves to now.

        Empty when the lockfile cannot be read or does not name the package: the caller
        reads that as "cannot tell", never as "fixed".
        """
        try:
            return self.resolved(directory, package)
        except (OSError, ValueError):
            return []


def slug(text: str) -> str:
    """A branch-safe name for a package: `@scope/name` and `a.b` both become `a-b`."""
    cleaned = "".join(ch if ch.isalnum() else "-" for ch in text.lower())
    return "-".join(part for part in cleaned.split("-") if part)[:40].strip("-") or "package"


def _npm_manifest(directory: Path) -> dict:
    try:
        manifest = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _npm_direct(directory: Path) -> set[str]:
    """The packages package.json itself declares, as opposed to the ones a parent pulls in."""
    manifest = _npm_manifest(directory)
    names: set[str] = set()
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        names.update(str(name) for name in (manifest.get(key) or {}))
    return names


def _npm_fix(directory: Path, package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    # `--package-lock-only` leaves node_modules alone, but it needs a command that writes a
    # lockfile at all: `npm install --package-lock-only --no-save <pkg>@<ver>` exits 0 having
    # changed nothing (no manifest write and no lockfile write). A direct dependency is
    # installed at the fixed version, and npm rewrites its range in package.json with it;
    # a transitive one cannot be named there (that adds a root dependency instead of moving
    # the nested copy), so `npm update <pkg>` bumps every copy inside the range its parents
    # allow — one outside that range is a major jump the manifest does not permit, and the
    # run reports it as a human decision rather than proposing it.
    if package in _npm_direct(directory):
        target = package if not version else f"{package}@{version}"
        return (("npm", "install", "--package-lock-only", target),)
    return (("npm", "update", "--package-lock-only", package),)


def _npm_gates(directory: Path) -> tuple[tuple[str, ...], ...]:
    scripts = _npm_manifest(directory).get("scripts") or {}
    gates: list[tuple[str, ...]] = []
    for name in ("typecheck", "lint", "test", "build"):
        if name in scripts:
            gates.append(("npm", "run", name))
    return tuple(gates) or (("npm", "test", "--if-present"),)


def _npm_versions(directory: Path, package: str) -> list[str]:
    """Every copy of *package* the lockfile carries, nested ones included."""
    data = json.loads((directory / "package-lock.json").read_text(encoding="utf-8"))
    versions: list[str] = []
    packages = data.get("packages")
    if isinstance(packages, dict):
        for path, entry in packages.items():
            if not isinstance(entry, dict) or not entry.get("version"):
                continue
            name = str(path).rsplit("node_modules/", 1)[-1]
            if name == package:
                versions.append(str(entry["version"]))
        return versions

    def walk(deps: dict) -> None:
        for name, entry in (deps or {}).items():
            if not isinstance(entry, dict):
                continue
            if name == package and entry.get("version"):
                versions.append(str(entry["version"]))
            walk(entry.get("dependencies") or {})

    walk(data.get("dependencies") or {})
    return versions


def _uv_fix(directory: Path, package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    # `uv lock --upgrade-package` re-resolves inside what pyproject allows; naming an exact
    # version is the only way to pin the advisory's fix when the project's floor is lower
    # and uv would otherwise pick the newest compatible release anyway.
    spec = f"{package}=={version}" if version else package
    return (("uv", "lock", "--upgrade-package", spec),)


def _cargo_fix(directory: Path, package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    return (("cargo", "update", "-p", package,
             *(["--precise", version] if version else [])),)


def _go_fix(directory: Path, package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    target = package if not version else f"{package}@v{version.lstrip('v')}"
    return (("go", "get", target), ("go", "mod", "tidy"))


def _pyproject(directory: Path) -> str:
    try:
        return (directory / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return ""


def _uv_gates(directory: Path) -> tuple[tuple[str, ...], ...]:
    gates: list[tuple[str, ...]] = [("uv", "sync", "--frozen")]
    text = _pyproject(directory)
    if (directory / "tests").is_dir() or "pytest" in text:
        gates.append(("uv", "run", "pytest", "-q"))
    if "ruff" in text:
        gates.append(("uv", "run", "ruff", "check", "."))
    return tuple(gates)


def _cargo_gates(directory: Path) -> tuple[tuple[str, ...], ...]:
    return (("cargo", "build", "--tests"), ("cargo", "test", "--quiet"))


def _go_gates(directory: Path) -> tuple[tuple[str, ...], ...]:
    gates: list[tuple[str, ...]] = [("go", "build", "./...")]
    if any(directory.rglob("*_test.go")):
        gates.append(("go", "test", "./..."))
    return tuple(gates)


def _toml_versions(path: Path, package: str) -> list[str]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return [str(entry["version"]) for entry in data.get("package") or []
            if isinstance(entry, dict) and entry.get("name") == package
            and entry.get("version")]


def _uv_versions(directory: Path, package: str) -> list[str]:
    return _toml_versions(directory / "uv.lock", package)


def _cargo_versions(directory: Path, package: str) -> list[str]:
    return _toml_versions(directory / "Cargo.lock", package)


def _go_versions(directory: Path, package: str) -> list[str]:
    text = (directory / "go.mod").read_text(encoding="utf-8")
    versions: list[str] = []
    in_block = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        if line.startswith("require "):
            line = line[len("require "):].strip()
        elif not in_block:
            continue
        module, _, version = line.partition(" ")
        if module == package and version.strip():
            versions.append(version.strip())
    return versions


NPM = Ecosystem("npm", ("package-lock.json", "package.json"), _npm_fix, _npm_gates,
               _npm_versions)
UV = Ecosystem("uv", ("uv.lock", "pyproject.toml"), _uv_fix, _uv_gates, _uv_versions)
CARGO = Ecosystem("cargo", ("Cargo.lock", "Cargo.toml"), _cargo_fix, _cargo_gates, _cargo_versions)
GO = Ecosystem("go", ("go.mod", "go.sum"), _go_fix, _go_gates, _go_versions)

#: Detection order: the lockfile a checkout carries decides. A checkout with more than one
#: is an npm repository, because that is the manifest its own scripts build.
ECOSYSTEMS: tuple[Ecosystem, ...] = (NPM, UV, CARGO, GO)

BY_NAME = {ecosystem.name: ecosystem for ecosystem in ECOSYSTEMS}


def detect(directory: Path) -> Ecosystem | None:
    """The first ecosystem whose lockfile is in *directory*, or None."""
    for ecosystem in ECOSYSTEMS:
        if ecosystem.present(directory):
            return ecosystem
    return None


def resolve(directory: Path, name: str = "auto") -> Ecosystem | None:
    """The ecosystem *name* names, or the detected one when *name* is `auto`.

    An explicit name that the checkout does not provide is a configuration error: silently
    falling back would make a typo look like a repository with no dependencies.
    """
    requested = (name or "auto").strip().lower()
    if requested in ("", "auto"):
        return detect(directory)
    if requested == "npm":
        # npm keeps the pipeline's own path, keyed on the package.json + package-lock.json
        # pair. It is not a name this table resolves, and refusing it as "unknown" while
        # listing it among the known names read as a typo in the error rather than a rule.
        raise EcosystemError(
            "npm is bumped by the pipeline's own path, which needs package.json and "
            "package-lock.json; `ecosystem: npm` is not a name this table resolves")
    ecosystem = BY_NAME.get(requested)
    if ecosystem is None:
        raise EcosystemError(
            f"unknown ecosystem {name!r} (known: auto, {', '.join(BY_NAME)})")
    if not ecosystem.present(directory):
        raise EcosystemError(
            f"{name} was configured but {ecosystem.lockfile} is not in the checkout")
    return ecosystem


def fixed_packages(report: str | Path, floor: float) -> list[tuple[str, str | None]]:
    """(package, fixed version) for each advisory at or above *floor*.

    The fixed version is the smallest release that ends an affected range the installed
    version is actually in. An advisory names one fix per maintained branch, and the
    highest of them is for a branch the installed version is not on: vite 6.4.4 is fixed
    by 6.4.6 while the same advisory also lists 8.3.7 for the 8.x branch, and aiming at the
    highest asks for a major jump the advisory never called for (and that npm refuses on
    vite 6's peer range). When several advisories touch one package, the highest of their
    own fixes wins, so one proposal clears them all. `None` means an advisory names no
    applicable fix: a human decision, not a bump.
    """
    try:
        data = json.loads(Path(report).read_text())
    except (OSError, ValueError):
        return []
    found: dict[str, str | None] = {}
    for result in data.get("results") or []:
        for entry in result.get("packages") or []:
            package = (entry.get("package") or {}).get("name") or ""
            if not package:
                continue
            installed = str((entry.get("package") or {}).get("version") or "") or None
            wanted: set[str] = set()
            for group in entry.get("groups") or []:
                try:
                    score = float(group.get("max_severity") or 0)
                except (TypeError, ValueError):
                    score = 0.0
                if score >= floor:
                    wanted.update(str(vid) for vid in group.get("ids") or [])
            if not wanted:
                continue
            fixed = _package_fix(entry, wanted, installed)
            previous = found.get(package)
            if previous is None and package not in found:
                found[package] = fixed
            elif fixed and (previous is None or _newer(fixed, previous)):
                found[package] = fixed
    return list(found.items())


def _package_fix(entry: dict, wanted: set[str], installed: str | None) -> str | None:
    """The one version that clears every wanted advisory on this package entry."""
    target: str | None = None
    for vulnerability in entry.get("vulnerabilities") or []:
        if str(vulnerability.get("id")) not in wanted:
            continue
        fixes = _applicable_fixes(vulnerability, installed)
        if not fixes:
            return None
        smallest = min(fixes, key=_parts)
        if target is None or _newer(smallest, target):
            target = smallest
    return target


def _applicable_fixes(vulnerability: dict, installed: str | None) -> list[str]:
    """The `fixed` versions ending an affected span that contains *installed*.

    Events come in order: an `introduced` opens a span, a `fixed` (or `last_affected` /
    `limit`) closes it. A fix on a span the installed version is not in cannot be the one
    to move out of. With no installed version known, every fix the advisory names counts.
    """
    out: list[str] = []
    for affected in vulnerability.get("affected") or []:
        for span in affected.get("ranges") or []:
            opened: str | None = None
            for event in span.get("events") or []:
                if "introduced" in event:
                    opened = str(event["introduced"])
                elif event.get("fixed"):
                    fixed = str(event["fixed"])
                    if installed is None or _spans(installed, opened, fixed):
                        out.append(fixed)
                    opened = None
                elif "last_affected" in event or "limit" in event:
                    opened = None
    return out


def _spans(version: str, opened: str | None, closed: str) -> bool:
    """True when *version* is inside the affected span [*opened*, *closed*)."""
    low = _parts(opened) if opened is not None else ()
    return low <= _parts(version) < _parts(closed)


def _parts(text: str) -> tuple[int, ...]:
    """Numeric parts of a version, for ordering; prerelease tags are ignored."""
    out: list[int] = []
    for chunk in text.replace("-", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def _newer(candidate: str, current: str) -> bool:
    """True when *candidate* sorts above *current* by its numeric parts."""
    return _parts(candidate) > _parts(current)


def at_least(version: str, floor: str) -> bool:
    """True when *version* is *floor* or newer by the same ordering.

    Compare numeric parts rather than the strings: a Go module pins `v0.40.0` while the
    advisory floor names `0.40.0`, and string equality called that exact fix stale.
    """
    return _parts(version) >= _parts(floor)
