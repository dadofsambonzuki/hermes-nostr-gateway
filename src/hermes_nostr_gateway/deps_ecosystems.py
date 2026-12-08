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
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

#: An ecosystem's fixer, given one vulnerable package and the version that fixes it.
Fixer = Callable[[str, str | None], tuple[tuple[str, ...], ...]]
#: An ecosystem's gates, given the checkout (some depend on what the repository contains).
Gates = Callable[[Path], tuple[tuple[str, ...], ...]]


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

    @property
    def lockfile(self) -> str:
        return self.files[0]

    def present(self, directory: Path) -> bool:
        return (directory / self.lockfile).is_file()

    def fix_commands(self, package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
        return self.fix(package, version)


def slug(text: str) -> str:
    """A branch-safe name for a package: `@scope/name` and `a.b` both become `a-b`."""
    cleaned = "".join(ch if ch.isalnum() else "-" for ch in text.lower())
    return "-".join(part for part in cleaned.split("-") if part)[:40].strip("-") or "package"


def _npm_fix(package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    # `--package-lock-only` leaves node_modules alone and `--no-save` keeps a transitive
    # package out of the manifest: the lockfile is the artifact a proposal carries.
    target = package if not version else f"{package}@{version}"
    return (("npm", "install", "--package-lock-only", "--no-save", target),)


def _npm_gates(directory: Path) -> tuple[tuple[str, ...], ...]:
    try:
        manifest = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (("npm", "test", "--if-present"),)
    scripts = manifest.get("scripts") or {}
    gates: list[tuple[str, ...]] = []
    for name in ("typecheck", "lint", "test", "build"):
        if name in scripts:
            gates.append(("npm", "run", name))
    return tuple(gates) or (("npm", "test", "--if-present"),)


def _uv_fix(package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    # `uv lock --upgrade-package` re-resolves inside what pyproject allows; naming an exact
    # version is the only way to pin the advisory's fix when the project's floor is lower
    # and uv would otherwise pick the newest compatible release anyway.
    spec = f"{package}=={version}" if version else package
    return (("uv", "lock", "--upgrade-package", spec),)


def _cargo_fix(package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
    return (("cargo", "update", "-p", package,
             *(["--precise", version] if version else [])),)


def _go_fix(package: str, version: str | None) -> tuple[tuple[str, ...], ...]:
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


NPM = Ecosystem("npm", ("package-lock.json", "package.json"), _npm_fix,
               _npm_gates)
UV = Ecosystem("uv", ("uv.lock", "pyproject.toml"), _uv_fix, _uv_gates)
CARGO = Ecosystem("cargo", ("Cargo.lock", "Cargo.toml"), _cargo_fix, _cargo_gates)
GO = Ecosystem("go", ("go.mod", "go.sum"), _go_fix, _go_gates)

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

    A package appears once, with the highest fixed version an advisory names — upgrading to
    the newest fix clears the rest. `None` means the advisory names no fixed version at all,
    which is a human decision (a major jump, or no release yet) rather than a bump.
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
            fixed: str | None = None
            for vulnerability in entry.get("vulnerabilities") or []:
                if str(vulnerability.get("id")) not in wanted:
                    continue
                for affected in vulnerability.get("affected") or []:
                    for span in affected.get("ranges") or []:
                        for event in span.get("events") or []:
                            version = event.get("fixed")
                            if version and (fixed is None or _newer(version, fixed)):
                                fixed = version
            previous = found.get(package)
            if previous is None and package not in found:
                found[package] = fixed
            elif fixed and (previous is None or _newer(fixed, previous)):
                found[package] = fixed
    return list(found.items())


def _newer(candidate: str, current: str) -> bool:
    """True when *candidate* sorts above *current* by its numeric parts."""
    def parts(text: str) -> tuple[int, ...]:
        out: list[int] = []
        for chunk in text.replace("-", ".").split("."):
            digits = "".join(ch for ch in chunk if ch.isdigit())
            out.append(int(digits) if digits else 0)
        return tuple(out)

    return parts(candidate) > parts(current)
